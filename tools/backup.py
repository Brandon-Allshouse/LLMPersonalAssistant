"""Back up, verify and restore Alfred's state (spec Phase 10). Works on Windows and the Pi.

Usage (repo root, inside the .venv)::

    python tools/backup.py create [--dest DIR] [--keep 14] [--include-secrets]
    python tools/backup.py verify  data/backups/alfred-backup-....tar.gz
    python tools/backup.py restore data/backups/alfred-backup-....tar.gz --yes
    python tools/backup.py drill                # backup -> restore into a scratch volume -> compare -> clean up

What a backup holds:

* ``alfred.db``: Alfred's database (reminders, shopping list, recipes, preferences,
  approvals, inbox summaries, usage and audit log), copied with SQLite's online
  backup API inside the orchestrator container, so it is consistent even while
  Alfred is running.
* ``config/owner.yaml`` (your profile) and ``config/voice.yaml``.
* With ``--include-secrets`` only: the root ``.env`` and every ``agents/*/.env``.
  Off by default. Secrets belong in your password manager (README checklist).
  A backup that includes them must be stored like a password.
* ``manifest.json``: what's inside, with a SHA-256 for each file.

Not included, because they're rebuilt: Docker images, generated compose and
tokens (``tools/gen_compose.py``), voice models (``tools/voice_models.py``, checksummed).

Restoring replaces the live database. It needs ``--yes``, stops the orchestrator
first, keeps a copy of the replaced database next to the archive, and starts the
orchestrator again.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess  # nosec B404 - fixed docker compose commands, no shell
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DEST = ROOT / "data" / "backups"
VOLUME = "alfred_orchestrator_data"
CONFIG_FILES = ["config/owner.yaml", "config/voice.yaml"]
FORMAT = 1
# The only names an archive may hold. ``restore`` writes non-database entries to
# ROOT/<name>, so anything else (``../``, absolute paths, other repo files) is
# refused even when the manifest's checksums match: a hand-crafted archive must
# not be able to write outside these few files.
ALLOWED_NAME = re.compile(r"^(alfred\.db|config/(owner|voice)\.yaml|\.env|agents/[a-z][a-z0-9_]{1,30}/\.env)$")
SECRET_NAME = re.compile(r"(^|/)\.env$")
# Upper bound on what an archive may unpack to in memory (guards against a decompression bomb).
MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024

# Runs inside the orchestrator container: consistent snapshot -> raw bytes on stdout.
SNAPSHOT = ("import sqlite3, sys\n"
            "src = sqlite3.connect('file:/data/alfred.db?mode=ro', uri=True)\n"
            "dst = sqlite3.connect(':memory:')\n"
            "src.backup(dst)\n"
            "b = bytearray(dst.serialize())\n"
            # The live database is in WAL mode and the copy inherits that flag; mark the copy as a
            # plain rollback-journal file (header bytes 18-19) so it opens anywhere. Alfred re-enables WAL.
            "b[18] = b[19] = 1\n"
            "sys.stdout.buffer.write(bytes(b))\n")
# Runs in a throwaway container with the target volume at /data: bytes on stdin -> alfred.db.
WRITE_DB = ("import os, sys\n"
            "data = sys.stdin.buffer.read()\n"
            "for f in ('/data/alfred.db-wal', '/data/alfred.db-shm'):\n"
            "    os.path.exists(f) and os.remove(f)\n"
            "open('/data/alfred.db.tmp', 'wb').write(data)\n"
            "os.replace('/data/alfred.db.tmp', '/data/alfred.db')\n"
            "print(len(data))\n")


def docker(args: list[str], data: bytes | None = None, timeout: int = 300) -> bytes:
    """Run a docker command (no shell) and return stdout bytes.

    Raises:
        RuntimeError: With docker's error text if the command fails.
    """
    proc = subprocess.run(["docker", *args], cwd=ROOT, input=data, capture_output=True, timeout=timeout)  # nosec B603
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode(errors="replace").strip()[-500:])
    return proc.stdout


def sha256(data: bytes) -> str:
    """Hex SHA-256 of ``data``."""
    return hashlib.sha256(data).hexdigest()


def table_counts(db_bytes: bytes) -> dict[str, int]:
    """Row count per table, from a database image held in memory."""
    con = sqlite3.connect(":memory:")
    try:
        con.deserialize(db_bytes)
        check = con.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise ValueError(f"database integrity check failed: {check}")
        names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {n: con.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in names}  # nosec B608 - names from sqlite_master
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"not a usable database: {exc}") from exc
    finally:
        con.close()


def snapshot_db() -> bytes:
    """A consistent copy of the live database (taken inside the running orchestrator)."""
    data = docker(["compose", "exec", "-T", "orchestrator", "python", "-c", SNAPSHOT])
    table_counts(data)   # raises if it isn't a sound database
    return data


def _write_private(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path``, owner-only (0600) from the moment the file exists on POSIX."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    if os.name == "posix":
        os.chmod(path, 0o600)   # an existing file keeps its old mode through os.open


def create(dest: Path, keep: int, include_secrets: bool) -> Path:
    """Write a new backup archive into ``dest`` and prune old ones beyond ``keep``.

    Args:
        dest: Folder for the archive (created if missing).
        keep: Newest archives to keep in ``dest``; 0 keeps all.
        include_secrets: Also store the root ``.env`` and every ``agents/*/.env``.

    Returns:
        The path of the new archive (mode 0600 on POSIX).

    Raises:
        RuntimeError: If the database snapshot can't be taken (orchestrator not running).
        ValueError: If the snapshot isn't a sound database.
    """
    files: dict[str, bytes] = {"alfred.db": snapshot_db()}
    for rel in CONFIG_FILES:
        if (ROOT / rel).exists():
            files[rel] = (ROOT / rel).read_bytes()
    if include_secrets:
        for p in [ROOT / ".env", *sorted(ROOT.glob("agents/*/.env"))]:
            rel = p.relative_to(ROOT).as_posix()
            if p.exists() and ALLOWED_NAME.fullmatch(rel):   # only names verify/restore accept
                files[rel] = p.read_bytes()
    manifest = {"format": FORMAT, "created": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "includes_secrets": include_secrets, "tables": table_counts(files["alfred.db"]),
                "files": {k: {"bytes": len(v), "sha256": sha256(v)} for k, v in files.items()}}
    dest.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = dest / f"alfred-backup-{stamp}{'-with-secrets' if include_secrets else ''}.tar.gz"
    tmp = out.with_suffix(".tmp")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in [("manifest.json", json.dumps(manifest, indent=2).encode()), *files.items()]:
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o600, int(dt.datetime.now().timestamp())
            tar.addfile(info, io.BytesIO(data))
    # Owner-only from creation: it holds your data (and maybe secrets); never briefly world-readable.
    _write_private(tmp, buf.getvalue())
    os.replace(tmp, out)
    for old in sorted(dest.glob("alfred-backup-*.tar.gz"))[:-keep] if keep > 0 else []:
        old.unlink()
    return out


def read_archive(path: Path) -> tuple[dict, dict[str, bytes]]:
    """Open and fully verify an archive.

    Nothing is extracted to disk here. Every entry must be a regular file whose
    name is on the :data:`ALLOWED_NAME` allowlist, so a crafted archive (even
    one with a matching manifest) can't make :func:`restore` write elsewhere.

    Returns:
        ``(manifest, files)``: the parsed manifest and ``{name: bytes}`` without the manifest.

    Raises:
        ValueError: If an entry isn't a regular file, has a name off the allowlist, repeats,
            or the archive is too big; if the manifest is missing or malformed, a file is
            missing or extra, a checksum doesn't match, or the database is unsound.
    """
    files: dict[str, bytes] = {}
    total = 0
    with tarfile.open(path, "r:gz") as tar:
        for m in tar:   # streamed, so the size cap applies before everything is decompressed
            if not m.isfile():
                raise ValueError(f"unexpected entry {m.name!r}")
            if m.name != "manifest.json" and not ALLOWED_NAME.fullmatch(m.name):
                raise ValueError(f"unexpected file name {m.name!r}")
            if m.name in files:
                raise ValueError(f"duplicate entry {m.name!r}")
            total += m.size
            if total > MAX_ARCHIVE_BYTES:
                raise ValueError("archive is too large to be an Alfred backup")
            f = tar.extractfile(m)
            files[m.name] = f.read() if f else b""
    if "manifest.json" not in files:
        raise ValueError("no manifest.json: not an Alfred backup")
    manifest = json.loads(files.pop("manifest.json"))
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        fmt = manifest.get("format") if isinstance(manifest, dict) else None
        raise ValueError(f"unknown backup format {fmt!r}")
    expected, tables = manifest.get("files"), manifest.get("tables")
    if (not isinstance(expected, dict) or not isinstance(tables, dict)
            or not all(isinstance(m, dict) and isinstance(m.get("sha256"), str) for m in expected.values())):
        raise ValueError("malformed manifest")
    if set(expected) != set(files):
        raise ValueError(f"file list doesn't match the manifest: {sorted(set(expected) ^ set(files))}")
    if "alfred.db" not in files:
        raise ValueError("no alfred.db in the archive")
    for name, meta in expected.items():
        if sha256(files[name]) != meta["sha256"]:
            raise ValueError(f"{name}: checksum mismatch (corrupt or altered)")
    counts = table_counts(files["alfred.db"])
    if counts != tables:
        raise ValueError("database contents don't match the manifest")
    return manifest, files


def restore_db(db: bytes, volume: str) -> None:
    """Write ``db`` into ``volume`` as alfred.db, using the orchestrator image in a throwaway container."""
    docker(["run", "--rm", "-i", "--network", "none", "--user", "10001", "-v", f"{volume}:/data",
            "--entrypoint", "python", "alfred/orchestrator:latest", "-c", WRITE_DB], data=db)


def volume_db(volume: str) -> bytes:
    """Read alfred.db (consistently) out of a volume."""
    return docker(["run", "--rm", "--network", "none", "--user", "10001", "-v", f"{volume}:/data:ro",
                   "--entrypoint", "python", "alfred/orchestrator:latest", "-c", SNAPSHOT])


def restore(path: Path, volume: str, overwrite_files: bool) -> None:
    """Replace the live database (and missing config/secret files) from a verified archive.

    Args:
        path: The archive; fully verified by :func:`read_archive` before anything changes.
        volume: Docker volume holding ``alfred.db`` (the live one stops/starts the orchestrator).
        overwrite_files: Replace existing config/``.env`` files too (default: keep them).

    Raises:
        ValueError: If the archive fails verification (nothing is changed).
        RuntimeError: If a docker command fails.
    """
    manifest, files = read_archive(path)
    live = volume == VOLUME
    if live:
        try:
            safety = path.with_name(path.name.replace(".tar.gz", "") + ".replaced-db.sqlite")
            _write_private(safety, snapshot_db())   # your data: owner-only, like the archive
            print(f"  kept the current database as {safety.name}")
        except RuntimeError:
            print("  (orchestrator not running: no copy of the current database kept)")
        docker(["compose", "stop", "orchestrator"])
    try:
        restore_db(files["alfred.db"], volume)
    finally:
        if live:
            docker(["compose", "start", "orchestrator"])
    for name, data in files.items():
        if name == "alfred.db":
            continue
        target = ROOT / name
        if target.exists() and not overwrite_files:
            print(f"  kept existing {name} (use --overwrite-files to replace it)")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if SECRET_NAME.search(name):
            _write_private(target, data)    # secrets: owner-only, like bootstrap's chmod 600
        else:
            target.write_bytes(data)
        print(f"  restored {name}")
    print(f"  database restored: {sum(manifest['tables'].values())} rows in {len(manifest['tables'])} tables")


def drill() -> int:
    """Restore drill without touching the live system: backup -> scratch volume -> compare -> remove."""
    scratch = "alfred_restore_drill"
    path = create(DEFAULT_DEST, keep=14, include_secrets=False)
    manifest, files = read_archive(path)
    print(f"  backup {path.name}: {len(files)} file(s), {sum(manifest['tables'].values())} rows, verified")
    docker(["volume", "create", scratch])
    try:
        restore_db(files["alfred.db"], scratch)
        back = table_counts(volume_db(scratch))
    finally:
        docker(["volume", "rm", "-f", scratch])
    same = back == manifest["tables"]
    print(f"  restored into a scratch volume: {'identical' if same else 'DIFFERENT'} ({len(back)} tables)")
    print("RESTORE DRILL PASSED" if same else "RESTORE DRILL FAILED")
    return 0 if same else 1


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    ap = argparse.ArgumentParser(description="Alfred backups")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="write a new backup")
    c.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    c.add_argument("--keep", type=int, default=14, help="newest backups to keep in --dest (0 = keep all)")
    c.add_argument("--include-secrets", action="store_true", help=".env files too (store it like a password)")
    v = sub.add_parser("verify", help="check an archive's checksums and database")
    v.add_argument("archive", type=Path)
    r = sub.add_parser("restore", help="replace the live database from an archive")
    r.add_argument("archive", type=Path)
    r.add_argument("--yes", action="store_true", help="confirm: the live database will be replaced")
    r.add_argument("--overwrite-files", action="store_true", help="also replace existing config/.env files")
    r.add_argument("--volume", default=VOLUME, help=argparse.SUPPRESS)
    sub.add_parser("drill", help="backup + restore into a scratch volume + compare (touches nothing live)")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "create":
            out = create(args.dest, args.keep, args.include_secrets)
            print(f"Backup written: {out}" + ("  (contains SECRETS: store it like a password)"
                                              if args.include_secrets else ""))
        elif args.cmd == "verify":
            manifest, files = read_archive(args.archive)
            print(f"OK: {manifest['created']}, {len(files)} file(s), tables {manifest['tables']}"
                  + (", includes secrets" if manifest["includes_secrets"] else ""))
        elif args.cmd == "restore":
            if not args.yes:
                print("Restoring replaces the live database. Re-run with --yes to confirm.")
                return 2
            restore(args.archive, args.volume, args.overwrite_files)
        else:
            return drill()
    except (RuntimeError, ValueError, OSError, tarfile.TarError) as exc:
        print(f"ERROR: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
