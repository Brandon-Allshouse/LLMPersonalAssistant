"""Docker proxy: the only thing in Alfred that touches the Docker socket (spec sections 8 and 10.6).

The raw socket is root-equivalent, so no Alfred component gets it. This tiny
service holds it and exposes **four fixed operations**, nothing passed through:

* ``GET  /containers``           Alfred's own containers (compose project ``alfred``): name, state, health.
* ``GET  /disk``                 Image and build-cache disk use (for "prune" decisions).
* ``POST /restart/{service}``    Restart one of Alfred's own services (never itself or the orchestrator).
* ``POST /prune-images``         Remove *dangling* images (untagged leftovers) and unused build cache.
                                 Docker does this machine-wide, not per project.

It sits on the internal ``net_docker`` network shared only with the
orchestrator, and every route except ``/health`` needs the generated
``DOCKER_PROXY_TOKEN``. Agents can't reach it; the caretaker gets container
status from Alfred, not from here.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
from typing import Any

import httpx
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse

log = logging.getLogger("alfred.dockerproxy")

PROJECT = "alfred"
SERVICE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
# Restarting these would cut Alfred off mid-request or remove the proxy itself.
NEVER_RESTART = frozenset({"orchestrator", "docker-proxy"})
DOCKER = "http://docker"   # host part is ignored over the unix socket
PRUNE_TIMEOUT_S = 600


def _project_filter() -> str:
    return json.dumps({"label": [f"com.docker.compose.project={PROJECT}"]})


def _health(status: str) -> str | None:
    """'Up 3 hours (healthy)' -> 'healthy'; no healthcheck -> None."""
    m = re.search(r"\((healthy|unhealthy|health: starting)\)", status)
    return m.group(1).replace("health: ", "") if m else None


def summarize(containers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Docker's container list -> the few fields Alfred needs (no env, mounts or IDs)."""
    out = []
    for c in containers:
        labels = c.get("Labels") or {}
        if labels.get("com.docker.compose.project") != PROJECT or labels.get("com.docker.compose.oneoff") == "True":
            continue
        status = str(c.get("Status", ""))
        out.append({"service": labels.get("com.docker.compose.service", "?"),
                    "name": str((c.get("Names") or ["?"])[0]).lstrip("/"),
                    "state": str(c.get("State", "unknown")), "health": _health(status), "status": status[:80]})
    return sorted(out, key=lambda x: x["service"])


def build_app(token: str, transport: httpx.AsyncBaseTransport) -> FastAPI:
    """Build the proxy around a transport to the Docker API (a unix socket in production).

    Args:
        token: ``DOCKER_PROXY_TOKEN``; every route except ``/health`` needs it as a bearer token.
        transport: httpx transport to the Docker API (a mock in tests).

    Returns:
        The FastAPI app with exactly the four operations in the module docstring.
        Security: no caller input ever reaches a Docker URL except a service name
        matched against ``SERVICE_RE`` and then looked up in Docker's own answer.
    """
    app = FastAPI(title="alfred-docker-proxy", docs_url=None, redoc_url=None, openapi_url=None)
    docker = httpx.AsyncClient(base_url=DOCKER, transport=transport, timeout=60)

    def require_token(authorization: str | None = Header(default=None)) -> None:
        # Exactly "Bearer <token>", compared in constant time.
        if not authorization or not authorization.startswith("Bearer ") or not hmac.compare_digest(
                authorization[len("Bearer "):].encode(), token.encode()):
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.exception_handler(httpx.HTTPError)
    async def docker_down(_request: Any, exc: httpx.HTTPError) -> JSONResponse:
        # Socket missing, daemon restarting, timeout: a clean 502, not a 500 with a traceback in the log.
        log.warning("docker API unreachable", extra={"error": type(exc).__name__})
        return JSONResponse({"detail": "docker unavailable"}, status_code=502)

    async def _get(path: str, **params: Any) -> Any:
        r = await docker.get(path, params=params)
        if r.status_code != 200:
            raise HTTPException(status_code=502, detail="docker error")
        return r.json()

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "docker-proxy"}

    @app.get("/containers", dependencies=[Depends(require_token)])
    async def containers() -> list[dict[str, Any]]:
        return summarize(await _get("/containers/json", all="1", filters=_project_filter()))

    @app.get("/disk", dependencies=[Depends(require_token)])
    async def disk() -> dict[str, Any]:
        df = await _get("/system/df")
        images = df.get("Images") or []
        dangling = [i for i in images if not [t for t in (i.get("RepoTags") or []) if t != "<none>:<none>"]]
        cache = df.get("BuildCache") or []

        def unique(i: dict[str, Any]) -> int:
            # Layers shared with other images aren't freed by deleting this one.
            return max(0, int(i.get("Size") or 0) - max(0, int(i.get("SharedSize") or 0)))

        # Only what a prune would actually free, as `docker system df` counts it: cache that is neither
        # in use nor shared with an image (shared entries are image layers; deleting them frees nothing).
        return {"images": len(images), "images_bytes": sum(int(i.get("Size") or 0) for i in images),
                "dangling_images": len(dangling), "dangling_bytes": sum(unique(i) for i in dangling),
                "build_cache_bytes": sum(int(c.get("Size") or 0) for c in cache
                                         if not c.get("InUse") and not c.get("Shared"))}

    @app.post("/restart/{service}", dependencies=[Depends(require_token)])
    async def restart(service: str) -> dict[str, Any]:
        if not SERVICE_RE.fullmatch(service) or service in NEVER_RESTART:
            raise HTTPException(status_code=403, detail="not allowed")
        # The project label is checked here too, not only in Docker's filter: never trust one layer alone.
        mine = [c for c in await _get("/containers/json", all="1", filters=_project_filter())
                if (c.get("Labels") or {}).get("com.docker.compose.project") == PROJECT
                and (c.get("Labels") or {}).get("com.docker.compose.service") == service
                and (c.get("Labels") or {}).get("com.docker.compose.oneoff") != "True"]
        if not mine:
            raise HTTPException(status_code=404, detail="no such service")
        for c in mine:
            # The ID comes from Docker's own answer, never from the caller.
            r = await docker.post(f"/containers/{c['Id']}/restart", params={"t": "10"})
            if r.status_code not in (204, 304):
                raise HTTPException(status_code=502, detail="restart failed")
        log.info("restarted", extra={"service": service, "containers": len(mine)})
        return {"service": service, "restarted": len(mine)}

    @app.post("/prune-images", dependencies=[Depends(require_token)])
    async def prune_images() -> dict[str, Any]:
        # Freeing tens of GB can take minutes, so these two calls get a long timeout.
        r = await docker.post("/images/prune", params={"filters": json.dumps({"dangling": ["true"]})},
                              timeout=PRUNE_TIMEOUT_S)
        b = await docker.post("/build/prune", timeout=PRUNE_TIMEOUT_S)   # unused cache only; in-use is untouched
        if r.status_code != 200 or b.status_code != 200:
            raise HTTPException(status_code=502, detail="prune failed")
        body = r.json()
        freed = int(body.get("SpaceReclaimed") or 0) + int(b.json().get("SpaceReclaimed") or 0)
        log.info("pruned dangling images and build cache", extra={"freed_bytes": freed})
        return {"deleted": len(body.get("ImagesDeleted") or []), "freed_bytes": freed}

    return app


def main() -> None:
    """Serve on port 8400 with the Docker socket at ``DOCKER_SOCKET``."""
    from alfred_agent.logs import setup_logging

    setup_logging("docker-proxy")
    token = os.environ.get("DOCKER_PROXY_TOKEN", "")
    if len(token) < 24:
        raise RuntimeError("DOCKER_PROXY_TOKEN missing: run tools/gen_compose.py")
    transport = httpx.AsyncHTTPTransport(uds=os.environ.get("DOCKER_SOCKET", "/var/run/docker.sock"))
    uvicorn.run(build_app(token, transport), host="0.0.0.0", port=8400, log_config=None, server_header=False)  # nosec B104 - container-internal listen; exposure is set by compose networks/ports


if __name__ == "__main__":
    main()
