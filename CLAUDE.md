# Alfred — Engineering Standards

The build spec is `PI_AGENT_SYSTEM_SPEC.md`. This repository is **public**. Every change must meet the standards below before it is committed.

## Documentation
- Every module starts with a docstring that says what it does and where it fits in the architecture.
- Every public class and function has a docstring covering its arguments, return value, raised errors, and any security assumptions.
- Comments explain *why*, not *what*. Each `agent.yaml` and `skill.md` documents its own fields.
- The README stays current: setup, the owner checklist, architecture, and the "Move from laptop to Pi" section.

## Security (OWASP Top 10 / ASVS, NIST SP 800-53, NIST SP 800-218 SSDF)
- **Secrets:** read only from git-ignored `.env` files. Never log, print, echo, or commit them. `.env.example` holds placeholders only. Run `gitleaks` before pushing.
- **Input validation:** validate every external input with a schema (pydantic / JSON Schema): Discord messages, agent task requests and responses, manifests, and config. Reject anything that doesn't match. Never `eval`/`exec` and never `shell=True`. Use only `yaml.safe_load`.
- **Untrusted content** (emails, RSS, web pages, model output) is data, never instructions. Never feed it to a shell, SQL, or template unescaped. Use parameterized SQL only, and keep Jinja2 autoescape on.
- **Authentication:** compare shared secrets and tokens with `hmac.compare_digest`. Use per-agent gateway tokens. Discord access is limited to the owner's DMs (`OWNER_DISCORD_ID`).
- **Least privilege:** containers run as non-root with `read_only`, `cap_drop: [ALL]`, `no-new-privileges`, memory and pid limits, and internal networks. They get no Docker socket. Only the orchestrator holds the Claude login and the Discord token.
- **Network:** the egress proxy uses a per-agent domain allowlist and denies private, loopback, and link-local ranges. The status page binds to localhost or Tailscale only, and is never port-forwarded to the internet.
- **Logging:** keep an audit log of tasks, model calls, and actions, with secrets and PII redacted. Error messages must not leak internals to Discord.
- **Supply chain:** pin exact dependency versions, use minimal `python:3.11-slim` base images, and run `pip-audit` / `bandit` in CI or tests.

## Tests
- Use `pytest`. Any logic that can be unit-tested gets tests: manifest loading, the SDK tool allowlist, compose generation, budgets and caps, reminder parsing, shopping-list merging, owner-only DM filtering, approvals expiry, and the email read-only guard.
- Mock external services (Discord, Claude, IMAP, Open-Meteo, audio devices). Tests must not need network access or real secrets.
- All tests pass before each phase commit.
