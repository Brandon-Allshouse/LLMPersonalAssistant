# Alfred: a personal agent system

Alfred is a personal assistant with a butler persona. One **orchestrator** (Alfred) talks to the owner
over Discord DMs and a wake-word microphone. It hands focused jobs to small, isolated **agents**
(weather, briefing, read-only email, reminders, recipes and shopping list, Pi caretaker).
**Agents never talk to each other.** All data passes through Alfred.

It is developed on a Windows laptop (Docker Desktop + WSL2) and deployed to a Raspberry Pi 5.
The full design is in [`PI_AGENT_SYSTEM_SPEC.md`](PI_AGENT_SYSTEM_SPEC.md); the coding standards are in [`CLAUDE.md`](CLAUDE.md).

## Build status

| Phase | Scope | Status |
|---|---|---|
| 0 | Repo skeleton, `.env.example`, `bootstrap.ps1`, hello-world orchestrator | ✅ done |
| 1 | SDK, manifests, `new_agent.py`, `gen_compose.py`, registry, egress proxy, `echo` agent | ✅ done |
| 2 | Discord bot, persona, LLM gateway (Anthropic API key), usage caps, audit log | ✅ done |
| 3 | Reminders (snooze buttons, recurring) + weather (Open-Meteo, no model) | ✅ done |
| 4 | Recipes + shopping list, food preferences, approval buttons | ✅ done |
| 5 | Email (read-only): triage, packages, bills, urgent alerts | ✅ done |
| 6 | Briefing: weather, schedule, email, packages, bills, headlines, plan | ✅ done |
| 7 | Voice on the laptop (wake word, speech-to-text, Piper) | next |
| 8–11 | Status page + caretaker, hardening, Pi | planned |

## Architecture

```
            Discord DMs (owner only)        USB mic + wake word
                     │                            │
                     ▼                            ▼
              ┌──────────────┐            ┌──────────────┐
              │    ALFRED    │◄───────────│ Voice service│
              │ orchestrator │            └──────────────┘
              │ + LLM gateway│
              └─┬───┬───┬───┬┘
     net_weather│   │   │   │net_caretaker      each net_<agent> is internal: true,
                ▼   ▼   ▼   ▼                   shared only by Alfred, that agent
             weather  email  ...                and (if needed) the egress proxy
                │
                └──► egress proxy ──► only the domains in that agent's manifest
```

* Each agent runs in its **own container** on its **own internal network** (`net_<name>`, a fixed `/24` in `10.231.0.0/16`).
* Agents reach the internet **only** through the Squid egress proxy. It allows each agent's subnet to reach only the
  domains in that agent's `agent.yaml`, and it refuses private, loopback, link-local, CGNAT (Tailscale) and metadata addresses.
* Agents never hold the Discord token or Claude credentials. Model calls go through Alfred's LLM gateway (port 8200 on
  agent networks) with a per-agent token.
* Every agent container is non-root, with a read-only root filesystem, `cap_drop: ALL`, `no-new-privileges`, memory and
  pid limits, capped logs, no Docker socket and no host mounts.
* Alfred's owner-facing API (port 8100) is published to **127.0.0.1 only**, needs `STATUS_PAGE_TOKEN`, and refuses
  any request from an agent subnet.

## Quick start (Windows laptop, `PROFILE=dev`)

Requirements: Docker Desktop (WSL2 backend, running), Python 3.11+, Git.

```powershell
git clone https://github.com/Brandon-Allshouse/LLMPersonalAssistant.git
cd LLMPersonalAssistant
powershell -ExecutionPolicy Bypass -File scripts\bootstrap.ps1
```

On first run the script creates `.env` from `.env.example` with a random `STATUS_PAGE_TOKEN` and creates
`config/owner.yaml`. It then tells you which settings are still missing (by name only). Fill them in and run it again.

Check it is running:

```powershell
curl http://127.0.0.1:8100/health
# list discovered agents (token is in your .env)
curl -H "Authorization: Bearer <STATUS_PAGE_TOKEN>" http://127.0.0.1:8100/api/agents
```

## Owner setup checklist

- [ ] **Anthropic API key** from [platform.claude.com](https://platform.claude.com/) in `ANTHROPIC_API_KEY`, with a
      **monthly spending limit** set in the Console. (The Agent SDK docs don't allow claude.ai/Pro login for
      third-party products, so Alfred uses an API key; see "Cost" below.)
- [ ] **Discord.** In the Developer Portal, create an application and bot and copy the bot token into `DISCORD_BOT_TOKEN`.
      Enable the **Message Content intent** if needed. Invite the bot to a private server so DMs work. Copy **your**
      user ID (Developer Mode → right-click yourself → Copy User ID) into `OWNER_DISCORD_ID`.
- [ ] Email: a Gmail address + **app password** (Google Account → Security → App passwords) in `agents/email/.env`.
- [ ] Optional: a secret calendar ICS URL (Phase 6).
- [ ] `config/owner.yaml`: name, `address_as: "Master Brandon"`, timezone, **location**, RSS feeds, default servings, food preferences.
- [ ] USB microphone (and laptop speakers for `dev`).
- [ ] Windows: Docker Desktop with WSL2, Python 3.11+, Git.
- [ ] Pi: Tailscale, for remote access to the status page.
- [ ] Optional: a cloud speech-to-text API key.

**Secrets:** `.env`, `agents/*/.env`, `config/owner.yaml` and everything in `data/` are git-ignored. Keep copies of
your `.env` files in a password manager. Only `.env.example` files, which hold placeholders, are committed.

## Talking to Alfred

DM the bot on Discord. Only `OWNER_DISCORD_ID` gets answers; everyone else, and every server channel, is ignored.
Slash commands (in the DM): `/brief`, `/status`, `/cost`, `/agents`, `/weather`, `/reminders`, `/list`,
`/pause <agent>`, `/resume <agent>`, `/help`.

* **Briefing:** "Good morning, Alfred", "brief me" or `/brief` gives the weather, today's calendar and reminders,
  urgent email, emails needing a reply, packages, bills, headlines with links, and a **suggested** plan (never
  written to a calendar). Alfred gathers everything in code, including a fresh email check, and one small model call
  writes the spoken summary and plan. Optional extras:
  * **Calendar:** put your Google Calendar's *secret iCal address* in `agents/briefing/.env` (`CALENDAR_ICS_URL`).
  * **Headlines:** `rss_feeds` in `owner.yaml` (each host must be in `agents/briefing/agent.yaml` egress).
  * **Morning text:** set `briefing.scheduled_text_enabled: true` in `owner.yaml` for a briefing text each morning.
    It's off by default and never audio.

* **Reminders:** "remind me to stretch in 2 minutes", "remind me to call Mom every Sunday at 5pm",
  "what reminders do I have?", "cancel the rent reminder". Due reminders arrive as a Discord text with
  **Done / 10 min / 1 hour / Tomorrow** buttons. They're stored in SQLite, so they survive restarts, and anything
  that came due while Alfred was off is delivered when he's back. Reminders never produce audio.
* **Recipes:** "I want to eat chicken parm", "a recipe for chili for 4", "what can I make with chicken and rice?".
  The recipe card (ingredients grouped by store section, staples marked) comes with **🛒 Add all** and
  **🛒 Add, skip staples** buttons.
* **Food preferences:** "I don't eat mushrooms" is remembered, and only the recipes agent sees it. Recipes are
  checked in code, and a slip is retried once. Permanent ones can also go in `food_preferences` in `owner.yaml`.
* **Shopping list:** "add eggs", "what's on the list?", "remove milk", "clear the list", or `/list`. Same item +
  unit merges (2 eggs + 3 eggs = 5 eggs).
* **Approvals:** when an agent proposes an action, it waits for your ✅/❌ for 24 hours. Only actions on a fixed
  allowlist (`orchestrator/app/actions.py`) can ever run.
* **Email (read-only):** checked every 30 minutes, 7am–10pm, or on request ("check my email", "anything important
  in my inbox?"). Urgent mail and packages that are out for delivery get an instant Discord text; the rest waits for
  you to ask, or for the briefing. Setup: copy `agents/email/.env.example` to `agents/email/.env`, fill in
  `IMAP_USER` and a Gmail **app password**, then `docker compose up -d --force-recreate agent-email`.
  Read-only is enforced, not promised:
  * an allowlist of IMAP commands is enforced at runtime, so mail-changing commands are refused before anything is sent;
  * folders are opened with EXAMINE and messages fetched with BODY.PEEK, so nothing is marked read;
  * `smtplib` is deleted from the image;
  * a test fails if a mail-changing command appears anywhere in the code;
  * the proxy allows only `imap.gmail.com` on port 993.

  Only one-line summaries leave the container, never message bodies.
* **Weather:** "will it rain today?", "what should I wear?", "forecast for the week". Uses the location in
  `config/owner.yaml`.

Without Discord, the local API works too:

```powershell
curl -H "Authorization: Bearer <STATUS_PAGE_TOKEN>" -H "Content-Type: application/json" `
     -d '{"text":"Good evening, Alfred"}' http://127.0.0.1:8100/api/ask
```

## Cost

Model calls go through Alfred's LLM gateway, which is tuned to be cheap:

* **Claude Haiku 5.5 for almost everything**, including Alfred's own routing and replies, with thinking off and low
  effort (`config/models.yaml`). Sonnet 5.5 is used only by agents whose manifest asks for `model_tier: strong`.
* **Prompt caching** on Alfred's fixed persona, tool list and recent turns. Follow-up messages cost roughly 5× less.
* **Hard caps** in `config/budget.yaml`: $0.50/day and $5/month overall, plus per-agent daily call and token caps.
  You get a Discord alert at 80% of any cap, and calls are refused at 100%.
* Agents with a `cache_key` get repeated answers from a 15-minute gateway cache instead of a new model call.
* **Cards instead of retyping:** a recipe is formatted by code; the model gets a summary and writes one or two
  sentences, which keeps output tokens low.
* **Email triage is batched:** no new mail means no model call. Bulk mail with no shipping/billing words is ignored
  in code, and everything else goes in **one** Haiku call per check.
* **Briefings:** "Good morning" skips the router model; the text sections are assembled in code and only the spoken
  summary and plan are written by Haiku.
* **Plain code before models:** the weather agent never calls a model, and "in N minutes/hours" reminders are
  parsed by rules. Only harder phrasings ("every Sunday at 5") use one small structured-output call.

A typical exchange costs about $0.0001–0.0003. `/cost` shows usage per agent for today and this month.

## Adding an agent

```powershell
.venv\Scripts\python tools\new_agent.py pantry   # 1. scaffold from agents/_template
#   2. edit agents/pantry/agent.yaml, skill.md, schema.json, app/main.py
.venv\Scripts\python tools\gen_compose.py        # 3. regenerate compose, proxy rules, tokens
docker compose up -d --build                     # 4. Alfred discovers it automatically
.venv\Scripts\python tools\isolation_test.py     # 5. must pass before the agent is enabled
```

List in `owner_context` the owner facts the agent may see (least privilege: the weather agent gets your
location, the recipes agent your food preferences, neither gets the other). Give the manifest a `payload_schema` describing the fields the agent reads: Alfred's router shows it to the model
so the right fields are sent.

`agent.yaml` is the **only** source of truth for an agent's permissions: task types, tools, egress domains, secrets,
model tier, budget and proposed actions. The SDK refuses to register a tool the manifest doesn't list. Alfred only sends
the task types it declares, and validates every result against the agent's `schema.json`.

**Never hand-edit** `docker-compose.yml`, `egress-proxy/generated/rules.conf` or `config/subnets.lock.yaml`. They are
generated. Edit `compose.base.yml` or the manifests instead. `python tools/gen_compose.py --check` fails if they are stale.

## Repository layout

```
compose.base.yml        hand-written core services (orchestrator, egress proxy)
docker-compose.yml      GENERATED: base + one service and network per agent
config/                 models.yaml, budget.yaml, owner.example.yaml, subnets.lock.yaml
sdk/alfred_agent/       shared agent library: HTTP server, auth, manifest, tools, gateway client, logging
orchestrator/           Alfred: app/ (registry, API, later Discord, gateway, scheduler...) + skill.md
egress-proxy/           Squid image, base policy (squid.conf), generated/rules.conf
agents/_template/       what new_agent.py copies
agents/echo/            Phase 1 sample agent
tools/                  new_agent.py, gen_compose.py, isolation_test.py
scripts/                bootstrap.ps1 (Windows); bootstrap.sh and backup.sh arrive with Phase 10
tests/                  host-side pytest suite
data/                   git-ignored runtime state: generated tokens (data/runtime), voice models, logs
                        (Alfred's SQLite database lives in the `alfred_orchestrator_data` Docker volume)
```

## Development

```powershell
.venv\Scripts\python -m pytest                 # unit tests (no network, no real secrets)
.venv\Scripts\python tools\gen_compose.py --check
.venv\Scripts\python tools\isolation_test.py   # with the stack running
docker compose logs -f orchestrator
```

## Move from laptop to Pi

> Completed in Phase 10; `bootstrap.sh` is not written yet. The intended flow is:

1. Flash Raspberry Pi OS (64-bit) and clone this repository.
2. Copy your `.env`, `agents/*/.env` and `config/owner.yaml` from your password manager.
3. Set `PROFILE=pi` and `AUDIO_OUTPUT=discord` in `.env`.
4. Run `scripts/bootstrap.sh`. It installs Docker, log caps, the timezone, unattended upgrades and Tailscale, then runs
   the one-time Claude login inside the orchestrator container.
