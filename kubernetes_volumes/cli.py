"""CLI: overview of PersistentVolumeClaims/PersistentVolumes in a namespace (or all
reachable namespaces) and whether they show signs of trouble."""
from __future__ import annotations

import argparse
import logging
import sys

from kubernetes.config import ConfigException

from .collect import NamespaceListError, collect_cluster, collect_namespace_data, default_kinds
from .detection import build_namespace_report
from .kube import get_namespaces, load_config
from .output import ExitCode, Result, render_json, render_text


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kubernetes-volumes",
        description="Show PersistentVolumeClaims/PersistentVolumes in a namespace (or every "
                    "reachable namespace) and flag ones that look unhealthy.",
        epilog="Exit codes: 0 all OK, 1 problems found, 2 error, "
               "3 no problems found but some data could not be fetched.",
    )
    parser.add_argument(
        "-n", "--namespace",
        default=None,
        help="Only inspect this namespace (default: scan all namespaces).",
    )
    parser.add_argument(
        "-o", "--output",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text).",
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


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
        force=True,
    )

    try:
        load_config(verify_ssl=not args.insecure_skip_tls_verify)
    except ConfigException as e:
        print(f"Error: could not load Kubernetes configuration: {e}", file=sys.stderr)
        return ExitCode.ERROR

    cluster = collect_cluster(include_events=not args.no_events)
    kinds = default_kinds(include_events=not args.no_events, include_pod_checks=not args.no_pod_checks)
    try:
        namespace_data = collect_namespace_data(args.namespace, kinds, list_namespaces=get_namespaces)
    except NamespaceListError as e:
        print(
            f"Error: {e}. Use -n/--namespace to inspect a specific namespace instead.",
            file=sys.stderr,
        )
        return ExitCode.ERROR

    result = Result(
        reports=[build_namespace_report(data, cluster=cluster) for data in namespace_data],
        cluster=cluster,
        namespace=args.namespace,
    )

    if args.output == "json":
        print(render_json(result, problems_only=args.problems_only))
    else:
        print(render_text(result, problems_only=args.problems_only))

    return result.exit_code
