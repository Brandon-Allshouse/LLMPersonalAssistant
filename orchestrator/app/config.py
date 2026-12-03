"""Orchestrator settings, read from the environment and ``/config``.

Secrets come only from environment variables (populated from the git-ignored
root ``.env``). Non-secret settings come from YAML in ``config/``, always
parsed with ``yaml.safe_load``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class Settings:
    """Runtime settings for the orchestrator.

    Attributes:
        profile: ``dev`` (Windows laptop) or ``pi`` (Raspberry Pi 5).
        config_dir: Folder holding models.yaml, budget.yaml, owner.yaml.
        runtime_dir: Folder with the generated registry.json and tokens.json.
        status_token: Bearer token for the local API / status page.
        public_port: Port for status page + local API (published to localhost only in dev).
        gateway_port: Port for the LLM gateway, reachable only on agent networks.
    """

    profile: str
    config_dir: Path
    runtime_dir: Path
    status_token: str
    public_port: int
    gateway_port: int

    @classmethod
    def from_env(cls) -> "Settings":
        """Build settings from environment variables.

        Raises:
            RuntimeError: If ``STATUS_PAGE_TOKEN`` is missing or too short, so the
                API can never start unprotected.
        """
        token = os.environ.get("STATUS_PAGE_TOKEN", "")
        if len(token) < 24 or token.startswith("replace-with"):
            raise RuntimeError("STATUS_PAGE_TOKEN must be set to a random string of 24+ characters")
        profile = os.environ.get("PROFILE", "dev")
        if profile not in {"dev", "pi"}:
            raise RuntimeError(f"PROFILE must be dev or pi, not {profile!r}")
        return cls(
            profile=profile,
            config_dir=Path(os.environ.get("ALFRED_CONFIG_DIR", "/config")),
            runtime_dir=Path(os.environ.get("ALFRED_RUNTIME_DIR", "/run/alfred")),
            status_token=token,
            public_port=int(os.environ.get("ALFRED_PUBLIC_PORT", "8100")),
            gateway_port=int(os.environ.get("ALFRED_GATEWAY_PORT", "8200")),
        )


def load_yaml(path: Path) -> dict[str, Any]:
    """Safely load a YAML mapping; an empty file gives ``{}``.

    Raises:
        ValueError: If the top level is not a mapping.
    """
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level must be a mapping")
    return data


def load_owner(config_dir: Path) -> dict[str, Any]:
    """Load ``owner.yaml``, falling back to ``owner.example.yaml`` if absent."""
    path = config_dir / "owner.yaml"
    if not path.exists():
        path = config_dir / "owner.example.yaml"
    return load_yaml(path)
