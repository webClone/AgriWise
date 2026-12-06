"""
Archive Operator Builder.
Generates H_t observation operators for historical scene stacks.
Integrates with OperatorCache to bypass redundant computations.
"""
from typing import List, Optional, Dict
from ..geometry.coregistration import CoregistrationResult
from ..geometry.operator_builder import build_operators_for_stack, ObservationOperatorRuntime
from ..geometry.spatial_reference import TargetMicrozoneGrid, target_grid_from_reference
from ..schema import ASMAESceneRuntime
from .operator_cache import OperatorCache

class ArchiveOperatorBuilder:
    def __init__(self, cache_dir: Optional[str] = None):
        self.cache = OperatorCache(cache_dir=cache_dir)

    def build_operators(
        self,
        scenes: List[ASMAESceneRuntime],
        candidate_resolution_m: int,
        target_grid: Optional[TargetMicrozoneGrid] = None,
        coreg_results: Optional[List[CoregistrationResult]] = None,
    ) -> List[ObservationOperatorRuntime]:
        """
        Builds H_t operators for the given stack of scenes,
        using cached matrices where available.
        """
        if not scenes:
            return []

        # We process scene by scene to check cache individually
        operators: List[ObservationOperatorRuntime] = []

        # P0-4 reference origin determination (canonical GDAL order: [ox, dx, rx, oy, ry, dy])
        ref_origin = None
        ref_transform = scenes[0].transform
        if ref_transform and len(ref_transform) >= 6:
            ref_origin = (ref_transform[0], ref_transform[3])

        if target_grid is None:
            target_grid = target_grid_from_reference(scenes[0], candidate_resolution_m)

        for idx, scene in enumerate(scenes):
            coreg = (
                coreg_results[idx]
                if coreg_results is not None and idx < len(coreg_results)
                else None
            )
            single_ops = build_operators_for_stack(
                scenes=[scene],
                candidate_resolution_m=candidate_resolution_m,
                coreg_results=([coreg] if coreg is not None else None),
                target_grid=target_grid,
            )
            if not single_ops:
                continue

            op = single_ops[0]
            op_id = op.operator_id

            # Check cache
            cached_matrix = self.cache.load_matrix(op_id)
            if cached_matrix is not None:
                op.H_matrix = cached_matrix
            else:
                # Cache miss: if H_matrix was computed, save it
                if op.H_matrix is not None:
                    self.cache.save_matrix(op_id, op.H_matrix)

            operators.append(op)

        return operators
