import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Mapping, Optional, Tuple, Union


PLACEHOLDER_SCOPE_IDENTIFIERS = frozenset({
    "",
    "default",
    "default_tenant",
    "default_farm",
    "default_plot",
    "default_geom",
    "f750290c",
    "g1",
    "e1",
    "empty_geometry",
    "empty_geom_hash",
    "unknown_geo",
    "missing",
    "unknown",
    "none",
    "null",
    "unassigned",
})


class LeaseLostError(RuntimeError, PermissionError):
    """Canonical error raised when a lease or fencing generation is lost or superseded."""

    worker_lease_lost = True


def is_placeholder_identifier(value: Any) -> bool:
    """Return True when ``value`` is empty, malformed, or a known fallback placeholder."""
    if value is None or isinstance(value, (bool, dict, list, tuple, set)):
        return True
    raw = str(value).strip()
    if not raw:
        return True
    low = raw.lower()
    unprefixed = low[7:] if low.startswith("sha256:") else low
    return low in PLACEHOLDER_SCOPE_IDENTIFIERS or unprefixed in PLACEHOLDER_SCOPE_IDENTIFIERS


def validate_strict_scope_identifier(value: Any, *, field_name: str = "identifier") -> str:
    """Validate and return a trimmed strict scope identifier, rejecting fallback placeholders."""
    if is_placeholder_identifier(value):
        raise ValueError(f"invalid_or_placeholder_scope_{field_name}:{value!r}")
    return str(value).strip()


def _normalize_scope_namespace(namespace: Any, *, strict: bool = False) -> str:
    if namespace is None:
        if strict:
            raise ValueError("invalid_or_placeholder_scope_namespace:None")
        return "default"
    if isinstance(namespace, (bool, dict, list, tuple, set)):
        raise ValueError(f"invalid_scope_namespace:{namespace!r}")
    ns = str(namespace).strip()
    if not ns:
        if strict:
            raise ValueError(f"invalid_or_placeholder_scope_namespace:{namespace!r}")
        return "default"
    if ns.lower() == "default":
        if strict:
            raise ValueError(f"invalid_or_placeholder_scope_namespace:{namespace!r}")
        return "default"
    if ns.lower() in (PLACEHOLDER_SCOPE_IDENTIFIERS - {"", "default"}):
        raise ValueError(f"invalid_or_placeholder_scope_namespace:{namespace!r}")
    return ns


@dataclass(frozen=True)
class PlotNamespace:
    tenant_id: str
    farm_id: str
    plot_id: str

    def is_valid(self) -> bool:
        return bool(
            self.tenant_id and str(self.tenant_id).strip() and
            self.farm_id and str(self.farm_id).strip() and
            self.plot_id and str(self.plot_id).strip()
        )

    def is_strictly_valid(self) -> bool:
        """Return True only when all 3 namespace identifiers are non-placeholder tokens."""
        return bool(
            self.is_valid()
            and not is_placeholder_identifier(self.tenant_id)
            and not is_placeholder_identifier(self.farm_id)
            and not is_placeholder_identifier(self.plot_id)
        )

    def stable_key(self) -> str:
        return f"{self.tenant_id.strip()}::{self.farm_id.strip()}::{self.plot_id.strip()}"

    def to_tuple(self) -> Tuple[str, str, str]:
        return (self.tenant_id.strip(), self.farm_id.strip(), self.plot_id.strip())

    def __str__(self) -> str:
        return f"{self.tenant_id}:{self.farm_id}:{self.plot_id}"


def compute_domain_scope_hash(
    tenant_id: str,
    farm_id: str,
    plot_id: str,
    geometry_hash: str,
    namespace: str = "default",
) -> str:
    """Compute canonical SHA-256 hash for a strict 4-part scope + namespace."""
    t_id = validate_strict_scope_identifier(tenant_id, field_name="tenant_id")
    f_id = validate_strict_scope_identifier(farm_id, field_name="farm_id")
    p_id = validate_strict_scope_identifier(plot_id, field_name="plot_id")
    g_hash = validate_strict_scope_identifier(geometry_hash, field_name="geometry_hash")
    ns = _normalize_scope_namespace(namespace)
    canonical_key = json.dumps(
        [t_id, f_id, p_id, g_hash, ns],
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical_key.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DomainScopeKey:
    """Strict canonical domain scope key rejecting fallback placeholders."""

    tenant_id: str
    farm_id: str
    plot_id: str
    geometry_hash: str
    namespace: str = "default"

    def __post_init__(self) -> None:
        t_id = validate_strict_scope_identifier(self.tenant_id, field_name="tenant_id")
        f_id = validate_strict_scope_identifier(self.farm_id, field_name="farm_id")
        p_id = validate_strict_scope_identifier(self.plot_id, field_name="plot_id")
        g_hash = validate_strict_scope_identifier(self.geometry_hash, field_name="geometry_hash")
        ns = _normalize_scope_namespace(self.namespace)
        object.__setattr__(self, "tenant_id", t_id)
        object.__setattr__(self, "farm_id", f_id)
        object.__setattr__(self, "plot_id", p_id)
        object.__setattr__(self, "geometry_hash", g_hash)
        object.__setattr__(self, "namespace", ns)

    @property
    def scope_hash(self) -> str:
        return compute_domain_scope_hash(
            self.tenant_id,
            self.farm_id,
            self.plot_id,
            self.geometry_hash,
            self.namespace,
        )

    @property
    def plot_namespace(self) -> PlotNamespace:
        return PlotNamespace(
            tenant_id=self.tenant_id,
            farm_id=self.farm_id,
            plot_id=self.plot_id,
        )

    def to_tuple(self) -> Tuple[str, str, str, str, str]:
        return (self.tenant_id, self.farm_id, self.plot_id, self.geometry_hash, self.namespace)

    def stable_key(self) -> str:
        return f"{self.tenant_id}::{self.farm_id}::{self.plot_id}::{self.geometry_hash}::{self.namespace}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "farm_id": self.farm_id,
            "plot_id": self.plot_id,
            "geometry_hash": self.geometry_hash,
            "namespace": self.namespace,
            "scope_hash": self.scope_hash,
        }

    @classmethod
    def from_namespace(
        cls,
        plot_namespace: Union[PlotNamespace, Mapping[str, Any]],
        *,
        geometry_hash: str,
        namespace: str = "default",
    ) -> "DomainScopeKey":
        ns_obj = _coerce_namespace(plot_namespace, strict=True)
        return cls(
            tenant_id=ns_obj.tenant_id,
            farm_id=ns_obj.farm_id,
            plot_id=ns_obj.plot_id,
            geometry_hash=geometry_hash,
            namespace=namespace,
        )

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "DomainScopeKey":
        if not isinstance(raw, Mapping):
            raise ValueError("DomainScopeKey mapping is required")
        plot_ns = raw.get("plot_namespace")
        if isinstance(plot_ns, (PlotNamespace, Mapping)):
            ns_obj = _coerce_namespace(
                plot_ns,
                tenant_id=str(raw.get("tenant_id") or ""),
                farm_id=str(raw.get("farm_id") or ""),
                strict=True,
            )
            t_id, f_id, p_id = ns_obj.to_tuple()
        else:
            t_id = raw.get("tenant_id")
            f_id = raw.get("farm_id")
            p_id = raw.get("plot_id")
        return cls(
            tenant_id=t_id,  # type: ignore[arg-type]
            farm_id=f_id,  # type: ignore[arg-type]
            plot_id=p_id,  # type: ignore[arg-type]
            geometry_hash=raw.get("geometry_hash"),  # type: ignore[arg-type]
            namespace=raw.get("namespace", "default"),  # type: ignore[arg-type]
        )

    def __str__(self) -> str:
        return self.stable_key()


def validate_strict_scope(
    *,
    tenant_id: Any,
    farm_id: Any,
    plot_id: Any,
    geometry_hash: Any,
    namespace: Any = "default",
) -> DomainScopeKey:
    """Validate and construct a strict DomainScopeKey rejecting placeholder identifiers."""
    return DomainScopeKey(
        tenant_id=tenant_id,
        farm_id=farm_id,
        plot_id=plot_id,
        geometry_hash=geometry_hash,
        namespace=namespace,
    )


def _parse_utc_iso_strict(raw: Any) -> Optional[datetime]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    txt = str(raw).strip()
    if not txt:
        return None
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _parse_generation_int(value: Any, *, source_name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"invalid_fencing_generation_bool:{source_name}")
    if isinstance(value, float):
        raise ValueError(f"invalid_fencing_generation_float:{source_name}")
    try:
        gen_int = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid_fencing_generation:{source_name}:{value!r}") from exc
    if gen_int < 0:
        raise ValueError(f"invalid_negative_fencing_generation:{source_name}:{gen_int}")
    return gen_int


@dataclass(frozen=True)
class LeaseClaimToken:
    """Canonical worker lease / claim token bound to a domain scope and fencing generation."""

    scope_hash: str = ""
    claim_token: str = ""
    fencing_generation: int = 0
    owner_token: str = ""
    scope_key: Optional[DomainScopeKey] = None
    cycle_id: Optional[str] = None
    job_id: Optional[str] = None
    acquired_at: Optional[str] = None
    heartbeat_at: Optional[str] = None
    expires_at: Optional[str] = None

    def __post_init__(self) -> None:
        gen_int = _parse_generation_int(self.fencing_generation, source_name="fencing_generation")

        resolved_scope_hash = str(self.scope_hash or "").strip()
        if self.scope_key is not None:
            if not isinstance(self.scope_key, DomainScopeKey):
                raise ValueError("scope_key must be a DomainScopeKey")
            expected_hash = self.scope_key.scope_hash
            if resolved_scope_hash and resolved_scope_hash != expected_hash:
                raise ValueError(
                    f"scope_hash_mismatch_with_scope_key:{resolved_scope_hash}!={expected_hash}"
                )
            resolved_scope_hash = expected_hash
        resolved_scope_hash = validate_strict_scope_identifier(
            resolved_scope_hash, field_name="scope_hash"
        )

        c_tok = str(self.claim_token or "").strip()
        o_tok = str(self.owner_token or "").strip()
        if not c_tok and o_tok:
            c_tok = o_tok
        if not o_tok and c_tok:
            o_tok = c_tok
        if not c_tok or c_tok.lower() in {"missing", "none", "null", "unknown"}:
            raise ValueError(f"invalid_or_missing_claim_token:{self.claim_token!r}")
        if o_tok.lower() in {"missing", "none", "null", "unknown"}:
            raise ValueError(f"invalid_owner_token:{self.owner_token!r}")

        object.__setattr__(self, "scope_hash", resolved_scope_hash)
        object.__setattr__(self, "claim_token", c_tok)
        object.__setattr__(self, "owner_token", o_tok)
        object.__setattr__(self, "fencing_generation", gen_int)

    def is_expired(self, now_utc: Optional[datetime] = None) -> bool:
        if self.expires_at is None:
            return False
        exp_dt = _parse_utc_iso_strict(self.expires_at)
        if exp_dt is None:
            return True
        now_dt = (
            now_utc.astimezone(timezone.utc)
            if isinstance(now_utc, datetime) and now_utc.tzinfo is not None
            else (
                now_utc.replace(tzinfo=timezone.utc)
                if isinstance(now_utc, datetime)
                else datetime.now(timezone.utc)
            )
        )
        return exp_dt <= now_dt

    def validate(
        self,
        *,
        expected_scope_hash: Optional[str] = None,
        expected_claim_token: Optional[str] = None,
        min_generation: Optional[int] = None,
        now_utc: Optional[datetime] = None,
        check_expiry: bool = True,
    ) -> int:
        if expected_scope_hash is not None and self.scope_hash != str(expected_scope_hash).strip():
            raise LeaseLostError(
                f"lease_scope_mismatch:expected={expected_scope_hash}:actual={self.scope_hash}"
            )
        if expected_claim_token is not None and self.claim_token != str(expected_claim_token).strip():
            raise LeaseLostError(
                f"lease_claim_token_mismatch:scope_hash={self.scope_hash[:12]}"
            )
        if min_generation is not None:
            min_gen_int = _parse_generation_int(min_generation, source_name="min_generation")
            if self.fencing_generation < min_gen_int:
                raise LeaseLostError(
                    f"stale_fencing_generation:scope_hash={self.scope_hash[:12]}:"
                    f"generation={self.fencing_generation}<min_generation={min_gen_int}"
                )
        if check_expiry and self.is_expired(now_utc=now_utc):
            raise LeaseLostError(
                f"lease_claim_expired:scope_hash={self.scope_hash[:12]}:"
                f"gen={self.fencing_generation}:expires_at={self.expires_at}"
            )
        return self.fencing_generation

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "scope_hash": self.scope_hash,
            "claim_token": self.claim_token,
            "owner_token": self.owner_token,
            "fencing_generation": self.fencing_generation,
            "cycle_id": self.cycle_id,
            "job_id": self.job_id,
            "acquired_at": self.acquired_at,
            "heartbeat_at": self.heartbeat_at,
            "expires_at": self.expires_at,
        }
        if self.scope_key is not None:
            payload["scope_key"] = self.scope_key.to_dict()
        return payload

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "LeaseClaimToken":
        if not isinstance(raw, Mapping):
            raise ValueError("LeaseClaimToken mapping is required")
        raw_sk = raw.get("scope_key")
        sk = (
            raw_sk
            if isinstance(raw_sk, DomainScopeKey)
            else (DomainScopeKey.from_mapping(raw_sk) if isinstance(raw_sk, Mapping) else None)
        )
        gen = raw.get("fencing_generation")
        if gen is None:
            gen = raw.get("lease_generation")
        if gen is None:
            gen = raw.get("generation")
        if gen is None:
            raise ValueError("fencing_generation is required in LeaseClaimToken mapping")
        return cls(
            scope_hash=str(raw.get("scope_hash") or ""),
            claim_token=str(raw.get("claim_token") or raw.get("lease_token") or raw.get("owner_token") or ""),
            fencing_generation=gen,  # type: ignore[arg-type]
            owner_token=str(raw.get("owner_token") or raw.get("claim_token") or raw.get("lease_token") or ""),
            scope_key=sk,
            cycle_id=raw.get("cycle_id"),
            job_id=raw.get("job_id"),
            acquired_at=raw.get("acquired_at"),
            heartbeat_at=raw.get("heartbeat_at"),
            expires_at=raw.get("expires_at"),
        )


def resolve_and_validate_fencing_generation(
    fencing_guard: Optional[Union[Callable[[], Any], LeaseClaimToken]] = None,
    fencing_generation: Optional[int] = None,
    require_generation: bool = False,
    expected_scope_hash: Optional[str] = None,
) -> Optional[int]:
    """Resolve and cross-validate fencing generation from guard callable and explicit generation."""
    expected_scope_norm = (
        str(expected_scope_hash).strip() if expected_scope_hash is not None else None
    )

    def _validate_lease_token(token: LeaseClaimToken) -> int:
        gen = token.validate(expected_scope_hash=expected_scope_hash)
        if expected_scope_norm is not None and token.scope_hash != expected_scope_norm:
            raise LeaseLostError(
                f"lease_scope_mismatch:expected={expected_scope_hash}:actual={token.scope_hash}"
            )
        return gen

    def _check_optional_scope_attr(obj: Any) -> None:
        if expected_scope_norm is None or obj is None:
            return
        if isinstance(obj, LeaseClaimToken):
            _validate_lease_token(obj)
            return
        obj_scope = getattr(obj, "scope_hash", None)
        if isinstance(obj_scope, str) and obj_scope.strip() != expected_scope_norm:
            raise LeaseLostError(
                f"lease_scope_mismatch:expected={expected_scope_hash}:actual={obj_scope}"
            )

    guard_gen: Optional[int] = None
    if fencing_guard is not None:
        if isinstance(fencing_guard, LeaseClaimToken):
            guard_gen = _validate_lease_token(fencing_guard)
        elif callable(fencing_guard):
            guard_ret = fencing_guard()
            if guard_ret is False:
                raise LeaseLostError("fencing_guard_rejected")
            if isinstance(guard_ret, LeaseClaimToken):
                guard_gen = _validate_lease_token(guard_ret)
            elif isinstance(guard_ret, Mapping) and "fencing_generation" in guard_ret:
                if expected_scope_norm is not None and "scope_hash" in guard_ret:
                    ret_scope = str(guard_ret.get("scope_hash") or "").strip()
                    if ret_scope != expected_scope_norm:
                        raise LeaseLostError(
                            f"lease_scope_mismatch:expected={expected_scope_hash}:actual={ret_scope}"
                        )
                guard_gen = _parse_generation_int(
                    guard_ret["fencing_generation"], source_name="fencing_guard_mapping"
                )
            elif isinstance(guard_ret, int) and not isinstance(guard_ret, bool):
                guard_gen = _parse_generation_int(guard_ret, source_name="fencing_guard")
            elif guard_ret is not None and not isinstance(guard_ret, bool):
                ret_attr = getattr(guard_ret, "fencing_generation", None)
                if isinstance(ret_attr, int) and not isinstance(ret_attr, bool):
                    _check_optional_scope_attr(guard_ret)
                    guard_gen = _parse_generation_int(ret_attr, source_name="fencing_guard_obj")

            if expected_scope_norm is not None and not isinstance(guard_ret, LeaseClaimToken):
                _check_optional_scope_attr(fencing_guard)
                _check_optional_scope_attr(getattr(fencing_guard, "__self__", None))

            if guard_gen is None:
                attr_gen = getattr(fencing_guard, "fencing_generation", None)
                if isinstance(attr_gen, int) and not isinstance(attr_gen, bool):
                    guard_gen = _parse_generation_int(attr_gen, source_name="fencing_guard_attr")
                else:
                    bound_self = getattr(fencing_guard, "__self__", None)
                    if bound_self is not None:
                        self_gen = getattr(bound_self, "fencing_generation", None)
                        if isinstance(self_gen, int) and not isinstance(self_gen, bool):
                            guard_gen = _parse_generation_int(
                                self_gen, source_name="fencing_guard_self"
                            )
        else:
            raise TypeError("fencing_guard must be callable or LeaseClaimToken")

    explicit_gen: Optional[int] = (
        _parse_generation_int(fencing_generation, source_name="fencing_generation")
        if fencing_generation is not None
        else None
    )

    if guard_gen is not None and explicit_gen is not None and guard_gen != explicit_gen:
        raise LeaseLostError(
            f"fencing_generation_mismatch:guard={guard_gen}:explicit={explicit_gen}"
        )

    effective_gen = explicit_gen if explicit_gen is not None else guard_gen
    if require_generation and effective_gen is None:
        raise LeaseLostError("fencing_generation_required")
    return effective_gen


def _coerce_namespace(
    namespace: Union[PlotNamespace, Mapping[str, Any], str],
    tenant_id: str = "",
    farm_id: str = "",
    *,
    strict: bool = False,
) -> PlotNamespace:
    if isinstance(namespace, PlotNamespace):
        if not namespace.is_valid():
            raise ValueError(f"Complete PlotNamespace is required: {namespace}")
        if strict and not namespace.is_strictly_valid():
            raise ValueError(f"Strict non-placeholder PlotNamespace is required: {namespace}")
        return namespace
    if isinstance(namespace, Mapping):
        candidate = PlotNamespace(
            tenant_id=str(namespace.get("tenant_id") or tenant_id or "").strip(),
            farm_id=str(namespace.get("farm_id") or farm_id or "").strip(),
            plot_id=str(namespace.get("plot_id") or "").strip(),
        )
        if not candidate.is_valid():
            raise ValueError(f"Complete PlotNamespace is required: {candidate}")
        if strict and not candidate.is_strictly_valid():
            raise ValueError(f"Strict non-placeholder PlotNamespace is required: {candidate}")
        return candidate
    p_id = str(namespace).strip() if namespace else ""
    t_id = tenant_id.strip()
    f_id = farm_id.strip()
    if not p_id or not t_id or not f_id:
        raise ValueError("Complete PlotNamespace with non-empty tenant_id, farm_id, and plot_id is required")
    candidate = PlotNamespace(tenant_id=t_id, farm_id=f_id, plot_id=p_id)
    if strict and not candidate.is_strictly_valid():
        raise ValueError(f"Strict non-placeholder PlotNamespace is required: {candidate}")
    return candidate


def namespace_payload(namespace: PlotNamespace) -> dict[str, str]:
    """Return the canonical JSON-safe durable namespace representation."""
    value = _coerce_namespace(namespace)
    return {
        "tenant_id": value.tenant_id.strip(),
        "farm_id": value.farm_id.strip(),
        "plot_id": value.plot_id.strip(),
    }

