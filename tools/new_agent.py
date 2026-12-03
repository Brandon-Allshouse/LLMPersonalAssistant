"""Scaffold a new agent from ``agents/_template``.

Usage (from the repo root)::

    python tools/new_agent.py <name>

Then fill in ``agents/<name>/agent.yaml`` and ``skill.md``, write the tools in
``app/main.py``, and run ``python tools/gen_compose.py``. Every agent is created
this way so it gets the same manifest, rules block and container hardening.
"""

from __future__ import annotations

import argparse
import shutil
import sys

from _common import AGENTS_DIR, validate_agent_name

PLACEHOLDER = "__AGENT_NAME__"
TEXT_SUFFIXES = {".py", ".yaml", ".yml", ".md", ".json", ".txt", ".example", ""}


def scaffold(name: str) -> None:
    """Copy the template to ``agents/<name>`` and substitute the name.

    Raises:
        ValueError: If the name is invalid/reserved or the folder already exists.
    """
    validate_agent_name(name)
    dest = AGENTS_DIR / name
    if dest.exists():
        raise ValueError(f"{dest} already exists")
    shutil.copytree(AGENTS_DIR / "_template", dest,
                    ignore=shutil.ignore_patterns("__pycache__", ".env"))
    for path in dest.rglob("*"):
        if path.is_file() and (path.suffix in TEXT_SUFFIXES or path.name == "Dockerfile"):
            text = path.read_text(encoding="utf-8")
            if PLACEHOLDER in text:
                path.write_text(text.replace(PLACEHOLDER, name), encoding="utf-8", newline="\n")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description="Scaffold a new Alfred agent.")
    parser.add_argument("name", help="agent name: lowercase letters, digits, underscores")
    args = parser.parse_args(argv)
    try:
        scaffold(args.name)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"created agents/{args.name}/")
    print("next: edit agent.yaml + skill.md + app/main.py, then run: python tools/gen_compose.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
