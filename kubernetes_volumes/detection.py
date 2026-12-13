"""Problem detection: turns raw API objects into PVCInfo/PVInfo/... and
applies the rules for what counts as unhealthy. No API calls happen here."""
from __future__ import annotations

import re
from collections.abc import Iterable

from kubernetes.client import (
    CoreV1Event,
    V1PersistentVolume,
    V1PersistentVolumeClaim,
    V1Pod,
    V1StorageClass,
    V1Volume,
)

from .models import (
    ClusterContext,
    NamespaceData,
    NamespaceVolumeReport,
    PodVolumeProblem,
    PVCCondition,
    PVCInfo,
    PVCPhase,
    PVInfo,
    PVPhase,
    StorageClassInfo,
    VolumeEvent,
)

# Warning-type event reasons that indicate an actual volume problem, as opposed
# to routine/informational Warning events unrelated to storage.
PROBLEM_EVENT_REASONS = frozenset({
    "FailedMount",
    "FailedAttachVolume",
    "FailedDetachVolume",
    "FailedUnmount",
    "FailedUnMount",
    "ProvisioningFailed",
    "VolumeFailedDelete",
    "FileSystemResizeFailed",
    "VolumeResizeFailed",
    "FailedBinding",
})

# Kinds whose events are reported per namespace. Events on PersistentVolumes
# (e.g. VolumeFailedDelete) are cluster-scoped and attached to the PV instead.
_NAMESPACED_EVENT_KINDS = ("Pod", "PersistentVolumeClaim")

# Pods in these phases no longer mount anything, so a dangling ConfigMap/Secret
# reference in a finished Job's Pod isn't a problem anymore.
_INACTIVE_POD_PHASES = frozenset({"Succeeded", "Failed"})

_RESIZE_ERROR_CONDITIONS = frozenset({"ControllerResizeError", "NodeResizeError"})

# Kubernetes resource quantity: signed decimal number followed by a binary SI
# suffix (Ki..Ei), a decimal SI suffix (n, u, m, k, M..E) or a decimal exponent
# (e3, E-2). "1E" is exa, "1E3" is an exponent — the exponent branch needs digits.
_QUANTITY_RE = re.compile(
    r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))(?:([eE][+-]?\d+)|(Ki|Mi|Gi|Ti|Pi|Ei|n|u|m|k|M|G|T|P|E))?$",
)
_QUANTITY_SUFFIXES = {
    "n": 1e-9, "u": 1e-6, "m": 1e-3,
    "k": 1000, "M": 1000**2, "G": 1000**3, "T": 1000**4, "P": 1000**5, "E": 1000**6,
    "Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4, "Pi": 1024**5, "Ei": 1024**6,
}


def parse_quantity(value: str) -> float | None:
    """Parse a Kubernetes resource quantity (e.g. "10Gi", "500M", "1e9") into
    a number of base units. Returns None if the format isn't recognized rather
    than raising, since this only feeds best-effort problem detection."""
    match = _QUANTITY_RE.match(value.strip())
    if not match:
        return None
    number, exponent, suffix = match.groups()
    if exponent:
        return float(number) * 10 ** int(exponent[1:])
    return float(number) * _QUANTITY_SUFFIXES.get(suffix or "", 1)


def _parse_phase[PhaseT: (PVCPhase, PVPhase)](phase_cls: type[PhaseT], raw: str | None) -> PhaseT:
    """Coerce an API status.phase string into its enum, falling back to
    UNKNOWN for an empty or (e.g. future-Kubernetes-version) unrecognized
    value rather than raising — phase feeds only best-effort problem detection."""
    try:
        return phase_cls(raw) if raw else phase_cls.UNKNOWN
    except ValueError:
        return phase_cls.UNKNOWN


# ---------------------------------------------------------------------------
# StorageClasses
# ---------------------------------------------------------------------------

def map_storage_classes(storage_classes: Iterable[V1StorageClass]) -> dict[str, StorageClassInfo]:
    result: dict[str, StorageClassInfo] = {}
    for sc in storage_classes:
        if not (sc.metadata and sc.metadata.name):
            continue
        annotations = sc.metadata.annotations or {}
        result[sc.metadata.name] = StorageClassInfo(
            allow_volume_expansion=bool(sc.allow_volume_expansion),
            volume_binding_mode=sc.volume_binding_mode or "Immediate",
            is_default=annotations.get("storageclass.kubernetes.io/is-default-class") == "true",
            created=sc.metadata.creation_timestamp,
        )
    return result


def default_storage_class(storage_classes: dict[str, StorageClassInfo]) -> str | None:
    """Name of the cluster's default StorageClass. With several defaults,
    Kubernetes picks the most recently created one."""
    defaults = [(name, sc) for name, sc in storage_classes.items() if sc.is_default]
    if not defaults:
        return None
    return max(defaults, key=lambda item: (item[1].created is not None, item[1].created or 0, item[0]))[0]


# ---------------------------------------------------------------------------
# PersistentVolumes
# ---------------------------------------------------------------------------

def map_pv(pv: V1PersistentVolume) -> PVInfo:
    """Translate a raw V1PersistentVolume into a PVInfo. No problem detection —
    only mapping of API fields, so a change to the API shape only touches this."""
    assert pv.metadata and pv.metadata.name
    spec = pv.spec
    status = pv.status
    claim_ref = spec.claim_ref if spec else None
    return PVInfo(
        name=pv.metadata.name,
        phase=_parse_phase(PVPhase, status.phase if status else None),
        capacity=(spec.capacity or {}).get("storage") if spec else None,
        access_modes=list(spec.access_modes or []) if spec else [],
        reclaim_policy=spec.persistent_volume_reclaim_policy if spec else None,
        storage_class=spec.storage_class_name if spec else None,
        claim_namespace=claim_ref.namespace if claim_ref else None,
        claim_name=claim_ref.name if claim_ref else None,
    )


def detect_pv_problems(info: PVInfo, *, status_message: str | None) -> list[str]:
    """Business rules for when a PersistentVolume looks unhealthy."""
    problems: list[str] = []
    if info.phase == PVPhase.RELEASED:
        if info.reclaim_policy == "Retain":
            problems.append(
                "Released — claim deleted, data retained; needs manual cleanup or reuse",
            )
        else:
            problems.append(
                f"Released and stuck — expected automatic reclaim ({info.reclaim_policy or 'unknown policy'})",
            )
    elif info.phase == PVPhase.FAILED:
        problems.append(f"Failed — {status_message or 'no message provided'}")
    return problems


def build_pv_info(pv: V1PersistentVolume) -> PVInfo:
    info = map_pv(pv)
    info.problems = detect_pv_problems(info, status_message=pv.status.message if pv.status else None)
    return info


def attach_pv_events(pv_by_name: dict[str, PVInfo], events: Iterable[CoreV1Event]) -> None:
    """Add volume-related Warning events on PersistentVolumes (e.g.
    VolumeFailedDelete) to the matching PV's problems. These events live in
    whatever namespace the controller picked (usually "default"), not in the
    claim's namespace, so they can't be reported per namespace."""
    for e in events:
        involved = e.involved_object
        if involved.kind != "PersistentVolume" or e.reason not in PROBLEM_EVENT_REASONS:
            continue
        pv = pv_by_name.get(involved.name or "")
        if pv is not None:
            message = f" — {e.message}" if e.message else ""
            pv.problems.append(f"Event {e.reason} (x{event_count(e)}){message}")


# ---------------------------------------------------------------------------
# PersistentVolumeClaims
# ---------------------------------------------------------------------------

def map_pvc(pvc: V1PersistentVolumeClaim) -> PVCInfo:
    """Translate a raw V1PersistentVolumeClaim into a PVCInfo. No problem
    detection — only mapping of API fields, so a change to the API shape
    only touches this."""
    assert pvc.metadata and pvc.metadata.name and pvc.metadata.namespace
    spec = pvc.spec
    status = pvc.status
    requested = None
    if spec and spec.resources and spec.resources.requests:
        requested = spec.resources.requests.get("storage")
    spec_modes = list(spec.access_modes or []) if spec else []
    return PVCInfo(
        name=pvc.metadata.name,
        namespace=pvc.metadata.namespace,
        phase=_parse_phase(PVCPhase, status.phase if status else None),
        volume_name=spec.volume_name if spec else None,
        storage_class=spec.storage_class_name if spec else None,
        requested_capacity=requested,
        actual_capacity=(status.capacity or {}).get("storage") if status else None,
        access_modes=list((status.access_modes if status else None) or spec_modes),
        is_terminating=pvc.metadata.deletion_timestamp is not None,
        requested_access_modes=spec_modes,
        resize_status=(status.allocated_resource_statuses or {}).get("storage") if status else None,
        conditions=[
            PVCCondition(type=c.type, status=c.status, message=c.message)
            for c in ((status.conditions if status else None) or [])
        ],
    )


def _effective_storage_class(info: PVCInfo, cluster: ClusterContext) -> StorageClassInfo | None:
    if info.storage_class == "" or cluster.storage_classes is None:
        # "" explicitly opts out of dynamic provisioning — no default applies.
        return None
    name = info.storage_class or default_storage_class(cluster.storage_classes)
    return cluster.storage_classes.get(name) if name else None


def _detect_pending(
    info: PVCInfo, sc_info: StorageClassInfo | None, *, cluster: ClusterContext,
    claimed_pvc_names: set[str] | None,
) -> tuple[str | None, str | None]:
    """(problem, note) for a Pending PVC."""
    sc_known = cluster.storage_classes is not None
    if info.storage_class == "":
        return ("Pending — storageClassName is \"\" (no dynamic provisioning) "
                "and no matching pre-provisioned PersistentVolume found"), None
    if sc_known and info.storage_class and sc_info is None:
        return f"Pending — StorageClass '{info.storage_class}' does not exist in the cluster", None
    if sc_known and not info.storage_class and sc_info is None:
        return "Pending — no storageClassName set and the cluster has no default StorageClass", None
    if (
        sc_info and sc_info.volume_binding_mode == "WaitForFirstConsumer"
        and claimed_pvc_names is not None and info.name not in claimed_pvc_names
    ):
        return None, ("Pending — waiting for first consumer (StorageClass uses WaitForFirstConsumer, "
                      "no Pod references this PVC yet)")
    if not sc_known:
        return ("Pending — no matching PersistentVolume bound yet (StorageClasses not visible, "
                "so a normal WaitForFirstConsumer wait can't be ruled out)"), None
    return "Pending — no matching PersistentVolume bound yet", None


def _detect_resize(info: PVCInfo, sc_info: StorageClassInfo | None) -> tuple[str | None, str | None]:
    """(problem, note) for volume expansion, based on the resize status the
    resizer reports and, if there is none, on requested vs. actual size."""
    condition_types = {c.type for c in info.conditions if c.status == "True"}
    status = info.resize_status or ""

    error_messages = [
        c.message or c.type for c in info.conditions
        if c.type in _RESIZE_ERROR_CONDITIONS and c.status == "True"
    ]
    if status.endswith(("Failed", "Infeasible")) or error_messages:
        detail = "; ".join(error_messages) or status
        return f"Resize failed ({status or 'error condition'}): {detail}", None

    if "FileSystemResizePending" in condition_types or status == "NodeResizePending":
        return None, "Resize pending — file system expansion finishes when a Pod (re)mounts the volume"

    if not (info.requested_capacity and info.actual_capacity):
        return None, None
    req_bytes = parse_quantity(info.requested_capacity)
    act_bytes = parse_quantity(info.actual_capacity)
    if req_bytes is None or act_bytes is None or req_bytes <= act_bytes:
        return None, None

    sizes = f"requested {info.requested_capacity}, current capacity {info.actual_capacity}"
    if status or "Resizing" in condition_types:
        return None, f"Resize in progress ({status or 'Resizing'}): {sizes}"
    if sc_info is not None and not sc_info.allow_volume_expansion:
        return (f"Resize requested ({info.requested_capacity}) but StorageClass "
                f"'{info.storage_class or '(default)'}' does not allow volume expansion"), None
    return (f"Resize requested but no resizer is acting on it ({sizes}) — "
            "the provisioner may not support expansion"), None


def detect_pvc_problems(
    info: PVCInfo, *, cluster: ClusterContext, claimed_pvc_names: set[str] | None,
) -> tuple[list[str], list[str]]:
    """Business rules for when a PersistentVolumeClaim looks unhealthy.
    ``claimed_pvc_names`` is the set of PVC names some Pod in the namespace
    references, or None if Pods weren't visible — which must NOT be treated
    the same as "confirmed no Pod claims this PVC yet". Returns (problems, notes)."""
    problems: list[str] = []
    notes: list[str] = []

    if info.is_terminating:
        problems.append("Terminating — stuck (still referenced by a Pod, or a finalizer is blocking deletion)")

    sc_info = _effective_storage_class(info, cluster)

    if info.phase == PVCPhase.PENDING:
        problem, note = _detect_pending(info, sc_info, cluster=cluster, claimed_pvc_names=claimed_pvc_names)
        problems.extend([problem] if problem else [])
        notes.extend([note] if note else [])
    elif info.phase == PVCPhase.LOST:
        problems.append("Lost — the bound PersistentVolume no longer exists")
    elif info.phase == PVCPhase.BOUND and info.volume_name and cluster.pv_by_name is not None:
        pv = cluster.pv_by_name.get(info.volume_name)
        if pv is None:
            problems.append(f"Bound to PersistentVolume '{info.volume_name}' which no longer exists")
        else:
            requested_modes = set(info.requested_access_modes)
            actual_modes = set(pv.access_modes)
            if requested_modes and not requested_modes.issubset(actual_modes):
                problems.append(
                    f"AccessMode mismatch: PVC requests {sorted(requested_modes)}, "
                    f"PV '{info.volume_name}' provides {sorted(actual_modes)}",
                )

    problem, note = _detect_resize(info, sc_info)
    problems.extend([problem] if problem else [])
    notes.extend([note] if note else [])

    return problems, notes


def build_pvc_info(
    pvc: V1PersistentVolumeClaim, *, cluster: ClusterContext, claimed_pvc_names: set[str] | None,
) -> PVCInfo:
    info = map_pvc(pvc)
    info.problems, info.notes = detect_pvc_problems(info, cluster=cluster, claimed_pvc_names=claimed_pvc_names)
    return info


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

def event_count(e: CoreV1Event) -> int:
    """Occurrences of an event. Events written through events.k8s.io/v1 keep
    the count in ``series.count``; the deprecated top-level ``count`` may be
    unset for them."""
    series_count = e.series.count if e.series else None
    return max(e.count or 0, series_count or 0, 1)


def volume_events(namespace: str, events: Iterable[CoreV1Event]) -> list[VolumeEvent]:
    """Warning events on Pods/PVCs whose reason indicates a volume problem
    (FailedMount, FailedAttachVolume, ProvisioningFailed, ...)."""
    result: list[VolumeEvent] = []
    for e in events:
        involved = e.involved_object
        if involved.kind not in _NAMESPACED_EVENT_KINDS or e.reason not in PROBLEM_EVENT_REASONS:
            continue
        result.append(VolumeEvent(
            namespace=namespace,
            involved_kind=involved.kind or "?",
            involved_name=involved.name or "?",
            reason=e.reason,
            message=e.message or "",
            count=event_count(e),
        ))
    return result


# ---------------------------------------------------------------------------
# Pod volume references
# ---------------------------------------------------------------------------

def claimed_pvc_names(pods: Iterable[V1Pod]) -> set[str]:
    """Names of PVCs referenced by at least one Pod's volumes, including the
    PVCs generated for generic ephemeral volumes (``<pod>-<volume>``)."""
    names: set[str] = set()
    for pod in pods:
        pod_name = pod.metadata.name if pod.metadata else None
        for vol in (pod.spec.volumes if pod.spec else None) or []:
            if vol.persistent_volume_claim and vol.persistent_volume_claim.claim_name:
                names.add(vol.persistent_volume_claim.claim_name)
            if vol.ephemeral and pod_name:
                names.add(f"{pod_name}-{vol.name}")
    return names


def _volume_refs(vol: V1Volume) -> list[tuple[str, str, bool]]:
    """(kind, name, optional) of every ConfigMap/Secret/PVC a volume needs,
    including the sources of a projected volume."""
    refs: list[tuple[str, str, bool]] = []
    if vol.config_map:
        refs.append(("ConfigMap", vol.config_map.name or "", bool(vol.config_map.optional)))
    if vol.secret:
        refs.append(("Secret", vol.secret.secret_name or "", bool(vol.secret.optional)))
    if vol.persistent_volume_claim:
        refs.append(("PersistentVolumeClaim", vol.persistent_volume_claim.claim_name, False))
    for source in (vol.projected.sources if vol.projected else None) or []:
        if source.config_map:
            refs.append(("ConfigMap", source.config_map.name or "", bool(source.config_map.optional)))
        if source.secret:
            refs.append(("Secret", source.secret.name or "", bool(source.secret.optional)))
    return refs


def find_pod_volume_problems(
    namespace: str, pods: Iterable[V1Pod], *,
    configmap_names: set[str] | None, secret_names: set[str] | None, pvc_names: set[str] | None,
) -> list[PodVolumeProblem]:
    """Running Pods referencing a ConfigMap/Secret/PVC volume source that doesn't
    exist in the namespace — a common cause of stuck ContainerCreating pods.
    A ``None`` name set means that kind couldn't be listed; its references
    are not checked rather than all reported as missing."""
    existing = {"ConfigMap": configmap_names, "Secret": secret_names, "PersistentVolumeClaim": pvc_names}
    problems: list[PodVolumeProblem] = []
    for pod in pods:
        if pod.metadata is None or pod.metadata.name is None:
            continue
        if pod.status and pod.status.phase in _INACTIVE_POD_PHASES:
            continue
        for vol in (pod.spec.volumes if pod.spec else None) or []:
            for kind, name, optional in _volume_refs(vol):
                names = existing[kind]
                if optional or names is None or name in names:
                    continue
                problems.append(PodVolumeProblem(
                    namespace=namespace, pod=pod.metadata.name, volume_name=vol.name,
                    ref_kind=kind, ref_name=name or "?", detail=f"referenced {kind} not found",
                ))
    return problems


# ---------------------------------------------------------------------------
# Namespace report
# ---------------------------------------------------------------------------

def build_namespace_report(data: NamespaceData, *, cluster: ClusterContext) -> NamespaceVolumeReport:
    report = NamespaceVolumeReport(namespace=data.namespace, fetch_errors=list(data.fetch_errors))

    # Pod visibility feeds two checks: which PVCs already have a consumer (used
    # to tell a normal WaitForFirstConsumer wait apart from a real Pending
    # problem) and dangling ConfigMap/Secret/PVC references. Without it (RBAC
    # or --no-pod-checks), Pending PVCs on such StorageClasses are reported as
    # problems rather than silently possibly-fine.
    claimed = claimed_pvc_names(data.pods) if data.pods is not None else None

    if data.pvcs is not None:
        report.pvcs = [
            build_pvc_info(pvc, cluster=cluster, claimed_pvc_names=claimed)
            for pvc in data.pvcs
            if pvc.metadata and pvc.metadata.name and pvc.metadata.namespace
        ]
        report.pvcs.sort(key=lambda p: p.name)

    if data.events is not None:
        report.events = volume_events(data.namespace, data.events)

    if data.pods is not None:
        report.pod_volume_problems = find_pod_volume_problems(
            data.namespace, data.pods,
            configmap_names=data.configmap_names,
            secret_names=data.secret_names,
            pvc_names={p.name for p in report.pvcs} if data.pvcs is not None else None,
        )

    return report
