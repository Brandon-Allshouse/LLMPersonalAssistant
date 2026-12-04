"""Build every image for the Raspberry Pi (linux/arm64) and smoke-test it, from any machine.

Usage (repo root; Docker Desktop emulates arm64, so this is slow: ~15-40 min)::

    python tools/arch_check.py                 # all images
    python tools/arch_check.py voice orchestrator

Each image is built with ``docker buildx build --platform linux/arm64`` and then
**run** under emulation with a test that exercises its real dependencies:

* agents: the SDK loads the manifest and registers the agent (wrong deps or a
  bad manifest fail here);
* orchestrator: every module imports, including discord.py and Jinja2;
* voice: Piper speaks a sentence and Whisper transcribes it back, on arm64;
* voice-listener: PortAudio loads, and the wake-word and VAD models score audio;
* docker-proxy: the app imports;
* egress-proxy: Squid parses the real config and generated rules.

Images are tagged ``alfred-arm64/<name>`` so they never replace the laptop's own.
"""

from __future__ import annotations

import argparse
import subprocess  # nosec B404 - fixed docker commands, no shell
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "data" / "voice-models"

VOICE_TEST = r'''
from pathlib import Path
import numpy as np
from voice.tts import PiperTTS
from voice.stt import LocalSTT
s = PiperTTS(Path("/models/piper/en_GB-vctk-medium.onnx"), "p254").synthesize("Good morning, the kettle is on.")
x = np.interp(np.arange(0, len(s.pcm), s.rate / 16000), np.arange(len(s.pcm)), s.pcm).astype(np.int16)
from voice.audio import to_wav
t = LocalSTT(Path("/models/whisper/base.en"), cpu_threads=4).transcribe(to_wav(x, 16000))
print("heard:", t.text)
words = t.text.lower()
assert "good morning" in words and " on" in words, t.text   # "kettle"/"cattle" is a fair synthetic-voice slip
'''
LISTENER_TEST = r'''
from pathlib import Path
import numpy as np, sounddevice
from voice.wakeword import WakeWord, SpeechDetector
ww = WakeWord(Path("/models"), "alfred", 0.4); vad = SpeechDetector(Path("/models"))
f = np.zeros(1280, dtype=np.int16)
print("portaudio", sounddevice.get_portaudio_version()[1], "wake", ww.score(f), "vad", vad.prob(f))
'''


def agent_targets() -> dict[str, dict]:
    out = {}
    for d in sorted((ROOT / "agents").iterdir()):
        if d.is_dir() and not d.name.startswith("_") and (d / "agent.yaml").exists():
            out[f"agent-{d.name}"] = {
                "dockerfile": f"agents/{d.name}/Dockerfile", "args": ["--build-arg", f"AGENT={d.name}"],
                "run": ["-e", f"AGENT_NAME={d.name}", "-e", "ALFRED_TASK_SECRET=" + "x" * 32],
                "cmd": ["python", "-c", "import app.main as m; print('registered', m.agent.manifest.name, "
                                        "sorted(m.agent.manifest.task_types))"]}
    return out


def targets() -> dict[str, dict]:
    t = {
        "orchestrator": {"dockerfile": "orchestrator/Dockerfile",
                         "cmd": ["python", "-c", "import app.main, app.discord_bot, app.status, jinja2, discord; "
                                                 "print('orchestrator imports ok, discord', discord.__version__)"]},
        "voice": {"dockerfile": "voice/Dockerfile", "run": ["-v", f"{MODELS}:/models:ro"],
                  "cmd": ["python", "-c", VOICE_TEST]},
        "voice-listener": {"dockerfile": "voice/Dockerfile.listener", "run": ["-v", f"{MODELS / 'wakeword'}:/models/wakeword:ro"],
                           "cmd": ["python", "-c", LISTENER_TEST]},
        "docker-proxy": {"dockerfile": "dockerproxy/Dockerfile",
                         "cmd": ["python", "-c", "import dockerproxy.app; print('docker proxy imports ok')"]},
        "egress-proxy": {"dockerfile": "egress-proxy/Dockerfile", "context": "egress-proxy",
                         "run": ["-v", f"{ROOT / 'egress-proxy' / 'generated'}:/etc/squid/alfred:ro"],
                         "cmd": ["squid", "-k", "parse", "-f", "/etc/squid/squid.conf"]},
    }
    t.update(agent_targets())
    return t


def sh(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",  # nosec B603
                          timeout=timeout)


def check(name: str, spec: dict) -> tuple[bool, str]:
    """Build one image for arm64 and run its smoke test; return (ok, note)."""
    tag = f"alfred-arm64/{name}:test"
    context = spec.get("context", ".")
    dockerfile = spec["dockerfile"] if context == "." else str(Path(spec["dockerfile"]).name)
    started = time.time()
    b = sh(["docker", "buildx", "build", "--platform", "linux/arm64", "--load", "-t", tag,
            "-f", str(ROOT / context / dockerfile) if context != "." else spec["dockerfile"],
            *spec.get("args", []), context], timeout=3600)
    if b.returncode != 0:
        return False, "build failed: " + b.stderr.strip()[-400:]
    r = sh(["docker", "run", "--rm", "--platform", "linux/arm64", "--network", "none", "--read-only",
            "--tmpfs", "/tmp", "--cap-drop", "ALL", *spec.get("run", []), tag, *spec["cmd"]], timeout=1800)  # nosec B108 - the container's private tmpfs
    out = (r.stdout.strip().splitlines() or [""])[-1][:120]
    if r.returncode != 0:
        return False, "smoke test failed: " + (r.stderr.strip() or r.stdout.strip())[-400:]
    return True, f"{out}  [{time.time() - started:.0f}s]"


def main(argv: list[str] | None = None) -> int:
    """Build + test the chosen images; exit 1 if any fails."""
    all_targets = targets()
    ap = argparse.ArgumentParser(description="arm64 build and smoke test")
    ap.add_argument("names", nargs="*", choices=[*all_targets, []], default=[])
    names = ap.parse_args(argv).names or list(all_targets)
    failed = 0
    for name in names:
        print(f"{name:<18}", end=" ", flush=True)
        ok, note = check(name, all_targets[name])
        print(("ok    " if ok else "FAIL  ") + note, flush=True)
        failed += not ok
    print(f"\n{'ALL IMAGES BUILD AND RUN ON ARM64' if not failed else f'{failed} IMAGE(S) FAILED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
