"""Cloudflare implementation of :class:`~provisioning.interfaces.DnsProvider`.

Manages the per-slot subdomain CNAME under the wildcard zone (e.g.
``slot-<id>.app.content-jumpstart.com`` → the slot's ``*.onrender.com`` host).
Records are created **DNS-only (not proxied)** on purpose: Render must see the
CNAME resolve directly to it to run ACME validation and issue/serve the TLS cert
(the "Render owns TLS" model, spec §6.1). Proxying would put Cloudflare's edge in
front of Render's ACME challenge.

Cloudflare's API always wraps responses in ``{"success", "errors", "result"}`` —
a 2xx with ``success:false`` is still a failure, so we check the envelope on top
of the HTTP status.
"""

from __future__ import annotations

import logging
from typing import Any

import requests

from provisioning._http import request_or_raise
from provisioning.errors import ProvisioningError, ProvisioningStep
from provisioning.types import DnsRecord

_API = "https://api.cloudflare.com/client/v4"

logger = logging.getLogger(__name__)


class CloudflareDnsProvider:
    """Creates/deletes DNS records for slot subdomains in one Cloudflare zone."""

    def __init__(
        self,
        api_token: str,
        zone_id: str,
        *,
        proxied: bool = False,
        http_timeout: float = 30.0,
        session: requests.Session | None = None,
    ) -> None:
        self._zone = zone_id
        self._proxied = proxied
        self._http_timeout = http_timeout
        self._session = session or requests.Session()
        self._session.headers.update(
            {"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"}
        )

    def create_cname(self, subdomain_fqdn: str, target: str) -> DnsRecord:
        resp = request_or_raise(
            self._session,
            "POST",
            f"{_API}/zones/{self._zone}/dns_records",
            ProvisioningStep.CREATE_DNS,
            f"create CNAME {subdomain_fqdn}",
            timeout=self._http_timeout,
            json={
                "type": "CNAME",
                "name": subdomain_fqdn,
                "content": target,
                "ttl": 1,  # 1 = automatic
                "proxied": self._proxied,
            },
        )
        data = self._require_success(
            resp.json(), ProvisioningStep.CREATE_DNS, f"create CNAME {subdomain_fqdn}"
        )
        record_id = str(data["result"]["id"])
        logger.info("cloudflare CNAME created id=%s name=%s", record_id, subdomain_fqdn)
        return DnsRecord(record_id=record_id, fqdn=subdomain_fqdn, target=target)

    def delete_record(self, record_id: str) -> None:
        resp = request_or_raise(
            self._session,
            "DELETE",
            f"{_API}/zones/{self._zone}/dns_records/{record_id}",
            ProvisioningStep.DELETE_DNS,
            f"delete DNS record {record_id}",
            timeout=self._http_timeout,
        )
        self._require_success(
            resp.json(), ProvisioningStep.DELETE_DNS, f"delete DNS record {record_id}"
        )
        logger.info("cloudflare DNS record deleted id=%s", record_id)

    @staticmethod
    def _require_success(
        data: dict[str, Any], step: ProvisioningStep, action: str
    ) -> dict[str, Any]:
        """Cloudflare returns ``success:false`` with an ``errors`` list on failure."""
        if not data.get("success", False):
            raise ProvisioningError(step, f"{action}: cloudflare error {data.get('errors', [])}")
        return data
