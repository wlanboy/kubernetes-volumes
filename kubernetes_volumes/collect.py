"""Fetching raw objects from the API.

Namespaced kinds are listed cluster-wide with one (paginated) request each
when RBAC allows it. If that fails, the kind falls back to one request per
namespace, run in parallel, so users with only namespace-level rights still
get a result."""
from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from .detection import attach_pv_events, build_pv_info, map_storage_classes
from .kube import API_ERRORS, core_v1, error_reason, list_all, list_metadata, storage_v1
from .models import ClusterContext, NamespaceData

logger = logging.getLogger(__name__)

_FALLBACK_WORKERS = 8

# Fetches one kind: ``None`` lists all namespaces, a name lists only that
# namespace. The result is grouped by namespace.
type KindFetcher = Callable[[str | None], dict[str, Any]]


@dataclass(frozen=True)
class KindSpec:
    label: str  # for messages, e.g. "Pods"
    attr: str  # NamespaceData attribute the result goes into
    fetch: KindFetcher
    empty: Callable[[], Any]  # value for a namespace without any objects of this kind


class NamespaceListError(Exception):
    """Neither a cluster-wide list nor the namespace list was allowed, so
    there's no way to know which namespaces to look at."""


# ---------------------------------------------------------------------------
# Cluster-scoped data
# ---------------------------------------------------------------------------

def collect_cluster(*, include_events: bool) -> ClusterContext:
    cluster = ClusterContext(pv_by_name=None, storage_classes=None)

    try:
        cluster.storage_classes = map_storage_classes(list_all(storage_v1().list_storage_class))
    except API_ERRORS as e:
        cluster.fetch_errors.append(
            f"could not list StorageClasses: {error_reason(e)} (StorageClass checks skipped)",
        )

    try:
        raw_pvs = list_all(core_v1().list_persistent_volume)
        pvs = [build_pv_info(pv) for pv in raw_pvs if pv.metadata and pv.metadata.name]
        cluster.pv_by_name = {pv.name: pv for pv in pvs}
    except API_ERRORS as e:
        cluster.fetch_errors.append(
            f"could not list PersistentVolumes: {error_reason(e)} (PersistentVolume checks skipped)",
        )

    if include_events and cluster.pv_by_name:
        try:
            events = list_all(
                core_v1().list_event_for_all_namespaces,
                field_selector="type=Warning,involvedObject.kind=PersistentVolume",
            )
            attach_pv_events(cluster.pv_by_name, events)
        except API_ERRORS as e:
            cluster.fetch_errors.append(f"could not list PersistentVolume events: {error_reason(e)}")

    return cluster


# ---------------------------------------------------------------------------
# Namespaced data
# ---------------------------------------------------------------------------

def _group_items(items: Iterable[Any]) -> dict[str, list[Any]]:
    grouped: dict[str, list[Any]] = defaultdict(list)
    for item in items:
        if item.metadata and item.metadata.namespace:
            grouped[item.metadata.namespace].append(item)
    return dict(grouped)


def _group_names(pairs: Iterable[tuple[str, str]]) -> dict[str, set[str]]:
    grouped: dict[str, set[str]] = defaultdict(set)
    for namespace, name in pairs:
        grouped[namespace].add(name)
    return dict(grouped)


def _fetch_pvcs(namespace: str | None) -> dict[str, Any]:
    v1 = core_v1()
    if namespace is None:
        return _group_items(list_all(v1.list_persistent_volume_claim_for_all_namespaces))
    return _group_items(list_all(v1.list_namespaced_persistent_volume_claim, namespace))


def _fetch_pods(namespace: str | None) -> dict[str, Any]:
    v1 = core_v1()
    if namespace is None:
        return _group_items(list_all(v1.list_pod_for_all_namespaces))
    return _group_items(list_all(v1.list_namespaced_pod, namespace))


def _fetch_events(namespace: str | None) -> dict[str, Any]:
    v1 = core_v1()
    if namespace is None:
        return _group_items(list_all(v1.list_event_for_all_namespaces, field_selector="type=Warning"))
    return _group_items(list_all(v1.list_namespaced_event, namespace, field_selector="type=Warning"))


def _fetch_configmap_names(namespace: str | None) -> dict[str, Any]:
    v1 = core_v1()
    if namespace is None:
        return _group_names(list_metadata(v1.list_config_map_for_all_namespaces))
    return _group_names(list_metadata(v1.list_namespaced_config_map, namespace))


def _fetch_secret_names(namespace: str | None) -> dict[str, Any]:
    v1 = core_v1()
    if namespace is None:
        return _group_names(list_metadata(v1.list_secret_for_all_namespaces))
    return _group_names(list_metadata(v1.list_namespaced_secret, namespace))


def default_kinds(*, include_events: bool, include_pod_checks: bool) -> list[KindSpec]:
    kinds = [KindSpec("PersistentVolumeClaims", "pvcs", _fetch_pvcs, list)]
    if include_pod_checks:
        kinds.append(KindSpec("Pods", "pods", _fetch_pods, list))
    if include_events:
        kinds.append(KindSpec("Events", "events", _fetch_events, list))
    if include_pod_checks:
        kinds.append(KindSpec("ConfigMaps", "configmap_names", _fetch_configmap_names, set))
        kinds.append(KindSpec("Secrets", "secret_names", _fetch_secret_names, set))
    return kinds


@dataclass
class _KindResult:
    kind: KindSpec
    by_namespace: dict[str, Any]
    errors: dict[str, str]
    covered: set[str] | None  # None: all namespaces (cluster-wide list succeeded)


def _fetch_per_namespace(kind: KindSpec, namespaces: list[str]) -> _KindResult:
    def fetch_one(namespace: str) -> tuple[str, Any, str | None]:
        try:
            return namespace, kind.fetch(namespace).get(namespace, kind.empty()), None
        except API_ERRORS as e:
            return namespace, None, error_reason(e)

    result = _KindResult(kind, {}, {}, set(namespaces))
    with ThreadPoolExecutor(max_workers=_FALLBACK_WORKERS) as pool:
        for namespace, value, error in pool.map(fetch_one, namespaces):
            if error is None:
                result.by_namespace[namespace] = value
            else:
                result.errors[namespace] = error
    return result


def collect_namespace_data(
    namespace: str | None, kinds: list[KindSpec], *, list_namespaces: Callable[[], list[str]],
) -> list[NamespaceData]:
    """Raw data per namespace: only ``namespace`` if given, otherwise every
    namespace that has any of the listed objects."""
    results: list[_KindResult] = []
    seen: set[str] = set()
    fallback_namespaces: list[str] | None = None

    def get_fallback_namespaces(cause: Exception) -> list[str]:
        nonlocal fallback_namespaces
        if fallback_namespaces is None:
            try:
                fallback_namespaces = list_namespaces()
            except API_ERRORS as e:
                if not seen:
                    raise NamespaceListError(
                        f"cluster-wide list failed ({error_reason(cause)}) and "
                        f"namespaces could not be listed ({error_reason(e)})",
                    ) from e
                logger.debug("could not list namespaces (%s); using the ones seen so far", error_reason(e))
                fallback_namespaces = sorted(seen)
        return fallback_namespaces

    for kind in kinds:
        if namespace is not None:
            result = _fetch_per_namespace(kind, [namespace])
        else:
            try:
                result = _KindResult(kind, kind.fetch(None), {}, None)
            except API_ERRORS as e:
                logger.debug("cluster-wide list of %s failed (%s); listing per namespace", kind.label, error_reason(e))
                result = _fetch_per_namespace(kind, get_fallback_namespaces(e))
        results.append(result)
        seen.update(result.by_namespace, result.errors)

    names = [namespace] if namespace is not None else sorted(seen | set(fallback_namespaces or []))

    collected: list[NamespaceData] = []
    for name in names:
        data = NamespaceData(namespace=name)
        for result in results:
            if name in result.errors:
                data.fetch_errors.append(f"could not list {result.kind.label}: {result.errors[name]}")
            elif result.covered is not None and name not in result.covered:
                data.fetch_errors.append(f"{result.kind.label} not checked: namespace list unavailable")
            else:
                setattr(data, result.kind.attr, result.by_namespace.get(name, result.kind.empty()))
        collected.append(data)
    return collected
