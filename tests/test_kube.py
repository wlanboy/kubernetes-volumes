import json
from types import SimpleNamespace
from typing import Any

from kubernetes.client import V1ListMeta

from kubernetes_volumes.kube import list_all, list_metadata


def test_list_all_follows_continue_tokens() -> None:
    pages = {None: (["a", "b"], "t1"), "t1": (["c"], None)}
    calls: list[dict[str, Any]] = []

    def list_fn(*args: Any, **kwargs: Any) -> SimpleNamespace:
        calls.append(kwargs)
        items, token = pages[kwargs["_continue"]]
        return SimpleNamespace(items=items, metadata=V1ListMeta(_continue=token))

    assert list_all(list_fn, "ns") == ["a", "b", "c"]
    assert [c["_continue"] for c in calls] == [None, "t1"]
    assert all(c["limit"] and c["_request_timeout"] for c in calls)


def test_list_metadata_requests_partial_objects_and_paginates() -> None:
    pages = {
        None: {"metadata": {"continue": "t1"}, "items": [{"metadata": {"name": "s1", "namespace": "a"}}]},
        "t1": {"metadata": {}, "items": [{"metadata": {"name": "s2", "namespace": "b"}}, {"metadata": {}}]},
    }
    headers: list[dict[str, str]] = []

    def list_fn(**kwargs: Any) -> SimpleNamespace:
        headers.append(kwargs["_headers"])
        assert kwargs["_preload_content"] is False
        return SimpleNamespace(data=json.dumps(pages[kwargs["_continue"]]).encode())

    assert list_metadata(list_fn) == [("a", "s1"), ("b", "s2")]
    assert all("PartialObjectMetadataList" in h["Accept"] for h in headers)
