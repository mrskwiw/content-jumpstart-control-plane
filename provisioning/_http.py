"""Shared HTTP helper for provider implementations.

Translates transport/HTTP failures into typed :class:`ProvisioningError` **without
leaking secrets**: request auth headers and bodies are never included in error
text — only the provider's own response body, truncated.
"""

from __future__ import annotations

from typing import Any

import requests

from provisioning.errors import ProvisioningError, ProvisioningStep

_MAX_BODY = 500


def request_or_raise(
    session: requests.Session,
    method: str,
    url: str,
    step: ProvisioningStep,
    action: str,
    *,
    timeout: float,
    **kwargs: Any,
) -> requests.Response:
    """Perform an HTTP request, raising ``ProvisioningError`` on transport or HTTP failure.

    Args:
        session: the provider's authenticated session.
        method/url: the request.
        step: which provisioning step this call belongs to (for error attribution).
        action: short human description (e.g. ``"create project acme"``) — no secrets.
        timeout: per-request timeout in seconds.
    """
    try:
        resp = session.request(method, url, timeout=timeout, **kwargs)
    except requests.RequestException as exc:
        raise ProvisioningError(step, f"{action}: {type(exc).__name__}", cause=exc) from exc
    if not resp.ok:
        body = (resp.text or "")[:_MAX_BODY]
        raise ProvisioningError(step, f"{action}: HTTP {resp.status_code} {body}".rstrip())
    return resp
