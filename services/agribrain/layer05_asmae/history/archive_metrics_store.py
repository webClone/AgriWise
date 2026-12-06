"""
Archive Metrics Store.
Manages saving and loading historical, retrovalidation, BMA, and baseline metrics
under a dedicated directory path:
- Legacy unscoped:
  services/agribrain/artifacts/archive_metrics/{plot_id}/{geometry_hash}/{archive_run_id}/
- Reserved unscoped (for plot_id colliding with root namespaces such as 'scoped'):
  services/agribrain/artifacts/archive_metrics/__unscoped__/{plot_id}/{geometry_hash}/{archive_run_id}/
- Scoped (when tenant_id or farm_id is provided):
  services/agribrain/artifacts/archive_metrics/scoped/{tenant_id}/{farm_id}/{plot_id}/{geometry_hash}/{archive_run_id}/
"""
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


class ArchiveMetricsStore:
    def __init__(self, workspace_root=None, agribrain_root=None, metrics_root=None):
        env_metrics_root = os.environ.get("AGRIBRAIN_METRICS_ROOT")
        if metrics_root is None and env_metrics_root:
            metrics_root = env_metrics_root

        if metrics_root is not None:
            resolved_metrics_root = Path(metrics_root).resolve()
            self.metrics_root = str(resolved_metrics_root)
            if workspace_root:
                self.workspace_root = str(workspace_root)
            else:
                parents = resolved_metrics_root.parents
                if len(parents) > 2:
                    self.workspace_root = str(parents[2])
                elif parents:
                    self.workspace_root = str(parents[-1])
                else:
                    self.workspace_root = str(resolved_metrics_root)
            return

        if agribrain_root is not None:
            self.metrics_root = str(
                Path(agribrain_root).resolve() / "artifacts" / "archive_metrics"
            )
            self.workspace_root = workspace_root or str(Path(agribrain_root).resolve().parent)
            return

        if workspace_root is not None:
            self.workspace_root = str(Path(workspace_root).resolve())
            self.metrics_root = str(
                Path(workspace_root).resolve()
                / "services"
                / "agribrain"
                / "artifacts"
                / "archive_metrics"
            )
            return

        agribrain_root = Path(__file__).resolve().parents[2]
        self.metrics_root = str(agribrain_root / "artifacts" / "archive_metrics")
        self.workspace_root = str(agribrain_root.parent)

    _INVALID_WINDOWS_CHARS = frozenset('<>:"/\\|?*')
    _SHA256_GEOMETRY_RE = re.compile(r"^sha256:([0-9a-fA-F]+)$", re.IGNORECASE)

    @classmethod
    def _validate_segment(
        cls,
        value: Optional[str],
        field_name: str,
        *,
        allow_empty: bool = False,
    ) -> str:
        clean = str(value if value is not None else "").strip()
        if not clean:
            if allow_empty:
                return ""
            raise ValueError(f"{field_name} must not be empty")
        if (
            clean in (".", "..")
            or ".." in clean
            or any(ord(ch) < 32 or ch in cls._INVALID_WINDOWS_CHARS for ch in clean)
        ):
            raise ValueError(f"Invalid characters in {field_name}: {value}")
        return clean

    @classmethod
    def _normalize_geometry_segment(cls, geometry_hash: Optional[str]) -> str:
        clean = str(geometry_hash if geometry_hash is not None else "").strip()
        if clean:
            match = cls._SHA256_GEOMETRY_RE.fullmatch(clean)
            if match:
                clean = f"sha256_{match.group(1)}"
        return cls._validate_segment(clean, "geometry_hash")

    @classmethod
    def _resolve_scope(
        cls,
        tenant_id: Optional[str],
        farm_id: Optional[str],
    ) -> Tuple[Optional[str], Optional[str], bool]:
        t_clean = (
            cls._validate_segment(tenant_id, "tenant_id", allow_empty=True)
            if tenant_id is not None
            else ""
        )
        f_clean = (
            cls._validate_segment(farm_id, "farm_id", allow_empty=True)
            if farm_id is not None
            else ""
        )
        is_scoped = bool(t_clean or f_clean)
        return (t_clean or None, f_clean or None, is_scoped)

    def _assert_contained(self, target_path: str) -> None:
        root_resolved = Path(self.metrics_root).resolve()
        target_resolved = Path(target_path).resolve()
        if not target_resolved.is_relative_to(root_resolved):
            raise ValueError(f"Path traversal detected outside metrics_root: {target_path}")

    _RESERVED_UNSCOPED_ROOT = "__unscoped__"
    _COLLIDING_UNSCOPED_SEGMENTS = frozenset({"scoped", "__unscoped__"})

    def _get_plot_dir(
        self,
        plot_id: str,
        *,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
    ) -> str:
        p_clean = self._validate_segment(plot_id, "plot_id")
        t_clean, f_clean, is_scoped = self._resolve_scope(tenant_id, farm_id)
        if is_scoped:
            t_seg = t_clean or "_unscoped_tenant"
            f_seg = f_clean or "_unscoped_farm"
            target = os.path.join(self.metrics_root, "scoped", t_seg, f_seg, p_clean)
        elif p_clean.lower() in self._COLLIDING_UNSCOPED_SEGMENTS:
            target = os.path.join(self.metrics_root, self._RESERVED_UNSCOPED_ROOT, p_clean)
        else:
            target = os.path.join(self.metrics_root, p_clean)
        self._assert_contained(target)
        return target

    def _get_dir(
        self,
        plot_id: str,
        geometry_hash: str,
        archive_run_id: str,
        *,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
    ) -> str:
        g_clean = self._normalize_geometry_segment(geometry_hash)
        r_clean = self._validate_segment(archive_run_id, "archive_run_id")
        plot_dir = self._get_plot_dir(plot_id, tenant_id=tenant_id, farm_id=farm_id)
        target = os.path.join(plot_dir, g_clean, r_clean)
        self._assert_contained(target)
        return target

    def _write_json_atomically(self, dir_path: str, filename: str, data: Dict[str, Any]) -> None:
        os.makedirs(dir_path, exist_ok=True)
        file_path = os.path.join(dir_path, filename)
        fd, temp_path = tempfile.mkstemp(dir=dir_path, suffix=".tmp")
        os.close(fd)
        try:
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(temp_path, file_path)
        except Exception as e:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            raise e

    def save_all_metrics(
        self,
        plot_id: str,
        geometry_hash: str,
        archive_run_id: str,
        historical: Dict[str, Any],
        retrovalidation: Dict[str, Any],
        archive_bma: Dict[str, Any],
        baseline: Dict[str, Any],
        archive_posterior: Optional[Dict[str, Any]] = None,
        *,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
    ) -> None:
        """Saves all 4 types of metrics atomically under the dedicated path."""
        dir_path = self._get_dir(
            plot_id,
            geometry_hash,
            archive_run_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
        )
        self._write_json_atomically(dir_path, "historical_metrics.json", historical)
        self._write_json_atomically(dir_path, "retrovalidation_metrics.json", retrovalidation)
        self._write_json_atomically(dir_path, "archive_bma_metrics.json", archive_bma)
        self._write_json_atomically(dir_path, "baseline_metrics.json", baseline)
        if archive_posterior is not None:
            self._write_json_atomically(
                dir_path, "archive_posterior.json", archive_posterior
            )

    def load_metrics_file(
        self,
        plot_id: str,
        geometry_hash: str,
        archive_run_id: str,
        filename: str,
        *,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Loads a metrics JSON file if exists, otherwise returns None."""
        clean_filename = self._validate_segment(filename, "filename")
        dir_path = self._get_dir(
            plot_id,
            geometry_hash,
            archive_run_id,
            tenant_id=tenant_id,
            farm_id=farm_id,
        )
        file_path = os.path.join(dir_path, clean_filename)
        if not os.path.exists(file_path):
            return None
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            # Propagate malformed JSON error instead of silent fallback
            raise ValueError(f"Malformed JSON in metrics file: {file_path}")

    def get_latest_metrics_info(
        self,
        plot_id: str,
        geometry_hash: Optional[str] = None,
        *,
        tenant_id: Optional[str] = None,
        farm_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Scans archive_metrics for plot_id (and optional tenant_id/farm_id/geometry_hash).
        Returns a dict containing metrics hash, run_id, geometry_hash, and data.
        """
        t_clean, f_clean, is_scoped = self._resolve_scope(tenant_id, farm_id)
        plot_dir = self._get_plot_dir(plot_id, tenant_id=tenant_id, farm_id=farm_id)
        if geometry_hash is not None and str(geometry_hash).strip():
            g_clean = self._normalize_geometry_segment(geometry_hash)
            search_dir = os.path.join(plot_dir, g_clean)
            self._assert_contained(search_dir)
        else:
            search_dir = plot_dir

        if not os.path.exists(search_dir) or not os.path.isdir(search_dir):
            return None

        scoped_root_resolved = (Path(self.metrics_root).resolve() / "scoped")
        search_dir_resolved = Path(search_dir).resolve()
        if not is_scoped and (
            search_dir_resolved == scoped_root_resolved
            or search_dir_resolved.is_relative_to(scoped_root_resolved)
        ):
            return None

        # Scan only the exact expected directory depth:
        # - when geometry_hash is given: search_dir/{archive_run_id}/historical_metrics.json
        # - otherwise: plot_dir/{geometry_hash}/{archive_run_id}/historical_metrics.json
        candidates = []
        if geometry_hash is not None and str(geometry_hash).strip():
            with os.scandir(search_dir) as run_entries:
                for run_entry in run_entries:
                    if not run_entry.is_dir(follow_symlinks=False):
                        continue
                    file_path = os.path.join(run_entry.path, "historical_metrics.json")
                    if os.path.isfile(file_path):
                        candidates.append((os.path.getmtime(file_path), run_entry.path))
        else:
            with os.scandir(search_dir) as geom_entries:
                for geom_entry in geom_entries:
                    if not geom_entry.is_dir(follow_symlinks=False):
                        continue
                    with os.scandir(geom_entry.path) as run_entries:
                        for run_entry in run_entries:
                            if not run_entry.is_dir(follow_symlinks=False):
                                continue
                            file_path = os.path.join(run_entry.path, "historical_metrics.json")
                            if os.path.isfile(file_path):
                                candidates.append((os.path.getmtime(file_path), run_entry.path))

        if not candidates:
            return None

        # Pick the latest modified one
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        latest_root = candidates[0][1]
        self._assert_contained(latest_root)

        # Extract geometry_hash and archive_run_id relative to plot_dir
        try:
            rel_parts = Path(latest_root).resolve().relative_to(Path(plot_dir).resolve()).parts
            geom_hash = rel_parts[0]
            run_id = rel_parts[1]
        except (ValueError, IndexError):
            geom_hash = "unknown_geom"
            run_id = "unknown_run"

        # Read the 4 JSON files and compute a combined hash
        hasher = hashlib.sha256()
        files_to_hash = [
            "historical_metrics.json",
            "retrovalidation_metrics.json",
            "archive_bma_metrics.json",
            "baseline_metrics.json",
        ]

        loaded_data = {}
        for f_name in files_to_hash:
            f_path = os.path.join(latest_root, f_name)
            if not os.path.exists(f_path):
                return None
            try:
                with open(f_path, "r", encoding="utf-8") as f:
                    content = f.read()
                    parsed = json.loads(content)
                    loaded_data[f_name.replace(".json", "")] = parsed
                    hasher.update(content.encode("utf-8"))
            except Exception:
                raise ValueError(f"Malformed JSON in metrics file: {f_path}")

        # The certified posterior is optional for legacy archive runs. When
        # present it participates in archive identity and is exposed to the
        # live resilient path; metadata-only metric bundles cannot impersonate
        # it.
        posterior_path = os.path.join(latest_root, "archive_posterior.json")
        if os.path.exists(posterior_path):
            try:
                with open(posterior_path, "r", encoding="utf-8") as f:
                    content = f.read()
                    loaded_data["archive_posterior"] = json.loads(content)
                    hasher.update(content.encode("utf-8"))
            except Exception:
                raise ValueError(
                    f"Malformed JSON in metrics file: {posterior_path}"
                )

        metrics_hash = hasher.hexdigest()

        hist_data = loaded_data.get("historical_metrics", {})
        bma_data = loaded_data.get("archive_bma_metrics", {})
        retro_data = loaded_data.get("retrovalidation_metrics", {})
        base_data = loaded_data.get("baseline_metrics", {})

        out: Dict[str, Any] = {
            "plot_id": str(plot_id).strip(),
            "archive_run_id": run_id,
            "geometry_hash": geom_hash,
            "archive_metrics_hash": metrics_hash,
            "archive_policy_version": hist_data.get("archive_policy_version", "v90_7_1_archive_policy"),
            "retrovalidation_policy_version": retro_data.get("retrovalidation_policy_version", "v90_7_1_retrovalidation_policy"),
            "archive_bma_policy_version": bma_data.get("archive_bma_policy_version", "v90_7_1_bma_policy"),
            "baseline_policy_version": base_data.get("baseline_policy_version", "v90_7_1_baseline_policy"),
            "data": loaded_data,
        }
        if is_scoped:
            out["tenant_id"] = t_clean
            out["farm_id"] = f_clean
        return out
