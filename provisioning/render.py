"""Render implementation of :class:`~provisioning.interfaces.HostProvider`.

Lifts the create-service / set-env / deploy / delete logic from
``provision_customer.py`` and adds a deploy-status **health-gate**. Render
specifics (the API host, the ``{"service": …}`` response envelope, deploy
statuses) are contained here.

Scope note: ``add_custom_domain`` and ``wait_cert`` are implemented in **S-01.1c**
alongside the Cloudflare DNS provider (they are one unit of work: create the
subdomain record, attach the domain, wait for the cert). They raise
``NotImplementedError`` here so the class still satisfies the ``HostProvider``
Protocol.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

import requests

from provisioning._http import request_or_raise
from provisioning.config import ServiceSpec
from provisioning.errors import ProvisioningError, ProvisioningStep, ProvisioningTimeout
from provisioning.types import DomainStatus, HostService

_API = "https://api.render.com/v1"
_LIVE = "live"
_TERMINAL_FAILURES = frozenset(
    {"build_failed", "update_failed", "canceled", "deactivated", "pre_deploy_failed"}
)
_POLL_INTERVAL = 10.0

logger = logging.getLogger(__name__)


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
        raise NotImplementedError("add_custom_domain lands in S-01.1c (with CloudflareDnsProvider)")

    def wait_cert(self, service_id: str, fqdn: str, timeout: float) -> None:
        raise NotImplementedError("wait_cert lands in S-01.1c")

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
