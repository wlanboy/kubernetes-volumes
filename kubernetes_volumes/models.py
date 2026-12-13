"""Data models: raw per-namespace API data and the evaluated report objects."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from kubernetes.client import CoreV1Event, V1PersistentVolumeClaim, V1Pod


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


@dataclass
class StorageClassInfo:
    allow_volume_expansion: bool
    volume_binding_mode: str  # "Immediate" or "WaitForFirstConsumer"
    is_default: bool
    created: datetime | None = None


@dataclass
class PVCCondition:
    type: str  # e.g. "Resizing", "FileSystemResizePending", "ControllerResizeError"
    status: str
    message: str | None = None


@dataclass
class PVCInfo:
    name: str
    namespace: str
    phase: PVCPhase
    volume_name: str | None
    # None: not set (cluster default applies); "": explicitly no StorageClass.
    storage_class: str | None
    requested_capacity: str | None
    actual_capacity: str | None
    access_modes: list[str]
    is_terminating: bool
    requested_access_modes: list[str] = field(default_factory=list)
    # status.allocatedResourceStatuses["storage"], e.g. "ControllerResizeInProgress".
    resize_status: str | None = None
    conditions: list[PVCCondition] = field(default_factory=list)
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
    PersistentVolume a claim is bound to, and the StorageClass it uses.

    ``None`` means the data could not be fetched (typically missing
    cluster-scoped RBAC). That is different from an empty dict: checks that
    depend on it are skipped instead of reporting every PVC as broken."""
    pv_by_name: dict[str, PVInfo] | None
    storage_classes: dict[str, StorageClassInfo] | None
    fetch_errors: list[str] = field(default_factory=list)


@dataclass
class NamespaceData:
    """Raw API objects of one namespace. ``None`` means "not available":
    the check was disabled or the list call failed (see ``fetch_errors``)."""
    namespace: str
    pods: list[V1Pod] | None = None
    pvcs: list[V1PersistentVolumeClaim] | None = None
    events: list[CoreV1Event] | None = None
    configmap_names: set[str] | None = None
    secret_names: set[str] | None = None
    fetch_errors: list[str] = field(default_factory=list)
