import httpx
import boto3
import json
import logging
import math
import time
import asyncio
import threading
import numpy as np
from collections import OrderedDict
from functools import lru_cache
from botocore.exceptions import ClientError
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
from rasterio.features import geometry_mask
from rasterio.warp import transform_geom
from rio_tiler.io import Reader
from rio_tiler.models import ImageData
from shapely.geometry import shape as shp_shape

from app.modules.diagnose.services.bounded import ClientGone, run_bounded

logger = logging.getLogger(__name__)

# Cap heavy clip/analysis work per worker.
#
# _heavy_clip_sem  — single-layer analysis (and leftover hierarchy endpoint).
# _vector_clip_sem  — vector /data on-demand clips.  Kept separate from
#                    _heavy_clip_sem so analysis cannot block layer-click
#                    fetches.  Capacity 2 keeps interactive capacity free
#                    for /projects list + auth while a clip runs.
# _tile_sem        — COG tile renders. MapLibre can fire dozens of parallel
#                    tile requests; without a cap the default thread pool
#                    saturates and unrelated navigation (back to projects)
#                    times out at Cloudflare → 502.
# _batch_sem       — at most ONE concurrent /analysis/batch call per worker.
# _batch_inner_sem — caps parallelism *inside* a single batch.
# _prewarm_sem     — at most one prewarm per worker (never competes with tiles).
_heavy_clip_sem = asyncio.Semaphore(2)
_vector_clip_sem = asyncio.Semaphore(2)
_tile_sem = asyncio.Semaphore(4)
_batch_sem = asyncio.Semaphore(1)
_batch_inner_sem = asyncio.Semaphore(2)
_prewarm_sem = asyncio.Semaphore(1)
_prewarm_job_sem = asyncio.Semaphore(1)
# NOTE: run thread work through services.bounded.run_bounded — it holds the slot
# until the thread actually finishes, so timeouts / closed tabs can't stack work.

# Hard budgets under Cloudflare's ~100s proxy timeout. Prefer 503 over hang→502.
_VECTOR_CLIP_TIMEOUT_S = 45.0
_TILE_RENDER_TIMEOUT_S = 25.0
_BATCH_TOTAL_TIMEOUT_S = 70.0
_BATCH_LAYER_TIMEOUT_S = 30.0
_ANALYSIS_TIMEOUT_S = 45.0
_PREWARM_LAYER_TIMEOUT_S = 30.0
_WATERSHED_IMAGE_TIMEOUT_S = 45.0

from app.modules.diagnose.services.layer_analysis import (
    analyze_layer,
    clipped_vector_geojson_for_watershed,
)
from app.modules.diagnose.services.terrain_drape import (
    dem_layer_config,
    get_cached_dem_mesh,
    get_cached_drape,
    get_cached_drape_grid,
    render_cog_drape,
    render_drape_grid,
    render_terrarium_tile,
    render_vector_drape,
)
from app.modules.diagnose.services.layer_catalog import (
    LayerConfig,
    display_name_for_key,
    get_catalog,
    get_layer_by_id,
    get_layer_for_key,
)
from app.shared.access import assert_diagnosis_access
from app.shared.auth import get_current_user
from app.shared.config import settings
from app.shared.database import db_cursor

router = APIRouter()

PRESIGN_TTL = 3600

_presign_cache: dict[str, tuple[str, float]] = {}


class LegendItem(BaseModel):
    value: int | str | None = None
    label: str
    color: str


class ChoroplethStopItem(BaseModel):
    min: float
    max: float
    label: str
    color: str


class CompanionItem(BaseModel):
    id: str
    line_color: str | None = None
    line_width: float | None = None


class CogLayer(BaseModel):
    id: str
    name: str
    s3_key: str
    cog_url: str
    tiles_url: str
    info_url: str
    render_type: str | None = None
    colormap: str | None = None
    legend: list[LegendItem] = []
    bounds: list[float] | None = None
    status: str = "unknown"
    error: str | None = None
    interpretation: str = ""
    meaning: str = ""
    uncertainty: str = ""
    field_check: str = ""
    analysis_type: str | None = None
    category: str | None = None
    tile_strategy: str = "tiles"
    watershed_image_url: str | None = None
    companions: list[CompanionItem] = []


class LayersResponse(BaseModel):
    cog_layers: list[CogLayer]
    titiler_url: str


class VectorLayer(BaseModel):
    id: str
    name: str
    s3_key: str
    url: str
    render_type: str
    style_column: str | None = None
    label_column: str | None = None
    line_color: str | None = None
    line_width: float | None = None
    fill_opacity: float | None = None
    geometry_kind: str | None = None
    legend: list[LegendItem] = []
    choropleth_stops: list[ChoroplethStopItem] = []
    interpretation: str = ""
    meaning: str = ""
    uncertainty: str = ""
    field_check: str = ""
    analysis_type: str | None = None
    map_render: bool = True
    overlay: bool = False
    category: str | None = None
    line_dasharray: list[float] | None = None
    status: str = "ok"
    error: str | None = None


class VectorLayersResponse(BaseModel):
    vector_layers: list[VectorLayer]


class LayerAnalysisResponse(BaseModel):
    layer_id: str
    stats: dict[str, str]
    evidence: str = ""
    meaning: str = ""
    uncertainty: str = ""
    interpretation: str = ""
    field_check: str = ""
    status: str = "ok"
    error: str | None = None


class BatchAnalysisResponse(BaseModel):
    analyses: list[LayerAnalysisResponse]


class DemMeshResponse(BaseModel):
    cols: int
    rows: int
    elevations: list[list[float | None]]
    mask: list[list[int]]
    bounds: list[float]
    elev_min: float
    elev_max: float
    max_size: int = 256


def _layer_id(key: str) -> str:
    return key.replace("/", "_").replace(".", "_")


def _cog_keys() -> list[str]:
    from app.modules.diagnose.services.layer_catalog import resolve_enabled_cog_keys

    return resolve_enabled_cog_keys()


def _vector_keys() -> list[str]:
    from app.modules.diagnose.services.layer_catalog import resolve_enabled_vector_keys

    return resolve_enabled_vector_keys()


def _cog_id_for_key(key: str) -> str:
    cfg = get_layer_for_key(key)
    return cfg.id if cfg else _layer_id(key)


def _key_from_id(layer_id: str) -> str | None:
    cfg = get_layer_by_id(layer_id)
    if cfg and cfg.source == "cog" and cfg.s3_key in _cog_keys():
        return cfg.s3_key
    for key in _cog_keys():
        if _layer_id(key) == layer_id or _cog_id_for_key(key) == layer_id:
            return key
    return None


def _s3_client():
    region = settings.aws_default_region
    return boto3.client(
        "s3",
        region_name=region,
        endpoint_url=f"https://s3.{region}.amazonaws.com",
    )


def _presigned_url(key: str) -> str:
    return _s3_client().generate_presigned_url(
        "get_object",
        Params={"Bucket": settings.aws_s3_bucket, "Key": key},
        ExpiresIn=PRESIGN_TTL,
    )


def _presigned_url_cached(key: str) -> str:
    now = time.time()
    cached = _presign_cache.get(key)
    if cached and now < cached[1] - 120:
        return cached[0]
    url = _presigned_url(key)
    _presign_cache[key] = (url, now + PRESIGN_TTL)
    return url


# 256×256 transparent PNG — returned for tiles outside the watershed or on clip errors.
_TRANSPARENT_TILE = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR\x00\x00\x01\x00\x00\x00\x01\x00"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x0dIDATx\x9cc\xf8\x0f"
    b"\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _tile_bounds_wgs84(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    """Return (west, south, east, north) in WGS-84 for a Web Mercator tile."""
    n = 2 ** z
    west = x / n * 360.0 - 180.0
    east = (x + 1) / n * 360.0 - 180.0
    north = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    south = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 1) / n))))
    return (west, south, east, north)


def _bbox_intersects(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> bool:
    return a[0] <= b[2] and a[2] >= b[0] and a[1] <= b[3] and a[3] >= b[1]


# In-process rendered-tile cache: (s3_key, z, x, y, project_id) → PNG bytes.
# 512 tiles × ~20 KB ≈ ~10 MB max footprint.
_TILE_CACHE: OrderedDict[tuple, bytes] = OrderedDict()
_TILE_CACHE_MAX = 512


def _tile_cache_get(key: tuple) -> bytes | None:
    if key in _TILE_CACHE:
        _TILE_CACHE.move_to_end(key)
        return _TILE_CACHE[key]
    return None


def _tile_cache_set(key: tuple, data: bytes) -> None:
    if key in _TILE_CACHE:
        _TILE_CACHE.move_to_end(key)
    else:
        _TILE_CACHE[key] = data
        if len(_TILE_CACHE) > _TILE_CACHE_MAX:
            _TILE_CACHE.popitem(last=False)


# Per-(s3_key, watershed_geom) elevation range cache for consistent cross-tile scaling.
# Lock prevents concurrent tile requests from each doing the same expensive S3 COG
# range-read on a cold worker — first thread computes, rest wait then hit cache.
_ELEV_RANGE_CACHE: dict[tuple[str, str], tuple[float, float]] = {}
_ELEV_RANGE_LOCK = threading.Lock()


def _watershed_elev_range(s3_key: str, http_url: str, watershed_geom: dict) -> tuple[float, float]:
    """Return (lo, hi) elevation percentiles for the watershed, computed once and cached.

    Uses a lock so concurrent tile requests on a cold worker only pay the
    S3 COG range-read once; all others wait and then hit the in-process cache.
    """
    cache_key = (s3_key, json.dumps(watershed_geom, sort_keys=True, separators=(",", ":")))
    if cache_key in _ELEV_RANGE_CACHE:
        return _ELEV_RANGE_CACHE[cache_key]
    with _ELEV_RANGE_LOCK:
        # Double-check: another thread may have computed while we waited for the lock.
        if cache_key in _ELEV_RANGE_CACHE:
            return _ELEV_RANGE_CACHE[cache_key]
        try:
            ws = shp_shape(watershed_geom)
            minx, miny, maxx, maxy = ws.bounds
            img = Reader(http_url).part([minx, miny, maxx, maxy], indexes=[1], max_size=256)
            arr = img.array[0].astype(np.float32)
            if img.alpha_mask is not None:
                arr = np.where(img.alpha_mask > 0, arr, np.nan)
            valid = arr[~np.isnan(arr)]
            if valid.size < 4:
                result = (0.0, 3000.0)
            else:
                result = (float(np.percentile(valid, 2)), float(np.percentile(valid, 98)))
        except Exception:
            result = (0.0, 3000.0)
        _ELEV_RANGE_CACHE[cache_key] = result
        return result


@lru_cache(maxsize=64)
def _watershed_feature_json(project_id: str) -> str:
    with db_cursor() as cur:
        cur.execute(
            """
            SELECT
                ST_AsGeoJSON(watershed_geom, 9)::json AS geom,
                ST_XMin(watershed_geom) AS minx,
                ST_YMin(watershed_geom) AS miny,
                ST_XMax(watershed_geom) AS maxx,
                ST_YMax(watershed_geom) AS maxy
            FROM diagnosis WHERE id = %(id)s
            """,
            {"id": project_id},
        )
        row = cur.fetchone()
    if not row or not row["geom"]:
        raise HTTPException(404, "Project watershed not found")
    return json.dumps(
        {
            "type": "Feature",
            "geometry": row["geom"],
            "properties": {},
            "_bounds": [row["minx"], row["miny"], row["maxx"], row["maxy"]],
        }
    )


def _watershed_feature(project_id: str) -> dict:
    return json.loads(_watershed_feature_json(project_id))


def _watershed_bbox(feature: dict) -> tuple[float, float, float, float]:
    """Cached bbox from _watershed_feature — avoids shp_shape().bounds on every tile."""
    b = feature.get("_bounds")
    if isinstance(b, (list, tuple)) and len(b) == 4:
        return float(b[0]), float(b[1]), float(b[2]), float(b[3])
    ws_geom = feature.get("geometry") or feature
    bounds = shp_shape(ws_geom).bounds
    return bounds[0], bounds[1], bounds[2], bounds[3]


def _render_params(layer_cfg: LayerConfig | None, bbox: list[float] | None = None) -> str:
    params = "&bidx=1"
    if layer_cfg and layer_cfg.render_type == "categorical" and layer_cfg.classes:
        colormap = quote(json.dumps(layer_cfg.titiler_colormap(), separators=(",", ":")), safe="")
        params += f"&colormap={colormap}"
    elif layer_cfg and layer_cfg.render_type == "continuous":
        cmap_name = str(layer_cfg.continuous.get("colormap") or "terrain")
        params += f"&colormap_name={quote(cmap_name, safe='')}"
    if bbox and len(bbox) == 4:
        bbox_str = ",".join(str(v) for v in bbox)
        params += f"&bbox={bbox_str}"
    return params


def _titiler_tile_url(
    http_url: str,
    z: int,
    x: int,
    y: int,
    layer_cfg: LayerConfig | None = None,
    bbox: list[float] | None = None,
) -> str:
    encoded = quote(http_url, safe="")
    base = settings.titiler_url.rstrip("/")
    return f"{base}/cog/tiles/WebMercatorQuad/{z}/{x}/{y}?url={encoded}{_render_params(layer_cfg, bbox)}"


def _titiler_info_url(http_url: str) -> str:
    encoded = quote(http_url, safe="")
    base = settings.titiler_url.rstrip("/")
    return f"{base}/cog/info?url={encoded}"


def _render_clipped_tile(
    http_url: str,
    z: int,
    x: int,
    y: int,
    feature: dict,
    layer_cfg: LayerConfig | None,
    elev_range: tuple[float, float] | None = None,
) -> bytes:
    """Mask raster to the watershed in Web Mercator tile space."""
    geom = feature.get("geometry", feature)
    rio_cmap = layer_cfg.rio_colormap() if layer_cfg and layer_cfg.render_type == "categorical" else None
    continuous_cmap = None
    if layer_cfg and layer_cfg.render_type == "continuous":
        try:
            from rio_tiler.colormap import cmap as rio_cmaps
            continuous_cmap = rio_cmaps.get(str(layer_cfg.continuous.get("colormap") or "gist_earth"))
        except Exception:
            continuous_cmap = None
    nodata = layer_cfg.nodata if layer_cfg else 0

    with Reader(http_url) as src:
        img = src.tile(x, y, z, tilesize=256, indexes=[1])

    # Step 1: determine which pixels have real data (not nodata / outside file extent).
    if img.alpha_mask is not None:
        if not np.any(img.alpha_mask):
            return _TRANSPARENT_TILE
        base = img.alpha_mask > 0
    elif img.array.size:
        base = (img.array[0] != nodata) if nodata is not None else np.ones(img.array[0].shape, dtype=bool)
    else:
        return _TRANSPARENT_TILE

    # Step 2: compute watershed clip mask (MUST come before rescaling so we can use it).
    geom_wm = transform_geom("EPSG:4326", "EPSG:3857", geom)
    tile_mask = geometry_mask(
        [geom_wm],
        out_shape=(img.height, img.width),
        transform=img.transform,
        invert=True,
        all_touched=True,
    )
    if not tile_mask.any():
        return _TRANSPARENT_TILE

    # Step 3: for continuous layers (DEM stored as uint16), rescale to 0–255 using
    # the watershed-level range so ALL tiles share the same colour scale.
    if continuous_cmap is not None and img.array.dtype != np.uint8:
        arr = img.array[0].astype(np.float32)
        if elev_range:
            lo, hi = elev_range
        else:
            valid_px = arr[base & tile_mask]
            lo = float(valid_px.min()) if valid_px.size else 0.0
            hi = float(valid_px.max()) if valid_px.size else 1.0
        if hi <= lo:
            hi = lo + 1.0
        scaled = np.clip((arr - lo) / (hi - lo) * 255.0, 0, 255).astype(np.uint8)
        img = ImageData(
            scaled[np.newaxis, :, :],
            alpha_mask=img.alpha_mask,
            crs=img.crs,
            bounds=img.bounds,
        )
        base = np.ones(scaled.shape, dtype=bool)

    # Step 4: build final alpha and render.
    alpha = np.where(tile_mask & base, 255, 0).astype(np.uint8)
    masked = ImageData(img.array, alpha_mask=alpha, crs=img.crs, bounds=img.bounds)
    if rio_cmap:
        return masked.render(img_format="PNG", colormap=rio_cmap, add_mask=True)
    if continuous_cmap:
        return masked.render(img_format="PNG", colormap=continuous_cmap, add_mask=True)
    return masked.render(img_format="PNG", add_mask=True)


_WATERSHED_IMAGE_CACHE: OrderedDict[tuple[str, str], bytes] = OrderedDict()
_WATERSHED_IMAGE_CACHE_MAX = 32


def _watershed_image_cache_get(key: tuple[str, str]) -> bytes | None:
    if key in _WATERSHED_IMAGE_CACHE:
        _WATERSHED_IMAGE_CACHE.move_to_end(key)
        return _WATERSHED_IMAGE_CACHE[key]
    return None


def _watershed_image_cache_set(key: tuple[str, str], data: bytes) -> None:
    _WATERSHED_IMAGE_CACHE[key] = data
    _WATERSHED_IMAGE_CACHE.move_to_end(key)
    while len(_WATERSHED_IMAGE_CACHE) > _WATERSHED_IMAGE_CACHE_MAX:
        _WATERSHED_IMAGE_CACHE.popitem(last=False)


def _render_watershed_image(
    http_url: str,
    feature: dict,
    layer_cfg: LayerConfig | None,
) -> bytes:
    """Single PNG for the project watershed bbox — used for large non-COG national rasters."""
    from rio_tiler.colormap import cmap as rio_cmaps

    geom = feature.get("geometry", feature)
    ws = shp_shape(geom)
    minx, miny, maxx, maxy = ws.bounds

    with Reader(http_url) as src:
        img = src.part([minx, miny, maxx, maxy], indexes=[1], max_size=512)

    if img.array.size == 0:
        return _TRANSPARENT_TILE

    nodata = layer_cfg.nodata if layer_cfg else None
    if img.alpha_mask is not None:
        base = img.alpha_mask > 0
    else:
        base = np.ones(img.array[0].shape, dtype=bool)
        if nodata is not None:
            base &= img.array[0] != nodata

    ws_mask = geometry_mask(
        [geom],
        out_shape=(img.height, img.width),
        transform=img.transform,
        invert=True,
        all_touched=True,
    )
    valid = base & ws_mask
    if not valid.any():
        return _TRANSPARENT_TILE

    rio_cmap = layer_cfg.rio_colormap() if layer_cfg and layer_cfg.render_type == "categorical" else None
    continuous_cmap = None
    if layer_cfg and layer_cfg.render_type == "continuous":
        try:
            continuous_cmap = rio_cmaps.get(str(layer_cfg.continuous.get("colormap") or "viridis"))
        except Exception:
            continuous_cmap = None

    if continuous_cmap is not None:
        arr = np.asarray(img.array[0], dtype=np.float64)
        if nodata is not None:
            arr = np.where(arr == nodata, np.nan, arr)
        valid_px = arr[valid]
        valid_px = valid_px[np.isfinite(valid_px)]
        if valid_px.size == 0:
            return _TRANSPARENT_TILE
        lo = float(np.percentile(valid_px, 2))
        hi = float(np.percentile(valid_px, 98))
        if hi <= lo:
            hi = lo + 1.0
        scaled = np.clip((arr - lo) / (hi - lo) * 255.0, 0, 255)
        scaled = np.where(np.isfinite(scaled), scaled, 0).astype(np.uint8)
        img = ImageData(
            scaled[np.newaxis, :, :],
            alpha_mask=img.alpha_mask,
            crs=img.crs,
            bounds=img.bounds,
        )
        base = np.ones(scaled.shape, dtype=bool)

    alpha = np.where(valid, 255, 0).astype(np.uint8)
    masked = ImageData(img.array, alpha_mask=alpha, crs=img.crs, bounds=img.bounds)
    if rio_cmap:
        return masked.render(img_format="PNG", colormap=rio_cmap, add_mask=True)
    if continuous_cmap:
        return masked.render(img_format="PNG", colormap=continuous_cmap, add_mask=True)
    return masked.render(img_format="PNG", add_mask=True)


def _intersect_bounds(cog_bounds: list[float] | None, clip: list[float] | None) -> list[float] | None:
    if not clip or len(clip) != 4:
        return cog_bounds
    if not cog_bounds or len(cog_bounds) != 4:
        return clip
    west = max(cog_bounds[0], clip[0])
    south = max(cog_bounds[1], clip[1])
    east = min(cog_bounds[2], clip[2])
    north = min(cog_bounds[3], clip[3])
    if west >= east or south >= north:
        return clip
    return [west, south, east, north]


def _tile_query(bbox: list[float] | None, project_id: str | None) -> str:
    parts = []
    if bbox:
        parts.append(f"bbox={','.join(str(v) for v in bbox)}")
    if project_id:
        parts.append(f"project_id={project_id}")
    return f"?{'&'.join(parts)}" if parts else ""


def _legend_items(layer_cfg: LayerConfig | None) -> list[LegendItem]:
    if not layer_cfg:
        return []
    return [
        LegendItem(value=e.value, label=e.label, color=e.color)
        for e in layer_cfg.legend_entries()
    ]


def _evidence_from_stats(stats: dict[str, str]) -> str:
    parts = []
    for key, value in (stats or {}).items():
        if str(key).lower().startswith("data warning"):
            continue
        text = str(value or "").strip()
        if not text or text.lower() in {"n/a", "na", "none", "nan", "unknown"}:
            continue
        parts.append(f"{key}: {text}")
    return "; ".join(parts) if parts else "Field verification should fill this signal."


def _analysis_response(cfg: LayerConfig, result) -> LayerAnalysisResponse:
    meaning = cfg.meaning or cfg.interpretation
    return LayerAnalysisResponse(
        layer_id=cfg.id,
        stats=result.stats,
        evidence=_evidence_from_stats(result.stats) if result.status == "ok" else "",
        meaning=meaning,
        uncertainty=cfg.uncertainty,
        interpretation=meaning,
        field_check=cfg.field_check,
        status=result.status,
        error=result.error,
    )


def _build_layer(
    key: str,
    bbox: list[float] | None = None,
    project_id: str | None = None,
) -> CogLayer:
    layer_cfg = get_layer_for_key(key)
    name = display_name_for_key(key)
    layer_id = _cog_id_for_key(key)
    cog_url = f"s3://{settings.aws_s3_bucket}/{key}"
    legend = _legend_items(layer_cfg)
    render_type = layer_cfg.render_type if layer_cfg else None
    colormap = None
    if layer_cfg and layer_cfg.render_type == "continuous":
        colormap = str(layer_cfg.continuous.get("colormap") or "terrain")
    meaning = (layer_cfg.meaning or layer_cfg.interpretation) if layer_cfg else ""
    uncertainty = layer_cfg.uncertainty if layer_cfg else ""
    field_check = layer_cfg.field_check if layer_cfg else ""
    analysis_type = layer_cfg.analysis_type if layer_cfg else None
    category = layer_cfg.category if layer_cfg else None
    tile_strategy = layer_cfg.tile_strategy if layer_cfg else "tiles"
    companions = [
        CompanionItem(id=c.id, line_color=c.line_color, line_width=c.line_width)
        for c in (layer_cfg.companions if layer_cfg else ())
    ]
    watershed_image_url = None
    if tile_strategy == "watershed_image" and project_id:
        watershed_image_url = (
            f"{settings.api_public_prefix}/diagnose/layers/cog/{layer_id}/watershed-image"
            f"?project_id={quote(project_id, safe='')}"
        )

    try:
        _presigned_url_cached(key)
    except ClientError as exc:
        err = exc.response.get("Error", {})
        return CogLayer(
            id=layer_id,
            name=name,
            s3_key=key,
            cog_url=cog_url,
            tiles_url="",
            info_url="",
            render_type=render_type,
            colormap=colormap,
            legend=legend,
            status="error",
            error=f"{err.get('Code', 'S3Error')}: {err.get('Message', str(exc))}",
            interpretation=meaning,
            meaning=meaning,
            uncertainty=uncertainty,
            field_check=field_check,
            analysis_type=analysis_type,
            category=category,
            tile_strategy=tile_strategy,
            watershed_image_url=watershed_image_url,
            companions=companions,
        )

    tiles_url = f"{settings.api_public_prefix}/diagnose/layers/cog/{layer_id}/tiles/WebMercatorQuad/{{z}}/{{x}}/{{y}}{_tile_query(bbox, project_id)}"
    return CogLayer(
        id=layer_id,
        name=name,
        s3_key=key,
        cog_url=cog_url,
        tiles_url=tiles_url,
        info_url="",
        render_type=render_type,
        colormap=colormap,
        legend=legend,
        interpretation=meaning,
        meaning=meaning,
        uncertainty=uncertainty,
        field_check=field_check,
        analysis_type=analysis_type,
        category=category,
        tile_strategy=tile_strategy,
        watershed_image_url=watershed_image_url,
        companions=companions,
    )


async def _check_cog(layer: CogLayer, bbox: list[float] | None = None) -> CogLayer:
    if layer.status == "error":
        return layer
    if not settings.aws_s3_bucket:
        return layer.model_copy(
            update={"status": "error", "error": "AWS_S3_BUCKET is not configured"}
        )

    try:
        http_url = _presigned_url_cached(layer.s3_key)

        def _read_bounds() -> list[float]:
            with Reader(http_url) as src:
                info = src.info()
            raw = getattr(info, "bounds", None) or getattr(info, "geographic_bounds", None)
            if raw is None:
                raise ValueError("COG has no bounds metadata")
            return list(raw)

        bounds_raw = await asyncio.to_thread(_read_bounds)
        bounds = _intersect_bounds(bounds_raw, bbox)
        return layer.model_copy(update={"status": "ok", "bounds": bounds})
    except ClientError as exc:
        err = exc.response.get("Error", {})
        return layer.model_copy(
            update={"status": "error", "error": f"{err.get('Code')}: {err.get('Message')}"}
        )
    except Exception as exc:
        return layer.model_copy(update={"status": "error", "error": str(exc)})


@router.get("/dem/mesh", response_model=DemMeshResponse)
async def dem_mesh(
    project_id: str,
    user: dict = Depends(get_current_user),
):
    """Downsampled watershed DEM elevation grid for the 3D terrain viewer."""
    assert_diagnosis_access(user["id"], project_id)
    dem_cfg = dem_layer_config()
    if not dem_cfg:
        raise HTTPException(404, "DEM layer not configured")
    if dem_cfg.s3_key not in _cog_keys():
        raise HTTPException(404, "DEM not enabled in COG_LAYERS")

    feature = _watershed_feature(project_id)
    geom = feature.get("geometry") or feature

    try:
        http_url = _presigned_url_cached(dem_cfg.s3_key)
    except ClientError as exc:
        err = exc.response.get("Error", {})
        raise HTTPException(403, f"S3 error: {err.get('Message')}") from exc

    try:
        mesh = await asyncio.to_thread(
            get_cached_dem_mesh, project_id, http_url, geom, dem_cfg.nodata
        )
    except Exception as exc:
        raise HTTPException(500, f"DEM mesh failed: {exc}") from exc

    return DemMeshResponse(**mesh)


@router.get("/dem/terrain/WebMercatorQuad/{z}/{x}/{y}")
async def dem_terrarium_tile(
    z: int,
    x: int,
    y: int,
    project_id: str | None = None,
    user: dict = Depends(get_current_user),
):
    """Terrarium-encoded DEM tiles for MapLibre ``raster-dem`` terrain."""
    if project_id:
        assert_diagnosis_access(user["id"], project_id)

    dem_cfg = dem_layer_config()
    if not dem_cfg:
        raise HTTPException(404, "DEM layer not configured")
    if dem_cfg.s3_key not in _cog_keys():
        raise HTTPException(404, "DEM not enabled in COG_LAYERS")

    if z < 0 or z > 15:
        raise HTTPException(400, "z out of range")

    cache_key = ("terrarium", dem_cfg.s3_key, z, x, y)
    cached = _tile_cache_get(cache_key)
    if cached is not None:
        return Response(
            content=cached,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    try:
        http_url = _presigned_url_cached(dem_cfg.s3_key)
    except ClientError as exc:
        err = exc.response.get("Error", {})
        raise HTTPException(403, f"S3 error: {err.get('Message')}") from exc

    try:
        png = await asyncio.to_thread(
            render_terrarium_tile,
            http_url,
            z,
            x,
            y,
            nodata=dem_cfg.nodata,
        )
    except Exception:
        from app.modules.diagnose.services.terrain_drape import encode_terrarium
        from PIL import Image
        import io as _io

        buf = _io.BytesIO()
        Image.fromarray(encode_terrarium(np.zeros((256, 256), dtype=np.float32)), mode="RGB").save(
            buf, format="PNG"
        )
        png = buf.getvalue()

    _tile_cache_set(cache_key, png)
    return Response(
        content=png,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.get("/{layer_id}/drape")
async def layer_drape_texture(
    layer_id: str,
    project_id: str,
    user: dict = Depends(get_current_user),
):
    """PNG texture of a layer draped over the watershed DEM mesh grid."""
    assert_diagnosis_access(user["id"], project_id)
    cfg = _resolve_analysis_layer(layer_id)

    feature = _watershed_feature(project_id)
    geom = feature.get("geometry") or feature

    dem_cfg = dem_layer_config()
    if not dem_cfg or dem_cfg.s3_key not in _cog_keys():
        raise HTTPException(404, "DEM not available for drape alignment")

    try:
        dem_url = _presigned_url_cached(dem_cfg.s3_key)
        mesh = await asyncio.to_thread(
            get_cached_dem_mesh, project_id, dem_url, geom, dem_cfg.nodata
        )
    except Exception as exc:
        raise HTTPException(500, f"DEM mesh failed: {exc}") from exc

    cols, rows = mesh["cols"], mesh["rows"]
    bounds = mesh["bounds"]
    cache_key = (layer_id, project_id)

    def _build() -> bytes:
        if cfg.source == "cog":
            url = _presigned_url_cached(cfg.s3_key)
            return render_cog_drape(
                url, geom, cfg, cols=cols, rows=rows, bounds=bounds
            )
        if cfg.source == "vector_fgb":
            return render_vector_drape(
                cfg.s3_key, geom, cfg, cols=cols, rows=rows, bounds=bounds
            )
        raise ValueError(f"Unsupported layer source: {cfg.source}")

    try:
        png = await asyncio.to_thread(get_cached_drape, cache_key, _build)
    except Exception as exc:
        raise HTTPException(500, f"Drape failed: {exc}") from exc

    return Response(
        content=png,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=300"},
    )


class DrapeGridResponse(BaseModel):
    values: list[list[float | None]]
    colorscale: list | str
    cmin: float
    cmax: float
    title: str
    value_type: str = "continuous"
    category_labels: list[str] = []


@router.get("/{layer_id}/drape-grid", response_model=DrapeGridResponse)
async def layer_drape_grid(
    layer_id: str,
    project_id: str,
    user: dict = Depends(get_current_user),
):
    """Plotly surfacecolor grid aligned to the DEM mesh (layer draped on relief)."""
    assert_diagnosis_access(user["id"], project_id)
    cfg = _resolve_analysis_layer(layer_id)

    feature = _watershed_feature(project_id)
    geom = feature.get("geometry") or feature

    dem_cfg = dem_layer_config()
    if not dem_cfg or dem_cfg.s3_key not in _cog_keys():
        raise HTTPException(404, "DEM not available for drape alignment")

    try:
        dem_url = _presigned_url_cached(dem_cfg.s3_key)
        mesh = await asyncio.to_thread(
            get_cached_dem_mesh, project_id, dem_url, geom, dem_cfg.nodata
        )
    except Exception as exc:
        raise HTTPException(500, f"DEM mesh failed: {exc}") from exc

    cols, rows = mesh["cols"], mesh["rows"]
    bounds = mesh["bounds"]

    def _build() -> dict:
        is_dem = cfg.id == "dem" or cfg.analysis_type == "dem"
        elev_grid = None
        if is_dem:
            elev_grid = np.array(
                [
                    [np.nan if v is None else float(v) for v in row]
                    for row in mesh["elevations"]
                ],
                dtype=np.float64,
            )
        cog_url = None
        if cfg.source == "cog" and not is_dem:
            cog_url = _presigned_url_cached(cfg.s3_key)

        return render_drape_grid(
            watershed_geom=geom,
            layer_cfg=cfg,
            cols=cols,
            rows=rows,
            bounds=bounds,
            cog_url=cog_url,
            elev_grid=elev_grid,
        )

    try:
        grid = await asyncio.to_thread(
            get_cached_drape_grid, (layer_id, project_id), _build
        )
    except Exception as exc:
        raise HTTPException(500, f"Drape grid failed: {exc}") from exc

    return DrapeGridResponse(**grid)


@router.get("/cog", response_model=LayersResponse)
async def list_cog_layers(
    bbox: str | None = None,
    project_id: str | None = None,
    user: dict = Depends(get_current_user),
):
    """Return COG layers; pass project_id to mask tiles to the project watershed polygon."""
    clip_bbox = None
    if bbox:
        try:
            clip_bbox = [float(v) for v in bbox.split(",")]
            if len(clip_bbox) != 4:
                raise ValueError
        except ValueError as exc:
            raise HTTPException(400, "bbox must be west,south,east,north") from exc

    if project_id:
        assert_diagnosis_access(user["id"], project_id)
        _watershed_feature(project_id)

    layers: list[CogLayer] = []
    for key in _cog_keys():
        layer = _build_layer(key, clip_bbox, project_id)
        layer = await _check_cog(layer, clip_bbox)
        layers.append(layer)
    return LayersResponse(cog_layers=layers, titiler_url=settings.titiler_public_url)


@router.get("/cog/{layer_id}/watershed-image")
async def cog_watershed_image(
    layer_id: str,
    project_id: str,
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Return one colormap PNG clipped to the project watershed (for large non-COG rasters)."""
    key = _key_from_id(layer_id)
    if not key:
        raise HTTPException(404, "Layer not found")
    layer_cfg = get_layer_for_key(key)
    if not layer_cfg or layer_cfg.tile_strategy != "watershed_image":
        raise HTTPException(400, "Layer does not use watershed image rendering")

    assert_diagnosis_access(user["id"], project_id)
    feature = _watershed_feature(project_id)

    cache_key = (key, project_id)
    cached = _watershed_image_cache_get(cache_key)
    if cached is not None:
        return Response(
            content=cached,
            media_type="image/png",
            headers={"Cache-Control": "private, max-age=3600"},
        )

    try:
        http_url = _presigned_url_cached(key)
        # Previously uncapped: every concurrent request rendered a full watershed image.
        content = await run_bounded(
            _heavy_clip_sem,
            _render_watershed_image,
            http_url,
            feature,
            layer_cfg,
            timeout=_WATERSHED_IMAGE_TIMEOUT_S,
            request=request,
        )
    except ClientGone:
        return Response(status_code=499)
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            503, "Watershed image timed out — retry in a moment."
        ) from exc
    except ClientError as exc:
        err = exc.response.get("Error", {})
        raise HTTPException(403, f"S3 error: {err.get('Message')}") from exc
    except Exception as exc:
        raise HTTPException(500, f"Watershed image failed: {exc}") from exc

    _watershed_image_cache_set(cache_key, content)
    return Response(
        content=content,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.get("/cog/prewarm")
async def prewarm_cog_layers(
    project_id: str,
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Background pre-warm: compute elevation ranges + watershed images for all COG layers.

    Called fire-and-forget from the frontend after map open.  Returns 204 when done.
    Warms the in-process caches so the first user tile/image request is cheap.
    Aborts early if the client disconnects (user navigated away).
    """
    assert_diagnosis_access(user["id"], project_id)
    feature = _watershed_feature(project_id)
    geom = feature.get("geometry") or feature

    async def _warm_one(cfg: LayerConfig) -> None:
        # _prewarm_job_sem keeps a timed-out warm job counted until its thread ends,
        # so prewarm never runs more than one heavy job at a time.
        try:
            http_url = _presigned_url_cached(cfg.s3_key)
            if cfg.tile_strategy == "watershed_image":
                cache_key = (cfg.s3_key, project_id)
                if _watershed_image_cache_get(cache_key) is None:
                    content = await run_bounded(
                        _prewarm_job_sem,
                        _render_watershed_image,
                        http_url,
                        feature,
                        cfg,
                        timeout=_PREWARM_LAYER_TIMEOUT_S,
                        request=request,
                    )
                    _watershed_image_cache_set(cache_key, content)
            elif cfg.render_type == "continuous":
                await run_bounded(
                    _prewarm_job_sem,
                    _watershed_elev_range,
                    cfg.s3_key,
                    http_url,
                    geom,
                    timeout=_PREWARM_LAYER_TIMEOUT_S,
                    request=request,
                )
        except Exception:
            pass  # best-effort (incl. ClientGone) — a failure here doesn't affect the user

    cog_cfgs = [
        cfg for cfg in get_catalog().layers
        if cfg.source == "cog" and cfg.s3_key in set(_cog_keys())
    ]
    # One prewarm at a time per worker; exit early if client left the map.
    async with _prewarm_sem:
        for cfg in cog_cfgs:
            if await request.is_disconnected():
                break
            await _warm_one(cfg)
    return Response(status_code=204)


def _parse_bbox_param(bbox: str | None) -> list[float] | None:
    if not bbox:
        return None
    try:
        values = [float(v) for v in bbox.split(",")]
        if len(values) != 4:
            raise ValueError
        return values
    except ValueError as exc:
        raise HTTPException(400, "bbox must be west,south,east,north") from exc


@router.get("/cog/{layer_id}/tiles/WebMercatorQuad/{z}/{x}/{y}")
async def proxy_cog_tile(
    layer_id: str,
    z: int,
    x: int,
    y: int,
    request: Request,
    bbox: str | None = None,
    project_id: str | None = None,
    user: dict = Depends(get_current_user),
):
    """Proxy COG tiles; with project_id, mask pixels outside the watershed polygon."""
    key = _key_from_id(layer_id)
    if not key:
        raise HTTPException(404, "Layer not found")

    if project_id:
        assert_diagnosis_access(user["id"], project_id)

    clip_bbox = _parse_bbox_param(bbox)
    layer_cfg = get_layer_for_key(key)

    try:
        http_url = _presigned_url_cached(key)

        if project_id:
            feature = _watershed_feature(project_id)

            # Pre-flight: skip tiles that cannot intersect the watershed bbox.
            ws_geom = feature.get("geometry") or feature
            ws_bbox = _watershed_bbox(feature)
            tile_bbox = _tile_bounds_wgs84(z, x, y)
            if not _bbox_intersects(tile_bbox, ws_bbox):
                return Response(
                    content=_TRANSPARENT_TILE,
                    media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400"},
                )

            # Check in-process tile cache.
            cache_key = (key, z, x, y, project_id)
            cached = _tile_cache_get(cache_key)
            if cached is not None:
                return Response(
                    content=cached,
                    media_type="image/png",
                    headers={"Cache-Control": "private, max-age=3600"},
                )

            # Cap concurrent tile renders so MapLibre tile storms cannot saturate
            # the thread pool and starve /projects / auth (Cloudflare 502).
            def _tile_job() -> bytes:
                elev_range = None
                if layer_cfg and layer_cfg.render_type == "continuous":
                    elev_range = _watershed_elev_range(key, http_url, ws_geom)
                return _render_clipped_tile(
                    http_url, z, x, y, feature, layer_cfg, elev_range
                )

            content: bytes | None = None
            try:
                # Slot held until the render thread really ends; skipped entirely
                # if MapLibre already cancelled the tile / the tab closed.
                content = await run_bounded(
                    _tile_sem, _tile_job, timeout=_TILE_RENDER_TIMEOUT_S, request=request
                )
            except ClientGone:
                return Response(status_code=499)
            except asyncio.TimeoutError:
                logger.warning("COG tile render timed out %s z=%s x=%s y=%s", layer_id, z, x, y)
            except Exception:
                logger.warning(
                    "COG tile render failed %s z=%s x=%s y=%s", layer_id, z, x, y,
                    exc_info=True,
                )

            if content is None:
                # Transient failure (timeout / S3 hiccup under load). Never cache it —
                # previously a blank tile was cached in-process and in the browser for
                # 1 h, leaving permanent holes. 503 + no-store lets MapLibre retry.
                return Response(
                    status_code=503,
                    headers={"Cache-Control": "no-store", "Retry-After": "2"},
                )

            _tile_cache_set(cache_key, content)
            return Response(
                content=content,
                media_type="image/png",
                # private: browser may cache; not CDN/public (contains project-specific masking).
                # 1 h TTL keeps repeated layer switches instant without stale data issues.
                headers={"Cache-Control": "private, max-age=3600"},
            )

        titiler_url = _titiler_tile_url(http_url, z, x, y, layer_cfg, clip_bbox)
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.get(titiler_url)
        if not resp.is_success:
            raise HTTPException(resp.status_code, resp.text)
        return Response(
            content=resp.content,
            media_type=resp.headers.get("content-type", "image/png"),
            headers={"Cache-Control": "public, max-age=3600"},
        )
    except ClientError as exc:
        err = exc.response.get("Error", {})
        raise HTTPException(403, f"S3 error: {err.get('Message')}") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Titiler error: {exc}") from exc


def _build_vector_layer(cfg: LayerConfig) -> VectorLayer:
    legend = _legend_items(cfg)
    stops = [
        ChoroplethStopItem(min=s.min, max=s.max, label=s.label, color=s.color)
        for s in cfg.choropleth_stops
    ]
    meaning = cfg.meaning or cfg.interpretation
    dash = list(cfg.line_dasharray) if cfg.line_dasharray else None
    if cfg.source == "watershed_hierarchy" or cfg.source == "project_aoi":
        return VectorLayer(
            id=cfg.id,
            name=cfg.name,
            s3_key=cfg.s3_key or "",
            url="",
            render_type=cfg.render_type,
            style_column=cfg.style_column,
            label_column=cfg.label_column,
            line_color=cfg.line_color,
            line_width=cfg.line_width,
            fill_opacity=cfg.fill_opacity,
            geometry_kind=cfg.geometry_kind,
            legend=legend,
            choropleth_stops=stops,
            interpretation=meaning,
            meaning=meaning,
            uncertainty=cfg.uncertainty,
            field_check=cfg.field_check,
            analysis_type=cfg.analysis_type,
            map_render=cfg.map_render,
            overlay=cfg.overlay,
            category=cfg.category,
            line_dasharray=dash,
        )
    try:
        url = _presigned_url_cached(cfg.s3_key)
        return VectorLayer(
            id=cfg.id,
            name=cfg.name,
            s3_key=cfg.s3_key,
            url=url,
            render_type=cfg.render_type,
            style_column=cfg.style_column,
            label_column=cfg.label_column,
            line_color=cfg.line_color,
            line_width=cfg.line_width,
            fill_opacity=cfg.fill_opacity,
            geometry_kind=cfg.geometry_kind,
            legend=legend,
            choropleth_stops=stops,
            interpretation=meaning,
            meaning=meaning,
            uncertainty=cfg.uncertainty,
            field_check=cfg.field_check,
            analysis_type=cfg.analysis_type,
            map_render=cfg.map_render,
            overlay=cfg.overlay,
            category=cfg.category,
            line_dasharray=dash,
        )
    except ClientError as exc:
        err = exc.response.get("Error", {})
        return VectorLayer(
            id=cfg.id,
            name=cfg.name,
            s3_key=cfg.s3_key,
            url="",
            render_type=cfg.render_type,
            style_column=cfg.style_column,
            label_column=cfg.label_column,
            line_color=cfg.line_color,
            line_width=cfg.line_width,
            fill_opacity=cfg.fill_opacity,
            geometry_kind=cfg.geometry_kind,
            legend=legend,
            choropleth_stops=stops,
            interpretation=meaning,
            meaning=meaning,
            uncertainty=cfg.uncertainty,
            field_check=cfg.field_check,
            analysis_type=cfg.analysis_type,
            map_render=cfg.map_render,
            overlay=cfg.overlay,
            category=cfg.category,
            line_dasharray=dash,
            status="error",
            error=f"{err.get('Code', 'S3Error')}: {err.get('Message', str(exc))}",
        )


@router.get("/vector", response_model=VectorLayersResponse)
async def list_vector_layers(
    project_id: str | None = None,
    user: dict = Depends(get_current_user),
):
    """Return FlatGeobuf vector layer metadata. url is watershed-clipped GeoJSON endpoint."""
    enabled = set(_vector_keys())
    if project_id:
        assert_diagnosis_access(user["id"], project_id)
    layers: list[VectorLayer] = []
    for cfg in get_catalog().vector_layers():
        # Hierarchy stack is picker-only (preview_context); skip in project maps.
        if cfg.source == "watershed_hierarchy":
            continue
        # Project AOI outline — always available; geometry comes from the diagnosis row.
        if cfg.source == "project_aoi":
            layers.append(_build_vector_layer(cfg))
            continue
        if cfg.s3_key not in enabled:
            continue
        entry = _build_vector_layer(cfg)
        q = f"?project_id={quote(project_id, safe='')}" if project_id else ""
        proxy_url = f"{settings.api_public_prefix}/diagnose/layers/vector/{cfg.id}/data{q}"
        layers.append(entry.model_copy(update={"url": proxy_url}))
    return VectorLayersResponse(vector_layers=layers)


@router.get("/watershed/hierarchy")
async def watershed_hierarchy_layers(
    project_id: str,
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Basin / sub-basin / L7 / L12 / rivers clipped to the project AOI."""
    assert_diagnosis_access(user["id"], project_id)
    feature = _watershed_feature(project_id)
    geom = feature.get("geometry") or feature
    from app.modules.diagnose.services.preview_context import project_hierarchy_map_layers

    try:
        layers = await run_bounded(
            _heavy_clip_sem, project_hierarchy_map_layers, geom, timeout=55.0, request=request
        )
    except ClientGone:
        return Response(status_code=499)
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            504, "Watershed hierarchy timed out — retry; the server may still be warming FGB caches."
        ) from exc
    except Exception as exc:
        raise HTTPException(502, f"Watershed hierarchy failed: {exc}") from exc
    return Response(
        content=json.dumps({"layers": layers}, separators=(",", ":")),
        media_type="application/json",
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.get("/vector/{layer_id}/data")
async def clipped_vector_layer_data(
    layer_id: str,
    project_id: str,
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Return watershed-clipped GeoJSON for map rendering (not the full national FGB)."""
    assert_diagnosis_access(user["id"], project_id)
    cfg = get_layer_by_id(layer_id)
    if not cfg or cfg.source != "vector_fgb":
        raise HTTPException(404, "Vector layer not found")

    feature = _watershed_feature(project_id)
    geom = feature.get("geometry") or feature

    try:
        vector_url = _presigned_url_cached(cfg.s3_key)
    except ClientError as exc:
        err = exc.response.get("Error", {})
        raise HTTPException(404, f"S3 error: {err.get('Code')} – {err.get('Message')}") from exc

    try:
        # Cap concurrent S3 FGB reads; hard timeout under Cloudflare ~100s budget
        # so hung clips return 503 (retryable) instead of hanging into a CF 502.
        geojson = await run_bounded(
            _vector_clip_sem,
            clipped_vector_geojson_for_watershed,
            cfg.s3_key,
            vector_url,
            geom,
            cfg,
            timeout=_VECTOR_CLIP_TIMEOUT_S,
            request=request,
        )
    except ClientGone:
        return Response(status_code=499)
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            503, "Vector clip timed out — retry in a moment."
        ) from exc
    except Exception as exc:
        raise HTTPException(500, f"Clip failed: {exc}") from exc

    return Response(
        content=json.dumps(geojson, separators=(",", ":")),
        media_type="application/geo+json",
        headers={"Cache-Control": "private, max-age=300"},
    )


def _resolve_analysis_layer(layer_id: str) -> LayerConfig:
    cfg = get_layer_by_id(layer_id)
    if cfg:
        return cfg
    key = _key_from_id(layer_id)
    if key:
        cfg = get_layer_for_key(key)
        if cfg:
            return cfg
    raise HTTPException(404, "Layer not found")


def _run_layer_analysis_sync(cfg: LayerConfig, geom: dict):
    """Run analyze_layer with vsis3/presign; used by single + batch endpoints."""
    from app.modules.diagnose.services.layer_analysis import AnalysisResult

    # Outline / reference overlays / project AOI have no watershed stats.
    if cfg.render_type == "outline" or cfg.source == "project_aoi" or not cfg.analysis_type:
        return AnalysisResult(stats={}, status="ok")

    if cfg.source == "watershed_hierarchy" or cfg.analysis_type == "watershed_hierarchy":
        return analyze_layer(cfg, geom, vector_url="hierarchy", cog_url=None)

    # COG layers with implemented raster analysis
    raster_analysis = {"dem", "jrc_occurrence", "jrc_transitions", "continuous_raster"}
    if cfg.source == "cog" and cfg.analysis_type not in raster_analysis:
        # LULC etc. — catalog text until zonal class-area exists
        return AnalysisResult(stats={"Status": "See map classes in the watershed"}, status="ok")

    vector_url = None
    cog_url = None
    try:
        if cfg.source == "cog":
            cog_url = _presigned_url_cached(cfg.s3_key)
        else:
            vector_url = _presigned_url_cached(cfg.s3_key)
    except ClientError:
        if cfg.source == "vector_fgb":
            vector_url = "vsis3"
        else:
            raise
    return analyze_layer(cfg, geom, vector_url=vector_url, cog_url=cog_url)


@router.get("/analysis/batch", response_model=BatchAnalysisResponse)
async def batch_layer_analysis(
    project_id: str,
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Preload watershed analysis for all enabled secondary layers at once."""
    assert_diagnosis_access(user["id"], project_id)
    feature = _watershed_feature(project_id)
    geom = feature.get("geometry") or feature

    enabled_cog = set(_cog_keys())
    enabled_vec = set(_vector_keys())
    configs: list[LayerConfig] = []
    for cfg in get_catalog().layers:
        # Skip outline overlays (e.g. village boundaries) — no thematic evidence
        if cfg.render_type == "outline" or not cfg.analysis_type:
            continue
        if not cfg.analysis_batch:
            continue
        if cfg.source == "cog" and cfg.s3_key in enabled_cog:
            configs.append(cfg)
        elif cfg.source == "vector_fgb" and cfg.s3_key in enabled_vec:
            configs.append(cfg)

    # Same FGB siblings share clipped_vector_gdf_for_watershed — process them
    # consecutively so batch pays the S3/clip cost once per key.
    configs.sort(key=lambda c: (c.s3_key or "", c.source or "", c.id))

    async def _one(cfg: LayerConfig) -> LayerAnalysisResponse:
        try:
            result = await run_bounded(
                _batch_inner_sem,
                _run_layer_analysis_sync,
                cfg,
                geom,
                timeout=_BATCH_LAYER_TIMEOUT_S,
                request=request,
            )
            return _analysis_response(cfg, result)
        except ClientGone:
            raise
        except Exception as exc:
            meaning = cfg.meaning or cfg.interpretation
            return LayerAnalysisResponse(
                layer_id=cfg.id,
                stats={},
                evidence="",
                meaning=meaning,
                uncertainty=cfg.uncertainty,
                interpretation=meaning,
                field_check=cfg.field_check,
                status="error",
                error=str(exc),
            )

    # _batch_sem: at most one concurrent batch per worker.  We intentionally do
    # NOT use _heavy_clip_sem here so that on-demand user requests (single
    # layer analysis, hierarchy) are never blocked by a running batch.
    # Stop scheduling more layers if the client left (navigate away) so the
    # next /projects request is not starved into a Cloudflare 502.
    async with _batch_sem:
        analyses: list[LayerAnalysisResponse] = []

        async def _run_all() -> None:
            for cfg in configs:
                if await request.is_disconnected():
                    break
                analyses.append(await _one(cfg))

        try:
            await asyncio.wait_for(_run_all(), timeout=_BATCH_TOTAL_TIMEOUT_S)
        except asyncio.TimeoutError:
            # Partial results beat hanging until Cloudflare returns HTML 502.
            pass
        except ClientGone:
            return Response(status_code=499)
    return BatchAnalysisResponse(analyses=list(analyses))


@router.get("/vector/{layer_id}/analysis", response_model=LayerAnalysisResponse)
async def analyze_vector_layer(
    layer_id: str,
    project_id: str,
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Watershed-clipped stats + Evidence / meaning / uncertainty / field check."""
    assert_diagnosis_access(user["id"], project_id)
    cfg = _resolve_analysis_layer(layer_id)
    feature = _watershed_feature(project_id)
    geom = feature.get("geometry") or feature
    try:
        result = await run_bounded(
            _heavy_clip_sem,
            _run_layer_analysis_sync,
            cfg,
            geom,
            timeout=_ANALYSIS_TIMEOUT_S,
            request=request,
        )
    except ClientGone:
        return Response(status_code=499)
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            503, "Layer analysis timed out — retry in a moment."
        ) from exc
    return _analysis_response(cfg, result)


@router.get("/cog/{layer_id}/analysis", response_model=LayerAnalysisResponse)
async def analyze_cog_layer(
    layer_id: str,
    project_id: str,
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Watershed-clipped analysis for a COG layer (e.g. DEM)."""
    return await analyze_vector_layer(layer_id, project_id, request, user)
