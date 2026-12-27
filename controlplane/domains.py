"""Custom-domain promotion (CP-f): attach a custom domain and flip canonical (Q2).

Runs asynchronously AFTER claim, off the instant-signup path: register the custom
domain on the slot's host service, wait for its TLS cert, then promote it to
canonical (the wildcard subdomain becomes a redirect). Because it's off the
critical path, updating the instance's ``canonical_domain`` config here is fine
even if it costs a redeploy.

Composes the Render domain methods (S-01.1c: ``add_custom_domain`` / ``wait_cert``)
with registry domain tracking and the instance-writer. ``host`` and ``writer`` are
injected so this composes without live providers / a live instance DB.
"""

from __future__ import annotations

from controlplane.instance_writer import InstanceWriter
from controlplane.registry import RegistryService
from provisioning.interfaces import HostProvider

_CERT_TIMEOUT = 300.0


def promote_custom_domain(
    registry: RegistryService,
    instance_id: str,
    fqdn: str,
    *,
    host: HostProvider,
    writer: InstanceWriter,
    kind: str = "custom_customer",
    cert_timeout: float = _CERT_TIMEOUT,
) -> None:
    """Attach ``fqdn`` to the slot, wait for its cert, point the instance's
    ``APP_BASE_URL`` / ``CORS_ORIGINS`` at it (redeploying), and make it canonical.

    On cert timeout/failure the domain row stays non-canonical (the wildcard
    subdomain remains the live canonical) and the error propagates — the caller
    retries; the wildcard keeps serving meanwhile.
    """
    inst = registry.get_instance(instance_id)
    if not inst.render_service_id:
        raise ValueError(f"instance {instance_id} has no render service")

    status = host.add_custom_domain(inst.render_service_id, fqdn)
    domain = registry.create_domain(instance_id, fqdn, kind, status.cert_status.value)

    host.wait_cert(inst.render_service_id, fqdn, cert_timeout)  # raises on timeout

    # Email links and CORS follow the new canonical host. The old subdomain stays an
    # allowed origin: it becomes a redirect, and sessions open on it keep working. Env
    # changes apply only on a deploy. All of this runs BEFORE the domain is marked
    # canonical, so a failure here leaves the promotion retryable.
    origins = [f"https://{fqdn}"]
    if inst.subdomain_fqdn and inst.subdomain_fqdn != fqdn:
        origins.append(f"https://{inst.subdomain_fqdn}")
    host.set_env_var(inst.render_service_id, "APP_BASE_URL", f"https://{fqdn}")
    host.set_env_var(inst.render_service_id, "CORS_ORIGINS", ",".join(origins))
    host.trigger_deploy(inst.render_service_id)

    registry.mark_domain_canonical(domain.id)  # cert issued + canonical + verified_at
    writer.set_instance_config("canonical_domain", fqdn)
    registry.record_event("promote_canonical", instance_id=instance_id, detail={"fqdn": fqdn})
