"""Manifest validation: the manifest is the only source of truth for permissions."""

from __future__ import annotations

import pytest

from alfred_agent.manifest import ManifestError, load_manifest


def test_valid_manifest_loads(make_agent) -> None:
    m = load_manifest(make_agent(), expected_name="demo")
    assert m.name == "demo"
    assert m.tools == ("allowed_tool",)
    assert m.output_schema["required"] == ["value"]
    assert m.mem_limit == "256m"


def test_name_must_match_folder(make_agent) -> None:
    with pytest.raises(ManifestError, match="does not match"):
        load_manifest(make_agent(), expected_name="weather")


def test_unknown_field_rejected(make_agent) -> None:
    with pytest.raises(ManifestError, match="Additional properties"):
        load_manifest(make_agent(can_do_anything=True))


@pytest.mark.parametrize("domain", [
    "1.2.3.4",                        # raw IP
    "*.example.com",                  # wildcard
    "example.com:8080",               # only 443/993 allowed
    "example.com:25",                 # no SMTP, ever
    "localhost",                      # no dot
    "example.com\nhttp_access allow all",  # squid directive injection
    "Example.COM",                    # must be lowercase
    "-bad.example.com",
])
def test_bad_egress_rejected(make_agent, domain: str) -> None:
    with pytest.raises(ManifestError):
        load_manifest(make_agent(egress=[domain]))


def test_good_egress_accepted(make_agent) -> None:
    m = load_manifest(make_agent(egress=["api.open-meteo.com", "feeds.npr.org", "imap.gmail.com:993"]))
    assert m.egress == ("api.open-meteo.com", "feeds.npr.org", "imap.gmail.com:993")


def test_schedule_must_use_declared_task_type(make_agent) -> None:
    with pytest.raises(ManifestError, match="undeclared task types"):
        load_manifest(make_agent(schedule=[{"cron": "*/30 7-22 * * *", "task_type": "other"}]))


def test_missing_output_schema_file(make_agent) -> None:
    d = make_agent()
    (d / "schema.json").unlink()
    with pytest.raises(ManifestError, match="output schema not found"):
        load_manifest(d)


def test_yaml_is_safe_loaded(make_agent) -> None:
    d = make_agent()
    (d / "agent.yaml").write_text("!!python/object/apply:os.system ['echo pwned']\n", encoding="utf-8")
    with pytest.raises(ManifestError, match="invalid YAML"):
        load_manifest(d)


def test_payload_schema_validated(make_agent) -> None:
    assert load_manifest(make_agent(payload_schema={"type": "object"})).payload_schema == {"type": "object"}
    with pytest.raises(ManifestError, match="payload_schema"):
        load_manifest(make_agent("demo_bad", payload_schema={"type": "not-a-type"}))
