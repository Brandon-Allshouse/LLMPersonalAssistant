"""Tests for the caretaker agent: probes on a fake /proc and /sys, thresholds, proposals. No Docker, no network."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

AGENT_DIR = Path(__file__).resolve().parents[1]
SECRET = "test-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}

RUNNING = [{"service": "agent-echo", "state": "running", "health": "healthy"},
           {"service": "voice", "state": "running", "health": None}]


@pytest.fixture()
def mod(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENT_DIR", str(AGENT_DIR))
    monkeypatch.setenv("AGENT_NAME", "caretaker")
    monkeypatch.setenv("ALFRED_TASK_SECRET", SECRET)
    monkeypatch.syspath_prepend(str(AGENT_DIR))
    for m in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
        sys.modules.pop(m)
    return importlib.import_module("app.main")


def _fake_root(tmp_path: Path, temp_milli: int | None = None, throttled: str | None = None) -> Path:
    (tmp_path / "proc").mkdir()
    (tmp_path / "proc/meminfo").write_text("MemTotal:  8000000 kB\nMemFree: 1000000 kB\nMemAvailable:  2000000 kB\n")
    (tmp_path / "proc/loadavg").write_text("0.52 0.40 0.30 1/200 999\n")
    (tmp_path / "proc/uptime").write_text("7200.5 100.0\n")
    if temp_milli is not None:
        z = tmp_path / "sys/class/thermal/thermal_zone0"
        z.mkdir(parents=True)
        (z / "temp").write_text(f"{temp_milli}\n")
    if throttled is not None:
        f = tmp_path / "fw/get_throttled"   # the real path has a ':' that Windows test hosts can't create
        f.parent.mkdir(parents=True)
        f.write_text(throttled)
    return tmp_path


def test_probes_on_laptop_like_machine(mod, tmp_path: Path) -> None:
    probes = importlib.import_module("app.probes")
    m = probes.snapshot(_fake_root(tmp_path), disk_path=str(tmp_path))
    assert m.mem_total_mb == 7812 and m.mem_used_pct == 75.0 and m.load1 == 0.52 and m.uptime_h == 2.0
    assert m.temp_c is None and m.throttled is None, "Pi-only probes are skipped gracefully"
    # statvfs exists in the (Linux) container; on a Windows test host the probe returns None instead of failing.
    assert (m.disk_used_pct is not None) == hasattr(__import__("os"), "statvfs")


def test_probes_on_pi_like_machine(mod, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    probes = importlib.import_module("app.probes")
    monkeypatch.setattr(probes, "THROTTLE_FILE", "fw/get_throttled")
    m = probes.snapshot(_fake_root(tmp_path, temp_milli=81234, throttled="0x50005"), disk_path=str(tmp_path))
    assert m.temp_c == 81.2 and m.throttled == 0x50005


def _machine(mod, **kw):
    probes = importlib.import_module("app.probes")
    base = dict(mem_total_mb=8000, mem_used_pct=40.0, load1=0.5, cpus=4, uptime_h=10.0, disk_total_gb=100.0,
                disk_used_pct=50.0, temp_c=None, throttled=None)
    return probes.Machine(**{**base, **kw})


@pytest.mark.parametrize("kw,key,level", [
    ({"temp_c": 76.0}, "temp", "warning"), ({"temp_c": 82.0}, "temp", "critical"),
    ({"disk_used_pct": 85.0}, "disk", "warning"), ({"disk_used_pct": 95.0}, "disk", "critical"),
    ({"mem_used_pct": 97.0}, "memory", "critical"), ({"load1": 9.0}, "load", "warning"),
    ({"throttled": 0x1}, "throttle", "critical"), ({"throttled": 0x4}, "throttle", "warning"),
    ({"throttled": 0x50000}, "throttle_past", "warning"),
])
def test_thresholds(mod, kw, key, level) -> None:
    checks = importlib.import_module("app.checks")
    found = {f["key"]: f["level"] for f in checks.machine_findings(_machine(mod, **kw))}
    assert found == {key: level}


def test_all_well_means_no_findings_or_proposal(mod) -> None:
    checks = importlib.import_module("app.checks")
    findings, proposal, reclaim = checks.evaluate(_machine(mod), RUNNING, {"dangling_bytes": 0, "build_cache_bytes": 0})
    assert findings == [] and proposal is None and reclaim == 0


def test_stopped_container_is_critical_and_proposes_restart(mod) -> None:
    checks = importlib.import_module("app.checks")
    containers = [*RUNNING, {"service": "agent-weather", "state": "exited", "health": None}]
    findings, proposal, _ = checks.evaluate(_machine(mod), containers, None)
    assert findings == [{"key": "container:agent-weather", "level": "critical", "text": "Container agent-weather is exited."}]
    assert proposal["action"] == "restart_container" and proposal["params"] == {"service": "agent-weather"}


def test_unhealthy_container_and_never_restart_orchestrator(mod) -> None:
    checks = importlib.import_module("app.checks")
    containers = [{"service": "orchestrator", "state": "exited", "health": None},
                  {"service": "agent-echo", "state": "running", "health": "unhealthy"}]
    findings, proposal, _ = checks.evaluate(_machine(mod), containers, None)
    assert {f["key"] for f in findings} == {"container:orchestrator", "container:agent-echo"}
    assert proposal["params"] == {"service": "agent-echo"}, "the orchestrator is reported, never restarted"


def test_hostile_container_names_are_dropped(mod) -> None:
    checks = importlib.import_module("app.checks")
    containers = [{"service": "x; rm -rf /", "state": "exited"}, {"service": "A" * 50, "state": "exited"}]
    findings, proposal, _ = checks.evaluate(_machine(mod), containers, None)
    assert findings == [] and proposal is None


def test_reclaimable_space_proposes_prune(mod) -> None:
    checks = importlib.import_module("app.checks")
    findings, proposal, reclaim = checks.evaluate(_machine(mod), RUNNING,
                                                  {"dangling_bytes": 1_000_000_000, "build_cache_bytes": 26_000_000_000})
    assert reclaim == 27.0 and proposal["action"] == "prune_images" and findings[0]["key"] == "docker_reclaim"


def test_check_task_end_to_end(mod) -> None:
    body = {"task_id": "t1", "type": "check", "payload": {},
            "context": {"upstream": {"containers": [{"service": "agent-echo", "state": "exited", "health": None}],
                                     "docker": {"dangling_bytes": 0, "build_cache_bytes": 0}}}}
    r = TestClient(mod.app).post("/task", json=body, headers=AUTH).json()
    assert r["status"] == "ok", r
    assert r["proposed_action"] == {"action": "restart_container", "params": {"service": "agent-echo"},
                                    "reason": "agent-echo is exited"}
    assert r["result"]["containers"]["problems"][0]["service"] == "agent-echo"


def test_check_without_container_data(mod) -> None:
    body = {"task_id": "t1", "type": "check", "payload": {}}
    r = TestClient(mod.app).post("/task", json=body, headers=AUTH).json()
    assert r["status"] == "ok" and r["result"]["containers"] is None


def test_requires_secret_and_scope(mod) -> None:
    client = TestClient(mod.app)
    assert client.post("/task", json={"task_id": "t", "type": "check", "payload": {}}).status_code == 401
    r = client.post("/task", json={"task_id": "t", "type": "reboot", "payload": {}}, headers=AUTH)
    assert r.json()["status"] == "out_of_scope"
