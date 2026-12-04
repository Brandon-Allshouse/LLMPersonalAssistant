"""Orchestrator settings, read from the environment and ``/config``.

Secrets come only from environment variables (populated from the git-ignored
root ``.env``). Non-secret settings come from YAML in ``config/``, always
parsed with ``yaml.safe_load``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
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
        data_dir: Writable folder for the SQLite database.
        timezone: Owner's timezone (``TZ``), used for budget days/months.
        llm_backend: ``api`` (the only built backend).
        anthropic_api_key: API key, or empty (model calls then fail politely).
        discord_token: Bot token, or empty (Discord is then skipped).
        owner_discord_id: The only Discord user Alfred serves (0 = unset).
        voice_api_token: Bearer token the native voice listener uses for ``/api/voice`` only.
        audio_output: Where mic replies are spoken: ``local``, ``discord`` or ``both``.
        voice_url: The voice container's address on ``net_voice``.
        docker_url: The Docker proxy's address on ``net_docker``.

    Secrets are excluded from ``repr`` so they can never end up in a log line.
    """

    profile: str
    config_dir: Path
    runtime_dir: Path
    status_token: str = field(repr=False)
    public_port: int
    gateway_port: int
    data_dir: Path = Path("/data")
    timezone: str = "UTC"
    llm_backend: str = "api"
    anthropic_api_key: str = field(default="", repr=False)
    discord_token: str = field(default="", repr=False)
    owner_discord_id: int = 0
    voice_api_token: str = field(default="", repr=False)
    audio_output: str = "local"
    voice_url: str = "http://voice:8300"
    docker_url: str = "http://docker-proxy:8400"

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
        backend = os.environ.get("LLM_BACKEND", "api")
        if backend != "api":
            raise RuntimeError(f"LLM_BACKEND={backend!r} is not supported; use 'api' (see README)")
        owner_id = os.environ.get("OWNER_DISCORD_ID", "0").strip()
        if not owner_id.isdigit():
            raise RuntimeError("OWNER_DISCORD_ID must be a numeric Discord user ID")
        discord_token = os.environ.get("DISCORD_BOT_TOKEN", "")
        if discord_token.startswith("replace-with"):
            discord_token = ""
        audio_output = os.environ.get("AUDIO_OUTPUT", "local" if profile == "dev" else "discord")
        if audio_output not in {"local", "discord", "both"}:
            raise RuntimeError("AUDIO_OUTPUT must be local, discord or both")
        voice_token = os.environ.get("VOICE_API_TOKEN", "")
        if voice_token.startswith("replace-with"):
            voice_token = ""        # placeholder: /api/voice stays closed
        if voice_token and (len(voice_token) < 24 or voice_token == token):
            raise RuntimeError("VOICE_API_TOKEN must be 24+ random characters, different from STATUS_PAGE_TOKEN")
        return cls(
            profile=profile,
            config_dir=Path(os.environ.get("ALFRED_CONFIG_DIR", "/config")),
            runtime_dir=Path(os.environ.get("ALFRED_RUNTIME_DIR", "/run/alfred")),
            status_token=token,
            public_port=int(os.environ.get("ALFRED_PUBLIC_PORT", "8100")),
            gateway_port=int(os.environ.get("ALFRED_GATEWAY_PORT", "8200")),
            data_dir=Path(os.environ.get("ALFRED_DATA_DIR", "/data")),
            timezone=os.environ.get("TZ", "UTC"),
            llm_backend=backend,
            anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
            discord_token=discord_token,
            owner_discord_id=int(owner_id),
            voice_api_token=voice_token,
            audio_output=audio_output,
            voice_url=os.environ.get("ALFRED_VOICE_URL", "http://voice:8300"),
            docker_url=os.environ.get("ALFRED_DOCKER_URL", "http://docker-proxy:8400"),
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
