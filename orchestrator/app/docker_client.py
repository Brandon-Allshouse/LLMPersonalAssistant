"""Alfred's client for the Docker proxy (``dockerproxy/app.py``) on ``net_docker``.

The proxy offers four fixed operations; this wraps them. Alfred uses the read
calls to give the caretaker container status, and the write calls only from
:mod:`app.actions`, after the owner has approved.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

SERVICE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
PRUNE_TIMEOUT_S = 660   # a little longer than the proxy's own 600 s, so the proxy reports first


class DockerUnavailable(RuntimeError):
    """The proxy is down or refused the request."""


class DockerClient:
    """Talks to the Docker proxy.

    Args:
        base_url: e.g. ``http://docker-proxy:8400``.
        token: The generated ``DOCKER_PROXY_TOKEN``.
        transport: Injectable for tests.
    """

    def __init__(self, base_url: str, token: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._http = httpx.AsyncClient(base_url=base_url, timeout=60, transport=transport,
                                       headers={"Authorization": f"Bearer {token}"})

    async def _call(self, method: str, path: str, timeout: float | None = None) -> Any:
        """One request to the proxy; any failure becomes :class:`DockerUnavailable` (no details leak upward)."""
        try:
            r = await self._http.request(method, path, timeout=timeout or self._http.timeout)
        except httpx.HTTPError as exc:
            raise DockerUnavailable("docker proxy unreachable") from exc
        if r.status_code != 200:
            raise DockerUnavailable(f"docker proxy refused ({r.status_code})")
        try:
            return r.json()
        except ValueError as exc:
            raise DockerUnavailable("docker proxy sent a malformed reply") from exc

    async def containers(self) -> list[dict[str, Any]]:
        """Alfred's containers: service, name, state, health, status."""
        return list(await self._call("GET", "/containers"))

    async def disk(self) -> dict[str, Any]:
        """Image and build-cache disk use."""
        return dict(await self._call("GET", "/disk"))

    async def restart(self, service: str) -> dict[str, Any]:
        """Restart one of Alfred's services.

        Raises:
            ValueError: If ``service`` isn't a plain service name.
            DockerUnavailable: If the proxy refuses or fails.
        """
        if not SERVICE_RE.fullmatch(service):
            raise ValueError("not a service name")
        return dict(await self._call("POST", f"/restart/{service}"))

    async def prune(self) -> dict[str, Any]:
        """Remove dangling images and unused build cache."""
        return dict(await self._call("POST", "/prune-images", timeout=PRUNE_TIMEOUT_S))
