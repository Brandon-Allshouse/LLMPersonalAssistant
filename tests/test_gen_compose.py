"""Compose generation: isolation and hardening are produced for every agent."""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path

import pytest
import yaml

import gen_compose
from alfred_agent.manifest import load_manifest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def manifests(make_agent):
    return [
        load_manifest(make_agent("alpha", egress=["api.open-meteo.com"], mem_limit="96m")),
        load_manifest(make_agent("beta")),
    ]


@pytest.fixture()
def base() -> dict:
    return yaml.safe_load((ROOT / "compose.base.yml").read_text(encoding="utf-8"))


def test_every_agent_is_hardened(base, manifests) -> None:
    subnets = gen_compose.allocate_subnets(["alpha", "beta"], {})
    compose = gen_compose.build_compose(base, manifests, subnets)
    for name in ("alpha", "beta"):
        svc = compose["services"][f"agent-{name}"]
        assert svc["read_only"] is True
        assert svc["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in svc["security_opt"]
        assert svc["user"] == "10001:10001"
        assert svc["pids_limit"] >= 16 and svc["mem_limit"].endswith("m")
        assert "volumes" not in svc, "agents get no host mounts"
        assert "ports" not in svc, "agents are never published"
        assert list(svc["networks"]) == [f"net_{name}"], "agent joins only its own network"
        assert svc["logging"]["options"]["max-size"] == "10m"
    assert compose["services"]["agent-alpha"]["mem_limit"] == "96m"


def test_agent_networks_are_internal_and_private(base, manifests) -> None:
    subnets = gen_compose.allocate_subnets(["alpha", "beta"], {})
    compose = gen_compose.build_compose(base, manifests, subnets)
    for name in ("alpha", "beta"):
        net = compose["networks"][f"net_{name}"]
        assert net["internal"] is True
        members = [s for s, d in compose["services"].items() if f"net_{name}" in d.get("networks", {})]
        expected = {f"agent-{name}", "orchestrator"} | ({"egress-proxy"} if name == "alpha" else set())
        assert set(members) == expected
    assert compose["services"]["orchestrator"]["networks"]["net_alpha"] == {"aliases": ["alfred"]}


def test_proxy_env_only_for_egress_agents(base, manifests) -> None:
    compose = gen_compose.build_compose(base, manifests, gen_compose.allocate_subnets(["alpha", "beta"], {}))
    assert compose["services"]["agent-alpha"]["environment"]["HTTPS_PROXY"] == gen_compose.PROXY_URL
    assert "HTTPS_PROXY" not in compose["services"]["agent-beta"]["environment"]


def test_no_secrets_in_compose(base, manifests) -> None:
    compose = gen_compose.build_compose(base, manifests, gen_compose.allocate_subnets(["alpha", "beta"], {}))
    text = json.dumps(compose)
    assert "TASK_SECRET=" not in text and "DISCORD_BOT_TOKEN" not in text
    # Only the orchestrator receives the root .env.
    for name, svc in compose["services"].items():
        if name != "orchestrator":
            assert ".env" not in [e if isinstance(e, str) else e["path"] for e in svc.get("env_file", [])]


def test_proxy_rules_scope_domains_to_subnet(manifests) -> None:
    subnets = {"alpha": "10.231.1.0/24", "beta": "10.231.2.0/24"}
    rules = gen_compose.render_proxy_rules(manifests, subnets)
    assert "acl agent_alpha src 10.231.1.0/24" in rules
    assert "acl egress_alpha_443 dstdomain api.open-meteo.com" in rules
    assert "http_access allow agent_alpha egress_alpha_443 alfred_port_443" in rules
    assert "beta" not in rules.split("#", 2)[-1], "agents without egress get no rules"


def test_subnets_are_stable_and_inside_pool() -> None:
    first = gen_compose.allocate_subnets(["alpha", "beta"], {})
    again = gen_compose.allocate_subnets(["aardvark", "alpha", "beta"], first)
    assert again["alpha"] == first["alpha"] and again["beta"] == first["beta"]
    assert len(set(again.values())) == 3
    for cidr in again.values():
        assert ipaddress.ip_network(cidr).subnet_of(gen_compose.AGENT_SUBNET_POOL)


def test_lock_outside_pool_rejected() -> None:
    with pytest.raises(ValueError):
        gen_compose.allocate_subnets(["alpha"], {"alpha": "192.168.1.0/24"})


def test_tokens_persist_and_are_unique(tmp_path: Path) -> None:
    path = tmp_path / "tokens.json"
    t1 = gen_compose.ensure_tokens(["alpha", "beta"], path)
    path.write_text(json.dumps(t1), encoding="utf-8")
    t2 = gen_compose.ensure_tokens(["alpha", "beta", "gamma"], path)
    assert t2["alpha"] == t1["alpha"]
    all_tokens = [v for t in t2.values() for v in t.values()]
    assert len(set(all_tokens)) == len(all_tokens) and all(len(t) >= 40 for t in all_tokens)


def test_registry_contains_no_secrets(manifests) -> None:
    reg = gen_compose.build_registry(manifests)
    assert {a["name"] for a in reg["agents"]} == {"alpha", "beta"}
    assert "secret" not in json.dumps(reg).lower().replace('"secrets"', "")


def test_committed_output_is_current() -> None:
    assert gen_compose.generate(check=True) == 0, "run: python tools/gen_compose.py"


def test_orchestrator_data_is_a_named_volume(base, manifests) -> None:
    """SQLite needs real locking: /data must not be a host bind mount (breaks on Docker Desktop)."""
    compose = gen_compose.build_compose(base, manifests, gen_compose.allocate_subnets(["alpha", "beta"], {}))
    data = [v for v in compose["services"]["orchestrator"]["volumes"] if v.endswith(":/data")]
    assert data == ["orchestrator_data:/data"] and "orchestrator_data" in compose["volumes"]


def test_proxy_rules_pin_ports(make_agent) -> None:
    m = load_manifest(make_agent("mail", egress=["imap.gmail.com:993", "api.example.com"]))
    rules = gen_compose.render_proxy_rules([m], {"mail": "10.231.9.0/24"})
    assert "http_access allow agent_mail egress_mail_993 alfred_port_993" in rules
    assert "acl egress_mail_993 dstdomain imap.gmail.com" in rules
    assert "acl egress_mail_443 dstdomain api.example.com" in rules
    assert gen_compose.split_egress("imap.gmail.com:993") == ("imap.gmail.com", 993)
