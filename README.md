# Content Jumpstart — Control Plane

The fleet's automated root: signup, subscription billing (all Stripe), the
customer/instance **registry**, the **warm pool**, the **claim**, custom-domain
promotion, plan changes, deprovisioning, and fleet schema migration.

**This is a separate repo from the product** (`../project/`). It holds
fleet-root credentials (every instance's database token, Render/Cloudflare/Stripe
keys) and must stay isolated — instances never contain control-plane secrets, and
the trust arrow points one way (control plane → instance).

See the specs in `../docs/`:

- `spec-control-plane.md` — the service (registry, claim, secrets/threat model)
- `spec-self-serve-01.md` — the full-isolation architecture + all decisions
- `spec-billing-01.md` — plans, credits, grants
- `spec-fleet-migrate.md` — Alembic + fleet-wide migration
- `spec-s01-1-provisioning-lib.md` — the `provisioning/` library below

## `provisioning/`

Non-interactive library that creates/tears down a fully-siloed tenant instance
(database + host service + subdomain + cert), with the database step behind a
provider interface so Supabase→Neon is a localized swap.

**Status: S-01.1a — interfaces + typed config/results/errors (skeleton, no
behavior).** Providers and orchestrators land in S-01.1b–f.

```
provisioning/
  config.py      PlatformConfig, SlotSpec, ServiceSpec
  types.py       DbProject, HostService, DnsRecord, DomainStatus, InstanceRecord, CertStatus
  errors.py      ProvisioningError(+ partial state), ProvisioningTimeout, ProvisioningStep
  interfaces.py  DatabaseProvider, HostProvider, DnsProvider  (typing.Protocol)
```

## Dev

```bash
cd control-plane
pytest            # skeleton tests
ruff check .
black --check .
mypy provisioning
```
