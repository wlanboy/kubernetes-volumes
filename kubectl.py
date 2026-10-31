"""Kubernetes bootstrap and shared helpers: config loading, namespace listing."""
from __future__ import annotations

import logging
from typing import cast

import urllib3
from kubernetes import client, config
from kubernetes.client import V1NamespaceList

logger = logging.getLogger(__name__)

# Per-request timeout (seconds) for every Kubernetes API call. Without this, a
# misbehaving apiserver blocks the underlying HTTP call forever: the generated
# client only wraps SSL errors into ApiException, so a read timeout otherwise
# never surfaces at all.
_REQUEST_TIMEOUT = 30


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
    # just multiplies _REQUEST_TIMEOUT by the retry count instead of helping —
    # one attempt per call is enough given callers already treat a timeout as
    # "no data available" and move on.
    cfg = client.Configuration.get_default_copy()
    cfg.retries = 0  # pyright: ignore[reportAttributeAccessIssue]  # stub types this as None-only
    if not verify_ssl:
        cfg.verify_ssl = False
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    client.Configuration.set_default(cfg)


def get_namespaces() -> list[str]:
    v1 = client.CoreV1Api()
    ns_list = cast(V1NamespaceList, v1.list_namespace(_request_timeout=_REQUEST_TIMEOUT))
    return [ns.metadata.name for ns in (ns_list.items or []) if ns.metadata and ns.metadata.name]


def _error_reason(e: Exception) -> str:
    """Short, human-readable description of an API failure. ApiException.reason
    is a concise HTTP reason phrase ("Forbidden", "Too Many Requests"); str(e)
    on the exception itself would dump the full response headers and body."""
    return getattr(e, "reason", None) or str(e)
