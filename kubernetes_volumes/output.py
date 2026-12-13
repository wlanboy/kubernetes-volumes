"""Rendering the result as a text report or as JSON, plus the summary
(problem count, completeness) that drives the exit code."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from enum import IntEnum
from typing import Any

from .models import ClusterContext, NamespaceVolumeReport, PVInfo


class ExitCode(IntEnum):
    OK = 0
    PROBLEMS = 1  # at least one problem found
    ERROR = 2  # could not run at all (also argparse's code for usage errors)
    INCOMPLETE = 3  # no problems found, but some data could not be fetched


@dataclass
class Result:
    reports: list[NamespaceVolumeReport]
    cluster: ClusterContext
    namespace: str | None  # None: all namespaces

    @property
    def relevant_pvs(self) -> list[PVInfo]:
        """PVs in scope: all of them, or those claimed from the selected namespace."""
        pvs = (self.cluster.pv_by_name or {}).values()
        return sorted(
            (pv for pv in pvs if self.namespace is None or pv.claim_namespace == self.namespace),
            key=lambda pv: pv.name,
        )

    @property
    def problem_count(self) -> int:
        """Number of individual findings, counted the same way they are listed."""
        count = sum(len(pvc.problems) for r in self.reports for pvc in r.pvcs)
        count += sum(len(pv.problems) for pv in self.relevant_pvs)
        count += sum(len(r.pod_volume_problems) for r in self.reports)
        count += sum(len(r.events) for r in self.reports)
        return count

    @property
    def fetch_errors(self) -> list[str]:
        errors = [f"cluster: {err}" for err in self.cluster.fetch_errors]
        errors.extend(f"{r.namespace}: {err}" for r in self.reports for err in r.fetch_errors)
        return errors

    @property
    def exit_code(self) -> ExitCode:
        if self.problem_count:
            return ExitCode.PROBLEMS
        if self.fetch_errors:
            return ExitCode.INCOMPLETE
        return ExitCode.OK


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

def _format_table(rows: list[tuple[str, ...]], headers: tuple[str, ...]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt_row(row: tuple[str, ...]) -> str:
        return "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip()

    lines = [fmt_row(headers), fmt_row(tuple("-" * w for w in widths))]
    lines.extend(fmt_row(row) for row in rows)
    return "\n".join(lines)


def _pvc_table(result: Result, *, problems_only: bool) -> str:
    show_namespace = result.namespace is None
    rows: list[tuple[str, ...]] = []
    for report in result.reports:
        for pvc in report.pvcs:
            if problems_only and not pvc.problems:
                continue
            rows.append((
                *((pvc.namespace,) if show_namespace else ()),
                pvc.name,
                pvc.display_phase,
                pvc.volume_name or "-",
                pvc.storage_class or "-",
                pvc.requested_capacity or "-",
                pvc.actual_capacity or "-",
                ",".join(pvc.access_modes) or "-",
                pvc.status_cell,
            ))

    if not rows:
        return "No PersistentVolumeClaims with problems found." if problems_only else "No PersistentVolumeClaims found."

    headers = ("NAME", "STATUS", "VOLUME", "STORAGECLASS", "REQUESTED", "CAPACITY", "ACCESS MODES", "PROBLEMS")
    if show_namespace:
        headers = ("NAMESPACE", *headers)
    return _format_table(rows, headers)


def _section(header: str, lines: list[str]) -> str:
    return f"\n{header}:\n" + "\n".join(lines) if lines else ""


def _summary(result: Result) -> str:
    problems = result.problem_count
    incomplete = bool(result.fetch_errors)
    if problems:
        text = f"{problems} problem(s) found."
        if incomplete:
            text += " Some data could not be fetched, so there may be more (see Fetch errors)."
        return text
    if incomplete:
        return "No problems found, but the result is incomplete (see Fetch errors)."
    return "All volumes look OK."


def render_text(result: Result, *, problems_only: bool) -> str:
    pv_lines: list[str] = []
    for pv in result.relevant_pvs:
        claim = f" (claim: {pv.claim_namespace}/{pv.claim_name})" if pv.claim_name else ""
        details = f" [{pv.capacity or '?'}, storageclass={pv.storage_class or '-'}]"
        pv_lines.extend(f"  {pv.name}{claim}{details}: {problem}" for problem in pv.problems)

    pod_lines = [
        f"  {r.namespace}/{p.pod} (volume '{p.volume_name}' -> {p.ref_kind} '{p.ref_name}'): {p.detail}"
        for r in result.reports
        for p in r.pod_volume_problems
    ]
    event_lines = [
        f"  {r.namespace}/{e.involved_kind}/{e.involved_name}: {e.reason} (x{e.count}) — {e.message}"
        for r in result.reports
        for e in r.events
    ]
    error_lines = [f"  {err}" for err in result.fetch_errors]

    parts = [
        _pvc_table(result, problems_only=problems_only),
        _section("PersistentVolume problems", pv_lines),
        _section("Pod volume reference problems", pod_lines),
        _section("Volume-related warning events", event_lines),
        _section("Fetch errors", error_lines),
        "\n" + _summary(result),
    ]
    return "\n".join(part for part in parts if part)


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------

def _without_internal_fields(pvc: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in pvc.items() if k not in ("conditions", "requested_access_modes")}


def render_json(result: Result, *, problems_only: bool) -> str:
    namespaces: list[dict[str, Any]] = []
    for report in result.reports:
        entry = asdict(report)
        pvcs = [p for p in report.pvcs if p.problems or not problems_only]
        entry["pvcs"] = [
            _without_internal_fields(asdict(p)) | {"status": p.display_phase} for p in pvcs
        ]
        if problems_only and not (entry["pvcs"] or report.events or report.pod_volume_problems or report.fetch_errors):
            continue
        namespaces.append(entry)

    pvs = [asdict(pv) for pv in result.relevant_pvs if pv.problems or not problems_only]
    document = {
        "namespaces": namespaces,
        "persistent_volumes": pvs,
        "cluster_fetch_errors": result.cluster.fetch_errors,
        "summary": {
            "problems": result.problem_count,
            "fetch_errors": len(result.fetch_errors),
            "complete": not result.fetch_errors,
            "exit_code": int(result.exit_code),
        },
    }
    return json.dumps(document, indent=2, default=str)
