"""Control-plane FastAPI application (skeleton, CP-a).

Signup / billing webhooks / claim / fleet ops endpoints land in later CP-*
sub-tasks (spec-control-plane.md §10). For now: a health check so the service is
deployable and monitorable.
"""

from __future__ import annotations

from fastapi import FastAPI

app = FastAPI(title="Content Jumpstart Control Plane", version="0.1.0")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
