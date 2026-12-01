"""Real Satellite Catalogue & Weather Acquisition + 6-State 2015 Archive Completeness (ASMAE V4.2-B / V4.2-C).

Provides:
  1. ``CopernicusCDSECatalogueClient``: queries the public Copernicus Data Space Ecosystem
     (CDSE) STAC search API (``https://catalogue.dataspace.copernicus.eu/stac/search``) for
     ``sentinel-2-l2a`` and ``sentinel-1-grd`` intersecting a plot's GeoJSON bounding box,
     with full pagination, timeout handling, and injectable ``http_post_fn`` for deterministic
     offline testing.
  2. ``OpenMeteoERA5RefreshClient``: fetches daily meteorological reanalysis variables
     (``temperature_2m_max``, ``temperature_2m_min``, ``precipitation_sum``,
     ``et0_fao_evapotranspiration``) from the Open-Meteo ERA5 Archive API
     (``https://archive-api.open-meteo.com/v1/archive``), stamping every record with strict
     causal ``available_at`` incorporating the 5-day ERA5 publication lag (``+5d`` at
     ``00:00:00Z``) to satisfy P1-04 fail-closed causal weather availability.
  3. ``reconcile_historical_archive_completeness``: reconciles canonical worldline events,
     local ``.SAFE`` / scene directories, rejected scenes, and provider STAC catalog results
     into the 6-state completeness taxonomy and 5-way gap diagnostics from 2015 onward.
  4. ``SatelliteCatalogueAcquisitionAdapter``: conforms to ``ObservationAcquisitionAdapter``
     and never misrepresents local directory scanning as live external satellite download.
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

# ---------------------------------------------------------------------------
# Exact 6-State Archive Completeness Constants & Contract Version
# ---------------------------------------------------------------------------

ARCHIVE_STATUS_AVAILABLE_AND_ASSIMILATED = "available_and_assimilated"
ARCHIVE_STATUS_AVAILABLE_BUT_REJECTED = "available_but_rejected"
ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED = "available_but_not_downloaded"
ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED = "downloaded_but_not_processed"
ARCHIVE_STATUS_UNAVAILABLE_FROM_PROVIDER = "unavailable_from_provider"
ARCHIVE_STATUS_UNKNOWN_AVAILABILITY = "unknown_availability"

ARCHIVE_STATUS_TAXONOMY: Tuple[str, ...] = (
    ARCHIVE_STATUS_AVAILABLE_AND_ASSIMILATED,
    ARCHIVE_STATUS_AVAILABLE_BUT_REJECTED,
    ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED,
    ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED,
    ARCHIVE_STATUS_UNAVAILABLE_FROM_PROVIDER,
    ARCHIVE_STATUS_UNKNOWN_AVAILABILITY,
)

GAP_CLASS_ACQUISITION_BACKLOG = "acquisition_backlog"
GAP_CLASS_PROCESSING_BACKLOG = "processing_backlog"
GAP_CLASS_QUALITY_REJECTION_GAP = "quality_rejection_gap"
GAP_CLASS_UNAVAILABLE_FROM_PROVIDER = "unavailable_from_provider"
GAP_CLASS_UNKNOWN_AVAILABILITY = "unknown_availability"

RECONCILIATION_CONTRACT_VERSION = "asmae_archive_completeness_v4_2"

COPERNICUS_CDSE_STAC_SEARCH_URL = "https://catalogue.dataspace.copernicus.eu/stac/search"
DEFAULT_CDSE_COLLECTIONS: Tuple[str, ...] = ("sentinel-2-l2a", "sentinel-1-grd")
DEFAULT_ARCHIVE_START_DATE = "2015-06-23"  # Sentinel-2A launch date

OPEN_METEO_ERA5_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
OPEN_METEO_ERA5_DAILY_VARIABLES: Tuple[str, ...] = (
    "temperature_2m_max",
    "temperature_2m_min",
    "precipitation_sum",
    "et0_fao_evapotranspiration",
)
ERA5_PUBLICATION_LAG_DAYS = 5

_SAFE_DATETIME_RE = re.compile(r"(20\d{2})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})")
_COMPACT_DATE_RE = re.compile(r"(20\d{2})(\d{2})(\d{2})")
_ISO_DATE_RE = re.compile(r"(20\d{2})-(\d{2})-(\d{2})")


# ---------------------------------------------------------------------------
# Helpers: Dates, GeoJSON BBox / Centroid, Scene Normalization, HTTP
# ---------------------------------------------------------------------------

def _parse_utc_datetime(raw: Any) -> Optional[datetime]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, date):
        return datetime(raw.year, raw.month, raw.day, tzinfo=timezone.utc)
    txt = str(raw).strip()
    if not txt:
        return None
    if len(txt) == 10 and txt[4] == "-" and txt[7] == "-":
        txt = f"{txt}T00:00:00+00:00"
    elif txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
        return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _parse_iso_date(raw: Any) -> Optional[date]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc).date() if raw.tzinfo is not None else raw.date()
    if isinstance(raw, date):
        return raw
    txt = str(raw).strip()
    if not txt:
        return None
    if len(txt) >= 10:
        try:
            return date.fromisoformat(txt[:10])
        except ValueError:
            pass
    dt = _parse_utc_datetime(txt)
    return dt.date() if dt is not None else None


def _infer_datetime_from_name(name: str) -> Optional[str]:
    txt = str(name or "").strip()
    if not txt:
        return None
    m = _SAFE_DATETIME_RE.search(txt)
    if m:
        yr, mo, dy, hh, mm, ss = m.groups()
        try:
            dt = datetime(int(yr), int(mo), int(dy), int(hh), int(mm), int(ss), tzinfo=timezone.utc)
            return dt.isoformat().replace("+00:00", "Z")
        except ValueError:
            pass
    m_iso = _ISO_DATE_RE.search(txt)
    if m_iso:
        yr, mo, dy = m_iso.groups()
        try:
            d = date(int(yr), int(mo), int(dy))
            return f"{d.isoformat()}T00:00:00Z"
        except ValueError:
            pass
    m_c = _COMPACT_DATE_RE.search(txt)
    if m_c:
        yr, mo, dy = m_c.groups()
        try:
            d = date(int(yr), int(mo), int(dy))
            return f"{d.isoformat()}T00:00:00Z"
        except ValueError:
            pass
    return None


def _normalize_sensor(raw_sensor: Any = None, raw_collection: Any = None, scene_id: str = "") -> str:
    combined = f"{raw_sensor or ''} {raw_collection or ''} {scene_id or ''}".strip().lower()
    if "sentinel-2" in combined or "sentinel2" in combined or "s2a_" in combined or "s2b_" in combined or "s2c_" in combined or "s2_" in combined or "msi" in combined:
        return "sentinel2"
    if "sentinel-1" in combined or "sentinel1" in combined or "s1a_" in combined or "s1b_" in combined or "s1c_" in combined or "s1_" in combined or "grd" in combined or "sar" in combined:
        return "sentinel1"
    if raw_sensor:
        return str(raw_sensor).strip().lower()
    return "unknown"


def _canonical_scene_key(raw: Any) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    if txt.upper().endswith(".SAFE"):
        txt = txt[:-5]
    return txt.lower()


def _finite_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _iter_geojson_positions(obj: Any) -> Iterable[Tuple[float, float]]:
    if isinstance(obj, Mapping):
        if "geometry" in obj and obj["geometry"] is not None:
            yield from _iter_geojson_positions(obj["geometry"])
            return
        if "features" in obj and isinstance(obj["features"], Sequence):
            for feat in obj["features"]:
                yield from _iter_geojson_positions(feat)
            return
        if "geometries" in obj and isinstance(obj["geometries"], Sequence):
            for geom in obj["geometries"]:
                yield from _iter_geojson_positions(geom)
            return
        if "coordinates" in obj:
            yield from _iter_geojson_positions(obj["coordinates"])
            return
        if "bbox" in obj and isinstance(obj["bbox"], Sequence) and len(obj["bbox"]) >= 4:
            b = obj["bbox"]
            yield (float(b[0]), float(b[1]))
            yield (float(b[2]), float(b[3]))
            return
    elif isinstance(obj, (list, tuple)):
        if len(obj) >= 2 and isinstance(obj[0], (int, float)) and isinstance(obj[1], (int, float)):
            yield (float(obj[0]), float(obj[1]))
        else:
            for item in obj:
                yield from _iter_geojson_positions(item)


def extract_geojson_bbox(polygon_geojson: Any) -> List[float]:
    """Extract ``[min_lon, min_lat, max_lon, max_lat]`` from GeoJSON geometry/feature/bbox."""
    if (
        isinstance(polygon_geojson, (list, tuple))
        and len(polygon_geojson) == 4
        and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in polygon_geojson)
    ):
        min_lon, min_lat, max_lon, max_lat = [float(v) for v in polygon_geojson]
        return [min(min_lon, max_lon), min(min_lat, max_lat), max(min_lon, max_lon), max(min_lat, max_lat)]

    pts = [
        (lon, lat)
        for lon, lat in _iter_geojson_positions(polygon_geojson)
        if math.isfinite(lon) and math.isfinite(lat)
    ]
    if not pts:
        raise ValueError("polygon_geojson_missing_valid_coordinates")
    lons = [p[0] for p in pts]
    lats = [p[1] for p in pts]
    return [min(lons), min(lats), max(lons), max(lats)]


def extract_geojson_centroid(polygon_geojson: Any) -> Tuple[float, float]:
    """Return ``(latitude, longitude)`` centroid of GeoJSON bbox."""
    min_lon, min_lat, max_lon, max_lat = extract_geojson_bbox(polygon_geojson)
    return ((min_lat + max_lat) / 2.0, (min_lon + max_lon) / 2.0)


def _default_http_post_json(url: str, payload: Mapping[str, Any], timeout_seconds: float) -> Dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/geo+json, application/json",
            "User-Agent": "AgriWise-ASMAE-V4.2/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=float(timeout_seconds)) as resp:
        raw = resp.read().decode("utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("stac_response_not_json_object")
    return parsed


def _default_http_get_json(url: str, params: Mapping[str, Any], timeout_seconds: float) -> Dict[str, Any]:
    full_url = url
    if params:
        qs = urllib.parse.urlencode(params)
        sep = "&" if "?" in url else "?"
        full_url = f"{url}{sep}{qs}"
    req = urllib.request.Request(
        url=full_url,
        headers={
            "Accept": "application/json",
            "User-Agent": "AgriWise-ASMAE-V4.2/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=float(timeout_seconds)) as resp:
        raw = resp.read().decode("utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("weather_response_not_json_object")
    return parsed


def _invoke_http_post(
    fn: Callable[..., Any],
    url: str,
    payload: Dict[str, Any],
    timeout_seconds: float,
) -> Mapping[str, Any]:
    sig = inspect.signature(fn)
    params = list(sig.parameters.values())
    has_varargs = any(p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD) for p in params)
    if has_varargs or len(params) >= 3:
        return fn(url, payload, timeout_seconds)
    return fn(url, payload)


def _invoke_http_get(
    fn: Callable[..., Any],
    url: str,
    params_dict: Dict[str, Any],
    timeout_seconds: float,
) -> Mapping[str, Any]:
    sig = inspect.signature(fn)
    params = list(sig.parameters.values())
    has_varargs = any(p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD) for p in params)
    if has_varargs or len(params) >= 3:
        return fn(url, params_dict, timeout_seconds)
    if len(params) == 2:
        return fn(url, params_dict)
    qs = urllib.parse.urlencode(params_dict)
    sep = "&" if "?" in url else "?"
    return fn(f"{url}{sep}{qs}" if qs else url)


# ---------------------------------------------------------------------------
# 1. Copernicus CDSE Public STAC Catalogue Client
# ---------------------------------------------------------------------------

class CopernicusCDSECatalogueClient:
    """Client for the real public Copernicus Data Space Ecosystem (CDSE) STAC search API.

    Queries ``sentinel-2-l2a`` and ``sentinel-1-grd`` intersecting a plot's GeoJSON bbox
    with pagination, timeout handling, and injectable ``http_post_fn`` for offline testing.
    """

    provider: str = "copernicus_cdse_stac"

    def __init__(
        self,
        *,
        stac_search_url: str = COPERNICUS_CDSE_STAC_SEARCH_URL,
        collections: Sequence[str] = DEFAULT_CDSE_COLLECTIONS,
        timeout_seconds: float = 30.0,
        page_limit: int = 100,
        max_pages: int = 25,
        http_post_fn: Optional[Callable[..., Mapping[str, Any]]] = None,
    ) -> None:
        self.stac_search_url = str(stac_search_url).strip() or COPERNICUS_CDSE_STAC_SEARCH_URL
        self.collections = tuple(str(c).strip() for c in (collections or DEFAULT_CDSE_COLLECTIONS) if str(c).strip())
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.page_limit = max(1, int(page_limit))
        self.max_pages = max(1, int(max_pages))
        self._http_post_fn = http_post_fn or _default_http_post_json

    @staticmethod
    def _normalize_stac_item(feature: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(feature, Mapping):
            return None
        props = feature.get("properties") if isinstance(feature.get("properties"), Mapping) else {}
        raw_id = str(feature.get("id") or props.get("title") or "").strip()
        provider_product_id = str(
            props.get("productIdentifier")
            or props.get("product_id")
            or props.get("s2:product_uri")
            or raw_id
        ).strip()
        scene_id = raw_id or provider_product_id
        if not scene_id:
            return None

        collection = str(feature.get("collection") or props.get("collection") or "").strip()
        platform = str(props.get("platform") or props.get("constellation") or "").strip()
        sensor = _normalize_sensor(platform, collection, scene_id)
        if not collection:
            if sensor == "sentinel2":
                collection = "sentinel-2-l2a"
            elif sensor == "sentinel1":
                collection = "sentinel-1-grd"

        acq_raw = (
            props.get("datetime")
            or props.get("start_datetime")
            or feature.get("acquisition_datetime")
            or _infer_datetime_from_name(scene_id)
        )
        acq_dt = _parse_utc_datetime(acq_raw)
        acq_iso = acq_dt.isoformat().replace("+00:00", "Z") if acq_dt is not None else None

        cloud_cover = _finite_float(
            props.get("eo:cloud_cover")
            if props.get("eo:cloud_cover") is not None
            else props.get("cloudCover")
        )

        return {
            "scene_id": scene_id,
            "provider_product_id": provider_product_id or scene_id,
            "sensor": sensor,
            "acquisition_datetime": acq_iso,
            "cloud_cover": cloud_cover,
            "collection": collection,
        }

    @staticmethod
    def _resolve_next_request(
        response: Mapping[str, Any],
        current_url: str,
        current_payload: Dict[str, Any],
        current_page: int,
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        links = response.get("links")
        if isinstance(links, Sequence) and not isinstance(links, (str, bytes)):
            for link in links:
                if not isinstance(link, Mapping):
                    continue
                if str(link.get("rel") or "").strip().lower() != "next":
                    continue
                next_url = str(link.get("href") or current_url).strip() or current_url
                body = link.get("body")
                if isinstance(body, Mapping):
                    merge = bool(link.get("merge", True))
                    next_payload = dict(current_payload) if merge else {}
                    next_payload.update(dict(body))
                    return next_url, next_payload
                # Extract token/page query params if present on href
                parsed = urllib.parse.urlsplit(next_url)
                qs = urllib.parse.parse_qs(parsed.query)
                next_payload = dict(current_payload)
                if "token" in qs and qs["token"]:
                    next_payload["token"] = qs["token"][0]
                elif "next" in qs and qs["next"]:
                    next_payload["next"] = qs["next"][0]
                elif "page" in qs and qs["page"]:
                    try:
                        next_payload["page"] = int(qs["page"][0])
                    except ValueError:
                        next_payload["page"] = current_page + 1
                else:
                    next_payload["page"] = current_page + 1
                return next_url, next_payload

        # Fallback explicit token / page fields on STAC search response
        for token_key in ("next", "next_token", "token"):
            tok = response.get(token_key)
            if isinstance(tok, str) and tok.strip():
                next_payload = dict(current_payload)
                next_payload[token_key] = tok.strip()
                return current_url, next_payload
        next_page = response.get("next_page")
        if isinstance(next_page, int) and next_page > current_page:
            next_payload = dict(current_payload)
            next_payload["page"] = next_page
            return current_url, next_payload
        return None

    def search_plot_archive(
        self,
        polygon_geojson: Any,
        *,
        start_date: str = DEFAULT_ARCHIVE_START_DATE,
        end_date: Optional[str] = None,
        collections: Optional[Sequence[str]] = None,
        max_pages: Optional[int] = None,
        page_limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Query CDSE STAC search across paginated results for the plot bounding box."""
        start_d = _parse_iso_date(start_date) or date.fromisoformat(DEFAULT_ARCHIVE_START_DATE)
        end_d = _parse_iso_date(end_date) if end_date is not None else datetime.now(timezone.utc).date()
        if end_d is None:
            end_d = datetime.now(timezone.utc).date()
        start_str = start_d.isoformat()
        end_str = end_d.isoformat()
        eff_collections = tuple(collections) if collections is not None else self.collections
        eff_max_pages = max(1, int(max_pages)) if max_pages is not None else self.max_pages
        eff_page_limit = max(1, int(page_limit)) if page_limit is not None else self.page_limit

        bbox: Optional[List[float]] = None
        pages_fetched = 0
        try:
            bbox = extract_geojson_bbox(polygon_geojson)
            if end_d < start_d:
                raise ValueError(f"end_date ({end_str}) precedes start_date ({start_str})")

            req_url = self.stac_search_url
            req_payload: Dict[str, Any] = {
                "collections": list(eff_collections),
                "bbox": bbox,
                "datetime": f"{start_str}T00:00:00Z/{end_str}T23:59:59Z",
                "limit": eff_page_limit,
            }

            items_by_key: Dict[str, Dict[str, Any]] = {}
            seen_cursors: Set[str] = set()
            truncated_by_max_pages = False

            while pages_fetched < eff_max_pages:
                cursor_sig = json.dumps({"url": req_url, "payload": req_payload}, sort_keys=True)
                if cursor_sig in seen_cursors:
                    break
                seen_cursors.add(cursor_sig)

                response = _invoke_http_post(
                    self._http_post_fn,
                    req_url,
                    dict(req_payload),
                    self.timeout_seconds,
                )
                if not isinstance(response, Mapping):
                    raise ValueError("stac_search_response_must_be_mapping")
                pages_fetched += 1

                features = response.get("features")
                if features is None:
                    features = response.get("items") or []
                if not isinstance(features, Sequence) or isinstance(features, (str, bytes)):
                    raise ValueError("stac_search_features_invalid")

                for feat in features:
                    norm = self._normalize_stac_item(feat)
                    if norm is None:
                        continue
                    dedup_key = _canonical_scene_key(norm["scene_id"]) or _canonical_scene_key(norm["provider_product_id"])
                    if dedup_key and dedup_key not in items_by_key:
                        items_by_key[dedup_key] = norm

                nxt = self._resolve_next_request(response, req_url, req_payload, pages_fetched)
                if nxt is None:
                    break
                if pages_fetched >= eff_max_pages:
                    truncated_by_max_pages = True
                    break
                req_url, req_payload = nxt

            items = sorted(
                items_by_key.values(),
                key=lambda rec: (str(rec.get("acquisition_datetime") or ""), str(rec.get("scene_id") or "")),
            )
            return {
                "queried": True,
                "query_succeeded": True,
                "provider": self.provider,
                "start_date": start_str,
                "end_date": end_str,
                "bbox": bbox,
                "collections": list(eff_collections),
                "pages_fetched": pages_fetched,
                "truncated_by_max_pages": truncated_by_max_pages,
                "items": items,
                "error": None,
            }
        except Exception as exc:
            return {
                "queried": True,
                "query_succeeded": False,
                "provider": self.provider,
                "start_date": start_str,
                "end_date": end_str,
                "bbox": bbox,
                "collections": list(eff_collections),
                "pages_fetched": pages_fetched,
                "truncated_by_max_pages": False,
                "items": [],
                "error": f"{type(exc).__name__}: {exc}",
            }

    def search_plot_archive_exhaustive_partitioned(
        self,
        polygon_geojson: Any,
        *,
        start_date: str = DEFAULT_ARCHIVE_START_DATE,
        end_date: Optional[str] = None,
        collections: Optional[Sequence[str]] = None,
        partition_days: int = 365,
        min_subdivision_days: int = 30,
        max_pages_per_partition: int = 10,
        page_limit: int = 100,
    ) -> Dict[str, Any]:
        """Exhaustively query CDSE STAC across contiguous temporal partitions, bisecting truncated windows (V42-P1-01)."""
        start_d = _parse_iso_date(start_date) or date.fromisoformat(DEFAULT_ARCHIVE_START_DATE)
        end_d = _parse_iso_date(end_date) if end_date is not None else datetime.now(timezone.utc).date()
        if end_d is None:
            end_d = datetime.now(timezone.utc).date()
        start_str = start_d.isoformat()
        end_str = end_d.isoformat()
        eff_collections = tuple(collections) if collections is not None else self.collections
        eff_partition_days = max(1, int(partition_days))
        eff_min_sub = max(1, int(min_subdivision_days))
        eff_max_pages = max(1, int(max_pages_per_partition))
        eff_page_limit = max(1, int(page_limit))

        bbox: Optional[List[float]] = None
        try:
            bbox = extract_geojson_bbox(polygon_geojson)
            if end_d < start_d:
                raise ValueError(f"end_date ({end_str}) precedes start_date ({start_str})")
        except Exception as exc:
            err_payload: Dict[str, Any] = {
                "queried": True,
                "query_succeeded": False,
                "provider": self.provider,
                "start_date": start_str,
                "end_date": end_str,
                "bbox": bbox,
                "collections": list(eff_collections),
                "partition_days": eff_partition_days,
                "min_subdivision_days": eff_min_sub,
                "max_pages_per_partition": eff_max_pages,
                "page_limit": eff_page_limit,
                "partitions_queried": 0,
                "pages_fetched": 0,
                "truncated_by_max_pages": False,
                "pagination_complete": False,
                "verified_covered_windows": [],
                "incomplete_windows": [{"start_date": start_str, "end_date": end_str, "reason": "invalid_query"}],
                "items": [],
                "unique_item_count": 0,
                "by_sensor_by_year": {},
                "error": f"{type(exc).__name__}: {exc}",
            }
            err_payload["manifest_sha256"] = _manifest_sha256(err_payload)
            return err_payload

        items_by_pair: Dict[Tuple[str, str], Dict[str, Any]] = {}
        seen_scene_ids: Set[str] = set()
        verified_covered_windows: List[Dict[str, Any]] = []
        incomplete_windows: List[Dict[str, Any]] = []
        partition_errors: List[str] = []
        total_pages_fetched = 0
        partitions_queried = 0

        def _register_item(item: Mapping[str, Any]) -> None:
            k_sid = _canonical_scene_key(item.get("scene_id"))
            k_pid = _canonical_scene_key(item.get("provider_product_id"))
            if not k_sid and not k_pid:
                return
            pair = (k_sid, k_pid)
            if pair in items_by_pair or (k_sid and k_sid in seen_scene_ids):
                return
            items_by_pair[pair] = dict(item)
            if k_sid:
                seen_scene_ids.add(k_sid)

        def _query_window(w_start: date, w_end: date) -> None:
            nonlocal total_pages_fetched, partitions_queried
            res = self.search_plot_archive(
                polygon_geojson,
                start_date=w_start.isoformat(),
                end_date=w_end.isoformat(),
                collections=eff_collections,
                max_pages=eff_max_pages,
                page_limit=eff_page_limit,
            )
            partitions_queried += 1
            total_pages_fetched += int(res.get("pages_fetched") or 0)

            for it in res.get("items") or ():
                if isinstance(it, Mapping):
                    _register_item(it)

            if not bool(res.get("query_succeeded", False)):
                err_txt = str(res.get("error") or "partition_query_failed")
                partition_errors.append(f"[{w_start.isoformat()}..{w_end.isoformat()}] {err_txt}")
                incomplete_windows.append({
                    "start_date": w_start.isoformat(),
                    "end_date": w_end.isoformat(),
                    "reason": "query_failed",
                    "error": err_txt,
                    "pages_fetched": int(res.get("pages_fetched") or 0),
                })
                return

            if not bool(res.get("truncated_by_max_pages", False)):
                verified_covered_windows.append({
                    "start_date": w_start.isoformat(),
                    "end_date": w_end.isoformat(),
                    "pages_fetched": int(res.get("pages_fetched") or 0),
                    "item_count": len(res.get("items") or ()),
                })
                return

            span_days = (w_end - w_start).days + 1
            if span_days > eff_min_sub and w_start < w_end:
                mid = w_start + timedelta(days=(w_end - w_start).days // 2)
                _query_window(w_start, mid)
                _query_window(mid + timedelta(days=1), w_end)
            else:
                incomplete_windows.append({
                    "start_date": w_start.isoformat(),
                    "end_date": w_end.isoformat(),
                    "reason": "truncated_at_min_subdivision_days",
                    "pages_fetched": int(res.get("pages_fetched") or 0),
                })

        cur = start_d
        while cur <= end_d:
            part_end = min(end_d, cur + timedelta(days=eff_partition_days - 1))
            _query_window(cur, part_end)
            cur = part_end + timedelta(days=1)

        items = sorted(
            items_by_pair.values(),
            key=lambda rec: (
                str(rec.get("acquisition_datetime") or ""),
                str(rec.get("scene_id") or ""),
                str(rec.get("provider_product_id") or ""),
            ),
        )
        verified_covered_windows.sort(key=lambda w: (w["start_date"], w["end_date"]))
        incomplete_windows.sort(key=lambda w: (w["start_date"], w["end_date"]))

        by_sensor_by_year: Dict[str, Dict[str, int]] = {
            str(yr): {"sentinel2": 0, "sentinel1": 0, "total": 0}
            for yr in range(start_d.year, end_d.year + 1)
        }
        for it in items:
            d_acq = _parse_iso_date(it.get("acquisition_datetime"))
            if d_acq is None:
                continue
            yk = str(d_acq.year)
            bucket = by_sensor_by_year.setdefault(yk, {"sentinel2": 0, "sentinel1": 0, "total": 0})
            sens = str(it.get("sensor") or "unknown")
            bucket[sens] = int(bucket.get(sens, 0)) + 1
            bucket["total"] = int(bucket.get("total", 0)) + 1

        query_succeeded = len(partition_errors) == 0
        truncated = len(incomplete_windows) > 0
        pagination_complete = (len(incomplete_windows) == 0) and query_succeeded

        manifest: Dict[str, Any] = {
            "queried": True,
            "query_succeeded": query_succeeded,
            "provider": self.provider,
            "start_date": start_str,
            "end_date": end_str,
            "bbox": bbox,
            "collections": list(eff_collections),
            "partition_days": eff_partition_days,
            "min_subdivision_days": eff_min_sub,
            "max_pages_per_partition": eff_max_pages,
            "page_limit": eff_page_limit,
            "partitions_queried": partitions_queried,
            "pages_fetched": total_pages_fetched,
            "truncated_by_max_pages": truncated,
            "pagination_complete": pagination_complete,
            "verified_covered_windows": verified_covered_windows,
            "incomplete_windows": incomplete_windows,
            "items": items,
            "unique_item_count": len(items),
            "by_sensor_by_year": by_sensor_by_year,
            "error": "; ".join(partition_errors) if partition_errors else None,
        }
        manifest["manifest_sha256"] = _manifest_sha256(manifest)
        return manifest


def _manifest_sha256(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "manifest_sha256"}
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _union_intervals_cover(windows: Sequence[Mapping[str, Any]], lo_d: date, hi_d: date) -> bool:
    """Return True iff [lo_d, hi_d] is completely covered by the merged union of date windows."""
    intervals: List[Tuple[date, date]] = []
    for w in windows or ():
        if isinstance(w, Mapping):
            ws = _parse_iso_date(w.get("start_date"))
            we = _parse_iso_date(w.get("end_date"))
        elif isinstance(w, (list, tuple)) and len(w) >= 2:
            ws = _parse_iso_date(w[0])
            we = _parse_iso_date(w[1])
        else:
            continue
        if ws is not None and we is not None and ws <= we:
            intervals.append((ws, we))
    if not intervals:
        return False
    intervals.sort(key=lambda pair: (pair[0], pair[1]))
    merged: List[Tuple[date, date]] = [intervals[0]]
    for ws, we in intervals[1:]:
        cur_s, cur_e = merged[-1]
        if ws <= cur_e + timedelta(days=1):
            merged[-1] = (cur_s, max(cur_e, we))
        else:
            merged.append((ws, we))
    return any(ms <= lo_d and me >= hi_d for ms, me in merged)


def save_catalogue_manifest(manifest_path: Path, payload: Mapping[str, Any]) -> Path:
    """Atomically persist a verified catalogue manifest JSON file with deterministic SHA-256 digest."""
    out_path = Path(manifest_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    to_write = dict(payload)
    if not to_write.get("manifest_sha256"):
        to_write["manifest_sha256"] = _manifest_sha256(to_write)
    text = json.dumps(to_write, indent=2, sort_keys=True, default=str, ensure_ascii=True) + "\n"
    tmp = out_path.with_name(f".{out_path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    last_exc: Optional[Exception] = None
    for attempt in range(12):
        try:
            os.replace(tmp, out_path)
            return out_path
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.01 * (attempt + 1))
    with contextlib.suppress(OSError):
        tmp.unlink(missing_ok=True)
    if last_exc is not None:
        raise last_exc
    return out_path


def load_catalogue_manifest(manifest_path: Path) -> Optional[Dict[str, Any]]:
    """Load a persisted catalogue manifest JSON file, returning None if absent or malformed."""
    path = Path(manifest_path)
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 2. Open-Meteo ERA5 Daily Weather Refresh Client (Strict +5d Causal Lag)
# ---------------------------------------------------------------------------

class OpenMeteoERA5RefreshClient:
    """Fetches daily ERA5 reanalysis from Open-Meteo and stamps strict ``+5d`` causal ``available_at``."""

    provider: str = "open_meteo_era5_archive"

    def __init__(
        self,
        *,
        archive_url: str = OPEN_METEO_ERA5_ARCHIVE_URL,
        publication_lag_days: int = ERA5_PUBLICATION_LAG_DAYS,
        timeout_seconds: float = 30.0,
        http_get_fn: Optional[Callable[..., Mapping[str, Any]]] = None,
    ) -> None:
        self.archive_url = str(archive_url).strip() or OPEN_METEO_ERA5_ARCHIVE_URL
        self.publication_lag_days = max(1, int(publication_lag_days))
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self._http_get_fn = http_get_fn or _default_http_get_json

    def causal_available_at(self, obs_date: str | date) -> str:
        """Compute fail-closed ERA5 causal ``available_at`` timestamp (``obs_date + 5d`` at ``00:00:00Z``)."""
        d = _parse_iso_date(obs_date)
        if d is None:
            raise ValueError(f"invalid_weather_date:{obs_date}")
        avail_day = d + timedelta(days=self.publication_lag_days)
        return f"{avail_day.isoformat()}T00:00:00Z"

    def fetch_daily_weather(
        self,
        latitude: float,
        longitude: float,
        *,
        start_date: str = DEFAULT_ARCHIVE_START_DATE,
        end_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetch daily ERA5 variables from Open-Meteo with strict causal ``available_at`` stamping."""
        start_d = _parse_iso_date(start_date) or date.fromisoformat(DEFAULT_ARCHIVE_START_DATE)
        end_d = _parse_iso_date(end_date) if end_date is not None else datetime.now(timezone.utc).date()
        if end_d is None:
            end_d = datetime.now(timezone.utc).date()
        start_str = start_d.isoformat()
        end_str = end_d.isoformat()

        lat_f = _finite_float(latitude)
        lon_f = _finite_float(longitude)
        try:
            if lat_f is None or lon_f is None or not (-90.0 <= lat_f <= 90.0) or not (-180.0 <= lon_f <= 180.0):
                raise ValueError(f"invalid_coordinates:({latitude},{longitude})")
            if end_d < start_d:
                raise ValueError(f"end_date ({end_str}) precedes start_date ({start_str})")

            params: Dict[str, Any] = {
                "latitude": round(lat_f, 6),
                "longitude": round(lon_f, 6),
                "start_date": start_str,
                "end_date": end_str,
                "daily": ",".join(OPEN_METEO_ERA5_DAILY_VARIABLES),
                "timezone": "UTC",
            }
            response = _invoke_http_get(
                self._http_get_fn,
                self.archive_url,
                params,
                self.timeout_seconds,
            )
            if not isinstance(response, Mapping):
                raise ValueError("open_meteo_response_must_be_mapping")
            daily = response.get("daily")
            if not isinstance(daily, Mapping):
                raise ValueError("open_meteo_response_missing_daily")

            times = daily.get("time") or []
            tmax_list = daily.get("temperature_2m_max") or []
            tmin_list = daily.get("temperature_2m_min") or []
            precip_list = daily.get("precipitation_sum") or []
            et0_list = daily.get("et0_fao_evapotranspiration") or []

            daily_weather: Dict[str, Dict[str, Any]] = {}
            for idx, raw_day in enumerate(times):
                day_d = _parse_iso_date(raw_day)
                if day_d is None:
                    continue
                d_str = day_d.isoformat()
                tmax = _finite_float(tmax_list[idx]) if idx < len(tmax_list) else None
                tmin = _finite_float(tmin_list[idx]) if idx < len(tmin_list) else None
                precip = _finite_float(precip_list[idx]) if idx < len(precip_list) else None
                et0 = _finite_float(et0_list[idx]) if idx < len(et0_list) else None
                tmean = round((tmax + tmin) / 2.0, 4) if (tmax is not None and tmin is not None) else None

                daily_weather[d_str] = {
                    "date": d_str,
                    "temperature_2m_max": tmax,
                    "temperature_2m_min": tmin,
                    "precipitation_sum": precip,
                    "et0_fao_evapotranspiration": et0,
                    "temp_max_c": tmax,
                    "temp_min_c": tmin,
                    "temp_mean_c": tmean,
                    "precipitation_mm": precip,
                    "et0_mm": et0,
                    "available_at": self.causal_available_at(day_d),
                    "publication_lag_days": self.publication_lag_days,
                    "source": self.provider,
                    "data_kind": "reanalysis_archive",
                }

            return {
                "queried": True,
                "query_succeeded": True,
                "provider": self.provider,
                "latitude": round(lat_f, 6),
                "longitude": round(lon_f, 6),
                "start_date": start_str,
                "end_date": end_str,
                "publication_lag_days": self.publication_lag_days,
                "days_fetched": len(daily_weather),
                "daily_weather": daily_weather,
                "error": None,
            }
        except Exception as exc:
            return {
                "queried": True,
                "query_succeeded": False,
                "provider": self.provider,
                "latitude": lat_f,
                "longitude": lon_f,
                "start_date": start_str,
                "end_date": end_str,
                "publication_lag_days": self.publication_lag_days,
                "days_fetched": 0,
                "daily_weather": {},
                "error": f"{type(exc).__name__}: {exc}",
            }

    def fetch_for_polygon(
        self,
        polygon_geojson: Any,
        *,
        start_date: str = DEFAULT_ARCHIVE_START_DATE,
        end_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Extract centroid of ``polygon_geojson`` and fetch ERA5 daily weather."""
        try:
            lat, lon = extract_geojson_centroid(polygon_geojson)
        except Exception as exc:
            return {
                "queried": True,
                "query_succeeded": False,
                "provider": self.provider,
                "latitude": None,
                "longitude": None,
                "start_date": str(start_date),
                "end_date": str(end_date) if end_date is not None else datetime.now(timezone.utc).date().isoformat(),
                "publication_lag_days": self.publication_lag_days,
                "days_fetched": 0,
                "daily_weather": {},
                "error": f"{type(exc).__name__}: {exc}",
            }
        return self.fetch_daily_weather(lat, lon, start_date=start_date, end_date=end_date)

    def refresh_weather_cache(
        self,
        polygon_geojson: Any,
        weather_cache_path: str | Path,
        *,
        start_date: str = DEFAULT_ARCHIVE_START_DATE,
        end_date: Optional[str] = None,
        scope_binding: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Fetch ERA5 daily weather and atomically merge/persist into ``weather_cache_path``."""
        res = self.fetch_for_polygon(polygon_geojson, start_date=start_date, end_date=end_date)
        if not res.get("query_succeeded"):
            return res

        cache_file = Path(weather_cache_path)
        existing_payload: Dict[str, Any] = {}
        existing_daily: Dict[str, Any] = {}
        if cache_file.is_file():
            try:
                loaded = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing_payload = loaded
                    if isinstance(loaded.get("daily_weather"), dict):
                        existing_daily = dict(loaded["daily_weather"])
            except Exception:
                existing_payload = {}
                existing_daily = {}

        merged_daily = dict(existing_daily)
        merged_daily.update(res["daily_weather"])

        out_payload = dict(existing_payload)
        if scope_binding is not None:
            out_payload["scope_binding"] = dict(scope_binding)
        out_payload["provider"] = self.provider
        out_payload["publication_lag_days"] = self.publication_lag_days
        out_payload["updated_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        out_payload["daily_weather"] = dict(sorted(merged_daily.items()))

        cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_file.with_suffix(cache_file.suffix + ".tmp")
        tmp_path.write_text(json.dumps(out_payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp_path.replace(cache_file)

        res["cache_path"] = str(cache_file)
        res["total_cached_days"] = len(merged_daily)
        return res


# ---------------------------------------------------------------------------
# 3. 6-State 2015 Historical Archive Completeness Reconciliation (V4.2-C)
# ---------------------------------------------------------------------------

def _extract_worldline_assimilated_records(
    worldline_events: Sequence[Mapping[str, Any]],
    geometry_hash: str,
) -> List[Dict[str, Any]]:
    g_clean = str(geometry_hash or "").strip()
    out: List[Dict[str, Any]] = []
    for ev in worldline_events or ():
        if not isinstance(ev, Mapping):
            continue
        ev_type = str(ev.get("event_type") or "").strip()
        oq = None
        if ev_type == "OBSERVATION_QUALIFIED":
            payload = ev.get("payload")
            if isinstance(payload, Mapping) and isinstance(payload.get("observation_qualified"), Mapping):
                oq = payload["observation_qualified"]
        elif not ev_type and ("scene_id" in ev or "acquisition_time" in ev or "acquisition_datetime" in ev):
            oq = ev
        if oq is None:
            continue

        ev_gh = str(oq.get("geometry_hash") or "").strip()
        if g_clean and ev_gh and ev_gh != g_clean:
            continue

        scene_id = str(oq.get("scene_id") or "").strip()
        provider_product_id = str(oq.get("provider_product_id") or scene_id).strip()
        if not scene_id and not provider_product_id:
            continue
        acq_raw = (
            oq.get("acquisition_time")
            or oq.get("acquisition_datetime")
            or ev.get("observation_or_valid_time")
            or ev.get("effective_at")
            or _infer_datetime_from_name(scene_id or provider_product_id)
        )
        acq_dt = _parse_utc_datetime(acq_raw)
        acq_iso = acq_dt.isoformat().replace("+00:00", "Z") if acq_dt is not None else None
        sensor = _normalize_sensor(oq.get("source") or oq.get("sensor"), oq.get("collection"), scene_id)
        out.append({
            "scene_id": scene_id or provider_product_id,
            "provider_product_id": provider_product_id or scene_id,
            "sensor": sensor,
            "acquisition_datetime": acq_iso,
            "acquisition_date": acq_dt.date() if acq_dt is not None else None,
            "status": ARCHIVE_STATUS_AVAILABLE_AND_ASSIMILATED,
            "event_id": str(ev.get("event_id") or "") or None,
        })
    return out


def _extract_rejected_records(rejected_scenes: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in rejected_scenes or ():
        if not isinstance(item, Mapping):
            continue
        scene_id = str(item.get("scene_id") or "").strip()
        provider_product_id = str(item.get("provider_product_id") or scene_id).strip()
        if not scene_id and not provider_product_id:
            continue
        meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
        acq_raw = (
            item.get("acquisition_datetime")
            or item.get("acquisition_time")
            or meta.get("acquisition_datetime")
            or meta.get("acquisition_time")
            or _infer_datetime_from_name(scene_id or provider_product_id)
        )
        acq_dt = _parse_utc_datetime(acq_raw)
        acq_iso = acq_dt.isoformat().replace("+00:00", "Z") if acq_dt is not None else None
        sensor = _normalize_sensor(
            item.get("sensor") or item.get("source") or meta.get("sensor") or meta.get("source"),
            item.get("collection"),
            scene_id,
        )
        out.append({
            "scene_id": scene_id or provider_product_id,
            "provider_product_id": provider_product_id or scene_id,
            "sensor": sensor,
            "acquisition_datetime": acq_iso,
            "acquisition_date": acq_dt.date() if acq_dt is not None else None,
            "status": ARCHIVE_STATUS_AVAILABLE_BUT_REJECTED,
            "rejection_reason": str(item.get("reason") or item.get("rejection_reason") or "quality_rejected"),
        })
    return out


def _inspect_local_scene_entry(entry: Any) -> Optional[Dict[str, Any]]:
    if isinstance(entry, Mapping):
        meta = entry.get("metadata") if isinstance(entry.get("metadata"), Mapping) else {}
        scene_dir = str(entry.get("scene_dir") or entry.get("path") or "").strip()
        dir_name = Path(scene_dir).name if scene_dir else ""
        scene_id = str(entry.get("scene_id") or meta.get("scene_id") or dir_name).strip()
        provider_product_id = str(
            entry.get("provider_product_id") or meta.get("provider_product_id") or scene_id
        ).strip()
        if not scene_id and not provider_product_id:
            return None
        acq_raw = (
            entry.get("acquisition_datetime")
            or entry.get("acquisition_time")
            or meta.get("acquisition_datetime")
            or meta.get("acquisition_time")
            or _infer_datetime_from_name(scene_id or dir_name)
        )
        acq_dt = _parse_utc_datetime(acq_raw)
        acq_iso = acq_dt.isoformat().replace("+00:00", "Z") if acq_dt is not None else None
        sensor = _normalize_sensor(
            entry.get("sensor") or entry.get("source") or meta.get("sensor") or meta.get("source"),
            entry.get("collection") or meta.get("collection"),
            scene_id or dir_name,
        )
        return {
            "scene_id": scene_id or provider_product_id,
            "provider_product_id": provider_product_id or scene_id,
            "sensor": sensor,
            "acquisition_datetime": acq_iso,
            "acquisition_date": acq_dt.date() if acq_dt is not None else None,
            "scene_dir": scene_dir or None,
            "status": ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED,
        }

    p = Path(str(entry))
    dir_name = p.name
    if not dir_name:
        return None
    meta: Dict[str, Any] = {}
    meta_path = p / "metadata.json"
    if p.is_dir() and meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
        except Exception:
            meta = {}
    scene_id = str(meta.get("scene_id") or dir_name).strip()
    provider_product_id = str(meta.get("provider_product_id") or dir_name).strip()
    acq_raw = (
        meta.get("acquisition_datetime")
        or meta.get("acquisition_time")
        or _infer_datetime_from_name(scene_id)
        or _infer_datetime_from_name(dir_name)
    )
    acq_dt = _parse_utc_datetime(acq_raw)
    acq_iso = acq_dt.isoformat().replace("+00:00", "Z") if acq_dt is not None else None
    sensor = _normalize_sensor(
        meta.get("sensor") or meta.get("source"),
        meta.get("collection"),
        f"{scene_id} {dir_name}",
    )
    return {
        "scene_id": scene_id,
        "provider_product_id": provider_product_id,
        "sensor": sensor,
        "acquisition_datetime": acq_iso,
        "acquisition_date": acq_dt.date() if acq_dt is not None else None,
        "scene_dir": str(p),
        "status": ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED,
    }


def reconcile_historical_archive_completeness(
    *,
    plot_id: str,
    geometry_hash: str,
    worldline_events: Sequence[Mapping[str, Any]],
    local_scene_dirs: Sequence[Any] = (),
    rejected_scenes: Sequence[Mapping[str, Any]] = (),
    provider_catalog_result: Optional[Mapping[str, Any]] = None,
    target_start_date: str = DEFAULT_ARCHIVE_START_DATE,
    target_end_date: Optional[str] = None,
    gap_threshold_days: int = 20,
) -> Dict[str, Any]:
    """Reconcile all known observations & gaps across the 6-state completeness taxonomy (V4.2-C).

    Every gap ``> gap_threshold_days`` is explicitly classified as one of:
      - ``"acquisition_backlog"`` (provider catalog confirms ``available_but_not_downloaded`` scenes in gap)
      - ``"processing_backlog"`` (local ``.SAFE``/scene dirs exist as ``downloaded_but_not_processed`` in gap)
      - ``"quality_rejection_gap"`` (only ``available_but_rejected`` scenes exist in gap)
      - ``"unavailable_from_provider"`` (provider catalog query SUCCEEDED covering the gap and returned 0 scenes)
      - ``"unknown_availability"`` (provider catalog NOT queried or failed — never claimed to be unavailable!)
    """
    start_d = _parse_iso_date(target_start_date) or date.fromisoformat(DEFAULT_ARCHIVE_START_DATE)
    end_d = _parse_iso_date(target_end_date) if target_end_date is not None else datetime.now(timezone.utc).date()
    if end_d is None:
        end_d = datetime.now(timezone.utc).date()
    if end_d < start_d:
        end_d = start_d
    gap_thresh = max(1, int(gap_threshold_days))

    # Catalog metadata
    catalog_queried = False
    catalog_succeeded = False
    catalog_truncated = False
    catalog_error: Optional[str] = None
    catalog_start_d: Optional[date] = None
    catalog_end_d: Optional[date] = None
    catalog_items: List[Mapping[str, Any]] = []
    verified_covered_windows: List[Dict[str, str]] = []

    if isinstance(provider_catalog_result, Mapping):
        catalog_queried = bool(provider_catalog_result.get("queried", False))
        catalog_succeeded = bool(provider_catalog_result.get("query_succeeded", False))
        catalog_truncated = bool(provider_catalog_result.get("truncated_by_max_pages", False))
        err_val = provider_catalog_result.get("error")
        catalog_error = str(err_val) if err_val is not None else None
        catalog_start_d = _parse_iso_date(provider_catalog_result.get("start_date"))
        catalog_end_d = _parse_iso_date(provider_catalog_result.get("end_date"))
        raw_items = provider_catalog_result.get("items") or []
        if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes)):
            catalog_items = [it for it in raw_items if isinstance(it, Mapping)]
        raw_vcw = provider_catalog_result.get("verified_covered_windows") or []
        if isinstance(raw_vcw, Sequence) and not isinstance(raw_vcw, (str, bytes)):
            for w in raw_vcw:
                if isinstance(w, Mapping):
                    ws = _parse_iso_date(w.get("start_date"))
                    we = _parse_iso_date(w.get("end_date"))
                    if ws is not None and we is not None and ws <= we:
                        verified_covered_windows.append({
                            "start_date": ws.isoformat(),
                            "end_date": we.isoformat(),
                        })
                elif isinstance(w, (list, tuple)) and len(w) >= 2:
                    ws = _parse_iso_date(w[0])
                    we = _parse_iso_date(w[1])
                    if ws is not None and we is not None and ws <= we:
                        verified_covered_windows.append({
                            "start_date": ws.isoformat(),
                            "end_date": we.isoformat(),
                        })

    # 1. Deduplicate and classify every scene by precedence:
    #    available_and_assimilated > available_but_rejected > downloaded_but_not_processed > available_but_not_downloaded
    known_keys: Set[str] = set()
    observations: List[Dict[str, Any]] = []

    def _register(rec: Dict[str, Any]) -> bool:
        keys = {
            k for k in (
                _canonical_scene_key(rec.get("scene_id")),
                _canonical_scene_key(rec.get("provider_product_id")),
            )
            if k
        }
        if not keys or not keys.isdisjoint(known_keys):
            return False
        known_keys.update(keys)
        observations.append(rec)
        return True

    for rec in _extract_worldline_assimilated_records(worldline_events, geometry_hash):
        _register(rec)

    for rec in _extract_rejected_records(rejected_scenes):
        _register(rec)

    for entry in local_scene_dirs or ():
        rec = _inspect_local_scene_entry(entry)
        if rec is not None:
            _register(rec)

    for item in catalog_items:
        scene_id = str(item.get("scene_id") or "").strip()
        provider_product_id = str(item.get("provider_product_id") or scene_id).strip()
        if not scene_id and not provider_product_id:
            continue
        acq_dt = _parse_utc_datetime(
            item.get("acquisition_datetime")
            or item.get("acquisition_time")
            or _infer_datetime_from_name(scene_id or provider_product_id)
        )
        acq_iso = acq_dt.isoformat().replace("+00:00", "Z") if acq_dt is not None else None
        rec = {
            "scene_id": scene_id or provider_product_id,
            "provider_product_id": provider_product_id or scene_id,
            "sensor": _normalize_sensor(item.get("sensor"), item.get("collection"), scene_id),
            "acquisition_datetime": acq_iso,
            "acquisition_date": acq_dt.date() if acq_dt is not None else None,
            "cloud_cover": _finite_float(item.get("cloud_cover")),
            "collection": str(item.get("collection") or ""),
            "status": ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED,
        }
        _register(rec)

    observations.sort(
        key=lambda r: (str(r.get("acquisition_datetime") or ""), str(r.get("scene_id") or ""))
    )

    # 2. Identify assimilated timeline & observation gaps > gap_threshold_days
    assimilated_obs = [r for r in observations if r["status"] == ARCHIVE_STATUS_AVAILABLE_AND_ASSIMILATED]
    all_assimilated_dates = sorted({r["acquisition_date"] for r in assimilated_obs if r["acquisition_date"] is not None})
    in_window_assimilated_dates = [d for d in all_assimilated_dates if start_d <= d <= end_d]

    earliest_assimilated_date = all_assimilated_dates[0].isoformat() if all_assimilated_dates else None
    latest_assimilated_date = all_assimilated_dates[-1].isoformat() if all_assimilated_dates else None
    covers_2015_baseline = bool(all_assimilated_dates and all_assimilated_dates[0].year <= 2015)

    # Build candidate gap windows: (gap_start, gap_end, gap_days, interior_lo, interior_hi)
    # where interior_lo / interior_hi are inclusive date bounds for unassimilated scenes inside the gap.
    candidate_gaps: List[Tuple[date, date, int, date, date]] = []
    if not in_window_assimilated_dates:
        span_days = (end_d - start_d).days
        if span_days > gap_thresh:
            candidate_gaps.append((start_d, end_d, span_days, start_d, end_d))
    else:
        first_d = in_window_assimilated_dates[0]
        if (first_d - start_d).days > gap_thresh:
            candidate_gaps.append((
                start_d,
                first_d,
                (first_d - start_d).days,
                start_d,
                first_d - timedelta(days=1),
            ))
        for prev_d, next_d in zip(in_window_assimilated_dates, in_window_assimilated_dates[1:]):
            span = (next_d - prev_d).days
            if span > gap_thresh:
                candidate_gaps.append((
                    prev_d,
                    next_d,
                    span,
                    prev_d + timedelta(days=1),
                    next_d - timedelta(days=1),
                ))
        last_d = in_window_assimilated_dates[-1]
        if (end_d - last_d).days > gap_thresh:
            candidate_gaps.append((
                last_d,
                end_d,
                (end_d - last_d).days,
                last_d + timedelta(days=1),
                end_d,
            ))

    # Longest observation gap across all consecutive pairs (even if <= gap_thresh)
    longest_gap_days = 0
    if not in_window_assimilated_dates:
        longest_gap_days = max(0, (end_d - start_d).days)
    else:
        longest_gap_days = max(
            (in_window_assimilated_dates[0] - start_d).days,
            (end_d - in_window_assimilated_dates[-1]).days,
            max(
                ((b - a).days for a, b in zip(in_window_assimilated_dates, in_window_assimilated_dates[1:])),
                default=0,
            ),
        )

    def _catalog_covers_interval(lo_d: date, hi_d: date) -> bool:
        if not (catalog_queried and catalog_succeeded):
            return False
        if verified_covered_windows:
            return _union_intervals_cover(verified_covered_windows, lo_d, hi_d)
        if catalog_truncated:
            return False
        if catalog_start_d is not None and catalog_start_d > lo_d:
            return False
        if catalog_end_d is not None and catalog_end_d < hi_d:
            return False
        return True

    gap_diagnostics: List[Dict[str, Any]] = []
    unavailable_gap_count = 0
    unknown_gap_count = 0

    for gap_start, gap_end, gap_days, lo_d, hi_d in candidate_gaps:
        in_gap = [
            r for r in observations
            if r["status"] != ARCHIVE_STATUS_AVAILABLE_AND_ASSIMILATED
            and r["acquisition_date"] is not None
            and lo_d <= r["acquisition_date"] <= hi_d
        ]
        n_not_processed = sum(1 for r in in_gap if r["status"] == ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED)
        n_not_downloaded = sum(1 for r in in_gap if r["status"] == ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED)
        n_rejected = sum(1 for r in in_gap if r["status"] == ARCHIVE_STATUS_AVAILABLE_BUT_REJECTED)
        cat_verified = _catalog_covers_interval(lo_d, hi_d)

        if n_not_processed > 0:
            classification = GAP_CLASS_PROCESSING_BACKLOG
            archive_status = ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED
        elif n_not_downloaded > 0:
            classification = GAP_CLASS_ACQUISITION_BACKLOG
            archive_status = ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED
        elif n_rejected > 0:
            classification = GAP_CLASS_QUALITY_REJECTION_GAP
            archive_status = ARCHIVE_STATUS_AVAILABLE_BUT_REJECTED
        elif cat_verified:
            classification = GAP_CLASS_UNAVAILABLE_FROM_PROVIDER
            archive_status = ARCHIVE_STATUS_UNAVAILABLE_FROM_PROVIDER
            unavailable_gap_count += 1
        else:
            classification = GAP_CLASS_UNKNOWN_AVAILABILITY
            archive_status = ARCHIVE_STATUS_UNKNOWN_AVAILABILITY
            unknown_gap_count += 1

        gap_diagnostics.append({
            "gap_start_date": gap_start.isoformat(),
            "gap_end_date": gap_end.isoformat(),
            "gap_days": int(gap_days),
            "classification": classification,
            "archive_status": archive_status,
            "provider_catalog_verified": cat_verified,
            "catalog_truncated": bool(catalog_truncated),
            "counts_in_gap": {
                ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED: n_not_processed,
                ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED: n_not_downloaded,
                ARCHIVE_STATUS_AVAILABLE_BUT_REJECTED: n_rejected,
            },
        })

    # 3. Exact counts for all 6 statuses
    status_counts: Dict[str, int] = {status: 0 for status in ARCHIVE_STATUS_TAXONOMY}
    for rec in observations:
        st = rec["status"]
        if st in status_counts:
            status_counts[st] += 1
    status_counts[ARCHIVE_STATUS_UNAVAILABLE_FROM_PROVIDER] += unavailable_gap_count
    status_counts[ARCHIVE_STATUS_UNKNOWN_AVAILABILITY] += unknown_gap_count

    backfill_backlog_count = (
        status_counts[ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED]
        + status_counts[ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED]
    )

    # 4. Per-year coverage matrix & sensor-by-year breakdown from 2015 through target_end_year
    first_year = min(2015, start_d.year)
    last_year = max(first_year, end_d.year)
    annual_coverage: Dict[str, Dict[str, Any]] = {}
    by_sensor_by_year: Dict[str, Dict[str, Dict[str, int]]] = {}

    for yr in range(first_year, last_year + 1):
        yr_start = date(yr, 1, 1)
        yr_end = date(yr, 12, 31)
        yr_obs = [
            r for r in observations
            if r["acquisition_date"] is not None and r["acquisition_date"].year == yr
        ]
        yr_assim = [r for r in yr_obs if r["status"] == ARCHIVE_STATUS_AVAILABLE_AND_ASSIMILATED]
        yr_gaps = [
            g for g in gap_diagnostics
            if date.fromisoformat(g["gap_start_date"]) <= yr_end
            and date.fromisoformat(g["gap_end_date"]) >= yr_start
        ]
        sensor_counts: Dict[str, Dict[str, int]] = {
            "sentinel2": {
                "assimilated": 0,
                "provider_backlog": 0,
                "downloaded_not_processed": 0,
                "rejected": 0,
                "total": 0,
            },
            "sentinel1": {
                "assimilated": 0,
                "provider_backlog": 0,
                "downloaded_not_processed": 0,
                "rejected": 0,
                "total": 0,
            },
        }
        for r in yr_obs:
            sens = str(r.get("sensor") or "unknown")
            bucket = sensor_counts.setdefault(
                sens,
                {
                    "assimilated": 0,
                    "provider_backlog": 0,
                    "downloaded_not_processed": 0,
                    "rejected": 0,
                    "total": 0,
                },
            )
            st = r["status"]
            if st == ARCHIVE_STATUS_AVAILABLE_AND_ASSIMILATED:
                bucket["assimilated"] += 1
            elif st == ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED:
                bucket["provider_backlog"] += 1
            elif st == ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED:
                bucket["downloaded_not_processed"] += 1
            elif st == ARCHIVE_STATUS_AVAILABLE_BUT_REJECTED:
                bucket["rejected"] += 1
            bucket["total"] += 1
        by_sensor_by_year[str(yr)] = sensor_counts

        annual_coverage[str(yr)] = {
            "year": yr,
            "assimilated_count": len(yr_assim),
            "rejected_count": sum(1 for r in yr_obs if r["status"] == ARCHIVE_STATUS_AVAILABLE_BUT_REJECTED),
            "available_but_not_downloaded_count": sum(
                1 for r in yr_obs if r["status"] == ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED
            ),
            "downloaded_but_not_processed_count": sum(
                1 for r in yr_obs if r["status"] == ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED
            ),
            "gap_count": len(yr_gaps),
            "max_gap_days": max((g["gap_days"] for g in yr_gaps), default=0),
            "sensors": sorted({r["sensor"] for r in yr_assim if r.get("sensor")}),
            "has_assimilated_observations": len(yr_assim) > 0,
        }

    serialized_observations = [
        {k: v for k, v in rec.items() if k != "acquisition_date"}
        for rec in observations
    ]

    return {
        "reconciliation_contract_version": RECONCILIATION_CONTRACT_VERSION,
        "plot_id": str(plot_id),
        "geometry_hash": str(geometry_hash),
        "target_start_date": start_d.isoformat(),
        "target_end_date": end_d.isoformat(),
        "gap_threshold_days": gap_thresh,
        "provider_catalog_queried": catalog_queried,
        "provider_catalog_succeeded": catalog_succeeded,
        "provider_catalog_error": catalog_error,
        "catalog_truncated": bool(catalog_truncated),
        "pagination_complete": bool(catalog_queried and catalog_succeeded and not catalog_truncated),
        "verified_covered_windows": verified_covered_windows,
        "status_counts": status_counts,
        "gap_diagnostics": gap_diagnostics,
        "longest_observation_gap_days": int(longest_gap_days),
        "annual_coverage": annual_coverage,
        "by_sensor_by_year": by_sensor_by_year,
        "earliest_assimilated_date": earliest_assimilated_date,
        "latest_assimilated_date": latest_assimilated_date,
        "covers_2015_baseline": covers_2015_baseline,
        "backfill_backlog_count": int(backfill_backlog_count),
        "observations": serialized_observations,
    }


# ---------------------------------------------------------------------------
# 4. Satellite Catalogue & Weather Acquisition Adapter (V4.2-B)
# ---------------------------------------------------------------------------

def _resolve_plot_scene_dir(scene_store: Any, plot_id: str) -> Optional[Path]:
    if scene_store is None:
        return None
    base_raw = getattr(scene_store, "base_dir", None)
    if base_raw is None and isinstance(scene_store, (str, Path)):
        base_raw = scene_store
    if base_raw is None:
        return None
    base = Path(str(base_raw))
    if not base.exists():
        return None
    if base.name == str(plot_id):
        return base
    nested = base / str(plot_id)
    if nested.is_dir():
        return nested
    return base if base.is_dir() else None


def _scan_local_scene_store(
    scene_store: Any,
    plot_id: str,
    *,
    geometry_hash: str = "",
    committed_keys: Optional[Set[Tuple[str, str]]] = None,
) -> Tuple[Optional[Path], List[Path], List[Dict[str, Any]]]:
    """Scan local scene_store returning ``(plot_dir, all_local_scene_dirs, discoverable_admission_candidates)``.

    ``all_local_scene_dirs`` includes both raw ``.SAFE`` directories and scene directories
    with ``metadata.json`` (used for 6-state completeness accounting).
    ``discoverable_admission_candidates`` includes uncommitted scene directories that have
    both ``metadata.json`` and at least one ``*.npz`` raster ready for canonical admission.
    """
    plot_dir = _resolve_plot_scene_dir(scene_store, plot_id)
    if plot_dir is None or not plot_dir.is_dir():
        return plot_dir, [], []

    committed = committed_keys if committed_keys is not None else set()
    committed_sids = {_canonical_scene_key(sid) for sid, _gh in committed}
    g_clean = str(geometry_hash or "").strip()

    all_local_dirs: List[Path] = []
    discoverable: List[Dict[str, Any]] = []

    for entry in sorted(plot_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        is_safe = entry.name.upper().endswith(".SAFE")
        meta_path = entry / "metadata.json"
        has_meta = meta_path.is_file()
        if not is_safe and not has_meta:
            continue

        all_local_dirs.append(entry)

        if not has_meta:
            continue
        npz_files = sorted(entry.glob("*.npz"), key=lambda p: p.name)
        if not npz_files:
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                continue
        except Exception:
            continue

        scene_id = str(meta.get("scene_id") or entry.name).strip()
        if not scene_id:
            continue
        if (scene_id, g_clean) in committed or (not g_clean and _canonical_scene_key(scene_id) in committed_sids):
            continue

        source = _normalize_sensor(
            meta.get("source") or meta.get("sensor"),
            meta.get("collection"),
            scene_id,
        )
        if source == "unknown":
            if (entry / "B04.npz").is_file() or (entry / "B08.npz").is_file():
                source = "sentinel2"
            elif (entry / "VV.npz").is_file():
                source = "sentinel1"
        acq_raw = str(
            meta.get("acquisition_datetime")
            or meta.get("acquisition_time")
            or _infer_datetime_from_name(scene_id)
            or ""
        ).strip()

        discoverable.append({
            "scene_id": scene_id,
            "scene_dir": str(entry),
            "source": source,
            "acquisition_time": acq_raw,
            "npz_files": [p.name for p in npz_files],
            "metadata": meta,
        })

    discoverable.sort(key=lambda item: (item["acquisition_time"], item["scene_id"]))
    return plot_dir, all_local_dirs, discoverable


def _invoke_download_fn(
    fn: Callable[..., Any],
    item: Mapping[str, Any],
    target_root: Path,
    *,
    polygon_geojson: Any = None,
    plot_id: str = "",
    geometry_hash: str = "",
) -> Any:
    sig = inspect.signature(fn)
    params = sig.parameters
    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: Dict[str, Any] = {}
    if has_varkw or "polygon_geojson" in params:
        kwargs["polygon_geojson"] = polygon_geojson
    if has_varkw or "plot_id" in params:
        kwargs["plot_id"] = plot_id
    if has_varkw or "geometry_hash" in params:
        kwargs["geometry_hash"] = geometry_hash
    return fn(item, target_root, **kwargs)


class SatelliteCatalogueAcquisitionAdapter:
    """Real satellite catalogue & weather acquisition adapter conforming to ``ObservationAcquisitionAdapter``.

    Explicitly separates:
      - local scene store scanning (``external_satellite_download_performed=False``),
      - external Copernicus CDSE STAC catalog reconciliation (``external_catalogue_queried``),
      - optional external product download via ``download_fn`` (``external_satellite_download_performed=True``
        ONLY when at least one scene is actually downloaded), and
      - optional Open-Meteo ERA5 weather refresh with strict ``+5d`` causal ``available_at`` stamping.
    """

    def __init__(
        self,
        *,
        catalogue_client: Optional[CopernicusCDSECatalogueClient] = None,
        weather_client: Optional[OpenMeteoERA5RefreshClient] = None,
        default_polygon_geojson: Optional[Mapping[str, Any]] = None,
        query_external_catalog: bool = False,
        download_fn: Optional[Callable[[Mapping[str, Any], Path], Any]] = None,
        start_date: str = DEFAULT_ARCHIVE_START_DATE,
        end_date: Optional[str] = None,
        default_refresh_weather: bool = True,
        weather_cache_path: Optional[Path] = None,
        manifest_path: Optional[Path] = None,
        acquisition_queue: Optional[Any] = None,
        observation_store: Optional[Any] = None,
        max_downloads_per_cycle: int = 8,
    ) -> None:
        self.catalogue_client = catalogue_client or CopernicusCDSECatalogueClient()
        self.weather_client = weather_client or OpenMeteoERA5RefreshClient()
        self.default_polygon_geojson = default_polygon_geojson
        self._default_query_external_catalog = bool(query_external_catalog)
        self.download_fn = download_fn
        self.default_start_date = start_date
        self.default_end_date = end_date
        self._default_refresh_weather = bool(default_refresh_weather)
        self.weather_cache_path: Optional[Path] = Path(weather_cache_path) if weather_cache_path is not None else None
        self.manifest_path: Optional[Path] = Path(manifest_path) if manifest_path is not None else None
        self.acquisition_queue = acquisition_queue
        self.observation_store = observation_store
        self.max_downloads_per_cycle: int = max(0, int(max_downloads_per_cycle))

        # Protocol-required truthful operational state flags
        self.acquisition_mode: str = "local_scene_store_scan"
        self.external_catalogue_queried: bool = False
        self.external_catalogue_succeeded: bool = False
        self.external_satellite_download_performed: bool = False
        self.weather_refreshed: bool = False
        self.weather_refresh_error: Optional[str] = None
        self.used_persisted_manifest: bool = False
        self.last_queue_summary: Optional[Dict[str, Any]] = None
        self.last_deduplicated_hits: int = 0

    def acquire_uncommitted_scenes(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        geometry_hash: str,
        namespace: str = "default",
        scene_store: Any = None,
        committed_keys: Optional[Set[Tuple[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Conforms directly to ``ObservationAcquisitionAdapter`` protocol."""
        if self._default_query_external_catalog and self.default_polygon_geojson is not None:
            wl_stub = [
                {
                    "event_type": "OBSERVATION_QUALIFIED",
                    "payload": {
                        "observation_qualified": {
                            "scene_id": sid,
                            "geometry_hash": gh,
                        }
                    },
                }
                for sid, gh in (committed_keys or set())
            ]
            res = self.reconcile_and_discover(
                plot_id=plot_id,
                polygon_geojson=self.default_polygon_geojson,
                scene_store=scene_store,
                worldline_events=wl_stub,
                geometry_hash=geometry_hash,
                start_date=self.default_start_date,
                end_date=self.default_end_date,
                query_external_catalog=True,
                download_fn=self.download_fn,
                refresh_weather=self._default_refresh_weather,
                weather_cache_path=self.weather_cache_path,
                manifest_path=self.manifest_path,
                acquisition_queue=self.acquisition_queue,
                observation_store=self.observation_store,
                max_downloads_per_cycle=self.max_downloads_per_cycle,
            )
            return {
                "acquisition_mode": res["acquisition_mode"],
                "external_catalogue_queried": res["external_catalogue_queried"],
                "external_catalogue_succeeded": res["external_catalogue_succeeded"],
                "external_satellite_download_performed": res["external_satellite_download_performed"],
                "used_persisted_manifest": res["used_persisted_manifest"],
                "queue_summary": res["queue_summary"],
                "deduplicated_hits": res["deduplicated_hits"],
                "downloaded_scene_ids": res["downloaded_scene_ids"],
                "download_errors": res["download_errors"],
                "weather_refreshed": res["weather_refreshed"],
                "weather_refresh_error": res.get("weather_refresh_error"),
                "weather_refresh_result": res.get("weather_refresh_result"),
                "scanned_dir": res["scanned_dir"],
                "scenes": res["scenes"],
                "archive_completeness": res["archive_completeness"],
            }

        plot_dir, _all_dirs, discoverable = _scan_local_scene_store(
            scene_store,
            plot_id,
            geometry_hash=geometry_hash,
            committed_keys=committed_keys,
        )
        self.acquisition_mode = "local_scene_store_scan"
        self.external_catalogue_queried = False
        self.external_catalogue_succeeded = False
        self.external_satellite_download_performed = False
        self.weather_refreshed = False
        self.weather_refresh_error = None
        self.used_persisted_manifest = False
        self.last_deduplicated_hits = 0
        self.last_queue_summary = (
            self.acquisition_queue.get_queue_summary(plot_id=plot_id)
            if self.acquisition_queue is not None
            else None
        )
        return {
            "acquisition_mode": self.acquisition_mode,
            "external_catalogue_queried": False,
            "external_catalogue_succeeded": False,
            "external_satellite_download_performed": False,
            "used_persisted_manifest": False,
            "queue_summary": self.last_queue_summary,
            "deduplicated_hits": 0,
            "downloaded_scene_ids": [],
            "download_errors": [],
            "weather_refreshed": False,
            "weather_refresh_error": None,
            "scanned_dir": str(plot_dir) if plot_dir is not None else None,
            "scenes": discoverable,
        }

    def discover_scenes(
        self,
        plot_id: str,
        scene_store: Any = None,
        *,
        tenant_id: str = "default",
        geometry_hash: str = "",
        namespace: str = "default",
        committed_keys: Optional[Set[Tuple[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Convenience alias conforming to ``discover_scenes(plot_id, scene_store, ...)``."""
        return self.acquire_uncommitted_scenes(
            plot_id=plot_id,
            tenant_id=tenant_id,
            geometry_hash=geometry_hash,
            namespace=namespace,
            scene_store=scene_store,
            committed_keys=committed_keys,
        )

    def reconcile_and_discover(
        self,
        plot_id: str,
        polygon_geojson: Any,
        scene_store: Any,
        worldline_events: Sequence[Mapping[str, Any]],
        *,
        geometry_hash: str = "",
        start_date: str = DEFAULT_ARCHIVE_START_DATE,
        end_date: Optional[str] = None,
        query_external_catalog: bool = True,
        download_fn: Optional[Callable[[Mapping[str, Any], Path], Any]] = None,
        refresh_weather: bool = False,
        weather_cache_path: Optional[str | Path] = None,
        rejected_scenes: Sequence[Mapping[str, Any]] = (),
        gap_threshold_days: int = 20,
        manifest_path: Optional[str | Path] = None,
        acquisition_queue: Optional[Any] = None,
        observation_store: Optional[Any] = None,
        max_downloads_per_cycle: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Query CDSE catalog (optional), invoke ``download_fn`` (optional), refresh weather (optional),
        scan local ``scene_store``, and return newly discoverable local scenes + full 6-state completeness report.
        """
        eff_geometry_hash = str(geometry_hash or "").strip()
        committed_keys: Set[Tuple[str, str]] = set()
        for ev in worldline_events or ():
            if not isinstance(ev, Mapping):
                continue
            if str(ev.get("event_type") or "") == "OBSERVATION_QUALIFIED":
                oq = (ev.get("payload") or {}).get("observation_qualified") or {}
            elif "scene_id" in ev:
                oq = ev
            else:
                continue
            sid = str(oq.get("scene_id") or "").strip()
            gh = str(oq.get("geometry_hash") or eff_geometry_hash).strip()
            if not eff_geometry_hash and gh:
                eff_geometry_hash = gh
            if sid:
                committed_keys.add((sid, gh))

        plot_dir, local_dirs, discoverable = _scan_local_scene_store(
            scene_store,
            plot_id,
            geometry_hash=eff_geometry_hash,
            committed_keys=committed_keys,
        )

        # 1. Optional external Copernicus CDSE STAC catalog query or persisted exhaustive manifest
        eff_manifest_path = Path(manifest_path) if manifest_path is not None else self.manifest_path
        eff_queue = acquisition_queue if acquisition_queue is not None else self.acquisition_queue
        eff_obs_store = observation_store if observation_store is not None else self.observation_store
        eff_max_downloads = (
            max(0, int(max_downloads_per_cycle))
            if max_downloads_per_cycle is not None
            else self.max_downloads_per_cycle
        )

        provider_catalog_result: Optional[Dict[str, Any]] = None
        external_catalogue_queried = False
        external_catalogue_succeeded = False
        used_persisted_manifest = False
        if query_external_catalog:
            if eff_manifest_path is not None:
                loaded_manifest = load_catalogue_manifest(eff_manifest_path)
                if (
                    isinstance(loaded_manifest, dict)
                    and bool(loaded_manifest.get("query_succeeded", False))
                    and bool(loaded_manifest.get("pagination_complete", False))
                ):
                    provider_catalog_result = loaded_manifest
                    used_persisted_manifest = True
            if provider_catalog_result is None:
                provider_catalog_result = self.catalogue_client.search_plot_archive(
                    polygon_geojson,
                    start_date=start_date,
                    end_date=end_date,
                )
            external_catalogue_queried = bool(provider_catalog_result.get("queried", False))
            external_catalogue_succeeded = bool(provider_catalog_result.get("query_succeeded", False))

        # 2. Optional external satellite product download for available_but_not_downloaded scenes
        eff_download_fn = download_fn if download_fn is not None else self.download_fn
        downloaded_scene_ids: List[str] = []
        download_errors: List[Dict[str, str]] = []
        external_satellite_download_performed = False
        deduplicated_hits = 0
        queue_summary: Optional[Dict[str, Any]] = (
            eff_queue.get_queue_summary(plot_id=plot_id)
            if eff_queue is not None
            else None
        )

        if eff_download_fn is not None and provider_catalog_result is not None and external_catalogue_succeeded:
            pre_reconcile = reconcile_historical_archive_completeness(
                plot_id=plot_id,
                geometry_hash=eff_geometry_hash,
                worldline_events=worldline_events,
                local_scene_dirs=local_dirs,
                rejected_scenes=rejected_scenes,
                provider_catalog_result=provider_catalog_result,
                target_start_date=start_date,
                target_end_date=end_date,
                gap_threshold_days=gap_threshold_days,
            )
            missing_items = [
                obs for obs in pre_reconcile["observations"]
                if obs["status"] == ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED
            ]
            target_root = plot_dir
            if target_root is None and scene_store is not None:
                base_raw = getattr(scene_store, "base_dir", None)
                if base_raw is None and isinstance(scene_store, (str, Path)):
                    base_raw = scene_store
                if base_raw is not None:
                    target_root = Path(str(base_raw))
                    target_root.mkdir(parents=True, exist_ok=True)

            if eff_queue is not None:
                local_scene_ids: Set[str] = {sid for sid, _gh in committed_keys if sid}
                for ldir in local_dirs:
                    local_scene_ids.add(ldir.name)
                    inspected = _inspect_local_scene_entry(ldir)
                    if inspected is not None:
                        if inspected.get("scene_id"):
                            local_scene_ids.add(str(inspected["scene_id"]))
                        if inspected.get("provider_product_id"):
                            local_scene_ids.add(str(inspected["provider_product_id"]))
                for rej in rejected_scenes or ():
                    if isinstance(rej, Mapping):
                        if rej.get("scene_id"):
                            local_scene_ids.add(str(rej["scene_id"]))
                        if rej.get("provider_product_id"):
                            local_scene_ids.add(str(rej["provider_product_id"]))

                eff_queue.enqueue_from_manifest(
                    plot_id,
                    eff_geometry_hash,
                    provider_catalog_result,
                    local_scene_ids=local_scene_ids,
                    observation_store=eff_obs_store,
                )
                eff_queue.requeue_stale_in_progress()
                claimed_jobs = (
                    eff_queue.claim_next_batch(
                        plot_id,
                        limit=eff_max_downloads,
                        geometry_hash=eff_geometry_hash,
                    )
                    if target_root is not None and eff_max_downloads > 0
                    else []
                )
                catalog_items_by_pid: Dict[str, Mapping[str, Any]] = {}
                for cat_it in provider_catalog_result.get("items") or ():
                    if isinstance(cat_it, Mapping):
                        pid_key = str(cat_it.get("provider_product_id") or cat_it.get("scene_id") or "").strip()
                        if pid_key:
                            catalog_items_by_pid[pid_key] = cat_it

                for job in claimed_jobs:
                    sid = str(job.get("scene_id") or job.get("provider_product_id") or "")
                    pid = str(job.get("provider_product_id") or sid)
                    dl_item = {**catalog_items_by_pid.get(pid, {}), **job}
                    try:
                        dl_out = _invoke_download_fn(
                            eff_download_fn,
                            dl_item,
                            target_root,
                            polygon_geojson=polygon_geojson,
                            plot_id=plot_id,
                            geometry_hash=eff_geometry_hash,
                        )
                        if dl_out is not None and dl_out is not False:
                            bytes_dl = int(dl_out.get("byte_size", 0)) if isinstance(dl_out, Mapping) else 0
                            c_sha = dl_out.get("content_sha256") if isinstance(dl_out, Mapping) else None
                            if isinstance(dl_out, Mapping) and bool(dl_out.get("deduplicated_hit")):
                                deduplicated_hits += 1
                            eff_queue.mark_downloaded(
                                str(job["job_id"]),
                                bytes_downloaded=bytes_dl,
                                content_sha256=str(c_sha) if c_sha else None,
                            )
                            downloaded_scene_ids.append(sid)
                        else:
                            eff_queue.mark_failed(
                                str(job["job_id"]),
                                "download_fn_returned_none_or_false",
                                retryable=True,
                            )
                            download_errors.append({
                                "scene_id": sid,
                                "error": "download_fn_returned_none_or_false",
                            })
                    except Exception as exc:
                        exc_name = type(exc).__name__
                        err_msg = f"{exc_name}: {exc}"
                        if exc_name == "QualityRejectedDownloadError" or any(
                            tok in str(exc) for tok in ("missing_B04_B08", "missing_SCL_dataMask", "missing_VV_band", "qa_valid_fraction")
                        ):
                            eff_queue.mark_rejected_quality(str(job["job_id"]), err_msg)
                        else:
                            retryable_flag = bool(getattr(exc, "retryable", True))
                            if exc_name == "StorageQuotaExceededError":
                                retryable_flag = True
                            eff_queue.mark_failed(str(job["job_id"]), err_msg, retryable=retryable_flag)
                        download_errors.append({
                            "scene_id": sid,
                            "error": err_msg,
                        })
                queue_summary = eff_queue.get_queue_summary(plot_id=plot_id)
            elif target_root is not None and missing_items:
                batch_items = missing_items[:eff_max_downloads] if eff_max_downloads > 0 else []
                for item in batch_items:
                    sid = str(item.get("scene_id") or "")
                    try:
                        dl_out = _invoke_download_fn(
                            eff_download_fn,
                            item,
                            target_root,
                            polygon_geojson=polygon_geojson,
                            plot_id=plot_id,
                            geometry_hash=eff_geometry_hash,
                        )
                        if dl_out is not None and dl_out is not False:
                            if isinstance(dl_out, Mapping) and bool(dl_out.get("deduplicated_hit")):
                                deduplicated_hits += 1
                            downloaded_scene_ids.append(sid)
                    except Exception as exc:
                        download_errors.append({
                            "scene_id": sid,
                            "error": f"{type(exc).__name__}: {exc}",
                        })

            if downloaded_scene_ids:
                external_satellite_download_performed = True
                plot_dir, local_dirs, discoverable = _scan_local_scene_store(
                    scene_store,
                    plot_id,
                    geometry_hash=eff_geometry_hash,
                    committed_keys=committed_keys,
                )

        # 3. Optional Open-Meteo ERA5 weather refresh with +5d causal available_at (non-fatal on error)
        weather_refresh_result: Optional[Dict[str, Any]] = None
        weather_refreshed = False
        weather_refresh_error: Optional[str] = None
        if refresh_weather:
            try:
                eff_wx_cache = weather_cache_path if weather_cache_path is not None else self.weather_cache_path
                if eff_wx_cache is not None:
                    weather_refresh_result = self.weather_client.refresh_weather_cache(
                        polygon_geojson,
                        eff_wx_cache,
                        start_date=start_date,
                        end_date=end_date,
                    )
                else:
                    weather_refresh_result = self.weather_client.fetch_for_polygon(
                        polygon_geojson,
                        start_date=start_date,
                        end_date=end_date,
                    )
                weather_refreshed = bool(
                    isinstance(weather_refresh_result, Mapping)
                    and weather_refresh_result.get("query_succeeded", False)
                )
                if not weather_refreshed and isinstance(weather_refresh_result, Mapping):
                    err_val = weather_refresh_result.get("error")
                    weather_refresh_error = str(err_val) if err_val is not None else "weather_refresh_failed"
            except Exception as exc:
                weather_refreshed = False
                weather_refresh_error = f"{type(exc).__name__}: {exc}"
                weather_refresh_result = {
                    "queried": True,
                    "query_succeeded": False,
                    "error": weather_refresh_error,
                    "days_fetched": 0,
                    "daily_weather": {},
                }

        # 4. Final 6-state completeness reconciliation
        completeness_report = reconcile_historical_archive_completeness(
            plot_id=plot_id,
            geometry_hash=eff_geometry_hash,
            worldline_events=worldline_events,
            local_scene_dirs=local_dirs,
            rejected_scenes=rejected_scenes,
            provider_catalog_result=provider_catalog_result,
            target_start_date=start_date,
            target_end_date=end_date,
            gap_threshold_days=gap_threshold_days,
        )

        # 5. Truthful acquisition mode reporting (NEVER misrepresents local scan as external download)
        if external_satellite_download_performed:
            acquisition_mode = "catalogue_reconciled_with_external_download"
        elif external_catalogue_queried and external_catalogue_succeeded:
            acquisition_mode = "catalogue_reconciled_local_scan"
        elif external_catalogue_queried and not external_catalogue_succeeded:
            acquisition_mode = "catalogue_query_failed_local_scan_fallback"
        else:
            acquisition_mode = "local_scene_store_scan"

        self.acquisition_mode = acquisition_mode
        self.external_catalogue_queried = external_catalogue_queried
        self.external_catalogue_succeeded = external_catalogue_succeeded
        self.external_satellite_download_performed = external_satellite_download_performed
        self.weather_refreshed = weather_refreshed
        self.weather_refresh_error = weather_refresh_error
        self.used_persisted_manifest = used_persisted_manifest
        self.last_queue_summary = queue_summary
        self.last_deduplicated_hits = deduplicated_hits

        return {
            "plot_id": str(plot_id),
            "geometry_hash": eff_geometry_hash,
            "acquisition_mode": acquisition_mode,
            "external_catalogue_queried": external_catalogue_queried,
            "external_catalogue_succeeded": external_catalogue_succeeded,
            "external_satellite_download_performed": external_satellite_download_performed,
            "used_persisted_manifest": used_persisted_manifest,
            "queue_summary": queue_summary,
            "deduplicated_hits": deduplicated_hits,
            "downloaded_scene_ids": downloaded_scene_ids,
            "downloaded_scene_count": len(downloaded_scene_ids),
            "download_errors": download_errors,
            "weather_refreshed": weather_refreshed,
            "weather_refresh_error": weather_refresh_error,
            "weather_refresh_result": weather_refresh_result,
            "scanned_dir": str(plot_dir) if plot_dir is not None else None,
            "scenes": discoverable,
            "discovered_scenes": discoverable,
            "local_safe_dirs": [str(p) for p in local_dirs],
            "provider_catalog_result": provider_catalog_result,
            "archive_completeness": completeness_report,
        }


__all__ = [
    "ARCHIVE_STATUS_AVAILABLE_AND_ASSIMILATED",
    "ARCHIVE_STATUS_AVAILABLE_BUT_REJECTED",
    "ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED",
    "ARCHIVE_STATUS_DOWNLOADED_BUT_NOT_PROCESSED",
    "ARCHIVE_STATUS_UNAVAILABLE_FROM_PROVIDER",
    "ARCHIVE_STATUS_UNKNOWN_AVAILABILITY",
    "ARCHIVE_STATUS_TAXONOMY",
    "GAP_CLASS_ACQUISITION_BACKLOG",
    "GAP_CLASS_PROCESSING_BACKLOG",
    "GAP_CLASS_QUALITY_REJECTION_GAP",
    "GAP_CLASS_UNAVAILABLE_FROM_PROVIDER",
    "GAP_CLASS_UNKNOWN_AVAILABILITY",
    "RECONCILIATION_CONTRACT_VERSION",
    "COPERNICUS_CDSE_STAC_SEARCH_URL",
    "DEFAULT_CDSE_COLLECTIONS",
    "DEFAULT_ARCHIVE_START_DATE",
    "OPEN_METEO_ERA5_ARCHIVE_URL",
    "OPEN_METEO_ERA5_DAILY_VARIABLES",
    "ERA5_PUBLICATION_LAG_DAYS",
    "extract_geojson_bbox",
    "extract_geojson_centroid",
    "CopernicusCDSECatalogueClient",
    "OpenMeteoERA5RefreshClient",
    "save_catalogue_manifest",
    "load_catalogue_manifest",
    "reconcile_historical_archive_completeness",
    "SatelliteCatalogueAcquisitionAdapter",
]
