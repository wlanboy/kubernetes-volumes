"""Kubernetes bootstrap and API helpers: config loading, one shared API client,
paginated list calls and metadata-only listing."""
from __future__ import annotations

import functools
import json
import logging
from collections.abc import Callable
from typing import Any, cast

import urllib3
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

logger = logging.getLogger(__name__)

# Per-request timeout (seconds) for every Kubernetes API call. Without this, a
# misbehaving apiserver blocks the underlying HTTP call forever: the generated
# client only wraps SSL errors into ApiException, so a read timeout otherwise
# never surfaces at all.
REQUEST_TIMEOUT = 30

# Items per list request. Large clusters can hold tens of thousands of Pods or
# Events; fetching them in pages keeps single responses (and apiserver memory)
# bounded.
PAGE_SIZE = 500

# Errors an API call can raise that callers treat as "data not available".
API_ERRORS: tuple[type[Exception], ...] = (ApiException, urllib3.exceptions.HTTPError)

# Ask the apiserver for object metadata only. The trailing plain JSON is a
# fallback for servers that don't support the conversion; the item shape
# ("metadata.name"/"metadata.namespace") is the same either way.
_METADATA_ONLY_ACCEPT = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1,application/json"


def load_config(*, verify_ssl: bool = True) -> None:
    """Load kubeconfig (in-cluster first, then local ~/.kube/config).

    If ``verify_ssl`` is False, TLS certificate verification is disabled for
    all subsequent API calls (equivalent to ``kubectl``/``oc``
    ``--insecure-skip-tls-verify``) — useful against clusters with
    self-signed certificates.
    """
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()

    # Retrying a request that failed because the apiserver itself is stuck
    # just multiplies REQUEST_TIMEOUT by the retry count instead of helping —
    # one attempt per call is enough given callers already treat a timeout as
    # "no data available" and move on.
    cfg = client.Configuration.get_default_copy()
    cfg.retries = 0  # pyright: ignore[reportAttributeAccessIssue]  # stub types this as None-only
    if not verify_ssl:
        cfg.verify_ssl = False
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    client.Configuration.set_default(cfg)
    _api_client.cache_clear()


@functools.cache
def _api_client() -> client.ApiClient:
    # Every *Api() constructed without an explicit client builds its own
    # ApiClient and with it its own connection pool, so each call would pay
    # for a fresh TCP/TLS handshake. One shared client reuses connections.
    return client.ApiClient()


def core_v1() -> client.CoreV1Api:
    return client.CoreV1Api(_api_client())


def storage_v1() -> client.StorageV1Api:
    return client.StorageV1Api(_api_client())


def error_reason(e: Exception) -> str:
    """Short, human-readable description of an API failure. ApiException.reason
    is a concise HTTP reason phrase ("Forbidden", "Too Many Requests"); str(e)
    on the exception itself would dump the full response headers and body."""
    return getattr(e, "reason", None) or str(e)


def is_forbidden(e: Exception) -> bool:
    return isinstance(e, ApiException) and e.status in (401, 403)


def list_all(list_fn: Callable[..., Any], *args: Any, **kwargs: Any) -> list[Any]:
    """Call a generated ``list_*`` method page by page and return all items."""
    items: list[Any] = []
    token: str | None = None
    while True:
        page = list_fn(
            *args, limit=PAGE_SIZE, _continue=token, _request_timeout=REQUEST_TIMEOUT, **kwargs,
        )
        items.extend(page.items or [])
        token = page.metadata._continue if page.metadata else None
        if not token:
            return items


def list_metadata(list_fn: Callable[..., Any], *args: Any, **kwargs: Any) -> list[tuple[str, str]]:
    """Like ``list_all``, but fetch only object metadata and return
    ``(namespace, name)`` pairs. Used for Secrets and ConfigMaps, where only
    the names matter: a regular list would transfer (and keep in memory)
    every Secret's contents."""
    result: list[tuple[str, str]] = []
    token: str | None = None
    while True:
        response = list_fn(
            *args, limit=PAGE_SIZE, _continue=token, _request_timeout=REQUEST_TIMEOUT,
            _preload_content=False, _headers={"Accept": _METADATA_ONLY_ACCEPT}, **kwargs,
        )
        body = cast(dict[str, Any], json.loads(response.data))
        for item in body.get("items") or []:
            meta = item.get("metadata") or {}
            if meta.get("name"):
                result.append((meta.get("namespace") or "", meta["name"]))
        token = (body.get("metadata") or {}).get("continue")
        if not token:
            return result


def get_namespaces() -> list[str]:
    namespaces = list_all(core_v1().list_namespace)
    return [ns.metadata.name for ns in namespaces if ns.metadata and ns.metadata.name]
