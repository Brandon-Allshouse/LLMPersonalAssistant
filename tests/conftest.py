"""Shared fixtures for the host-side suite.

* ``make_agent``: builds throwaway agent folders for SDK and generator tests.
* The no-network guard lives in ``tests/netguard.py`` and is loaded for every
  test (including ``agents/*/tests``) through ``-p tests.netguard`` in pytest.ini.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

import pytest
import yaml


DEFAULT_MANIFEST = {
    "name": "demo",
    "description": "A demo agent used only by the test suite.",
    "version": 1,
    "model_tier": "small",
    "task_types": ["do"],
    "tools": ["allowed_tool"],
    "egress": [],
    "secrets": [],
    "proposed_actions": ["create_reminder"],
    "output_schema": "schema.json",
}
DEFAULT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["value"],
    "properties": {"value": {"type": "integer"}},
}


@pytest.fixture()
def make_agent(tmp_path: Path) -> Callable[..., Path]:
    """Return a factory writing ``<tmp>/agents/<name>/`` with a manifest and schema."""

    def _make(name: str = "demo", **overrides: object) -> Path:
        d = tmp_path / "agents" / name
        d.mkdir(parents=True)
        manifest = {**DEFAULT_MANIFEST, "name": name, **overrides}
        (d / "agent.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
        (d / "schema.json").write_text(json.dumps(DEFAULT_SCHEMA), encoding="utf-8")
        (d / "skill.md").write_text("# demo\n", encoding="utf-8")
        return d

    return _make
