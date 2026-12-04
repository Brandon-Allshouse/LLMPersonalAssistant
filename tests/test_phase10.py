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
    extra = {**files, "config/voice.yaml": b"x"}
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


def _signed(files: dict[str, bytes]) -> dict:
    """A manifest that matches ``files`` exactly, as an attacker crafting an archive could write."""
    return {"format": 1, "created": "now", "includes_secrets": False, "tables": backup.table_counts(files["alfred.db"]),
            "files": {k: {"bytes": len(v), "sha256": backup.sha256(v)} for k, v in files.items()}}


@pytest.mark.parametrize("name", ["../../evil.sh", "/etc/cron.d/evil", "orchestrator/app/main.py",
                                  "agents/../.env", "config/../../x.yaml", "agents/_template/.env", "alfred.db/x"])
def test_restore_names_are_allowlisted_even_with_a_matching_manifest(tmp_path: Path, name: str) -> None:
    """restore() writes entries to ROOT/<name>: a crafted but self-consistent archive must not escape."""
    files = {"alfred.db": _db_bytes(), name: b"payload"}
    with pytest.raises(ValueError, match="unexpected file name"):
        backup.read_archive(_archive(tmp_path, files, _signed(files)))


def test_archive_rejects_duplicates_malformed_manifests_and_bombs(tmp_path: Path, monkeypatch) -> None:
    files = {"alfred.db": _db_bytes()}
    good = _signed(files)
    path = tmp_path / "dup.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for name, data in [("manifest.json", json.dumps(good).encode()), ("alfred.db", files["alfred.db"]),
                           ("alfred.db", _db_bytes(9))]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with pytest.raises(ValueError, match="duplicate"):
        backup.read_archive(path)
    for bad in ({**good, "files": ["alfred.db"]}, {**good, "tables": None}, {**good, "format": 2}, [1, 2]):
        with pytest.raises(ValueError):
            backup.read_archive(_archive(tmp_path, files, bad))
    no_db = {"config/owner.yaml": b"x: 1\n"}
    with pytest.raises(ValueError, match="no alfred.db"):
        backup.read_archive(_archive(tmp_path, no_db,
                                     {**good, "files": {"config/owner.yaml": {"sha256": backup.sha256(b"x: 1\n")}}}))
    monkeypatch.setattr(backup, "MAX_ARCHIVE_BYTES", 1000)
    with pytest.raises(ValueError, match="too large"):
        backup.read_archive(_archive(tmp_path, files))


@pytest.fixture()
def fake_root(tmp_path: Path, monkeypatch) -> Path:
    """A throwaway repo root with config, secrets and a stubbed database snapshot (no Docker)."""
    root = tmp_path / "repo"
    for rel, text in {"config/owner.yaml": "address_as: Sir\n", "config/voice.yaml": "wake: {}\n",
                      ".env": "STATUS_PAGE_TOKEN=x\n", "agents/email/.env": "IMAP_APP_PASSWORD=x\n",
                      "agents/_template/.env": "NOT=me\n"}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    monkeypatch.setattr(backup, "ROOT", root)
    monkeypatch.setattr(backup, "snapshot_db", lambda: _db_bytes(4))
    return root


def test_create_then_verify_with_and_without_secrets(fake_root: Path, tmp_path: Path) -> None:
    dest = tmp_path / "backups"
    plain = backup.create(dest, keep=0, include_secrets=False)
    manifest, files = backup.read_archive(plain)
    assert set(files) == {"alfred.db", "config/owner.yaml", "config/voice.yaml"}, "no secrets by default"
    assert manifest["tables"] == {"reminders": 4} and manifest["includes_secrets"] is False
    secret = backup.create(dest, keep=0, include_secrets=True)
    assert secret.name.endswith("-with-secrets.tar.gz")
    _, files = backup.read_archive(secret)
    assert {".env", "agents/email/.env"} <= set(files) and "agents/_template/.env" not in files
    assert not list(dest.glob("*.tmp")), "no temp file left behind"
    if sys.platform != "win32":
        assert (secret.stat().st_mode & 0o777) == 0o600


def test_create_prunes_only_beyond_keep(fake_root: Path, tmp_path: Path) -> None:
    dest = tmp_path / "backups"
    dest.mkdir()
    for stamp in ("20200101-000000", "20200102-000000", "20200103-000000"):
        (dest / f"alfred-backup-{stamp}.tar.gz").write_bytes(b"old")
    (dest / "unrelated.txt").write_text("keep me")
    new = backup.create(dest, keep=2, include_secrets=False)
    assert sorted(p.name for p in dest.glob("alfred-backup-*.tar.gz")) == ["alfred-backup-20200103-000000.tar.gz",
                                                                          new.name]
    assert (dest / "unrelated.txt").exists()


def test_restore_keeps_existing_files_and_restarts_orchestrator(fake_root: Path, tmp_path: Path, monkeypatch) -> None:
    archive = backup.create(tmp_path / "b", keep=0, include_secrets=True)
    (fake_root / "config" / "owner.yaml").write_text("address_as: Changed\n", encoding="utf-8")
    (fake_root / "agents" / "email" / ".env").unlink()
    calls: list[list[str]] = []

    def fake_docker(args: list[str], data: bytes | None = None, timeout: int = 300) -> bytes:
        calls.append(args)
        if args[0] == "run":
            raise RuntimeError("disk full")       # restoring the database fails...
        return b""

    monkeypatch.setattr(backup, "docker", fake_docker)
    with pytest.raises(RuntimeError, match="disk full"):
        backup.restore(archive, backup.VOLUME, overwrite_files=False)
    assert calls[0] == ["compose", "stop", "orchestrator"] and calls[-1] == ["compose", "start", "orchestrator"], \
        "...but the orchestrator is started again"
    assert list((tmp_path / "b").glob("*.replaced-db.sqlite")), "a copy of the replaced database is kept"

    calls.clear()
    monkeypatch.setattr(backup, "docker", lambda args, data=None, timeout=300: calls.append(args) or b"")
    backup.restore(archive, "alfred_restore_drill", overwrite_files=False)
    assert [c[0] for c in calls] == ["run"], "a scratch volume never stops the live orchestrator"
    assert (fake_root / "config" / "owner.yaml").read_text(encoding="utf-8") == "address_as: Changed\n"
    assert (fake_root / "agents" / "email" / ".env").read_text(encoding="utf-8") == "IMAP_APP_PASSWORD=x\n"
    if sys.platform != "win32":
        assert ((fake_root / "agents" / "email" / ".env").stat().st_mode & 0o777) == 0o600
    backup.restore(archive, "alfred_restore_drill", overwrite_files=True)
    assert (fake_root / "config" / "owner.yaml").read_text(encoding="utf-8") == "address_as: Sir\n"


def test_cli_needs_yes_and_reports_bad_archives_without_traceback(tmp_path: Path, capsys) -> None:
    bad = tmp_path / "bad.tar.gz"
    bad.write_bytes(b"not a tarball")
    assert backup.main(["restore", str(bad)]) == 2
    assert backup.main(["verify", str(bad)]) == 1
    assert capsys.readouterr().out.strip().splitlines()[-1].startswith("ERROR:")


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
    assert 'tailscale serve --bg --https=443 "http://127.0.0.1:$PORT"' in BOOTSTRAP, "tailnet only; Alfred stays on localhost"
    assert "8100/health" not in BOOTSTRAP, "health check follows ORCHESTRATOR_PORT"
    assert re.search(r"for f in \.env agents/\*/\.env; do .*chmod 600", BOOTSTRAP), "secret files 600 on every run"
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


def _bash() -> str:
    import shutil
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not available")
    return bash


def _env_helpers() -> str:
    """The env_get/env_set helpers exactly as bootstrap.sh defines them."""
    start = BOOTSTRAP.index("# Read KEY from .env")
    return BOOTSTRAP[start:BOOTSTRAP.index("random_token()")]


ENV_BEFORE = b"PROFILE=dev\nSTATUS_PAGE_TOKEN='quoted-secret'\nORCHESTRATOR_PORT=8111\n"


def test_bootstrap_env_helpers_edit_in_place_and_dry_run_changes_nothing(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_bytes(ENV_BEFORE)
    script = "\n".join(["set -euo pipefail", _env_helpers(),
                        "DRY_RUN=1; env_set PROFILE pi", "cp .env dry.env",
                        "DRY_RUN=0; env_set PROFILE pi; env_set AUDIO_GID 29",
                        'echo "port=$(env_get ORCHESTRATOR_PORT) tok=$(env_get STATUS_PAGE_TOKEN) none=[$(env_get NOPE)]"',
                        ""])
    out = subprocess.run([_bash(), "-c", script], cwd=tmp_path, capture_output=True, text=True,  # nosec B603
                         check=True).stdout
    assert "port=8111 tok=quoted-secret none=[]" in out, "quotes stripped; a missing key is empty, not an error"
    assert "[dry-run] .env: PROFILE=..." in out
    assert (tmp_path / "dry.env").read_bytes() == ENV_BEFORE, "a dry run leaves .env alone"
    assert env.read_bytes() == ENV_BEFORE.replace(b"PROFILE=dev", b"PROFILE=pi") + b"AUDIO_GID=29\n"


def test_backup_script_is_strict_and_private() -> None:
    text = (ROOT / "scripts" / "backup.sh").read_text(encoding="utf-8")
    assert "set -euo pipefail" in text and "umask 077" in text
    assert '--dest "${BACKUP_DIR:-$ROOT/data/backups}"' in text, "quoted: paths with spaces work"
