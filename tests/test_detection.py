from datetime import UTC, datetime

import pytest
from kubernetes.client import (
    CoreV1Event,
    CoreV1EventSeries,
    V1ConfigMapProjection,
    V1ConfigMapVolumeSource,
    V1EphemeralVolumeSource,
    V1ObjectMeta,
    V1ObjectReference,
    V1PersistentVolumeClaim,
    V1PersistentVolumeClaimCondition,
    V1PersistentVolumeClaimSpec,
    V1PersistentVolumeClaimStatus,
    V1PersistentVolumeClaimVolumeSource,
    V1Pod,
    V1PodSpec,
    V1PodStatus,
    V1ProjectedVolumeSource,
    V1SecretProjection,
    V1SecretVolumeSource,
    V1Volume,
    V1VolumeProjection,
    V1VolumeResourceRequirements,
)

from kubernetes_volumes.detection import (
    attach_pv_events,
    build_namespace_report,
    claimed_pvc_names,
    default_storage_class,
    detect_pv_problems,
    detect_pvc_problems,
    find_pod_volume_problems,
    parse_quantity,
    volume_events,
)
from kubernetes_volumes.models import (
    ClusterContext,
    NamespaceData,
    PVCCondition,
    PVCInfo,
    PVCPhase,
    PVInfo,
    PVPhase,
    StorageClassInfo,
)

NS = "ns"
WFC = StorageClassInfo(allow_volume_expansion=True, volume_binding_mode="WaitForFirstConsumer", is_default=True)
IMMEDIATE = StorageClassInfo(allow_volume_expansion=False, volume_binding_mode="Immediate", is_default=False)


def pvc_info(**overrides: object) -> PVCInfo:
    values: dict[str, object] = {
        "name": "data", "namespace": NS, "phase": PVCPhase.BOUND, "volume_name": "pv-1",
        "storage_class": "fast", "requested_capacity": "1Gi", "actual_capacity": "1Gi",
        "access_modes": ["ReadWriteOnce"], "is_terminating": False,
        "requested_access_modes": ["ReadWriteOnce"],
    }
    values.update(overrides)
    return PVCInfo(**values)  # pyright: ignore[reportArgumentType]


def pv_info(name: str = "pv-1", **overrides: object) -> PVInfo:
    values: dict[str, object] = {
        "name": name, "phase": PVPhase.BOUND, "capacity": "1Gi", "access_modes": ["ReadWriteOnce"],
        "reclaim_policy": "Delete", "storage_class": "fast", "claim_namespace": NS, "claim_name": "data",
    }
    values.update(overrides)
    return PVInfo(**values)  # pyright: ignore[reportArgumentType]


def cluster(
    pvs: list[PVInfo] | None = None, storage_classes: dict[str, StorageClassInfo] | None = None,
) -> ClusterContext:
    return ClusterContext(
        pv_by_name={pv.name: pv for pv in pvs} if pvs is not None else None,
        storage_classes=storage_classes,
    )


def pod(name: str, *volumes: V1Volume, phase: str = "Running") -> V1Pod:
    return V1Pod(
        metadata=V1ObjectMeta(name=name, namespace=NS),
        spec=V1PodSpec(containers=[], volumes=list(volumes)),
        status=V1PodStatus(phase=phase),
    )


def pvc_volume(claim: str) -> V1Volume:
    return V1Volume(name="v", persistent_volume_claim=V1PersistentVolumeClaimVolumeSource(claim_name=claim))


def event(kind: str, name: str, reason: str, *, count: int | None = None, series_count: int | None = None,
          message: str = "boom") -> CoreV1Event:
    return CoreV1Event(
        metadata=V1ObjectMeta(name=f"{name}.1", namespace=NS),
        involved_object=V1ObjectReference(kind=kind, name=name),
        reason=reason, message=message, count=count,
        series=CoreV1EventSeries(count=series_count) if series_count is not None else None,
    )


# ---------------------------------------------------------------------------
# parse_quantity
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("value", "expected"), [
    ("10Gi", 10 * 1024**3),
    ("500M", 500 * 1000**2),
    ("1k", 1000),
    ("1.5Ki", 1536),
    ("100m", 0.1),
    ("1e3", 1000),
    ("1E3", 1000),
    ("2E", 2 * 1000**6),
    ("1024", 1024),
    (" 1Gi ", 1024**3),
])
def test_parse_quantity(value: str, expected: float) -> None:
    assert parse_quantity(value) == pytest.approx(expected)


@pytest.mark.parametrize("value", ["", "Gi", "1GB", "1K", "abc"])
def test_parse_quantity_rejects_invalid(value: str) -> None:
    assert parse_quantity(value) is None


# ---------------------------------------------------------------------------
# StorageClasses
# ---------------------------------------------------------------------------

def test_default_storage_class_picks_newest_default() -> None:
    old = StorageClassInfo(True, "Immediate", True, created=datetime(2024, 1, 1, tzinfo=UTC))
    new = StorageClassInfo(True, "Immediate", True, created=datetime(2025, 1, 1, tzinfo=UTC))
    assert default_storage_class({"old": old, "new": new, "other": IMMEDIATE}) == "new"
    assert default_storage_class({"other": IMMEDIATE}) is None


# ---------------------------------------------------------------------------
# PersistentVolumes
# ---------------------------------------------------------------------------

def test_released_retain_pv_needs_cleanup() -> None:
    problems = detect_pv_problems(pv_info(phase=PVPhase.RELEASED, reclaim_policy="Retain"), status_message=None)
    assert problems == ["Released — claim deleted, data retained; needs manual cleanup or reuse"]


def test_failed_pv_reports_status_message() -> None:
    assert detect_pv_problems(pv_info(phase=PVPhase.FAILED), status_message="disk gone") == ["Failed — disk gone"]


def test_bound_pv_is_fine() -> None:
    assert detect_pv_problems(pv_info(), status_message=None) == []


def test_attach_pv_events_adds_volume_failed_delete() -> None:
    pv = pv_info()
    attach_pv_events({"pv-1": pv}, [
        event("PersistentVolume", "pv-1", "VolumeFailedDelete", count=3, message="busy"),
        event("PersistentVolume", "pv-1", "SomethingElse"),
        event("PersistentVolume", "unknown", "VolumeFailedDelete"),
    ])
    assert pv.problems == ["Event VolumeFailedDelete (x3) — busy"]


# ---------------------------------------------------------------------------
# PersistentVolumeClaims
# ---------------------------------------------------------------------------

def test_bound_pvc_is_fine() -> None:
    problems, notes = detect_pvc_problems(
        pvc_info(), cluster=cluster([pv_info()], {"fast": IMMEDIATE}), claimed_pvc_names=set(),
    )
    assert (problems, notes) == ([], [])


def test_bound_to_missing_pv() -> None:
    problems, _ = detect_pvc_problems(pvc_info(), cluster=cluster([], {}), claimed_pvc_names=None)
    assert problems == ["Bound to PersistentVolume 'pv-1' which no longer exists"]


def test_unknown_pv_list_skips_pv_checks() -> None:
    problems, _ = detect_pvc_problems(pvc_info(), cluster=cluster(None, None), claimed_pvc_names=None)
    assert problems == []


def test_access_mode_mismatch() -> None:
    info = pvc_info(requested_access_modes=["ReadWriteMany"])
    problems, _ = detect_pvc_problems(info, cluster=cluster([pv_info()], {}), claimed_pvc_names=None)
    assert problems[0].startswith("AccessMode mismatch")


def test_pending_with_missing_storage_class() -> None:
    info = pvc_info(phase=PVCPhase.PENDING, volume_name=None, storage_class="nope")
    problems, _ = detect_pvc_problems(info, cluster=cluster([], {"fast": IMMEDIATE}), claimed_pvc_names=None)
    assert problems == ["Pending — StorageClass 'nope' does not exist in the cluster"]


def test_pending_with_unknown_storage_classes_does_not_claim_missing() -> None:
    info = pvc_info(phase=PVCPhase.PENDING, volume_name=None, storage_class="nope")
    problems, _ = detect_pvc_problems(info, cluster=cluster(None, None), claimed_pvc_names=None)
    assert len(problems) == 1
    assert problems[0].startswith("Pending — no matching PersistentVolume bound yet (StorageClasses not visible")


def test_pending_waiting_for_first_consumer_is_note() -> None:
    info = pvc_info(phase=PVCPhase.PENDING, volume_name=None, storage_class=None)
    problems, notes = detect_pvc_problems(info, cluster=cluster([], {"standard": WFC}), claimed_pvc_names=set())
    assert problems == []
    assert notes[0].startswith("Pending — waiting for first consumer")


def test_pending_wfc_without_pod_visibility_is_problem() -> None:
    info = pvc_info(phase=PVCPhase.PENDING, volume_name=None, storage_class=None)
    problems, notes = detect_pvc_problems(info, cluster=cluster([], {"standard": WFC}), claimed_pvc_names=None)
    assert problems == ["Pending — no matching PersistentVolume bound yet"]
    assert notes == []


def test_empty_storage_class_does_not_use_default() -> None:
    info = pvc_info(phase=PVCPhase.PENDING, volume_name=None, storage_class="")
    problems, notes = detect_pvc_problems(info, cluster=cluster([], {"standard": WFC}), claimed_pvc_names=set())
    assert notes == []
    assert problems[0].startswith('Pending — storageClassName is ""')


def test_pending_without_default_storage_class() -> None:
    info = pvc_info(phase=PVCPhase.PENDING, volume_name=None, storage_class=None)
    problems, _ = detect_pvc_problems(info, cluster=cluster([], {"fast": IMMEDIATE}), claimed_pvc_names=set())
    assert problems == ["Pending — no storageClassName set and the cluster has no default StorageClass"]


def test_lost_and_terminating() -> None:
    info = pvc_info(phase=PVCPhase.LOST, is_terminating=True)
    problems, _ = detect_pvc_problems(info, cluster=cluster([], {}), claimed_pvc_names=None)
    assert len(problems) == 2


def test_resize_not_allowed_by_storage_class() -> None:
    info = pvc_info(requested_capacity="2Gi")
    problems, _ = detect_pvc_problems(info, cluster=cluster([pv_info()], {"fast": IMMEDIATE}), claimed_pvc_names=None)
    assert problems == ["Resize requested (2Gi) but StorageClass 'fast' does not allow volume expansion"]


def test_resize_without_resizer_activity() -> None:
    info = pvc_info(requested_capacity="2Gi")
    problems, _ = detect_pvc_problems(info, cluster=cluster([pv_info()], {"fast": WFC}), claimed_pvc_names=None)
    assert problems[0].startswith("Resize requested but no resizer is acting on it")


def test_resize_in_progress_is_note() -> None:
    info = pvc_info(requested_capacity="2Gi", resize_status="ControllerResizeInProgress")
    problems, notes = detect_pvc_problems(info, cluster=cluster([pv_info()], {"fast": WFC}), claimed_pvc_names=None)
    assert problems == []
    assert notes[0].startswith("Resize in progress (ControllerResizeInProgress)")


def test_resize_failed_from_status_and_condition() -> None:
    info = pvc_info(
        requested_capacity="2Gi", resize_status="ControllerResizeInfeasible",
        conditions=[PVCCondition(type="ControllerResizeError", status="True", message="quota exceeded")],
    )
    problems, _ = detect_pvc_problems(info, cluster=cluster([pv_info()], {"fast": WFC}), claimed_pvc_names=None)
    assert problems == ["Resize failed (ControllerResizeInfeasible): quota exceeded"]


def test_file_system_resize_pending_is_note() -> None:
    info = pvc_info(conditions=[PVCCondition(type="FileSystemResizePending", status="True")])
    problems, notes = detect_pvc_problems(info, cluster=cluster([pv_info()], {"fast": WFC}), claimed_pvc_names=None)
    assert problems == []
    assert notes[0].startswith("Resize pending")


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

def test_volume_events_filters_kind_and_reason_and_uses_series_count() -> None:
    events = volume_events(NS, [
        event("Pod", "p", "FailedMount", count=None, series_count=7),
        event("Pod", "p", "BackOff"),
        event("PersistentVolume", "pv-1", "VolumeFailedDelete"),
        event("PersistentVolumeClaim", "data", "ProvisioningFailed", count=2),
    ])
    assert [(e.involved_name, e.reason, e.count) for e in events] == [
        ("p", "FailedMount", 7), ("data", "ProvisioningFailed", 2),
    ]


# ---------------------------------------------------------------------------
# Pod volume references
# ---------------------------------------------------------------------------

def test_claimed_pvc_names_includes_ephemeral() -> None:
    eph = V1Volume(name="scratch", ephemeral=V1EphemeralVolumeSource())
    assert claimed_pvc_names([pod("web", pvc_volume("data"), eph)]) == {"data", "web-scratch"}


def test_pod_volume_problems() -> None:
    pods = [
        pod("a", V1Volume(name="cm", config_map=V1ConfigMapVolumeSource(name="missing-cm"))),
        pod("b", V1Volume(name="opt", config_map=V1ConfigMapVolumeSource(name="missing-cm", optional=True))),
        pod("c", V1Volume(name="sec", secret=V1SecretVolumeSource(secret_name="missing-secret"))),
        pod("d", V1Volume(name="proj", projected=V1ProjectedVolumeSource(sources=[
            V1VolumeProjection(config_map=V1ConfigMapProjection(name="cm-ok")),
            V1VolumeProjection(secret=V1SecretProjection(name="missing-proj-secret")),
        ]))),
        pod("e", pvc_volume("missing-pvc")),
        pod("done", V1Volume(name="cm", config_map=V1ConfigMapVolumeSource(name="missing-cm")), phase="Succeeded"),
    ]
    problems = find_pod_volume_problems(
        NS, pods, configmap_names={"cm-ok"}, secret_names=set(), pvc_names={"data"},
    )
    assert [(p.pod, p.ref_kind, p.ref_name) for p in problems] == [
        ("a", "ConfigMap", "missing-cm"),
        ("c", "Secret", "missing-secret"),
        ("d", "Secret", "missing-proj-secret"),
        ("e", "PersistentVolumeClaim", "missing-pvc"),
    ]


def test_pod_volume_problems_skip_unknown_kinds() -> None:
    pods = [pod("a", pvc_volume("data"), V1Volume(name="cm", config_map=V1ConfigMapVolumeSource(name="x")))]
    assert find_pod_volume_problems(NS, pods, configmap_names=None, secret_names=None, pvc_names=None) == []


# ---------------------------------------------------------------------------
# Namespace report
# ---------------------------------------------------------------------------

def raw_pvc(name: str, *, phase: str = "Bound", volume: str | None = "pv-1") -> V1PersistentVolumeClaim:
    return V1PersistentVolumeClaim(
        metadata=V1ObjectMeta(name=name, namespace=NS),
        spec=V1PersistentVolumeClaimSpec(
            access_modes=["ReadWriteOnce"], storage_class_name="fast", volume_name=volume,
            resources=V1VolumeResourceRequirements(requests={"storage": "2Gi"}),
        ),
        status=V1PersistentVolumeClaimStatus(
            phase=phase, capacity={"storage": "1Gi"}, allocated_resource_statuses={"storage": "NodeResizePending"},
            conditions=[V1PersistentVolumeClaimCondition(type="FileSystemResizePending", status="True")],
        ),
    )


def test_build_namespace_report_maps_resize_status() -> None:
    data = NamespaceData(namespace=NS, pvcs=[raw_pvc("data")], pods=[])
    report = build_namespace_report(data, cluster=cluster([pv_info()], {"fast": WFC}))
    pvc = report.pvcs[0]
    assert pvc.resize_status == "NodeResizePending"
    assert pvc.problems == []
    assert pvc.notes[0].startswith("Resize pending")


def test_build_namespace_report_without_pvc_list_does_not_flag_pod_pvc_refs() -> None:
    data = NamespaceData(namespace=NS, pods=[pod("a", pvc_volume("data"))], fetch_errors=["could not list PVCs"])
    report = build_namespace_report(data, cluster=cluster(None, None))
    assert report.pod_volume_problems == []
    assert report.fetch_errors == ["could not list PVCs"]
