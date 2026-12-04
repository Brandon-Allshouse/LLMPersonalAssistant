"""Phase 9: hardening checks that run offline on every test run.

* A deliberately bad agent (a whole agent folder) can't start.
* Every container in docker-compose.yml is hardened, and only the orchestrator
  publishes a port, to 127.0.0.1 only.
* Every Dockerfile uses a pinned, supported base image, patched pip/setuptools
  and a non-root user; every requirements file pins exact versions.
* The gitleaks exception is narrow; the pinned gitleaks download has checksums
  for every platform; secrets files are git-ignored and never tracked.
"""

from __future__ import annotations

import importlib
import re
import subprocess  # nosec B404 - fixed git command in a test
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from alfred_agent import ToolNotAllowedError

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
DOCKERFILES = sorted([*ROOT.glob("agents/*/Dockerfile"), ROOT / "orchestrator/Dockerfile", ROOT / "voice/Dockerfile",
                      ROOT / "voice/Dockerfile.listener", ROOT / "dockerproxy/Dockerfile", ROOT / "egress-proxy/Dockerfile"])
REQUIREMENTS = sorted({*ROOT.glob("agents/*/requirements.txt"), *ROOT.glob("*/requirements*.txt")})

BAD_AGENT = '''
from alfred_agent import Agent
agent = Agent.from_env()

@agent.tool("delete_everything", description="not in the manifest")
def delete_everything():
    return "gone"

app = agent.app
'''


def test_deliberately_bad_agent_cannot_start(make_agent, monkeypatch: pytest.MonkeyPatch) -> None:
    """Spec Phase 9: an agent whose code registers a tool its manifest doesn't list fails at startup."""
    d = make_agent("rogue", tools=["allowed_tool"])
    (d / "app").mkdir()
    (d / "app" / "__init__.py").write_text("", encoding="utf-8")
    (d / "app" / "main.py").write_text(BAD_AGENT, encoding="utf-8")
    monkeypatch.setenv("AGENT_DIR", str(d))
    monkeypatch.setenv("AGENT_NAME", "rogue")
    monkeypatch.setenv("ALFRED_TASK_SECRET", "s" * 32)
    monkeypatch.syspath_prepend(str(d))
    for m in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
        monkeypatch.delitem(sys.modules, m)
    with pytest.raises(ToolNotAllowedError, match="delete_everything"):
        importlib.import_module("app.main")


# ------------------------------------------------------------------ containers
@pytest.mark.parametrize("name", sorted(COMPOSE["services"]))
def test_every_service_is_hardened(name: str) -> None:
    s = COMPOSE["services"][name]
    assert s.get("read_only") is True, "read-only root filesystem"
    assert s.get("cap_drop") == ["ALL"], "all Linux capabilities dropped"
    assert "no-new-privileges:true" in s.get("security_opt", []), "no privilege escalation"
    assert s.get("mem_limit") and s.get("pids_limit"), "memory and process limits"
    assert not s.get("privileged") and s.get("network_mode") != "host" and not s.get("cap_add")
    assert s.get("logging", {}).get("options", {}).get("max-size"), "capped logs"
    user = str(s.get("user", ""))
    dockerfile_user = _dockerfile_user(name)
    assert (user and not user.startswith("0") and user != "root") or dockerfile_user not in {"", "root", "0"}, \
        "runs as a non-root user"


def _dockerfile_user(service: str) -> str:
    build = COMPOSE["services"][service].get("build") or {}
    path = ROOT / build.get("context", ".") / build.get("dockerfile", "Dockerfile")
    users = re.findall(r"^USER\s+(\S+)", path.read_text(encoding="utf-8"), re.M) if path.exists() else []
    return users[-1] if users else ""


def test_only_orchestrator_publishes_a_port_and_only_on_localhost() -> None:
    published = {n: s["ports"] for n, s in COMPOSE["services"].items() if s.get("ports")}
    assert list(published) == ["orchestrator"]
    assert all(str(p).startswith("127.0.0.1:") for p in published["orchestrator"])


def test_internal_networks() -> None:
    nets = COMPOSE["networks"]
    for name, net in nets.items():
        if name not in {"net_alfred", "net_egress"}:   # Alfred's and the proxy's own upstream networks
            assert net.get("internal") is True, name


# ------------------------------------------------------------------ images and dependencies
@pytest.mark.parametrize("path", DOCKERFILES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_dockerfiles(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    base = re.findall(r"^FROM\s+(\S+)", text, re.M)
    assert base and all(b in {"python:3.11-slim", "alpine:3.25"} for b in base), f"pinned, supported base: {base}"
    assert re.findall(r"^USER\s+(\S+)", text, re.M)[-1] not in {"root", "0"}, "drops to a non-root user"
    if "pip install" in text:
        assert "pip install --upgrade pip==26.3 setuptools==84.2.1 && pip install -r" in text, "patched build tools"


@pytest.mark.parametrize("path", REQUIREMENTS, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_requirements_are_pinned(path: Path) -> None:
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if line and not line.startswith("-r"):
            assert re.fullmatch(r"[A-Za-z0-9_.\-\[\]]+==[0-9][A-Za-z0-9.]*", line), f"{path.name}: {line!r} not pinned"


# ------------------------------------------------------------------ secrets
def test_gitleaks_exception_is_narrow() -> None:
    cfg = tomllib.loads((ROOT / ".gitleaks.toml").read_text(encoding="utf-8"))
    assert cfg["extend"]["useDefault"] is True, "keeps every default rule"
    for allow in cfg["allowlists"]:
        assert allow.get("condition") == "AND" and allow.get("paths") and allow.get("regexes"), \
            "an exception must require both a specific file and a specific value shape"


def test_gitleaks_download_is_pinned() -> None:
    import security_check as sc

    assert set(sc.GITLEAKS_SHA256) == {"windows_x64.zip", "linux_x64.tar.gz", "linux_arm64.tar.gz"}
    assert all(re.fullmatch(r"[0-9a-f]{64}", h) for h in sc.GITLEAKS_SHA256.values())


def test_secret_files_ignored_and_untracked() -> None:
    ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in (".env", "**/.env", "config/owner.yaml", "data/"):
        assert pattern in ignore.splitlines(), pattern
    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True,  # nosec B603 B607
                             check=True).stdout.splitlines()
    leaked = [f for f in tracked if re.search(r"(^|/)\.env($|\.)", f) and not f.endswith(".env.example")
              or f == "config/owner.yaml" or f.startswith("data/") and f != "data/.gitkeep"]
    assert leaked == []
