"""Load and validate agent manifests (``agents/<name>/agent.yaml``).

The manifest is the single source of truth for what an agent may do. It is
validated against ``manifest.schema.json`` both inside the agent container (by
the SDK at startup) and on the host (by ``tools/gen_compose.py``), so a bad
manifest can neither start nor be wired into Compose.

This module deliberately depends only on PyYAML and jsonschema so the host
tooling can import it without the web stack.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema
import yaml

_SCHEMA_PATH = Path(__file__).with_name("manifest.schema.json")
MANIFEST_SCHEMA: dict[str, Any] = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


class ManifestError(ValueError):
    """Raised when a manifest or its output schema is missing or invalid."""


@dataclass(frozen=True)
class Manifest:
    """A validated agent manifest.

    Attributes mirror the fields documented in ``manifest.schema.json``.
    ``output_schema`` holds the *parsed* JSON Schema the agent's ``result``
    must satisfy, not the filename.
    """

    name: str
    description: str
    version: int
    model_tier: str
    task_types: tuple[str, ...]
    tools: tuple[str, ...]
    egress: tuple[str, ...]
    secrets: tuple[str, ...]
    output_schema: dict[str, Any]
    escalation_allowed: bool = False
    proposed_actions: tuple[str, ...] = ()
    schedule: tuple[dict[str, Any], ...] = ()
    budget_usd_per_day: float = 0.0
    mem_limit: str = "256m"
    pids_limit: int = 64
    payload_schema: dict[str, Any] | None = None
    owner_context: tuple[str, ...] = ("address_as", "timezone")
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


def load_manifest(agent_dir: str | Path, *, expected_name: str | None = None) -> Manifest:
    """Load, validate and return the manifest in ``agent_dir``.

    Args:
        agent_dir: Folder containing ``agent.yaml`` and its output schema file.
        expected_name: If given, the manifest's ``name`` must equal it (the
            folder name on the host, ``AGENT_NAME`` inside the container). This
            stops one agent's folder from claiming another agent's identity.

    Returns:
        The validated :class:`Manifest`.

    Raises:
        ManifestError: If the file is missing, is not valid YAML, fails the
            schema, names the wrong agent, or its output schema is unusable.
    """
    agent_dir = Path(agent_dir)
    path = agent_dir / "agent.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ManifestError(f"{path}: not found") from exc
    except yaml.YAMLError as exc:
        raise ManifestError(f"{path}: invalid YAML: {exc}") from exc

    if not isinstance(data, dict):
        raise ManifestError(f"{path}: top level must be a mapping")

    validator = jsonschema.Draft202012Validator(MANIFEST_SCHEMA)
    errors = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
    if errors:
        detail = "; ".join(f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in errors)
        raise ManifestError(f"{path}: {detail}")

    if expected_name is not None and data["name"] != expected_name:
        raise ManifestError(f"{path}: name {data['name']!r} does not match expected {expected_name!r}")

    unknown_sched = {s["task_type"] for s in data.get("schedule", [])} - set(data["task_types"])
    if unknown_sched:
        raise ManifestError(f"{path}: schedule uses undeclared task types {sorted(unknown_sched)}")

    if "payload_schema" in data:
        try:
            jsonschema.Draft202012Validator.check_schema(data["payload_schema"])
        except jsonschema.SchemaError as exc:
            raise ManifestError(f"{path}: invalid payload_schema: {exc.message}") from exc

    schema_path = agent_dir / data["output_schema"]
    try:
        output_schema = json.loads(schema_path.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator.check_schema(output_schema)
    except FileNotFoundError as exc:
        raise ManifestError(f"{schema_path}: output schema not found") from exc
    except (json.JSONDecodeError, jsonschema.SchemaError) as exc:
        raise ManifestError(f"{schema_path}: invalid output schema: {exc}") from exc

    return Manifest(
        name=data["name"],
        description=data["description"],
        version=data["version"],
        model_tier=data["model_tier"],
        task_types=tuple(data["task_types"]),
        tools=tuple(data["tools"]),
        egress=tuple(data["egress"]),
        secrets=tuple(data["secrets"]),
        output_schema=output_schema,
        escalation_allowed=data.get("escalation_allowed", False),
        proposed_actions=tuple(data.get("proposed_actions", [])),
        schedule=tuple(data.get("schedule", [])),
        budget_usd_per_day=float(data.get("budget_usd_per_day", 0.0)),
        mem_limit=data.get("mem_limit", "256m"),
        pids_limit=data.get("pids_limit", 64),
        payload_schema=data.get("payload_schema"),
        owner_context=tuple(data.get("owner_context", ("address_as", "timezone"))),
        raw=data,
    )
