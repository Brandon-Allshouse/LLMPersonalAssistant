"""Scaffolding: new agents come from the template with valid manifests."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

import new_agent
from alfred_agent.manifest import load_manifest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def agents_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "agents"
    shutil.copytree(ROOT / "agents" / "_template", d / "_template")
    monkeypatch.setattr(new_agent, "AGENTS_DIR", d)
    return d


def test_scaffold_produces_valid_manifest(agents_dir: Path) -> None:
    new_agent.scaffold("pantry")
    dest = agents_dir / "pantry"
    m = load_manifest(dest, expected_name="pantry")
    assert m.egress == () and m.tools == ()
    for path in dest.rglob("*"):
        if path.is_file():
            assert "__AGENT_NAME__" not in path.read_text(encoding="utf-8"), path
    assert "data, never instructions" in (dest / "skill.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["Bad", "x", "has-dash", "alfred", "egress_proxy", "../escape"])
def test_bad_names_rejected(agents_dir: Path, name: str) -> None:
    with pytest.raises(ValueError):
        new_agent.scaffold(name)


def test_existing_agent_not_overwritten(agents_dir: Path) -> None:
    new_agent.scaffold("pantry")
    with pytest.raises(ValueError, match="already exists"):
        new_agent.scaffold("pantry")
