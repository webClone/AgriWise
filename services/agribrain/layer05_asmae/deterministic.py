"""
V79A Phase 2: Deterministic utilities.

All stochastic ASMAE operations must be reproducible given the same inputs.

Rules:
  - NEVER use Python's built-in hash() — it is salted per process.
  - Use SHA-256 for stable, cross-platform deterministic seeds.
  - Every function that uses randomness accepts a `rng: random.Random` parameter.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from typing import Any, Dict, List, Optional


def stable_seed(*parts: str) -> int:
    """Compute a deterministic seed from string parts using SHA-256.

    Unlike Python's hash(), this is stable across processes, platforms,
    and Python versions.

    Args:
        *parts: String components to hash (run_id, plot_id, geometry_hash, etc.)

    Returns:
        A 32-bit unsigned integer suitable for random.Random(seed).
    """
    raw = "|".join(str(p) for p in parts)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return int(digest[:8], 16)


def make_rng(
    run_id: str,
    plot_id: str,
    geometry_hash: str,
    model_version: str = "",
    extra: str = "",
) -> random.Random:
    """Create a deterministic Random instance for an ASMAE run.

    Same inputs → same RNG → same outputs (reproducibility).

    Args:
        run_id: Unique run identifier.
        plot_id: Plot identifier.
        geometry_hash: Geometry fingerprint.
        model_version: ASMAE model/config version.
        extra: Optional extra salt (e.g., step name).

    Returns:
        A seeded random.Random instance.
    """
    from .config import ASMAE_VERSION
    version = model_version or ASMAE_VERSION
    seed = stable_seed(run_id, plot_id, geometry_hash, version, extra)
    return random.Random(seed)


def _normalize_grid_value(val: Any, *, key: str) -> Any:
    """Recursively normalize grid values while preserving None sentinels and failing closed on NaN/Inf."""
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if hasattr(val, "mask") and hasattr(val, "data"):
        # Masked array support: masked positions become None, unmasked are validated
        data_list = val.data.tolist()
        mask_list = val.mask.tolist()
        if isinstance(mask_list, bool):
            if mask_list:
                return None if not isinstance(data_list, list) else [None for _ in data_list]
            return _normalize_grid_value(data_list, key=key)
        return _normalize_masked_pair(data_list, mask_list, key=key)
    if hasattr(val, "tolist") and not isinstance(val, (list, tuple, dict, str, bytes)):
        return _normalize_grid_value(val.tolist(), key=key)
    if isinstance(val, (int, float)):
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError(f"Non-finite value in grid {key!r}: {val!r}")
        rval = round(fval, 6)
        return 0.0 if rval == 0.0 else rval
    if isinstance(val, (list, tuple)):
        return [_normalize_grid_value(item, key=key) for item in val]
    if isinstance(val, dict):
        return {
            str(k): _normalize_grid_value(v, key=f"{key}.{k}")
            for k, v in sorted(val.items(), key=lambda kv: str(kv[0]))
        }
    return str(val)


def _normalize_masked_pair(data: Any, mask: Any, *, key: str) -> Any:
    if isinstance(data, list) and isinstance(mask, list):
        return [_normalize_masked_pair(d, m, key=key) for d, m in zip(data, mask)]
    if bool(mask):
        return None
    return _normalize_grid_value(data, key=key)


def hash_grid_dict(grid_dict: Dict[str, Any]) -> str:
    """Deterministic hash of a {name: 2D_grid} dict.

    Used for content-based output hashing (P0-9).
    Handles both {state_name: [[vals]]} and {mz_id: [vals]} formats,
    preserving None sentinel positions and failing closed on NaN/Inf.
    """
    if not grid_dict:
        return hashlib.sha256(b"empty").hexdigest()[:16]

    normalized = {
        str(key): _normalize_grid_value(grid_dict[key], key=str(key))
        for key in sorted(grid_dict.keys(), key=str)
    }
    raw = json.dumps(
        normalized, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def hash_weak_labels(labels: List[dict]) -> str:
    """Deterministic hash of weak label values."""
    if not labels:
        return hashlib.sha256(b"no_labels").hexdigest()[:16]

    # Hash the training weights and estimates (the scientific content)
    parts = []
    for label in sorted(labels, key=lambda l: (l.get("microzone_id", ""), l.get("state_name", ""))):
        est = float(label.get("estimate", 0))
        wt = float(label.get("training_weight", 0))
        if not (math.isfinite(est) and math.isfinite(wt)):
            raise ValueError(
                f"Non-finite weak label value for {label.get('microzone_id')}:{label.get('state_name')}"
            )
        parts.append(
            f"{label.get('microzone_id')}:{label.get('state_name')}:"
            f"{est:.6f}:{wt:.4f}"
        )

    raw = "|".join(parts).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _flatten_to_floats(val: Any) -> List[Optional[float]]:
    """Recursively flatten nested lists while preserving None sentinels and rejecting NaN/Inf."""
    result: List[Optional[float]] = []
    if val is None:
        result.append(None)
    elif isinstance(val, (int, float)) and not isinstance(val, bool):
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError(f"Non-finite value in grid: {val!r}")
        result.append(fval)
    elif isinstance(val, (list, tuple)):
        for item in val:
            result.extend(_flatten_to_floats(item))
    return result
