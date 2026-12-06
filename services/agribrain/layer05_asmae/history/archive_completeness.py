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
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

if sys.platform == "win32":
    import msvcrt
else:  # pragma: no cover
    import fcntl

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

MANIFEST_KIND_FROZEN_BACKFILL = "frozen_historical_backfill"
MANIFEST_KIND_INCREMENTAL_DISCOVERY = "continuous_incremental_discovery"
_FROZEN_MANIFEST_KIND_ALIASES = frozenset({
    MANIFEST_KIND_FROZEN_BACKFILL,
    "frozen_backfill",
    "frozen",
    "historical_backfill",
})
DEFAULT_MANIFEST_MAX_AGE_SECONDS = 3600.0
DEFAULT_DISCOVERY_OVERLAP_DAYS = 14
DEFAULT_PROSPECTIVE_WINDOW_DAYS = 45
DEFAULT_PROSPECTIVE_QUOTA_RATIO = 0.75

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


def _utc_iso(dt: Optional[datetime] = None) -> str:
    eff = dt.astimezone(timezone.utc) if dt is not None else datetime.now(timezone.utc)
    return eff.isoformat().replace("+00:00", "Z")


def _canonical_geometry_key(raw: Any) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    if txt.lower().startswith("sha256:"):
        return txt[7:].strip().lower()
    return txt


def _normalize_manifest_kind(raw: Any) -> str:
    txt = str(raw or "").strip().lower()
    if not txt:
        return ""
    if txt in _FROZEN_MANIFEST_KIND_ALIASES:
        return MANIFEST_KIND_FROZEN_BACKFILL
    if txt in {MANIFEST_KIND_INCREMENTAL_DISCOVERY, "incremental_discovery", "incremental"}:
        return MANIFEST_KIND_INCREMENTAL_DISCOVERY
    return txt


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
            or feature.get("acquisition_time")
            or _infer_datetime_from_name(scene_id)
        )
        acq_dt = _parse_utc_datetime(acq_raw)
        acq_iso = acq_dt.isoformat().replace("+00:00", "Z") if acq_dt is not None else None

        pub_raw = (
            props.get("published")
            or props.get("created")
            or feature.get("provider_publication_time")
            or props.get("provider_publication_time")
            or props.get("updated")
        )
        pub_dt = _parse_utc_datetime(pub_raw)
        pub_iso = pub_dt.isoformat().replace("+00:00", "Z") if pub_dt is not None else None

        upd_raw = (
            props.get("updated")
            or feature.get("provider_updated_time")
            or props.get("provider_updated_time")
            or pub_raw
        )
        upd_dt = _parse_utc_datetime(upd_raw)
        upd_iso = upd_dt.isoformat().replace("+00:00", "Z") if upd_dt is not None else None

        disc_raw = feature.get("discovery_time") or props.get("discovery_time")
        disc_dt = _parse_utc_datetime(disc_raw)
        disc_iso = disc_dt.isoformat().replace("+00:00", "Z") if disc_dt is not None else None

        processing_baseline = (
            str(
                props.get("s2:processing_baseline")
                or feature.get("processing_baseline")
                or props.get("processing:version")
                or ""
            ).strip()
            or None
        )
        product_version = (
            str(
                props.get("version")
                or props.get("processing:version")
                or feature.get("product_version")
                or processing_baseline
                or ""
            ).strip()
            or None
        )
        product_checksum = (
            str(props.get("file:checksum") or feature.get("product_checksum") or "").strip()
            or None
        )
        tile_id = (
            str(
                props.get("s2:mgrs_tile")
                or props.get("grid:code")
                or props.get("tile_id")
                or feature.get("tile_id")
                or ""
            ).strip()
            or None
        )
        supersedes_scene_id = (
            str(
                feature.get("supersedes_scene_id")
                or props.get("supersedes_scene_id")
                or props.get("replaces_scene_id")
                or ""
            ).strip()
            or None
        )

        cloud_cover = _finite_float(
            props.get("eo:cloud_cover")
            if props.get("eo:cloud_cover") is not None
            else props.get("cloudCover")
        )

        rec: Dict[str, Any] = {
            "scene_id": scene_id,
            "provider_product_id": provider_product_id or scene_id,
            "sensor": sensor,
            "acquisition_datetime": acq_iso,
            "acquisition_time": acq_iso,
            "provider_publication_time": pub_iso,
            "provider_updated_time": upd_iso,
            "discovery_time": disc_iso,
            "cloud_cover": cloud_cover,
            "collection": collection,
        }
        if processing_baseline is not None:
            rec["processing_baseline"] = processing_baseline
        if product_version is not None:
            rec["product_version"] = product_version
        if product_checksum is not None:
            rec["product_checksum"] = product_checksum
        if tile_id is not None:
            rec["tile_id"] = tile_id
        if supersedes_scene_id is not None:
            rec["supersedes_scene_id"] = supersedes_scene_id
        return rec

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

                now_disc_iso = _utc_iso()
                for feat in features:
                    norm = self._normalize_stac_item(feat)
                    if norm is None:
                        continue
                    if not norm.get("discovery_time"):
                        norm["discovery_time"] = now_disc_iso
                    dedup_key = _canonical_scene_key(norm["scene_id"]) or _canonical_scene_key(norm["provider_product_id"])
                    if dedup_key:
                        if dedup_key not in items_by_key:
                            items_by_key[dedup_key] = norm
                        else:
                            reconciled = reconcile_catalog_items_with_reprocessing(
                                [items_by_key[dedup_key]],
                                [norm],
                                discovered_at=now_disc_iso,
                            )
                            if reconciled["items"]:
                                items_by_key[dedup_key] = reconciled["items"][0]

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
                "discovered_at": _utc_iso(),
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
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        plot_id: Optional[str] = None,
        geometry_hash: Optional[str] = None,
        manifest_kind: Optional[str] = None,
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
        eff_tenant = str(tenant_id or "").strip()
        eff_farm = str(farm_id or "").strip()
        eff_plot = str(plot_id or "").strip()
        eff_gh = str(geometry_hash or "").strip()
        eff_kind = _normalize_manifest_kind(manifest_kind) if manifest_kind else ""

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
            if eff_tenant:
                err_payload["tenant_id"] = eff_tenant
            if eff_farm:
                err_payload["farm_id"] = eff_farm
            if eff_plot:
                err_payload["plot_id"] = eff_plot
            if eff_gh:
                err_payload["geometry_hash"] = eff_gh
            if eff_kind:
                err_payload["manifest_kind"] = eff_kind
            err_payload["manifest_sha256"] = _manifest_sha256(err_payload)
            return err_payload

        collected_items: List[Dict[str, Any]] = []
        verified_covered_windows: List[Dict[str, Any]] = []
        incomplete_windows: List[Dict[str, Any]] = []
        partition_errors: List[str] = []
        total_pages_fetched = 0
        partitions_queried = 0

        def _query_window(w_start: date, w_end: date) -> None:
            nonlocal total_pages_fetched, partitions_queried, collected_items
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

            raw_res_items = [dict(it) for it in (res.get("items") or ()) if isinstance(it, Mapping)]
            if raw_res_items:
                rec_out = reconcile_catalog_items_with_reprocessing(collected_items, raw_res_items)
                collected_items = rec_out["items"]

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
            collected_items,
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
        req_id = compute_catalogue_request_identity(
            provider=self.provider,
            collections=eff_collections,
            bbox=bbox,
            polygon_geojson=polygon_geojson,
            tenant_id=eff_tenant,
            farm_id=eff_farm,
            plot_id=eff_plot,
            geometry_hash=eff_gh,
        )

        manifest: Dict[str, Any] = {
            "queried": True,
            "query_succeeded": query_succeeded,
            "provider": self.provider,
            "start_date": start_str,
            "end_date": end_str,
            "bbox": bbox,
            "collections": list(eff_collections),
            "request_identity": req_id,
            "discovered_at": _utc_iso(),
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
        if eff_tenant:
            manifest["tenant_id"] = eff_tenant
        if eff_farm:
            manifest["farm_id"] = eff_farm
        if eff_plot:
            manifest["plot_id"] = eff_plot
        if eff_gh:
            manifest["geometry_hash"] = eff_gh
        if eff_kind:
            manifest["manifest_kind"] = eff_kind
        manifest["manifest_sha256"] = _manifest_sha256(manifest)
        return manifest


def _manifest_sha256(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "manifest_sha256"}
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _state_sha256(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "state_sha256"}
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def compute_catalogue_request_identity(
    *,
    provider: str = CopernicusCDSECatalogueClient.provider,
    collections: Sequence[str] = DEFAULT_CDSE_COLLECTIONS,
    bbox: Optional[Sequence[float]] = None,
    polygon_geojson: Any = None,
    tenant_id: str = "",
    farm_id: str = "",
    plot_id: str = "",
    geometry_hash: str = "",
) -> str:
    """Compute a deterministic SHA-256 request identity binding scope, polygon/bbox, provider, and collections."""
    eff_bbox: Optional[List[float]] = None
    if bbox is not None and len(bbox) >= 4:
        eff_bbox = [round(float(bbox[i]), 6) for i in range(4)]
    elif polygon_geojson is not None:
        with contextlib.suppress(Exception):
            eff_bbox = [round(float(v), 6) for v in extract_geojson_bbox(polygon_geojson)]

    poly_sha: Optional[str] = None
    if isinstance(polygon_geojson, Mapping):
        canon_poly = json.dumps(polygon_geojson, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)
        poly_sha = hashlib.sha256(canon_poly.encode("utf-8")).hexdigest()

    body = {
        "provider": str(provider or "").strip(),
        "collections": [str(c).strip() for c in (collections or ()) if str(c).strip()],
        "bbox": eff_bbox,
        "polygon_sha256": poly_sha,
        "tenant_id": str(tenant_id or "").strip(),
        "farm_id": str(farm_id or "").strip(),
        "plot_id": str(plot_id or "").strip(),
        "geometry_hash": _canonical_geometry_key(geometry_hash),
    }
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def compute_catalogue_scope_key(
    *,
    tenant_id: str = "",
    farm_id: str = "",
    plot_id: str = "",
    geometry_hash: str = "",
    request_identity: str = "",
) -> str:
    """Compute deterministic scope key isolating tenant, farm, plot, geometry, and request identity."""
    body = {
        "tenant_id": str(tenant_id or "").strip(),
        "farm_id": str(farm_id or "").strip(),
        "plot_id": str(plot_id or "").strip(),
        "geometry_hash": _canonical_geometry_key(geometry_hash),
        "request_identity": str(request_identity or "").strip(),
    }
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _merge_covered_windows(windows: Sequence[Mapping[str, Any]]) -> List[Dict[str, str]]:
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
        return []
    intervals.sort(key=lambda pair: (pair[0], pair[1]))
    merged: List[Tuple[date, date]] = [intervals[0]]
    for ws, we in intervals[1:]:
        cur_s, cur_e = merged[-1]
        if ws <= cur_e + timedelta(days=1):
            merged[-1] = (cur_s, max(cur_e, we))
        else:
            merged.append((ws, we))
    return [{"start_date": s.isoformat(), "end_date": e.isoformat()} for s, e in merged]


def _union_intervals_cover(windows: Sequence[Mapping[str, Any]], lo_d: date, hi_d: date) -> bool:
    """Return True iff [lo_d, hi_d] is completely covered by the merged union of date windows."""
    merged = _merge_covered_windows(windows)
    if not merged:
        return False
    return any(
        date.fromisoformat(w["start_date"]) <= lo_d and date.fromisoformat(w["end_date"]) >= hi_d
        for w in merged
    )


def _atomic_write_json(out_path: Path, payload: Mapping[str, Any]) -> Path:
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(dict(payload), indent=2, sort_keys=True, default=str, ensure_ascii=True) + "\n"
    tmp = path.with_name(
        f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
    )
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    last_exc: Optional[Exception] = None
    for attempt in range(12):
        try:
            os.replace(tmp, path)
            return path
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.01 * (attempt + 1))
    with contextlib.suppress(OSError):
        tmp.unlink(missing_ok=True)
    if last_exc is not None:
        raise last_exc
    return path


def build_frozen_backfill_manifest(
    payload: Mapping[str, Any],
    *,
    plot_id: str,
    geometry_hash: str = "",
    tenant_id: str = "",
    farm_id: str = "",
    polygon_geojson: Any = None,
    discovered_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Wrap or tag a completed historical manifest as a scoped, digest-sealed frozen backfill manifest."""
    out = dict(payload)
    out["manifest_kind"] = MANIFEST_KIND_FROZEN_BACKFILL
    out["plot_id"] = str(plot_id).strip()
    if str(tenant_id or "").strip():
        out["tenant_id"] = str(tenant_id).strip()
    if str(farm_id or "").strip():
        out["farm_id"] = str(farm_id).strip()
    if str(geometry_hash or "").strip():
        out["geometry_hash"] = str(geometry_hash).strip()
    if not out.get("discovered_at"):
        out["discovered_at"] = discovered_at or _utc_iso()
    if polygon_geojson is not None and not out.get("bbox"):
        out["bbox"] = extract_geojson_bbox(polygon_geojson)
    out["request_identity"] = compute_catalogue_request_identity(
        provider=str(out.get("provider") or CopernicusCDSECatalogueClient.provider),
        collections=out.get("collections") or DEFAULT_CDSE_COLLECTIONS,
        bbox=out.get("bbox"),
        polygon_geojson=polygon_geojson,
        tenant_id=str(out.get("tenant_id") or ""),
        farm_id=str(out.get("farm_id") or ""),
        plot_id=str(out.get("plot_id") or ""),
        geometry_hash=str(out.get("geometry_hash") or ""),
    )
    out["manifest_sha256"] = _manifest_sha256(out)
    return out


def validate_catalogue_manifest(
    manifest: Optional[Mapping[str, Any]],
    *,
    plot_id: str,
    geometry_hash: str = "",
    tenant_id: str = "",
    farm_id: str = "",
    polygon_geojson: Any = None,
    provider: str = CopernicusCDSECatalogueClient.provider,
    collections: Optional[Sequence[str]] = None,
    start_date: str = DEFAULT_ARCHIVE_START_DATE,
    end_date: Optional[str] = None,
    request_identity: Optional[str] = None,
    manifest_path: Optional[Path] = None,
    manifest_max_age_seconds: Optional[float] = DEFAULT_MANIFEST_MAX_AGE_SECONDS,
    require_interval_coverage: bool = True,
    require_freshness: bool = True,
    allow_legacy_frozen_without_request_identity: bool = True,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Validate manifest scope, request_identity, interval coverage, pagination, digest, and freshness."""
    now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    req_start_d = _parse_iso_date(start_date) or date.fromisoformat(DEFAULT_ARCHIVE_START_DATE)
    req_end_d = _parse_iso_date(end_date) if end_date is not None else now.date()
    if req_end_d is None:
        req_end_d = now.date()

    eff_collections = [
        str(c).strip()
        for c in (collections if collections is not None else DEFAULT_CDSE_COLLECTIONS)
        if str(c).strip()
    ]
    eff_plot_id = str(plot_id or "").strip()
    eff_gh = str(geometry_hash or "").strip()
    eff_tenant = str(tenant_id or "").strip()
    eff_farm = str(farm_id or "").strip()

    expected_bbox: Optional[List[float]] = None
    if polygon_geojson is not None:
        with contextlib.suppress(Exception):
            expected_bbox = extract_geojson_bbox(polygon_geojson)
    expected_req_id = request_identity or compute_catalogue_request_identity(
        provider=provider,
        collections=eff_collections,
        bbox=expected_bbox,
        polygon_geojson=polygon_geojson,
        tenant_id=eff_tenant,
        farm_id=eff_farm,
        plot_id=eff_plot_id,
        geometry_hash=eff_gh,
    )

    if not isinstance(manifest, Mapping):
        return {
            "valid": False,
            "rejection_reasons": ["manifest_missing_or_not_mapping"],
            "manifest_kind": "",
            "manifest_start_date": None,
            "manifest_end_date": None,
            "requested_start_date": req_start_d.isoformat(),
            "requested_end_date": req_end_d.isoformat(),
            "discovered_at": None,
            "age_seconds": None,
            "request_identity": expected_req_id,
        }

    reasons: List[str] = []
    manifest_kind = _normalize_manifest_kind(manifest.get("manifest_kind"))

    if not bool(manifest.get("queried", False)) or not bool(manifest.get("query_succeeded", False)):
        reasons.append("manifest_query_not_succeeded")
    if (
        not bool(manifest.get("pagination_complete", False))
        or bool(manifest.get("truncated_by_max_pages", False))
        or bool(manifest.get("incomplete_windows"))
    ):
        reasons.append("manifest_pagination_incomplete")

    m_sha = str(manifest.get("manifest_sha256") or "").strip().lower()
    if not m_sha:
        reasons.append("missing_integrity_digest")
    elif len(m_sha) != 64 or _manifest_sha256(manifest) != m_sha:
        reasons.append("integrity_digest_mismatch")

    items = manifest.get("items")
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        reasons.append("manifest_items_invalid")
    elif "unique_item_count" in manifest:
        try:
            if int(manifest["unique_item_count"]) != len(items):
                reasons.append("manifest_item_count_mismatch")
        except (TypeError, ValueError):
            reasons.append("manifest_item_count_invalid")

    # 4-part scope validation (tenant_id, farm_id, plot_id, geometry_hash)
    m_plot = str(manifest.get("plot_id") or "").strip()
    if not m_plot:
        reasons.append("missing_manifest_plot_id")
    elif m_plot != eff_plot_id:
        reasons.append("plot_id_mismatch")

    m_gh = str(manifest.get("geometry_hash") or "").strip()
    if eff_gh:
        if not m_gh:
            reasons.append("missing_manifest_geometry_hash")
        elif _canonical_geometry_key(m_gh) != _canonical_geometry_key(eff_gh):
            reasons.append("geometry_hash_mismatch")
    elif m_gh:
        reasons.append("unexpected_manifest_geometry_hash")

    m_tenant = str(manifest.get("tenant_id") or "").strip()
    if eff_tenant:
        if not m_tenant:
            reasons.append("missing_manifest_tenant_id")
        elif m_tenant != eff_tenant:
            reasons.append("tenant_id_mismatch")
    elif m_tenant:
        reasons.append("unexpected_manifest_tenant_id")

    m_farm = str(manifest.get("farm_id") or "").strip()
    if eff_farm:
        if not m_farm:
            reasons.append("missing_manifest_farm_id")
        elif m_farm != eff_farm:
            reasons.append("farm_id_mismatch")
    elif m_farm:
        reasons.append("unexpected_manifest_farm_id")

    # Request identity, provider, collections, bbox
    m_provider = str(manifest.get("provider") or "").strip()
    if m_provider != str(provider or "").strip():
        reasons.append("provider_mismatch")

    m_collections = manifest.get("collections")
    if (
        not isinstance(m_collections, Sequence)
        or isinstance(m_collections, (str, bytes))
        or [str(c).strip() for c in m_collections if str(c).strip()] != eff_collections
    ):
        reasons.append("collections_mismatch")

    if expected_bbox is not None:
        m_bbox = manifest.get("bbox")
        if not isinstance(m_bbox, Sequence) or isinstance(m_bbox, (str, bytes)) or len(m_bbox) < 4:
            reasons.append("missing_manifest_bbox")
        else:
            try:
                if any(abs(float(m_bbox[i]) - float(expected_bbox[i])) > 1e-6 for i in range(4)):
                    reasons.append("bbox_mismatch")
            except (TypeError, ValueError):
                reasons.append("invalid_manifest_bbox")

    m_req_id = str(manifest.get("request_identity") or "").strip()
    if m_req_id:
        if m_req_id != expected_req_id:
            reasons.append("request_identity_mismatch")
    elif not allow_legacy_frozen_without_request_identity:
        reasons.append("missing_manifest_request_identity")

    # Temporal interval coverage
    m_start_d = _parse_iso_date(manifest.get("start_date"))
    m_end_d = _parse_iso_date(manifest.get("end_date"))
    vcw = manifest.get("verified_covered_windows")
    if m_start_d is None or m_end_d is None or m_end_d < m_start_d:
        reasons.append("invalid_manifest_temporal_bounds")
    else:
        if not isinstance(vcw, Sequence) or isinstance(vcw, (str, bytes)) or len(vcw) == 0:
            reasons.append("missing_verified_covered_windows")
        elif not _union_intervals_cover(vcw, m_start_d, m_end_d):
            reasons.append("verified_windows_do_not_cover_manifest_bounds")

        if require_interval_coverage:
            if m_start_d > req_start_d:
                reasons.append("manifest_start_after_requested_start")
            if m_end_d < req_end_d:
                reasons.append("manifest_end_before_requested_end")
            if (
                isinstance(vcw, Sequence)
                and not isinstance(vcw, (str, bytes))
                and len(vcw) > 0
                and not _union_intervals_cover(vcw, req_start_d, req_end_d)
            ):
                reasons.append("verified_windows_do_not_cover_requested_interval")

    # Discovery freshness
    disc_raw = (
        manifest.get("discovered_at")
        or manifest.get("last_discovered_at")
        or manifest.get("generated_at")
        or manifest.get("created_at")
        or manifest.get("updated_at")
    )
    discovered_dt: Optional[datetime] = None
    if disc_raw is not None:
        discovered_dt = _parse_utc_datetime(disc_raw)
        if discovered_dt is None:
            reasons.append("invalid_manifest_discovered_at")
    elif manifest_path is not None and Path(manifest_path).is_file():
        with contextlib.suppress(OSError):
            discovered_dt = datetime.fromtimestamp(Path(manifest_path).stat().st_mtime, tz=timezone.utc)

    age_seconds: Optional[float] = None
    if discovered_dt is not None:
        if discovered_dt > now + timedelta(seconds=60):
            reasons.append("manifest_discovered_at_in_future")
        age_seconds = max(0.0, (now - discovered_dt).total_seconds())
        if require_freshness and manifest_max_age_seconds is not None:
            if age_seconds > max(0.0, float(manifest_max_age_seconds)):
                reasons.append("manifest_stale")
    elif require_freshness and manifest_max_age_seconds is not None:
        reasons.append("missing_discovery_timestamp")

    return {
        "valid": len(reasons) == 0,
        "rejection_reasons": reasons,
        "manifest_kind": manifest_kind or "legacy_frozen",
        "manifest_start_date": m_start_d.isoformat() if m_start_d else None,
        "manifest_end_date": m_end_d.isoformat() if m_end_d else None,
        "requested_start_date": req_start_d.isoformat(),
        "requested_end_date": req_end_d.isoformat(),
        "discovered_at": _utc_iso(discovered_dt) if discovered_dt is not None else None,
        "age_seconds": age_seconds,
        "request_identity": expected_req_id,
    }


def _reproc_slot_key(item: Mapping[str, Any]) -> Optional[Tuple[str, str, str]]:
    sensor = str(item.get("sensor") or "").strip().lower()
    acq = str(item.get("acquisition_datetime") or item.get("acquisition_time") or "").strip()
    tile = str(item.get("tile_id") or "").strip().upper()
    if not sensor or sensor == "unknown" or not acq:
        return None
    return (sensor, acq, tile)


def _item_version_rank(item: Mapping[str, Any]) -> Tuple[str, str, str]:
    pub_or_upd = str(
        item.get("provider_updated_time")
        or item.get("provider_publication_time")
        or ""
    ).strip()
    baseline_or_ver = str(
        item.get("processing_baseline")
        or item.get("product_version")
        or ""
    ).strip()
    disc = str(item.get("discovery_time") or "").strip()
    return (pub_or_upd, baseline_or_ver, disc)


def _same_acquisition_product_prefix(sid_a: str, sid_b: str) -> bool:
    a = _canonical_scene_key(sid_a)
    b = _canonical_scene_key(sid_b)
    if not a or not b:
        return False
    # Strip trailing processing baseline / version tags like _N0510 / _V2 / _REPROC
    a_stem = re.sub(r"(_n\d{4}|_v\d+|_reproc\d*)$", "", a)
    b_stem = re.sub(r"(_n\d{4}|_v\d+|_reproc\d*)$", "", b)
    if a_stem == b_stem and (a_stem != a or b_stem != b):
        return True
    # Sentinel-2 SAFE naming: S2A_MSIL2A_20261115T103021_N0510_R108_T31SDA...
    a_s2 = re.sub(r"_n\d{4}_", "_NXXXX_", a)
    b_s2 = re.sub(r"_n\d{4}_", "_NXXXX_", b)
    return a_s2 == b_s2 and a_s2 != a


def reconcile_catalog_items_with_reprocessing(
    existing_items: Sequence[Mapping[str, Any]],
    new_items: Sequence[Mapping[str, Any]],
    *,
    discovered_at: Optional[str] = None,
    previous_discovered_at: Optional[str] = None,
    previous_watermark_date: Optional[date] = None,
) -> Dict[str, Any]:
    """Merge existing and newly discovered catalog items, reconciling reprocessed & delayed-publication scenes."""
    disc_iso = discovered_at or _utc_iso()
    prev_disc_dt = _parse_utc_datetime(previous_discovered_at)
    items_by_key: Dict[str, Dict[str, Any]] = {}
    slot_to_key: Dict[Tuple[str, str, str], str] = {}
    reprocessed_products: List[Dict[str, Any]] = []
    delayed_publications: List[Dict[str, Any]] = []

    def _primary_key(rec: Mapping[str, Any]) -> str:
        return _canonical_scene_key(rec.get("scene_id")) or _canonical_scene_key(rec.get("provider_product_id"))

    for raw in existing_items or ():
        if not isinstance(raw, Mapping):
            continue
        rec = dict(raw)
        if not rec.get("acquisition_time") and rec.get("acquisition_datetime"):
            rec["acquisition_time"] = rec["acquisition_datetime"]
        if not rec.get("acquisition_datetime") and rec.get("acquisition_time"):
            rec["acquisition_datetime"] = rec["acquisition_time"]
        pk = _primary_key(rec)
        if not pk:
            continue
        items_by_key[pk] = rec
        sk = _reproc_slot_key(rec)
        if sk is not None:
            slot_to_key.setdefault(sk, pk)

    for raw_new in new_items or ():
        if not isinstance(raw_new, Mapping):
            continue
        inc = dict(raw_new)
        if not inc.get("acquisition_time") and inc.get("acquisition_datetime"):
            inc["acquisition_time"] = inc["acquisition_datetime"]
        if not inc.get("acquisition_datetime") and inc.get("acquisition_time"):
            inc["acquisition_datetime"] = inc["acquisition_time"]
        if not inc.get("discovery_time"):
            inc["discovery_time"] = disc_iso

        pk = _primary_key(inc)
        if not pk:
            continue

        # Track delayed provider publication
        acq_dt = _parse_utc_datetime(inc.get("acquisition_datetime"))
        pub_dt = _parse_utc_datetime(inc.get("provider_publication_time"))
        if acq_dt is not None and pub_dt is not None:
            delay_s = (pub_dt - acq_dt).total_seconds()
            is_delayed = delay_s > 86400.0 or (
                previous_watermark_date is not None
                and acq_dt.date() <= previous_watermark_date
                and prev_disc_dt is not None
                and pub_dt > prev_disc_dt
            )
            if is_delayed:
                inc["delayed_publication"] = True
                inc["publication_delay_seconds"] = round(max(0.0, delay_s), 2)
                delayed_publications.append({
                    "scene_id": inc.get("scene_id"),
                    "acquisition_time": inc.get("acquisition_datetime"),
                    "provider_publication_time": inc.get("provider_publication_time"),
                    "discovery_time": inc.get("discovery_time"),
                    "publication_delay_seconds": inc["publication_delay_seconds"],
                })

        # 1. Exact key match (same scene_id / provider_product_id)
        if pk in items_by_key:
            old = items_by_key[pk]
            old_ver = (
                old.get("processing_baseline"),
                old.get("product_version"),
                old.get("product_checksum"),
            )
            new_ver = (
                inc.get("processing_baseline"),
                inc.get("product_version"),
                inc.get("product_checksum"),
            )
            old_upd = str(old.get("provider_updated_time") or old.get("provider_publication_time") or "")
            new_upd = str(inc.get("provider_updated_time") or inc.get("provider_publication_time") or "")
            ver_changed = any(new_ver) and new_ver != old_ver
            upd_newer = bool(new_upd and (not old_upd or new_upd > old_upd))
            if ver_changed or upd_newer:
                merged_rec = dict(old)
                merged_rec.update(inc)
                merged_rec["first_discovered_at"] = old.get("first_discovered_at") or old.get("discovery_time") or inc.get("discovery_time")
                merged_rec["reprocessed"] = True
                merged_rec["reprocessed_at"] = inc.get("discovery_time") or disc_iso
                if old.get("product_version") is not None:
                    merged_rec["previous_product_version"] = old.get("product_version")
                items_by_key[pk] = merged_rec
                reprocessed_products.append({
                    "reconciliation_kind": "in_place_update",
                    "previous_scene_id": old.get("scene_id"),
                    "new_scene_id": merged_rec.get("scene_id"),
                    "acquisition_datetime": merged_rec.get("acquisition_datetime"),
                    "previous_version": old.get("product_version") or old.get("processing_baseline"),
                    "new_version": merged_rec.get("product_version") or merged_rec.get("processing_baseline"),
                    "provider_publication_time": merged_rec.get("provider_publication_time"),
                    "discovery_time": merged_rec.get("discovery_time"),
                })
            continue

        # 2. Check explicit superseding or same physical acquisition slot with reprocessing evidence
        supersedes_raw = _canonical_scene_key(inc.get("supersedes_scene_id"))
        matched_old_pk: Optional[str] = None
        if supersedes_raw and supersedes_raw in items_by_key:
            matched_old_pk = supersedes_raw
        else:
            sk = _reproc_slot_key(inc)
            if sk is not None and sk in slot_to_key:
                cand_pk = slot_to_key[sk]
                cand_old = items_by_key.get(cand_pk)
                if cand_old is not None:
                    same_tile = bool(sk[2])
                    has_prefix_match = _same_acquisition_product_prefix(
                        str(cand_old.get("scene_id") or ""),
                        str(inc.get("scene_id") or ""),
                    )
                    ver_differs = (
                        (inc.get("processing_baseline") and cand_old.get("processing_baseline") and inc.get("processing_baseline") != cand_old.get("processing_baseline"))
                        or (inc.get("product_version") and cand_old.get("product_version") and inc.get("product_version") != cand_old.get("product_version"))
                        or (inc.get("product_checksum") and cand_old.get("product_checksum") and inc.get("product_checksum") != cand_old.get("product_checksum"))
                    )
                    pub_newer = (
                        bool(inc.get("provider_publication_time"))
                        and bool(cand_old.get("provider_publication_time"))
                        and str(inc.get("provider_publication_time")) > str(cand_old.get("provider_publication_time"))
                    )
                    if (same_tile and (ver_differs or pub_newer)) or (has_prefix_match and (ver_differs or pub_newer or _item_version_rank(inc) >= _item_version_rank(cand_old))):
                        matched_old_pk = cand_pk

        if matched_old_pk is not None and matched_old_pk in items_by_key:
            old = items_by_key[matched_old_pk]
            if _item_version_rank(inc) >= _item_version_rank(old) or supersedes_raw:
                items_by_key.pop(matched_old_pk, None)
                inc["supersedes_scene_id"] = old.get("scene_id")
                inc["reprocessed"] = True
                inc["reprocessed_at"] = inc.get("discovery_time") or disc_iso
                inc["first_discovered_at"] = old.get("first_discovered_at") or old.get("discovery_time") or inc.get("discovery_time")
                items_by_key[pk] = inc
                sk = _reproc_slot_key(inc)
                if sk is not None:
                    slot_to_key[sk] = pk
                reprocessed_products.append({
                    "reconciliation_kind": "superseded_product",
                    "previous_scene_id": old.get("scene_id"),
                    "new_scene_id": inc.get("scene_id"),
                    "acquisition_datetime": inc.get("acquisition_datetime"),
                    "previous_version": old.get("product_version") or old.get("processing_baseline"),
                    "new_version": inc.get("product_version") or inc.get("processing_baseline"),
                    "provider_publication_time": inc.get("provider_publication_time"),
                    "discovery_time": inc.get("discovery_time"),
                })
            continue

        # 3. Brand new item
        inc.setdefault("first_discovered_at", inc.get("discovery_time") or disc_iso)
        items_by_key[pk] = inc
        sk = _reproc_slot_key(inc)
        if sk is not None:
            slot_to_key.setdefault(sk, pk)

    merged_items = sorted(
        items_by_key.values(),
        key=lambda rec: (str(rec.get("acquisition_datetime") or ""), str(rec.get("scene_id") or "")),
    )
    return {
        "items": merged_items,
        "reprocessed_products": reprocessed_products,
        "delayed_publications": delayed_publications,
    }


class _DiscoveryWatermarkLock:
    """In-process RLock + cross-process exclusive advisory file lock for watermark envelopes."""

    _THREAD_LOCKS_GUARD = threading.Lock()
    _THREAD_LOCKS: Dict[str, threading.RLock] = {}

    def __init__(self, target_path: Path, timeout_s: float = 15.0) -> None:
        resolved = Path(target_path).resolve()
        self.lock_path = resolved.with_name(f".{resolved.name}.lock")
        self.timeout_s = max(0.5, float(timeout_s))
        self._fh = None
        self._rlock: Optional[threading.RLock] = None
        self._thread_locked = False

    @classmethod
    def _get_thread_lock(cls, lock_path: Path) -> threading.RLock:
        key = str(lock_path)
        with cls._THREAD_LOCKS_GUARD:
            lock = cls._THREAD_LOCKS.get(key)
            if lock is None:
                lock = threading.RLock()
                cls._THREAD_LOCKS[key] = lock
            return lock

    def __enter__(self) -> "_DiscoveryWatermarkLock":
        deadline = time.monotonic() + self.timeout_s
        self._rlock = self._get_thread_lock(self.lock_path)
        if not self._rlock.acquire(timeout=self.timeout_s):
            raise TimeoutError(f"Timed out waiting for discovery watermark thread lock: {self.lock_path}")
        self._thread_locked = True
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.lock_path.open("a+b")
            if sys.platform == "win32":
                self._fh.seek(0, os.SEEK_END)
                if self._fh.tell() == 0:
                    self._fh.write(b"\x00")
                    self._fh.flush()
                while True:
                    try:
                        self._fh.seek(0)
                        msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out waiting for discovery watermark lock: {self.lock_path}")
                        time.sleep(0.01)
            else:  # pragma: no cover
                while True:
                    try:
                        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out waiting for discovery watermark lock: {self.lock_path}")
                        time.sleep(0.01)
            return self
        except BaseException:
            if self._fh is not None:
                with contextlib.suppress(Exception):
                    self._fh.close()
                self._fh = None
            if self._thread_locked and self._rlock is not None:
                self._thread_locked = False
                self._rlock.release()
            raise

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        try:
            if self._fh is not None:
                try:
                    if sys.platform == "win32":
                        self._fh.seek(0)
                        msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:  # pragma: no cover
                        fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                finally:
                    self._fh.close()
                    self._fh = None
        finally:
            if self._thread_locked and self._rlock is not None:
                self._thread_locked = False
                self._rlock.release()


def save_discovery_watermark(
    watermark_path: Path,
    state: Mapping[str, Any],
    *,
    tenant_id: str = "",
    farm_id: str = "",
    plot_id: str = "",
    geometry_hash: str = "",
    request_identity: str = "",
) -> Path:
    """Atomically persist scope-isolated incremental discovery watermark & reconciled items."""
    out_path = Path(watermark_path)
    eff_t = str(tenant_id or state.get("tenant_id") or "").strip()
    eff_f = str(farm_id or state.get("farm_id") or "").strip()
    eff_p = str(plot_id or state.get("plot_id") or "").strip()
    eff_gh = str(geometry_hash or state.get("geometry_hash") or "").strip()
    eff_req = str(request_identity or state.get("request_identity") or "").strip()
    scope_key = compute_catalogue_scope_key(
        tenant_id=eff_t,
        farm_id=eff_f,
        plot_id=eff_p,
        geometry_hash=eff_gh,
        request_identity=eff_req,
    )

    entry = dict(state)
    entry["tenant_id"] = eff_t
    entry["farm_id"] = eff_f
    entry["plot_id"] = eff_p
    entry["geometry_hash"] = eff_gh
    entry["request_identity"] = eff_req
    entry["scope_key"] = scope_key
    entry["manifest_kind"] = MANIFEST_KIND_INCREMENTAL_DISCOVERY
    entry["state_sha256"] = _state_sha256(entry)

    with _DiscoveryWatermarkLock(out_path):
        envelope: Dict[str, Any] = {
            "schema_version": "asmae_catalogue_discovery_watermark_v1",
            "scopes": {},
        }
        if out_path.is_file():
            raw_text = ""
            for attempt in range(8):
                try:
                    raw_text = out_path.read_text(encoding="utf-8")
                    break
                except PermissionError:
                    if attempt == 7:
                        raise
                    time.sleep(0.01 * (attempt + 1))
            if raw_text.strip():
                with contextlib.suppress(json.JSONDecodeError):
                    loaded = json.loads(raw_text)
                    if isinstance(loaded, dict) and isinstance(loaded.get("scopes"), dict):
                        envelope = loaded

        scopes = dict(envelope.get("scopes") or {})
        scopes[scope_key] = entry
        envelope["scopes"] = scopes
        envelope["updated_at"] = _utc_iso()
        return _atomic_write_json(out_path, envelope)


def load_discovery_watermark(
    watermark_path: Path,
    *,
    tenant_id: str = "",
    farm_id: str = "",
    plot_id: str = "",
    geometry_hash: str = "",
    request_identity: str = "",
) -> Optional[Dict[str, Any]]:
    """Load and verify scope-isolated incremental discovery watermark state."""
    path = Path(watermark_path)
    eff_t = str(tenant_id or "").strip()
    eff_f = str(farm_id or "").strip()
    eff_p = str(plot_id or "").strip()
    eff_gh = str(geometry_hash or "").strip()
    eff_req = str(request_identity or "").strip()
    scope_key = compute_catalogue_scope_key(
        tenant_id=eff_t,
        farm_id=eff_f,
        plot_id=eff_p,
        geometry_hash=eff_gh,
        request_identity=eff_req,
    )

    with _DiscoveryWatermarkLock(path):
        if not path.is_file():
            return None
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
    if not isinstance(parsed, dict):
        return None

    scopes = parsed.get("scopes")
    if not isinstance(scopes, Mapping):
        return None
    entry = scopes.get(scope_key)
    if not isinstance(entry, Mapping):
        return None

    digest = str(entry.get("state_sha256") or "").strip().lower()
    if not digest or _state_sha256(entry) != digest:
        return None
    if str(entry.get("tenant_id") or "").strip() != eff_t:
        return None
    if str(entry.get("farm_id") or "").strip() != eff_f:
        return None
    if str(entry.get("plot_id") or "").strip() != eff_p:
        return None
    if _canonical_geometry_key(entry.get("geometry_hash")) != _canonical_geometry_key(eff_gh):
        return None
    if eff_req and str(entry.get("request_identity") or "").strip() != eff_req:
        return None
    return dict(entry)


def select_prioritized_download_batch(
    items: Sequence[Mapping[str, Any]],
    *,
    max_downloads: int,
    reference_end_date: Optional[date] = None,
    prospective_window_days: int = DEFAULT_PROSPECTIVE_WINDOW_DAYS,
    prospective_quota_ratio: float = DEFAULT_PROSPECTIVE_QUOTA_RATIO,
    consecutive_prospective_only_cycles: int = 0,
) -> Dict[str, Any]:
    """Select download batch prioritizing active prospective windows without starving historical backfill."""
    limit = max(0, int(max_downloads))
    if limit == 0 or not items:
        return {
            "selected": [],
            "prospective_selected": 0,
            "backfill_selected": 0,
            "prospective_pending": 0,
            "backfill_pending": 0,
            "prospective_window_start": None,
            "prospective_window_end": reference_end_date.isoformat() if reference_end_date else None,
        }

    ref_end = reference_end_date
    if ref_end is None:
        acq_dates = [
            _parse_iso_date(it.get("acquisition_datetime") or it.get("acquisition_time"))
            for it in items
        ]
        valid_dates = [d for d in acq_dates if d is not None]
        ref_end = max(valid_dates) if valid_dates else datetime.now(timezone.utc).date()

    prosp_start = ref_end - timedelta(days=max(0, int(prospective_window_days)))
    prospective_pool: List[Dict[str, Any]] = []
    backfill_pool: List[Dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        it = dict(raw)
        acq_d = _parse_iso_date(it.get("acquisition_datetime") or it.get("acquisition_time"))
        if acq_d is not None and acq_d >= prosp_start:
            prospective_pool.append(it)
        else:
            backfill_pool.append(it)

    # Newest active prospective scenes first (tie-break lower cloud cover, scene_id)
    prospective_pool.sort(
        key=lambda rec: (
            str(rec.get("acquisition_datetime") or rec.get("acquisition_time") or ""),
            -(_finite_float(rec.get("cloud_cover")) or 0.0),
        ),
        reverse=True,
    )
    # Historical backfill oldest-first (matching historical baseline convergence)
    backfill_pool.sort(
        key=lambda rec: (
            str(rec.get("acquisition_datetime") or rec.get("acquisition_time") or "9999-99-99"),
            str(rec.get("scene_id") or ""),
        ),
    )

    eff_ratio = min(0.95, max(0.5, float(prospective_quota_ratio)))
    if not prospective_pool:
        selected_prosp: List[Dict[str, Any]] = []
        selected_backfill = backfill_pool[:limit]
    elif not backfill_pool:
        selected_prosp = prospective_pool[:limit]
        selected_backfill = []
    elif limit == 1:
        if int(consecutive_prospective_only_cycles) >= 3:
            selected_prosp = []
            selected_backfill = backfill_pool[:1]
        else:
            selected_prosp = prospective_pool[:1]
            selected_backfill = []
    else:
        backfill_min = max(1, int(math.floor(limit * (1.0 - eff_ratio))))
        backfill_min = min(backfill_min, len(backfill_pool), limit - 1)
        prosp_take = min(len(prospective_pool), limit - backfill_min)
        backfill_take = min(len(backfill_pool), limit - prosp_take)
        selected_prosp = prospective_pool[:prosp_take]
        selected_backfill = backfill_pool[:backfill_take]

    return {
        "selected": [*selected_prosp, *selected_backfill],
        "prospective_selected": len(selected_prosp),
        "backfill_selected": len(selected_backfill),
        "prospective_pending": len(prospective_pool),
        "backfill_pending": len(backfill_pool),
        "prospective_window_start": prosp_start.isoformat(),
        "prospective_window_end": ref_end.isoformat(),
    }


def save_catalogue_manifest(
    manifest_path: Path,
    payload: Mapping[str, Any],
    *,
    manifest_kind: Optional[str] = None,
    tenant_id: Optional[str] = None,
    farm_id: Optional[str] = None,
    plot_id: Optional[str] = None,
    geometry_hash: Optional[str] = None,
    request_identity: Optional[str] = None,
    discovered_at: Optional[str] = None,
) -> Path:
    """Atomically persist a verified catalogue manifest JSON file with deterministic SHA-256 digest."""
    to_write = dict(payload)
    mutated = False
    for key, val in (
        ("manifest_kind", _normalize_manifest_kind(manifest_kind) if manifest_kind is not None else None),
        ("tenant_id", str(tenant_id).strip() if tenant_id is not None and str(tenant_id).strip() else None),
        ("farm_id", str(farm_id).strip() if farm_id is not None and str(farm_id).strip() else None),
        ("plot_id", str(plot_id).strip() if plot_id is not None and str(plot_id).strip() else None),
        ("geometry_hash", str(geometry_hash).strip() if geometry_hash is not None and str(geometry_hash).strip() else None),
        ("request_identity", str(request_identity).strip() if request_identity is not None and str(request_identity).strip() else None),
        ("discovered_at", str(discovered_at).strip() if discovered_at is not None and str(discovered_at).strip() else None),
    ):
        if val is not None:
            to_write[key] = val
            mutated = True
    if mutated or not to_write.get("manifest_sha256"):
        to_write["manifest_sha256"] = _manifest_sha256(to_write)
    return _atomic_write_json(Path(manifest_path), to_write)


def load_catalogue_manifest(manifest_path: Path, *, verify_digest: bool = False) -> Optional[Dict[str, Any]]:
    """Load a persisted catalogue manifest JSON file, returning None if absent, malformed, or (optionally) tampered."""
    path = Path(manifest_path)
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            return None
        if verify_digest:
            m_sha = str(parsed.get("manifest_sha256") or "").strip().lower()
            if not m_sha or _manifest_sha256(parsed) != m_sha:
                return None
        return parsed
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

def _opt_utc_iso(raw: Any) -> Optional[str]:
    dt = _parse_utc_datetime(raw)
    return dt.isoformat().replace("+00:00", "Z") if dt is not None else None


def _build_timestamp_bundle(
    *,
    acquisition_time: Optional[str] = None,
    provider_publication_time: Optional[str] = None,
    discovery_time: Optional[str] = None,
    download_time: Optional[str] = None,
    qualification_time: Optional[str] = None,
    commitment_time: Optional[str] = None,
) -> Dict[str, Optional[str]]:
    return {
        "acquisition_time": acquisition_time,
        "provider_publication_time": provider_publication_time,
        "discovery_time": discovery_time,
        "download_time": download_time,
        "qualification_time": qualification_time,
        "commitment_time": commitment_time,
    }


def _extract_worldline_assimilated_records(
    worldline_events: Sequence[Mapping[str, Any]],
    geometry_hash: str,
) -> List[Dict[str, Any]]:
    g_clean = _canonical_geometry_key(geometry_hash)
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

        ev_gh = _canonical_geometry_key(oq.get("geometry_hash"))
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
        pub_iso = _opt_utc_iso(oq.get("provider_publication_time") or ev.get("provider_publication_time"))
        disc_iso = _opt_utc_iso(oq.get("discovery_time") or oq.get("discovered_at") or ev.get("discovery_time"))
        dl_iso = _opt_utc_iso(oq.get("download_time") or oq.get("downloaded_at") or ev.get("download_time"))
        qual_iso = _opt_utc_iso(
            oq.get("qualification_time")
            or oq.get("qualified_at")
            or ev.get("qualification_time")
            or ev.get("effective_at")
        )
        commit_iso = _opt_utc_iso(
            ev.get("committed_at")
            or ev.get("transaction_time")
            or oq.get("commitment_time")
            or oq.get("committed_at")
        )
        sensor = _normalize_sensor(oq.get("source") or oq.get("sensor"), oq.get("collection"), scene_id)
        out.append({
            "scene_id": scene_id or provider_product_id,
            "provider_product_id": provider_product_id or scene_id,
            "sensor": sensor,
            "acquisition_datetime": acq_iso,
            "acquisition_time": acq_iso,
            "provider_publication_time": pub_iso,
            "discovery_time": disc_iso,
            "download_time": dl_iso,
            "qualification_time": qual_iso,
            "commitment_time": commit_iso,
            "timestamps": _build_timestamp_bundle(
                acquisition_time=acq_iso,
                provider_publication_time=pub_iso,
                discovery_time=disc_iso,
                download_time=dl_iso,
                qualification_time=qual_iso,
                commitment_time=commit_iso,
            ),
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
        pub_iso = _opt_utc_iso(item.get("provider_publication_time") or meta.get("provider_publication_time"))
        disc_iso = _opt_utc_iso(item.get("discovery_time") or meta.get("discovery_time"))
        dl_iso = _opt_utc_iso(item.get("download_time") or item.get("downloaded_at") or meta.get("download_time") or meta.get("downloaded_at"))
        qual_iso = _opt_utc_iso(item.get("qualification_time") or item.get("rejected_at") or meta.get("qualification_time"))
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
            "acquisition_time": acq_iso,
            "provider_publication_time": pub_iso,
            "discovery_time": disc_iso,
            "download_time": dl_iso,
            "qualification_time": qual_iso,
            "commitment_time": None,
            "timestamps": _build_timestamp_bundle(
                acquisition_time=acq_iso,
                provider_publication_time=pub_iso,
                discovery_time=disc_iso,
                download_time=dl_iso,
                qualification_time=qual_iso,
                commitment_time=None,
            ),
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
        pub_iso = _opt_utc_iso(entry.get("provider_publication_time") or meta.get("provider_publication_time"))
        disc_iso = _opt_utc_iso(entry.get("discovery_time") or meta.get("discovery_time") or meta.get("discovered_at"))
        dl_iso = _opt_utc_iso(entry.get("download_time") or entry.get("downloaded_at") or meta.get("download_time") or meta.get("downloaded_at"))
        qual_iso = _opt_utc_iso(entry.get("qualification_time") or meta.get("qualification_time") or meta.get("qualified_at"))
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
            "acquisition_time": acq_iso,
            "provider_publication_time": pub_iso,
            "discovery_time": disc_iso,
            "download_time": dl_iso,
            "qualification_time": qual_iso,
            "commitment_time": None,
            "timestamps": _build_timestamp_bundle(
                acquisition_time=acq_iso,
                provider_publication_time=pub_iso,
                discovery_time=disc_iso,
                download_time=dl_iso,
                qualification_time=qual_iso,
                commitment_time=None,
            ),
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
    pub_iso = _opt_utc_iso(meta.get("provider_publication_time"))
    disc_iso = _opt_utc_iso(meta.get("discovery_time") or meta.get("discovered_at"))
    dl_iso = _opt_utc_iso(meta.get("download_time") or meta.get("downloaded_at"))
    qual_iso = _opt_utc_iso(meta.get("qualification_time") or meta.get("qualified_at"))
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
        "acquisition_time": acq_iso,
        "provider_publication_time": pub_iso,
        "discovery_time": disc_iso,
        "download_time": dl_iso,
        "qualification_time": qual_iso,
        "commitment_time": None,
        "timestamps": _build_timestamp_bundle(
            acquisition_time=acq_iso,
            provider_publication_time=pub_iso,
            discovery_time=disc_iso,
            download_time=dl_iso,
            qualification_time=qual_iso,
            commitment_time=None,
        ),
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
    download_timestamps: Optional[Mapping[str, str]] = None,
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
    obs_by_key: Dict[str, Dict[str, Any]] = {}
    observations: List[Dict[str, Any]] = []
    dl_ts_norm: Dict[str, str] = {}
    if isinstance(download_timestamps, Mapping):
        for k_raw, v_raw in download_timestamps.items():
            ck = _canonical_scene_key(k_raw)
            iso_v = _opt_utc_iso(v_raw)
            if ck and iso_v:
                dl_ts_norm[ck] = iso_v

    def _sync_timestamps(rec: Dict[str, Any]) -> None:
        if not rec.get("acquisition_time") and rec.get("acquisition_datetime"):
            rec["acquisition_time"] = rec["acquisition_datetime"]
        if not rec.get("download_time"):
            for k in (
                _canonical_scene_key(rec.get("scene_id")),
                _canonical_scene_key(rec.get("provider_product_id")),
            ):
                if k and k in dl_ts_norm:
                    rec["download_time"] = dl_ts_norm[k]
                    break
        rec["timestamps"] = _build_timestamp_bundle(
            acquisition_time=rec.get("acquisition_time") or rec.get("acquisition_datetime"),
            provider_publication_time=rec.get("provider_publication_time"),
            discovery_time=rec.get("discovery_time"),
            download_time=rec.get("download_time"),
            qualification_time=rec.get("qualification_time"),
            commitment_time=rec.get("commitment_time"),
        )
        acq_dt_v = _parse_utc_datetime(rec.get("acquisition_datetime"))
        pub_dt_v = _parse_utc_datetime(rec.get("provider_publication_time"))
        if acq_dt_v is not None and pub_dt_v is not None and "publication_delay_seconds" not in rec:
            delay_s = (pub_dt_v - acq_dt_v).total_seconds()
            rec["publication_delay_seconds"] = round(max(0.0, delay_s), 2)
            rec["delayed_publication"] = bool(delay_s > 86400.0)

    def _register(rec: Dict[str, Any]) -> bool:
        keys = [
            k for k in (
                _canonical_scene_key(rec.get("scene_id")),
                _canonical_scene_key(rec.get("provider_product_id")),
            )
            if k
        ]
        if not keys:
            return False
        existing = next((obs_by_key[k] for k in keys if k in obs_by_key), None)
        if existing is not None:
            # Enrich higher-precedence record with non-conflicting provider/discovery timestamps & reprocessing metadata
            for field_name in (
                "provider_publication_time",
                "discovery_time",
                "download_time",
                "product_version",
                "processing_baseline",
                "supersedes_scene_id",
            ):
                if not existing.get(field_name) and rec.get(field_name):
                    existing[field_name] = rec[field_name]
            if rec.get("reprocessed") and not existing.get("reprocessed"):
                existing["reprocessed"] = True
            if rec.get("delayed_publication") and not existing.get("delayed_publication"):
                existing["delayed_publication"] = True
            _sync_timestamps(existing)
            return False
        _sync_timestamps(rec)
        for k in keys:
            obs_by_key[k] = rec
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
        pub_iso = _opt_utc_iso(item.get("provider_publication_time"))
        disc_iso = _opt_utc_iso(item.get("discovery_time") or item.get("discovered_at"))
        rec = {
            "scene_id": scene_id or provider_product_id,
            "provider_product_id": provider_product_id or scene_id,
            "sensor": _normalize_sensor(item.get("sensor"), item.get("collection"), scene_id),
            "acquisition_datetime": acq_iso,
            "acquisition_time": acq_iso,
            "provider_publication_time": pub_iso,
            "discovery_time": disc_iso,
            "download_time": None,
            "qualification_time": None,
            "commitment_time": None,
            "acquisition_date": acq_dt.date() if acq_dt is not None else None,
            "cloud_cover": _finite_float(item.get("cloud_cover")),
            "collection": str(item.get("collection") or ""),
            "status": ARCHIVE_STATUS_AVAILABLE_BUT_NOT_DOWNLOADED,
        }
        for opt_k in ("product_version", "processing_baseline", "reprocessed", "supersedes_scene_id", "delayed_publication", "publication_delay_seconds"):
            if opt_k in item:
                rec[opt_k] = item[opt_k]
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


_UNSET = object()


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

        rec_out: Dict[str, Any] = {
            "scene_id": scene_id,
            "scene_dir": str(entry),
            "source": source,
            "acquisition_time": acq_raw,
            "npz_files": [p.name for p in npz_files],
            "metadata": meta,
        }
        for ts_key, meta_keys in (
            ("provider_publication_time", ("provider_publication_time", "published_at")),
            ("discovery_time", ("discovery_time", "discovered_at")),
            ("download_time", ("download_time", "downloaded_at")),
            ("qualification_time", ("qualification_time", "qualified_at")),
        ):
            for mk in meta_keys:
                if meta.get(mk):
                    iso_val = _opt_utc_iso(meta.get(mk))
                    if iso_val:
                        rec_out[ts_key] = iso_val
                        break
        discoverable.append(rec_out)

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
    tenant_id: str = "",
    farm_id: str = "",
    defer_materialization: bool = False,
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
    if has_varkw or "tenant_id" in params:
        kwargs["tenant_id"] = tenant_id
    if has_varkw or "farm_id" in params:
        kwargs["farm_id"] = farm_id
    if defer_materialization and (has_varkw or "defer_materialization" in params):
        kwargs["defer_materialization"] = True
    return fn(item, target_root, **kwargs)


def _schedule_queue_prospective_priority(
    eff_queue: Any,
    *,
    plot_id: str,
    geometry_hash: str,
    tenant_id: str,
    farm_id: str,
    max_downloads: int,
    reference_end_date: date,
    prospective_window_days: int,
    prospective_quota_ratio: float,
    consecutive_prospective_only_cycles: int,
) -> Optional[Dict[str, Any]]:
    """Prioritize active prospective window jobs in PersistentAcquisitionQueue without starving backfill."""
    if max_downloads <= 0:
        return None
    if not (
        callable(getattr(eff_queue, "_connect", None))
        and callable(getattr(eff_queue, "_resolve_scope", None))
    ):
        return None

    t_id, f_id, p_id, g_hash, _ns, eff_scope = eff_queue._resolve_scope(
        plot_id,
        geometry_hash,
        tenant_id=tenant_id or None,
        farm_id=farm_id or None,
    )
    clauses: List[str] = ["status IN ('PENDING', 'FAILED_RETRYABLE')", "attempts < max_attempts"]
    params: List[Any] = []
    if eff_scope:
        clauses.append("scope_hash = ?")
        params.append(eff_scope)
    else:
        if p_id:
            clauses.append("plot_id = ?")
            params.append(p_id)
        if g_hash:
            clauses.append("geometry_hash = ?")
            params.append(g_hash)
        if t_id:
            clauses.append("tenant_id = ?")
            params.append(t_id)
        if f_id:
            clauses.append("farm_id = ?")
            params.append(f_id)
    where_sql = " AND ".join(clauses)

    with contextlib.closing(eff_queue._connect()) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        rows = conn.execute(
            f"""
            SELECT job_id, scene_id, provider_product_id, acquisition_datetime, cloud_cover, priority_score
            FROM acquisition_jobs
            WHERE {where_sql};
            """,
            params,
        ).fetchall()
        if not rows:
            conn.execute("COMMIT;")
            return None

        candidates = [
            {
                "job_id": str(r["job_id"]),
                "scene_id": str(r["scene_id"]),
                "provider_product_id": str(r["provider_product_id"]),
                "acquisition_datetime": r["acquisition_datetime"],
                "cloud_cover": r["cloud_cover"],
                "priority_score": float(r["priority_score"] or 0.0),
            }
            for r in rows
        ]
        sched = select_prioritized_download_batch(
            candidates,
            max_downloads=max_downloads,
            reference_end_date=reference_end_date,
            prospective_window_days=prospective_window_days,
            prospective_quota_ratio=prospective_quota_ratio,
            consecutive_prospective_only_cycles=consecutive_prospective_only_cycles,
        )
        selected_list = sched["selected"]
        n_prosp = int(sched["prospective_selected"])
        prosp_ids = [str(it["job_id"]) for it in selected_list[:n_prosp]]
        backfill_ids = [str(it["job_id"]) for it in selected_list[n_prosp:]]
        selected_set = set(prosp_ids) | set(backfill_ids)

        # Reset any previously boosted unselected jobs in this scope below 2000 so quotas stay exact across cycles
        for c in candidates:
            jid = c["job_id"]
            if jid not in selected_set and c["priority_score"] >= 2000.0:
                conn.execute(
                    "UPDATE acquisition_jobs SET priority_score = ? WHERE job_id = ?;",
                    (round(c["priority_score"] % 1000.0, 6), jid),
                )
        for rank_idx, jid in enumerate(prosp_ids):
            conn.execute(
                "UPDATE acquisition_jobs SET priority_score = ? WHERE job_id = ?;",
                (3500.0 - float(rank_idx) * 0.01, jid),
            )
        for rank_idx, jid in enumerate(backfill_ids):
            conn.execute(
                "UPDATE acquisition_jobs SET priority_score = ? WHERE job_id = ?;",
                (2500.0 - float(rank_idx) * 0.01, jid),
            )
        conn.execute("COMMIT;")

    return {
        "prospective_selected": sched["prospective_selected"],
        "backfill_selected": sched["backfill_selected"],
        "prospective_pending": sched["prospective_pending"],
        "backfill_pending": sched["backfill_pending"],
        "prospective_window_start": sched["prospective_window_start"],
        "prospective_window_end": sched["prospective_window_end"],
    }


class SatelliteCatalogueAcquisitionAdapter:
    """Real satellite catalogue & weather acquisition adapter conforming to ``ObservationAcquisitionAdapter``.

    Explicitly separates:
      - local scene store scanning (``external_satellite_download_performed=False``),
      - external Copernicus CDSE STAC catalog reconciliation (``external_catalogue_queried``)
        with strict scope/request_identity/digest/interval/freshness validation and
        continuous incremental discovery watermarks,
      - optional external product download via ``download_fn`` (``external_satellite_download_performed=True``
        ONLY when at least one scene is actually downloaded), prioritizing active prospective
        windows without starving historical backfill, and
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
        tenant_id: str = "",
        farm_id: str = "",
        manifest_max_age_seconds: Optional[float] = DEFAULT_MANIFEST_MAX_AGE_SECONDS,
        watermark_path: Optional[Path] = None,
        discovery_overlap_days: int = DEFAULT_DISCOVERY_OVERLAP_DAYS,
        prospective_window_days: int = DEFAULT_PROSPECTIVE_WINDOW_DAYS,
        prospective_quota_ratio: float = DEFAULT_PROSPECTIVE_QUOTA_RATIO,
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
        self.tenant_id: str = str(
            tenant_id or getattr(acquisition_queue, "default_tenant_id", "") or ""
        ).strip()
        self.farm_id: str = str(
            farm_id or getattr(acquisition_queue, "default_farm_id", "") or ""
        ).strip()
        self.manifest_max_age_seconds: Optional[float] = (
            max(0.0, float(manifest_max_age_seconds))
            if manifest_max_age_seconds is not None
            else None
        )
        self.watermark_path: Optional[Path] = Path(watermark_path) if watermark_path is not None else None
        self.discovery_overlap_days: int = max(0, int(discovery_overlap_days))
        self.prospective_window_days: int = max(0, int(prospective_window_days))
        self.prospective_quota_ratio: float = min(0.95, max(0.5, float(prospective_quota_ratio)))

        # Protocol-required truthful operational state flags
        self.acquisition_mode: str = "local_scene_store_scan"
        self.external_catalogue_queried: bool = False
        self.external_catalogue_succeeded: bool = False
        self.external_satellite_download_performed: bool = False
        self.weather_refreshed: bool = False
        self.weather_refresh_error: Optional[str] = None
        self.used_persisted_manifest: bool = False
        self.used_frozen_backfill_manifest: bool = False
        self.incremental_discovery_performed: bool = False
        self.last_manifest_validation: Optional[Dict[str, Any]] = None
        self.last_discovery_watermark: Optional[Dict[str, Any]] = None
        self.last_queue_summary: Optional[Dict[str, Any]] = None
        self.last_deduplicated_hits: int = 0
        self._consecutive_prospective_only_cycles: int = 0

    def acquire_uncommitted_scenes(
        self,
        *,
        plot_id: str,
        tenant_id: str,
        geometry_hash: str,
        namespace: str = "default",
        scene_store: Any = None,
        committed_keys: Optional[Set[Tuple[str, str]]] = None,
        farm_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Conforms directly to ``ObservationAcquisitionAdapter`` protocol."""
        eff_tenant_id = str(tenant_id or self.tenant_id or "").strip()
        eff_farm_id = str(farm_id if farm_id is not None else self.farm_id or "").strip()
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
                tenant_id=eff_tenant_id,
                farm_id=eff_farm_id,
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
                "used_frozen_backfill_manifest": res["used_frozen_backfill_manifest"],
                "incremental_discovery_performed": res["incremental_discovery_performed"],
                "manifest_validation": res["manifest_validation"],
                "discovery_watermark": res["discovery_watermark"],
                "download_schedule": res["download_schedule"],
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
        self.used_frozen_backfill_manifest = False
        self.incremental_discovery_performed = False
        self.last_manifest_validation = None
        self.last_discovery_watermark = None
        self.last_deduplicated_hits = 0
        self.last_queue_summary = (
            self.acquisition_queue.get_queue_summary(
                plot_id=plot_id,
                tenant_id=eff_tenant_id or None,
                farm_id=eff_farm_id or None,
                geometry_hash=geometry_hash or None,
            )
            if self.acquisition_queue is not None
            else None
        )
        return {
            "acquisition_mode": self.acquisition_mode,
            "external_catalogue_queried": False,
            "external_catalogue_succeeded": False,
            "external_satellite_download_performed": False,
            "used_persisted_manifest": False,
            "used_frozen_backfill_manifest": False,
            "incremental_discovery_performed": False,
            "manifest_validation": None,
            "discovery_watermark": None,
            "download_schedule": None,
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
        farm_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Convenience alias conforming to ``discover_scenes(plot_id, scene_store, ...)``."""
        return self.acquire_uncommitted_scenes(
            plot_id=plot_id,
            tenant_id=tenant_id,
            geometry_hash=geometry_hash,
            namespace=namespace,
            scene_store=scene_store,
            committed_keys=committed_keys,
            farm_id=farm_id,
        )

    def _run_catalogue_query(
        self,
        polygon_geojson: Any,
        *,
        start_date: str,
        end_date: str,
        collections: Sequence[str],
    ) -> Dict[str, Any]:
        res = self.catalogue_client.search_plot_archive(
            polygon_geojson,
            start_date=start_date,
            end_date=end_date,
            collections=collections,
        )
        if (
            bool(res.get("query_succeeded", False))
            and bool(res.get("truncated_by_max_pages", False))
            and callable(getattr(self.catalogue_client, "search_plot_archive_exhaustive_partitioned", None))
        ):
            res = self.catalogue_client.search_plot_archive_exhaustive_partitioned(
                polygon_geojson,
                start_date=start_date,
                end_date=end_date,
                collections=collections,
            )
        return res

    def reconcile_and_discover(
        self,
        plot_id: str,
        polygon_geojson: Any,
        scene_store: Any,
        worldline_events: Sequence[Mapping[str, Any]],
        *,
        geometry_hash: str = "",
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        collections: Optional[Sequence[str]] = None,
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
        manifest_max_age_seconds: Any = _UNSET,
        watermark_path: Optional[str | Path] = None,
        discovery_overlap_days: Optional[int] = None,
        prospective_window_days: Optional[int] = None,
        prospective_quota_ratio: Optional[float] = None,
        force_refresh: bool = False,
        allow_legacy_frozen_without_request_identity: bool = True,
    ) -> Dict[str, Any]:
        """Query CDSE catalog (with validated frozen backfill + incremental watermarks),
        invoke ``download_fn`` (prioritizing prospective windows without starving backfill),
        refresh weather, scan local ``scene_store``, and return full 6-state completeness report.
        """
        eff_geometry_hash = str(geometry_hash or "").strip()
        eff_tenant_id = str(tenant_id if tenant_id is not None else self.tenant_id or "").strip()
        eff_farm_id = str(farm_id if farm_id is not None else self.farm_id or "").strip()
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

        # 1. External Copernicus CDSE STAC catalog discovery with frozen backfill + incremental watermarks
        eff_manifest_path = Path(manifest_path) if manifest_path is not None else self.manifest_path
        if watermark_path is not None:
            eff_watermark_path: Optional[Path] = Path(watermark_path)
        elif self.watermark_path is not None:
            eff_watermark_path = self.watermark_path
        elif eff_manifest_path is not None:
            eff_watermark_path = eff_manifest_path.with_name(f"{eff_manifest_path.stem}.discovery_watermark.json")
        else:
            eff_watermark_path = None

        eff_queue = acquisition_queue if acquisition_queue is not None else self.acquisition_queue
        eff_obs_store = observation_store if observation_store is not None else self.observation_store
        eff_max_downloads = (
            max(0, int(max_downloads_per_cycle))
            if max_downloads_per_cycle is not None
            else self.max_downloads_per_cycle
        )
        eff_max_age: Optional[float] = (
            self.manifest_max_age_seconds
            if manifest_max_age_seconds is _UNSET
            else (max(0.0, float(manifest_max_age_seconds)) if manifest_max_age_seconds is not None else None)
        )
        eff_overlap_days = (
            max(0, int(discovery_overlap_days))
            if discovery_overlap_days is not None
            else self.discovery_overlap_days
        )
        eff_prosp_days = (
            max(0, int(prospective_window_days))
            if prospective_window_days is not None
            else self.prospective_window_days
        )
        eff_prosp_ratio = (
            min(0.95, max(0.5, float(prospective_quota_ratio)))
            if prospective_quota_ratio is not None
            else self.prospective_quota_ratio
        )

        now_utc = datetime.now(timezone.utc)
        now_iso = _utc_iso(now_utc)
        req_start_d = _parse_iso_date(start_date) or date.fromisoformat(DEFAULT_ARCHIVE_START_DATE)
        req_end_d = _parse_iso_date(end_date) if end_date is not None else now_utc.date()
        if req_end_d is None:
            req_end_d = now_utc.date()
        if req_end_d < req_start_d:
            req_end_d = req_start_d

        eff_collections = tuple(
            str(c).strip()
            for c in (collections if collections is not None else self.catalogue_client.collections)
            if str(c).strip()
        )
        expected_bbox: Optional[List[float]] = None
        with contextlib.suppress(Exception):
            expected_bbox = extract_geojson_bbox(polygon_geojson)
        expected_req_id = compute_catalogue_request_identity(
            provider=self.catalogue_client.provider,
            collections=eff_collections,
            bbox=expected_bbox,
            polygon_geojson=polygon_geojson,
            tenant_id=eff_tenant_id,
            farm_id=eff_farm_id,
            plot_id=str(plot_id),
            geometry_hash=eff_geometry_hash,
        )

        provider_catalog_result: Optional[Dict[str, Any]] = None
        external_catalogue_queried = False
        external_catalogue_succeeded = False
        used_persisted_manifest = False
        used_frozen_backfill_manifest = False
        incremental_discovery_performed = False
        manifest_validation: Optional[Dict[str, Any]] = None
        discovery_watermark_summary: Optional[Dict[str, Any]] = None

        wm_state: Optional[Dict[str, Any]] = None
        if eff_watermark_path is not None:
            wm_state = load_discovery_watermark(
                eff_watermark_path,
                tenant_id=eff_tenant_id,
                farm_id=eff_farm_id,
                plot_id=str(plot_id),
                geometry_hash=eff_geometry_hash,
                request_identity=expected_req_id,
            )
            if wm_state is not None:
                self._consecutive_prospective_only_cycles = int(
                    wm_state.get("consecutive_prospective_only_cycles") or 0
                )

        if query_external_catalog:
            frozen_prefix: Optional[Dict[str, Any]] = None
            if eff_manifest_path is not None:
                loaded_manifest = load_catalogue_manifest(eff_manifest_path)
                manifest_validation = validate_catalogue_manifest(
                    loaded_manifest,
                    plot_id=str(plot_id),
                    geometry_hash=eff_geometry_hash,
                    tenant_id=eff_tenant_id,
                    farm_id=eff_farm_id,
                    polygon_geojson=polygon_geojson,
                    provider=self.catalogue_client.provider,
                    collections=eff_collections,
                    start_date=req_start_d.isoformat(),
                    end_date=req_end_d.isoformat(),
                    request_identity=expected_req_id,
                    manifest_path=eff_manifest_path,
                    manifest_max_age_seconds=eff_max_age,
                    require_interval_coverage=True,
                    require_freshness=True,
                    allow_legacy_frozen_without_request_identity=allow_legacy_frozen_without_request_identity,
                    now_utc=now_utc,
                )
                if manifest_validation["valid"] and not force_refresh:
                    provider_catalog_result = loaded_manifest
                    used_persisted_manifest = True
                    used_frozen_backfill_manifest = (
                        manifest_validation["manifest_kind"] != MANIFEST_KIND_INCREMENTAL_DISCOVERY
                    )
                elif isinstance(loaded_manifest, Mapping) and not force_refresh:
                    # Separate frozen historical backfill prefix from continuous incremental discovery:
                    # if the manifest is a valid frozen backfill covering [req_start_d .. m_end_d] with
                    # m_end_d < req_end_d, reuse its historical prefix and query STAC only for the tail + overlap.
                    m_kind = _normalize_manifest_kind(loaded_manifest.get("manifest_kind"))
                    m_start_d = _parse_iso_date(loaded_manifest.get("start_date"))
                    m_end_d = _parse_iso_date(loaded_manifest.get("end_date"))
                    if (
                        m_kind in {"", MANIFEST_KIND_FROZEN_BACKFILL}
                        and m_start_d is not None
                        and m_end_d is not None
                        and m_start_d <= req_start_d
                        and req_start_d <= m_end_d < req_end_d
                    ):
                        prefix_val = validate_catalogue_manifest(
                            loaded_manifest,
                            plot_id=str(plot_id),
                            geometry_hash=eff_geometry_hash,
                            tenant_id=eff_tenant_id,
                            farm_id=eff_farm_id,
                            polygon_geojson=polygon_geojson,
                            provider=self.catalogue_client.provider,
                            collections=eff_collections,
                            start_date=req_start_d.isoformat(),
                            end_date=m_end_d.isoformat(),
                            request_identity=expected_req_id,
                            manifest_path=eff_manifest_path,
                            manifest_max_age_seconds=None,
                            require_interval_coverage=True,
                            require_freshness=False,
                            allow_legacy_frozen_without_request_identity=allow_legacy_frozen_without_request_identity,
                            now_utc=now_utc,
                        )
                        if prefix_val["valid"]:
                            frozen_prefix = dict(loaded_manifest)
                            used_frozen_backfill_manifest = True
                            manifest_validation["frozen_backfill_prefix_reused"] = True

            # Check if persistent incremental watermark already satisfies freshness & interval coverage
            if provider_catalog_result is None and wm_state is not None and not force_refresh:
                wm_date = _parse_iso_date(wm_state.get("watermark_date"))
                wm_start_d = _parse_iso_date(wm_state.get("start_date"))
                wm_disc_dt = _parse_utc_datetime(wm_state.get("last_discovered_at"))
                wm_fresh = False
                if wm_disc_dt is not None and wm_disc_dt <= now_utc + timedelta(seconds=60):
                    if eff_max_age is None:
                        wm_fresh = True
                    else:
                        wm_fresh = (now_utc - wm_disc_dt).total_seconds() <= eff_max_age
                wm_covers_start = (
                    (wm_start_d is not None and wm_start_d <= req_start_d)
                    or (frozen_prefix is not None)
                )
                if (
                    wm_fresh
                    and bool(wm_state.get("pagination_complete", False))
                    and wm_date is not None
                    and wm_date >= req_end_d
                    and wm_covers_start
                ):
                    base_items = list(frozen_prefix.get("items") or ()) if frozen_prefix is not None else []
                    reconciled_wm = reconcile_catalog_items_with_reprocessing(
                        base_items,
                        list(wm_state.get("items") or ()),
                        discovered_at=wm_state.get("last_discovered_at"),
                    )
                    merged_vcw = _merge_covered_windows([
                        *(frozen_prefix.get("verified_covered_windows") or () if frozen_prefix else ()),
                        *(wm_state.get("verified_covered_windows") or ()),
                    ])
                    if _union_intervals_cover(merged_vcw, req_start_d, req_end_d):
                        provider_catalog_result = {
                            "queried": True,
                            "query_succeeded": True,
                            "provider": self.catalogue_client.provider,
                            "start_date": req_start_d.isoformat(),
                            "end_date": req_end_d.isoformat(),
                            "bbox": expected_bbox,
                            "collections": list(eff_collections),
                            "request_identity": expected_req_id,
                            "manifest_kind": MANIFEST_KIND_INCREMENTAL_DISCOVERY,
                            "discovered_at": wm_state.get("last_discovered_at"),
                            "truncated_by_max_pages": False,
                            "pagination_complete": True,
                            "verified_covered_windows": merged_vcw,
                            "items": reconciled_wm["items"],
                            "unique_item_count": len(reconciled_wm["items"]),
                            "reprocessed_products": wm_state.get("reprocessed_products") or [],
                            "delayed_publications": wm_state.get("delayed_publications") or [],
                            "error": None,
                        }
                        used_persisted_manifest = True
                        discovery_watermark_summary = {
                            "watermark_date": wm_date.isoformat(),
                            "last_discovered_at": wm_state.get("last_discovered_at"),
                            "last_provider_publication_time": wm_state.get("last_provider_publication_time"),
                            "overlap_days": eff_overlap_days,
                            "cache_hit": True,
                            "watermark_advanced": False,
                        }

            if provider_catalog_result is None:
                # Continuous incremental discovery query with overlapping recent window
                prev_wm_date: Optional[date] = None
                prev_wm_disc: Optional[str] = None
                wm_base_items: List[Mapping[str, Any]] = []
                wm_vcw: List[Mapping[str, Any]] = []
                if wm_state is not None and not force_refresh:
                    prev_wm_date = _parse_iso_date(wm_state.get("watermark_date"))
                    prev_wm_disc = str(wm_state.get("last_discovered_at") or "") or None
                    wm_base_items = list(wm_state.get("items") or ())
                    wm_vcw = list(wm_state.get("verified_covered_windows") or ())

                frozen_end_d = _parse_iso_date(frozen_prefix.get("end_date")) if frozen_prefix is not None else None
                anchor_d: Optional[date] = None
                if (
                    wm_state is not None
                    and bool(wm_state.get("pagination_complete", False))
                    and prev_wm_date is not None
                ):
                    wm_s = _parse_iso_date(wm_state.get("start_date"))
                    if (wm_s is not None and wm_s <= req_start_d) or (
                        frozen_end_d is not None and prev_wm_date >= frozen_end_d
                    ):
                        anchor_d = prev_wm_date
                if anchor_d is None and frozen_end_d is not None:
                    anchor_d = frozen_end_d

                if anchor_d is not None and not force_refresh:
                    query_start_d = max(
                        req_start_d,
                        min(anchor_d, req_end_d) - timedelta(days=eff_overlap_days),
                    )
                else:
                    query_start_d = req_start_d

                inc_res = self._run_catalogue_query(
                    polygon_geojson,
                    start_date=query_start_d.isoformat(),
                    end_date=req_end_d.isoformat(),
                    collections=eff_collections,
                )
                incremental_discovery_performed = True
                inc_succeeded = bool(inc_res.get("query_succeeded", False))
                inc_truncated = bool(inc_res.get("truncated_by_max_pages", False))
                inc_pagination_complete = (
                    inc_succeeded
                    and not inc_truncated
                    and bool(inc_res.get("pagination_complete", not inc_truncated))
                )

                # Merge frozen backfill + prior incremental state + newly discovered items (reconciling reprocessing)
                existing_pool: List[Mapping[str, Any]] = []
                if frozen_prefix is not None:
                    existing_pool.extend(frozen_prefix.get("items") or ())
                if wm_base_items:
                    reconciled_existing = reconcile_catalog_items_with_reprocessing(
                        existing_pool,
                        wm_base_items,
                        discovered_at=prev_wm_disc or now_iso,
                    )
                    existing_pool = reconciled_existing["items"]

                reconciled_all = reconcile_catalog_items_with_reprocessing(
                    existing_pool,
                    inc_res.get("items") or () if inc_succeeded else (),
                    discovered_at=now_iso,
                    previous_discovered_at=prev_wm_disc,
                    previous_watermark_date=prev_wm_date,
                )
                merged_items = reconciled_all["items"]

                prior_vcw: List[Mapping[str, Any]] = []
                if frozen_prefix is not None:
                    prior_vcw.extend(frozen_prefix.get("verified_covered_windows") or ())
                if wm_vcw:
                    prior_vcw.extend(wm_vcw)

                if inc_pagination_complete:
                    inc_vcw = inc_res.get("verified_covered_windows") or [
                        {"start_date": query_start_d.isoformat(), "end_date": req_end_d.isoformat()}
                    ]
                    merged_vcw = _merge_covered_windows([*prior_vcw, *inc_vcw])
                else:
                    merged_vcw = _merge_covered_windows(prior_vcw)

                # Watermark ONLY advances when incremental query succeeded AND was pagination_complete
                watermark_advanced = False
                new_wm_date = prev_wm_date
                if inc_succeeded and inc_pagination_complete:
                    candidate_wm = req_end_d
                    if prev_wm_date is None or candidate_wm > prev_wm_date:
                        watermark_advanced = True
                    new_wm_date = max(prev_wm_date, candidate_wm) if prev_wm_date is not None else candidate_wm

                pub_times = [
                    str(it.get("provider_publication_time"))
                    for it in merged_items
                    if it.get("provider_publication_time")
                ]
                max_pub_time = max(pub_times) if pub_times else (
                    wm_state.get("last_provider_publication_time") if wm_state else None
                )

                if eff_watermark_path is not None and inc_succeeded and inc_pagination_complete:
                    wm_start_persist = (
                        query_start_d.isoformat()
                        if frozen_prefix is not None and (wm_state is None or _parse_iso_date(wm_state.get("start_date")) is None)
                        else min(
                            [d for d in (req_start_d, _parse_iso_date(wm_state.get("start_date")) if wm_state else None) if d is not None]
                        ).isoformat()
                    )
                    if frozen_prefix is not None:
                        inc_cutoff_d = (frozen_end_d or req_start_d) - timedelta(days=eff_overlap_days)
                        wm_items_persist = [
                            it for it in merged_items
                            if (_parse_iso_date(it.get("acquisition_datetime")) or req_end_d) >= inc_cutoff_d
                        ]
                        wm_start_persist = max(req_start_d, inc_cutoff_d).isoformat()
                    else:
                        wm_items_persist = merged_items

                    save_discovery_watermark(
                        eff_watermark_path,
                        {
                            "provider": self.catalogue_client.provider,
                            "collections": list(eff_collections),
                            "bbox": expected_bbox,
                            "start_date": wm_start_persist,
                            "end_date": req_end_d.isoformat(),
                            "watermark_date": new_wm_date.isoformat() if new_wm_date else req_end_d.isoformat(),
                            "last_discovered_at": now_iso,
                            "last_provider_publication_time": max_pub_time,
                            "overlap_days": eff_overlap_days,
                            "pagination_complete": True,
                            "verified_covered_windows": merged_vcw,
                            "items": wm_items_persist,
                            "reprocessed_products": reconciled_all["reprocessed_products"],
                            "delayed_publications": reconciled_all["delayed_publications"],
                            "consecutive_prospective_only_cycles": self._consecutive_prospective_only_cycles,
                        },
                        tenant_id=eff_tenant_id,
                        farm_id=eff_farm_id,
                        plot_id=str(plot_id),
                        geometry_hash=eff_geometry_hash,
                        request_identity=expected_req_id,
                    )

                discovery_watermark_summary = {
                    "watermark_date": new_wm_date.isoformat() if new_wm_date else None,
                    "previous_watermark_date": prev_wm_date.isoformat() if prev_wm_date else None,
                    "last_discovered_at": now_iso if inc_succeeded else prev_wm_disc,
                    "last_provider_publication_time": max_pub_time,
                    "overlap_days": eff_overlap_days,
                    "query_window_start": query_start_d.isoformat(),
                    "query_window_end": req_end_d.isoformat(),
                    "cache_hit": False,
                    "watermark_advanced": watermark_advanced,
                    "reprocessed_product_count": len(reconciled_all["reprocessed_products"]),
                    "delayed_publication_count": len(reconciled_all["delayed_publications"]),
                }

                overall_pagination_complete = bool(
                    inc_succeeded
                    and inc_pagination_complete
                    and _union_intervals_cover(merged_vcw, req_start_d, req_end_d)
                )
                provider_catalog_result = {
                    "queried": True,
                    "query_succeeded": inc_succeeded,
                    "provider": self.catalogue_client.provider,
                    "start_date": req_start_d.isoformat(),
                    "end_date": req_end_d.isoformat(),
                    "bbox": expected_bbox if expected_bbox is not None else inc_res.get("bbox"),
                    "collections": list(eff_collections),
                    "request_identity": expected_req_id,
                    "manifest_kind": MANIFEST_KIND_INCREMENTAL_DISCOVERY,
                    "discovered_at": now_iso,
                    "pages_fetched": int(inc_res.get("pages_fetched") or 0),
                    "truncated_by_max_pages": inc_truncated,
                    "pagination_complete": overall_pagination_complete,
                    "verified_covered_windows": merged_vcw,
                    "items": merged_items,
                    "unique_item_count": len(merged_items),
                    "reprocessed_products": reconciled_all["reprocessed_products"],
                    "delayed_publications": reconciled_all["delayed_publications"],
                    "discovery_watermark": discovery_watermark_summary,
                    "error": inc_res.get("error"),
                }

            external_catalogue_queried = bool(provider_catalog_result.get("queried", False))
            external_catalogue_succeeded = bool(provider_catalog_result.get("query_succeeded", False))

        # 2. Optional external satellite product download for available_but_not_downloaded scenes
        eff_download_fn = download_fn if download_fn is not None else self.download_fn
        downloaded_scene_ids: List[str] = []
        download_errors: List[Dict[str, str]] = []
        downloaded_timestamps: Dict[str, str] = {}
        external_satellite_download_performed = False
        deduplicated_hits = 0
        download_schedule: Optional[Dict[str, Any]] = None
        queue_summary: Optional[Dict[str, Any]] = (
            eff_queue.get_queue_summary(
                plot_id=plot_id,
                tenant_id=eff_tenant_id or None,
                farm_id=eff_farm_id or None,
                geometry_hash=eff_geometry_hash or None,
            )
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
                    tenant_id=eff_tenant_id or None,
                    farm_id=eff_farm_id or None,
                )
                if callable(getattr(eff_queue, "requeue_stale_in_progress", None)):
                    eff_queue.requeue_stale_in_progress()
                if target_root is not None and eff_max_downloads > 0:
                    download_schedule = _schedule_queue_prospective_priority(
                        eff_queue,
                        plot_id=plot_id,
                        geometry_hash=eff_geometry_hash,
                        tenant_id=eff_tenant_id,
                        farm_id=eff_farm_id,
                        max_downloads=eff_max_downloads,
                        reference_end_date=req_end_d,
                        prospective_window_days=eff_prosp_days,
                        prospective_quota_ratio=eff_prosp_ratio,
                        consecutive_prospective_only_cycles=self._consecutive_prospective_only_cycles,
                    )
                worker_owner_token = f"reconcile_{os.getpid()}_{uuid.uuid4().hex}"
                eff_lease_ttl = 300.0
                claimed_jobs = (
                    eff_queue.claim_next_batch(
                        plot_id,
                        limit=eff_max_downloads,
                        geometry_hash=eff_geometry_hash,
                        tenant_id=eff_tenant_id or None,
                        farm_id=eff_farm_id or None,
                        owner_token=worker_owner_token,
                        lease_ttl_seconds=eff_lease_ttl,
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

                can_renew_lease = callable(getattr(eff_queue, "renew_job_lease", None))
                dl_owner_obj = getattr(eff_download_fn, "__self__", eff_download_fn)
                materialize_fn = getattr(dl_owner_obj, "materialize_downloaded_item", None)
                supports_deferred_mat = callable(materialize_fn)
                lease_heartbeat_seconds = max(0.05, min(30.0, float(eff_lease_ttl) / 3.0))

                for job in claimed_jobs:
                    sid = str(job.get("scene_id") or job.get("provider_product_id") or "")
                    pid = str(job.get("provider_product_id") or sid)
                    job_owner_token = job.get("owner_token") or worker_owner_token
                    job_fencing_generation = job.get("fencing_generation")
                    dl_item = {**catalog_items_by_pid.get(pid, {}), **job}
                    stop_heartbeat = threading.Event()
                    lease_lost_evt = threading.Event()
                    heartbeat_err: List[BaseException] = []
                    heartbeat_thread: Optional[threading.Thread] = None
                    try:
                        # Renew lease BEFORE starting each download (critical for multi-item batches)
                        if can_renew_lease and job_owner_token and job_fencing_generation is not None:
                            eff_queue.renew_job_lease(
                                str(job["job_id"]),
                                owner_token=str(job_owner_token),
                                fencing_generation=int(job_fencing_generation),
                                lease_ttl_seconds=eff_lease_ttl,
                            )

                            def _renew_loop() -> None:
                                while not stop_heartbeat.wait(lease_heartbeat_seconds):
                                    try:
                                        eff_queue.renew_job_lease(
                                            str(job["job_id"]),
                                            owner_token=str(job_owner_token),
                                            fencing_generation=int(job_fencing_generation),
                                            lease_ttl_seconds=eff_lease_ttl,
                                        )
                                    except BaseException as hb_exc:
                                        heartbeat_err.append(hb_exc)
                                        lease_lost_evt.set()
                                        return

                            heartbeat_thread = threading.Thread(
                                target=_renew_loop,
                                name=f"acq-lease-hb-{str(job['job_id'])[:8]}",
                                daemon=True,
                            )
                            heartbeat_thread.start()

                        try:
                            dl_out = _invoke_download_fn(
                                eff_download_fn,
                                dl_item,
                                target_root,
                                polygon_geojson=polygon_geojson,
                                plot_id=plot_id,
                                geometry_hash=eff_geometry_hash,
                                tenant_id=eff_tenant_id,
                                farm_id=eff_farm_id,
                                defer_materialization=supports_deferred_mat,
                            )
                        finally:
                            stop_heartbeat.set()
                            if heartbeat_thread is not None:
                                heartbeat_thread.join(timeout=5.0)

                        if lease_lost_evt.is_set():
                            # Abort before CAS & before plot projection; any put_product blob is harmless orphan content.
                            if heartbeat_err and type(heartbeat_err[0]).__name__ == "LeaseLostError":
                                raise heartbeat_err[0]
                            raise RuntimeError(
                                f"LeaseLostError: lease_lost_during_download:job_id={job['job_id']}"
                            )

                        if dl_out is not None and dl_out is not False:
                            is_dl_mapping = isinstance(dl_out, Mapping)
                            dl_ts = _opt_utc_iso(
                                (dl_out.get("download_time") or dl_out.get("downloaded_at"))
                                if is_dl_mapping
                                else None
                            ) or _utc_iso()
                            bytes_dl = int(dl_out.get("byte_size", 0)) if is_dl_mapping else 0
                            c_sha = dl_out.get("content_sha256") if is_dl_mapping else None
                            ext_id = dl_out.get("extraction_id") if is_dl_mapping else None
                            ext_req_hash = dl_out.get("extraction_request_hash") if is_dl_mapping else None
                            prov_req_hash = dl_out.get("provider_request_hash") if is_dl_mapping else None
                            mat_dir = dl_out.get("materialized_dir") if is_dl_mapping else None
                            if is_dl_mapping and bool(dl_out.get("deduplicated_hit")):
                                deduplicated_hits += 1
                            eff_queue.mark_downloaded(
                                str(job["job_id"]),
                                bytes_downloaded=bytes_dl,
                                content_sha256=str(c_sha) if c_sha else None,
                                extraction_id=str(ext_id) if ext_id else None,
                                extraction_request_hash=str(ext_req_hash) if ext_req_hash else None,
                                provider_request_hash=str(prov_req_hash) if prov_req_hash else None,
                                materialized_dir=str(mat_dir) if mat_dir else None,
                                owner_token=job_owner_token,
                                fencing_generation=job_fencing_generation,
                            )
                            if (
                                supports_deferred_mat
                                and is_dl_mapping
                                and isinstance(dl_out.get("materialization_args"), Mapping)
                            ):
                                post_cas_mat = materialize_fn(dl_out, target_root)
                                if callable(getattr(eff_queue, "set_materialized_dir", None)):
                                    eff_queue.set_materialized_dir(
                                        str(job["job_id"]),
                                        str(post_cas_mat),
                                        owner_token=job_owner_token,
                                        fencing_generation=job_fencing_generation,
                                    )
                            downloaded_scene_ids.append(sid)
                            for k_dl in (_canonical_scene_key(sid), _canonical_scene_key(pid)):
                                if k_dl:
                                    downloaded_timestamps[k_dl] = dl_ts
                        else:
                            eff_queue.mark_failed(
                                str(job["job_id"]),
                                "download_fn_returned_none_or_false",
                                retryable=True,
                                owner_token=job_owner_token,
                                fencing_generation=job_fencing_generation,
                            )
                            download_errors.append({
                                "scene_id": sid,
                                "error": "download_fn_returned_none_or_false",
                            })
                    except Exception as exc:
                        exc_name = type(exc).__name__
                        if exc_name == "LeaseLostError":
                            raise
                        err_msg = f"{exc_name}: {exc}"
                        if exc_name == "QualityRejectedDownloadError" or any(
                            tok in str(exc) for tok in ("missing_B04_B08", "missing_SCL_dataMask", "missing_VV_band", "qa_valid_fraction")
                        ):
                            eff_queue.mark_rejected_quality(
                                str(job["job_id"]),
                                err_msg,
                                owner_token=job_owner_token,
                                fencing_generation=job_fencing_generation,
                            )
                        else:
                            retryable_flag = bool(getattr(exc, "retryable", True))
                            if exc_name == "StorageQuotaExceededError":
                                retryable_flag = True
                            eff_queue.mark_failed(
                                str(job["job_id"]),
                                err_msg,
                                retryable=retryable_flag,
                                owner_token=job_owner_token,
                                fencing_generation=job_fencing_generation,
                            )
                        download_errors.append({
                            "scene_id": sid,
                            "error": err_msg,
                        })
                queue_summary = eff_queue.get_queue_summary(
                    plot_id=plot_id,
                    tenant_id=eff_tenant_id or None,
                    farm_id=eff_farm_id or None,
                    geometry_hash=eff_geometry_hash or None,
                )
            elif target_root is not None and missing_items:
                sched = select_prioritized_download_batch(
                    missing_items,
                    max_downloads=eff_max_downloads,
                    reference_end_date=req_end_d,
                    prospective_window_days=eff_prosp_days,
                    prospective_quota_ratio=eff_prosp_ratio,
                    consecutive_prospective_only_cycles=self._consecutive_prospective_only_cycles,
                )
                download_schedule = {
                    k: v for k, v in sched.items() if k != "selected"
                }
                batch_items = sched["selected"]
                for item in batch_items:
                    sid = str(item.get("scene_id") or "")
                    pid = str(item.get("provider_product_id") or sid)
                    try:
                        dl_out = _invoke_download_fn(
                            eff_download_fn,
                            item,
                            target_root,
                            polygon_geojson=polygon_geojson,
                            plot_id=plot_id,
                            geometry_hash=eff_geometry_hash,
                            tenant_id=eff_tenant_id,
                            farm_id=eff_farm_id,
                        )
                        if dl_out is not None and dl_out is not False:
                            dl_ts = _opt_utc_iso(
                                (dl_out.get("download_time") or dl_out.get("downloaded_at"))
                                if isinstance(dl_out, Mapping)
                                else None
                            ) or _utc_iso()
                            if isinstance(dl_out, Mapping) and bool(dl_out.get("deduplicated_hit")):
                                deduplicated_hits += 1
                            downloaded_scene_ids.append(sid)
                            for k_dl in (_canonical_scene_key(sid), _canonical_scene_key(pid)):
                                if k_dl:
                                    downloaded_timestamps[k_dl] = dl_ts
                    except Exception as exc:
                        download_errors.append({
                            "scene_id": sid,
                            "error": f"{type(exc).__name__}: {exc}",
                        })

            if download_schedule is not None:
                prev_consec = self._consecutive_prospective_only_cycles
                if (
                    download_schedule["prospective_selected"] > 0
                    and download_schedule["backfill_selected"] == 0
                    and download_schedule["backfill_pending"] > 0
                ):
                    self._consecutive_prospective_only_cycles += 1
                elif download_schedule["backfill_selected"] > 0:
                    self._consecutive_prospective_only_cycles = 0
                if (
                    eff_watermark_path is not None
                    and self._consecutive_prospective_only_cycles != prev_consec
                ):
                    cur_wm = load_discovery_watermark(
                        eff_watermark_path,
                        tenant_id=eff_tenant_id,
                        farm_id=eff_farm_id,
                        plot_id=str(plot_id),
                        geometry_hash=eff_geometry_hash,
                        request_identity=expected_req_id,
                    )
                    if cur_wm is not None:
                        cur_wm["consecutive_prospective_only_cycles"] = self._consecutive_prospective_only_cycles
                        save_discovery_watermark(
                            eff_watermark_path,
                            cur_wm,
                            tenant_id=eff_tenant_id,
                            farm_id=eff_farm_id,
                            plot_id=str(plot_id),
                            geometry_hash=eff_geometry_hash,
                            request_identity=expected_req_id,
                        )

            if downloaded_scene_ids:
                external_satellite_download_performed = True
                plot_dir, local_dirs, discoverable = _scan_local_scene_store(
                    scene_store,
                    plot_id,
                    geometry_hash=eff_geometry_hash,
                    committed_keys=committed_keys,
                )

        # Enrich discoverable local scenes with catalog/download timestamps without conflating them
        if discoverable:
            cat_by_key: Dict[str, Mapping[str, Any]] = {}
            for cat_it in (provider_catalog_result or {}).get("items") or ():
                if isinstance(cat_it, Mapping):
                    for k_cat in (
                        _canonical_scene_key(cat_it.get("scene_id")),
                        _canonical_scene_key(cat_it.get("provider_product_id")),
                    ):
                        if k_cat:
                            cat_by_key[k_cat] = cat_it
            for disc_item in discoverable:
                dk = _canonical_scene_key(disc_item.get("scene_id"))
                cat_match = cat_by_key.get(dk)
                if cat_match is not None:
                    if not disc_item.get("provider_publication_time") and cat_match.get("provider_publication_time"):
                        disc_item["provider_publication_time"] = cat_match["provider_publication_time"]
                    if not disc_item.get("discovery_time") and cat_match.get("discovery_time"):
                        disc_item["discovery_time"] = cat_match["discovery_time"]
                if not disc_item.get("download_time") and dk in downloaded_timestamps:
                    disc_item["download_time"] = downloaded_timestamps[dk]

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
            download_timestamps=downloaded_timestamps,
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
        self.used_frozen_backfill_manifest = used_frozen_backfill_manifest
        self.incremental_discovery_performed = incremental_discovery_performed
        self.last_manifest_validation = manifest_validation
        self.last_discovery_watermark = discovery_watermark_summary
        self.last_queue_summary = queue_summary
        self.last_deduplicated_hits = deduplicated_hits

        return {
            "tenant_id": eff_tenant_id,
            "farm_id": eff_farm_id,
            "plot_id": str(plot_id),
            "geometry_hash": eff_geometry_hash,
            "acquisition_mode": acquisition_mode,
            "external_catalogue_queried": external_catalogue_queried,
            "external_catalogue_succeeded": external_catalogue_succeeded,
            "external_satellite_download_performed": external_satellite_download_performed,
            "used_persisted_manifest": used_persisted_manifest,
            "used_frozen_backfill_manifest": used_frozen_backfill_manifest,
            "incremental_discovery_performed": incremental_discovery_performed,
            "manifest_validation": manifest_validation,
            "discovery_watermark": discovery_watermark_summary,
            "download_schedule": download_schedule,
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
    "MANIFEST_KIND_FROZEN_BACKFILL",
    "MANIFEST_KIND_INCREMENTAL_DISCOVERY",
    "DEFAULT_MANIFEST_MAX_AGE_SECONDS",
    "DEFAULT_DISCOVERY_OVERLAP_DAYS",
    "DEFAULT_PROSPECTIVE_WINDOW_DAYS",
    "DEFAULT_PROSPECTIVE_QUOTA_RATIO",
    "COPERNICUS_CDSE_STAC_SEARCH_URL",
    "DEFAULT_CDSE_COLLECTIONS",
    "DEFAULT_ARCHIVE_START_DATE",
    "OPEN_METEO_ERA5_ARCHIVE_URL",
    "OPEN_METEO_ERA5_DAILY_VARIABLES",
    "ERA5_PUBLICATION_LAG_DAYS",
    "extract_geojson_bbox",
    "extract_geojson_centroid",
    "compute_catalogue_request_identity",
    "compute_catalogue_scope_key",
    "build_frozen_backfill_manifest",
    "validate_catalogue_manifest",
    "reconcile_catalog_items_with_reprocessing",
    "save_discovery_watermark",
    "load_discovery_watermark",
    "select_prioritized_download_batch",
    "CopernicusCDSECatalogueClient",
    "OpenMeteoERA5RefreshClient",
    "save_catalogue_manifest",
    "load_catalogue_manifest",
    "reconcile_historical_archive_completeness",
    "SatelliteCatalogueAcquisitionAdapter",
]
