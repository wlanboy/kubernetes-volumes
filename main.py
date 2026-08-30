"""CLI: overview of PersistentVolumeClaims/PersistentVolumes in a namespace (or all
reachable namespaces) and whether they show signs of trouble."""
from __future__ import annotations

import argparse
import logging
import sys
from typing import Callable, TypeVar

import urllib3
from kubernetes.client.rest import ApiException
from kubernetes.config import ConfigException

from kubectl import get_namespaces, load_config
from volumes import (
    ClusterContext,
    NamespaceVolumeReport,
    PVInfo,
    build_namespace_report,
    get_persistent_volumes,
    get_storage_classes,
)


_T = TypeVar("_T")


def _fetch_with_warning(label: str, fetch: Callable[[], _T], fallback: _T) -> _T:
    try:
        return fetch()
    except (ApiException, urllib3.exceptions.HTTPError) as e:
        print(f"Warning: could not list {label}: {e}", file=sys.stderr)
        return fallback


def _format_table(rows: list[tuple[str, ...]], headers: tuple[str, ...]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt_row(row: tuple[str, ...]) -> str:
        return "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row))

    lines = [fmt_row(headers), fmt_row(tuple("-" * w for w in widths))]
    lines.extend(fmt_row(row) for row in rows)
    return "\n".join(lines)


def _print_pvc_table(
    reports: list[NamespaceVolumeReport], *, show_namespace_column: bool, problems_only: bool,
) -> None:
    rows: list[tuple[str, ...]] = []
    for report in reports:
        for pvc in report.pvcs:
            if problems_only and not pvc.problems:
                continue
            base = (
                (pvc.namespace,) if show_namespace_column else ()
            )
            row = (
                *base,
                pvc.name,
                pvc.display_phase,
                pvc.volume_name or "-",
                pvc.storage_class or "-",
                pvc.requested_capacity or "-",
                pvc.actual_capacity or "-",
                ",".join(pvc.access_modes) or "-",
                pvc.status_cell,
            )
            rows.append(row)

    if not rows:
        print("No PersistentVolumeClaims with problems found." if problems_only else "No PersistentVolumeClaims found.")
        return

    headers = ("NAME", "STATUS", "VOLUME", "STORAGECLASS", "REQUESTED", "CAPACITY", "ACCESS MODES", "PROBLEMS")
    if show_namespace_column:
        headers = ("NAMESPACE",) + headers
    print(_format_table(rows, headers))


def _print_section(header: str, lines: list[str]) -> None:
    if lines:
        print(f"\n{header}:")
        print("\n".join(lines))


def _print_pv_problems(pvs: list[PVInfo], *, namespace: str | None) -> None:
    relevant = [
        pv for pv in pvs
        if pv.problems and (namespace is None or pv.claim_namespace == namespace)
    ]
    lines = []
    for pv in sorted(relevant, key=lambda p: p.name):
        claim = f" (claim: {pv.claim_namespace}/{pv.claim_name})" if pv.claim_name else ""
        details = f" [{pv.capacity or '?'}, storageclass={pv.storage_class or '-'}]"
        lines.extend(f"  {pv.name}{claim}{details}: {problem}" for problem in pv.problems)
    _print_section("PersistentVolume problems", lines)


def _print_pod_volume_problems(reports: list[NamespaceVolumeReport]) -> None:
    lines = [
        f"  {r.namespace}/{p.pod} (volume '{p.volume_name}' -> {p.ref_kind} '{p.ref_name}'): {p.detail}"
        for r in reports
        for p in r.pod_volume_problems
    ]
    _print_section("Pod volume reference problems", lines)


def _print_events(reports: list[NamespaceVolumeReport]) -> None:
    lines = [
        f"  {r.namespace}/{e.involved_kind}/{e.involved_name}: {e.reason} (x{e.count}) — {e.message}"
        for r in reports
        for e in r.events
    ]
    _print_section("Volume-related warning events", lines)


def _print_fetch_errors(reports: list[NamespaceVolumeReport]) -> None:
    lines = [f"  {r.namespace}: {err}" for r in reports for err in r.fetch_errors]
    _print_section("Fetch errors", lines)


def _count_problems(reports: list[NamespaceVolumeReport], pvs: list[PVInfo], *, namespace: str | None) -> int:
    count = sum(1 for r in reports for pvc in r.pvcs if pvc.problems)
    count += sum(
        1 for pv in pvs if pv.problems and (namespace is None or pv.claim_namespace == namespace)
    )
    count += sum(len(r.pod_volume_problems) for r in reports)
    count += sum(len(r.events) for r in reports)
    return count


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Show PersistentVolumeClaims/PersistentVolumes in a namespace (or every "
                    "reachable namespace) and flag ones that look unhealthy.",
    )
    parser.add_argument(
        "-n", "--namespace",
        default=None,
        help="Only inspect this namespace (default: scan all namespaces).",
    )
    parser.add_argument(
        "--problems-only",
        action="store_true",
        help="Only show PVCs that have a detected problem, instead of every PVC.",
    )
    parser.add_argument(
        "--no-events",
        action="store_true",
        help="Skip fetching Warning events (faster, avoids needing 'list events' RBAC).",
    )
    parser.add_argument(
        "--no-pod-checks",
        action="store_true",
        help="Skip checking Pod volumes against ConfigMaps/Secrets/PVCs "
             "(avoids needing 'list pods/configmaps/secrets' RBAC).",
    )
    parser.add_argument(
        "--insecure-skip-tls-verify",
        action="store_true",
        help="Disable TLS certificate verification against the API server "
             "(equivalent to kubectl/oc --insecure-skip-tls-verify).",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable debug logging, e.g. for API calls that were skipped due to errors.",
    )
    return parser


def _print_report(
    reports: list[NamespaceVolumeReport], pvs: list[PVInfo], *, namespace: str | None, problems_only: bool,
) -> None:
    _print_pvc_table(reports, show_namespace_column=namespace is None, problems_only=problems_only)
    _print_pv_problems(pvs, namespace=namespace)
    _print_pod_volume_problems(reports)
    _print_events(reports)
    _print_fetch_errors(reports)

    total_problems = _count_problems(reports, pvs, namespace=namespace)
    if total_problems == 0:
        print("\nAll volumes look OK.")
    else:
        print(f"\n{total_problems} problem(s) found.")


def main() -> int:
    args = _build_arg_parser().parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
        force=True,
    )

    try:
        load_config(verify_ssl=not args.insecure_skip_tls_verify)
    except ConfigException as e:
        print(f"Error: could not load Kubernetes configuration: {e}", file=sys.stderr)
        return 1

    storage_classes = _fetch_with_warning("StorageClasses", get_storage_classes, {})
    pvs = _fetch_with_warning("PersistentVolumes", get_persistent_volumes, [])
    cluster = ClusterContext(pv_by_name={pv.name: pv for pv in pvs}, storage_classes=storage_classes)

    if args.namespace is not None:
        namespaces = [args.namespace]
    else:
        try:
            namespaces = get_namespaces()
        except (ApiException, urllib3.exceptions.HTTPError) as e:
            print(
                f"Error: could not list namespaces ({e}). "
                "Use -n/--namespace to inspect a specific namespace instead.",
                file=sys.stderr,
            )
            return 1

    reports = [
        build_namespace_report(
            ns, cluster=cluster,
            include_events=not args.no_events, include_pod_checks=not args.no_pod_checks,
        )
        for ns in namespaces
    ]

    _print_report(reports, pvs, namespace=args.namespace, problems_only=args.problems_only)

    return 0


if __name__ == "__main__":
    sys.exit(main())
