"""Pytest session configuration for AgriBrain test suite reliability.

Enforces single-threaded BLAS/OpenMP defaults before numpy/OpenBLAS workers
are imported or spawned via Windows multiprocessing (spawn mode), preventing
per-worker OpenBLAS thread-pool commit-memory exhaustion during full-suite
runs, and keeps parent process RSS lean via targeted GC hygiene.
"""

from __future__ import annotations

import gc
import os

_BLAS_THREAD_ENV_DEFAULTS = (
    ("OPENBLAS_NUM_THREADS", "1"),
    ("OMP_NUM_THREADS", "1"),
    ("MKL_NUM_THREADS", "1"),
    ("NUMEXPR_NUM_THREADS", "1"),
    ("VECLIB_MAXIMUM_THREADS", "1"),
    ("BLIS_NUM_THREADS", "1"),
)


def _apply_safe_blas_thread_caps() -> None:
    """Apply conservative BLAS thread caps unless explicitly overridden by caller."""
    for env_key, default_val in _BLAS_THREAD_ENV_DEFAULTS:
        os.environ.setdefault(env_key, default_val)


# Execute immediately on conftest import so env vars are inherited before any
# test module imports numpy/scipy or spawns multiprocessing workers.
_apply_safe_blas_thread_caps()

_HEAVY_TEST_KEYWORDS = (
    "multiprocess",
    "large_grid",
    "benchmark",
    "scaling",
    "chunked",
    "vectorization",
    "stress",
    "enkf",
)
_GC_COLLECT_INTERVAL = 50
_TESTS_SINCE_GC = 0


def pytest_configure(config) -> None:
    _apply_safe_blas_thread_caps()


def pytest_runtest_setup(item) -> None:
    """Reclaim parent heap memory right before spawning multiprocess worker pools."""
    nodeid_lower = item.nodeid.lower()
    if "multiprocess" in nodeid_lower:
        gc.collect()


def pytest_runtest_teardown(item, nextitem) -> None:
    """Keep parent RSS lean after heavy array/multiprocess tests and periodically."""
    global _TESTS_SINCE_GC
    _TESTS_SINCE_GC += 1
    nodeid_lower = item.nodeid.lower()
    if _TESTS_SINCE_GC >= _GC_COLLECT_INTERVAL or any(
        kw in nodeid_lower for kw in _HEAVY_TEST_KEYWORDS
    ):
        gc.collect()
        _TESTS_SINCE_GC = 0
