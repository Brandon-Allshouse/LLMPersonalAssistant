"""Discord front door: owner-only DMs, slash commands and alerts (spec section 8).

Security rules enforced here:

* Only **direct messages** from ``OWNER_DISCORD_ID`` are handled. Messages from
  anyone else, from bots, and from any server channel are ignored (and only the
  fact that something was ignored is logged, never its content).
* Slash commands check the invoking user too; anyone else gets a terse
  ephemeral refusal.
* Errors never leak internals into Discord.

Alerts (budget caps, spend limits) go to the owner as plain text DMs. Nothing
here ever produces audio (spec section 3).
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

import discord
from discord import app_commands

from .agent_registry import AgentRegistry
from .audit import AuditLog
from .costs import UsageTracker
from .router import Alfred

log = logging.getLogger("alfred.discord")

DISCORD_LIMIT = 2000

# Commands that arrive with later phases; they answer politely until then.
COMING_LATER = {
    "brief": ("Your daily briefing", "Phase 6"),
    "weather": ("The weather", "Phase 3"),
    "reminders": ("Your reminders", "Phase 3"),
    "list": ("The shopping list", "Phase 4"),
}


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
    "`/pause <agent>` · `/resume <agent>` · `/help`\n"
    "Coming with later phases: `/weather`, `/reminders`, `/list`, `/brief`."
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
    """

    def __init__(self, owner_id: int, alfred: Alfred, registry: AgentRegistry, tracker: UsageTracker,
                 audit: AuditLog, set_paused: Callable[[str, bool], None]) -> None:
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
        self.audit.record("owner_message", "owner", chars=len(message.content))
        async with message.channel.typing():
            reply = await self.alfred.handle(message.content)
        for chunk in split_message(reply):
            await message.channel.send(chunk)

    async def notify(self, text: str) -> None:
        """Send a text alert to the owner's DMs (never audio)."""
        try:
            user = self.get_user(self.owner_id) or await self.fetch_user(self.owner_id)
            for chunk in split_message(text):
                await user.send(chunk)
        except discord.DiscordException:
            log.exception("could not deliver alert to owner")

    # -------------------------------------------------------------- commands
    def _register_commands(self) -> None:
        tree = self.tree
        dm_only = app_commands.allowed_contexts(guilds=False, dms=True, private_channels=False)
        guild_install = app_commands.allowed_installs(guilds=True, users=False)

        async def guard(interaction: discord.Interaction, name: str) -> bool:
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

        def later(name: str, what: str, phase: str) -> None:
            @command(name, f"{what} (coming in {phase})")
            async def _cmd(interaction: discord.Interaction) -> None:
                if await guard(interaction, name):
                    await interaction.response.send_message(
                        f"{what} isn't in my repertoire yet, {self.alfred.address}. It arrives in {phase}.")

        for name, (what, phase) in COMING_LATER.items():
            later(name, what, phase)
