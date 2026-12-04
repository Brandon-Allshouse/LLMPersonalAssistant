"""Phase 10 (Pi readiness), offline: listener settings, the Listening endpoint, backups
(tamper detection, WAL snapshots), the Pi compose overlay's hardening, and bootstrap.sh's rules.
Live checks (arm64 builds, the bootstrap run, the restore drill) are tools/arch_check.py,
tools/bootstrap_test.py and `tools/backup.py drill`.
"""

from __future__ import annotations

import io
import json
import re
import sqlite3
import subprocess  # nosec B404 - runs this repo's snapshot snippet with the test interpreter
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

import backup
from app.agent_registry import AgentRegistry
from app.config import Settings
from app.main import build_public_app
from voice.main import settings_from

ROOT = Path(__file__).resolve().parents[1]
VOICE = "v" * 32


# ------------------------------------------------------------------ listener settings
def test_listener_settings_env_wins_over_dotenv(tmp_path: Path) -> None:
    dotenv = {"VOICE_API_TOKEN": "from-file", "ORCHESTRATOR_PORT": "8100"}
    laptop = settings_from(dotenv, {})
    assert laptop["url"] == "http://127.0.0.1:8100" and laptop["token"] == "from-file" and laptop["local_output"]
    pi = settings_from(dotenv, {"ALFRED_URL": "http://alfred:8100", "VOICE_API_TOKEN": "from-env",
                                "LISTENER_LOCAL_OUTPUT": "0", "LISTENER_DEVICE": "2", "VOICE_MODELS_DIR": "/models"})
    assert pi["url"] == "http://alfred:8100" and pi["token"] == "from-env" and pi["local_output"] is False
    assert pi["device"] == 2 and pi["models"] == Path("/models")
    assert settings_from({}, {"LISTENER_DEVICE": "USB Audio"})["device"] == "USB Audio"


# ------------------------------------------------------------------ /api/voice/listening
def test_listening_endpoint(tmp_path: Path) -> None:
    (tmp_path / "registry.json").write_text(json.dumps({"agent_subnet_pool": "10.231.0.0/16", "agents": []}))
    (tmp_path / "tokens.json").write_text("{}")
    reg = AgentRegistry(tmp_path)
    reg.load()
    sent: list[str] = []

    async def send_text(text):
        sent.append(text)
    voice = SimpleNamespace(discord=SimpleNamespace(send_text=send_text))
    settings = Settings(profile="pi", config_dir=tmp_path, runtime_dir=tmp_path, status_token="s" * 32,
                        public_port=8100, gateway_port=8200, voice_api_token=VOICE)
    client = TestClient(build_public_app(settings, reg, voice=voice))  # type: ignore[arg-type]
    assert client.post("/api/voice/listening").status_code == 401
    assert client.post("/api/voice/listening", headers={"Authorization": f"Bearer {'s' * 32}"}).status_code == 401
    ok = {"Authorization": f"Bearer {VOICE}"}
    assert client.post("/api/voice/listening", headers={**ok, "X-Selftest": "1"}).status_code == 200 and sent == []
    assert client.post("/api/voice/listening", headers=ok).status_code == 200 and sent == ["🎙 Listening…"]


# ------------------------------------------------------------------ backups
def _db_bytes(rows: int = 3) -> bytes:
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE reminders (id INTEGER PRIMARY KEY, text TEXT)")
    con.executemany("INSERT INTO reminders(text) VALUES (?)", [(f"r{i}",) for i in range(rows)])
    con.commit()
    return con.serialize()


def _archive(tmp_path: Path, files: dict[str, bytes], manifest: dict | None = None) -> Path:
    manifest = manifest or {"format": 1, "created": "now", "includes_secrets": False,
                            "tables": backup.table_counts(files["alfred.db"]),
                            "files": {k: {"bytes": len(v), "sha256": backup.sha256(v)} for k, v in files.items()}}
    path = tmp_path / "b.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for name, data in [("manifest.json", json.dumps(manifest).encode()), *files.items()]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def test_backup_roundtrip_and_tamper_detection(tmp_path: Path) -> None:
    files = {"alfred.db": _db_bytes(), "config/owner.yaml": b"address_as: Sir\n"}
    manifest, got = backup.read_archive(_archive(tmp_path, files))
    assert manifest["tables"] == {"reminders": 3} and got == files

    good_manifest = manifest
    bad = {**files, "config/owner.yaml": b"address_as: Attacker\n"}
    with pytest.raises(ValueError, match="checksum"):
        backup.read_archive(_archive(tmp_path, bad, good_manifest))
    extra = {**files, "../../evil.sh": b"x"}
    with pytest.raises(ValueError, match="doesn't match the manifest"):
        backup.read_archive(_archive(tmp_path, extra, good_manifest))
    with pytest.raises(ValueError, match="not a usable database"):
        backup.table_counts(b"not a database" * 100)


def test_snapshot_of_a_wal_database_opens_anywhere(tmp_path: Path) -> None:
    """The live DB is in WAL mode; the snapshot must still open from bytes (the bug the drill caught)."""
    db = tmp_path / "alfred.db"
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE audit (id INTEGER PRIMARY KEY)")
    con.executemany("INSERT INTO audit DEFAULT VALUES", [()] * 5)
    con.commit()
    script = backup.SNAPSHOT.replace("/data/alfred.db", db.as_posix())
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, check=True).stdout  # nosec B603
    con.close()
    assert backup.table_counts(out) == {"audit": 5}


# ------------------------------------------------------------------ Pi compose overlay
def test_pi_listener_is_hardened_and_minimal() -> None:
    overlay = yaml.safe_load((ROOT / "compose.pi.yml").read_text(encoding="utf-8"))
    assert list(overlay["services"]) == ["voice-listener"], "the overlay only adds the listener"
    s = overlay["services"]["voice-listener"]
    assert s["read_only"] is True and s["cap_drop"] == ["ALL"] and "no-new-privileges:true" in s["security_opt"]
    assert s["user"] == "10001" and s["mem_limit"] and s["pids_limit"] and s["logging"]["options"]["max-size"]
    assert s["devices"] == ["/dev/snd:/dev/snd"], "audio hardware only"
    assert list(s["networks"]) == ["net_voice"] and "ports" not in s
    assert "env_file" not in s, "never the whole .env"
    secrets = [k for k in s["environment"] if re.search(r"TOKEN|KEY|SECRET|PASSWORD", k)]
    assert secrets == ["VOICE_API_TOKEN"]
    assert all(v.endswith(":ro") for v in s["volumes"])


# ------------------------------------------------------------------ bootstrap.sh rules
BOOTSTRAP = (ROOT / "scripts" / "bootstrap.sh").read_text(encoding="utf-8")


def test_bootstrap_is_strict_and_safe() -> None:
    assert "set -euo pipefail" in BOOTSTRAP
    assert not re.search(r"curl[^\n]*\|\s*(sudo\s+)?(ba)?sh", BOOTSTRAP), "never pipe a download into a shell"
    assert BOOTSTRAP.count("signed-by=") >= 1 and "tailscale-keyring.list" in BOOTSTRAP, "signed apt repos only"
    assert 'id -u)" -ne 0' in BOOTSTRAP, "refuses to run as root"
    assert not re.search(r'echo[^\n]*\$\(?env_get (STATUS_PAGE_TOKEN|VOICE_API_TOKEN|DISCORD|ANTHROPIC)', BOOTSTRAP)
    assert "chmod 600 .env" in BOOTSTRAP
    assert "tailscale serve --bg --https=443 http://127.0.0.1:8100" in BOOTSTRAP, "tailnet only; Alfred stays on localhost"
    for setting in ("PROFILE pi", "AUDIO_OUTPUT discord", 'COMPOSE_FILE "docker-compose.yml:compose.pi.yml"'):
        assert f"env_set {setting}" in BOOTSTRAP


def test_scripts_keep_unix_line_endings() -> None:
    attrs = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert re.search(r"^\*\.sh\s+text eol=lf", attrs, re.M)
    for script in (ROOT / "scripts").glob("*.sh"):
        assert b"\r\n" not in script.read_bytes(), script.name


def test_bootstrap_treats_placeholder_values_as_missing() -> None:
    """Regression: OWNER_DISCORD_ID=000000000000000000 (the .env.example placeholder) must count as missing."""
    import shutil
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not available")
    block = BOOTSTRAP[BOOTSTRAP.index("MISSING=\"\""):BOOTSTRAP.index('if [ -n "$MISSING" ]')]
    script = ('env_get() { case "$1" in DISCORD_BOT_TOKEN) echo replace-with-your-bot-token;; '
              'OWNER_DISCORD_ID) echo 000000000000000000;; ANTHROPIC_API_KEY) echo sk-real;; '
              'STATUS_PAGE_TOKEN) echo tok;; VOICE_API_TOKEN) echo "";; esac; }\n' + block + 'echo "$MISSING"\n')
    out = subprocess.run([bash, "-c", script], capture_output=True, text=True, check=True).stdout.split()  # nosec B603
    assert out == ["DISCORD_BOT_TOKEN", "OWNER_DISCORD_ID", "VOICE_API_TOKEN"]
