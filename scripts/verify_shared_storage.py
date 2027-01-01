"""Live check that instances in the shared storage project cannot reach each other.

Run by an operator against the real shared project, after applying
``provisioning/shared_storage_setup.sql`` and after any change to it or to
``provisioning/storage.py``. Reads the control plane's own settings:

    STORAGE_SUPABASE_URL  STORAGE_SUPABASE_SERVICE_KEY  STORAGE_SUPABASE_ANON_KEY

It provisions two throwaway instances (bucket + scoped login) with the real
provider, signs in as each exactly as the app does, checks that each can use its
own bucket and cannot read (even from a warm CDN cache), list, sign, write,
overwrite or delete the other's,
then tears both down with the provider's own teardown. Prints no secrets.
Exit status 0 only when every check passes.
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from provisioning.storage import SupabaseStorageProvider  # noqa: E402

_T = (5, 30)


def _login(base: str, anon: str, env: dict[str, str]) -> dict[str, str]:
    resp = requests.post(
        f"{base}/auth/v1/token?grant_type=password",
        headers={"apikey": anon},
        json={"email": env["SUPABASE_STORAGE_EMAIL"], "password": env["SUPABASE_STORAGE_PASSWORD"]},
        timeout=_T,
    )
    resp.raise_for_status()
    return {"apikey": anon, "Authorization": f"Bearer {resp.json()['access_token']}"}


def main() -> int:
    base = os.environ["STORAGE_SUPABASE_URL"].rstrip("/")
    anon = os.environ["STORAGE_SUPABASE_ANON_KEY"]
    provider = SupabaseStorageProvider(base, os.environ["STORAGE_SUPABASE_SERVICE_KEY"], anon)
    run = uuid.uuid4().hex[:8]
    a, b = f"verify-{run}-a", f"verify-{run}-b"
    failures: list[str] = []

    def check(label: str, ok: bool, resp: requests.Response | None = None) -> None:
        detail = f" [{resp.status_code} {resp.text[:80]!r}]" if resp is not None else ""
        print(f"{'PASS' if ok else 'FAIL'}  {label}{detail}")
        if not ok:
            failures.append(label)

    buckets: list[str] = []
    logins: list[str] = []
    try:
        envs = {}
        for slot in (a, b):
            provider.create_bucket(slot)
            buckets.append(slot)
            envs[slot] = provider.create_instance_credentials(slot, slot)
            logins.append(slot)
        check(
            "instances get no service key",
            all("SUPABASE_SERVICE_KEY" not in e for e in envs.values()),
        )
        ha, hb = _login(base, anon, envs[a]), _login(base, anon, envs[b])
        obj = f"{base}/storage/v1/object"

        def up(h: dict[str, str], bucket: str, key: str, data: bytes) -> requests.Response:
            return requests.post(
                f"{obj}/{bucket}/{key}",
                headers={**h, "Content-Type": "text/plain", "x-upsert": "true"},
                data=data,
                timeout=_T,
            )

        r = up(ha, a, "deliverables/c/x.txt", b"A-data")
        check("A writes its own bucket", r.ok, r)
        r = up(hb, b, "deliverables/c/y.txt", b"B-data")
        check("B writes its own bucket", r.ok, r)
        r = requests.get(f"{obj}/{a}/deliverables/c/x.txt", headers=ha, timeout=_T)
        check("A reads its own file", r.ok and r.content == b"A-data", r)
        r = requests.post(
            f"{obj}/sign/{a}/deliverables/c/x.txt", headers=ha, json={"expiresIn": 60}, timeout=_T
        )
        check("A signs its own file", r.ok, r)
        r = requests.post(
            f"{obj}/list/{a}",
            headers=ha,
            json={"prefix": "deliverables/c", "limit": 10},
            timeout=_T,
        )
        check("A lists its own bucket", r.ok and len(r.json()) == 1, r)

        # B reads its own file first: Supabase's CDN caches authenticated downloads
        # (keyed on Authorization + apikey), so a cache that ignored the caller
        # would now hand B's bytes to anyone asking for the same URL.
        for _ in range(3):
            requests.get(f"{obj}/{b}/deliverables/c/y.txt", headers=hb, timeout=_T)
        r = requests.get(f"{obj}/{b}/deliverables/c/y.txt", headers=ha, timeout=_T)
        check("A cannot read B", not r.ok, r)
        r = requests.get(f"{obj}/{b}/deliverables/c/y.txt", timeout=_T)
        check("no credential reads nothing (warm cache)", not r.ok, r)
        r = requests.post(
            f"{obj}/sign/{b}/deliverables/c/y.txt", headers=ha, json={"expiresIn": 60}, timeout=_T
        )
        check("A cannot sign B", not r.ok, r)
        r = requests.post(
            f"{obj}/list/{b}",
            headers=ha,
            json={"prefix": "deliverables/c", "limit": 10},
            timeout=_T,
        )
        check("A cannot list B", r.ok and r.json() == [] or not r.ok, r)
        r = up(ha, b, "deliverables/c/evil.txt", b"x")
        check("A cannot write into B", not r.ok, r)
        r = up(ha, b, "deliverables/c/y.txt", b"x")
        check("A cannot overwrite B", not r.ok, r)
        r = requests.delete(
            f"{obj}/{b}", headers=ha, json={"prefixes": ["deliverables/c/y.txt"]}, timeout=_T
        )
        check("A's delete in B removes nothing", not r.ok or r.json() == [], r)
        r = requests.post(f"{base}/storage/v1/bucket/{b}/empty", headers=ha, timeout=_T)
        check("A cannot empty B", not r.ok, r)
        r = requests.post(
            f"{base}/storage/v1/bucket",
            headers=ha,
            json={"id": f"verify-{run}-evil", "name": f"verify-{run}-evil"},
            timeout=_T,
        )
        check("A cannot create buckets", not r.ok, r)
        r = requests.put(
            f"{base}/auth/v1/user",
            headers=ha,
            json={"app_metadata": {"storage_bucket": b}},
            timeout=_T,
        )
        check("A cannot repoint its login", not r.ok, r)
        r = requests.get(
            f"{obj}/{b}/deliverables/c/y.txt",
            headers={"apikey": anon, "Authorization": f"Bearer {anon}"},
            timeout=_T,
        )
        check("the anon key alone reads nothing", not r.ok, r)
        r = requests.post(
            f"{base}/auth/v1/signup",
            headers={"apikey": anon},
            json={"email": f"verify-{run}@storage.invalid", "password": uuid.uuid4().hex},
            timeout=_T,
        )
        check("public sign-ups are off", not r.ok, r)
        r = requests.get(f"{obj}/{b}/deliverables/c/y.txt", headers=hb, timeout=_T)
        check("B's file is untouched", r.ok and r.content == b"B-data", r)
    finally:
        # Every owned resource gets its cleanup even if another's fails; files
        # first, then the login (as the reaper does).
        leftovers: list[str] = []
        for slot in buckets:
            try:
                provider.delete_bucket(slot)
            except Exception as exc:  # noqa: BLE001 - report, keep cleaning
                leftovers.append(f"bucket {slot}: {exc}")
        for slot in logins:
            try:
                provider.delete_instance_credentials(slot)
            except Exception as exc:  # noqa: BLE001 - report, keep cleaning
                leftovers.append(f"login {slot}: {exc}")
        for item in leftovers:
            print(f"LEFT BEHIND  {item}")
        if buckets:
            key = os.environ["STORAGE_SUPABASE_SERVICE_KEY"]
            r = requests.get(
                f"{base}/storage/v1/bucket",
                headers={"apikey": key, "Authorization": f"Bearer {key}"},
                timeout=_T,
            )
            left = (
                [x["id"] for x in r.json() if x["id"].startswith(f"verify-{run}")]
                if r.ok
                else ["?"]
            )
            check("teardown removed every bucket and login", left == [] and not leftovers, r)
    print(f"\n{'OK' if not failures else f'{len(failures)} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
