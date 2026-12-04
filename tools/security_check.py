"""Run every security check in one go (spec Phase 9; CLAUDE.md "Supply chain" and "Secrets").

Usage (repo root, inside the .venv)::

    python tools/security_check.py            # everything
    python tools/security_check.py secrets    # just one: secrets | deps | code | tests

Checks:

* **secrets**: gitleaks over the whole git history, uncommitted changes and new
  untracked files. The repo is public, so anything ever committed is visible.
  git-ignored files (``.env`` etc.) are not scanned: they are meant to hold secrets.
* **deps**: pip-audit against known vulnerabilities, for the *exact* package
  versions installed in every running container (``pip freeze`` inside each)
  plus the host venv. Falls back to the requirements files if the stack is down.
* **code**: bandit static analysis (medium severity and up) over all Python
  that ships in a container or runs on the host. Accepted findings carry an
  inline ``# nosec <test-id>`` with the reason.
* **tests**: the pytest suite and ``gen_compose.py --check``.

gitleaks is downloaded once into ``data/bin`` (git-ignored) from its official
GitHub release, pinned by version **and** SHA-256: a download whose hash
differs is refused.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import platform
import subprocess  # nosec B404 - runs fixed tool commands, never shell=True
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "data" / "bin"
PY = sys.executable

GITLEAKS_VERSION = "8.30.1"
GITLEAKS_SHA256 = {   # from the release's checksums.txt, pinned here so a swapped binary is refused
    "windows_x64.zip": "d29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e",
    "linux_x64.tar.gz": "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
    "linux_arm64.tar.gz": "e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080",
}
CODE_DIRS = ["sdk", "orchestrator", "agents", "voice", "dockerproxy", "tools"]
REQUIREMENTS = ["sdk/requirements.txt", "orchestrator/requirements.txt", "voice/requirements.txt",
                "voice/requirements-native.txt", "voice/requirements-listener.txt",
                "tools/requirements.txt"]
NO_PYTHON = {"egress-proxy"}   # Squid image: no pip inside


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    """Run a fixed command (argument list, no shell)."""
    return subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True, **kw)  # nosec B603 - fixed argv, no shell


# ----------------------------------------------------------------------------- gitleaks
def _gitleaks_asset() -> str:
    machine = platform.machine().lower()
    if sys.platform == "win32":
        return "windows_x64.zip"
    return "linux_arm64.tar.gz" if machine in {"aarch64", "arm64"} else "linux_x64.tar.gz"


def ensure_gitleaks() -> Path:
    """Path to the pinned gitleaks binary, downloading and verifying it the first time.

    Raises:
        RuntimeError: If the download's SHA-256 doesn't match the pinned value.
    """
    exe = BIN / ("gitleaks.exe" if sys.platform == "win32" else "gitleaks")
    if exe.exists():
        return exe
    asset = _gitleaks_asset()
    url = (f"https://github.com/gitleaks/gitleaks/releases/download/v{GITLEAKS_VERSION}/"
           f"gitleaks_{GITLEAKS_VERSION}_{asset}")
    print(f"  downloading gitleaks {GITLEAKS_VERSION} ({asset})")
    with urllib.request.urlopen(url, timeout=120) as resp:  # nosec B310 - fixed https URL
        data = resp.read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != GITLEAKS_SHA256[asset]:
        raise RuntimeError(f"gitleaks download checksum mismatch ({digest[:12]}...): refusing to use it")
    BIN.mkdir(parents=True, exist_ok=True)
    name = exe.name
    if asset.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            exe.write_bytes(z.read(name))
    else:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
            member = t.extractfile(name)
            if member is None:
                raise RuntimeError("gitleaks binary not found in the archive")
            exe.write_bytes(member.read())
        exe.chmod(0o755)
    return exe


CONFIG = ["--config", str(ROOT / ".gitleaks.toml")]   # default rules + narrow, documented exceptions


def check_secrets() -> bool:
    """gitleaks: full history, uncommitted changes, untracked files."""
    exe = str(ensure_gitleaks())
    ok = True
    history = run([exe, "git", *CONFIG, "--redact", "--no-banner", "--exit-code", "1", "."])
    print(f"  history:      {'clean' if history.returncode == 0 else 'LEAKS FOUND'}")
    ok &= history.returncode == 0
    staged = run([exe, "git", "--pre-commit", *CONFIG, "--redact", "--no-banner", "--exit-code", "1", "."])
    print(f"  uncommitted:  {'clean' if staged.returncode == 0 else 'LEAKS FOUND'}")
    ok &= staged.returncode == 0
    untracked = [f for f in run(["git", "ls-files", "--others", "--exclude-standard"]).stdout.splitlines() if f]
    bad = [f for f in untracked if run([exe, "dir", *CONFIG, "--redact", "--no-banner", "--exit-code", "1", f]).returncode]
    print(f"  untracked:    {len(untracked)} file(s), {'clean' if not bad else 'LEAKS in ' + ', '.join(bad)}")
    ok &= not bad
    if not ok:
        print("  details: run gitleaks git --redact -v .  (values are redacted)")
    return ok


# ----------------------------------------------------------------------------- pip-audit
def container_pins() -> dict[str, str]:
    """``name==version`` lines installed in each running Python container."""
    services = [s for s in run(["docker", "compose", "ps", "--services", "--status", "running"]).stdout.split()
                if s not in NO_PYTHON]
    pins: dict[str, str] = {}
    for svc in services:
        out = run(["docker", "compose", "exec", "-T", svc, "python", "-m", "pip", "freeze", "--all"])
        for line in out.stdout.splitlines():
            if "==" in line and not line.startswith("-e"):
                pins[line.split("==")[0].lower()] = line.strip()
    return pins


def check_deps() -> bool:
    """pip-audit on the exact versions in the containers and the host venv."""
    pins = container_pins()
    ok = True
    with tempfile.TemporaryDirectory() as tmp:
        if pins:
            req = Path(tmp) / "containers.txt"
            req.write_text("\n".join(sorted(pins.values())) + "\n", encoding="utf-8")
            res = run([PY, "-m", "pip_audit", "--no-deps", "--disable-pip", "--progress-spinner", "off", "-r", str(req)])
            print(f"  containers:   {len(pins)} packages, {'no known vulnerabilities' if res.returncode == 0 else 'VULNERABLE'}")
        else:
            reqs = [a for r in REQUIREMENTS for a in ("-r", r)]
            res = run([PY, "-m", "pip_audit", "--no-deps", "--disable-pip", "--progress-spinner", "off", *reqs])
            print(f"  requirements: {'no known vulnerabilities' if res.returncode == 0 else 'VULNERABLE'} (stack not running)")
        if res.returncode != 0:
            print("    " + (res.stdout or res.stderr).strip().replace("\n", "\n    "))
        ok &= res.returncode == 0
    host = run([PY, "-m", "pip_audit", "--progress-spinner", "off", "--skip-editable"])
    print(f"  host venv:    {'no known vulnerabilities' if host.returncode == 0 else 'VULNERABLE'}")
    if host.returncode != 0:
        print("    " + (host.stdout or host.stderr).strip().replace("\n", "\n    "))
    return ok and host.returncode == 0


# ----------------------------------------------------------------------------- bandit / tests
def check_code() -> bool:
    """bandit, medium severity and confidence and up, tests excluded (they use assert by design)."""
    res = run([PY, "-m", "bandit", "-q", "-r", *CODE_DIRS, "-ll", "-ii",
               "-x", "./tests,./agents/*/tests,./agents/_template"])
    print(f"  bandit:       {'no issues' if res.returncode == 0 else 'ISSUES'}")
    if res.returncode != 0:
        print("    " + res.stdout.strip().replace("\n", "\n    "))
    return res.returncode == 0


def check_tests() -> bool:
    """pytest and generated-file freshness."""
    t = run([PY, "-m", "pytest", "-p", "no:cacheprovider", "-o", "addopts=--import-mode=importlib",
              "-p", "tests.netguard"])  # keep the no-network guard from pytest.ini
    last = (t.stdout.strip().splitlines() or ["?"])[-1]
    print(f"  pytest:       {last}")
    g = run([PY, "tools/gen_compose.py", "--check"])
    print(f"  generated:    {g.stdout.strip()}")
    return t.returncode == 0 and g.returncode == 0


CHECKS = {"secrets": check_secrets, "deps": check_deps, "code": check_code, "tests": check_tests}


def main(argv: list[str] | None = None) -> int:
    """Run the chosen checks; exit 1 if any fails."""
    ap = argparse.ArgumentParser(description="Alfred security checks")
    ap.add_argument("checks", nargs="*", choices=[*CHECKS, []], default=[])
    names = ap.parse_args(argv).checks or list(CHECKS)
    failed = []
    for name in names:
        print(f"== {name} ==", flush=True)
        try:
            if not CHECKS[name]():
                failed.append(name)
        except (RuntimeError, OSError) as exc:
            print(f"  ERROR: {exc}")
            failed.append(name)
    print(f"\n{'ALL SECURITY CHECKS PASSED' if not failed else 'FAILED: ' + ', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
