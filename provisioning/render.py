"""Render implementation of :class:`~provisioning.interfaces.HostProvider`.

Lifts the create-service / set-env / deploy / delete logic from
``provision_customer.py``, adds a deploy-status **health-gate**, and (S-01.1c)
attaches a custom domain + waits for its TLS cert. Render specifics (the API
host, the ``{"service": …}`` / ``{"customDomain": …}`` response envelopes,
deploy + verification statuses) are contained here.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import requests

from provisioning._http import request_or_raise
from provisioning.config import ServiceSpec
from provisioning.errors import ProvisioningError, ProvisioningStep, ProvisioningTimeout
from provisioning.types import CertStatus, DomainStatus, HostService

_API = "https://api.render.com/v1"
_LIVE = "live"
_TERMINAL_FAILURES = frozenset(
    {"build_failed", "update_failed", "canceled", "deactivated", "pre_deploy_failed"}
)
_POLL_INTERVAL = 10.0

logger = logging.getLogger(__name__)


def _cert_status(domain: dict[str, Any]) -> CertStatus:
    """Map a Render custom-domain object to a :class:`CertStatus`.

    Render verifies DNS then auto-issues the cert, so ``verificationStatus ==
    "verified"`` means the cert is issued and served.
    """
    verification = str(domain.get("verificationStatus", "")).lower()
    if verification == "verified":
        return CertStatus.ISSUED
    return CertStatus.VERIFYING if verification else CertStatus.PENDING


class RenderHostProvider:
    """Creates and manages Render web services that run tenant instances."""

    def __init__(
        self,
        api_key: str,
        workspace_id: str,
        *,
        http_timeout: float = 30.0,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._workspace = workspace_id
        self._http_timeout = http_timeout
        self._sleep = sleep
        self._clock = clock
        self._session = session or requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
        )

    def create_service(self, spec: ServiceSpec) -> HostService:
        payload = {
            "type": "web_service",
            "name": spec.name,
            "ownerId": self._workspace,
            "repo": spec.repo,
            "branch": spec.branch,
            "autoDeploy": "yes",
            "envVars": [{"key": k, "value": v} for k, v in spec.env_vars.items()],
            "serviceDetails": {
                "env": "docker",
                "plan": spec.plan,
                "region": spec.region,
                "dockerfilePath": spec.dockerfile_path,
                "dockerContext": ".",
                "healthCheckPath": spec.health_check_path,
            },
        }
        resp = request_or_raise(
            self._session,
            "POST",
            f"{_API}/services",
            ProvisioningStep.CREATE_SERVICE,
            f"create service {spec.name}",
            timeout=self._http_timeout,
            json=payload,
        )
        data = resp.json()
        # Render wraps the created service: {"service": {...}, "deployId": ...}
        service = data.get("service", data)
        service_id = str(service["id"])
        url = str(service.get("serviceDetails", {}).get("url", ""))
        logger.info("render service created id=%s", service_id)
        return HostService(
            service_id=service_id, url=url, dashboard_url=service.get("dashboardUrl")
        )

    def set_env_var(self, service_id: str, key: str, value: str) -> None:
        request_or_raise(
            self._session,
            "PUT",
            f"{_API}/services/{service_id}/env-vars/{key}",
            ProvisioningStep.CREATE_SERVICE,
            f"set env {key} on {service_id}",
            timeout=self._http_timeout,
            json={"value": value},
        )

    def trigger_deploy(self, service_id: str) -> None:
        request_or_raise(
            self._session,
            "POST",
            f"{_API}/services/{service_id}/deploys",
            ProvisioningStep.CREATE_SERVICE,
            f"deploy {service_id}",
            timeout=self._http_timeout,
            json={},
        )

    def _latest_deploy_status(self, service_id: str) -> str:
        resp = request_or_raise(
            self._session,
            "GET",
            f"{_API}/services/{service_id}/deploys?limit=1",
            ProvisioningStep.WAIT_HEALTHY,
            f"poll deploy {service_id}",
            timeout=self._http_timeout,
        )
        items = resp.json()
        if not items:
            return "unknown"
        # Render returns [{"deploy": {...}, "cursor": …}]
        first = items[0]
        deploy = first.get("deploy", first)
        return str(deploy.get("status", "unknown"))

    def wait_healthy(self, service_id: str, health_path: str, timeout: float) -> None:
        # Render gates a deploy to "live" only after the service's configured
        # healthCheckPath passes, so deploy==live ⇒ healthy. (`health_path` is
        # set at create time; kept in the signature for interface symmetry.)
        deadline = self._clock() + timeout
        while True:
            status = self._latest_deploy_status(service_id)
            if status == _LIVE:
                logger.info("render service live id=%s", service_id)
                return
            if status in _TERMINAL_FAILURES:
                raise ProvisioningError(
                    ProvisioningStep.WAIT_HEALTHY,
                    f"deploy for {service_id} failed (status {status})",
                )
            if self._clock() >= deadline:
                raise ProvisioningTimeout(
                    ProvisioningStep.WAIT_HEALTHY,
                    f"service {service_id} not live after {timeout:.0f}s (last status {status})",
                )
            self._sleep(_POLL_INTERVAL)

    def add_custom_domain(self, service_id: str, fqdn: str) -> DomainStatus:
        resp = request_or_raise(
            self._session,
            "POST",
            f"{_API}/services/{service_id}/custom-domains",
            ProvisioningStep.ADD_DOMAIN,
            f"add domain {fqdn}",
            timeout=self._http_timeout,
            json={"name": fqdn},
        )
        data = resp.json()
        domain = data.get("customDomain", data)  # Render may wrap the object
        logger.info("render custom domain added service=%s fqdn=%s", service_id, fqdn)
        return DomainStatus(fqdn=fqdn, cert_status=_cert_status(domain))

    def _domain_cert_status(self, service_id: str, fqdn: str) -> CertStatus:
        resp = request_or_raise(
            self._session,
            "GET",
            f"{_API}/services/{service_id}/custom-domains",
            ProvisioningStep.WAIT_CERT,
            f"poll domain {fqdn}",
            timeout=self._http_timeout,
        )
        for item in resp.json():
            domain = item.get("customDomain", item)
            if domain.get("name") == fqdn:
                return _cert_status(domain)
        return CertStatus.PENDING  # not listed yet

    def wait_cert(self, service_id: str, fqdn: str, timeout: float) -> None:
        # Render issues/serves the TLS cert once it verifies the custom domain's
        # DNS points to the service (spec §6.1). "verified" ⇒ cert issued.
        deadline = self._clock() + timeout
        while True:
            status = self._domain_cert_status(service_id, fqdn)
            if status is CertStatus.ISSUED:
                logger.info("render cert issued service=%s fqdn=%s", service_id, fqdn)
                return
            if self._clock() >= deadline:
                raise ProvisioningTimeout(
                    ProvisioningStep.WAIT_CERT,
                    f"cert for {fqdn} not issued after {timeout:.0f}s (status {status.value})",
                )
            self._sleep(_POLL_INTERVAL)

    def delete_service(self, service_id: str) -> None:
        request_or_raise(
            self._session,
            "DELETE",
            f"{_API}/services/{service_id}",
            ProvisioningStep.DELETE_SERVICE,
            f"delete service {service_id}",
            timeout=self._http_timeout,
        )
        logger.info("render service deleted id=%s", service_id)
