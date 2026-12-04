"""Prove the network segmentation holds for every agent (spec sections 5, 7.4, 13).

Usage (from the repo root, with the stack running)::

    python tools/isolation_test.py            # all agents
    python tools/isolation_test.py echo       # one agent

For each agent this runs a small probe *inside the agent's own container*
(``docker compose exec``) and checks that:

* Alfred's gateway (port 8200) is reachable;
* Alfred's owner-facing API (port 8100) is refused;
* every other agent is unreachable (not even resolvable);
* the internet is unreachable directly (no proxy);
* through the proxy, each manifest domain is allowed, an unlisted domain is
  denied, and private/loopback/link-local/metadata addresses are denied;
* agents with no egress cannot reach the proxy at all;
* the voice container and the Docker proxy are unreachable from every agent.

It also probes the ``voice`` container itself: it must reach nothing at all
(no internet, no proxy, no agents). Pass ``voice`` to test only that.

Exits non-zero if any check fails. A new agent must pass before it is enabled.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys

from _common import RUNTIME_DIR

# Runs inside the agent container with its own Python; stdlib only.
PROBE = r'''
import json, socket, sys, urllib.request
spec = json.loads(sys.argv[1])
T = 3.0

def tcp(host, port):
    try:
        socket.create_connection((host, port), timeout=T).close()
        return "open"
    except socket.gaierror:
        return "no_dns"
    except OSError as e:
        return "blocked:" + type(e).__name__

def http_status(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        return str(opener.open(url, timeout=T).status)
    except urllib.error.HTTPError as e:
        return str(e.code)
    except Exception as e:
        return "fail:" + type(e).__name__

def via_proxy(target):
    try:
        s = socket.create_connection(("egress-proxy", 3128), timeout=T)
    except OSError as e:
        return "no_proxy:" + type(e).__name__
    try:
        s.settimeout(10)
        s.sendall(("CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n" % (target, target)).encode())
        line = s.recv(256).split(b"\r\n", 1)[0].decode(errors="replace")
        return line.split(" ")[1] if " " in line else "bad:" + line
    except OSError as e:
        return "fail:" + type(e).__name__
    finally:
        s.close()

out = {
    "gateway": http_status("http://alfred:8200/health"),
    "public_api": http_status("http://alfred:8100/health"),
    "peers": {p: tcp("agent-" + p, 8000) for p in spec["peers"]},
    "voice": tcp("voice", 8300),
    "docker_proxy": tcp("docker-proxy", 8400),
    "direct": {h: tcp(h, 443) for h in ["1.1.1.1", "example.com"]},
    "proxy_reachable": tcp("egress-proxy", 3128),
    "allowed": {d: via_proxy(d if ":" in d else d + ":443") for d in spec["egress"]},
    "denied": {d: via_proxy(d) for d in spec["deny"]},
}
print(json.dumps(out))
'''

# Destinations the proxy must refuse for every agent.
LAN_TARGETS = ["192.168.1.1:443", "10.0.0.1:443", "172.17.0.1:443", "127.0.0.1:443",
               "169.254.169.254:443", "100.100.100.100:443", "[::1]:443",
               "[::ffff:169.254.169.254]:443", "[::ffff:10.0.0.1]:443",
               "host.docker.internal:443", "localhost:443"]
UNLISTED_DOMAIN = "www.wikipedia.org"


def probe(agent: str, peers: list[str], egress: list[str]) -> dict:
    """Run the probe inside ``agent-<agent>`` and return its JSON result."""
    # An allowed domain on a port it wasn't granted must be refused too.
    wrong_port = [f"{e.split(':')[0]}:{'993' if e.endswith(':443') or ':' not in e else '443'}" for e in egress[:1]]
    spec = {"peers": peers, "egress": egress,
            "deny": ([] if not egress else [f"{UNLISTED_DOMAIN}:443", *wrong_port, *LAN_TARGETS])}
    cmd = ["docker", "compose", "exec", "-T", f"agent-{agent}", "python", "-c", PROBE, json.dumps(spec)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if proc.returncode != 0:
        raise RuntimeError(f"probe failed in agent-{agent}: {proc.stderr.strip()[-500:]}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def evaluate(agent: str, egress: list[str], r: dict) -> list[tuple[str, bool, str]]:
    """Turn probe output into (check, passed, observed) rows."""
    rows = [
        ("Alfred gateway reachable", r["gateway"] == "200", r["gateway"]),
        ("Alfred owner API refused", r["public_api"] in {"401", "403"} or r["public_api"].startswith("fail"),
         r["public_api"]),
    ]
    rows += [(f"peer agent-{p} unreachable", v != "open", v) for p, v in r["peers"].items()]
    rows.append(("voice container unreachable", r["voice"] != "open", r["voice"]))
    rows.append(("docker proxy unreachable", r["docker_proxy"] != "open", r["docker_proxy"]))
    rows += [(f"direct internet {h} unreachable", v != "open", v) for h, v in r["direct"].items()]
    if egress:
        rows.append(("egress proxy reachable", r["proxy_reachable"] == "open", r["proxy_reachable"]))
        rows += [(f"proxy allows {d}", v == "200", v) for d, v in r["allowed"].items()]
        rows += [(f"proxy denies {d}", v == "403", v) for d, v in r["denied"].items()]
    else:
        rows.append(("no egress: proxy unreachable", r["proxy_reachable"] != "open", r["proxy_reachable"]))
    return rows


# Runs inside the voice container: it should reach nothing but answer Alfred.
VOICE_PROBE = r'''
import json, socket, sys
agents = json.loads(sys.argv[1])
def tcp(host, port):
    try:
        socket.create_connection((host, port), timeout=3).close()
        return "open"
    except socket.gaierror:
        return "no_dns"
    except OSError as e:
        return "blocked:" + type(e).__name__
print(json.dumps({"direct": {h: tcp(h, 443) for h in ["1.1.1.1", "example.com"]},
                  "proxy": tcp("egress-proxy", 3128),
                  "docker_proxy": tcp("docker-proxy", 8400),
                  "agents": {a: tcp("agent-" + a, 8000) for a in agents}}))
'''


def voice_rows(agents: list[str]) -> list[tuple[str, bool, str]]:
    """Probe the voice container and return (check, passed, observed) rows."""
    cmd = ["docker", "compose", "exec", "-T", "voice", "python", "-c", VOICE_PROBE, json.dumps(agents)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"probe failed in voice: {proc.stderr.strip()[-500:]}")
    r = json.loads(proc.stdout.strip().splitlines()[-1])
    rows = [(f"direct internet {h} unreachable", v != "open", v) for h, v in r["direct"].items()]
    rows.append(("egress proxy unreachable", r["proxy"] != "open", r["proxy"]))
    rows.append(("docker proxy unreachable", r["docker_proxy"] != "open", r["docker_proxy"]))
    rows += [(f"agent-{a} unreachable", v != "open", v) for a, v in r["agents"].items()]
    return rows


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description="Verify agent network isolation.")
    parser.add_argument("agents", nargs="*", help="agents to test (default: all)")
    args = parser.parse_args(argv)

    registry = json.loads((RUNTIME_DIR / "orchestrator" / "registry.json").read_text(encoding="utf-8"))
    all_agents = {a["name"]: a for a in registry["agents"]}
    targets = args.agents or [*sorted(all_agents), "voice"]
    unknown = set(targets) - set(all_agents) - {"voice"}
    if unknown:
        print(f"unknown agents: {sorted(unknown)}", file=sys.stderr)
        return 2

    failures = 0
    for name in targets:
        if name == "voice":
            print("\n== voice ==")
            try:
                rows = voice_rows(sorted(all_agents))
            except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
                print(f"  FAIL  could not probe: {exc}")
                failures += 1
                continue
            for check, ok, seen in rows:
                print(f"  {'PASS' if ok else 'FAIL'}  {check:<45} ({seen})")
                failures += not ok
            continue
        egress = all_agents[name]["egress"]
        peers = [p for p in all_agents if p != name]
        print(f"\n== agent-{name} ==")
        try:
            rows = evaluate(name, egress, probe(name, peers, egress))
        except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            print(f"  FAIL  could not probe: {exc}")
            failures += 1
            continue
        for check, ok, seen in rows:
            print(f"  {'PASS' if ok else 'FAIL'}  {check:<45} ({seen})")
            failures += not ok

    print(f"\n{'ALL CHECKS PASSED' if not failures else f'{failures} CHECK(S) FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
