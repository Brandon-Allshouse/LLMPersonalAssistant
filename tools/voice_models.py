"""Download the voice models into ``data/voice-models`` (git-ignored), with checksums.

Usage::

    python tools/voice_models.py            # everything needed (wake word, Whisper, candidate voices)
    python tools/voice_models.py --verify   # re-check every file against the lock, download nothing

Sources are fixed HTTPS URLs (openWakeWord's GitHub release, Hugging Face).
Each file's SHA-256 is recorded in ``config/voice-models.lock.yaml`` the
first time it is fetched (commit that file). After that, a download whose hash
differs is rejected and deleted, so a swapped model can't slip in silently.

Layout::

    data/voice-models/wakeword/  alfred.onnx hey_jarvis_v0.1.onnx melspectrogram.onnx embedding_model.onnx silero_vad.onnx
    data/voice-models/whisper/<model>/  model.bin config.json tokenizer.json vocabulary.txt
    data/voice-models/piper/<voice>.onnx(.json)
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "data" / "voice-models"
LOCK = ROOT / "config" / "voice-models.lock.yaml"

OWW = "https://github.com/dscripka/openWakeWord/releases/download/v0.5.1/"
HF = "https://huggingface.co/"
ALFRED_WAKEWORD = ("https://raw.githubusercontent.com/fwartner/home-assistant-wakewords-collection/"
                   "main/en/alfred/alfred.onnx")
WHISPER_FILES = ["model.bin", "config.json", "tokenizer.json", "vocabulary.txt"]
PIPER_VOICES = {   # en_GB voices with male speakers (see voice/samples.py)
    "en_GB-alan-medium": "en/en_GB/alan/medium",
    "en_GB-northern_english_male-medium": "en/en_GB/northern_english_male/medium",
    "en_GB-semaine-medium": "en/en_GB/semaine/medium",
    "en_GB-vctk-medium": "en/en_GB/vctk/medium",
}
MAX_BYTES = 600 * 1024 * 1024


def plan(whisper: list[str], voices: list[str]) -> dict[str, str]:
    """Relative target path -> URL for everything to download."""
    files = {f"wakeword/{n}": OWW + n for n in
             ("hey_jarvis_v0.1.onnx", "melspectrogram.onnx", "embedding_model.onnx", "silero_vad.onnx")}
    # "Alfred" wake word: a community model trained with openWakeWord's own pipeline (MIT-licensed collection).
    files["wakeword/alfred.onnx"] = ALFRED_WAKEWORD
    for m in whisper:
        files.update({f"whisper/{m}/{f}": f"{HF}Systran/faster-whisper-{m}/resolve/main/{f}" for f in WHISPER_FILES})
    for v in voices:
        base = f"{HF}rhasspy/piper-voices/resolve/main/{PIPER_VOICES[v]}/{v}"
        files[f"piper/{v}.onnx"] = base + ".onnx"
        files[f"piper/{v}.onnx.json"] = base + ".onnx.json"
    return files


def sha256(path: Path) -> str:
    """Hex SHA-256 of a file."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def read_lock(path: Path = LOCK) -> dict[str, str]:
    """The recorded hashes (empty if there's no lock yet)."""
    if not path.exists():
        return {}
    return {str(k): str(v) for k, v in ((yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("sha256") or {}).items()}


def write_lock(hashes: dict[str, str], path: Path = LOCK) -> None:
    """Save the hashes, sorted, with a header."""
    path.write_text("# Voice model checksums, written by tools/voice_models.py on first download. Commit it.\n"
                    + yaml.safe_dump({"sha256": dict(sorted(hashes.items()))}), encoding="utf-8", newline="\n")


def check(rel: str, path: Path, lock: dict[str, str]) -> bool:
    """True if the file matches its locked hash; records the hash if it has none (first download).

    Raises:
        ValueError: On a hash mismatch (the caller deletes the file).
    """
    digest = sha256(path)
    if rel not in lock:
        lock[rel] = digest
        return True
    if lock[rel] != digest:
        raise ValueError(f"{rel}: checksum mismatch (expected {lock[rel][:12]}..., got {digest[:12]}...)")
    return True


def fetch(url: str, dest: Path) -> None:
    """Download over HTTPS to ``dest`` via a temporary file, with a size cap."""
    if not url.startswith("https://"):
        raise ValueError("only https downloads are allowed")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "alfred-voice-models"})
    with urllib.request.urlopen(req, timeout=60) as resp, tmp.open("wb") as out:  # noqa: S310 - https only, checked above
        total = 0
        while block := resp.read(1 << 20):
            total += len(block)
            if total > MAX_BYTES:
                raise ValueError(f"{url} is larger than {MAX_BYTES} bytes")
            out.write(block)
    tmp.replace(dest)


def main(argv: list[str] | None = None) -> int:
    """Download (or with ``--verify`` just check) every model file."""
    ap = argparse.ArgumentParser(description="Download Alfred's voice models")
    ap.add_argument("--whisper", nargs="*", default=["base.en", "small.en"])
    ap.add_argument("--voices", nargs="*", default=list(PIPER_VOICES), choices=list(PIPER_VOICES))
    ap.add_argument("--verify", action="store_true", help="check existing files only")
    args = ap.parse_args(argv)
    lock, bad = read_lock(), 0
    for rel, url in plan(args.whisper, args.voices).items():
        path = MODELS / rel
        if not path.exists():
            if args.verify:
                print(f"missing  {rel}")
                bad += 1
                continue
            print(f"download {rel}", flush=True)
            fetch(url, path)
        try:
            check(rel, path, lock)
            print(f"ok       {rel}")
        except ValueError as exc:
            print(f"REJECTED {exc}")
            path.unlink()
            bad += 1
    if not args.verify:
        write_lock(lock)
    print("All voice models present and verified." if not bad else f"{bad} problem(s).")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
