"""Discord front door: owner-only DMs, slash commands and alerts (spec section 8).

Security rules enforced here:

* Only **direct messages** from ``OWNER_DISCORD_ID`` are handled. Messages from
  anyone else, from bots, and from any server channel are ignored (and only the
  fact that something was ignored is logged, never its content).
* Slash commands check the invoking user too; anyone else gets a terse
  ephemeral refusal.
* Errors never leak internals into Discord.

Alerts (budget caps, spend limits) and reminders go to the owner as plain
text DMs and never produce audio (spec section 3). Audio is produced only while
handling one of the owner's own messages, inside ``speech_allowed()``:
a voice message is answered with text plus a voice message, and a text message
gets a spoken reply only when the owner asks Alfred to "say it".
"""

from __future__ import annotations

import base64
import io
import logging
from typing import Any, Awaitable, Callable

import discord
from discord import app_commands

from .agent_registry import AgentRegistry
from .audit import AuditLog
from .agent_registry import DispatchError
from .costs import UsageTracker
from .approvals import Approvals
from .reminders import Reminder, ReminderStore, describe
from .router import Alfred, Card, Reply
from .shopping import ShoppingList
from .speech import Audio, speech_allowed
from .voice import VoiceHandler, spoken_text, wants_speech

log = logging.getLogger("alfred.discord")

DISCORD_LIMIT = 2000
MAX_VOICE_NOTE_BYTES = 10 * 1024 * 1024   # matches the voice container's cap

# Commands that arrive with later phases; they answer politely until then.
COMING_LATER: dict[str, tuple[str, str]] = {}

# Reminder buttons. custom_id = "rem:<id>:<action>"; handled in on_interaction so
# they keep working after a restart (no in-memory View needed).
SNOOZE_ACTIONS = {"done": "Done", "10m": "10 min", "1h": "1 hour", "tmrw": "Tomorrow"}


# Every button's custom_id is "<kind>:<id>:<action>"; only these combinations are accepted.
BUTTON_ACTIONS = {"rem": set(SNOOZE_ACTIONS), "recipe": {"all", "nostaples"}, "apr": {"yes", "no"}}


def parse_button(custom_id: str) -> tuple[str, int, str] | None:
    """'recipe:4:all' -> ('recipe', 4, 'all'); anything not allowlisted -> None."""
    parts = custom_id.split(":")
    if len(parts) != 3 or parts[0] not in BUTTON_ACTIONS or not parts[1].isdigit() \
            or parts[2] not in BUTTON_ACTIONS[parts[0]]:
        return None
    return parts[0], int(parts[1]), parts[2]


def parse_reminder_button(custom_id: str) -> tuple[int, str] | None:
    """'rem:12:10m' -> (12, '10m'); anything else -> None."""
    parsed = parse_button(custom_id)
    return (parsed[1], parsed[2]) if parsed and parsed[0] == "rem" else None


def recipe_view(rid: int) -> discord.ui.View:
    """'Add all' / 'Add, skip staples' buttons under a recipe card."""
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="🛒 Add all", style=discord.ButtonStyle.primary, custom_id=f"recipe:{rid}:all"))
    view.add_item(discord.ui.Button(label="🛒 Add, skip staples", style=discord.ButtonStyle.secondary,
                                    custom_id=f"recipe:{rid}:nostaples"))
    return view


def approval_view(aid: int) -> discord.ui.View:
    """✅ / ❌ buttons under an approval request."""
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="✅ Approve", style=discord.ButtonStyle.success, custom_id=f"apr:{aid}:yes"))
    view.add_item(discord.ui.Button(label="❌ Decline", style=discord.ButtonStyle.danger, custom_id=f"apr:{aid}:no"))
    return view


def card_view(card: Card) -> discord.ui.View | None:
    """Buttons for a card, if it has any."""
    if card.kind == "recipe":
        return recipe_view(card.ref)
    if card.kind == "approval":
        return approval_view(card.ref)
    return None


def reminder_view(rid: int) -> discord.ui.View:
    """The Done / 10 min / 1 hour / Tomorrow buttons for one reminder."""
    view = discord.ui.View(timeout=None)
    for action, label in SNOOZE_ACTIONS.items():
        style = discord.ButtonStyle.success if action == "done" else discord.ButtonStyle.secondary
        view.add_item(discord.ui.Button(label=label, style=style, custom_id=f"rem:{rid}:{action}"))
    return view


def format_weather(now: dict[str, Any], today: dict[str, Any], address: str) -> str:
    """Plain-code weather summary for /weather (no model call)."""
    loc = now.get("location", "")
    lines = [f"**Weather for {loc}**", f"Now: {now.get('summary', '')}", f"Today: {today.get('summary', '')}"]
    return "\n".join(lines) + f"\nAt your service, {address}."


def is_audio_attachment(content_type: str | None, filename: str, is_voice_message: bool) -> bool:
    """True for a Discord voice message or an attached audio file."""
    return is_voice_message or (content_type or "").startswith("audio/") or \
        filename.lower().endswith((".ogg", ".opus", ".mp3", ".m4a", ".wav"))


class VoiceMessageFile(discord.File):
    """An OGG/Opus attachment carrying the extra fields a native Discord voice message needs."""

    def __init__(self, audio: Audio) -> None:
        super().__init__(io.BytesIO(audio.data), filename="voice-message.ogg")
        self._duration = max(audio.duration_s, 0.1)
        self._waveform = base64.b64encode(audio.waveform).decode()

    def to_dict(self, index: int) -> dict[str, Any]:  # noqa: D102 - discord.py hook
        data = super().to_dict(index)
        data.update(duration_secs=round(self._duration, 2), waveform=self._waveform)
        return data


def is_owner_dm(author_id: int, owner_id: int, is_dm: bool, is_bot: bool) -> bool:
    """True only for a human-authored DM from the owner."""
    return is_dm and not is_bot and author_id == owner_id


def split_message(text: str, limit: int = DISCORD_LIMIT) -> list[str]:
    """Split ``text`` into Discord-sized chunks, preferring line breaks."""
    chunks, rest = [], text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    if rest:
        chunks.append(rest)
    return chunks or [""]


def format_cost(summary: dict[str, Any]) -> str:
    """Render the usage summary for ``/cost``."""
    lines = [f"**Usage**: {summary['day']}",
             f"Today: **${summary['usd_today']:.4f}** of ${summary.get('daily_usd_cap') or 0:.2f} · "
             f"{summary['calls_today']} calls",
             f"This month: **${summary['usd_month']:.4f}** of ${summary.get('monthly_usd_cap') or 0:.2f}"]
    if summary["callers"]:
        lines.append("")
        lines.append("```")
        lines.append(f"{'caller':<12}{'calls':>6}{'tokens':>9}{'today $':>10}{'month $':>10}")
        for c in summary["callers"]:
            lines.append(f"{c['caller']:<12}{c['calls_today'] or 0:>6}{c['tokens_today'] or 0:>9}"
                         f"{c['usd_today'] or 0:>10.4f}{c['usd_month'] or 0:>10.4f}")
        lines.append("```")
    else:
        lines.append("No model calls yet this month.")
    return "\n".join(lines)


def format_agents(registry: AgentRegistry) -> str:
    """Render the agent list for ``/agents`` and ``/status``."""
    if not registry.agents:
        return "No agents are installed."
    rows = []
    for name in sorted(registry.agents):
        a = registry.agents[name]
        state = "⏸ paused" if a.paused else ("✅ healthy" if a.healthy else
                                             ("❌ unreachable" if a.healthy is False else "… checking"))
        rows.append(f"**{name}**: {state}\n  {a.description}")
    return "\n".join(rows)


HELP_TEXT = (
    "Talk to me in plain words here in DMs. Commands:\n"
    "`/status` health and spending · `/cost` usage per agent · `/agents` installed agents\n"
    "`/weather` now and today · `/reminders` upcoming reminders · `/list` shopping list\n"
    "`/pause <agent>` · `/resume <agent>` · `/help`\n"
    "`/brief` or \"Good morning, Alfred\": your daily briefing\n"
    "Ask for a recipe (\"I want to eat chicken parm\") and use its buttons to fill the list.\n"
    "Send a voice message and I'll answer aloud; add \"say it\" to any message to hear the reply."
)


class AlfredBot(discord.Client):
    """The Discord client. One instance, owned by the orchestrator.

    Args:
        owner_id: The only Discord user Alfred serves.
        alfred: Conversation core.
        registry: Agent registry.
        tracker: Usage tracker (``/cost``).
        audit: Audit log.
        set_paused: Callback persisting an agent's paused state.
        reminders: Reminder store (delivery buttons, /reminders).
        shopping: Shopping list (/list, recipe buttons).
        approvals: Pending approvals (✅/❌ buttons).
        voice: Voice handler (voice messages, "say it"); None if the voice service isn't configured.
    """

    def __init__(self, owner_id: int, alfred: Alfred, registry: AgentRegistry, tracker: UsageTracker,
                 audit: AuditLog, set_paused: Callable[[str, bool], None], reminders: ReminderStore,
                 shopping: ShoppingList, approvals: Approvals, voice: VoiceHandler | None = None) -> None:
        intents = discord.Intents.none()
        intents.guilds = True       # not privileged; discord.py needs it for consistent state
        intents.dm_messages = True
        intents.message_content = True  # privileged: enabled in the Developer Portal
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.owner_id = owner_id
        self.alfred = alfred
        self.registry = registry
        self.tracker = tracker
        self.audit = audit
        self._set_paused = set_paused
        self.reminders = reminders
        self.shopping = shopping
        self.approvals = approvals
        self.voice = voice
        self._last_spoken = ""
        self.tree = app_commands.CommandTree(self)
        self._register_commands()

    # ------------------------------------------------------------- lifecycle
    async def setup_hook(self) -> None:
        """Publish slash commands (global, DM-only)."""
        synced = await self.tree.sync()
        log.info("slash commands synced", extra={"count": len(synced)})

    async def on_ready(self) -> None:  # noqa: D102 - discord.py event
        log.info("discord connected", extra={"bot_user_id": self.user.id if self.user else None})

    # -------------------------------------------------------------- messages
    async def on_message(self, message: discord.Message) -> None:
        """Handle owner DMs; ignore everything else."""
        if message.author.id == (self.user.id if self.user else None):
            return
        is_dm = isinstance(message.channel, discord.DMChannel)
        if not is_owner_dm(message.author.id, self.owner_id, is_dm, message.author.bot):
            if is_dm and not message.author.bot:
                self.audit.record("ignored_dm", "discord", author_id=message.author.id)
            return
        # The owner asked: a spoken reply is allowed for this message only (spec section 3).
        with speech_allowed():
            await self._owner_message(message)

    async def _owner_message(self, message: discord.Message) -> None:
        channel = message.channel
        voice_note = next((a for a in message.attachments
                           if is_audio_attachment(a.content_type, a.filename, a.is_voice_message())), None)
        if voice_note is not None:
            text = await self._transcribe(channel, voice_note)
            if not text:
                return
            await channel.send(f"🎙 Heard: {text}")
            speak, via = True, "discord_voice"
        else:
            text, speak, repeat = wants_speech(message.content)
            if repeat:
                await self._say(channel, self._last_spoken, missing="There's nothing for me to repeat yet")
                return
            via = "discord_text"
        if not text.strip():
            return
        self.audit.record("owner_message", "owner", chars=len(text), via=via)
        async with channel.typing():
            reply = await self.alfred.respond(text, channel=via)
        await self._send_reply(channel, reply)
        self._last_spoken = spoken_text(reply)
        if speak:
            await self._say(channel, self._last_spoken)

    async def _transcribe(self, channel: discord.abc.Messageable, note: discord.Attachment) -> str | None:
        """Download and transcribe a voice note; tell the owner if that isn't possible."""
        if self.voice is None:
            await channel.send(f"I can't listen to voice messages yet, {self.alfred.address}. Text will do nicely.")
            return None
        if note.size > MAX_VOICE_NOTE_BYTES:
            await channel.send(f"That recording is rather long for me, {self.alfred.address}. Under two minutes, please.")
            return None
        async with channel.typing():
            text = await self.voice.transcribe(await note.read())
        if text is None:
            await channel.send(f"My hearing has failed me, {self.alfred.address}. The voice service isn't answering.")
        elif not text:
            await channel.send(f"I'm afraid I couldn't make that out, {self.alfred.address}.")
        self.audit.record("voice_request", "owner", via="discord_voice", bytes=note.size, understood=bool(text))
        return text

    async def _say(self, channel: discord.abc.Messageable, text: str, missing: str = "") -> None:
        """Speak ``text`` as a Discord voice message (only ever inside an owner request)."""
        if not text:
            if missing:
                await channel.send(f"{missing}, {self.alfred.address}.")
            return
        if self.voice is None:
            await channel.send(f"I have no voice configured, {self.alfred.address}.")
            return
        audio = await self.voice.speak(text, "ogg")
        if audio is None:
            await channel.send(f"My voice has gone, {self.alfred.address}; the text above will have to do.")
            return
        await self._send_voice(channel, audio)

    async def _send_reply(self, channel: discord.abc.Messageable, reply: Reply) -> None:
        """Alfred's words, then each card (with its buttons)."""
        for chunk in split_message(reply.text):
            await channel.send(chunk)
        for card in reply.cards:
            chunks = split_message(card.text)
            for chunk in chunks[:-1]:
                await channel.send(chunk)
            view = card_view(card)
            await channel.send(chunks[-1], view=view) if view else await channel.send(chunks[-1])

    async def _send_voice(self, channel: discord.abc.Messageable, audio: Audio) -> None:
        """Send audio as a native voice message; fall back to a plain audio file (spec section 8)."""
        try:
            target = await channel._get_channel()  # type: ignore[attr-defined]
            with discord.http.handle_message_parameters(file=VoiceMessageFile(audio),
                                                        flags=discord.MessageFlags(voice=True)) as params:
                await self.http.send_message(target.id, params=params)
        except (discord.HTTPException, AttributeError, TypeError) as exc:
            log.warning("voice message failed; sending an audio file", extra={"error": type(exc).__name__})
            await channel.send(file=discord.File(io.BytesIO(audio.data), filename="alfred-reply.ogg"))

    # ------------------------------------------- the voice handler's Discord side
    async def _owner_dm(self) -> discord.DMChannel:
        user = self.get_user(self.owner_id) or await self.fetch_user(self.owner_id)
        return user.dm_channel or await user.create_dm()

    async def send_text(self, text: str) -> None:
        """Post text to the owner's DMs (used for mic requests)."""
        dm = await self._owner_dm()
        for chunk in split_message(text):
            await dm.send(chunk)

    async def send_reply(self, reply: Reply) -> None:
        """Post a full reply to the owner's DMs (used for mic requests)."""
        self._last_spoken = spoken_text(reply)
        await self._send_reply(await self._owner_dm(), reply)

    async def send_voice(self, audio: Audio) -> None:
        """Post a voice message to the owner's DMs (mic requests with AUDIO_OUTPUT discord/both)."""
        await self._send_voice(await self._owner_dm(), audio)

    async def send_card(self, card: Card) -> None:
        """Send a card (with its buttons) to the owner's DMs: used for scheduled tasks' approval requests."""
        try:
            dm = await self._owner_dm()
            chunks = split_message(card.text)
            for chunk in chunks[:-1]:
                await dm.send(chunk)
            view = card_view(card)
            await dm.send(chunks[-1], view=view) if view else await dm.send(chunks[-1])
        except discord.DiscordException:
            log.exception("could not deliver card to owner")

    async def notify(self, text: str) -> None:
        """Send a text alert to the owner's DMs (never audio)."""
        try:
            user = self.get_user(self.owner_id) or await self.fetch_user(self.owner_id)
            for chunk in split_message(text):
                await user.send(chunk)
        except discord.DiscordException:
            log.exception("could not deliver alert to owner")

    # ------------------------------------------------------------- reminders
    async def deliver_reminder(self, rem: Reminder) -> bool:
        """Send a due reminder as a text DM with snooze buttons. Text only, never audio."""
        if not self.is_ready():
            return False  # retried on the next scheduler tick
        try:
            user = self.get_user(self.owner_id) or await self.fetch_user(self.owner_id)
            await user.send(f"⏰ **Reminder:** {rem.text}", view=reminder_view(rem.id))
            return True
        except discord.DiscordException:
            log.exception("could not deliver reminder", extra={"reminder": rem.id})
            return False

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Handle card buttons (slash commands are handled by the command tree)."""
        if interaction.type != discord.InteractionType.component:
            return
        parsed = parse_button(str((interaction.data or {}).get("custom_id", "")))
        if parsed is None:
            return
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This butler is in private service.", ephemeral=True)
            return
        kind, ref, action = parsed
        if kind == "rem":
            await self._reminder_button(interaction, ref, action)
        elif kind == "recipe":
            added = self.shopping.add_recipe(ref, skip_staples=(action == "nostaples"))
            self.audit.record("recipe_to_list", "owner", recipe=ref, count=len(added or []), action=action)
            text = ("That recipe is no longer on file." if added is None else
                    f"🛒 Added {len(added)} item(s) to the shopping list" +
                    (" (staples skipped)." if action == "nostaples" else ".") + " `/list` to see it.")
            # Keep the recipe visible; just remove the buttons and confirm.
            await interaction.response.edit_message(view=None)
            await interaction.followup.send(text)
        elif kind == "apr":
            # Acknowledge first: Discord gives a button 3 seconds, and an approved
            # action (freeing Docker disk space) can take minutes. Removing the
            # buttons also stops a second tap while it runs.
            await interaction.response.edit_message(view=None)
            if action == "yes":
                await interaction.followup.send("⏳ Approved. Working on it…")
            result = await self.approvals.decide(ref, approve=(action == "yes"))
            await interaction.followup.send(result)

    async def _reminder_button(self, interaction: discord.Interaction, rid: int, action: str) -> None:
        """Done / snooze for a delivered reminder."""
        rem = self.reminders.get(rid)
        if rem is None:
            await interaction.response.edit_message(content="That reminder no longer exists.", view=None)
            return
        if action == "done":
            self.reminders.done(rid)
            text = f"✅ ~~{rem.text}~~"
        else:
            new = (self.reminders.snooze_tomorrow(rid) if action == "tmrw"
                   else self.reminders.snooze(rid, 600 if action == "10m" else 3600))
            when = new.local_due().strftime("%a %H:%M") if new else "later"
            text = f"💤 {rem.text}: snoozed until {when}"
        self.audit.record("reminder_button", "owner", id=rid, action=action)
        await interaction.response.edit_message(content=text, view=None)

    # -------------------------------------------------------------- commands
    def _register_commands(self) -> None:
        tree = self.tree
        dm_only = app_commands.allowed_contexts(guilds=False, dms=True, private_channels=False)
        guild_install = app_commands.allowed_installs(guilds=True, users=False)

        async def guard(interaction: discord.Interaction, name: str) -> bool:
            """Owner-only gate for every slash command; anyone else gets a terse ephemeral refusal.

            Security: this, not the DM-only context, is the access control (a
            stranger can DM the bot too). Only the refused user's id is audited.
            """
            if interaction.user.id != self.owner_id:
                await interaction.response.send_message("This butler is in private service.", ephemeral=True)
                self.audit.record("ignored_command", "discord", command=name, user_id=interaction.user.id)
                return False
            self.audit.record("command", "owner", command=name)
            return True

        def command(name: str, description: str) -> Callable[[Callable[..., Awaitable[None]]], Any]:
            def deco(fn: Callable[..., Awaitable[None]]) -> Any:
                return tree.command(name=name, description=description)(dm_only(guild_install(fn)))
            return deco

        @command("help", "What Alfred can do")
        async def help_cmd(interaction: discord.Interaction) -> None:
            if await guard(interaction, "help"):
                await interaction.response.send_message(HELP_TEXT)

        @command("status", "Agent health and today's spending")
        async def status_cmd(interaction: discord.Interaction) -> None:
            if await guard(interaction, "status"):
                totals = self.tracker.global_totals()
                await interaction.response.send_message(
                    f"{format_agents(self.registry)}\n\nSpent today: **${totals['usd_today']:.4f}** · "
                    f"this month: **${totals['usd_month']:.4f}**")

        @command("cost", "Model usage and cost per agent")
        async def cost_cmd(interaction: discord.Interaction) -> None:
            if await guard(interaction, "cost"):
                await interaction.response.send_message(format_cost(self.tracker.summary()))

        @command("agents", "List installed agents")
        async def agents_cmd(interaction: discord.Interaction) -> None:
            if await guard(interaction, "agents"):
                await interaction.response.send_message(format_agents(self.registry))

        async def set_paused(interaction: discord.Interaction, agent: str, paused: bool) -> None:
            if agent not in self.registry.agents:
                await interaction.response.send_message(f"There is no agent called `{agent[:40]}`.")
                return
            self._set_paused(agent, paused)
            verb = "paused" if paused else "resumed"
            await interaction.response.send_message(f"The {agent} agent is {verb}, {self.alfred.address}.")

        @command("pause", "Pause an agent")
        @app_commands.describe(agent="Agent name")
        async def pause_cmd(interaction: discord.Interaction, agent: str) -> None:
            if await guard(interaction, "pause"):
                await set_paused(interaction, agent, True)

        @command("resume", "Resume a paused agent")
        @app_commands.describe(agent="Agent name")
        async def resume_cmd(interaction: discord.Interaction, agent: str) -> None:
            if await guard(interaction, "resume"):
                await set_paused(interaction, agent, False)

        @command("reminders", "Upcoming reminders")
        async def reminders_cmd(interaction: discord.Interaction) -> None:
            if await guard(interaction, "reminders"):
                items = [describe(r) for r in self.reminders.upcoming()]
                body = "\n".join(items) if items else "No reminders pending."
                await interaction.response.send_message(f"**Upcoming reminders**\n{body}")

        @command("weather", "Weather now and today")
        async def weather_cmd(interaction: discord.Interaction) -> None:
            if not await guard(interaction, "weather"):
                return
            await interaction.response.defer(thinking=True)
            ctx = self.alfred.task_context("weather")
            try:
                now = await self.registry.dispatch("weather", "current", {}, ctx)
                today = await self.registry.dispatch("weather", "forecast", {"day": "today"}, ctx)
                text = format_weather(now.result, today.result, self.alfred.address)
            except DispatchError:
                log.exception("weather command failed")
                text = f"The weather service isn't answering just now, {self.alfred.address}."
            await interaction.followup.send(text)

        @command("brief", "Your daily briefing")
        async def brief_cmd(interaction: discord.Interaction) -> None:
            if not await guard(interaction, "brief"):
                return
            await interaction.response.defer(thinking=True)
            reply = await self.alfred.briefing_reply()
            chunks = split_message("\n\n".join([reply.text, *(c.text for c in reply.cards)]))
            await interaction.followup.send(chunks[0])
            for chunk in chunks[1:]:
                await interaction.followup.send(chunk)

        @command("list", "The shopping list, by store section")
        async def list_cmd(interaction: discord.Interaction) -> None:
            if await guard(interaction, "list"):
                chunks = split_message(f"**Shopping list**\n{self.shopping.render()}")
                await interaction.response.send_message(chunks[0])
                for chunk in chunks[1:]:
                    await interaction.followup.send(chunk)

        def later(name: str, what: str, phase: str) -> None:
            @command(name, f"{what} (coming in {phase})")
            async def _cmd(interaction: discord.Interaction) -> None:
                if await guard(interaction, name):
                    await interaction.response.send_message(
                        f"{what} isn't in my repertoire yet, {self.alfred.address}. It arrives in {phase}.")

        for name, (what, phase) in COMING_LATER.items():
            later(name, what, phase)
