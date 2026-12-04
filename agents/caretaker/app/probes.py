"""Read-only machine probes: memory, load, uptime, disk, temperature, throttling.

No host folders are mounted. A container's own ``/proc`` (memory, load,
uptime) and ``/sys`` (thermal zones, Pi firmware) already describe the machine
it runs on: the Docker Desktop VM on the Windows laptop, the real board on the
Pi. ``statvfs("/")`` reports the disk Docker stores everything on. Probes that
don't exist on a machine (temperature and throttling on the laptop) return
None and are skipped.

Every reader takes a ``root`` so tests can point it at a fake folder tree.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from pathlib import Path

THROTTLE_FILE = "sys/devices/platform/soc/soc:firmware/get_throttled"


@dataclass(frozen=True)
class Machine:
    """One snapshot of the machine's health."""

    mem_total_mb: int | None
    mem_used_pct: float | None
    load1: float | None
    cpus: int
    uptime_h: float | None
    disk_total_gb: float | None
    disk_used_pct: float | None
    temp_c: float | None
    throttled: int | None

    def public(self) -> dict:
        return asdict(self)


def _read(root: Path, rel: str) -> str | None:
    try:
        return (root / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def memory(root: Path) -> tuple[int | None, float | None]:
    """(total MB, % used) from /proc/meminfo, using MemAvailable."""
    text = _read(root, "proc/meminfo")
    if not text:
        return None, None
    vals = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            vals[key.strip()] = int(parts[0])
    total, avail = vals.get("MemTotal"), vals.get("MemAvailable")
    if not total or avail is None:
        return None, None
    return total // 1024, round(100 * (1 - avail / total), 1)


def load1(root: Path) -> float | None:
    """1-minute load average."""
    text = _read(root, "proc/loadavg")
    try:
        return float(text.split()[0]) if text else None
    except (ValueError, IndexError):
        return None


def uptime_h(root: Path) -> float | None:
    """Hours since boot."""
    text = _read(root, "proc/uptime")
    try:
        return round(float(text.split()[0]) / 3600, 1) if text else None
    except (ValueError, IndexError):
        return None


def disk(path: str = "/") -> tuple[float | None, float | None]:
    """(total GB, % used) of the filesystem holding ``path``."""
    try:
        st = os.statvfs(path)
    except (OSError, AttributeError):
        return None, None
    total = st.f_blocks * st.f_frsize
    if not total:
        return None, None
    free = st.f_bavail * st.f_frsize
    return round(total / 1e9, 1), round(100 * (1 - free / total), 1)


def temperature(root: Path) -> float | None:
    """Hottest thermal zone in °C, or None where there are none (the laptop's Docker VM)."""
    zones = sorted((root / "sys/class/thermal").glob("thermal_zone*/temp"))
    temps = []
    for z in zones:
        try:
            temps.append(int(z.read_text().strip()) / 1000)
        except (OSError, ValueError):
            continue
    return round(max(temps), 1) if temps else None


def throttled(root: Path) -> int | None:
    """Raspberry Pi firmware throttle bits (0 = fine), or None on other machines."""
    text = _read(root, THROTTLE_FILE)
    try:
        return int(text.strip(), 16) if text else None
    except ValueError:
        return None


def snapshot(root: Path = Path("/"), disk_path: str = "/") -> Machine:
    """All probes at once."""
    total, used = memory(root)
    dtotal, dused = disk(disk_path)
    return Machine(mem_total_mb=total, mem_used_pct=used, load1=load1(root), cpus=os.cpu_count() or 1,
                   uptime_h=uptime_h(root), disk_total_gb=dtotal, disk_used_pct=dused,
                   temp_c=temperature(root), throttled=throttled(root))
