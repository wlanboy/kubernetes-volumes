import json

from kubernetes_volumes.models import (
    ClusterContext,
    NamespaceVolumeReport,
    PVCInfo,
    PVCPhase,
    PVInfo,
    PVPhase,
    VolumeEvent,
)
from kubernetes_volumes.output import ExitCode, Result, render_json, render_text


def pvc(name: str, problems: list[str]) -> PVCInfo:
    return PVCInfo(
        name=name, namespace="a", phase=PVCPhase.BOUND, volume_name="pv-1", storage_class="fast",
        requested_capacity="1Gi", actual_capacity="1Gi", access_modes=["ReadWriteOnce"],
        is_terminating=False, problems=problems,
    )


def pv(name: str, claim_namespace: str, problems: list[str]) -> PVInfo:
    return PVInfo(
        name=name, phase=PVPhase.RELEASED, capacity="1Gi", access_modes=[], reclaim_policy="Retain",
        storage_class="fast", claim_namespace=claim_namespace, claim_name="x", problems=problems,
    )


def result(*, pvc_problems: list[str], cluster_errors: list[str] | None = None, namespace: str | None = None) -> Result:
    report = NamespaceVolumeReport(
        namespace="a",
        pvcs=[pvc("ok", []), pvc("bad", pvc_problems)],
        events=[VolumeEvent("a", "Pod", "p", "FailedMount", "boom", 2)],
    )
    cluster = ClusterContext(
        pv_by_name={"pv-a": pv("pv-a", "a", ["p1"]), "pv-b": pv("pv-b", "b", ["p2", "p3"])},
        storage_classes={},
        fetch_errors=cluster_errors or [],
    )
    return Result(reports=[report], cluster=cluster, namespace=namespace)


def test_problem_count_counts_each_finding() -> None:
    # 2 PVC problems + 3 PV problems + 1 event
    assert result(pvc_problems=["x", "y"]).problem_count == 6
    # namespace "a" only sees pv-a
    assert result(pvc_problems=["x", "y"], namespace="a").problem_count == 4


def test_exit_codes() -> None:
    assert result(pvc_problems=["x"]).exit_code == ExitCode.PROBLEMS
    empty = Result(reports=[NamespaceVolumeReport("a")], cluster=ClusterContext({}, {}), namespace=None)
    assert empty.exit_code == ExitCode.OK
    incomplete = Result(
        reports=[NamespaceVolumeReport("a", fetch_errors=["could not list Pods: Forbidden"])],
        cluster=ClusterContext({}, {}), namespace=None,
    )
    assert incomplete.exit_code == ExitCode.INCOMPLETE


def test_text_report_never_claims_ok_when_incomplete() -> None:
    incomplete = Result(
        reports=[NamespaceVolumeReport("a", fetch_errors=["could not list PersistentVolumeClaims: Forbidden"])],
        cluster=ClusterContext(None, None, fetch_errors=["could not list PersistentVolumes: Forbidden"]),
        namespace=None,
    )
    text = render_text(incomplete, problems_only=False)
    assert "All volumes look OK" not in text
    assert "result is incomplete" in text
    assert "cluster: could not list PersistentVolumes: Forbidden" in text
    assert "a: could not list PersistentVolumeClaims: Forbidden" in text


def test_text_report_problems_only_hides_healthy_pvcs() -> None:
    text = render_text(result(pvc_problems=["broken"], namespace="a"), problems_only=True)
    assert "bad" in text
    assert "\nok " not in text
    assert "6 problem(s)" not in text and "3 problem(s) found." in text


def test_json_report() -> None:
    doc = json.loads(render_json(result(pvc_problems=["broken"], cluster_errors=["nope"]), problems_only=True))
    assert [p["name"] for p in doc["namespaces"][0]["pvcs"]] == ["bad"]
    assert doc["namespaces"][0]["pvcs"][0]["status"] == "Bound"
    assert [p["name"] for p in doc["persistent_volumes"]] == ["pv-a", "pv-b"]
    assert doc["summary"] == {"problems": 5, "fetch_errors": 1, "complete": False, "exit_code": 1}
