# Alfred: a personal agent system

Alfred is a personal assistant with a butler persona. One **orchestrator** (Alfred) talks to the owner
over Discord DMs and a wake-word microphone. It hands focused jobs to small, isolated **agents**
(weather, briefing, read-only email, reminders, recipes and shopping list, Pi caretaker).
**Agents never talk to each other.** All data passes through Alfred.

It is developed on a Windows laptop (Docker Desktop + WSL2) and deployed to a Raspberry Pi 5.
The design spec (`PI_AGENT_SYSTEM_SPEC.md`) and the coding standards (`CLAUDE.md`) are kept locally and are not
published in this repository; "spec section N" references below point into that spec.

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
| 7 | Voice: "Hey Alfred" on the laptop, speech-to-text, Piper voice, Discord voice messages | ✅ done |
| 8 | Status page, caretaker (machine + container health, approved fixes), Docker proxy | ✅ done |
| 9 | Hardening: gitleaks, pip-audit, bandit, live prompt-injection test, hardening tests | ✅ done |
| 10 | Pi-ready: `bootstrap.sh`, arm64 images, USB-mic listener container, Tailscale, backups + restore drill (tested on the laptop; final run on the Pi) | ✅ done |
| 11 | Live voice from your phone: the private "Talk to Alfred" page (over Tailscale) | ✅ done |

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
* The **voice container** (speech-to-text + text-to-speech) sits on its own internal network `net_voice`, shared
  only with Alfred, with no internet and a generated token. Agents can't even resolve its name.
* **Only the Docker proxy holds the Docker socket.** It offers four fixed operations (list Alfred's containers,
  disk use, restart one of Alfred's services, prune dangling images and unused build cache) and passes nothing else
  through. It's on `net_docker` with Alfred only, needs a generated token, and refuses to restart the orchestrator
  or itself. The caretaker agent has no Docker access at all: Alfred reads container status and passes it in.

## Quick start (Windows laptop, `PROFILE=dev`)

Requirements: Docker Desktop (WSL2 backend, running), Python 3.11+, Git.

```powershell
git clone https://github.com/Brandon-Allshouse/LLMPersonalAssistant.git
cd LLMPersonalAssistant
powershell -ExecutionPolicy Bypass -File scripts\bootstrap.ps1
```

The script is safe to re-run. It creates `.venv` with the host tooling and the voice listener's libraries; on first
run it creates `.env` from `.env.example` with random `STATUS_PAGE_TOKEN` and `VOICE_API_TOKEN` values and creates
`config/owner.yaml`. It then reports which settings are still missing (by name only: `DISCORD_BOT_TOKEN`,
`OWNER_DISCORD_ID`, `ANTHROPIC_API_KEY`), downloads and checksums the voice models (~900 MB, first run only),
generates the compose file and starts everything. Fill in the missing settings and run it again.
`-NoStart` stops before `docker compose up`.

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
- [ ] Optional: your Google Calendar's secret iCal address, as `CALENDAR_ICS_URL` in `agents/briefing/.env`.
- [ ] Optional: a free [Spoonacular](https://spoonacular.com/food-api/console) API key, as `SPOONACULAR_API_KEY` in
      `agents/recipes/.env`, for well-rated published recipes (free plan: about 30 recipe lookups a day). Without
      it, Alfred writes recipes himself.
- [ ] `config/owner.yaml`: name, `address_as: "Master Brandon"`, timezone, **location**, RSS feeds, default servings, food preferences.
- [ ] A microphone (the laptop's built-in mic array works for `dev`; a USB mic for the Pi) and laptop speakers.
- [ ] Windows: Docker Desktop with WSL2, Python 3.11+, Git.
- [ ] Pi: Tailscale, for remote access to the status page.
- [ ] No cloud speech-to-text key is needed: local Whisper meets the latency target, and a cloud backend isn't built
      (see Voice).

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
  Alfred looks up the 10 most relevant published recipes on [Spoonacular](https://spoonacular.com/food-api) and picks
  the best one by **score and number of likes together** (a Bayesian average): a 99/100 recipe with 3 likes loses
  to an 85/100 one with 900, because a few votes are weak evidence. Recipes with an ingredient you avoid are
  skipped, and the winner is scaled to your servings, with no model call. With no Spoonacular key, or when nothing
  fits, Alfred writes the recipe instead. The recipe card (ingredients grouped by store section, staples marked,
  score, likes and a link to the original) comes with **🛒 Add all** and **🛒 Add, skip staples** buttons.
  (Allrecipes and its sister sites forbid automated scraping and AI use in their terms, so Alfred doesn't read
  them.)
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

## Voice

Alfred **never speaks unprompted** (spec section 3). Speech is produced only while answering one of your own
requests; this is enforced in code (`orchestrator/app/speech.py`). The scheduler (reminders, email alerts, the morning
text) runs outside any request and can't make a sound, and a test checks it.

| You ask by... | You get |
|---|---|
| "Hey Alfred, ..." at the laptop | the answer through the laptop speakers, plus "🎙 Heard: ..." and the reply text in Discord |
| a Discord **voice message** | "🎙 Heard: ...", the reply text, and a voice-message reply |
| a Discord text message | text only, unless you add "say it" ("what's the weather, and say it"), or send "say it" afterwards |

`AUDIO_OUTPUT` in `.env` picks where "Hey Alfred" replies are spoken: `local` (laptop speakers, the dev default),
`discord` (a voice message; the Pi default) or `both`. With no speaker attached, Discord is used.

**One-time setup on the laptop** (`bootstrap.ps1` already does all of this; the manual steps are):

```powershell
.venv\Scripts\pip install -r voice\requirements-native.txt   # wake word, mic and speaker libraries
.venv\Scripts\python tools\voice_models.py                     # ~900 MB into data\voice-models, checksummed
.venv\Scripts\python tools\gen_compose.py                      # creates the voice container's token
docker compose up -d --build                                     # starts the voice container
```

`VOICE_API_TOKEN` in `.env` must be set (bootstrap generates it; otherwise use a random string of 24+ characters,
different from `STATUS_PAGE_TOKEN`; while it's a placeholder `/api/voice` stays closed). Then start listening:

```powershell
.venv\Scripts\python -m voice.main              # say "Hey Alfred, what's the weather?"
.venv\Scripts\python -m voice.main --test-mic   # mic level, speech and wake-word scores, for tuning
```

How it works: the **listener** (`voice/main.py`, native Windows, because Docker Desktop can't reach the mic) runs
an openWakeWord "Alfred" model locally (a community model from
[home-assistant-wakewords-collection](https://github.com/fwartner/home-assistant-wakewords-collection), checksummed
like the rest; it answers to "Alfred" and "Hey Alfred"). **No audio leaves the program until the wake word fires.**
It then chimes quietly and records until you stop talking (Silero VAD, at most 15 s). You can say it all in one
breath: what you say during the chime is kept. A quiet laptop mic is boosted automatically, judged from how loud the
wake word was (`wake.max_gain`). The clip goes to Alfred on
`127.0.0.1`. Alfred has the **voice container** transcribe it (faster-whisper `base.en`, int8, on the CPU), answers,
and has Piper speak the reply. Tuning lives in `config/voice.yaml` (wake threshold, silence length, Whisper model,
voice).

**Choosing the voice:** `docker compose run --rm --no-deps -v ./data/voice-samples:/out voice python -m voice.samples`
writes the same sentence in each British male voice to `data/voice-samples/`. Put your pick in `config/voice.yaml`
(`tts.voice`, plus `tts.speaker` for multi-speaker voices), then `docker compose restart voice`.

**Speech-to-text benchmark** (spec section 11): `docker compose run --rm --no-deps voice python -m voice.bench`.
On this laptop, on synthetic phrases: `base.en` takes ~0.46 s per command, `small.en` ~1.2 s, with the same
accuracy, so `base.en` is the default. For a real test with your own voice and mic, record the phrases first
with `.venv\Scripts\python -m voice.main --record-bench` (saved, git-ignored, in `data/voice-bench/`), then rerun the
benchmark. A cloud backend isn't wired up: it would send audio off the machine and cost money for no speed gain.

Without Discord, the local API works too:

```powershell
curl -H "Authorization: Bearer <STATUS_PAGE_TOKEN>" -H "Content-Type: application/json" `
     -d '{"text":"Good evening, Alfred"}' http://127.0.0.1:8100/api/ask
```

## Talk to Alfred from your phone

A private page for live spoken conversation, at `/talk` on the same address as the status page. Tap the button and
speak; Alfred answers aloud, and when he asks you something he listens again straight away. With **Hands-free**
on, he keeps listening after every answer until you go quiet. Replies with a recipe or an approval also go to
Discord, where their buttons are.

**Reach it from anywhere (Tailscale, free):**

1. Install Tailscale on the computer running Alfred (the laptop now, the Pi later) and on your phone, signed in
   to the same account. In the Tailscale admin console, turn on **MagicDNS** and **HTTPS certificates**.
2. On the laptop, in an administrator PowerShell: `tailscale serve --bg --https=443 http://127.0.0.1:8100`
   (on the Pi, `bootstrap.sh` does this). Alfred itself stays bound to 127.0.0.1; only your tailnet can reach it.
3. On the phone, open `https://<computer-name>.<your-tailnet>.ts.net/talk`, sign in once with
   `STATUS_PAGE_TOKEN` (paste it from your password manager), allow the microphone, and use **Add to Home Screen**.

On the laptop itself, <http://127.0.0.1:8100/talk> works without Tailscale. HTTPS (or localhost) is required: phones
only allow the microphone on secure pages. The laptop must be awake to answer; the Pi fixes that.

**Why not a Discord voice channel?** Since March 2026 every Discord voice call is end-to-end encrypted (DAVE).
Bots can speak, but hearing needs voice-receive support that discord.py doesn't have; the community forks that
add it are unofficial and broke twice this year, and bots can't join DM calls at all. The talk page needs none of
that. Revisit when an official library release supports DAVE receive.

**Security:** the same login as the status page (HttpOnly, SameSite=Strict cookie); uploads also need a custom
header that other websites can't send, so no other site can make your browser talk to Alfred; uploads are capped
and decoded in the sandboxed voice container; a strict Content-Security-Policy allows only the page's own script
(no inline code, nothing third-party); the microphone is allowed for this page only; replies are shown as text,
never HTML. Spoken replies are still produced only in answer to you (the never-speak-unprompted rule).

## Status page and caretaker

**Status page:** open <http://127.0.0.1:8100/status> and sign in with the `STATUS_PAGE_TOKEN` from your `.env`
(a cookie keeps you signed in for 30 days). It refreshes every 30 seconds and works on a phone. It shows spending
against the caps, machine health, each agent's state, last run and cost today, every container, pending approvals,
upcoming reminders, the shopping list and the recent audit log (filter by agent). It's **read-only**: approvals
happen in Discord. Security: localhost-only in dev (Tailscale on the Pi, never port-forwarded), no JavaScript, a
strict Content-Security-Policy, autoescaped output, rate-limited login, and the cookie holds an HMAC, never the token.

**Caretaker** (every 15 minutes, no model calls, so free):

| Check | Warning | Critical |
|---|---|---|
| A container stopped, restarting or unhealthy | | ✅ (proposes a restart) |
| Disk | > 80% | > 90% |
| Memory | > 90% | > 95% |
| Temperature (Pi only) | > 75°C | > 80°C |
| Throttling / under-voltage (Pi only) | since boot | now |
| Load | > 2 × CPUs | |
| Docker space that could be freed (counted as `docker system df` does) | ≥ 5 GB (proposes a clean-up) | |

Critical problems arrive at once as a **silent Discord text** (never audio), at most once every 6 hours per problem.
Warnings appear in the briefing and on the status page. Fixes arrive as an approval card: nothing happens until you
tap ✅, and Alfred then acts through the Docker proxy. On the laptop the numbers describe Docker Desktop's VM (its
disk is where images and build cache live). Temperature and throttling are skipped until it runs on the Pi. OS
updates and reboots are never automated; the caretaker just tells you.

Ask any time: "how's the system?"

## Cost

Model calls go through Alfred's LLM gateway, which is tuned to be cheap:

* **Claude Haiku 5.5 for almost everything**, including Alfred's own routing and replies, with thinking off and low
  effort (`config/models.yaml`). Sonnet 5.5 is used only by agents whose manifest asks for `model_tier: strong`.
* **Prompt caching** on Alfred's fixed persona, tool list and recent turns. Follow-up messages cost roughly 5× less.
* **Hard caps** in `config/budget.yaml`, enforced by the gateway (`orchestrator/app/costs.py`) before every call:
  * overall: `global.daily_usd` ($0.50), `global.monthly_usd` ($5.00) and `global.daily_calls` (300);
  * per caller, per day: `daily_calls` and `daily_tokens` for `alfred` (his own routing and replies), for agents
    listed under `agents:`, and `default_agent` for everyone else;
  * `rate_limit_per_minute` (10) per agent (Alfred himself is exempt).

  A Discord text alert goes out once when usage passes `alert_at_fraction` (80%) of any cap, and calls are refused
  at 100% until the day or month rolls over (in your timezone). Dollar figures are computed from
  `prices_usd_per_mtok` in `config/models.yaml`; keep those in step with Anthropic's prices. The **Console
  spending limit** on your API key is the backstop if anything here is misconfigured. Each agent manifest's
  `budget_usd_per_day` is enforced too: the gateway refuses that agent's model calls once its spend today
  reaches it (0 means no per-agent dollar cap).
* Agents with a `cache_key` get repeated answers from a 15-minute gateway cache instead of a new model call.
* **Cards instead of retyping:** a recipe is formatted by code; the model gets a summary and writes one or two
  sentences, which keeps output tokens low.
* **Email triage is batched:** no new mail means no model call. Bulk mail with no shipping/billing words is ignored
  in code, and everything else goes in **one** Haiku call per check.
* **Briefings:** "Good morning" skips the router model; the text sections are assembled in code and only the spoken
  summary and plan are written by Haiku.
* **Plain code before models:** the weather agent never calls a model, and "in N minutes/hours" reminders are
  parsed by rules. Only harder phrasings ("every Sunday at 5") use one small structured-output call.

A typical exchange costs about $0.0001–0.0003, and a spoken request about $0.0006 (speech-to-text and
text-to-speech run locally and cost nothing). `/cost` shows usage per agent for today and this month.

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
model tier and proposed actions. (Spending caps live in `config/budget.yaml`; see Cost.) The SDK refuses to register a tool the manifest doesn't list. Alfred only sends
the task types it declares, and validates every result against the agent's `schema.json`.

**Never hand-edit** `docker-compose.yml`, `egress-proxy/generated/rules.conf` or `config/subnets.lock.yaml`. They are
generated. Edit `compose.base.yml` or the manifests instead. `python tools/gen_compose.py --check` fails if they are stale.

## Repository layout

```
compose.base.yml        hand-written core services (orchestrator, egress proxy, Docker proxy, voice)
docker-compose.yml      GENERATED: base + one service and network per agent
config/                 models.yaml, budget.yaml, owner.example.yaml, voice.yaml, subnets.lock.yaml,
                        voice-models.lock.yaml (model checksums)
sdk/alfred_agent/       shared agent library: HTTP server, auth, manifest, tools, gateway client, logging
orchestrator/           Alfred: app/ (registry, API, later Discord, gateway, scheduler...) + skill.md
egress-proxy/           Squid image, base policy (squid.conf), generated/rules.conf
agents/_template/       what new_agent.py copies
agents/echo/            Phase 1 sample agent
voice/                  speech server (voice container) + native listener (wake word, mic, speakers)
dockerproxy/            the only holder of the Docker socket: four fixed operations
orchestrator/app/templates/  status page (Jinja2, autoescaped) and talk/ (the phone talk page's static files)
tools/                  new_agent.py, gen_compose.py, isolation_test.py, voice_models.py,
                        security_check.py, injection_test.py, backup.py, arch_check.py (arm64 builds),
                        bootstrap_test.py (bootstrap.sh in a Debian arm64 container)
.githooks/pre-push      optional: secret scan before every push
scripts/                bootstrap.ps1 (Windows), bootstrap.sh + backup.sh (Pi)
compose.pi.yml          Pi-only overlay: the USB-mic listener container
tests/                  host-side pytest suite
data/                   git-ignored runtime state: generated tokens (data/runtime), voice models, logs
                        (Alfred's SQLite database lives in the `alfred_orchestrator_data` Docker volume)
```

## Security checks

```powershell
.venv\Scripts\python tools\security_check.py     # secrets + deps + code + tests; run before every push
.venv\Scripts\python tools\isolation_test.py     # network isolation of every agent (stack running)
.venv\Scripts\python tools\injection_test.py     # live prompt-injection test (~$0.002 of model calls)
git config core.hooksPath .githooks                # once: the secret scan runs automatically before each push
```

* **Secrets (gitleaks 8.30.1):** the whole git history, uncommitted changes and new files. The binary is
  downloaded once into `data\bin` and checked against a pinned SHA-256. `.gitleaks.toml` keeps every default rule;
  its only exception (model checksums in `config/voice-models.lock.yaml`) must match both that file and a 64-hex
  value. A real token in that same file is still caught.
* **Dependencies (pip-audit):** the exact versions installed in every running container (`pip freeze` inside each)
  and the host venv, against public vulnerability databases. Base images pull patched `pip`/`setuptools`.
* **Code (bandit):** medium severity and up. Accepted findings carry `# nosec <id>` with the reason inline
  (containers listen on `0.0.0.0` internally; Compose decides what is reachable).
* **Prompt injection:** hostile emails go through the **real** model. The triage model can only answer for the
  emails it was sent (the structured-output schema lists their ids), and Alfred must take no action when an email
  summary tells him to. Offline tests cover the structural defences on every run.
* **Hardening tests** (every `pytest` run): every container is read-only, drops all capabilities, has
  no-new-privileges, memory/process limits, capped logs and a non-root user; only the orchestrator publishes a
  port, on 127.0.0.1; every Dockerfile uses a pinned, supported base; every requirement is pinned exactly; a
  deliberately bad agent (a tool not in its manifest) can't start.
* **System packages** inside the images (Debian/Alpine) aren't covered by pip-audit: rebuild now and then with
  `docker compose build --pull` to pick up patched base images. With a Docker Hub login, `docker scout quickview
  <image>` adds an OS-level scan.

## Development

```powershell
.venv\Scripts\python -m pytest                 # unit tests, ~10 s (no network: non-loopback connections fail the test)
.venv\Scripts\python tools\gen_compose.py --check
.venv\Scripts\python tools\isolation_test.py   # with the stack running
docker compose logs -f orchestrator
```

## Backups

```powershell
.venv\Scripts\python tools\backup.py create              # -> data\backups\alfred-backup-<time>.tar.gz
.venv\Scripts\python tools\backup.py verify <archive>    # checksums + database integrity
.venv\Scripts\python tools\backup.py drill               # backup -> restore into a scratch volume -> compare
.venv\Scripts\python tools\backup.py restore <archive> --yes
```

A backup holds Alfred's database (reminders, shopping list, recipes, preferences, approvals, inbox summaries, usage
and audit log), copied consistently while Alfred runs, plus `config/owner.yaml` and `config/voice.yaml`, with a
SHA-256 for every file. **Secrets are left out** unless you add `--include-secrets`: keep your `.env` files in your
password manager. Archives are written owner-only (mode 600 on Linux). `create` keeps the newest 14 archives in
`--dest` (`--keep N`, 0 = all).

Restoring verifies the whole archive before changing anything: every checksum, the database's integrity and row
counts, and that it holds only the files a backup can hold (the database, `config/owner.yaml`, `config/voice.yaml`,
`.env`, `agents/<name>/.env`), so a crafted archive can't write anywhere else. It then keeps a copy of the database
it replaces (`<archive>.replaced-db.sqlite`), stops the orchestrator, writes the database, and starts it again.
Existing config and `.env` files are kept unless you add `--overwrite-files`. Images, generated files, tokens and
voice models aren't backed up: they're rebuilt.

On the Pi, `scripts/backup.sh` (run daily by the systemd timer that bootstrap installs) honours `BACKUP_DIR` and
`BACKUP_KEEP` (default 14).

## Move from laptop to Pi

Everything Pi-specific is built and tested on the laptop already: every image builds and runs on arm64
(`tools/arch_check.py`), `bootstrap.sh` runs end to end in a Debian arm64 container (`tools/bootstrap_test.py`),
the listener container passes its self-test against Alfred, and the restore drill passes.

**What changes on the Pi:** `PROFILE=pi`; the voice listener runs in its own container with the USB mic
(`compose.pi.yml`, the only container with `/dev/snd`); spoken replies arrive as Discord voice messages
(`AUDIO_OUTPUT=discord`) and "🎙 Listening…" replaces the chime; the status page is reached over Tailscale; the
caretaker adds temperature and throttling checks.

1. **Before you switch:** on the laptop, `python tools/backup.py create` and copy the archive to a USB stick.
   Make sure your password manager has the root `.env`, `agents/email/.env` and `agents/briefing/.env`.
2. **Flash** Raspberry Pi OS (64-bit) with Raspberry Pi Imager (set a user, Wi-Fi and SSH there), boot, `ssh` in.
3. **Clone:** `git clone https://github.com/Brandon-Allshouse/LLMPersonalAssistant.git && cd LLMPersonalAssistant`
4. **Secrets:** create `.env`, `agents/email/.env`, `agents/briefing/.env` from your password manager
   (`chmod 600` them). Or skip `.env`: bootstrap creates one with fresh tokens and lists what to fill in.
5. **Run** `./scripts/bootstrap.sh`. The first run adds you to the `docker` group: log out, log in, run it again.
   It installs Docker (signed apt repo, capped logs), sets the timezone, turns on unattended security updates,
   installs Tailscale, builds `.venv`, sets the Pi values in `.env` (`PROFILE`, `AUDIO_OUTPUT`, `COMPOSE_FILE`,
   `DOCKER_GID`, `AUDIO_GID`), downloads and checksums the voice models, builds and starts everything, and runs the
   listener's self-test. It also sets `chmod 600` on `.env` and every `agents/*/.env` on each run. Try it first with
   `DRY_RUN=1 ./scripts/bootstrap.sh` to see every change it would make (a dry run changes nothing, `.env` included).
6. **Tailscale:** `sudo tailscale up`, then run bootstrap once more: the status page appears at
   `https://<pi-name>.<tailnet>.ts.net/status` for your own devices only. Alfred itself stays bound to 127.0.0.1.
7. **Restore your data:** copy the backup from the USB stick, then
   `.venv/bin/python tools/backup.py restore <archive> --yes`.
8. **Daily backups** to somewhere that isn't the SD card:
   `BACKUP_DIR=/mnt/usb/alfred-backups ./scripts/bootstrap.sh` installs a 03:30 systemd timer.
9. **Check:** `.venv/bin/python tools/isolation_test.py`, `.venv/bin/python tools/security_check.py`, a DM to
   Alfred, and "Alfred, what's the weather?" at the USB mic (the reply arrives as a Discord voice message).

**Restore drill** (spec Phase 10): a fresh SD card + steps 2–7 = a working Alfred with your reminders, list and
history. Practise it once while the old card still works.

The spec mentions a one-time Claude login on the Pi: not needed. Alfred uses an Anthropic API key
(`ANTHROPIC_API_KEY` in `.env`), so moving it is just copying `.env`.
