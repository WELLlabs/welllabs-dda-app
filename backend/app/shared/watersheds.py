"""Look up watershed polygons from a FlatGeobuf file on S3 via GDAL /vsis3/."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pyogrio
from shapely import from_wkb, make_valid
from shapely.errors import GEOSException, ShapelyError
from shapely.geometry import MultiPolygon, Polygon, Point, mapping, shape
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from app.shared.config import settings

logger = logging.getLogger(__name__)

_NAME_KEYS = ("name", "watershed_name", "NAME", "WATERSHED", "ws_name", "basin_name", "uid", "DN")
_ID_KEYS = ("id", "watershed_id", "FID", "fid", "OBJECTID", "objectid", "gid", "HYBAS_ID", "hybas_id", "uid")

# ~25–30 m — enough for map preview / AOI clip without shipping dense census rings.
_PREVIEW_SIMPLIFY_DEG = 0.00025
_village_resolve_cache: dict[str, tuple[float, dict]] = {}
_village_resolve_lock = threading.Lock()
_VILLAGE_RESOLVE_TTL_S = 45 * 60

_VILLAGE_NAME_KEYS = (
    "Village Na",
    "Village Name",
    "VILLAGE_NA",
    "VILLAGE_NAME",
    "village_name",
    "villname",
    "VILLNAME",
    "name",
    "name_1",
    "Name",
    "NAME",
)
_VILLAGE_ID_KEYS = ("Village ID", "Village_ID", "vlcode", "VLCODE", "id", "fid", "FID", "OBJECTID")
_VILLAGE_DISTRICT_KEYS = (
    "District N",
    "District",
    "district",
    "DISTRICT",
    "dtname",
    "DTNAME",
)
_VILLAGE_STATE_KEYS = (
    "State Name",
    "State",
    "state",
    "STATE",
    "stname",
    "STNAME",
)

# Census 2011 state codes (pc11_state_id / sid) → keys used by _STATE_BBOXES.
_PC11_STATE_NAMES = {
    "1": "jammu and kashmir",
    "2": "himachal pradesh",
    "3": "punjab",
    "4": "chandigarh",
    "5": "uttarakhand",
    "6": "haryana",
    "7": "delhi",
    "8": "rajasthan",
    "9": "uttar pradesh",
    "10": "bihar",
    "11": "sikkim",
    "12": "arunachal pradesh",
    "13": "nagaland",
    "14": "manipur",
    "15": "mizoram",
    "16": "tripura",
    "17": "meghalaya",
    "18": "assam",
    "19": "west bengal",
    "20": "jharkhand",
    "21": "odisha",
    "22": "chhattisgarh",
    "23": "madhya pradesh",
    "24": "gujarat",
    "25": "daman and diu",
    "26": "dadra and nagar haveli",
    "27": "maharashtra",
    "28": "andhra pradesh",
    "29": "karnataka",
    "30": "goa",
    "31": "lakshadweep",
    "32": "kerala",
    "33": "tamil nadu",
    "34": "puducherry",
    "35": "andaman and nicobar",
    "36": "telangana",
}
_PC11_DISTRICT_NAMES: dict[str, str] | None = None
_VILLAGE_LOOKUP_FILENAME = "Village_pan_India_lookup.jsonl"
# Pre-rename artifact; kept as S3 fallback until Village_pan_India_lookup.jsonl is rebuilt.
_LEGACY_VILLAGE_LOOKUP_FILENAME = "villages_lookup.jsonl"
_village_index_rebuild_started = False

# Guardrails for custom / union AOIs (degrees / vertex count)
_MAX_BBOX_SPAN_DEG = 8.0
_MAX_VERTICES = 50_000
# Soft target after simplify — keeps POST bodies and PostGIS RETURNING under CF limits.
_TARGET_STORAGE_VERTICES = 8_000
_MAX_UNION_PARTS = 200
_MIN_VILLAGE_QUERY_LEN = 4
# Progressive tolerances (~25 m → ~500 m) for dense census / GP rings.
_STORAGE_SIMPLIFY_TOLERANCES = (0.00025, 0.0005, 0.001, 0.002, 0.005)

# Approximate WGS84 bboxes for state-scoped centroid enrichment (fast spatial reads)
_STATE_BBOXES: dict[str, tuple[float, float, float, float]] = {
    "andaman and nicobar": (92.2, 6.7, 94.3, 13.7),
    "andhra pradesh": (76.5, 12.5, 84.9, 19.3),
    "arunachal pradesh": (91.5, 26.5, 97.5, 29.5),
    "assam": (89.6, 24.1, 96.1, 27.9),
    "bihar": (83.3, 24.2, 88.5, 27.6),
    "chandigarh": (76.68, 30.66, 76.84, 30.80),
    "chhattisgarh": (80.2, 17.8, 84.5, 24.2),
    "dadra and nagar haveli": (72.9, 20.0, 73.3, 20.5),
    "daman and diu": (72.7, 20.3, 73.0, 20.8),
    "delhi": (76.8, 28.4, 77.4, 28.9),
    "goa": (73.6, 14.8, 74.4, 15.9),
    "gujarat": (68.1, 20.1, 74.6, 24.8),
    "haryana": (74.4, 27.6, 77.7, 30.9),
    "himachal pradesh": (75.5, 30.3, 79.1, 33.3),
    "jammu and kashmir": (73.5, 32.2, 80.4, 37.1),
    "jharkhand": (83.3, 21.9, 87.9, 25.4),
    "karnataka": (74.0, 11.4, 78.6, 18.6),
    "kerala": (74.8, 8.2, 77.5, 12.9),
    "ladakh": (74.8, 32.2, 80.4, 36.1),
    "lakshadweep": (71.6, 8.1, 74.2, 12.4),
    "madhya pradesh": (74.0, 21.1, 82.9, 26.9),
    "maharashtra": (72.6, 15.6, 80.9, 22.1),
    "manipur": (93.0, 23.8, 94.8, 25.8),
    "meghalaya": (89.7, 25.0, 92.9, 26.2),
    "mizoram": (92.1, 21.9, 93.5, 24.6),
    "nagaland": (93.2, 25.1, 95.5, 27.1),
    "odisha": (81.3, 17.7, 87.6, 22.6),
    "puducherry": (79.6, 10.8, 79.9, 12.1),
    "punjab": (73.8, 29.5, 76.9, 32.6),
    "rajasthan": (69.4, 23.0, 78.3, 30.3),
    "sikkim": (88.0, 27.0, 88.9, 28.2),
    "tamil nadu": (76.2, 8.0, 80.4, 13.6),
    "telangana": (77.2, 15.8, 81.8, 19.9),
    "tripura": (91.1, 22.9, 92.4, 24.6),
    "uttar pradesh": (77.0, 23.8, 84.7, 30.5),
    "uttarakhand": (77.5, 28.7, 81.1, 31.5),
    "west bengal": (85.8, 21.4, 89.9, 27.3),
}
_INDIA_BBOX = (68.0, 6.0, 98.0, 38.0)

_village_name_index: list[dict] | None = None
_village_by_id: dict[str, dict] | None = None
_village_states_sorted: list[str] = []
_village_districts_by_state: dict[str, list[str]] = {}
_village_by_state_district: dict[tuple[str, str], list[dict]] = {}
_village_index_lock = threading.Lock()
_enriched_states: set[str] = set()
_enrich_lock = threading.Lock()


def _configure_gdal_aws() -> None:
    region = os.environ.get("AWS_DEFAULT_REGION") or settings.aws_default_region
    os.environ.setdefault("AWS_DEFAULT_REGION", region)
    os.environ.setdefault("AWS_REGION", region)


def _fgb_vsis3_path() -> str:
    if not settings.aws_s3_bucket:
        raise ValueError("AWS_S3_BUCKET is not configured")
    key = settings.watersheds_fgb_key.lstrip("/")
    return f"/vsis3/{settings.aws_s3_bucket}/{key}"


def _villages_s3_key() -> str:
    from app.modules.diagnose.services.layer_catalog import get_catalog, resolve_enabled_vector_keys

    layer = get_catalog().by_id("village_boundaries")
    if layer and layer.s3_key:
        return layer.s3_key.lstrip("/")
    for key in resolve_enabled_vector_keys():
        lowered = (key or "").lower()
        if "village_pan" in lowered or "villages" in lowered:
            return key.lstrip("/")
    return "vector/Village_pan_India.fgb"


def _villages_vsis3_path() -> str:
    if not settings.aws_s3_bucket:
        raise ValueError("AWS_S3_BUCKET is not configured")
    return f"/vsis3/{settings.aws_s3_bucket}/{_villages_s3_key()}"


def _pick_prop(props: dict, keys: tuple[str, ...], fallback: str = "") -> str:
    for key in keys:
        if key in props and props[key] not in (None, ""):
            return str(props[key])
    return fallback


def _simplify_for_preview(geom):
    """Drop excess vertices for faster JSON + map paint; keep topology."""
    if geom is None or geom.is_empty:
        return geom
    try:
        simple = geom.simplify(_PREVIEW_SIMPLIFY_DEG, preserve_topology=True)
        if simple is None or simple.is_empty:
            return geom
        if simple.geom_type not in ("Polygon", "MultiPolygon"):
            return geom
        if not simple.is_valid:
            simple = make_valid(simple)
        if simple.geom_type not in ("Polygon", "MultiPolygon") or simple.is_empty:
            return geom
        return simple
    except Exception:
        return geom


def _vertex_count(geom) -> int:
    """Approximate coordinate count for Polygon / MultiPolygon."""
    if geom is None or geom.is_empty:
        return 0
    try:
        if geom.geom_type == "Polygon":
            n = len(geom.exterior.coords)
            n += sum(len(r.coords) for r in geom.interiors)
            return n
        if geom.geom_type == "MultiPolygon":
            return sum(_vertex_count(g) for g in geom.geoms)
        if hasattr(geom, "geoms"):
            return sum(_vertex_count(g) for g in geom.geoms)
    except Exception:
        pass
    try:
        return int(getattr(geom, "geom_type", "") and len(mapping(geom).get("coordinates", [])) or 0)
    except Exception:
        return 0


def _simplify_for_storage(geom, *, target_vertices: int = _TARGET_STORAGE_VERTICES):
    """Progressively simplify dense AOIs so create/list stay under Cloudflare limits."""
    if geom is None or geom.is_empty:
        return geom
    out = geom
    if not out.is_valid:
        try:
            out = make_valid(out)
        except Exception:
            pass
    if out.geom_type == "GeometryCollection":
        polys = [g for g in out.geoms if g.geom_type in ("Polygon", "MultiPolygon")]
        if not polys:
            return geom
        out = unary_union(polys)
    if out.geom_type not in ("Polygon", "MultiPolygon"):
        return geom

    if _vertex_count(out) <= target_vertices:
        return _simplify_for_preview(out)

    for tol in _STORAGE_SIMPLIFY_TOLERANCES:
        try:
            simple = out.simplify(tol, preserve_topology=True)
            if simple is None or simple.is_empty:
                continue
            if not simple.is_valid:
                simple = make_valid(simple)
            if simple.geom_type == "GeometryCollection":
                polys = [g for g in simple.geoms if g.geom_type in ("Polygon", "MultiPolygon")]
                if not polys:
                    continue
                simple = unary_union(polys)
            if simple.geom_type not in ("Polygon", "MultiPolygon") or simple.is_empty:
                continue
            out = simple
            if _vertex_count(out) <= target_vertices:
                break
        except Exception:
            continue
    return out


def _geojson_geom(geom, *, precision: int | None = 6) -> dict:
    # mapping() is already JSON-serializable; avoid dumps/loads round-trip.
    raw = mapping(geom)
    if precision is None:
        return raw
    return _round_geojson_coords(raw, precision)


def _round_geojson_coords(obj, precision: int):
    if isinstance(obj, dict):
        if "coordinates" in obj:
            return {**obj, "coordinates": _round_geojson_coords(obj["coordinates"], precision)}
        return {k: _round_geojson_coords(v, precision) if k == "geometries" else v for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        if obj and isinstance(obj[0], (int, float)):
            return [round(float(c), precision) for c in obj]
        return [_round_geojson_coords(v, precision) for v in obj]
    return obj


def _feature_payload(geom, props: dict | None = None, *, simplify: bool = True) -> dict:
    props = props or {}
    name = _pick_prop(props, _NAME_KEYS)
    if not name:
        name = _pick_prop(props, _ID_KEYS, "Unknown watershed")
    wid = _pick_prop(props, _ID_KEYS, name)
    out_geom = _simplify_for_preview(geom) if simplify else geom
    return {
        "watershed_id": wid,
        "watershed_name": name,
        "geometry": _geojson_geom(out_geom),
        "bounds": list(out_geom.bounds),
    }


def _read_bbox(path: str, lng: float, lat: float, pad: float):
    bbox = (lng - pad, lat - pad, lng + pad, lat + pad)
    result = pyogrio.read_arrow(path, bbox=bbox)
    if isinstance(result, tuple):
        meta, table = result
        geom_col = meta.get("geometry_name") or "wkb_geometry"
        if geom_col not in table.column_names and "wkb_geometry" in table.column_names:
            geom_col = "wkb_geometry"
        return table, geom_col
    geom_col = "geometry" if "geometry" in result.column_names else "wkb_geometry"
    return result, geom_col


# Per-pad budget for /vsis3 Village_pan_India.fgb reads (Cloudflare ~100s total).
_VILLAGE_FGB_READ_TIMEOUT_S = 12.0
# ~1.2 km stand-in when the FGB read times out but the lookup has a centroid.
_VILLAGE_CENTROID_FALLBACK_DEG = 0.012


def _read_bbox_timed(path: str, lng: float, lat: float, pad: float, *, timeout_s: float = _VILLAGE_FGB_READ_TIMEOUT_S):
    """``_read_bbox`` with a hard wall clock so hung /vsis3 reads cannot 502 the host."""
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(_read_bbox, path, lng, lat, pad)
        try:
            return fut.result(timeout=timeout_s)
        except FuturesTimeout as exc:
            fut.cancel()
            raise TimeoutError(
                f"Village FGB read timed out after {timeout_s:.0f}s (pad={pad})"
            ) from exc


def _read_bbox_extent(path: str, minx: float, miny: float, maxx: float, maxy: float, pad: float = 0.02):
    bbox = (minx - pad, miny - pad, maxx + pad, maxy + pad)
    result = pyogrio.read_arrow(path, bbox=bbox)
    if isinstance(result, tuple):
        meta, table = result
        geom_col = meta.get("geometry_name") or "wkb_geometry"
        if geom_col not in table.column_names and "wkb_geometry" in table.column_names:
            geom_col = "wkb_geometry"
        return table, geom_col
    geom_col = "geometry" if "geometry" in result.column_names else "wkb_geometry"
    return result, geom_col


def _prepare_geom(geom: BaseGeometry | None) -> BaseGeometry | None:
    """Return a usable geom; skip make_valid on huge/broken rings (can hang or OOM)."""
    if geom is None or geom.is_empty:
        return None
    if geom.is_valid:
        return geom
    # Rough size gate — make_valid on dense census polygons has taken down the
    # single uvicorn worker (Cloudflare 502 for that request).
    try:
        if len(geom.wkb) > 250_000:
            return None
        fixed = make_valid(geom)
    except (GEOSException, ShapelyError, MemoryError, Exception):
        return None
    if fixed is None or fixed.is_empty:
        return None
    if fixed.geom_type not in ("Polygon", "MultiPolygon", "GeometryCollection"):
        return fixed
    return fixed


def _geom_from_cell(raw) -> BaseGeometry | None:
    """Parse an Arrow geometry cell; skip null/truncated WKB instead of crashing."""
    if raw is None:
        return None
    if isinstance(raw, BaseGeometry):
        return raw
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    if isinstance(raw, bytearray):
        raw = bytes(raw)
    if isinstance(raw, str):
        # Occasional hex WKB
        try:
            raw = bytes.fromhex(raw)
        except ValueError:
            return None
    if not isinstance(raw, (bytes, bytearray)):
        return None
    if len(raw) < 5:
        return None
    try:
        return from_wkb(raw)
    except (GEOSException, ShapelyError, TypeError, ValueError) as exc:
        logger.debug("Skipping unreadable WKB (%s bytes): %s", len(raw), exc)
        return None


def _row_props(table, index: int) -> dict:
    props = {}
    for name in table.column_names:
        if name in ("geometry", "wkb_geometry"):
            continue
        props[name] = table.column(name)[index].as_py()
    return props


_MAX_SCAN_ROWS = 600
_MAX_SCAN_ROWS_QUICK = 200


def _find_containing(table, geom_col: str, point: Point, *, quick: bool = False):
    if table.num_rows == 0:
        return None, None

    geoms = table.column(geom_col)
    limit = min(table.num_rows, _MAX_SCAN_ROWS_QUICK if quick else _MAX_SCAN_ROWS)
    for i in range(limit):
        raw = _geom_from_cell(geoms[i].as_py())
        # Quick path: never call make_valid — invalid/huge census rings are why
        # no-village clicks were taking down the API worker.
        geom = raw if quick else _prepare_geom(raw)
        if geom is None or geom.is_empty:
            continue
        try:
            if geom.contains(point) or geom.intersects(point):
                return geom, _row_props(table, i)
        except (GEOSException, ShapelyError):
            continue
    return None, None


def _find_intersecting(table, geom_col: str, shape_geom, *, quick: bool = False):
    if table.num_rows == 0:
        return None, None

    geoms = table.column(geom_col)
    limit = min(table.num_rows, _MAX_SCAN_ROWS_QUICK if quick else _MAX_SCAN_ROWS)
    for i in range(limit):
        raw = _geom_from_cell(geoms[i].as_py())
        geom = raw if quick else _prepare_geom(raw)
        if geom is None or geom.is_empty:
            continue
        try:
            if geom.intersects(shape_geom):
                return geom, _row_props(table, i)
        except (GEOSException, ShapelyError):
            continue
    return None, None


def _collect_intersecting(table, geom_col: str, shape_geom) -> list[tuple[Any, dict]]:
    if table.num_rows == 0:
        return []
    out: list[tuple[Any, dict]] = []
    geoms = table.column(geom_col)
    limit = min(table.num_rows, _MAX_SCAN_ROWS)
    for i in range(limit):
        geom = _prepare_geom(_geom_from_cell(geoms[i].as_py()))
        if geom is None:
            continue
        try:
            if geom.intersects(shape_geom):
                out.append((geom, _row_props(table, i)))
        except (GEOSException, ShapelyError):
            continue
    return out


def lookup_watershed(lng: float, lat: float) -> dict:
    """Return the watershed feature containing (lng, lat) using S3 range reads."""
    _configure_gdal_aws()
    path = _fgb_vsis3_path()
    point = Point(lng, lat)
    logger.info("Watershed lookup at (%s, %s) via %s", lng, lat, path)

    geom = None
    props = None
    for pad in (0.05, 0.2, 0.5):
        try:
            table, geom_col = _read_bbox(path, lng, lat, pad)
        except Exception as exc:
            logger.exception("Failed reading watersheds from %s", path)
            raise ValueError(f"Could not read watersheds file: {exc}") from exc

        geom, props = _find_containing(table, geom_col, point)
        if geom is not None:
            break

        geom, props = _find_intersecting(table, geom_col, point.buffer(0.01))
        if geom is not None:
            break

    if geom is None or props is None:
        raise ValueError(f"No watershed contains point ({lng}, {lat})")

    return _feature_payload(geom, props)


def village_containing_point(
    lng: float,
    lat: float,
    *,
    quick: bool = False,
) -> tuple[Any, dict]:
    """Return the village polygon containing (lng, lat), if any.

    ``quick=True`` is for map-click enrichment: one small bbox, no make_valid,
    so points with *no* village still return immediately instead of scanning
    (and potentially OOMing on) surrounding census polygons.
    """
    _configure_gdal_aws()
    path = _villages_vsis3_path()
    point = Point(lng, lat)
    pads = (0.015,) if quick else (0.02, 0.06, 0.12)
    for pad in pads:
        try:
            table, geom_col = _read_bbox(path, lng, lat, pad)
        except Exception as exc:
            logger.warning("Village containing-point read failed pad=%s: %s", pad, exc)
            continue
        geom, props = _find_containing(table, geom_col, point, quick=quick)
        if geom is None and not quick:
            geom, props = _find_intersecting(
                table, geom_col, point.buffer(0.002), quick=False
            )
        if geom is not None and props is not None:
            return geom, props
    raise ValueError(f"No village contains point ({lng}, {lat})")


_VILLAGE_ENRICH_TIMEOUT_S = 8.0


def _enrich_point_with_village(hit: dict, lng: float, lat: float) -> dict:
    """Attach village outline + intersecting micros when present; never raise.

    Points outside any village return the L12 hit unchanged (no error, no 502).
    """
    try:
        village_geom, village_props = village_containing_point(lng, lat, quick=True)
    except ValueError:
        # Expected for clicks with no village — keep L12 clip only.
        return hit
    except Exception as exc:
        logger.warning(
            "Village context for point (%s, %s) failed; returning L12 only: %s",
            lng,
            lat,
            exc,
        )
        return hit

    try:
        village_name = _pick_prop(village_props, _VILLAGE_NAME_KEYS) or None
        hit["village_geometry"] = _geojson_geom(_simplify_for_preview(village_geom))
        hit["village_name"] = village_name

        parts = watersheds_intersecting(village_geom)
        hit["parts"] = parts
        if len(parts) > 1:
            unioned = union_geometries(parts, village_name=village_name)
            hit["all_geometry"] = unioned["geometry"]
            hit["all_watershed_id"] = unioned["watershed_id"]
            hit["all_watershed_name"] = unioned["watershed_name"]
            hit["all_bounds"] = unioned["bounds"]
    except ValueError:
        # Village found but micro intersect failed — still keep village outline.
        return hit
    except Exception as exc:
        logger.warning(
            "Village multi-micro enrich for (%s, %s) failed; returning L12 only: %s",
            lng,
            lat,
            exc,
        )
    return hit


def lookup_watershed_with_village_context(lng: float, lat: float) -> dict:
    """Point L12 lookup, plus village micros when the point falls in a village.

    Default clip geometry remains the L12 under the click. When the containing
    village intersects multiple micros, ``parts`` lists them and ``all_*`` holds
    the union clip for an optional "all intersecting" choice.

    Village enrichment is time-boxed so a slow/corrupt FGB read cannot hang the
    single uvicorn worker long enough for Cloudflare to return HTML 502.
    """
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout

    hit = lookup_watershed(lng, lat)
    hit["parts"] = []
    hit["source"] = "point"
    hit["seed_lng"] = float(lng)
    hit["seed_lat"] = float(lat)
    hit["village_geometry"] = None
    hit["village_name"] = None

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(_enrich_point_with_village, dict(hit), lng, lat)
        try:
            return fut.result(timeout=_VILLAGE_ENRICH_TIMEOUT_S)
        except FuturesTimeout:
            logger.warning(
                "Village enrich timed out after %.0fs for (%s, %s); returning L12 only",
                _VILLAGE_ENRICH_TIMEOUT_S,
                lng,
                lat,
            )
            return hit
        except Exception as exc:
            logger.warning(
                "Village enrich failed for (%s, %s); returning L12 only: %s",
                lng,
                lat,
                exc,
            )
            return hit


def parse_geojson_polygon(geometry: dict, *, repair: bool = True) -> Polygon | MultiPolygon:
    """Validate client GeoJSON as a non-empty Polygon/MultiPolygon in WGS84.

    ``repair=False`` skips GEOS make_valid — some dense GP/cadastral multipolygons
    can segfault the worker inside make_valid (Cloudflare sees Host Error 502).
    PostGIS ST_MakeValid on insert is the safer repair path for those cases.
    """
    if not isinstance(geometry, dict) or "type" not in geometry:
        raise ValueError("geometry must be a GeoJSON object")
    gtype = geometry.get("type")
    if gtype not in ("Polygon", "MultiPolygon"):
        raise ValueError("geometry must be a Polygon or MultiPolygon")
    try:
        geom = shape(geometry)
    except Exception as exc:
        raise ValueError(f"Invalid GeoJSON geometry: {exc}") from exc
    if geom is None or geom.is_empty:
        raise ValueError("geometry is empty")
    if repair and not geom.is_valid:
        try:
            geom = make_valid(geom)
        except Exception as exc:
            logger.warning("make_valid failed; continuing with raw geom: %s", exc)
    if geom.geom_type == "GeometryCollection":
        polys = [g for g in geom.geoms if g.geom_type in ("Polygon", "MultiPolygon")]
        if not polys:
            raise ValueError("geometry must contain a polygon")
        try:
            geom = unary_union(polys)
        except Exception as exc:
            raise ValueError(f"Could not merge geometry parts: {exc}") from exc
    if geom.geom_type not in ("Polygon", "MultiPolygon"):
        raise ValueError("geometry must resolve to a Polygon or MultiPolygon")
    try:
        area = float(geom.area)
    except Exception:
        area = 0.0
    if area <= 0:
        raise ValueError("geometry has no area")

    minx, miny, maxx, maxy = geom.bounds
    if (maxx - minx) > _MAX_BBOX_SPAN_DEG or (maxy - miny) > _MAX_BBOX_SPAN_DEG:
        raise ValueError(
            f"geometry bbox exceeds {_MAX_BBOX_SPAN_DEG}° — use a smaller area of interest"
        )
    coords = geometry.get("coordinates") or []
    flat = json.dumps(coords)
    vertex_est = flat.count("[") // 2
    # Prefer a real GEOS count when available (bracket heuristic undercounts rings).
    try:
        vertex_est = max(vertex_est, _vertex_count(geom))
    except Exception:
        pass
    if vertex_est > _MAX_VERTICES:
        raise ValueError(f"geometry has too many vertices (max {_MAX_VERTICES})")
    return geom


_AOI_CACHE_DIR = Path("/tmp/welllabs-aoi-cache")
_AOI_CACHE_TTL_S = 30 * 60


def _aoi_cache_path(token: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]", "", token)[:64]
    if not safe:
        raise ValueError("Invalid create token")
    return _AOI_CACHE_DIR / f"{safe}.json"


def stash_custom_aoi(payload: dict) -> str:
    """Persist a validated custom AOI for a follow-up create (shared across workers)."""
    import secrets
    import time as _time

    _AOI_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    # Opportunistic cleanup of expired tokens
    try:
        cutoff = _time.time() - _AOI_CACHE_TTL_S
        for path in _AOI_CACHE_DIR.glob("*.json"):
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
    except Exception:
        pass
    token = secrets.token_urlsafe(18)
    path = _aoi_cache_path(token)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return token


def load_stashed_custom_aoi(token: str) -> dict:
    path = _aoi_cache_path(token)
    if not path.is_file():
        raise ValueError("Custom AOI create token expired or missing — re-upload the file")
    try:
        age = time.time() - path.stat().st_mtime
    except Exception:
        age = 0
    if age > _AOI_CACHE_TTL_S:
        path.unlink(missing_ok=True)
        raise ValueError("Custom AOI create token expired — re-upload the file")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Could not read cached AOI: {exc}") from exc
    if not isinstance(data, dict) or not data.get("geometry"):
        raise ValueError("Cached AOI is invalid — re-upload the file")
    return data


def _force_2d(geom: Polygon | MultiPolygon) -> Polygon | MultiPolygon:
    """Strip Z coordinates. KML files carry Z=0; 3D geometries can crash some PostGIS builds."""
    if not geom.has_z:
        return geom
    try:
        import shapely
        return shapely.force_2d(geom)
    except Exception:
        pass
    # Fallback: reconstruct via WKB without Z
    try:
        from shapely.wkb import loads as wkb_loads, dumps as wkb_dumps
        return wkb_loads(wkb_dumps(geom, include_srid=False), hex=False)
    except Exception:
        # Last resort: map exterior/interior coords
        from shapely.geometry import Polygon as _Poly, MultiPolygon as _MP
        if geom.geom_type == "Polygon":
            ext = [(x, y) for x, y, *_ in geom.exterior.coords]
            holes = [[(x, y) for x, y, *_ in ring.coords] for ring in geom.interiors]
            return _Poly(ext, holes)
        polys = []
        for p in geom.geoms:
            ext = [(x, y) for x, y, *_ in p.exterior.coords]
            holes = [[(x, y) for x, y, *_ in ring.coords] for ring in p.interiors]
            polys.append(_Poly(ext, holes))
        return _MP(polys)


def _dissolve_custom_aoi(geom: Polygon | MultiPolygon) -> Polygon | MultiPolygon:
    """Merge overlapping GP / cadastral parts into one valid 2D polygon.

    Overlapping MultiPolygons (e.g. adjacent GPs) stay ``is_valid=False``. Passing
    those to PostGIS ``ST_MakeValid`` can yield GeometryCollection or hang the
    connection on some hosts (Cloudflare Host Error 502). ``unary_union`` is fast
    and safe for typical village/GP uploads; avoid ``make_valid`` here.

    Z coordinates are stripped because some PostGIS builds crash on 3D geometry
    operations (ST_CollectionExtract, ST_Multi on 3D) — KML files carry Z=0 which
    is safe to drop.
    """
    # Always work in 2D — KML Z=0 causes PostGIS 3D geometry issues on some builds.
    geom = _force_2d(geom)
    if geom.geom_type == "Polygon":
        if geom.is_valid:
            return geom
        parts = [geom]
    else:
        parts = [g for g in geom.geoms if g.geom_type == "Polygon" and not g.is_empty]
        if not parts:
            raise ValueError("geometry must contain a polygon")
        if len(parts) == 1 and parts[0].is_valid:
            return parts[0]
    try:
        merged = unary_union(parts)
    except Exception as exc:
        raise ValueError(f"Could not merge overlapping AOI parts: {exc}") from exc
    if merged is None or merged.is_empty:
        raise ValueError("geometry is empty after merge")
    if merged.geom_type == "GeometryCollection":
        polys = [g for g in merged.geoms if g.geom_type in ("Polygon", "MultiPolygon")]
        if not polys:
            raise ValueError("geometry must contain a polygon after merge")
        merged = unary_union(polys) if len(polys) > 1 else polys[0]
    if merged.geom_type not in ("Polygon", "MultiPolygon"):
        raise ValueError("geometry must resolve to a Polygon or MultiPolygon after merge")
    return merged


def custom_aoi_from_geometry(geometry: dict, *, name: str | None = None) -> dict:
    """Treat an uploaded polygon as the clip boundary."""
    # Avoid GEOS make_valid here — it can crash the uvicorn worker on dense GP rings.
    geom = parse_geojson_polygon(geometry, repair=False)
    geom = _dissolve_custom_aoi(geom)
    try:
        # Mild simplify for storage / create payload size.
        simple = geom.simplify(0.0005, preserve_topology=True)
        if simple is not None and not simple.is_empty and simple.geom_type in ("Polygon", "MultiPolygon"):
            geom = simple
            if not geom.is_valid:
                geom = _dissolve_custom_aoi(geom)
    except Exception as exc:
        logger.warning("custom AOI simplify skipped: %s", exc)
    if geom is None or geom.is_empty:
        raise ValueError("geometry is empty after simplify")
    if geom.geom_type not in ("Polygon", "MultiPolygon"):
        raise ValueError("geometry must resolve to a Polygon or MultiPolygon")
    label = (name or "").strip() or "Custom AOI"
    try:
        centroid = geom.representative_point()
        seed_lng, seed_lat = float(centroid.x), float(centroid.y)
    except Exception:
        minx, miny, maxx, maxy = geom.bounds
        seed_lng, seed_lat = (minx + maxx) / 2.0, (miny + maxy) / 2.0
    payload = {
        "watershed_id": "custom",
        "watershed_name": label,
        "geometry": _geojson_geom(geom),
        "bounds": list(geom.bounds),
        "parts": [],
        "source": "custom",
        "seed_lng": seed_lng,
        "seed_lat": seed_lat,
    }
    try:
        payload["create_token"] = stash_custom_aoi(payload)
    except Exception as exc:
        logger.warning("Could not stash custom AOI token: %s", exc)
    return payload


def watersheds_intersecting(geom) -> list[dict]:
    """Return all Level-12 watershed features intersecting geom."""
    _configure_gdal_aws()
    path = _fgb_vsis3_path()
    if isinstance(geom, dict):
        geom = parse_geojson_polygon(geom)
    minx, miny, maxx, maxy = geom.bounds
    try:
        table, geom_col = _read_bbox_extent(path, minx, miny, maxx, maxy, pad=0.05)
    except Exception as exc:
        logger.exception("Failed reading watersheds for intersect from %s", path)
        raise ValueError(f"Could not read watersheds file: {exc}") from exc

    hits = _collect_intersecting(table, geom_col, geom)
    if not hits:
        try:
            table, geom_col = _read_bbox_extent(path, minx, miny, maxx, maxy, pad=0.15)
            hits = _collect_intersecting(table, geom_col, geom)
        except Exception as exc:
            raise ValueError(f"Could not read watersheds file: {exc}") from exc

    if not hits:
        raise ValueError("No watersheds intersect the given geometry")
    if len(hits) > _MAX_UNION_PARTS:
        raise ValueError(
            f"Too many intersecting watersheds ({len(hits)}; max {_MAX_UNION_PARTS})"
        )

    return [_feature_payload(g, props) for g, props in hits]


def union_geometries(
    features: list[dict],
    *,
    village_name: str | None = None,
) -> dict:
    """Union watershed feature payloads into one clip preview."""
    if not features:
        raise ValueError("No watershed features to union")

    geoms = []
    for feat in features:
        g = shape(feat["geometry"])
        if not g.is_valid:
            g = make_valid(g)
        geoms.append(g)

    merged = unary_union(geoms)
    if merged.is_empty:
        raise ValueError("Union of watersheds is empty")
    if not merged.is_valid:
        merged = make_valid(merged)
    if merged.geom_type not in ("Polygon", "MultiPolygon"):
        raise ValueError("Union did not produce a polygon")
    merged = _simplify_for_preview(merged)

    ids = [str(f.get("watershed_id") or "") for f in features if f.get("watershed_id")]
    ids = [i for i in ids if i]
    if len(ids) == 1:
        wid = ids[0]
    elif ids:
        joined = ",".join(ids[:12])
        wid = joined if len(ids) <= 12 else f"union:{len(ids)}"
    else:
        wid = f"union:{len(features)}"

    n = len(features)
    base_name = f"{n} watershed{'s' if n != 1 else ''} (union)"
    if village_name:
        base_name = f"{village_name} — {base_name}"

    centroid = merged.centroid
    return {
        "watershed_id": wid,
        "watershed_name": base_name,
        "geometry": _geojson_geom(merged),
        "bounds": list(merged.bounds),
        "parts": features,
        "source": "village",
        "seed_lng": float(centroid.x),
        "seed_lat": float(centroid.y),
    }


def _escape_ogr_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "''")


def _census_code(value: object) -> str:
    """Return a census code like '28' or '535'; empty if value is not numeric."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none"}:
        return ""
    if not re.fullmatch(r"-?\d+(\.0+)?", text):
        return ""
    return str(int(float(text)))


def _pc11_district_names() -> dict[str, str]:
    global _PC11_DISTRICT_NAMES
    if _PC11_DISTRICT_NAMES is None:
        path = Path(__file__).resolve().parent / "data" / "pc11_district_names.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            _PC11_DISTRICT_NAMES = {
                str(k): str(v).strip().lower() for k, v in raw.items() if v
            }
        except Exception as exc:
            logger.warning("Could not load PC11 district names: %s", exc)
            _PC11_DISTRICT_NAMES = {}
    return _PC11_DISTRICT_NAMES


def _village_state_label(props: dict) -> str:
    for key in ("pc11_state_id", "sid", "state"):
        if key not in props:
            continue
        mapped = _PC11_STATE_NAMES.get(_census_code(props.get(key)))
        if mapped:
            return mapped
    raw = _pick_prop(props, _VILLAGE_STATE_KEYS)
    if not raw:
        return ""
    return _PC11_STATE_NAMES.get(_census_code(raw)) or raw.strip()


def _village_district_label(props: dict) -> str:
    names = _pc11_district_names()
    mapped = names.get(_census_code(props.get("pc11_district_id")))
    if mapped:
        return mapped
    raw = _pick_prop(props, _VILLAGE_DISTRICT_KEYS)
    if not raw:
        return ""
    return names.get(_census_code(raw)) or (raw if not _census_code(raw) else "")


def _village_row_to_hit(props: dict, geom=None) -> dict:
    vid = _village_id_str(_pick_prop(props, _VILLAGE_ID_KEYS, ""))
    name = _pick_prop(props, _VILLAGE_NAME_KEYS, "Unnamed village")
    if not vid:
        if geom is not None and not geom.is_empty:
            c = geom.centroid
            vid = f"v:{name}:{c.x:.5f}:{c.y:.5f}"
        else:
            vid = f"v:{name}"
    hit = {
        "id": vid,
        "name": name,
        "district": _village_district_label(props) or None,
        "state": _village_state_label(props) or None,
    }
    if geom is not None and not geom.is_empty:
        hit["bounds"] = list(geom.bounds)
        hit["geometry"] = _geojson_geom(geom)
    return hit


def _village_index_cache_path() -> Path:
    return Path(settings.packages_dir) / _VILLAGE_LOOKUP_FILENAME


def _villages_lookup_s3_key() -> str:
    return f"vector/{_VILLAGE_LOOKUP_FILENAME}"


def _index_centroid_coverage(records: list[dict]) -> float:
    if not records:
        return 0.0
    with_c = sum(1 for r in records if r.get("lng") is not None and r.get("lat") is not None)
    return with_c / len(records)


def _index_state_count(records: list[dict]) -> int:
    """Distinct usable state labels (skips numeric junk like ``0.0``)."""
    states: set[str] = set()
    for row in records:
        raw = str(row.get("state") or "").strip()
        if not raw or raw.lower() in {"0", "0.0", "nan", "none"}:
            continue
        if re.fullmatch(r"-?\d+(\.\d+)?", raw):
            continue
        states.add(raw.lower())
    return len(states)


# Stale pan-India caches from the pre-rename lookup only had ~15 states.
_MIN_VILLAGE_LOOKUP_STATES = 20


def _village_lookup_s3_candidate_keys() -> list[str]:
    """Preferred lookup key first, then legacy villages_lookup.jsonl."""
    keys = [_villages_lookup_s3_key(), f"vector/{_LEGACY_VILLAGE_LOOKUP_FILENAME}"]
    # Preserve order, drop dupes if filenames ever coincide.
    seen: set[str] = set()
    out: list[str] = []
    for key in keys:
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _download_villages_lookup_from_s3(dest: Path) -> bool:
    """Fetch prebuilt lookup from S3 into packages_dir. Returns True on success.

    Tries ``Village_pan_India_lookup.jsonl`` then the legacy ``villages_lookup.jsonl``
    (still present after the pan-India FGB rename). Geometry resolve falls back to
    centroid containment when numeric legacy ids do not match hex FGB ids.
    """
    if not settings.aws_s3_bucket:
        return False
    try:
        import boto3
    except ImportError:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    client = boto3.client("s3", region_name=settings.aws_default_region or None)
    last_exc: Exception | None = None
    for key in _village_lookup_s3_candidate_keys():
        try:
            logger.info("Downloading village lookup s3://%s/%s …", settings.aws_s3_bucket, key)
            client.download_file(settings.aws_s3_bucket, key, str(tmp))
            tmp.replace(dest)
            if dest.is_file() and dest.stat().st_size > 0:
                return True
        except Exception as exc:
            last_exc = exc
            logger.warning("Village lookup S3 download failed for %s: %s", key, exc)
            tmp.unlink(missing_ok=True)
    if last_exc is not None:
        logger.warning("Village lookup S3 download failed: %s", last_exc)
    return False


def _set_village_indexes(records: list[dict]) -> list[dict]:
    global _village_name_index, _village_by_id
    records.sort(key=lambda r: r["name_l"])
    _village_name_index = records
    _village_by_id = {r["id"]: r for r in records if r.get("id")}
    _rebuild_village_lookup_indexes(records)
    return records


def _rebuild_village_lookup_indexes(records: list[dict]) -> None:
    global _village_states_sorted, _village_districts_by_state, _village_by_state_district
    states: set[str] = set()
    districts_by_state: dict[str, set[str]] = {}
    by_sd: dict[tuple[str, str], list[dict]] = {}
    for row in records:
        state_raw = row.get("state")
        district_raw = row.get("district")
        if not state_raw:
            continue
        state_text = str(state_raw).strip()
        # Drop census-code leftovers that leaked into the lookup as labels.
        if not state_text or state_text.lower() in {"0", "0.0", "nan", "none"}:
            continue
        if re.fullmatch(r"-?\d+(\.\d+)?", state_text):
            continue
        states.add(state_text)
        state_key = state_text.lower()
        if not district_raw:
            continue
        district_key = str(district_raw).lower()
        districts_by_state.setdefault(state_key, set()).add(district_raw)
        key = (state_key, district_key)
        # Reference the shared record (was a per-row copy: ~240 MB extra for
        # 842k villages, per worker). list_villages_for_district projects fields.
        by_sd.setdefault(key, []).append(row)
    _village_states_sorted = sorted(states, key=str.lower)
    _village_districts_by_state = {
        s: sorted(ds, key=str.lower) for s, ds in districts_by_state.items()
    }
    _village_by_state_district = by_sd


def warm_state_village_centroids_async(state: str) -> None:
    """Background S3 read so district/village lists stay instant."""
    s = (state or "").strip()
    if not s:
        return
    threading.Thread(
        target=ensure_state_village_centroids,
        args=(s,),
        name=f"village-centroids-{s[:24]}",
        daemon=True,
    ).start()


def _load_village_index_from_cache(path: Path) -> list[dict] | None:
    if not path.is_file():
        return None
    records: list[dict] = []
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                name = str(row.get("name") or "").strip()
                vid = str(row.get("id") or "").strip()
                if not name or not vid:
                    continue
                # Intern repeated strings: ~842k rows share a few hundred
                # state/district values and many common names ("Water Body").
                district = row.get("district") or None
                state = row.get("state") or None
                rec = {
                    "id": vid,
                    "name": sys.intern(name),
                    "name_l": sys.intern(name.lower()),
                    "district": sys.intern(district) if isinstance(district, str) else district,
                    "state": sys.intern(state) if isinstance(state, str) else state,
                }
                if row.get("lng") is not None and row.get("lat") is not None:
                    rec["lng"] = float(row["lng"])
                    rec["lat"] = float(row["lat"])
                records.append(rec)
    except Exception as exc:
        logger.warning("Failed to read village name index cache %s: %s", path, exc)
        return None
    return records or None


def _write_village_index_cache(path: Path, records: list[dict]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for row in records:
                payload = {
                    "id": row["id"],
                    "name": row["name"],
                    "district": row.get("district"),
                    "state": row.get("state"),
                }
                if row.get("lng") is not None and row.get("lat") is not None:
                    payload["lng"] = row["lng"]
                    payload["lat"] = row["lat"]
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        tmp.replace(path)
        logger.info("Wrote village name index cache (%s rows) to %s", len(records), path)
    except Exception as exc:
        logger.warning("Could not write village name index cache: %s", exc)


def _first_present(available: set[str], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        if key in available:
            return key
    return None


def _village_id_str(raw_id: object) -> str:
    if raw_id is None:
        return ""
    text = str(raw_id).strip()
    if not text or text.lower() == "nan":
        return ""
    # Only coerce true numeric codes. Hex FGB ids like "001e0000…" must stay
    # intact — float() would treat them as scientific notation.
    if re.fullmatch(r"-?\d+(\.0+)?", text):
        return str(int(float(text)))
    return text


def _build_village_name_index_from_fgb(source: str | None = None) -> list[dict]:
    """Build lookup via per-state bbox reads (full-file scans fail on this FGB over S3)."""
    _configure_gdal_aws()
    path = source or _villages_vsis3_path()
    logger.info("Building village name index from %s via state bboxes …", path)
    by_id: dict[str, dict] = {}
    t0 = time.time()
    bboxes = list(_STATE_BBOXES.items()) or [("india", _INDIA_BBOX)]
    for state_key, bbox in bboxes:
        state_t0 = time.time()
        try:
            table, geom_col = _read_bbox_extent(
                path, bbox[0], bbox[1], bbox[2], bbox[3], pad=0.05
            )
        except Exception as exc:
            logger.warning("Village index skip %s: %s", state_key, exc)
            continue
        geoms = table.column(geom_col) if geom_col in table.column_names else None
        added = 0
        for i in range(table.num_rows):
            try:
                props = _row_props(table, i)
            except Exception:
                continue
            name = _pick_prop(props, _VILLAGE_NAME_KEYS)
            if not name or name.lower() == "nan":
                continue
            vid = _village_id_str(_pick_prop(props, _VILLAGE_ID_KEYS))
            if not vid or vid in by_id:
                continue
            rec = {
                "id": vid,
                "name": name,
                "name_l": name.lower(),
                "district": _village_district_label(props) or None,
                "state": _village_state_label(props) or state_key,
            }
            if geoms is not None:
                try:
                    geom = _geom_from_cell(geoms[i].as_py())
                except Exception:
                    geom = None
                if geom is not None and not geom.is_empty:
                    c = geom.centroid
                    rec["lng"] = float(c.x)
                    rec["lat"] = float(c.y)
            by_id[vid] = rec
            added += 1
        logger.info(
            "Village index %s: +%s rows, %s unique (%.1fs)",
            state_key,
            added,
            len(by_id),
            time.time() - state_t0,
        )
    records = list(by_id.values())
    logger.info(
        "Village name index ready (%s rows) in %.1fs",
        len(records),
        time.time() - t0,
    )
    return records


def _schedule_village_index_rebuild() -> None:
    """Kick a one-shot background FGB rebuild; never block the request path.

    Caller may already hold ``_village_index_lock`` — do not re-acquire it here.
    """
    global _village_index_rebuild_started
    if _village_index_rebuild_started:
        return
    _village_index_rebuild_started = True

    def _run() -> None:
        global _village_index_rebuild_started
        try:
            logger.warning(
                "Building village name index from FGB in background "
                "(missing prebuilt %s) …",
                _VILLAGE_LOOKUP_FILENAME,
            )
            ensure_village_name_index(force_rebuild=True)
        except Exception as exc:
            logger.warning("Background village index rebuild failed: %s", exc)
            _village_index_rebuild_started = False

    threading.Thread(target=_run, name="village-index-rebuild", daemon=True).start()


def ensure_village_name_index(*, force_rebuild: bool = False) -> list[dict]:
    """Load national village lookup (id/name/state/district + centroids when available).

    Preference order:
      1. In-memory
      2. Local packages_dir/Village_pan_India_lookup.jsonl (or legacy villages_lookup.jsonl)
      3. Download from S3 (new key, then legacy villages_lookup.jsonl)
      4. Background rebuild from Village_pan_India.fgb (request path does not wait)
    """
    global _village_name_index
    if _village_name_index is not None and not force_rebuild:
        return _village_name_index
    with _village_index_lock:
        if _village_name_index is not None and not force_rebuild:
            return _village_name_index

        lookup_path = _village_index_cache_path()
        legacy_path = Path(settings.packages_dir) / _LEGACY_VILLAGE_LOOKUP_FILENAME

        if not force_rebuild:
            cached = _load_village_index_from_cache(lookup_path)
            if cached is None:
                cached = _load_village_index_from_cache(legacy_path)
                if cached is not None:
                    logger.info(
                        "Loaded legacy village index from %s (%s rows)",
                        legacy_path.name,
                        len(cached),
                    )
            if cached is not None:
                coverage = _index_centroid_coverage(cached)
                states_n = _index_state_count(cached)
                # Old villages_lookup.jsonl (~15 states) was copied to the pan-India
                # key; keep refreshing from S3 until the disk cache is national.
                need_upgrade = coverage < 0.5 or states_n < _MIN_VILLAGE_LOOKUP_STATES
                if need_upgrade and _download_villages_lookup_from_s3(lookup_path):
                    upgraded = _load_village_index_from_cache(lookup_path)
                    if upgraded is not None:
                        up_states = _index_state_count(upgraded)
                        up_cov = _index_centroid_coverage(upgraded)
                        if up_states > states_n or (up_cov >= 0.5 and up_cov > coverage):
                            logger.info(
                                "Upgraded village lookup from S3 (%s rows, %s states, %.0f%% centroids)",
                                len(upgraded),
                                up_states,
                                100 * up_cov,
                            )
                            return _set_village_indexes(upgraded)
                logger.info(
                    "Loaded village index from cache (%s rows, %s states, %.0f%% centroids)",
                    len(cached),
                    states_n,
                    100 * coverage,
                )
                return _set_village_indexes(cached)

            if _download_villages_lookup_from_s3(lookup_path):
                cached = _load_village_index_from_cache(lookup_path)
                if cached is not None:
                    logger.info(
                        "Loaded village lookup from S3 (%s rows, %.0f%% centroids)",
                        len(cached),
                        100 * _index_centroid_coverage(cached),
                    )
                    return _set_village_indexes(cached)

            # Missing prebuilt lookup: do not block API behind a multi-minute FGB rebuild.
            _schedule_village_index_rebuild()
            raise RuntimeError(
                f"Village lookup not ready ({_VILLAGE_LOOKUP_FILENAME} missing). "
                "Background rebuild started — retry shortly, or run "
                "`python scripts/build_village_lookup.py --upload`."
            )

        records = _build_village_name_index_from_fgb()
        _write_village_index_cache(lookup_path, records)
        if _index_centroid_coverage(records) < 0.5:
            logger.warning(
                "Village index has no centroids — run "
                "`python scripts/build_village_lookup.py --upload` for fast dropdowns "
                "and map-click-style village resolve."
            )
        return _set_village_indexes(records)


def warm_village_name_index() -> None:
    """Best-effort background warm so the first typeahead is instant."""
    try:
        ensure_village_name_index()
    except Exception as exc:
        logger.warning("Village name index warm failed: %s", exc)


def ensure_state_village_centroids(state: str) -> None:
    """Spatial-read one state bbox and attach centroids to the in-memory index.

    No-op when the prebuilt lookup already has centroids for this state.
    """
    s = (state or "").strip().lower()
    if not s:
        return
    if s in _enriched_states:
        return
    with _enrich_lock:
        if s in _enriched_states:
            return
        ensure_village_name_index()
        if _village_by_id is None:
            return
        # Prebuilt lookup already has centroids — do not re-hit S3 on dropdown/select.
        state_rows = [
            r
            for r in (_village_name_index or [])
            if str(r.get("state") or "").strip().lower() == s
        ]
        if state_rows and _index_centroid_coverage(state_rows) >= 0.8:
            _enriched_states.add(s)
            return
        bbox = _STATE_BBOXES.get(s, _INDIA_BBOX)
        _configure_gdal_aws()
        path = _villages_vsis3_path()
        logger.info("Enriching village centroids for state=%s bbox=%s", s, bbox)
        t0 = time.time()
        try:
            table, geom_col = _read_bbox_extent(path, bbox[0], bbox[1], bbox[2], bbox[3], pad=0.05)
        except Exception as exc:
            logger.warning("Centroid enrich failed for %s: %s", s, exc)
            return
        geoms = table.column(geom_col) if geom_col in table.column_names else None
        updated = 0
        for i in range(table.num_rows):
            props = _row_props(table, i)
            vid = _village_id_str(_pick_prop(props, _VILLAGE_ID_KEYS))
            if not vid:
                continue
            rec = _village_by_id.get(vid)
            if rec is None or geoms is None:
                continue
            geom = _geom_from_cell(geoms[i].as_py())
            if geom is None or geom.is_empty:
                continue
            c = geom.centroid
            rec["lng"] = float(c.x)
            rec["lat"] = float(c.y)
            updated += 1
        _enriched_states.add(s)
        logger.info(
            "Enriched %s village centroids for %s in %.1fs",
            updated,
            s,
            time.time() - t0,
        )


def _village_record_by_id(village_id: str) -> dict | None:
    ensure_village_name_index()
    if _village_by_id is None:
        return None
    return _village_by_id.get(str(village_id).strip())


def search_villages(
    query: str,
    *,
    limit: int = 20,
    bbox: tuple[float, float, float, float] | None = None,
) -> list[dict]:
    """National typeahead against a cached name index (village boundaries FGB).

    Requires at least 4 characters. ``bbox`` is ignored (kept for API compat).
    Geometry is loaded later via ``village_geometry_by_id`` on select.
    """
    del bbox  # national index search; bbox no longer required
    q = (query or "").strip()
    if len(q) < _MIN_VILLAGE_QUERY_LEN:
        return []
    limit = max(1, min(int(limit), 50))
    q_lower = q.lower()

    try:
        index = ensure_village_name_index()
    except Exception as exc:
        logger.warning("Village search index unavailable: %s", exc)
        raise ValueError(f"Village search failed: {exc}") from exc

    starts: list[dict] = []
    contains: list[dict] = []
    first = q_lower[0]
    pool = [r for r in index if r["name_l"] and r["name_l"][0] == first]
    if not pool:
        pool = index

    for row in pool:
        name_l = row["name_l"]
        if q_lower not in name_l:
            continue
        hit = {
            "id": row["id"],
            "name": row["name"],
            "district": row.get("district"),
            "state": row.get("state"),
        }
        if name_l.startswith(q_lower):
            starts.append(hit)
            if len(starts) >= limit:
                return starts
        else:
            contains.append(hit)
            if len(starts) + len(contains) >= limit * 3:
                break

    return (starts + contains)[:limit]


def _village_id_matches(props: dict, vid: str) -> bool:
    for key in _VILLAGE_ID_KEYS:
        if key not in props or props[key] in (None, ""):
            continue
        raw = props[key]
        if _village_id_str(raw) == vid or str(raw).strip() == vid:
            return True
    return False


def village_geometry_by_id(village_id: str) -> tuple[Any, dict]:
    """Load a village polygon by id using centroid-scoped S3 range reads.

    Each FGB bbox read is time-boxed. If the pan-India FGB is unreachable within
    budget but the lookup has a centroid, return a small buffer so watershed
    resolve still works (outline is approximate).
    """
    vid = (village_id or "").strip()
    if not vid:
        raise ValueError("village_id is required")

    _configure_gdal_aws()
    path = _villages_vsis3_path()

    syn = re.match(r"^v:(.+):(-?\d+\.\d+):(-?\d+\.\d+)$", vid)
    if syn:
        lng, lat = float(syn.group(2)), float(syn.group(3))
        point = Point(lng, lat)
        for pad in (0.02, 0.08, 0.15):
            try:
                table, geom_col = _read_bbox_timed(path, lng, lat, pad)
            except Exception as exc:
                logger.warning("Village synthetic bbox read failed pad=%s: %s", pad, exc)
                continue
            geom, props = _find_containing(table, geom_col, point)
            if geom is None:
                geom, props = _find_intersecting(table, geom_col, point.buffer(0.005))
            if geom is not None and props is not None:
                return geom, props
        raise ValueError(f"Village not found for id {vid}")

    # Preferred path: centroid from name index → small spatial read (seconds, not minutes)
    meta = _village_record_by_id(vid)
    # Do not call ensure_state_village_centroids here — a full-state FGB enrich can
    # hang past Cloudflare's budget and 502 the picker.

    if meta and meta.get("lng") is not None and meta.get("lat") is not None:
        lng = float(meta["lng"])
        lat = float(meta["lat"])
        point = Point(lng, lat)
        last_exc: Exception | None = None
        for pad in (0.015, 0.04, 0.1):
            try:
                table, geom_col = _read_bbox_timed(path, lng, lat, pad)
            except Exception as exc:
                last_exc = exc
                logger.warning("Village bbox read failed pad=%s: %s", pad, exc)
                continue
            # Prefer point-in-polygon first (fast); id scan only on the small pad.
            geom, props = _find_containing(table, geom_col, point)
            if geom is not None and props is not None:
                return geom, props
            geoms = table.column(geom_col) if geom_col in table.column_names else None
            if geoms is None:
                continue
            # Cap id scan — dense pads can have tens of thousands of villages.
            limit = min(table.num_rows, 4000)
            for i in range(limit):
                props = _row_props(table, i)
                if not _village_id_matches(props, vid):
                    continue
                geom = _geom_from_cell(geoms[i].as_py())
                if geom is None or geom.is_empty:
                    continue
                return geom, props
        # FGB unavailable / timed out — still resolve basins from a centroid buffer.
        logger.warning(
            "Village FGB outline unavailable for id=%s near (%.5f, %.5f); "
            "using centroid buffer (%s)",
            vid,
            lng,
            lat,
            last_exc,
        )
        props = {
            "name": meta.get("name") or "Village",
            "id": vid,
            "district": meta.get("district"),
            "state": meta.get("state"),
        }
        return point.buffer(_VILLAGE_CENTROID_FALLBACK_DEG), props

    raise ValueError(
        f"Village location unknown for id {vid} — pick the state again to load locations, then retry"
    )


def resolve_village_from_point(lng: float, lat: float) -> dict:
    """Map/geocode point → village polygon from configured FGB → L12 union clip.

    Same output shape as ``resolve_village_watersheds`` (village outline + parts).
    Uses the village layer from catalog/S3 (``Village_pan_India.fgb``), not the
    name-index dropdown lookup that can be stale on beta.
    """
    t0 = time.monotonic()
    village_geom, props = village_containing_point(lng, lat, quick=False)
    village_name = _pick_prop(props, _VILLAGE_NAME_KEYS) or None
    village_id = _village_id_str(
        props.get("id")
        or props.get("fid")
        or props.get("FID")
        or props.get("OBJECTID")
        or props.get("vlcode")
    ) or None

    parts = watersheds_intersecting(village_geom)
    result = union_geometries(parts, village_name=village_name)
    result["village_geometry"] = _geojson_geom(_simplify_for_preview(village_geom))
    result["village_name"] = village_name
    result["village_id"] = village_id
    # Keep the searched/clicked point as seed (not the union centroid).
    result["seed_lng"] = float(lng)
    result["seed_lat"] = float(lat)
    result["source"] = "village"
    logger.info(
        "Village-from-point (%.5f, %.5f) name=%s parts=%s in %.2fs",
        lng,
        lat,
        village_name,
        len(parts),
        time.monotonic() - t0,
    )
    return result


def resolve_village_watersheds(
    *,
    village_id: str | None = None,
    geometry: dict | None = None,
) -> dict:
    """Village polygon → intersecting Level-12 basins → union clip preview."""
    cache_key = (village_id or "").strip() or None
    if cache_key and geometry is None:
        with _village_resolve_lock:
            hit = _village_resolve_cache.get(cache_key)
        if hit is not None:
            ts, payload = hit
            if (time.monotonic() - ts) < _VILLAGE_RESOLVE_TTL_S:
                logger.info("Village watershed resolve cache hit id=%s", cache_key)
                return payload

    t0 = time.monotonic()
    village_name = None
    village_geom_geojson = None
    if geometry is not None:
        village_geom = parse_geojson_polygon(geometry)
        village_geom_geojson = _geojson_geom(_simplify_for_preview(village_geom))
    elif village_id:
        village_geom, props = village_geometry_by_id(village_id)
        village_name = _pick_prop(props, _VILLAGE_NAME_KEYS) or None
        village_geom_geojson = _geojson_geom(_simplify_for_preview(village_geom))
    else:
        raise ValueError("Provide village_id or geometry")

    parts = watersheds_intersecting(village_geom)
    result = union_geometries(parts, village_name=village_name)
    result["village_geometry"] = village_geom_geojson
    result["village_name"] = village_name
    # Client snapshots geometry as the "all" choice — avoid duplicating large polygons
    # in the JSON body (was doubling response size / parse time).
    logger.info(
        "Village watershed resolve id=%s parts=%s in %.2fs",
        cache_key or "geometry",
        len(parts),
        time.monotonic() - t0,
    )

    if cache_key and geometry is None:
        with _village_resolve_lock:
            _village_resolve_cache[cache_key] = (time.monotonic(), result)
            # Bound memory if many villages are probed in one process.
            if len(_village_resolve_cache) > 256:
                oldest = sorted(_village_resolve_cache.items(), key=lambda kv: kv[1][0])[:64]
                for key, _ in oldest:
                    _village_resolve_cache.pop(key, None)

    return result


def list_village_states() -> list[str]:
    ensure_village_name_index()
    return list(_village_states_sorted)


def list_village_districts(state: str) -> list[str]:
    s = (state or "").strip().lower()
    if not s:
        raise ValueError("state is required")
    ensure_village_name_index()
    # Kick warm early so by-district rarely blocks on first open.
    warm_state_village_centroids_async(state)
    return list(_village_districts_by_state.get(s, []))


def _norm_place_token(value: str) -> str:
    """Normalize state/district strings for fuzzy matching (Tiruvallur ↔ Thiruvallur)."""
    s = (value or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "", s)
    # Common Tamil Nadu / census spelling variants
    s = s.replace("thiru", "tiru")
    s = s.replace("kanchee", "kanchi")
    s = s.replace("puducherry", "pondicherry")
    return s


def _resolve_district_bucket_key(state_key: str, district: str) -> tuple[str, str] | None:
    """Return (state_key, district_key) for village lookup, with fuzzy district match."""
    d_raw = (district or "").strip()
    if not state_key or not d_raw:
        return None
    d_key = d_raw.lower()
    if (state_key, d_key) in _village_by_state_district:
        return state_key, d_key

    target = _norm_place_token(d_raw)
    if not target:
        return None
    for cand in _village_districts_by_state.get(state_key, []):
        if _norm_place_token(cand) == target:
            return state_key, str(cand).lower()
    # Partial contains either way (e.g. "thiruvallur district")
    for cand in _village_districts_by_state.get(state_key, []):
        cn = _norm_place_token(cand)
        if target in cn or cn in target:
            return state_key, str(cand).lower()
    return None


def list_villages_for_district(
    state: str,
    district: str,
    *,
    q: str = "",
    limit: int | None = None,
) -> list[dict]:
    s = (state or "").strip().lower()
    d = (district or "").strip().lower()
    if not s or not d:
        raise ValueError("state and district are required")
    ensure_village_name_index()
    # Dropdown must stay instant — use prebuilt lookup only (no live S3 enrich).
    q_lower = (q or "").strip().lower()

    resolved = _resolve_district_bucket_key(s, d)
    rows = list(_village_by_state_district.get(resolved, [])) if resolved else []
    if not rows:
        # Last resort: scan index for fuzzy state+district (handles odd casing/spacing).
        target_state = _norm_place_token(s)
        target_district = _norm_place_token(d)
        index = _village_name_index or []
        rows = []
        seen: set[str] = set()
        for row in index:
            if _norm_place_token(str(row.get("state") or "")) != target_state:
                continue
            if _norm_place_token(str(row.get("district") or "")) != target_district:
                continue
            rid = str(row.get("id") or "")
            if not rid or rid in seen:
                continue
            seen.add(rid)
            rows.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "district": row.get("district"),
                    "state": row.get("state"),
                }
            )

    # Deduplicate identical census ids while preserving order
    deduped: list[dict] = []
    seen_ids: set[str] = set()
    for row in rows:
        rid = str(row.get("id") or "")
        if rid in seen_ids:
            continue
        seen_ids.add(rid)
        deduped.append(row)
    rows = deduped

    if q_lower:
        rows = [r for r in rows if q_lower in str(r.get("name") or "").lower()]
    rows.sort(key=lambda r: str(r.get("name") or "").lower())
    if limit is not None:
        rows = rows[: max(1, min(int(limit), 10_000))]
    # Index buckets hold shared full records — return only the public fields,
    # and never hand out (mutable) index rows.
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "district": r.get("district"),
            "state": (str(r.get("state")).strip() or None) if r.get("state") else None,
        }
        for r in rows
    ]
