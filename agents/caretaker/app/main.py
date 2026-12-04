"""caretaker agent: watches the machine and Alfred's containers, proposes fixes (spec section 10.6).

One ``check`` (every 15 minutes, triggered by Alfred, or when the owner asks):

1. Probe the machine read-only (``app.probes``): memory, load, uptime, disk,
   and on the Pi temperature and throttling.
2. Take container status and Docker disk use from ``context.upstream``. Alfred
   fetches them through his Docker proxy; this agent has no Docker access.
3. Evaluate thresholds (``app.checks``) into findings, and propose at most one
   allowlisted action (``restart_container`` or ``prune_images``). Alfred runs
   it only after the owner taps ✅.

No model calls, no internet, no host mounts. OS updates and reboots are never
proposed: they need root, and the README says which command to run.
"""

from __future__ import annotations

from alfred_agent import Agent, ProposedAction, TaskRequest, TaskResult, setup_logging

from .checks import container_problems, evaluate
from .probes import snapshot

setup_logging("agent-caretaker")
agent = Agent.from_env()


@agent.task("check")
async def check(req: TaskRequest) -> TaskResult:
    """One health check."""
    up = req.context.upstream
    containers = up.get("containers") if isinstance(up.get("containers"), list) else None
    docker = up.get("docker") if isinstance(up.get("docker"), dict) else None
    m = snapshot()
    findings, proposal, reclaim = evaluate(m, containers, docker)
    probs = container_problems(containers)
    result = {
        "machine": m.public(),
        "containers": None if containers is None else {
            "total": len(containers), "running": sum(1 for c in containers if c.get("state") == "running"),
            "problems": probs},
        "docker_reclaimable_gb": reclaim,
        "findings": findings,
    }
    crit = [f for f in findings if f["level"] == "critical"]
    speak = ("All is well with the machine." if not findings else
             f"{len(crit)} critical and {len(findings) - len(crit)} minor issue(s) with the machine.")
    action = ProposedAction(**proposal) if proposal else None
    return TaskResult(result=result, speakable=speak, confidence=1.0, proposed_action=action)


app = agent.app
