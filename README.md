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
  interfaces.py  DatabaseProvider, HostProvider, DnsProvider, StorageProvider  (typing.Protocol)
  storage.py     SupabaseStorageProvider: per-instance bucket + scoped login
```

## Shared file storage (instance BUGS #344)

New instances keep deliverables and media in **one shared Supabase project**
(`content-jumpstart-storage`). Each instance gets a private bucket named after
its slot, plus its own Supabase Auth login whose `app_metadata` names that bucket.
Storage policies confine each login to its own bucket. **The project's service
key stays in the control plane; instances never receive it.** A leaked instance
credential reaches one tenant's files, and deleting that login revokes it.

- Control-plane env: `STORAGE_SUPABASE_URL`, `STORAGE_SUPABASE_SERVICE_KEY`,
  `STORAGE_SUPABASE_ANON_KEY`. Set all three or none. With none set, instances
  keep files on local disk, which a redeploy wipes.
- Instance env (set at provisioning): `SUPABASE_URL`, `SUPABASE_ANON_KEY`,
  `SUPABASE_STORAGE_EMAIL`, `SUPABASE_STORAGE_PASSWORD`,
  `DELIVERABLE_STORAGE_BUCKET`, `MEDIA_STORAGE_BUCKET`.
- One-time project setup: apply `provisioning/shared_storage_setup.sql` (the
  policies and the `keepalive()` function) and turn public sign-ups off (auth
  `disable_signup: true`).
- Keep-alive: the project is on the free plan, which pauses after about a week idle.
  `.github/workflows/storage-keepalive.yml` calls `keepalive()` every 3 days with the
  publishable key (repo secret `STORAGE_KEEPALIVE_PUBLISHABLE_KEY`). The repo is public,
  so GitHub disables the schedule after 60 days without repo activity; a paid plan
  removes the need for it.
- After changing either of those, or `provisioning/storage.py`, run
  `python scripts/verify_shared_storage.py` with the three control-plane vars
  set. It provisions two throwaway instances, proves that neither can reach the
  other's files, and tears both down.

## Billing: one Stripe webhook, top-ups through here (BUGS #371)

- Stripe allows 16 webhook destinations per account, so there is exactly one:
  `POST /webhooks/stripe` on this service. Instances get no webhook secret, which
  keeps their own Stripe checkout off (instance BUGS #370).
- Instances start checkouts here (`/checkout/topup`, `/checkout/subscription`) with
  the per-org token written into their `instance_config` at claim. Top-ups come in
  100 / 500 / 1,000 / 2,500 credits at $1 each (`checkout.TOPUP_AMOUNTS`).
- An org's Stripe customer is created on its first checkout and saved, because every
  webhook finds the org by customer id. Buyers return to
  `https://<workspace>/dashboard/settings?tab=credits&checkout=success|cancelled`.
- Instances learn this service's address as `CONTROL_PLANE_URL`, from
  `CONTROL_PLANE_PUBLIC_URL` or else Render's `RENDER_EXTERNAL_URL`.

## Dev

```bash
cd control-plane
pytest            # skeleton tests
ruff check .
black --check .
mypy provisioning
```
