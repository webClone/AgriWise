"""
External Scene Loader for ASMAE.

Handles non-Sentinel external imagery:
  - Ground-truth/farmer photos (via Layer 0 perception)
  - Drone imagery
  - Aerial survey data
  - Third-party satellite (Planet, Maxar, etc.)

External scenes are tagged as "EXTERNAL" sensor and receive moderate
quality scores since they lack standardized QA metadata.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..schema import ASMAESceneRuntime
from .scene_quality import SceneQualityResult

logger = logging.getLogger(__name__)


def load_external_scenes(
    external_data: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Convert external imagery records into scene dicts.

    Args:
        external_data: List of external image metadata dicts, each with:
            - scene_id: str
            - acquisition_time: str (ISO 8601)
            - source: str (e.g., "drone", "planet", "farmer_photo")
            - resolution_m: float
            - crs: str
            - bands: dict
    """
    if not external_data:
        return []

    results = []
    for record in external_data:
        if not isinstance(record, dict):
            continue
        try:
            scene_id = record.get("scene_id", f"ext_{len(results)}")
            acq_str = record.get("acquisition_time", "")
            try:
                acq_dt = datetime.fromisoformat(acq_str)
                if acq_dt.tzinfo is None:
                    acq_dt = acq_dt.replace(tzinfo=timezone.utc)
                else:
                    acq_dt = acq_dt.astimezone(timezone.utc)
            except Exception as e:
                logger.warning("External scene %s has invalid/unparseable acquisition_time '%s' — rejecting: %s", scene_id, acq_str, e)
                continue

            bands = record.get("bands", {})
            if not isinstance(bands, dict):
                bands = {}

            crs = str(record.get("crs") or "").strip()
            transform = record.get("transform")
            width = record.get("width")
            height = record.get("height")
            if not (
                crs
                and isinstance(transform, (list, tuple))
                and len(transform) == 6
                and all(isinstance(value, (int, float)) for value in transform)
                and isinstance(width, int) and width > 0
                and isinstance(height, int) and height > 0
            ):
                logger.warning(
                    "External scene %s has no explicit spatial grid contract; rejecting",
                    scene_id,
                )
                continue

            runtime = ASMAESceneRuntime(
                scene_id=scene_id,
                sensor="EXTERNAL",
                acquisition_time=acq_dt,
                crs=crs,
                transform=list(transform),
                width=width,
                height=height,
                bands=bands,
                masks={},
                qa_score=0.5,
                provenance_ref=f"ext_loader_{scene_id}",
            )

            quality = SceneQualityResult(
                scene_id=scene_id,
                sensor="EXTERNAL",
                clear_pixel_fraction=0.9,
                valid_polygon_coverage=record.get("coverage", 0.5),
                radiometric_quality=0.5,
                temporal_spacing_score=0.5,
                metadata_completeness=0.5,
                sensor_specific_quality=0.7,
            )
            quality.compute()
            runtime.qa_score = quality.overall

            # Resolve spatial resolution from metadata or canonical GDAL transform[1]
            def _gdal_pixel_size(t: Any) -> float:
                if isinstance(t, (list, tuple)) and len(t) >= 6:
                    px = math.hypot(float(t[1]), float(t[4]))
                    py = math.hypot(float(t[2]), float(t[5]))
                    if px > 0.0 and py > 0.0:
                        return (px + py) / 2.0
                    if px > 0.0:
                        return px
                elif isinstance(t, (list, tuple)) and len(t) >= 2 and t[1]:
                    return float(abs(t[1]))
                return 10.0

            raw_res = record.get("resolution_m")
            if raw_res is not None:
                try:
                    parsed_res = float(raw_res)
                    resolution_m = parsed_res if (math.isfinite(parsed_res) and parsed_res > 0.0) else _gdal_pixel_size(transform)
                except (ValueError, TypeError):
                    resolution_m = _gdal_pixel_size(transform)
            else:
                resolution_m = _gdal_pixel_size(transform)

            results.append({
                "runtime": runtime,
                "quality": quality,
                "packets": [],
                "metadata": {
                    "source": record.get("source", "unknown"),
                    "resolution_m": resolution_m,
                },
            })
        except Exception as e:
            logger.warning("Failed to load external scene: %s", e)

    return results
