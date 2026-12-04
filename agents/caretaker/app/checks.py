"""Turn probe readings and container status into findings and at most one proposal.

Thresholds come from the spec (section 10.6): temperature warns above 75°C and
is critical above 80°C; disk warns above 80%. A container that isn't running,
or reports unhealthy, is critical. Critical findings reach the owner at once
(Alfred sends a silent text); warnings wait for the briefing.

Findings carry a stable ``key`` so Alfred can avoid repeating an alert within
6 hours. Container names and states come from Docker (via Alfred) and are
treated as data: they are validated against a strict pattern before they
appear in text or in a proposed action.
"""

from __future__ import annotations

import re
from typing import Any

from .probes import Machine

SERVICE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
NEVER_RESTART = {"orchestrator", "docker-proxy"}

TEMP_WARN, TEMP_CRIT = 75, 80
DISK_WARN, DISK_CRIT = 80, 90
MEM_WARN, MEM_CRIT = 90, 95
RECLAIM_WARN_GB = 5.0
# Pi firmware throttle bits that mean "happening now" (0-3) vs "has happened since boot" (16-19).
THROTTLE_NOW = {0: "under-voltage", 1: "ARM frequency capped", 2: "throttled", 3: "soft temperature limit"}


def _f(key: str, level: str, text: str) -> dict[str, str]:
    return {"key": key, "level": level, "text": text}


def machine_findings(m: Machine) -> list[dict[str, str]]:
    """Findings from the machine snapshot."""
    out = []
    if m.temp_c is not None:
        if m.temp_c > TEMP_CRIT:
            out.append(_f("temp", "critical", f"CPU temperature is {m.temp_c:.0f}°C (critical above {TEMP_CRIT}°C)."))
        elif m.temp_c > TEMP_WARN:
            out.append(_f("temp", "warning", f"CPU temperature is {m.temp_c:.0f}°C (warning above {TEMP_WARN}°C)."))
    if m.throttled:
        now = [name for bit, name in THROTTLE_NOW.items() if m.throttled & (1 << bit)]
        if now:
            level = "critical" if m.throttled & 1 else "warning"
            out.append(_f("throttle", level, f"The Pi reports {', '.join(now)} right now (check the power supply)."))
        elif m.throttled & 0xF0000:
            out.append(_f("throttle_past", "warning", "The Pi was throttled or under-volted since boot."))
    if m.disk_used_pct is not None:
        if m.disk_used_pct > DISK_CRIT:
            out.append(_f("disk", "critical", f"Disk is {m.disk_used_pct:.0f}% full."))
        elif m.disk_used_pct > DISK_WARN:
            out.append(_f("disk", "warning", f"Disk is {m.disk_used_pct:.0f}% full."))
    if m.mem_used_pct is not None:
        if m.mem_used_pct > MEM_CRIT:
            out.append(_f("memory", "critical", f"Memory is {m.mem_used_pct:.0f}% used."))
        elif m.mem_used_pct > MEM_WARN:
            out.append(_f("memory", "warning", f"Memory is {m.mem_used_pct:.0f}% used."))
    if m.load1 is not None and m.load1 > 2 * m.cpus:
        out.append(_f("load", "warning", f"Load is high ({m.load1:.1f} on {m.cpus} CPUs)."))
    return out


def container_problems(containers: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """Alfred's containers that aren't running, or report unhealthy."""
    probs = []
    for c in containers or []:
        service = str(c.get("service", ""))
        if not SERVICE_RE.fullmatch(service):
            continue
        state, health = str(c.get("state", ""))[:20], c.get("health")
        if state != "running" or health == "unhealthy":
            probs.append({"service": service, "state": state, "health": str(health or "")[:20]})
    return probs


def evaluate(m: Machine, containers: list[dict[str, Any]] | None,
             docker: dict[str, Any] | None) -> tuple[list[dict[str, str]], dict[str, Any] | None, float | None]:
    """All findings, the one action worth proposing (if any), and reclaimable Docker GB."""
    findings = machine_findings(m)
    probs = container_problems(containers)
    for p in probs:
        what = "is unhealthy" if p["state"] == "running" else f"is {p['state'] or 'not running'}"
        findings.append(_f(f"container:{p['service']}", "critical", f"Container {p['service']} {what}."))
    reclaim = None
    if docker:
        reclaim = round((int(docker.get("dangling_bytes") or 0) + int(docker.get("build_cache_bytes") or 0)) / 1e9, 1)
        if reclaim >= RECLAIM_WARN_GB:
            findings.append(_f("docker_reclaim", "warning",
                               f"{reclaim:.0f} GB of unused Docker build cache and old images could be freed."))
    proposal = None
    restartable = [p for p in probs if p["service"] not in NEVER_RESTART]
    if restartable:
        s = restartable[0]["service"]
        proposal = {"action": "restart_container", "params": {"service": s},
                    "reason": f"{s} is {restartable[0]['state'] or 'down'}"
                              + (" (unhealthy)" if restartable[0]["health"] == "unhealthy" else "")}
    elif reclaim is not None and (reclaim >= RECLAIM_WARN_GB or
                                  (m.disk_used_pct or 0) > DISK_WARN and reclaim >= 0.5):
        proposal = {"action": "prune_images", "params": {},
                    "reason": f"frees about {reclaim:.1f} GB (unused build cache and untagged images)"}
    return findings, proposal, reclaim
