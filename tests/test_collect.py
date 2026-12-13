from typing import Any

import pytest
from kubernetes.client.exceptions import ApiException

from kubernetes_volumes.collect import KindSpec, NamespaceListError, collect_namespace_data


def forbidden() -> ApiException:
    return ApiException(status=403, reason="Forbidden")


def fake_kind(attr: str, data: dict[str, Any], *, cluster_wide: bool = True,
              denied: frozenset[str] = frozenset()) -> KindSpec:
    def fetch(namespace: str | None) -> dict[str, Any]:
        if namespace is None:
            if not cluster_wide:
                raise forbidden()
            return data
        if namespace in denied:
            raise forbidden()
        return {namespace: data[namespace]} if namespace in data else {}
    return KindSpec(label=attr, attr=attr, fetch=fetch, empty=list)


def no_namespaces() -> list[str]:
    raise forbidden()


def test_cluster_wide_lists_fill_missing_namespaces_with_empty() -> None:
    kinds = [fake_kind("pvcs", {"a": ["pvc"]}), fake_kind("pods", {"b": ["pod"]})]
    result = {d.namespace: d for d in collect_namespace_data(None, kinds, list_namespaces=no_namespaces)}
    assert result["a"].pvcs == ["pvc"]
    assert result["a"].pods == []
    assert result["b"].pvcs == []
    assert result["b"].pods == ["pod"]
    assert result["a"].events is None  # kind not requested
    assert not result["a"].fetch_errors


def test_fallback_per_namespace_records_errors() -> None:
    kinds = [fake_kind("pvcs", {"a": ["pvc"]}, cluster_wide=False, denied=frozenset({"b"}))]
    result = {d.namespace: d for d in collect_namespace_data(None, kinds, list_namespaces=lambda: ["a", "b"])}
    assert result["a"].pvcs == ["pvc"]
    assert result["b"].pvcs is None
    assert result["b"].fetch_errors == ["could not list pvcs: Forbidden"]


def test_fallback_uses_namespaces_seen_when_namespace_list_is_denied() -> None:
    kinds = [fake_kind("pvcs", {"a": ["pvc"]}), fake_kind("pods", {"a": ["pod"]}, cluster_wide=False)]
    result = collect_namespace_data(None, kinds, list_namespaces=no_namespaces)
    assert [(d.namespace, d.pods) for d in result] == [("a", ["pod"])]


def test_no_way_to_find_namespaces_raises() -> None:
    kinds = [fake_kind("pvcs", {}, cluster_wide=False)]
    with pytest.raises(NamespaceListError):
        collect_namespace_data(None, kinds, list_namespaces=no_namespaces)


def test_single_namespace_never_lists_cluster_wide() -> None:
    kinds = [fake_kind("pvcs", {"a": ["pvc"]}, cluster_wide=False)]
    result = collect_namespace_data("a", kinds, list_namespaces=no_namespaces)
    assert [(d.namespace, d.pvcs) for d in result] == [("a", ["pvc"])]
