"""Volume data collection and problem detection for Kubernetes/OpenShift.

Covers the core object types involved in storage problems: PersistentVolumeClaims,
PersistentVolumes, StorageClasses, volume-related Warning Events, and Pod volume
references (ConfigMap/Secret/PVC) that point at objects which don't exist.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TypeVar, cast

import urllib3
from kubernetes import client
from kubernetes.client import (
    CoreV1EventList,
    V1ConfigMapList,
    V1PersistentVolume,
    V1PersistentVolumeClaim,
    V1PersistentVolumeClaimList,
    V1PersistentVolumeList,
    V1Pod,
    V1PodList,
    V1SecretList,
    V1StorageClassList,
)
from kubernetes.client.rest import ApiException

from kubectl import _REQUEST_TIMEOUT, _error_reason

logger = logging.getLogger(__name__)

# Warning-type event reasons that indicate an actual volume problem, as opposed
# to routine/informational Warning events unrelated to storage.
_PROBLEM_EVENT_REASONS = {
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
}

_QUANTITY_RE = re.compile(r"^(-?\d+(?:\.\d+)?)([EPTGMK]i?)?$")
_QUANTITY_SUFFIXES = {
    "": 1,
    "K": 1000, "M": 1000**2, "G": 1000**3, "T": 1000**4, "P": 1000**5, "E": 1000**6,
    "Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4, "Pi": 1024**5, "Ei": 1024**6,
}


def _parse_quantity(value: str) -> float | None:
    """Parse a Kubernetes resource quantity (e.g. "10Gi", "500M") into bytes.
    Returns None if the format isn't recognized rather than raising, since
    this only feeds best-effort problem detection."""
    match = _QUANTITY_RE.match(value.strip())
    if not match:
        return None
    number, suffix = match.groups()
    multiplier = _QUANTITY_SUFFIXES.get(suffix or "")
    if multiplier is None:
        return None
    return float(number) * multiplier


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

class PVCPhase(StrEnum):
    """PersistentVolumeClaim status.phase values."""
    PENDING = "Pending"
    BOUND = "Bound"
    LOST = "Lost"
    UNKNOWN = "Unknown"


class PVPhase(StrEnum):
    """PersistentVolume status.phase values."""
    PENDING = "Pending"
    AVAILABLE = "Available"
    BOUND = "Bound"
    RELEASED = "Released"
    FAILED = "Failed"
    UNKNOWN = "Unknown"


_PhaseT = TypeVar("_PhaseT", PVCPhase, PVPhase)


def _parse_phase(phase_cls: type[_PhaseT], raw: str | None) -> _PhaseT:
    """Coerce an API status.phase string into its enum, falling back to
    UNKNOWN for an empty or (e.g. future-Kubernetes-version) unrecognized
    value rather than raising — phase feeds only best-effort problem detection."""
    try:
        return phase_cls(raw) if raw else phase_cls.UNKNOWN
    except ValueError:
        return phase_cls.UNKNOWN


@dataclass
class StorageClassInfo:
    allow_volume_expansion: bool
    volume_binding_mode: str  # "Immediate" or "WaitForFirstConsumer"
    is_default: bool


@dataclass
class PVCInfo:
    name: str
    namespace: str
    phase: PVCPhase
    volume_name: str | None
    storage_class: str | None
    requested_capacity: str | None
    actual_capacity: str | None
    access_modes: list[str]
    is_terminating: bool
    problems: list[str] = field(default_factory=list)
    # Informational, not counted as problems — e.g. a Pending PVC on a
    # WaitForFirstConsumer StorageClass with no Pod using it yet is expected.
    notes: list[str] = field(default_factory=list)

    @property
    def display_phase(self) -> str:
        return "Terminating" if self.is_terminating else self.phase

    @property
    def status_cell(self) -> str:
        if self.problems:
            return "; ".join(self.problems)
        if self.notes:
            return "(info) " + "; ".join(self.notes)
        return "OK"


@dataclass
class PVInfo:
    name: str
    phase: PVPhase
    capacity: str | None
    access_modes: list[str]
    reclaim_policy: str | None
    storage_class: str | None
    claim_namespace: str | None
    claim_name: str | None
    problems: list[str] = field(default_factory=list)


@dataclass
class VolumeEvent:
    namespace: str
    involved_kind: str
    involved_name: str
    reason: str
    message: str
    count: int


@dataclass
class PodVolumeProblem:
    namespace: str
    pod: str
    volume_name: str
    ref_kind: str  # "ConfigMap", "Secret", "PersistentVolumeClaim"
    ref_name: str
    detail: str


@dataclass
class NamespaceVolumeReport:
    namespace: str
    pvcs: list[PVCInfo] = field(default_factory=list)
    events: list[VolumeEvent] = field(default_factory=list)
    pod_volume_problems: list[PodVolumeProblem] = field(default_factory=list)
    fetch_errors: list[str] = field(default_factory=list)


@dataclass
class ClusterContext:
    """Cluster-scoped lookups needed to interpret namespaced PVCs: which
    PersistentVolume a claim is bound to, and the StorageClass it uses."""
    pv_by_name: dict[str, PVInfo]
    storage_classes: dict[str, StorageClassInfo]


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------

def get_storage_classes() -> dict[str, StorageClassInfo]:
    storage_v1 = client.StorageV1Api()
    sc_list = cast(
        V1StorageClassList, storage_v1.list_storage_class(_request_timeout=_REQUEST_TIMEOUT),
    )
    result: dict[str, StorageClassInfo] = {}
    for sc in (sc_list.items or []):
        if not (sc.metadata and sc.metadata.name):
            continue
        annotations = sc.metadata.annotations or {}
        result[sc.metadata.name] = StorageClassInfo(
            allow_volume_expansion=bool(sc.allow_volume_expansion),
            volume_binding_mode=sc.volume_binding_mode or "Immediate",
            is_default=annotations.get("storageclass.kubernetes.io/is-default-class") == "true",
        )
    return result


def get_persistent_volumes() -> list[PVInfo]:
    """List all PersistentVolumes (cluster-scoped) with basic problem detection."""
    v1 = client.CoreV1Api()
    pv_list = cast(
        V1PersistentVolumeList, v1.list_persistent_volume(_request_timeout=_REQUEST_TIMEOUT),
    )
    return [_build_pv_info(pv) for pv in (pv_list.items or []) if pv.metadata and pv.metadata.name]


def _map_pv(pv: V1PersistentVolume) -> PVInfo:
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


def _detect_pv_problems(info: PVInfo, *, status_message: str | None) -> list[str]:
    """Business rules for when a PersistentVolume looks unhealthy — independent
    of how a PVInfo was obtained."""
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


def _build_pv_info(pv: V1PersistentVolume) -> PVInfo:
    info = _map_pv(pv)
    info.problems = _detect_pv_problems(info, status_message=pv.status.message if pv.status else None)
    return info


def get_persistent_volume_claims(
    namespace: str, *, cluster: ClusterContext, claimed_pvc_names: set[str] | None,
) -> list[PVCInfo]:
    """``claimed_pvc_names`` is the set of PVC names some Pod in the namespace
    references, or None if Pod visibility wasn't available (e.g. --no-pod-checks) —
    which must NOT be treated the same as "confirmed no Pod claims this PVC yet"."""
    v1 = client.CoreV1Api()
    pvc_list = cast(
        V1PersistentVolumeClaimList,
        v1.list_namespaced_persistent_volume_claim(namespace, _request_timeout=_REQUEST_TIMEOUT),
    )
    return [
        _build_pvc_info(pvc, cluster=cluster, claimed_pvc_names=claimed_pvc_names)
        for pvc in (pvc_list.items or [])
        if pvc.metadata and pvc.metadata.name and pvc.metadata.namespace
    ]


def _map_pvc(pvc: V1PersistentVolumeClaim) -> PVCInfo:
    """Translate a raw V1PersistentVolumeClaim into a PVCInfo. No problem
    detection — only mapping of API fields, so a change to the API shape
    only touches this."""
    assert pvc.metadata and pvc.metadata.name and pvc.metadata.namespace
    spec = pvc.spec
    status = pvc.status
    requested = None
    if spec and spec.resources and spec.resources.requests:
        requested = spec.resources.requests.get("storage")
    return PVCInfo(
        name=pvc.metadata.name,
        namespace=pvc.metadata.namespace,
        phase=_parse_phase(PVCPhase, status.phase if status else None),
        volume_name=spec.volume_name if spec else None,
        storage_class=spec.storage_class_name if spec else None,
        requested_capacity=requested,
        actual_capacity=(status.capacity or {}).get("storage") if status else None,
        access_modes=list((status.access_modes if status else None) or (spec.access_modes if spec else None) or []),
        is_terminating=pvc.metadata.deletion_timestamp is not None,
    )


def _detect_pvc_problems(
    info: PVCInfo, *, requested_access_modes: set[str], cluster: ClusterContext,
    claimed_pvc_names: set[str] | None,
) -> tuple[list[str], list[str]]:
    """Business rules for when a PersistentVolumeClaim looks unhealthy —
    independent of how a PVCInfo was obtained. Returns (problems, notes)."""
    problems: list[str] = []
    notes: list[str] = []

    if info.is_terminating:
        problems.append("Terminating — stuck (still referenced by a Pod, or a finalizer is blocking deletion)")

    # A PVC with no storageClassName falls back to the cluster's default StorageClass.
    effective_sc_name = info.storage_class or next(
        (name for name, sc in cluster.storage_classes.items() if sc.is_default), None,
    )
    sc_info = cluster.storage_classes.get(effective_sc_name) if effective_sc_name else None

    if info.phase == PVCPhase.PENDING:
        if info.storage_class and sc_info is None:
            problems.append(f"Pending — StorageClass '{info.storage_class}' does not exist in the cluster")
        elif (
            sc_info and sc_info.volume_binding_mode == "WaitForFirstConsumer"
            and claimed_pvc_names is not None and info.name not in claimed_pvc_names
        ):
            notes.append(
                "Pending — waiting for first consumer (StorageClass uses WaitForFirstConsumer, "
                "no Pod references this PVC yet)",
            )
        else:
            problems.append("Pending — no matching PersistentVolume bound yet")
    elif info.phase == PVCPhase.LOST:
        problems.append("Lost — the bound PersistentVolume no longer exists")
    elif info.phase == PVCPhase.BOUND and info.volume_name:
        pv = cluster.pv_by_name.get(info.volume_name)
        if pv is None:
            problems.append(f"Bound to PersistentVolume '{info.volume_name}' which no longer exists")
        else:
            actual_modes = set(pv.access_modes)
            if requested_access_modes and not requested_access_modes.issubset(actual_modes):
                problems.append(
                    f"AccessMode mismatch: PVC requests {sorted(requested_access_modes)}, "
                    f"PV '{info.volume_name}' provides {sorted(actual_modes)}",
                )

    if info.requested_capacity and info.actual_capacity:
        req_bytes = _parse_quantity(info.requested_capacity)
        act_bytes = _parse_quantity(info.actual_capacity)
        if req_bytes is not None and act_bytes is not None and req_bytes > act_bytes:
            allow_expansion = sc_info.allow_volume_expansion if sc_info else False
            if allow_expansion:
                problems.append(
                    f"Resize in progress: requested {info.requested_capacity}, "
                    f"current capacity {info.actual_capacity}",
                )
            else:
                problems.append(
                    f"Resize requested ({info.requested_capacity}) but StorageClass "
                    f"'{info.storage_class or '(none)'}' does not allow volume expansion",
                )

    return problems, notes


def _build_pvc_info(
    pvc: V1PersistentVolumeClaim, *, cluster: ClusterContext, claimed_pvc_names: set[str] | None,
) -> PVCInfo:
    info = _map_pvc(pvc)
    requested_access_modes = set(pvc.spec.access_modes or []) if pvc.spec else set()
    info.problems, info.notes = _detect_pvc_problems(
        info, requested_access_modes=requested_access_modes,
        cluster=cluster, claimed_pvc_names=claimed_pvc_names,
    )
    return info


def get_volume_events(namespace: str) -> list[VolumeEvent]:
    """Warning events on Pods/PVCs in the namespace whose reason indicates a
    volume problem (FailedMount, FailedAttachVolume, ProvisioningFailed, ...)."""
    v1 = client.CoreV1Api()
    events = cast(
        CoreV1EventList,
        v1.list_namespaced_event(
            namespace, field_selector="type=Warning", _request_timeout=_REQUEST_TIMEOUT,
        ),
    )
    result = []
    for e in (events.items or []):
        involved = e.involved_object
        if involved is None or involved.kind not in ("Pod", "PersistentVolumeClaim"):
            continue
        if e.reason not in _PROBLEM_EVENT_REASONS:
            continue
        result.append(VolumeEvent(
            namespace=namespace,
            involved_kind=involved.kind,
            involved_name=involved.name or "?",
            reason=e.reason,
            message=e.message or "",
            count=e.count or 1,
        ))
    return result


def list_pods(namespace: str) -> list[V1Pod]:
    v1 = client.CoreV1Api()
    pod_list = cast(V1PodList, v1.list_namespaced_pod(namespace, _request_timeout=_REQUEST_TIMEOUT))
    return [p for p in (pod_list.items or []) if p.metadata and p.metadata.name]


def claimed_pvc_names(pods: list[V1Pod]) -> set[str]:
    """Names of PVCs referenced by at least one Pod's volumes in this namespace."""
    names: set[str] = set()
    for pod in pods:
        for vol in (pod.spec.volumes if pod.spec else None) or []:
            if vol.persistent_volume_claim and vol.persistent_volume_claim.claim_name:
                names.add(vol.persistent_volume_claim.claim_name)
    return names


def get_pod_volume_problems(namespace: str, *, pods: list[V1Pod], pvc_names: set[str]) -> list[PodVolumeProblem]:
    """Pods referencing a ConfigMap/Secret/PVC volume source that doesn't
    exist in the namespace — a common cause of stuck ContainerCreating pods."""
    if not pods:
        return []

    v1 = client.CoreV1Api()
    configmap_list = cast(
        V1ConfigMapList, v1.list_namespaced_config_map(namespace, _request_timeout=_REQUEST_TIMEOUT),
    )
    secret_list = cast(
        V1SecretList, v1.list_namespaced_secret(namespace, _request_timeout=_REQUEST_TIMEOUT),
    )
    configmap_names = {cm.metadata.name for cm in (configmap_list.items or []) if cm.metadata}
    secret_names = {s.metadata.name for s in (secret_list.items or []) if s.metadata}

    problems: list[PodVolumeProblem] = []
    for pod in pods:
        if pod.metadata is None or pod.metadata.name is None:
            continue
        pod_name = pod.metadata.name
        for vol in (pod.spec.volumes if pod.spec else None) or []:
            if vol.config_map and not vol.config_map.optional and vol.config_map.name not in configmap_names:
                problems.append(PodVolumeProblem(
                    namespace=namespace, pod=pod_name, volume_name=vol.name,
                    ref_kind="ConfigMap", ref_name=vol.config_map.name or "?",
                    detail="referenced ConfigMap not found",
                ))
            if vol.secret and not vol.secret.optional and vol.secret.secret_name not in secret_names:
                problems.append(PodVolumeProblem(
                    namespace=namespace, pod=pod_name, volume_name=vol.name,
                    ref_kind="Secret", ref_name=vol.secret.secret_name or "?",
                    detail="referenced Secret not found",
                ))
            if vol.persistent_volume_claim and vol.persistent_volume_claim.claim_name not in pvc_names:
                problems.append(PodVolumeProblem(
                    namespace=namespace, pod=pod_name, volume_name=vol.name,
                    ref_kind="PersistentVolumeClaim",
                    ref_name=vol.persistent_volume_claim.claim_name or "?",
                    detail="referenced PersistentVolumeClaim not found",
                ))
    return problems


def build_namespace_report(
    namespace: str, *, cluster: ClusterContext,
    include_events: bool = True, include_pod_checks: bool = True,
) -> NamespaceVolumeReport:
    report = NamespaceVolumeReport(namespace=namespace)

    # Pod visibility feeds two checks: which PVCs already have a consumer (used
    # to tell a normal WaitForFirstConsumer wait apart from a real Pending
    # problem) and dangling ConfigMap/Secret/PVC references. Without it (RBAC
    # or --no-pod-checks), Pending PVCs on such StorageClasses are reported as
    # problems rather than silently possibly-fine.
    pods: list[V1Pod] = []
    pod_visibility = False
    if include_pod_checks:
        try:
            pods = list_pods(namespace)
            pod_visibility = True
        except (ApiException, urllib3.exceptions.HTTPError) as e:
            report.fetch_errors.append(f"could not list Pods: {_error_reason(e)}")

    try:
        report.pvcs = get_persistent_volume_claims(
            namespace, cluster=cluster,
            claimed_pvc_names=claimed_pvc_names(pods) if pod_visibility else None,
        )
    except (ApiException, urllib3.exceptions.HTTPError) as e:
        report.fetch_errors.append(f"could not list PersistentVolumeClaims: {_error_reason(e)}")

    if include_events:
        try:
            report.events = get_volume_events(namespace)
        except (ApiException, urllib3.exceptions.HTTPError) as e:
            report.fetch_errors.append(f"could not list Events: {_error_reason(e)}")

    if include_pod_checks:
        try:
            existing_pvc_names = {pvc.name for pvc in report.pvcs}
            report.pod_volume_problems = get_pod_volume_problems(
                namespace, pods=pods, pvc_names=existing_pvc_names,
            )
        except (ApiException, urllib3.exceptions.HTTPError) as e:
            report.fetch_errors.append(f"could not check Pod volume references: {_error_reason(e)}")

    return report
