"""Clip enabled catalog layers to the project watershed (same calcs as toolbox analysis)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from shapely.geometry import mapping, shape

from app.modules.diagnose.services.layer_analysis import (
    clipped_vector_gdf_for_watershed,
    enrich_vector_gdf,
)
from app.modules.diagnose.services.layer_catalog import (
    LayerConfig,
    get_catalog,
    resolve_enabled_cog_keys,
    resolve_enabled_vector_keys,
)
from app.modules.diagnose.services.package_progress import PackageProgress

# Layers clipped for the reference atlas (no standalone JRC / literacy pages).
ATLAS_LAYER_ORDER = [
    "dem",
    "drainage",
    "lulc250k",
    "cropping_intensity",
    "irrigation_access_wiser",
    "kharif_resilience_wiser",
    "rabi_resilience_wiser",
    "gw_stress_wiser",
    "aquifers",
    "canals",
    "baseline_population",
    "marginalized_scst",
]

# Paired comparison spreads only (clinton REQUESTED_COMPARISON_PAIRS) — no duplicate standalones.
COMPARISON_PAIRS = [
    ("gw_stress_wiser", "irrigation_access_wiser"),
    ("kharif_resilience_wiser", "rabi_resilience_wiser"),
    ("dem", "lulc250k"),
    ("baseline_population", "marginalized_scst"),
]

# Standalone analytical pages that appear in the reference (paired layers are omitted as singles).
STANDALONE_ATLAS_LAYERS = ("cropping_intensity", "aquifers")
PAIRED_LAYER_IDS = {lid for pair in COMPARISON_PAIRS for lid in pair}


def _enabled_configs() -> list[LayerConfig]:
    enabled_cog = set(resolve_enabled_cog_keys())
    enabled_vec = set(resolve_enabled_vector_keys())
    out: list[LayerConfig] = []
    by_id = {cfg.id: cfg for cfg in get_catalog().layers}
    for lid in ATLAS_LAYER_ORDER:
        cfg = by_id.get(lid)
        if not cfg or not cfg.analysis_type:
            continue
        if cfg.render_type == "outline":
            continue
        if cfg.source == "cog" and cfg.s3_key in enabled_cog:
            out.append(cfg)
        elif cfg.source == "vector_fgb" and cfg.s3_key in enabled_vec:
            out.append(cfg)
    return out


LEVEL7_S3_KEY = "vector/india_basins_level_7.fgb"
_LEVEL7_LOCAL_CANDIDATES = (
    Path(__file__).resolve().parents[6] / ".tmp_hierarchy_fgb" / "india_basins_level_7.fgb",
    Path(__file__).resolve().parents[6] / ".tmp_hierarchy_fgb" / "india_basins_level_7.gpkg",
)

# India state/UT polygons for Location Context.
# Bundled/local layer uses LGD 2024 boundaries (includes Ladakh + full J&K claim extent).
# Do not fall back to geohacker india_telengana.geojson — it truncates the north (~35.5°N)
# and omits Ladakh.
STATE_BOUNDARIES_S3_KEY = "vector/india_state_boundaries.fgb"
_STATE_NAME_COLS = (
    "ST_NM",
    "st_nm",
    "STNAME",
    "STNAME_SH",
    "STATE",
    "State",
    "NAME_1",
    "name",
    "State_Name",
    "STATE_NAME",
)
# LGD state/UT polygons (Survey-of-India-aligned national claim; includes Ladakh).
_STATE_LGD_PARQUET_URL = (
    "https://github.com/yashveeeeeeer/india-geodata/releases/download/admin%2Fstates/LGD_States.parquet"
)
_STATE_LOCAL_CANDIDATES = (
    # clip.py → diagnosis_atlas → services → diagnose/data
    Path(__file__).resolve().parents[2] / "data" / "india_state_boundaries.fgb",
    Path("/tmp/india_state_boundaries.fgb"),
    Path(__file__).resolve().parents[6] / ".tmp_hierarchy_fgb" / "india_state_boundaries.fgb",
)
_INDIA_STATES_CACHE = None

_STATE_NAME_ALIASES = {
    "DADRA,NAGAR HAVELI,DAMAN & DIU": "Dadra and Nagar Haveli and Daman and Diu",
    "DADRA,NAGAR HAVELI,DAMAN AND DIU": "Dadra and Nagar Haveli and Daman and Diu",
    "DADRA AND NAGAR HAVELI AND DAMAN AND DIU": "Dadra and Nagar Haveli and Daman and Diu",
    "ANDAMAN & NICOBAR": "Andaman and Nicobar",
    "ANDAMAN AND NICOBAR": "Andaman and Nicobar",
    "ANDAMAN AND NICOBAR ISLANDS": "Andaman and Nicobar",
    "JAMMU & KASHMIR": "Jammu and Kashmir",
    "JAMMU AND KASHMIR": "Jammu and Kashmir",
    "NCT OF DELHI": "Delhi",
    "DELHI": "Delhi",
    "LADAKH": "Ladakh",
    "ORISSA": "Odisha",
    "UTTARANCHAL": "Uttarakhand",
}


# Atlas-only simplify tolerance (~1 km). Full LGD vertices freeze matplotlib PDF export.
_STATE_SIMPLIFY_TOLERANCE_DEG = 0.01


def _ensure_wgs84(gdf):
    if gdf is None or getattr(gdf, "empty", True):
        return gdf
    if gdf.crs is None:
        return gdf.set_crs(4326)
    return gdf.to_crs(4326)


def _title_state_name(name: str) -> str:
    raw = " ".join(str(name or "").strip().upper().split())
    if not raw:
        return ""
    candidates = (
        raw,
        raw.replace("&", "AND"),
        " ".join(raw.replace(",", " ").replace("&", "AND").split()),
    )
    for key in candidates:
        if key in _STATE_NAME_ALIASES:
            return _STATE_NAME_ALIASES[key]
    words = candidates[-1].lower().split()
    out = []
    for w in words:
        if w in ("and", "of"):
            out.append(w)
        else:
            out.append(w[:1].upper() + w[1:])
    return " ".join(out)


def _simplify_state_geoms(gdf):
    """Drop dense coastline vertices so Location Context PDF plotting stays fast."""
    if gdf is None or getattr(gdf, "empty", True) or "geometry" not in gdf.columns:
        return gdf
    try:
        out = gdf.copy()
        out["geometry"] = out.geometry.simplify(_STATE_SIMPLIFY_TOLERANCE_DEG, preserve_topology=True)
        return out
    except Exception:
        return gdf


def _normalize_state_gdf(gdf):
    """Ensure WGS84 + a single ST_NM column for legends/labels."""
    if gdf is None or getattr(gdf, "empty", True):
        return gdf
    gdf = _ensure_wgs84(gdf)
    if "ST_NM" not in gdf.columns:
        for col in _STATE_NAME_COLS:
            if col in gdf.columns:
                gdf = gdf.rename(columns={col: "ST_NM"})
                break
    if "ST_NM" in gdf.columns:
        gdf = gdf.copy()
        gdf["ST_NM"] = gdf["ST_NM"].map(_title_state_name)
    keep = [c for c in ("ST_NM", "geometry") if c in gdf.columns]
    gdf = gdf[keep].copy() if keep else gdf
    return _simplify_state_geoms(gdf)


def _download_india_states_fgb(dest: Path):
    """Fetch LGD India state/UT polygons (incl. Ladakh) and cache FlatGeobuf."""
    import urllib.request

    import geopandas as gpd

    dest.parent.mkdir(parents=True, exist_ok=True)
    raw = dest.with_suffix(".parquet")
    req = urllib.request.Request(
        _STATE_LGD_PARQUET_URL,
        headers={"User-Agent": "geo-field-pipeline/diagnose-atlas"},
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        raw.write_bytes(resp.read())
    gdf = _normalize_state_gdf(gpd.read_file(raw))
    gdf.to_file(dest, driver="FlatGeobuf")
    try:
        raw.unlink(missing_ok=True)
    except Exception:
        pass
    return gdf


def load_india_states():
    """All India state/UT boundaries (cached). Prefer local, then S3, then download."""
    global _INDIA_STATES_CACHE
    if _INDIA_STATES_CACHE is not None and not getattr(_INDIA_STATES_CACHE, "empty", True):
        return _INDIA_STATES_CACHE.copy()

    import geopandas as gpd

    # 1) Local candidates first (bundled LGD layer with Ladakh / full northern extent)
    for path in _STATE_LOCAL_CANDIDATES:
        try:
            if path.exists():
                gdf = _normalize_state_gdf(gpd.read_file(path))
                if gdf is not None and not gdf.empty:
                    _INDIA_STATES_CACHE = gdf
                    return gdf.copy()
        except Exception:
            continue

    # 2) S3 — short HTTP timeout so a missing/slow key cannot stall PDF export
    try:
        import os

        from app.modules.diagnose.services.layer_analysis import _vsis3_path

        prev_timeout = os.environ.get("GDAL_HTTP_TIMEOUT")
        prev_connect = os.environ.get("GDAL_HTTP_CONNECTTIMEOUT")
        os.environ["GDAL_HTTP_TIMEOUT"] = "8"
        os.environ["GDAL_HTTP_CONNECTTIMEOUT"] = "5"
        try:
            gdf = _normalize_state_gdf(gpd.read_file(_vsis3_path(STATE_BOUNDARIES_S3_KEY)))
        finally:
            if prev_timeout is None:
                os.environ.pop("GDAL_HTTP_TIMEOUT", None)
            else:
                os.environ["GDAL_HTTP_TIMEOUT"] = prev_timeout
            if prev_connect is None:
                os.environ.pop("GDAL_HTTP_CONNECTTIMEOUT", None)
            else:
                os.environ["GDAL_HTTP_CONNECTTIMEOUT"] = prev_connect
        if gdf is not None and not gdf.empty:
            _INDIA_STATES_CACHE = gdf
            return gdf.copy()
    except Exception:
        pass

    # 3) Download LGD once into /tmp
    try:
        dest = Path("/tmp/india_state_boundaries.fgb")
        gdf = _download_india_states_fgb(dest)
        if gdf is not None and not gdf.empty:
            _INDIA_STATES_CACHE = gdf
            return gdf.copy()
    except Exception:
        pass
    return None


def get_state_context(watershed_geom: dict):
    """State/UT polygons intersecting the project watershed (clinton get_state_context)."""
    try:
        from shapely.geometry import shape
    except Exception:
        return None

    states = load_india_states()
    if states is None or states.empty:
        return None
    try:
        geom = shape(watershed_geom)
        hit = states[states.intersects(geom)].copy()
        return hit if not hit.empty else None
    except Exception:
        return None


def state_context_names(context_states) -> list[str]:
    if context_states is None or getattr(context_states, "empty", True):
        return []
    if "ST_NM" not in context_states.columns:
        return []
    return [str(v).strip() for v in context_states["ST_NM"].dropna().unique().tolist() if str(v).strip()]


def _read_level7_bbox(bbox: tuple[float, float, float, float]):
    import geopandas as gpd

    try:
        from app.modules.diagnose.services.layer_analysis import _read_vector_gdf_bbox

        gdf = _read_vector_gdf_bbox(LEVEL7_S3_KEY, bbox)
        if gdf is not None and not gdf.empty:
            return gdf
    except Exception:
        pass
    for path in _LEVEL7_LOCAL_CANDIDATES:
        try:
            if path.exists():
                gdf = gpd.read_file(path, bbox=bbox)
                if gdf is not None and not gdf.empty:
                    return gdf
        except Exception:
            continue
    return None


def load_level7_parent(watershed_geom: dict):
    """Parent Level-7 basin containing the project AOI (full polygon, not clipped to L12)."""
    try:
        from shapely.geometry import shape

        from app.modules.diagnose.services.layer_analysis import _watershed_bbox
    except Exception:
        return None

    try:
        geom = shape(watershed_geom)
        bbox = _watershed_bbox(watershed_geom, pad_frac=0.25)
        gdf = _ensure_wgs84(_read_level7_bbox(bbox))
        if gdf is None or gdf.empty:
            return None
        rep = geom.representative_point()
        covers = gdf[gdf.geometry.apply(lambda g: g is not None and not g.is_empty and (g.covers(rep) or g.contains(rep)))]
        if covers.empty:
            hits = gdf[gdf.intersects(geom)].copy()
            if hits.empty:
                return None
            # Prefer the L7 with the largest overlap with the AOI.
            try:
                hits = hits.assign(_overlap=hits.geometry.intersection(geom).area)
                covers = hits.sort_values("_overlap", ascending=False).drop(columns=["_overlap"], errors="ignore")
            except Exception:
                covers = hits
        out = covers.head(1).copy()
        return out if not out.empty else None
    except Exception:
        return None


def _as_shapely(boundary) -> Any:
    from shapely.geometry import shape

    if boundary is None:
        return None
    if isinstance(boundary, dict):
        return shape(boundary)
    if hasattr(boundary, "geometry"):
        geom_col = boundary.geometry
        if hasattr(geom_col, "iloc"):
            return geom_col.iloc[0]
        return geom_col
    return boundary


def load_level12_within(boundary, *, clip_to_boundary: bool = True):
    """Level-12 basins intersecting a boundary (typically the parent L7), with UP_AREA."""
    try:
        import geopandas as gpd

        from app.shared import watersheds as ws
    except Exception:
        return None

    try:
        geom = _as_shapely(boundary)
        if geom is None or geom.is_empty:
            return None

        path = ws._fgb_vsis3_path()
        minx, miny, maxx, maxy = geom.bounds
        pad = max((maxx - minx), (maxy - miny), 0.02) * 0.08
        gdf = gpd.read_file(path, bbox=(minx - pad, miny - pad, maxx + pad, maxy + pad))
        if gdf.empty:
            return None
        gdf = _ensure_wgs84(gdf)
        hit = gdf[gdf.intersects(geom)].copy()
        if hit.empty:
            return None
        if clip_to_boundary:
            boundary_gdf = gpd.GeoDataFrame(geometry=[geom], crs=4326)
            try:
                hit = gpd.clip(hit, boundary_gdf)
            except Exception:
                hit["geometry"] = hit.geometry.intersection(geom)
            hit = hit[hit.geometry.notna() & ~hit.geometry.is_empty]
        return hit if not hit.empty else None
    except Exception:
        return None


def load_level12_subbasins(watershed_geom: dict):
    """GeoDataFrame of Level-12 basins clipped to the project AOI boundary (with UP_AREA)."""
    return load_level12_within(watershed_geom, clip_to_boundary=True)


# Longest side (px) of a clipped raster kept for atlas map pages. A page map is
# ~1500 px wide at print DPI, so 2048 loses nothing visible. Full-resolution clips
# of large watersheds (10k+ px per side × a dozen layers held at once, plus a
# float64 RGBA LULC underlay) exhausted RAM and got the API worker OOM-killed
# mid-export → "Stream ended unexpectedly" / nginx upstream errors.
ATLAS_MAX_RASTER_PX = 2048


def _read_clip_downsampled(src, geom, max_px: int = ATLAS_MAX_RASTER_PX):
    """Masked read of band 1 over *geom* (in src CRS), capped at *max_px* per side.

    Equivalent to ``rasterio.mask.mask(crop=True, filled=False)`` but decimated via
    ``out_shape`` (GDAL serves COG overviews), so memory and S3 transfer stay bounded.
    """
    import math

    import numpy as np
    from affine import Affine
    from rasterio.enums import Resampling
    from rasterio.features import bounds as feature_bounds
    from rasterio.features import geometry_mask
    from rasterio.windows import Window, from_bounds, intersection

    left, bottom, right, top = feature_bounds(geom)
    win = from_bounds(left, bottom, right, top, transform=src.transform)
    col0, row0 = math.floor(win.col_off), math.floor(win.row_off)
    win = Window(
        col0,
        row0,
        math.ceil(win.col_off + win.width) - col0,
        math.ceil(win.row_off + win.height) - row0,
    )
    # Raises WindowError when the watershed misses the raster — callers treat as no map.
    win = intersection(win, Window(0, 0, src.width, src.height))
    win_w, win_h = int(win.width), int(win.height)

    scale = max(1.0, max(win_w, win_h) / float(max_px))
    out_w = max(1, int(round(win_w / scale)))
    out_h = max(1, int(round(win_h / scale)))

    arr = src.read(
        1,
        window=win,
        out_shape=(out_h, out_w),
        resampling=Resampling.nearest,  # keep categorical class values intact
    )
    out_transform = src.window_transform(win) * Affine.scale(win_w / out_w, win_h / out_h)

    outside = geometry_mask([geom], out_shape=(out_h, out_w), transform=out_transform)
    mask = outside
    if src.nodata is not None:
        if isinstance(src.nodata, float) and np.isnan(src.nodata):
            mask = mask | np.isnan(arr)
        else:
            mask = mask | (arr == src.nodata)
    return np.ma.array(arr, mask=mask), out_transform


def _finalize_raster_clip(src, geom, cfg: LayerConfig) -> dict[str, Any] | None:
    import numpy as np
    from rasterio.transform import array_bounds

    data, out_transform = _read_clip_downsampled(src, geom)

    display_nodata = cfg.nodata if cfg.nodata is not None else src.nodata
    if display_nodata is not None:
        try:
            # NaN nodata must use masked_invalid — masked_equal(NaN) never matches.
            if isinstance(display_nodata, float) and np.isnan(display_nodata):
                data = np.ma.masked_invalid(data)
            else:
                data = np.ma.masked_equal(data, display_nodata)
        except Exception:
            pass
    # Capture AOI exterior before float NaN remask — CI fills NaN to 0.0 for display.
    outside_aoi = np.ma.getmaskarray(data).copy()
    # Float COGs store empty cells as NaN even when GeoTIFF nodata is unset.
    if cfg.id != "cropping_intensity":
        try:
            if np.issubdtype(np.asanyarray(data).dtype, np.floating):
                data = np.ma.masked_invalid(data)
        except Exception:
            pass
    # DEM / continuous elevation: treat zeros outside valid terrain as empty when yaml nodata is unusable.
    if cfg.id == "dem":
        data = np.ma.masked_equal(data, 0)
        data = np.ma.masked_less_equal(data.astype(float), -9999)
    # Cropping intensity: map NaN / negative to spectrum floor (0.0); keep only
    # outside-AOI cells masked so the watershed fills continuously.
    if cfg.id == "cropping_intensity":
        try:
            work = np.array(data.filled(np.nan), dtype=float)
            fill = ~outside_aoi & (~np.isfinite(work) | (work < 0))
            work[fill] = 0.0
            data = np.ma.array(work, mask=outside_aoi)
        except Exception:
            pass

    height, width = data.shape
    west, south, east, north = array_bounds(height, width, out_transform)
    return {
        "array": data,
        "transform": out_transform,
        "extent": (west, east, south, north),
        "crs": src.crs,
        # Prefer an explicit sentinel for float empty cells so plotters can remask.
        "nodata": display_nodata if display_nodata is not None else (np.nan if np.issubdtype(np.asanyarray(data).dtype, np.floating) else None),
    }


def _clip_raster_array(cfg: LayerConfig, watershed_geom: dict) -> dict[str, Any] | None:
    """Windowed raster clip for map rendering via rasterio + shapely mask."""
    try:
        import rasterio
        from rasterio.warp import transform_geom
    except ImportError:
        return None

    from app.modules.diagnose.services.layer_analysis import _vsis3_path

    path = _vsis3_path(cfg.s3_key)
    ws = shape(watershed_geom)
    try:
        with rasterio.open(path) as src:
            geom = transform_geom("EPSG:4326", src.crs, mapping(ws), precision=6)
            return _finalize_raster_clip(src, geom, cfg)
    except Exception:
        return None


def process_layers(
    watershed_geom: dict,
    *,
    progress: PackageProgress | None = None,
) -> dict[str, dict[str, Any]]:
    """Clip + analyze all enabled atlas layers. Returns results keyed by layer id."""
    from app.modules.diagnose.routers.layers import _presigned_url_cached, _run_layer_analysis_sync

    configs = _enabled_configs()
    results: dict[str, dict[str, Any]] = {}
    n = max(1, len(configs))
    for i, cfg in enumerate(configs):
        pct = 8 + int(50 * i / n)
        if progress:
            progress.emit(pct, f"Clipping {cfg.name}…")
        entry: dict[str, Any] = {
            "cfg": cfg,
            "name": cfg.name,
            "category": cfg.category or "",
            "status": "failed",
            "stats": {},
            "type": "vector" if cfg.source == "vector_fgb" else "raster",
            "gdf": None,
            "raster": None,
            "error": None,
        }
        try:
            analysis = _run_layer_analysis_sync(cfg, watershed_geom)
            entry["stats"] = analysis.stats or {}
            entry["status"] = "success" if analysis.status == "ok" else "failed"
            entry["error"] = analysis.error

            if cfg.source == "vector_fgb":
                gdf = clipped_vector_gdf_for_watershed(cfg.s3_key, watershed_geom, cfg)
                gdf = enrich_vector_gdf(gdf, cfg)
                entry["gdf"] = gdf
                entry["type"] = "vector"
                if gdf is None or getattr(gdf, "empty", True):
                    if entry["status"] == "success":
                        entry["status"] = "empty"
            else:
                entry["raster"] = _clip_raster_array(cfg, watershed_geom)
                entry["type"] = "raster"
                # Prefer presigned path for map if vsis3 mask failed
                if entry["raster"] is None:
                    try:
                        url = _presigned_url_cached(cfg.s3_key)
                        entry["raster"] = _clip_raster_from_url(cfg, watershed_geom, url)
                    except Exception:
                        pass
        except Exception as exc:
            entry["status"] = "failed"
            entry["error"] = str(exc)
        results[cfg.id] = entry
    return results


def _clip_raster_from_url(cfg: LayerConfig, watershed_geom: dict, url: str) -> dict[str, Any] | None:
    try:
        import rasterio
        from rasterio.warp import transform_geom
    except ImportError:
        return None
    ws = shape(watershed_geom)
    try:
        with rasterio.open(url) as src:
            geom = transform_geom("EPSG:4326", src.crs, mapping(ws), precision=6)
            return _finalize_raster_clip(src, geom, cfg)
    except Exception:
        return None
