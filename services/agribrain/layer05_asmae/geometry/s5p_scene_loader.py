"""
Sentinel-5P Scene Loader for ASMAE.

Converts Sentinel-5P atmospheric/SIF data into ASMAESceneRuntime objects.
S5P provides:
  - Solar Induced Fluorescence (SIF) — direct photosynthesis proxy
  - NO₂, SO₂, CH₄ — atmospheric context
  - Aerosol index — radiometric correction context

S5P data is coarse (~3.5km–7km) and used as atmospheric context only.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..schema import ASMAESceneRuntime
from .scene_quality import SceneQualityResult, compute_metadata_completeness
from .spatial_reference import (
    SpatialReferenceError,
    affine_from_gdal,
    crs_is_projected_metre,
    gdal_from_affine,
    pixel_size_xy,
)

logger = logging.getLogger(__name__)


def load_s5p_scenes(
    s5p_data: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Convert S5P atmospheric data into scene dicts.

    S5P data is typically provided as aggregated atmospheric context
    rather than per-scene packages. This loader wraps it as a single
    scene for the ASMAE pipeline.
    """
    if not s5p_data or not isinstance(s5p_data, dict):
        return []

    results = []
    try:
        scene_id = s5p_data.get("scene_id", "s5p_atmospheric")
        acq_str = s5p_data.get("acquisition_time", "")
        acq_dt = datetime.now(timezone.utc)
        if acq_str:
            try:
                acq_dt = datetime.fromisoformat(acq_str).replace(tzinfo=timezone.utc)
            except Exception:
                pass

        bands = {}
        raster_shape = None
        for key in ("sif", "no2", "so2", "ch4", "aerosol_index"):
            val = s5p_data.get(key)
            if val is not None:
                if isinstance(val, (list, tuple)) or hasattr(val, "ndim"):
                    try:
                        import numpy as np

                        arr = np.asarray(val, dtype=np.float32)
                        if arr.ndim == 2 and arr.size > 0:
                            if raster_shape is None:
                                raster_shape = arr.shape
                            bands[key] = arr
                            continue
                    except Exception:
                        pass
                bands[key] = val

        if not bands:
            return []

        raw_width = int(s5p_data.get("width") or 0)
        raw_height = int(s5p_data.get("height") or 0)
        if raster_shape is not None:
            if (raw_width > 0 and raw_width != raster_shape[1]) or (
                raw_height > 0 and raw_height != raster_shape[0]
            ):
                logger.warning(
                    "S5P scene %s: declared shape (%d, %d) mismatches raster %s",
                    scene_id, raw_height, raw_width, raster_shape,
                )
                return []
            height, width = int(raster_shape[0]), int(raster_shape[1])
        else:
            width = raw_width
            height = raw_height

        raw_crs = s5p_data.get("crs")
        crs = str(raw_crs).strip() if raw_crs and str(raw_crs).strip() else None

        transform: List[float] = []
        raw_transform = s5p_data.get("transform")
        if raw_transform is not None:
            try:
                affine = affine_from_gdal(raw_transform)
                px_x, px_y = pixel_size_xy(raw_transform)
                transform = gdal_from_affine(affine)
            except SpatialReferenceError as exc:
                logger.warning("S5P scene %s has invalid GDAL transform: %s", scene_id, exc)
                return []
            if crs is not None and not crs_is_projected_metre(crs):
                try:
                    from rasterio.crs import CRS

                    if CRS.from_user_input(crs).is_geographic and (px_x >= 1.0 or px_y >= 1.0):
                        logger.warning(
                            "S5P scene %s mixes geographic CRS '%s' with non-degree pixel size (%s, %s)",
                            scene_id, crs, px_x, px_y,
                        )
                        return []
                except Exception:
                    pass
        elif width > 0 and height > 0 and crs:
            bounds = s5p_data.get("bounds")
            if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
                west, south, east, north = [float(b) for b in bounds]
                if east > west and north > south:
                    transform = [
                        west,
                        (east - west) / float(width),
                        0.0,
                        north,
                        0.0,
                        -(north - south) / float(height),
                    ]
            elif (
                s5p_data.get("origin_x") is not None
                and s5p_data.get("origin_y") is not None
                and crs_is_projected_metre(crs)
            ):
                res_m = float(s5p_data.get("resolution_m") or 3500.0)
                if math.isfinite(res_m) and res_m > 0.0:
                    transform = [
                        float(s5p_data["origin_x"]),
                        res_m,
                        0.0,
                        float(s5p_data["origin_y"]),
                        0.0,
                        -res_m,
                    ]

        if width > 0 and height > 0 and (not crs or not transform):
            logger.warning(
                "S5P scene %s declares %dx%d grid without valid CRS/GDAL transform; rejecting",
                scene_id, width, height,
            )
            return []

        runtime = ASMAESceneRuntime(
            scene_id=scene_id,
            sensor="S5P",
            acquisition_time=acq_dt,
            crs=crs,
            transform=transform,
            width=width,
            height=height,
            bands=bands,
            masks={},
            transform_convention="gdal",
            qa_score=0.5,  # Coarse data gets moderate quality
            provenance_ref=f"s5p_loader_{scene_id}",
        )

        quality = SceneQualityResult(
            scene_id=scene_id,
            sensor="S5P",
            clear_pixel_fraction=0.8,
            valid_polygon_coverage=0.5,
            radiometric_quality=0.7,
            temporal_spacing_score=0.5,
            metadata_completeness=compute_metadata_completeness(
                has_crs=bool(crs),
                has_transform=bool(transform),
                has_acquisition_time=bool(acq_str),
            ),
            sensor_specific_quality=0.7,
        )
        quality.compute()
        runtime.qa_score = quality.overall

        results.append({
            "runtime": runtime,
            "quality": quality,
            "packets": [],
            "metadata": {"band_list": list(bands.keys())},
        })
    except Exception as e:
        logger.warning("Failed to load S5P data: %s", e)

    return results
