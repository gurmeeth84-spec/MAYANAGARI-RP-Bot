from __future__ import annotations

import asyncio
import datetime
import io
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import dotenv_values, load_dotenv

BASE_DIR = Path(__file__).resolve().parent
PROJECT_ENV_FILE = BASE_DIR / ".env"
load_dotenv(PROJECT_ENV_FILE, override=False)

# Older local setups sometimes keep .env inside the active venv. Support that
# location as a fallback while keeping the project-root file canonical.
VENV_ENV_FILE = Path(sys.prefix) / ".env"
ENV_SOURCE_IS_VENV = False
if (
    not (os.getenv("DISCORD_TOKEN") or "").strip()
    and sys.prefix != sys.base_prefix
    and VENV_ENV_FILE != PROJECT_ENV_FILE
    and VENV_ENV_FILE.is_file()
):
    for key, value in dotenv_values(VENV_ENV_FILE).items():
        if value is not None and not (os.getenv(key) or "").strip():
            os.environ[key] = value
    ENV_SOURCE_IS_VENV = bool((os.getenv("DISCORD_TOKEN") or "").strip())

DATA_DIR = Path(os.getenv("BOT_DATA_DIR", BASE_DIR)).expanduser().resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
EXTENSIONS_DIR = BASE_DIR / "extensions"

BOT_BRAND = "Mayanagari RP Bot"
SERVER_BRAND = "Mayanagari Life RP"
BRAND_FOOTER = f"{BOT_BRAND} • {SERVER_BRAND}"
BRAND_ACCENT = discord.Color.from_rgb(196, 145, 56)
BRAND_SUCCESS = discord.Color.from_rgb(42, 130, 87)
BRAND_WARNING = discord.Color.from_rgb(196, 119, 48)
BRAND_DANGER = discord.Color.from_rgb(155, 45, 51)
HELP_ACCENT = BRAND_ACCENT


def _clip_embed_text(value: object | None, limit: int, fallback: str = "\u200b") -> str:
    text = "" if value is None else str(value)
    if not text.strip():
        return fallback
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


class BrandedEmbed(discord.Embed):
    """Embed defaults and limits shared by every bot response."""

    def __init__(self, **kwargs):
        title = kwargs.pop("title", None)
        description = kwargs.pop("description", None)
        if kwargs.get("color") is None:
            kwargs["color"] = BRAND_ACCENT
        if kwargs.get("timestamp") is None:
            kwargs["timestamp"] = discord.utils.utcnow()
        super().__init__(
            title=_clip_embed_text(title, 256, "") if title is not None else None,
            description=_clip_embed_text(description, 4096, "") if description is not None else None,
            **kwargs,
        )
        self.set_footer()

    def add_field(self, *, name: str, value: str, inline: bool = True):
        return super().add_field(
            name=_clip_embed_text(name, 256),
            value=_clip_embed_text(value, 1024),
            inline=inline,
        )

    def set_footer(self, *, text: str | None = None, icon_url: str | None = None):
        supplied = (text or "").strip()
        if supplied.startswith(BRAND_FOOTER):
            suffix = supplied[len(BRAND_FOOTER):].lstrip(" •·—-")
        elif supplied.startswith(BOT_BRAND):
            suffix = supplied[len(BOT_BRAND):].lstrip(" •·—-")
        else:
            suffix = supplied
        footer = BRAND_FOOTER if not suffix else f"{BRAND_FOOTER} • {suffix}"
        return super().set_footer(
            text=_clip_embed_text(footer, 2048),
            icon_url=icon_url,
        )


LOGGER = logging.getLogger("mayanagari_rp_bot")


@dataclass(frozen=True)
class Settings:
    token: str
    dev_guild_id: int | None
    log_level: int


def load_settings() -> Settings:
    """Validate runtime configuration without ever logging the bot token."""
    token = (os.getenv("DISCORD_TOKEN") or "").strip()
    if not token:
        raise ValueError(
            "DISCORD_TOKEN is missing or empty. Set it in the process environment, "
            f"{PROJECT_ENV_FILE}, or the active virtual environment's .env file."
        )

    raw_guild_id = (os.getenv("DEV_GUILD_ID") or "").strip()
    try:
        dev_guild_id = int(raw_guild_id) if raw_guild_id else None
    except ValueError as exc:
        raise ValueError("DEV_GUILD_ID must be a numeric Discord server ID.") from exc
    if dev_guild_id is not None and dev_guild_id <= 0:
        raise ValueError("DEV_GUILD_ID must be a positive Discord server ID.")

    raw_level = (os.getenv("LOG_LEVEL") or "INFO").strip().upper()
    log_level = getattr(logging, raw_level, None)
    if not isinstance(log_level, int):
        raise ValueError("LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR, or CRITICAL.")

    return Settings(token=token, dev_guild_id=dev_guild_id, log_level=log_level)


def configure_logging(level: int) -> None:
    """Configure readable console logs and a small rotating local log file."""
    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root_logger.addHandler(console)

    try:
        file_handler = RotatingFileHandler(
            DATA_DIR / "bot.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
    except OSError:
        logging.getLogger("mayanagari_rp_bot").exception(
            "Could not open the rotating log file; console logging remains enabled."
        )
    else:
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

CFG_FILE = str(DATA_DIR / "verify_cfg.json")
POLL_FILE = str(DATA_DIR / "polls_cfg.json")
GUARD_FILE = str(DATA_DIR / "antinuke_cfg.json")
WELCOME_FILE = str(DATA_DIR / "welcome_cfg.json")
PANIC_FILE = str(DATA_DIR / "panic_cfg.json")
MODTAG_FILE = str(DATA_DIR / "modtag_cfg.json")
STATS_FILE = str(DATA_DIR / "serverstats_cfg.json")

intents = discord.Intents.none()
intents.guilds = True
intents.guild_messages = True
intents.members = True
intents.presences = True

BADGES = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]
RP_NAME_REGEX = re.compile(r"^[A-Z][a-z]{1,15}_[A-Z][a-z]{1,15}$")

del_hist: dict[tuple[int, int], deque[float]] = defaultdict(deque)
role_hist: dict[tuple[int, int], deque[float]] = defaultdict(deque)
actor_logs: dict[tuple[int, int], deque[dict]] = defaultdict(deque)
stats_last_update: dict[int, float] = {}
file_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)


def load_json(path: str) -> dict:
    with file_locks[path]:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data if isinstance(data, dict) else {}
            except (json.JSONDecodeError, OSError):
                return {}
        return {}


def save_json(path: str, data: dict) -> None:
    with file_locks[path]:
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_path, path)


def is_admin(member: discord.Member) -> bool:
    return member.guild_permissions.administrator


def is_owner(interaction: discord.Interaction) -> bool:
    return bool(interaction.guild and interaction.user.id == interaction.guild.owner_id)


def get_guard(guild_id: int) -> dict:
    data = load_json(GUARD_FILE)
    guild_cfg = data.get(str(guild_id))
    if not isinstance(guild_cfg, dict):
        guild_cfg = {"save_server": False, "whitelist_active": False, "whitelist": []}
        data[str(guild_id)] = guild_cfg
        save_json(GUARD_FILE, data)
    guild_cfg.setdefault("save_server", False)
    guild_cfg.setdefault("whitelist_active", False)
    guild_cfg.setdefault("whitelist", [])
    return guild_cfg


def set_guard(guild_id: int, cfg: dict) -> None:
    data = load_json(GUARD_FILE)
    data[str(guild_id)] = cfg
    save_json(GUARD_FILE, data)


def is_owner_or_whitelisted(guild: discord.Guild | None, user_id: int) -> bool:
    if not guild:
        return False
    if user_id == guild.owner_id:
        return True
    cfg = get_guard(guild.id)
    return user_id in cfg.get("whitelist", [])


def get_modtags(guild_id: int) -> list[int]:
    data = load_json(MODTAG_FILE)
    raw = data.get(str(guild_id), [])
    return [int(x) for x in raw] if isinstance(raw, list) else []


def set_modtags(guild_id: int, user_ids: list[int]) -> None:
    data = load_json(MODTAG_FILE)
    data[str(guild_id)] = list(dict.fromkeys(user_ids))
    save_json(MODTAG_FILE, data)


def format_welcome_text(template: str, member: discord.Member) -> str:
    guild = member.guild
    replacements = {
        "{user}": member.mention,
        "{username}": member.display_name,
        "{tag}": str(member),
        "{server}": SERVER_BRAND,
        "{member_count}": str(guild.member_count or len(guild.members)),
    }
    result = template
    for key, val in replacements.items():
        result = result.replace(key, val)
    return result


def validate_rp_name(name: str) -> tuple[bool, str]:
    cleaned = name.strip()
    if "_" not in cleaned:
        return False, "Missing underscore `_`. Expected format: `FirstName_LastName` (e.g. `Aarav_Sharma`)."
    parts = cleaned.split("_")
    if len(parts) != 2:
        return False, "Only one underscore `_` is allowed (e.g. `Aarav_Sharma`)."
    first, last = parts
    if not first.isalpha() or not last.isalpha():
        return False, "Only English letters (A–Z) are allowed—no numbers, spaces, or symbols."
    if not (2 <= len(first) <= 16 and 2 <= len(last) <= 16):
        return False, "First and last names must each be **2 to 16 characters** long."
    if not RP_NAME_REGEX.match(cleaned):
        return False, f"Capitalization must be `FirstName_LastName` (suggested: `{first.capitalize()}_{last.capitalize()}`)."
    return True, f"Valid RP Name: `{cleaned}`"


def compute_guild_counts(guild: discord.Guild) -> tuple[int, int, int, int]:
    members = guild.members
    total = guild.member_count or len(members)
    bots = sum(1 for m in members if m.bot)
    humans = max(0, total - bots)
    online = sum(1 for m in members if m.status != discord.Status.offline)
    return total, humans, bots, online


async def update_server_stats(guild: discord.Guild, force: bool = False) -> None:
    cfg = load_json(STATS_FILE).get(str(guild.id))
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        return

    now = time.monotonic()
    if not force and now - stats_last_update.get(guild.id, 0) < 20:
        return
    stats_last_update[guild.id] = now

    total, humans, bots, online = compute_guild_counts(guild)
    targets = [
        (cfg.get("members_id"), f"Members: {total:,}"),
        (cfg.get("humans_id"), f"Humans: {humans:,}"),
        (cfg.get("bots_id"), f"Bots: {bots:,}"),
        (cfg.get("online_id"), f"Online: {online:,}"),
    ]
    for cid, desired_name in targets:
        if not cid:
            continue
        ch = guild.get_channel(int(cid))
        if isinstance(ch, discord.VoiceChannel) and ch.name != desired_name:
            try:
                await ch.edit(name=desired_name, reason="Auto-update server stats")
            except (discord.Forbidden, discord.HTTPException):
                continue


def record_action(guild_id: int, executor_id: int, item: dict) -> None:
    q = actor_logs[(guild_id, executor_id)]
    q.append(item)
    while len(q) > 25:
        q.popleft()


async def recover_actions(guild: discord.Guild, executor_id: int) -> list[str]:
    q = actor_logs.pop((guild.id, executor_id), deque())
    recovered: list[str] = []
    role_map: dict[int, discord.Role] = {}

    for act in reversed(q):
        kind = act.get("kind")
        try:
            if kind == "role_del":
                existing = guild.get_role(act["id"])
                if not existing:
                    pos = min(act.get("position", 1), max(1, len(guild.roles) - 1))
                    r = await guild.create_role(
                        name=act["name"],
                        permissions=discord.Permissions(act["permissions"]),
                        colour=discord.Colour(act["colour"]),
                        hoist=act["hoist"],
                        mentionable=act["mentionable"],
                        reason="Anti-Nuke auto-recovery",
                    )
                    try:
                        await r.edit(position=pos)
                    except discord.Forbidden:
                        LOGGER.debug("Could not restore role position for guild %s, role %s", guild.id, r.id)
                    role_map[act["id"]] = r
                    recovered.append(f"Role `@{act['name']}`")
            elif kind == "chan_del":
                cat = guild.get_channel(act["category_id"]) if act.get("category_id") else None
                parent = cat if isinstance(cat, discord.CategoryChannel) else None
                overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {}
                for tid, allow_v, deny_v, is_role in act.get("overwrites", []):
                    target = guild.get_role(tid) if is_role else guild.get_member(tid)
                    if target:
                        overwrites[target] = discord.PermissionOverwrite.from_pair(
                            discord.Permissions(allow_v), discord.Permissions(deny_v)
                        )
                ctype = act.get("type", "text")
                if ctype == "voice":
                    await guild.create_voice_channel(
                        name=act["name"],
                        category=parent,
                        overwrites=overwrites,
                        reason="Anti-Nuke auto-recovery",
                    )
                elif ctype == "category":
                    await guild.create_category(
                        name=act["name"],
                        overwrites=overwrites,
                        reason="Anti-Nuke auto-recovery",
                    )
                else:
                    await guild.create_text_channel(
                        name=act["name"],
                        topic=act.get("topic"),
                        slowmode_delay=act.get("slowmode", 0),
                        nsfw=act.get("nsfw", False),
                        category=parent,
                        overwrites=overwrites,
                        reason="Anti-Nuke auto-recovery",
                    )
                recovered.append(f"Channel `#{act['name']}`")
            elif kind == "role_mod":
                target = guild.get_member(act["target_id"])
                if target:
                    for rid in act.get("added", []):
                        role = guild.get_role(rid) or role_map.get(rid)
                        if role and role in target.roles and role.is_assignable():
                            await target.remove_roles(role, reason="Anti-Nuke revert added role")
                            recovered.append(f"Reverted +{role.name} on {target.display_name}")
                    for rid in act.get("removed", []):
                        role = guild.get_role(rid) or role_map.get(rid)
                        if role and role not in target.roles and role.is_assignable():
                            await target.add_roles(role, reason="Anti-Nuke restore removed role")
                            recovered.append(f"Restored -{role.name} on {target.display_name}")
        except (discord.Forbidden, discord.HTTPException):
            continue

    return recovered


async def neutralize(guild: discord.Guild, executor_id: int, reason_text: str) -> None:
    member = guild.get_member(executor_id)
    if not member or member.id == guild.owner_id or (guild.me and member.id == guild.me.id):
        return

    removable = [r for r in member.roles if not r.is_default() and r.is_assignable()]
    stripped = [r.name for r in removable]
    try:
        if removable:
            await member.remove_roles(*removable, reason=f"Anti-Nuke: {reason_text}")
        role_msg = "All removable roles stripped." if removable else "No removable roles below bot."
    except discord.Forbidden:
        role_msg = "Failed to strip roles (check role hierarchy)."

    recovered = await recover_actions(guild, executor_id)

    if guild.owner:
        emb = BrandedEmbed(
            title="🚨 Anti-Nuke Triggered & Recovered",
            description=f"**Server:** {SERVER_BRAND}\n**Reason:** {reason_text}",
            color=BRAND_DANGER,
            timestamp=discord.utils.utcnow(),
        )
        emb.add_field(name="Culprit", value=f"{member.mention} (`{member.id}`)", inline=False)
        emb.add_field(name="Role Action", value=role_msg, inline=False)
        if stripped:
            emb.add_field(name="Stripped Roles", value=", ".join(stripped)[:1000], inline=False)
        emb.add_field(
            name="Recovered Items",
            value=", ".join(recovered)[:1000] if recovered else "None or already restored.",
            inline=False,
        )
        try:
            await guild.owner.send(embed=emb)
        except discord.Forbidden:
            LOGGER.debug("Could not send Anti-Nuke alert to guild owner %s", guild.id)


async def find_executor(guild: discord.Guild, action: discord.AuditLogAction, target_id: int | None = None):
    await asyncio.sleep(0.8)
    try:
        async for entry in guild.audit_logs(limit=6, action=action):
            if (discord.utils.utcnow() - entry.created_at).total_seconds() <= 15:
                if target_id is None or (entry.target and entry.target.id == target_id):
                    return entry.user
    except discord.Forbidden:
        LOGGER.debug("Could not read the audit log for guild %s", guild.id)
    return None


async def check_guard(
    guild: discord.Guild,
    executor_id: int,
    tracker: dict,
    window: int,
    limit: int,
    reason_5m: str,
    reason_wl: str,
):
    cfg = get_guard(guild.id)
    if not cfg.get("save_server") and not cfg.get("whitelist_active"):
        return
    if executor_id == guild.owner_id or (guild.me and executor_id == guild.me.id):
        return
    if executor_id in cfg.get("whitelist", []):
        return

    if cfg.get("whitelist_active"):
        await neutralize(guild, executor_id, reason_wl)
        return

    if cfg.get("save_server"):
        now = time.monotonic()
        q = tracker[(guild.id, executor_id)]
        q.append(now)
        while q and now - q[0] > window:
            q.popleft()
        if len(q) > limit:
            q.clear()
            await neutralize(guild, executor_id, reason_5m)


def make_bar(count: int, total: int, length: int = 12) -> str:
    pct = (count / total * 100) if total > 0 else 0
    filled = round(length * count / total) if total > 0 else 0
    return f"`{'█' * filled}{'░' * (length - filled)}` **{pct:.0f}%** ({count})"


def build_poll_embed(poll: dict) -> discord.Embed:
    options, votes, closed = poll["options"], poll["votes"], poll.get("closed", False)
    total = len(votes)
    counts = [sum(1 for c in votes.values() if c == i) for i in range(len(options))]
    top = max(counts) if counts else 0

    emb = BrandedEmbed(
        title=f"📊 {poll['question']}",
        color=BRAND_ACCENT if not closed else HELP_ACCENT,
        timestamp=discord.utils.utcnow(),
    )
    emb.description = _clip_embed_text(
        "\n\n".join(
            f"{BADGES[i]} **{opt}**"
            f"{' 👑' if closed and top > 0 and counts[i] == top else ''}\n"
            f"{make_bar(counts[i], total)}"
            for i, opt in enumerate(options)
        ),
        4096,
    )
    if closed:
        if top == 0:
            win = "No votes were cast."
        else:
            winners = [options[i] for i, c in enumerate(counts) if c == top]
            win = f"🏆 **Winner:** {', '.join(winners)} ({top} vote{'s' if top != 1 else ''})"
        emb.add_field(name="Final Result", value=win, inline=False)
    emb.set_footer(
        text=f"Hosted by {poll['author_name']} • Total Votes: {total} • {'Closed' if closed else 'Live • Click a button below to vote'}"
    )
    return emb


class PollButton(discord.ui.Button):
    def __init__(self, index: int, label: str, disabled: bool = False):
        super().__init__(
            label=label[:75],
            emoji=BADGES[index],
            style=discord.ButtonStyle.secondary,
            custom_id=f"poll:opt:{index}",
            row=index // 5,
            disabled=disabled,
        )
        self.index = index

    async def callback(self, interaction: discord.Interaction):
        if not interaction.message:
            return
        polls = load_json(POLL_FILE)
        poll = polls.get(str(interaction.message.id))
        if not poll:
            return await interaction.response.send_message("This poll is no longer active.", ephemeral=True)
        if poll.get("closed"):
            return await interaction.response.send_message("This poll has already been closed.", ephemeral=True)

        uid = str(interaction.user.id)
        votes = poll["votes"]
        if votes.get(uid) == self.index:
            del votes[uid]
            msg = f"Removed your vote for **{poll['options'][self.index]}**."
        else:
            votes[uid] = self.index
            msg = f"Voted for **{poll['options'][self.index]}**."
        save_json(POLL_FILE, polls)
        await interaction.response.edit_message(embed=build_poll_embed(poll), view=self.view)
        await interaction.followup.send(msg, ephemeral=True)


class ClosePollButton(discord.ui.Button):
    def __init__(self, row: int = 2, disabled: bool = False):
        super().__init__(
            label="Close Poll",
            emoji="🔒",
            style=discord.ButtonStyle.danger,
            custom_id="poll:close",
            row=min(4, max(0, row)),
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction):
        if not interaction.message or not isinstance(interaction.user, discord.Member):
            return
        polls = load_json(POLL_FILE)
        poll = polls.get(str(interaction.message.id))
        if not poll:
            return await interaction.response.send_message("Poll data not found.", ephemeral=True)
        if interaction.user.id != poll["author_id"] and not (
            isinstance(interaction.user, discord.Member) and is_admin(interaction.user)
        ):
            return await send_access_denial(interaction, "the poll creator or an administrator")
        poll["closed"] = True
        save_json(POLL_FILE, polls)
        await interaction.response.edit_message(
            embed=build_poll_embed(poll), view=PollView(poll["options"], closed=True)
        )


class PollView(discord.ui.View):
    def __init__(self, options: list[str], closed: bool = False):
        super().__init__(timeout=None)
        trimmed = options[:10]
        for i, opt in enumerate(trimmed):
            self.add_item(PollButton(i, opt, disabled=closed))
        close_row = min(4, (len(trimmed) - 1) // 5 + 1)
        self.add_item(ClosePollButton(row=close_row, disabled=closed))


class PollCreateModal(discord.ui.Modal, title="Create a Mayanagari Life RP Poll"):
    question = discord.ui.TextInput(
        label="Poll Question", placeholder="Ask your question here...", max_length=250
    )
    options_input = discord.ui.TextInput(
        label="Poll Options (One per line, 2 to 10 options)",
        style=discord.TextStyle.paragraph,
        placeholder="Option 1\nOption 2\nOption 3\nOption 4",
        max_length=800,
    )

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.channel or not isinstance(interaction.channel, discord.TextChannel):
            return
        options = [line.strip() for line in self.options_input.value.splitlines() if line.strip()][:10]
        if len(options) < 2:
            return await interaction.response.send_message(
                "Enter at least **2 options** (one per line).", ephemeral=True
            )

        poll_data = {
            "question": self.question.value.strip(),
            "options": options,
            "votes": {},
            "closed": False,
            "author_id": interaction.user.id,
            "author_name": interaction.user.display_name,
        }
        await interaction.response.send_message(f"Poll launched with **{len(options)}** options!", ephemeral=True)
        msg = await interaction.channel.send(embed=build_poll_embed(poll_data), view=PollView(options))
        polls = load_json(POLL_FILE)
        polls[str(msg.id)] = poll_data
        save_json(POLL_FILE, polls)


class VerifyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Verify", style=discord.ButtonStyle.success, emoji="✅", custom_id="vrf:btn")
    async def verify_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild, member = interaction.guild, interaction.user
        if not guild or not isinstance(member, discord.Member):
            return
        role_id = load_json(CFG_FILE).get(str(guild.id), {}).get("role_id")
        role = guild.get_role(int(role_id)) if role_id else None
        if not role:
            return await interaction.response.send_message("Verification role is not set.", ephemeral=True)
        if role in member.roles:
            return await interaction.response.send_message(f"You already have {role.mention}.", ephemeral=True)
        try:
            await member.add_roles(role, reason="User verified")
        except discord.Forbidden:
            return await interaction.response.send_message(
                "Missing Manage Roles permission or my bot role is below the verification role.", ephemeral=True
            )
        await interaction.response.send_message(f"Verified! You received {role.mention}.", ephemeral=True)


class DecisionView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def decide(self, interaction: discord.Interaction, accepted: bool):
        if not isinstance(interaction.user, discord.Member) or not is_admin(interaction.user):
            return await send_access_denial(interaction, "Administrator permission")
        status = "Accepted" if accepted else "Rejected"
        emb = interaction.message.embeds[0].copy() if interaction.message and interaction.message.embeds else BrandedEmbed()
        emb.color = BRAND_SUCCESS if accepted else BRAND_DANGER
        emb.set_footer(text=f"{BOT_BRAND} • {SERVER_BRAND} • Status: {status} by {interaction.user.display_name}")
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        await interaction.response.edit_message(embed=emb, view=self)
        if accepted:
            await interaction.followup.send(f"Complaint **Accepted** by {interaction.user.mention}.")
        else:
            await interaction.followup.send(
                f"Complaint **Rejected** by {interaction.user.mention}. Deleting channel in **5 seconds**..."
            )
            await asyncio.sleep(5)
            if isinstance(interaction.channel, discord.TextChannel):
                try:
                    await interaction.channel.delete(reason="Complaint rejected")
                except discord.Forbidden:
                    LOGGER.debug("Could not delete rejected complaint channel %s", interaction.channel.id)

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success, emoji="✅", custom_id="cmp:accept")
    async def accept_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.decide(interaction, True)

    @discord.ui.button(label="Reject", style=discord.ButtonStyle.danger, emoji="❌", custom_id="cmp:reject")
    async def reject_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.decide(interaction, False)


class ComplaintModal(discord.ui.Modal, title="Mayanagari Life RP Complaint"):
    your_name = discord.ui.TextInput(label="Your Name", placeholder="RP Name", max_length=100)
    violator_name = discord.ui.TextInput(label="Violator Name", placeholder="Enter Name", max_length=100)
    rule_violated = discord.ui.TextInput(label="Rule Violated", placeholder="e.g. DM, DB", max_length=100)
    description = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        placeholder="Explain what happened...",
        max_length=1000,
    )
    proof_link = discord.ui.TextInput(label="Proof (Link)", placeholder="Link here", max_length=300)

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return
        overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True
            ),
        }
        if guild.me:
            overwrites[guild.me] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, manage_channels=True
            )
        for role in guild.roles:
            if not role.is_default() and role.permissions.administrator:
                overwrites[role] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, read_message_history=True
                )
        slug = re.sub(r"[^a-z0-9-]", "-", interaction.user.name.lower()).strip("-") or "user"
        parent = interaction.channel.category if isinstance(interaction.channel, discord.TextChannel) else None
        try:
            channel = await guild.create_text_channel(
                name=f"complaint-{slug}-{interaction.user.id}"[:95],
                overwrites=overwrites,
                category=parent,
            )
        except discord.Forbidden:
            return await interaction.response.send_message(
                "Missing **Manage Channels** permission to create a complaint ticket.", ephemeral=True
            )

        emb = BrandedEmbed(
            title="New Player Complaint Submitted",
            color=BRAND_WARNING,
            timestamp=discord.utils.utcnow(),
        )
        emb.add_field(name="Submitted By", value=f"{interaction.user.mention} (`{interaction.user.id}`)", inline=False)
        emb.add_field(name="Your Name", value=self.your_name.value, inline=True)
        emb.add_field(name="Violator Name", value=self.violator_name.value, inline=True)
        emb.add_field(name="Rule Violated", value=self.rule_violated.value, inline=False)
        emb.add_field(name="Description", value=self.description.value, inline=False)
        emb.add_field(name="Proof (Link)", value=self.proof_link.value, inline=False)
        emb.set_footer(text="Status: Pending Review")
        await channel.send(content=interaction.user.mention, embed=emb, view=DecisionView())
        await interaction.response.send_message(f"Created {channel.mention}", ephemeral=True)


class PortalView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="File a Complaint", style=discord.ButtonStyle.danger, emoji="📁", custom_id="cmp:open")
    async def open_modal(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ComplaintModal())


@dataclass(frozen=True)
class HelpEntry:
    category: str
    summary: str
    usage: str
    owner_only: bool = False


HELP_CATEGORY_ORDER = (
    "Security & Anti-Nuke",
    "Welcome & Roles",
    "Utility & RP Tools",
    "Community & Polls",
    "Verification & Complaints",
)
HELP_CATEGORY_DESCRIPTIONS = {
    "Security & Anti-Nuke": "Owner-only protection controls and read-only safety audits.",
    "Welcome & Roles": "Welcome automation and server-wide role administration.",
    "Utility & RP Tools": "Server statistics and roleplay name tools.",
    "Community & Polls": "Interactive polls for your server.",
    "Verification & Complaints": "Member verification and private complaint intake.",
}

COMMAND_DOCS: dict[str, HelpEntry] = {
    "serverstats": HelpEntry(
        "Utility & RP Tools", "Create or remove the Members, Humans, Bots, and Online voice counters.",
        "/serverstats action:<Setup|Remove>",
    ),
    "rp-name": HelpEntry(
        "Utility & RP Tools", "Check or set a member nickname in FirstName_LastName format.",
        "/rp-name action:<Check|Set> member:@Member [name]",
    ),
    "setup-welcome": HelpEntry(
        "Welcome & Roles", "Configure welcome messages, images, and optional join DMs.",
        "/setup-welcome welcome_channel:#channel welcome_title:... welcome_message:...",
    ),
    "welcome-channel-remove": HelpEntry(
        "Welcome & Roles", "Disable welcome messages and remove this server's saved welcome settings.",
        "/welcome-channel-remove",
    ),
    "role-all": HelpEntry(
        "Welcome & Roles", "Add or remove a role from eligible human members.",
        "/role-all action:<Add|Remove> role:@Role",
    ),
    "panic": HelpEntry(
        "Security & Anti-Nuke", "Lock down server channels and restore their saved permissions later.",
        "/panic action:<On|Off>", True,
    ),
    "moderator-tag": HelpEntry(
        "Security & Anti-Nuke", "Manage protected moderators; non-whitelisted pings trigger a timeout.",
        "/moderator-tag action:<Add|Remove> member:@Member", True,
    ),
    "save-server": HelpEntry(
        "Security & Anti-Nuke", "Toggle channel and role recovery protection.", "/save-server", True,
    ),
    "whitelist": HelpEntry(
        "Security & Anti-Nuke", "Toggle strict whitelist enforcement for protected server changes.",
        "/whitelist", True,
    ),
    "whitelist-add": HelpEntry(
        "Security & Anti-Nuke", "Add a trusted member or bot to the Anti-Nuke whitelist.",
        "/whitelist-add member:@Member", True,
    ),
    "whitelist-remove": HelpEntry(
        "Security & Anti-Nuke", "Remove a member or bot from the Anti-Nuke whitelist.",
        "/whitelist-remove member:@Member", True,
    ),
    "invite-list": HelpEntry(
        "Security & Anti-Nuke", "View the current Anti-Nuke whitelist and server member count.",
        "/invite-list", True,
    ),
    "antinuke scan": HelpEntry(
        "Security & Anti-Nuke", "Run a read-only audit of role hierarchy, permissions, overrides, bots, and webhooks.",
        "/antinuke scan", True,
    ),
    "poll": HelpEntry(
        "Community & Polls", "Create an interactive poll with two to ten options.", "/poll",
    ),
    "help": HelpEntry(
        "Utility & RP Tools", "Browse command categories or show usage for one command.",
        "/help [command]",
    ),
    "setup-verify": HelpEntry(
        "Verification & Complaints", "Post a verification panel that assigns the selected role.",
        "/setup-verify role:@Role [welcome]",
    ),
    "setup-complaint": HelpEntry(
        "Verification & Complaints", "Post the private player complaint portal.", "/setup-complaint",
    ),
}


def visible_help_entries(interaction: discord.Interaction) -> dict[str, HelpEntry]:
    owner = bool(interaction.guild and interaction.user.id == interaction.guild.owner_id)
    return {name: entry for name, entry in COMMAND_DOCS.items() if owner or not entry.owner_only}


def help_categories(entries: dict[str, HelpEntry]) -> list[str]:
    available = {entry.category for entry in entries.values()}
    return [category for category in HELP_CATEGORY_ORDER if category in available]


def build_help_home_embed(
    bot_user: discord.ClientUser | None,
    entries: dict[str, HelpEntry],
) -> discord.Embed:
    name = BOT_BRAND
    categories = help_categories(entries)
    emb = BrandedEmbed(
        title=f"{name} • Command Guide",
        description=(
            "Manage Mayanagari Life RP with the Mayanagari RP Bot. Browse a category, then use "
            "`/help command:<name>` for a command's exact options."
        ),
        color=HELP_ACCENT,
        timestamp=discord.utils.utcnow(),
    )
    emb.add_field(name="Commands", value=f"`{len(entries)}` available to you", inline=True)
    emb.add_field(name="Categories", value=f"`{len(categories)}` sections", inline=True)
    emb.add_field(
        name="Access",
        value="Admin commands require **Administrator**. Security controls are shown to the **server owner** only.",
        inline=False,
    )
    if bot_user:
        emb.set_thumbnail(url=bot_user.display_avatar.url)
    emb.set_footer(text=f"{BOT_BRAND} • Private admin guide • Menu expires in 3 minutes")
    return emb


def build_help_category_embed(
    category: str,
    bot_user: discord.ClientUser | None,
    entries: dict[str, HelpEntry],
) -> discord.Embed:
    emb = BrandedEmbed(
        title=category,
        description=HELP_CATEGORY_DESCRIPTIONS[category],
        color=HELP_ACCENT,
        timestamp=discord.utils.utcnow(),
    )
    for command_name, entry in entries.items():
        if entry.category != category:
            continue
        access = "Server owner" if entry.owner_only else "Administrator"
        emb.add_field(
            name=f"/{command_name}",
            value=f"{entry.summary}\n**Usage:** `/{entry.usage.removeprefix('/')}`\n**Access:** {access}",
            inline=False,
        )
    if bot_user:
        emb.set_thumbnail(url=bot_user.display_avatar.url)
    emb.set_footer(text=f"{BOT_BRAND} • Use `/help command:<name>` for details")
    return emb


class HelpCategorySelect(discord.ui.Select):
    def __init__(self, categories: list[str]):
        options = [
            discord.SelectOption(
                label=category,
                value=category,
                description=HELP_CATEGORY_DESCRIPTIONS[category][:100],
            )
            for category in categories
        ]
        super().__init__(
            placeholder="Browse a category",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if not isinstance(view, HelpMenuView) or interaction.user.id != view.author_id:
            return await send_access_denial(interaction, "the administrator who opened this menu")
        if not await require_admin(interaction):
            return
        category = self.values[0]
        entries = visible_help_entries(interaction)
        if category not in help_categories(entries):
            return await send_access_denial(interaction, "the server owner")
        await interaction.response.edit_message(
            embed=build_help_category_embed(category, interaction.client.user, entries),
            view=view,
        )


class HelpHomeButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Overview", style=discord.ButtonStyle.primary, row=1)

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if not isinstance(view, HelpMenuView) or interaction.user.id != view.author_id:
            return await send_access_denial(interaction, "the administrator who opened this menu")
        if not await require_admin(interaction):
            return
        entries = visible_help_entries(interaction)
        await interaction.response.edit_message(
            embed=build_help_home_embed(interaction.client.user, entries),
            view=view,
        )


class HelpMenuView(discord.ui.View):
    def __init__(self, author_id: int, categories: list[str]):
        super().__init__(timeout=180)
        self.author_id = author_id
        self.message: discord.InteractionMessage | None = None
        if categories:
            self.add_item(HelpCategorySelect(categories))
        self.add_item(HelpHomeButton())

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                LOGGER.debug("Help menu expired after its interaction message was unavailable.")


class Bot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", help_command=None, description=f"{BOT_BRAND} for {SERVER_BRAND}", intents=intents)
        self.settings: Settings | None = None

    async def load_extensions(self) -> None:
        """Load each optional extension independently so one failure is isolated."""
        if not EXTENSIONS_DIR.is_dir():
            LOGGER.info("No extensions directory found; using built-in bot features.")
            return
        extension_files = sorted(
            path for path in EXTENSIONS_DIR.glob("*.py")
            if path.name != "__init__.py" and not path.name.startswith("_")
        )
        for path in extension_files:
            extension = f"extensions.{path.stem}"
            try:
                await self.load_extension(extension)
            except Exception:
                LOGGER.exception("Extension failed to load: %s", extension)
            else:
                LOGGER.info("Loaded extension: %s", extension)
        if not extension_files:
            LOGGER.info("No optional extensions found; using built-in bot features.")

    async def sync_commands(self) -> None:
        """Sync to one development guild when configured, otherwise globally."""
        settings = self.settings
        if settings is None:
            LOGGER.warning("Command sync skipped because runtime settings are unavailable.")
            return

        target_guild = (
            discord.Object(id=settings.dev_guild_id)
            if settings.dev_guild_id is not None
            else None
        )
        if target_guild is not None:
            self.tree.copy_global_to(guild=target_guild)

        for attempt in range(1, 4):
            try:
                synced = await self.tree.sync(guild=target_guild)
            except discord.HTTPException:
                if attempt == 3:
                    LOGGER.exception("Slash command sync failed after three attempts.")
                    return
                LOGGER.warning(
                    "Slash command sync attempt %d failed; retrying shortly.", attempt,
                    exc_info=True,
                )
                await asyncio.sleep(attempt)
            else:
                scope = f"development guild {target_guild.id}" if target_guild else "globally"
                LOGGER.info("Synced %d slash commands %s.", len(synced), scope)
                return

    async def setup_hook(self):
        await self.load_extensions()
        self.add_view(VerifyView())
        self.add_view(PortalView())
        self.add_view(DecisionView())
        for msg_id, poll in load_json(POLL_FILE).items():
            if not poll.get("closed") and isinstance(poll.get("options"), list):
                try:
                    self.add_view(PollView(poll["options"], closed=False), message_id=int(msg_id))
                except (TypeError, ValueError):
                    LOGGER.warning("Skipped invalid persisted poll ID: %s", msg_id)
        if not self.stats_refresh_loop.is_running():
            self.stats_refresh_loop.start()
        await self.sync_commands()

    async def on_error(self, event_method: str, *args, **kwargs):
        LOGGER.error("Unhandled exception in Discord event %s", event_method, exc_info=True)

    @tasks.loop(minutes=5, reconnect=True)
    async def stats_refresh_loop(self):
        for guild in self.guilds:
            try:
                await update_server_stats(guild, force=True)
            except discord.HTTPException:
                LOGGER.exception("Could not refresh server statistics for guild %s", guild.id)
            except Exception:
                LOGGER.exception("Unexpected server statistics error for guild %s", guild.id)

    @stats_refresh_loop.before_loop
    async def before_stats_loop(self):
        await self.wait_until_ready()

    async def on_ready(self):
        await self.change_presence(
            status=discord.Status.online, activity=discord.Game(name=f"/help • {SERVER_BRAND}")
        )
        LOGGER.info(
            "%s is online for %s (Discord user ID %s).",
            BOT_BRAND,
            SERVER_BRAND,
            self.user.id if self.user else "unknown",
        )
        for guild in self.guilds:
            try:
                await update_server_stats(guild, force=True)
            except discord.HTTPException:
                LOGGER.exception("Startup statistics refresh failed for guild %s", guild.id)
            except Exception:
                LOGGER.exception("Unexpected startup statistics error for guild %s", guild.id)

    async def on_member_join(self, member: discord.Member):
        guild = member.guild
        await update_server_stats(guild)

        cfg = load_json(WELCOME_FILE).get(str(guild.id))
        if not isinstance(cfg, dict) or not cfg.get("enabled"):
            return

        channel_id = cfg.get("channel_id")
        channel = guild.get_channel(int(channel_id)) if channel_id else None
        title = format_welcome_text(cfg.get("title") or f"Welcome to {SERVER_BRAND}!", member)
        desc = format_welcome_text(
            cfg.get("message") or f"Welcome {member.mention} to **{SERVER_BRAND}**! You are member **#{guild.member_count}**.",
            member,
        )

        emb = BrandedEmbed(
            title=title,
            description=desc,
            color=HELP_ACCENT,
            timestamp=discord.utils.utcnow(),
        )
        author_icon = cfg.get("author_icon")
        emb.set_author(name=member.display_name, icon_url=author_icon or member.display_avatar.url)

        thumb_url = cfg.get("thumbnail")
        emb.set_thumbnail(url=thumb_url or member.display_avatar.url)

        emb.set_footer(text=f"{BOT_BRAND} • {SERVER_BRAND} • Member #{guild.member_count}")

        if isinstance(channel, discord.TextChannel):
            try:
                await channel.send(content=member.mention, embed=emb)
            except (discord.Forbidden, discord.HTTPException):
                LOGGER.debug("Could not send welcome message in guild %s", guild.id, exc_info=True)

        dm_text = cfg.get("join_dm")
        dm_image = cfg.get("join_dm_image")
        if dm_text or dm_image:
            dm_emb = BrandedEmbed(
                title=f"Welcome to {SERVER_BRAND}",
                description=format_welcome_text(dm_text, member) if dm_text else None,
                color=HELP_ACCENT,
                timestamp=discord.utils.utcnow(),
            )
            if dm_image:
                dm_emb.set_image(url=dm_image)
            try:
                await member.send(embed=dm_emb)
            except (discord.Forbidden, discord.HTTPException):
                LOGGER.debug("Could not deliver welcome DM to member %s", member.id, exc_info=True)

    async def on_member_remove(self, member: discord.Member):
        await update_server_stats(member.guild)

    async def on_presence_update(self, before: discord.Member, after: discord.Member):
        if before.status != after.status:
            await update_server_stats(after.guild)

    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild or not isinstance(message.author, discord.Member):
            await self.process_commands(message)
            return

        guild = message.guild
        protected_ids = set(get_modtags(guild.id))
        if protected_ids and message.mentions:
            tagged_mods = [
                m for m in message.mentions
                if m.id in protected_ids and m.id != message.author.id
            ]
            if tagged_mods and not is_owner_or_whitelisted(guild, message.author.id):
                until = discord.utils.utcnow() + datetime.timedelta(minutes=10)
                try:
                    await message.delete()
                except (discord.Forbidden, discord.HTTPException):
                    LOGGER.debug("Could not remove protected-moderator ping in guild %s", guild.id, exc_info=True)
                try:
                    await message.author.timeout(until, reason="Tagged protected moderator")
                    await message.channel.send(
                        f"🔇 {message.author.mention} has been timed out for **10 minutes** for pinging a protected moderator.",
                        delete_after=10,
                    )
                except (discord.Forbidden, discord.HTTPException):
                    await message.channel.send(
                        f"⚠️ {message.author.mention}, do not tag protected moderators.",
                        delete_after=8,
                    )

        await self.process_commands(message)

    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        guild = channel.guild
        cfg = get_guard(guild.id)
        if not cfg.get("save_server") and not cfg.get("whitelist_active"):
            return
        executor = await find_executor(guild, discord.AuditLogAction.channel_delete, channel.id)
        if not executor:
            return
        ow = [
            (t.id, p.pair()[0].value, p.pair()[1].value, isinstance(t, discord.Role))
            for t, p in channel.overwrites.items()
        ]
        ctype = (
            "category"
            if isinstance(channel, discord.CategoryChannel)
            else ("voice" if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)) else "text")
        )
        record_action(
            guild.id,
            executor.id,
            {
                "kind": "chan_del",
                "name": channel.name,
                "type": ctype,
                "category_id": channel.category_id,
                "overwrites": ow,
                "topic": getattr(channel, "topic", None),
                "slowmode": getattr(channel, "slowmode_delay", 0),
                "nsfw": getattr(channel, "nsfw", False),
            },
        )
        await check_guard(
            guild,
            executor.id,
            del_hist,
            300,
            2,
            f"Deleted >2 channels/roles in 5m (#{channel.name})",
            f"Unwhitelisted deletion of #{channel.name}",
        )

    async def on_guild_role_delete(self, role: discord.Role):
        guild = role.guild
        cfg = get_guard(guild.id)
        if not cfg.get("save_server") and not cfg.get("whitelist_active"):
            return
        executor = await find_executor(guild, discord.AuditLogAction.role_delete, role.id)
        if not executor:
            return
        record_action(
            guild.id,
            executor.id,
            {
                "kind": "role_del",
                "id": role.id,
                "name": role.name,
                "permissions": role.permissions.value,
                "colour": role.colour.value,
                "hoist": role.hoist,
                "mentionable": role.mentionable,
                "position": role.position,
            },
        )
        await check_guard(
            guild,
            executor.id,
            del_hist,
            300,
            2,
            f"Deleted >2 channels/roles in 5m (@{role.name})",
            f"Unwhitelisted deletion of @{role.name}",
        )

    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if before.roles == after.roles:
            return
        guild = after.guild
        cfg = get_guard(guild.id)
        if not cfg.get("save_server") and not cfg.get("whitelist_active"):
            return
        executor = await find_executor(guild, discord.AuditLogAction.member_role_update, after.id)
        if not executor:
            return
        b_ids, a_ids = {r.id for r in before.roles}, {r.id for r in after.roles}
        added, removed = list(a_ids - b_ids), list(b_ids - a_ids)
        if added or removed:
            record_action(
                guild.id,
                executor.id,
                {"kind": "role_mod", "target_id": after.id, "added": added, "removed": removed},
            )
        await check_guard(
            guild,
            executor.id,
            role_hist,
            60,
            2,
            f"Modified >2 roles in 1m (target: {after})",
            f"Unwhitelisted role change on {after}",
        )


bot = Bot()


async def send_access_denial(interaction: discord.Interaction, required: str) -> None:
    description = (
        "This command can only be used inside a server."
        if interaction.guild is None
        else f"Required access: **{required}**."
    )
    embed = BrandedEmbed(
        title="Permission required",
        description=description,
        color=BRAND_WARNING,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text=BOT_BRAND)
    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
    except discord.HTTPException:
        LOGGER.info("Could not send a private permission denial.")


async def require_admin(interaction: discord.Interaction) -> bool:
    member = interaction.user
    if interaction.guild and isinstance(member, discord.Member) and is_admin(member):
        return True
    await send_access_denial(interaction, "Administrator permission")
    return False


async def require_owner(interaction: discord.Interaction) -> bool:
    if is_owner(interaction):
        return True
    await send_access_denial(interaction, "the server owner")
    return False


def build_status_embed(
    title: str,
    description: str,
    *,
    color: discord.Color = HELP_ACCENT,
) -> discord.Embed:
    embed = BrandedEmbed(
        title=title,
        description=description,
        color=color,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text=BOT_BRAND)
    return embed


class RoleAllConfirmView(discord.ui.View):
    def __init__(self, author_id: int, guild_id: int, role_id: int, action: str):
        super().__init__(timeout=90)
        self.author_id = author_id
        self.guild_id = guild_id
        self.role_id = role_id
        self.action = action

    @discord.ui.button(label="Confirm role change", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await send_access_denial(interaction, "the administrator who started this action")
        if not await require_admin(interaction):
            return
        guild = interaction.guild
        role = guild.get_role(self.role_id) if guild and guild.id == self.guild_id else None
        if not guild or not role or role.is_default() or not role.is_assignable():
            return await interaction.response.edit_message(
                embed=build_status_embed(
                    "Role change stopped",
                    "The selected role is unavailable or is above the bot's highest role.",
                    color=BRAND_WARNING,
                ),
                view=None,
            )

        await interaction.response.defer(ephemeral=True, thinking=True)
        adding = self.action == "add"
        updated = 0
        skipped = 0
        for index, member in enumerate(guild.members):
            if member.bot:
                continue
            has_role = role in member.roles
            if (adding and has_role) or (not adding and not has_role):
                skipped += 1
                continue
            try:
                if adding:
                    await member.add_roles(role, reason=f"Confirmed /role-all by {interaction.user}")
                else:
                    await member.remove_roles(role, reason=f"Confirmed /role-all by {interaction.user}")
                updated += 1
                await asyncio.sleep(0.25)
            except (discord.Forbidden, discord.HTTPException):
                skipped += 1
            if index and index % 100 == 0:
                await asyncio.sleep(0)

        verb = "Added" if adding else "Removed"
        result = build_status_embed(
            "Role update complete",
            f"{verb} {role.mention} for **{updated:,}** member(s). Skipped: **{skipped:,}**.",
            color=BRAND_SUCCESS if skipped == 0 else BRAND_WARNING,
        )
        await interaction.edit_original_response(embed=result, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await send_access_denial(interaction, "the administrator who started this action")
        await interaction.response.edit_message(
            embed=build_status_embed("Role update cancelled", "No member roles were changed."),
            view=None,
        )


class WelcomeConfigConfirmView(discord.ui.View):
    def __init__(self, author_id: int, guild_id: int, config: dict):
        super().__init__(timeout=120)
        self.author_id = author_id
        self.guild_id = guild_id
        self.config = config

    @discord.ui.button(label="Save welcome settings", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await send_access_denial(interaction, "the administrator who started this setup")
        if not await require_admin(interaction):
            return
        if not interaction.guild or interaction.guild.id != self.guild_id:
            return await send_access_denial(interaction, "the original server administrator")
        channel = interaction.guild.get_channel(int(self.config["channel_id"]))
        if not isinstance(channel, discord.TextChannel):
            return await interaction.response.edit_message(
                embed=build_status_embed("Welcome setup stopped", "The selected channel is no longer available.", color=BRAND_WARNING),
                view=None,
            )
        data = load_json(WELCOME_FILE)
        data[str(self.guild_id)] = self.config
        save_json(WELCOME_FILE, data)
        embed = build_status_embed(
            "Welcome system configured",
            f"**Channel:** {channel.mention}\n"
            f"**Title:** {self.config['title']}\n"
            f"**Thumbnail:** {'Uploaded' if self.config['thumbnail'] else 'Default avatar'}\n"
            f"**Author icon:** {'Uploaded' if self.config['author_icon'] else 'Default avatar'}\n"
            f"**Join DM:** {'Enabled' if (self.config['join_dm'] or self.config['join_dm_image']) else 'Disabled'}",
            color=BRAND_SUCCESS,
        )
        await interaction.response.edit_message(embed=embed, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await send_access_denial(interaction, "the administrator who started this setup")
        await interaction.response.edit_message(
            embed=build_status_embed("Welcome setup cancelled", "Saved welcome settings were not changed."),
            view=None,
        )


class WelcomeRemoveConfirmView(discord.ui.View):
    def __init__(self, author_id: int, guild_id: int):
        super().__init__(timeout=90)
        self.author_id = author_id
        self.guild_id = guild_id

    @discord.ui.button(label="Remove welcome setup", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await send_access_denial(interaction, "the administrator who started this action")
        if not await require_admin(interaction):
            return
        if not interaction.guild or interaction.guild.id != self.guild_id:
            return await send_access_denial(interaction, "the original server administrator")
        data = load_json(WELCOME_FILE)
        if str(self.guild_id) not in data:
            return await interaction.response.edit_message(
                embed=build_status_embed("No welcome setup found", "There were no saved settings to remove.", color=BRAND_WARNING),
                view=None,
            )
        del data[str(self.guild_id)]
        save_json(WELCOME_FILE, data)
        await interaction.response.edit_message(
            embed=build_status_embed("Welcome system removed", "Welcome messages and saved settings are now disabled.", color=BRAND_SUCCESS),
            view=None,
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await send_access_denial(interaction, "the administrator who started this action")
        await interaction.response.edit_message(
            embed=build_status_embed("Removal cancelled", "Welcome settings were left unchanged."),
            view=None,
        )


class PanelSetupConfirmView(discord.ui.View):
    def __init__(
        self,
        author_id: int,
        guild_id: int,
        channel: discord.abc.Messageable,
        *,
        role_id: int | None = None,
        welcome: str | None = None,
    ):
        super().__init__(timeout=120)
        self.author_id = author_id
        self.guild_id = guild_id
        self.channel = channel
        self.role_id = role_id
        self.welcome = welcome

    @discord.ui.button(label="Post panel", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await send_access_denial(interaction, "the administrator who started this setup")
        if not await require_admin(interaction):
            return
        guild = interaction.guild
        if not guild or guild.id != self.guild_id:
            return await send_access_denial(interaction, "the original server administrator")
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            if self.role_id is not None:
                role = guild.get_role(self.role_id)
                if not role or not role.is_assignable():
                    return await interaction.edit_original_response(
                        embed=build_status_embed(
                            "Verification setup stopped",
                            "The selected role is unavailable or is above the bot's highest role.",
                            color=BRAND_WARNING,
                        ),
                        view=None,
                    )
                data = load_json(CFG_FILE)
                data[str(guild.id)] = {"role_id": role.id}
                title = self.welcome or f"Welcome to {SERVER_BRAND}!"
                panel = BrandedEmbed(
                    title=f"✅ {title}",
                    description=f"Click below to verify and receive {role.mention}.",
                    color=HELP_ACCENT,
                    timestamp=discord.utils.utcnow(),
                )
                panel.set_footer(text=f"{BOT_BRAND} • Verification")
                await self.channel.send(embed=panel, view=VerifyView())
                save_json(CFG_FILE, data)
                result = build_status_embed("Verification panel posted", f"Panel posted and saved for {role.mention}.", color=BRAND_SUCCESS)
            else:
                panel = BrandedEmbed(
                    title="⚖️ Player Complaint & Reporting Portal",
                    description=(
                        "Use the button below to submit a private player complaint.\n\n"
                        "Include clear details and a proof link. False reports may lead to administrative action."
                    ),
                    color=HELP_ACCENT,
                    timestamp=discord.utils.utcnow(),
                )
                panel.set_footer(text=f"{BOT_BRAND} • Complaint System")
                await self.channel.send(embed=panel, view=PortalView())
                result = build_status_embed("Complaint portal posted", "The private complaint panel is ready.", color=BRAND_SUCCESS)
        except (discord.Forbidden, discord.HTTPException):
            LOGGER.exception("Could not post a setup panel in guild %s", guild.id)
            result = build_status_embed(
                "Panel could not be posted",
                "Check the bot's channel permissions and try again.",
                color=BRAND_WARNING,
            )
        await interaction.edit_original_response(embed=result, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await send_access_denial(interaction, "the administrator who started this setup")
        await interaction.response.edit_message(
            embed=build_status_embed("Setup cancelled", "No panel was posted and no settings were changed."),
            view=None,
        )


class PanicConfirmView(discord.ui.View):
    def __init__(self, author_id: int, guild_id: int, action: str):
        super().__init__(timeout=120)
        self.author_id = author_id
        self.guild_id = guild_id
        self.action = action
        self.message: discord.InteractionMessage | None = None

    @discord.ui.button(label="Confirm panic change", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await send_access_denial(interaction, "the server owner who started this action")
        if not await require_owner(interaction):
            return
        guild = interaction.guild
        if not guild or guild.id != self.guild_id:
            return await send_access_denial(interaction, "the original server owner")

        await interaction.response.edit_message(
            embed=build_status_embed(
                "Panic update in progress",
                "Applying the requested channel permission change. This may take a moment.",
                color=BRAND_WARNING,
            ),
            view=None,
        )
        try:
            result = await execute_panic_action(guild, interaction.user, self.action)
        except Exception:
            LOGGER.exception("Panic mode update failed for guild %s", guild.id)
            result = build_status_embed(
                "Panic update could not finish",
                "The bot could not complete the permission update. Check its role hierarchy and channel permissions, then review the current lockdown state.",
                color=BRAND_WARNING,
            )
        await interaction.followup.send(embed=result, ephemeral=True)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await send_access_denial(interaction, "the server owner who started this action")
        if not await require_owner(interaction):
            return
        await interaction.response.edit_message(
            embed=build_status_embed("Panic action cancelled", "No channel permissions were changed."),
            view=None,
        )
        self.stop()

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(
                    embed=build_status_embed("Panic action expired", "No channel permissions were changed."),
                    view=self,
                )
            except discord.HTTPException:
                LOGGER.debug("Could not update the expired panic confirmation message.")


async def execute_panic_action(
    guild: discord.Guild,
    actor: discord.abc.User,
    action: str,
) -> discord.Embed:
    guild_key = str(guild.id)
    panic_data = load_json(PANIC_FILE)
    default_role = guild.default_role

    if action == "on":
        if panic_data.get(guild_key, {}).get("active"):
            return build_status_embed("Panic mode is already on", "The existing lockdown is still active.", color=BRAND_WARNING)

        channels = [
            channel for channel in guild.channels
            if not isinstance(channel, discord.CategoryChannel)
        ]
        saved_channels: dict[str, dict] = {}
        for channel in channels:
            overwrite = channel.overwrites_for(default_role)
            saved_channels[str(channel.id)] = {
                "send_messages": overwrite.send_messages,
                "connect": overwrite.connect,
                "add_reactions": overwrite.add_reactions,
                "create_public_threads": overwrite.create_public_threads,
            }

        # Persist the recovery snapshot before the first remote permission change.
        panic_data[guild_key] = {"active": True, "channels": saved_channels}
        save_json(PANIC_FILE, panic_data)
        locked_count = 0
        failed_count = 0
        for channel in channels:
            overwrite = channel.overwrites_for(default_role)
            overwrite.send_messages = False
            overwrite.add_reactions = False
            overwrite.create_public_threads = False
            if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                overwrite.connect = False
            try:
                await channel.set_permissions(
                    default_role,
                    overwrite=overwrite,
                    reason=f"Panic ON by {actor}",
                )
                locked_count += 1
                await asyncio.sleep(0.2)
            except (discord.Forbidden, discord.HTTPException):
                failed_count += 1

        details = f"Locked **{locked_count}** channel(s). Run `/panic action:Off` to restore saved permission values."
        if failed_count:
            details += f"\nCould not update **{failed_count}** channel(s); review bot permissions and check those channels manually."
        return build_status_embed(
            "Panic mode is on",
            details,
            color=BRAND_WARNING if failed_count else BRAND_DANGER,
        )

    entry = panic_data.get(guild_key)
    if not isinstance(entry, dict) or not entry.get("active"):
        return build_status_embed("Panic mode is already off", "No saved lockdown is active.", color=BRAND_WARNING)

    saved_channels = entry.get("channels", {})
    if not isinstance(saved_channels, dict):
        saved_channels = {}
    remaining: dict[str, dict] = {}
    restored_count = 0
    failed_count = 0
    for channel_id, permissions in saved_channels.items():
        try:
            channel = guild.get_channel(int(channel_id))
        except (TypeError, ValueError):
            continue
        if not channel or isinstance(channel, discord.CategoryChannel) or not isinstance(permissions, dict):
            continue
        overwrite = channel.overwrites_for(default_role)
        overwrite.send_messages = permissions.get("send_messages")
        overwrite.connect = permissions.get("connect")
        overwrite.add_reactions = permissions.get("add_reactions")
        overwrite.create_public_threads = permissions.get("create_public_threads")
        try:
            await channel.set_permissions(
                default_role,
                overwrite=overwrite,
                reason=f"Panic OFF by {actor}",
            )
            restored_count += 1
            await asyncio.sleep(0.2)
        except (discord.Forbidden, discord.HTTPException):
            failed_count += 1
            remaining[channel_id] = permissions

    still_active = bool(remaining)
    panic_data[guild_key] = {"active": still_active, "channels": remaining}
    save_json(PANIC_FILE, panic_data)
    details = f"Restored permissions on **{restored_count}** channel(s)."
    if failed_count:
        details += (
            f"\nRestoration failed on **{failed_count}** channel(s); the lockdown remains active for those channels. "
            "Fix the bot permissions and run `/panic action:Off` again to retry."
        )
    return build_status_embed(
        "Panic mode remains active" if still_active else "Panic mode is off",
        details,
        color=BRAND_WARNING if failed_count else BRAND_SUCCESS,
    )


@bot.tree.command(name="serverstats", description="Manage auto-updating server statistics channels")
@app_commands.describe(action="Setup or remove server statistics voice channels")
@app_commands.choices(
    action=[
        app_commands.Choice(name="Setup", value="setup"),
        app_commands.Choice(name="Remove", value="remove"),
    ]
)
@app_commands.default_permissions(administrator=True)
async def serverstats_cmd(interaction: discord.Interaction, action: app_commands.Choice[str]):
    if not await require_admin(interaction):
        return

    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    gid = str(guild.id)
    all_stats = load_json(STATS_FILE)

    if action.value == "remove":
        old = all_stats.pop(gid, None)
        save_json(STATS_FILE, all_stats)
        if not old:
            return await interaction.followup.send("Server statistics channels are not set up.", ephemeral=True)
        for key in ("members_id", "humans_id", "bots_id", "online_id", "category_id"):
            cid = old.get(key)
            if cid:
                ch = guild.get_channel(int(cid))
                if ch:
                    try:
                        await ch.delete(reason="Removed /serverstats")
                    except (discord.Forbidden, discord.HTTPException):
                        LOGGER.debug("Could not delete server statistics channel %s", ch.id, exc_info=True)
        return await interaction.followup.send("🗑️ Removed server statistics channels.", ephemeral=True)

    old = all_stats.get(gid)
    if isinstance(old, dict):
        for key in ("members_id", "humans_id", "bots_id", "online_id", "category_id"):
            cid = old.get(key)
            if cid:
                ch = guild.get_channel(int(cid))
                if ch:
                    try:
                        await ch.delete(reason="Recreating /serverstats")
                    except (discord.Forbidden, discord.HTTPException):
                        LOGGER.debug("Could not delete previous server statistics channel %s", ch.id, exc_info=True)

    total, humans, bots, online = compute_guild_counts(guild)
    overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {
        guild.default_role: discord.PermissionOverwrite(connect=False, view_channel=True),
    }
    if guild.me:
        overwrites[guild.me] = discord.PermissionOverwrite(
            view_channel=True, manage_channels=True, connect=True
        )

    try:
        category = await guild.create_category(
            name="📊 MAYANAGARI LIFE RP",
            overwrites=overwrites,
            reason="Setup /serverstats",
        )
        ch_members = await guild.create_voice_channel(
            name=f"Members: {total:,}", category=category, overwrites=overwrites
        )
        ch_humans = await guild.create_voice_channel(
            name=f"Humans: {humans:,}", category=category, overwrites=overwrites
        )
        ch_bots = await guild.create_voice_channel(
            name=f"Bots: {bots:,}", category=category, overwrites=overwrites
        )
        ch_online = await guild.create_voice_channel(
            name=f"Online: {online:,}", category=category, overwrites=overwrites
        )
    except discord.Forbidden:
        return await interaction.followup.send(
            "Missing **Manage Channels** permission to create server stats channels.", ephemeral=True
        )

    all_stats[gid] = {
        "enabled": True,
        "category_id": category.id,
        "members_id": ch_members.id,
        "humans_id": ch_humans.id,
        "bots_id": ch_bots.id,
        "online_id": ch_online.id,
    }
    save_json(STATS_FILE, all_stats)
    stats_last_update[guild.id] = time.monotonic()

    emb = BrandedEmbed(
        title="📊 Server Statistics Created",
        description=(
            f"• **Members:** `{total:,}`\n"
            f"• **Humans:** `{humans:,}`\n"
            f"• **Bots:** `{bots:,}`\n"
            f"• **Online:** `{online:,}`\n\n"
            "These channels update automatically."
        ),
        color=HELP_ACCENT,
    )
    await interaction.followup.send(embed=emb, ephemeral=True)


@bot.tree.command(name="rp-name", description="Check or set a member's FirstName_LastName RP character name")
@app_commands.describe(
    action="Check a member's current RP name or set a new valid RP name",
    member="Target server member",
    name="New RP name in FirstName_LastName format (required when action is Set)",
)
@app_commands.choices(
    action=[
        app_commands.Choice(name="Check", value="check"),
        app_commands.Choice(name="Set", value="set"),
    ]
)
@app_commands.default_permissions(administrator=True)
async def rp_name_cmd(
    interaction: discord.Interaction,
    action: app_commands.Choice[str],
    member: discord.Member,
    name: str | None = None,
):
    if not await require_admin(interaction):
        return

    if action.value == "check":
        current = member.display_name
        valid, msg = validate_rp_name(current)
        emb = BrandedEmbed(
            title="🪪 RP Name Check",
            description=(
                f"**Member:** {member.mention}\n"
                f"**Current Name:** `{current}`\n"
                f"**Status:** {'✅ Valid' if valid else '❌ Invalid'}\n"
                f"**Details:** {msg}"
            ),
            color=BRAND_SUCCESS if valid else BRAND_DANGER,
            timestamp=discord.utils.utcnow(),
        )
        return await interaction.response.send_message(embed=emb, ephemeral=True)

    if not name:
        return await interaction.response.send_message(
            "Provide the `name` option in `FirstName_LastName` format when using `action:Set`.", ephemeral=True
        )

    cleaned = name.strip()
    valid, msg = validate_rp_name(cleaned)
    if not valid:
        return await interaction.response.send_message(f"❌ {msg}", ephemeral=True)

    try:
        await member.edit(nick=cleaned, reason=f"RP name set by {interaction.user}")
    except discord.Forbidden:
        return await interaction.response.send_message(
            "Cannot change that member's nickname (check role hierarchy or Manage Nicknames permission).",
            ephemeral=True,
        )

    await interaction.response.send_message(
        f"✅ Updated {member.mention}'s RP nickname to **`{cleaned}`**.", ephemeral=True
    )


@bot.tree.command(name="setup-welcome", description="Configure Mayanagari Life RP welcome cards, messages, and join DMs")
@app_commands.describe(
    welcome_channel="Channel where welcome messages will be sent",
    welcome_title="Embed title (supports {user}, {username}, {server}, {member_count})",
    welcome_message="Welcome message text (supports {user}, {username}, {server}, {member_count})",
    welcome_thumbnail="Select thumbnail image file from your device",
    welcome_author_icon="Select author icon image file from your device",
    join_dm="Optional DM message sent to new members",
    join_dm_image="Select image file for the Join DM",
)
@app_commands.default_permissions(administrator=True)
async def setup_welcome_cmd(
    interaction: discord.Interaction,
    welcome_channel: discord.TextChannel,
    welcome_title: str,
    welcome_message: str,
    welcome_thumbnail: discord.Attachment | None = None,
    welcome_author_icon: discord.Attachment | None = None,
    join_dm: str | None = None,
    join_dm_image: discord.Attachment | None = None,
):
    if not await require_admin(interaction):
        return

    if not welcome_title.strip():
        return await interaction.response.send_message(
            embed=build_status_embed("Invalid welcome title", "Enter a non-empty title."),
            ephemeral=True,
        )
    if len(welcome_title) > 256:
        return await interaction.response.send_message(
            embed=build_status_embed("Invalid welcome title", "The title must be 256 characters or fewer."),
            ephemeral=True,
        )
    if len(welcome_message) > 3500 or (join_dm and len(join_dm) > 3500):
        return await interaction.response.send_message(
            embed=build_status_embed(
                "Welcome text is too long",
                "Welcome messages and join DMs must each be 3,500 characters or fewer.",
            ),
            ephemeral=True,
        )
    for att in (welcome_thumbnail, welcome_author_icon, join_dm_image):
        if att and att.content_type and not att.content_type.startswith("image/"):
            return await interaction.response.send_message(
                embed=build_status_embed(
                    "Invalid image upload",
                    f"`{discord.utils.escape_markdown(att.filename)}` is not an image file.",
                    color=BRAND_WARNING,
                ),
                ephemeral=True,
            )

    config = {
        "enabled": True,
        "channel_id": welcome_channel.id,
        "title": welcome_title,
        "message": welcome_message,
        "thumbnail": welcome_thumbnail.url if welcome_thumbnail else None,
        "author_icon": welcome_author_icon.url if welcome_author_icon else None,
        "join_dm": join_dm,
        "join_dm_image": join_dm_image.url if join_dm_image else None,
    }

    embed = build_status_embed(
        "Review welcome settings",
        description=(
            f"**Channel:** {welcome_channel.mention}\n"
            f"**Title:** {welcome_title}\n"
            f"**Thumbnail:** {'Uploaded' if welcome_thumbnail else 'Default Avatar'}\n"
            f"**Author Icon:** {'Uploaded' if welcome_author_icon else 'Default Avatar'}\n"
            f"**Join DM:** {'Enabled' if (join_dm or join_dm_image) else 'Disabled'}\n\n"
            "Confirm to save these settings."
        ),
        color=HELP_ACCENT,
    )
    view = WelcomeConfigConfirmView(interaction.user.id, interaction.guild.id, config)
    await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


@bot.tree.command(name="welcome-channel-remove", description="Remove the configured welcome channel and disable welcome messages")
@app_commands.default_permissions(administrator=True)
async def welcome_channel_remove_cmd(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return

    data = load_json(WELCOME_FILE)
    gid = str(interaction.guild.id)
    if gid not in data:
        return await interaction.response.send_message(
            embed=build_status_embed("No welcome setup found", "There are no saved welcome settings to remove.", color=BRAND_WARNING),
            ephemeral=True,
        )
    embed = build_status_embed(
        "Remove welcome settings?",
        "This disables welcome messages and deletes the saved configuration. Confirm to continue.",
        color=BRAND_WARNING,
    )
    await interaction.response.send_message(
        embed=embed,
        view=WelcomeRemoveConfirmView(interaction.user.id, interaction.guild.id),
        ephemeral=True,
    )


@bot.tree.command(name="invite-list", description="Show how many members are in the whitelist and list them")
@app_commands.default_permissions(administrator=True)
async def invite_list_cmd(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return

    cfg = get_guard(interaction.guild.id)
    wl: list[int] = cfg.get("whitelist", [])
    total_members = interaction.guild.member_count or len(interaction.guild.members)

    lines = []
    for idx, uid in enumerate(wl, start=1):
        member = interaction.guild.get_member(uid)
        label = f"{member.mention} (`{uid}`)" if member else f"<@{uid}> (`{uid}`)"
        lines.append(f"**{idx}.** {label}")

    emb = BrandedEmbed(
        title="📋 Whitelisted Members List",
        description="\n".join(lines) if lines else "No members are currently whitelisted.",
        color=HELP_ACCENT,
        timestamp=discord.utils.utcnow(),
    )
    emb.add_field(name="Whitelisted Count", value=f"**{len(wl)}** member(s)", inline=True)
    emb.add_field(name="Total Server Members", value=f"**{total_members}** member(s)", inline=True)
    await interaction.response.send_message(embed=emb, ephemeral=True)


@bot.tree.command(name="role-all", description="Add or remove a selected role for all members in the server")
@app_commands.describe(action="Choose whether to add or remove the role", role="Role to apply or remove")
@app_commands.choices(
    action=[
        app_commands.Choice(name="Add", value="add"),
        app_commands.Choice(name="Remove", value="remove"),
    ]
)
@app_commands.default_permissions(administrator=True)
async def role_all_cmd(interaction: discord.Interaction, action: app_commands.Choice[str], role: discord.Role):
    if not await require_admin(interaction):
        return

    if role.is_default() or not role.is_assignable():
        return await interaction.response.send_message(
            embed=build_status_embed(
                "Role cannot be changed",
                "Check the bot's Manage Roles permission and role hierarchy.",
                color=BRAND_WARNING,
            ),
            ephemeral=True,
        )
    action_label = "add" if action.value == "add" else "remove"
    preview = build_status_embed(
        "Confirm server-wide role update",
        f"You are about to **{action_label}** {role.mention} for eligible human members. "
        f"The current cache contains **{len(interaction.guild.members):,}** members. "
        "Review the selection, then confirm or cancel.",
        color=BRAND_WARNING,
    )
    await interaction.response.send_message(
        embed=preview,
        view=RoleAllConfirmView(interaction.user.id, interaction.guild.id, role.id, action.value),
        ephemeral=True,
    )


@bot.tree.command(name="panic", description="Emergency switch: panic on locks every channel, panic off restores permissions")
@app_commands.describe(action="Turn emergency server lockdown on or off")
@app_commands.choices(
    action=[
        app_commands.Choice(name="On", value="on"),
        app_commands.Choice(name="Off", value="off"),
    ]
)
@app_commands.default_permissions(administrator=True)
async def panic_cmd(interaction: discord.Interaction, action: app_commands.Choice[str]):
    if not await require_owner(interaction):
        return
    guild = interaction.guild
    if guild is None:
        return await send_access_denial(interaction, "the server owner")
    description = (
        "Temporarily deny @everyone message, reaction, and public-thread access across the server. "
        "The existing permission values will be saved for restoration."
        if action.value == "on"
        else "Restore the saved @everyone channel permission values from the active lockdown."
    )
    preview = build_status_embed(
        f"Confirm panic mode {action.value.upper()}",
        f"{description}\n\nThis will update server channel permissions. Confirm to continue, or cancel.",
        color=BRAND_WARNING,
    )
    view = PanicConfirmView(interaction.user.id, guild.id, action.value)
    await interaction.response.send_message(embed=preview, view=view, ephemeral=True)
    try:
        view.message = await interaction.original_response()
    except discord.HTTPException:
        LOGGER.debug("Could not retain the panic confirmation message for timeout cleanup.")


@bot.tree.command(name="moderator-tag", description="Add or remove a protected moderator (10m timeout if pinged by regular players)")
@app_commands.describe(action="Add or remove member from moderator tag protection", member="Moderator member")
@app_commands.choices(
    action=[
        app_commands.Choice(name="Add", value="add"),
        app_commands.Choice(name="Remove", value="remove"),
    ]
)
@app_commands.default_permissions(administrator=True)
async def moderator_tag_cmd(
    interaction: discord.Interaction,
    action: app_commands.Choice[str],
    member: discord.Member,
):
    if not await require_owner(interaction):
        return

    tags = get_modtags(interaction.guild.id)
    if action.value == "add":
        if member.id in tags:
            return await interaction.response.send_message(
                f"{member.mention} is already in the moderator tag list.", ephemeral=True
            )
        tags.append(member.id)
        set_modtags(interaction.guild.id, tags)
        await interaction.response.send_message(
            f"🛡️ Added {member.mention} to **Moderator Tag Protection**. Non-whitelisted players who ping them will receive a **10-minute timeout**.",
            ephemeral=True,
        )
    else:
        if member.id not in tags:
            return await interaction.response.send_message(
                f"{member.mention} is not in the moderator tag list.", ephemeral=True
            )
        tags.remove(member.id)
        set_modtags(interaction.guild.id, tags)
        await interaction.response.send_message(
            f"❌ Removed {member.mention} from **Moderator Tag Protection**.",
            ephemeral=True,
        )


@bot.tree.command(name="save-server", description="Toggle Anti-Nuke protection & auto-recovery")
@app_commands.default_permissions(administrator=True)
async def save_server_cmd(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return
    cfg = get_guard(interaction.guild.id)
    cfg["save_server"] = not cfg.get("save_server", False)
    set_guard(interaction.guild.id, cfg)
    active = cfg["save_server"]
    emb = BrandedEmbed(
        title="🛡️ Anti-Nuke Server Shield",
        description=(
            f"**Status:** {'🟢 ENABLED' if active else '🔴 DISABLED'}\n\n"
            "Triggers if a non-whitelisted member/bot deletes **>2** channels/roles in **5m** "
            "or changes **>2** roles in **1m**: strips roles, recovers deleted channels/roles & reverts role changes, and DMs the owner."
        ),
        color=BRAND_SUCCESS if active else BRAND_DANGER,
        timestamp=discord.utils.utcnow(),
    )
    await interaction.response.send_message(embed=emb, ephemeral=True)


@bot.tree.command(name="whitelist", description="Toggle strict Whitelist protection for channel & role actions")
@app_commands.default_permissions(administrator=True)
async def whitelist_cmd(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return
    cfg = get_guard(interaction.guild.id)
    cfg["whitelist_active"] = not cfg.get("whitelist_active", False)
    set_guard(interaction.guild.id, cfg)
    active = cfg["whitelist_active"]
    wl = cfg.get("whitelist", [])
    emb = BrandedEmbed(
        title="🔐 Strict Whitelist Protection",
        description=(
            f"**Status:** {'🟢 ACTIVE' if active else '🔴 INACTIVE'}\n\n"
            "Only whitelisted members (and Server Owner) can delete channels/roles or modify roles without role strip & recovery.\n"
            f"**Whitelisted ({len(wl)}):** {', '.join(f'<@{u}>' for u in wl) if wl else 'None'}"
        ),
        color=BRAND_SUCCESS if active else BRAND_DANGER,
        timestamp=discord.utils.utcnow(),
    )
    await interaction.response.send_message(embed=emb, ephemeral=True)


@bot.tree.command(name="whitelist-add", description="Add a member or bot to the Anti-Nuke whitelist")
@app_commands.describe(member="Trusted member or bot to whitelist")
@app_commands.default_permissions(administrator=True)
async def whitelist_add_cmd(interaction: discord.Interaction, member: discord.Member):
    if not await require_owner(interaction):
        return
    cfg = get_guard(interaction.guild.id)
    wl = cfg.setdefault("whitelist", [])
    if member.id in wl:
        return await interaction.response.send_message(f"{member.mention} is already whitelisted.", ephemeral=True)
    wl.append(member.id)
    set_guard(interaction.guild.id, cfg)
    await interaction.response.send_message(f"✅ Added {member.mention} to the whitelist.", ephemeral=True)


@bot.tree.command(name="whitelist-remove", description="Remove a member or bot from the Anti-Nuke whitelist")
@app_commands.describe(member="Member or bot to remove from whitelist")
@app_commands.default_permissions(administrator=True)
async def whitelist_remove_cmd(interaction: discord.Interaction, member: discord.Member):
    if not await require_owner(interaction):
        return
    cfg = get_guard(interaction.guild.id)
    wl = cfg.setdefault("whitelist", [])
    if member.id not in wl:
        return await interaction.response.send_message(f"{member.mention} is not in the whitelist.", ephemeral=True)
    wl.remove(member.id)
    set_guard(interaction.guild.id, cfg)
    await interaction.response.send_message(f"❌ Removed {member.mention} from the whitelist.", ephemeral=True)


@bot.tree.command(name="poll", description="Open a form to create a poll with up to 10 options")
@app_commands.default_permissions(administrator=True)
async def poll_cmd(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    await interaction.response.send_modal(PollCreateModal())


@bot.tree.command(name="help", description="Open the Mayanagari RP Bot command guide for Mayanagari Life RP")
@app_commands.describe(command="Optional command name for details")
@app_commands.default_permissions(administrator=True)
async def help_cmd(interaction: discord.Interaction, command: str | None = None):
    if not await require_admin(interaction):
        return

    entries = visible_help_entries(interaction)
    if command:
        key = re.sub(r"\s+", " ", command.strip().lstrip("/")).lower()
        entry = entries.get(key)
        if not entry:
            embed = BrandedEmbed(
                title="Command not found",
                description="Check the command name or open `/help` to browse the commands available to you.",
                color=BRAND_WARNING,
                timestamp=discord.utils.utcnow(),
            )
            embed.set_footer(text=BOT_BRAND)
            return await interaction.response.send_message(embed=embed, ephemeral=True)
        access = "Server owner" if entry.owner_only else "Administrator"
        embed = BrandedEmbed(
            title=f"/{key}",
            description=(
                f"{entry.summary}\n\n**Usage**\n`/{entry.usage.removeprefix('/')}`\n\n"
                f"**Category**\n{entry.category}\n\n**Access**\n{access}"
            ),
            color=HELP_ACCENT,
            timestamp=discord.utils.utcnow(),
        )
        if interaction.client.user:
            embed.set_thumbnail(url=interaction.client.user.display_avatar.url)
        embed.set_footer(text=BOT_BRAND)
        return await interaction.response.send_message(embed=embed, ephemeral=True)

    view = HelpMenuView(interaction.user.id, help_categories(entries))
    await interaction.response.send_message(
        embed=build_help_home_embed(interaction.client.user, entries),
        view=view,
        ephemeral=True,
    )
    try:
        view.message = await interaction.original_response()
    except discord.HTTPException:
        LOGGER.debug("Could not retain the help menu message for timeout cleanup.")


@bot.tree.command(name="setup-verify", description="Post the Mayanagari Life RP verification panel and set its role and welcome message")
@app_commands.describe(role="Role given when a user clicks Verify", welcome="Welcome title or message")
@app_commands.default_permissions(administrator=True)
async def setup_verify(interaction: discord.Interaction, role: discord.Role, welcome: str | None = None):
    if not await require_admin(interaction):
        return
    if not isinstance(interaction.channel, discord.abc.Messageable):
        return await send_access_denial(interaction, "a guild text channel")
    title = welcome or f"Welcome to {SERVER_BRAND}!"
    preview = build_status_embed(
        "Review verification setup",
        f"The panel will be posted in {interaction.channel.mention} and assign {role.mention}.\n\n"
        f"**Welcome title:** {discord.utils.escape_markdown(title)}\nConfirm to post and save this role, or cancel.",
    )
    await interaction.response.send_message(
        embed=preview,
        view=PanelSetupConfirmView(
            interaction.user.id,
            interaction.guild.id,
            interaction.channel,
            role_id=role.id,
            welcome=welcome,
        ),
        ephemeral=True,
    )


@bot.tree.command(name="setup-complaint", description="Post the Mayanagari Life RP player complaint portal")
@app_commands.default_permissions(administrator=True)
async def setup_complaint(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    if not isinstance(interaction.channel, discord.abc.Messageable):
        return await send_access_denial(interaction, "a guild text channel")
    preview = build_status_embed(
        "Review complaint portal setup",
        f"The private complaint portal will be posted in {interaction.channel.mention}.\n\n"
        "Confirm to post it, or cancel without changing the server.",
    )
    await interaction.response.send_message(
        embed=preview,
        view=PanelSetupConfirmView(interaction.user.id, interaction.guild.id, interaction.channel),
        ephemeral=True,
    )


AUDIT_ROLE_PERMISSIONS = (
    ("administrator", "Administrator"),
    ("manage_guild", "Manage Server"),
    ("manage_roles", "Manage Roles"),
    ("manage_channels", "Manage Channels"),
    ("ban_members", "Ban Members"),
    ("kick_members", "Kick Members"),
    ("mention_everyone", "Mention Everyone"),
    ("moderate_members", "Moderate Members"),
)
AUDIT_BOT_REQUIRED_PERMISSIONS = (
    ("view_audit_log", "View Audit Log"),
    ("manage_roles", "Manage Roles"),
    ("manage_channels", "Manage Channels"),
    ("moderate_members", "Moderate Members"),
)
AUDIT_BOT_FEATURE_PERMISSIONS = (
    ("manage_guild", "Manage Server (integration inventory)"),
    ("manage_messages", "Manage Messages"),
    ("manage_nicknames", "Manage Nicknames"),
    ("manage_webhooks", "Manage Webhooks (audit visibility)"),
    ("view_channel", "View Channels"),
    ("send_messages", "Send Messages"),
    ("embed_links", "Embed Links"),
)
AUDIT_CHANNEL_OVERRIDE_PERMISSIONS = (
    ("manage_messages", "Manage Messages"),
    ("manage_webhooks", "Manage Webhooks"),
    ("mention_everyone", "Mention Everyone"),
    ("manage_threads", "Manage Threads"),
    ("create_public_threads", "Create Public Threads"),
    ("create_private_threads", "Create Private Threads"),
)
SENSITIVE_CHANNEL_PATTERN = re.compile(
    r"(?:^|[-_ ])(?:staff|mod|admin|audit|log|report|complaint|ticket|security|owner|whitelist|private)(?:$|[-_ ])",
    re.IGNORECASE,
)
MAX_AUDIT_DETAIL_LINES = 750
ANTINUKE_SCAN_COOLDOWN = 60.0
LAST_ANTINUKE_SCAN: dict[int, float] = {}


def audit_permission_labels(permissions: discord.Permissions, mapping) -> list[str]:
    if permissions.administrator:
        return [label for _, label in mapping]
    return [label for attribute, label in mapping if getattr(permissions, attribute, False)]


def audit_target_is_administrator(target: discord.Role | discord.Member) -> bool:
    if isinstance(target, discord.Role):
        return target.permissions.administrator
    return target.guild_permissions.administrator


def audit_target_label(target: discord.Role | discord.Member) -> str:
    if isinstance(target, discord.Role):
        return f"role {discord.utils.escape_mentions(target.name)} (position {target.position})"
    return f"member {discord.utils.escape_mentions(target.display_name)} ({target.id})"


def audit_module_status(guild_id: int) -> dict[str, object]:
    key = str(guild_id)
    guard = load_json(GUARD_FILE).get(key, {})
    panic = load_json(PANIC_FILE).get(key, {})
    modtags = load_json(MODTAG_FILE).get(key, [])
    if not isinstance(guard, dict):
        guard = {}
    return {
        "save_server": bool(guard.get("save_server")),
        "whitelist_active": bool(guard.get("whitelist_active")),
        "whitelist_count": len(guard.get("whitelist", [])) if isinstance(guard.get("whitelist"), list) else 0,
        "panic_active": bool(panic.get("active")) if isinstance(panic, dict) else False,
        "protected_mod_count": len(modtags) if isinstance(modtags, list) else 0,
    }


async def build_antinuke_audit(guild: discord.Guild) -> tuple[discord.Embed, str, bool]:
    """Build a read-only report from cached guild state plus one bounded webhook request."""
    lines = [
        f"Anti-Nuke safety audit: {SERVER_BRAND}",
        f"Guild ID: {guild.id}",
        f"Generated: {discord.utils.utcnow().isoformat()}",
        "Scope: read-only; no settings or permissions were changed.",
        "",
    ]
    findings: list[str] = []

    bot_member = guild.me or (bot.user and guild.get_member(bot.user.id))
    bot_role = bot_member.top_role if bot_member else None
    bot_permissions = bot_member.guild_permissions if bot_member else discord.Permissions.none()
    role_findings: list[tuple[discord.Role, list[str]]] = []
    for role in sorted(guild.roles, key=lambda value: value.position, reverse=True):
        flags = audit_permission_labels(role.permissions, AUDIT_ROLE_PERMISSIONS)
        if flags:
            role_findings.append((role, flags))

    role_hierarchy = []
    if bot_role:
        role_hierarchy.append(f"Bot highest role: {bot_role.name} (position {bot_role.position}).")
        higher_roles = [
            role for role, _ in role_findings
            if role.id != bot_role.id and role.position >= bot_role.position
        ]
        if higher_roles:
            role_hierarchy.append(
                "Elevated roles at or above the bot: "
                + ", ".join(f"{role.name} ({role.position})" for role in higher_roles[:30])
            )
            if len(higher_roles) > 30:
                role_hierarchy.append(f"Additional roles omitted: {len(higher_roles) - 30}.")
        else:
            role_hierarchy.append("All cached elevated roles are below the bot's highest role.")
    else:
        role_hierarchy.append("Bot member or highest role is unavailable in the current member cache.")
    role_hierarchy.append(f"Guild owner: <@{guild.owner_id}> (owner authority bypasses role ordering).")
    lines.extend(["BOT ROLE HIERARCHY", *role_hierarchy, ""])

    required_missing = [
        label for attribute, label in AUDIT_BOT_REQUIRED_PERMISSIONS
        if not (bot_permissions.administrator or getattr(bot_permissions, attribute, False))
    ]
    feature_missing = [
        label for attribute, label in AUDIT_BOT_FEATURE_PERMISSIONS
        if not (bot_permissions.administrator or getattr(bot_permissions, attribute, False))
    ]
    lines.append("BOT PERMISSIONS")
    lines.append("Missing for core Anti-Nuke actions: " + (", ".join(required_missing) if required_missing else "None"))
    lines.append("Missing for optional bot features/audit visibility: " + (", ".join(feature_missing) if feature_missing else "None"))
    lines.append("")

    over_permission_count = len(role_findings)
    lines.append(f"ROLES WITH ELEVATED PERMISSIONS ({over_permission_count})")
    for role, flags in role_findings[:MAX_AUDIT_DETAIL_LINES]:
        lines.append(f"- {role.name} (position {role.position}): {', '.join(flags)}")
    if over_permission_count > MAX_AUDIT_DETAIL_LINES:
        lines.append(f"- Omitted {over_permission_count - MAX_AUDIT_DETAIL_LINES} roles from the detail list.")
    lines.append("")

    override_findings: list[str] = []
    for channel_index, channel in enumerate(guild.channels):
        channel_type = "category" if isinstance(channel, discord.CategoryChannel) else "channel"
        if SENSITIVE_CHANNEL_PATTERN.search(channel.name):
            try:
                public_permissions = channel.permissions_for(guild.default_role)
            except (AttributeError, discord.DiscordException):
                public_permissions = discord.Permissions.none()
            if public_permissions.view_channel:
                override_findings.append(
                    f"Public @everyone visibility on sensitive-named {channel_type} #{channel.name}."
                )
        for target, overwrite in channel.overwrites.items():
            allowed, _denied = overwrite.pair()
            grants = [
                label for attribute, label in AUDIT_CHANNEL_OVERRIDE_PERMISSIONS
                if getattr(allowed, attribute, False)
            ]
            if grants and not audit_target_is_administrator(target):
                override_findings.append(
                    f"{channel_type} #{channel.name} grants {', '.join(grants)} to {audit_target_label(target)}."
                )
        if channel_index and channel_index % 100 == 0:
            await asyncio.sleep(0)

    lines.append(f"CHANNEL/CATEGORY PERMISSION EXPOSURES ({len(override_findings)})")
    lines.extend(f"- {finding}" for finding in override_findings[:MAX_AUDIT_DETAIL_LINES])
    if len(override_findings) > MAX_AUDIT_DETAIL_LINES:
        lines.append(f"- Omitted {len(override_findings) - MAX_AUDIT_DETAIL_LINES} findings from the detail list.")
    if not override_findings:
        lines.append("- No broad sensitive-channel exposure or non-admin elevated overrides found in cached overwrites.")
    lines.append("")

    bot_count = 0
    unverified_bot_count = 0
    high_privilege_bot_count = 0
    flagged_bot_count = 0
    flagged_bots = []
    for index, member in enumerate(guild.members):
        if not member.bot:
            if index and index % 1000 == 0:
                await asyncio.sleep(0)
            continue
        bot_count += 1
        verified = bool(getattr(member.public_flags, "verified_bot", False))
        grants = audit_permission_labels(member.guild_permissions, AUDIT_ROLE_PERMISSIONS)
        if not verified:
            unverified_bot_count += 1
        if grants:
            high_privilege_bot_count += 1
        if not verified or grants:
            flagged_bot_count += 1
            if len(flagged_bots) < 100:
                flagged_bots.append((member, verified, grants))
        if index and index % 1000 == 0:
            await asyncio.sleep(0)

    webhook_status = "not checked"
    webhooks: list[discord.Webhook] = []
    try:
        webhooks = await asyncio.wait_for(guild.webhooks(), timeout=8.0)
        webhook_status = "available"
    except discord.Forbidden:
        webhook_status = "unavailable (bot needs Manage Webhooks)"
    except asyncio.TimeoutError:
        webhook_status = "timed out after 8 seconds"
    except discord.HTTPException:
        webhook_status = "unavailable due to a Discord API error"

    integration_status = "not checked"
    integrations: list[discord.Integration] = []
    try:
        integrations = await asyncio.wait_for(guild.integrations(), timeout=8.0)
        integration_status = "available"
    except discord.Forbidden:
        integration_status = "unavailable (bot needs Manage Server)"
    except asyncio.TimeoutError:
        integration_status = "timed out after 8 seconds"
    except discord.HTTPException:
        integration_status = "unavailable due to a Discord API error"

    lines.append("BOTS AND WEBHOOKS")
    lines.append(
        f"Cached bots: {bot_count}; unverified bots: {unverified_bot_count}; "
        f"high-privilege bots: {high_privilege_bot_count}; webhooks: {len(webhooks)} ({webhook_status}); "
        f"integrations: {len(integrations)} ({integration_status})."
    )
    for member, verified, grants in flagged_bots[:100]:
        notes = []
        if not verified:
            notes.append("unverified")
        if grants:
            notes.append("high privilege: " + ", ".join(grants))
        lines.append(f"- Bot {member.display_name} ({member.id}): {'; '.join(notes)}")
    for webhook in webhooks[:100]:
        channel = guild.get_channel(webhook.channel_id) if webhook.channel_id else None
        channel_name = f"#{channel.name}" if channel else "channel unavailable"
        lines.append(f"- Webhook {webhook.name} ({channel_name}); creator data {'available' if webhook.user else 'unavailable'}.")
    for integration in integrations[:100]:
        integration_type = getattr(integration.type, "name", str(integration.type))
        details = ["enabled" if integration.enabled else "disabled"]
        linked_user = integration.user
        linked_member = guild.get_member(linked_user.id) if linked_user else None
        if linked_member and linked_member.bot:
            if not getattr(linked_member.public_flags, "verified_bot", False):
                details.append("unverified bot account")
            high_flags = audit_permission_labels(linked_member.guild_permissions, AUDIT_ROLE_PERMISSIONS)
            if high_flags:
                details.append("high privilege: " + ", ".join(high_flags))
        lines.append(
            f"- Integration {integration.name} ({integration_type}): {'; '.join(details)}."
        )
    if len(integrations) > 100:
        lines.append(f"- Omitted {len(integrations) - 100} integrations from the detail list.")
    lines.append("")

    module_status = audit_module_status(guild.id)
    lines.append("ANTI-NUKE MODULE STATUS")
    lines.append(f"- Save Server shield: {'enabled' if module_status['save_server'] else 'disabled'}")
    lines.append(f"- Strict whitelist: {'enabled' if module_status['whitelist_active'] else 'disabled'}")
    lines.append(f"- Whitelist entries: {module_status['whitelist_count']}")
    lines.append(f"- Panic lockdown: {'active' if module_status['panic_active'] else 'inactive'}")
    lines.append(f"- Protected moderators: {module_status['protected_mod_count']}")

    cached_members = len(guild.members)
    member_count = guild.member_count or cached_members
    verification = getattr(guild.verification_level, "name", str(guild.verification_level)).replace("_", " ").title()
    mfa = getattr(guild.mfa_level, "name", str(guild.mfa_level)).replace("_", " ").title()
    owner_admin_mod = [
        f"{role.name} (position {role.position})"
        for role, _ in role_findings[:12]
    ] or ["None found"]

    embed = BrandedEmbed(
        title=f"Anti-Nuke Audit • {SERVER_BRAND}",
        description=(
            "Read-only server review. No roles, channels, or settings were changed. "
            "Cached member results may be incomplete if Discord has not finished member chunking."
        ),
        color=HELP_ACCENT,
        timestamp=discord.utils.utcnow(),
    )
    if bot.user:
        embed.set_thumbnail(url=bot.user.display_avatar.url)
    embed.add_field(
        name="Server snapshot",
        value=(
            f"Members: **{member_count:,}** ({cached_members:,} cached)\n"
            f"Roles: **{len(guild.roles):,}** • Channels/categories: **{len(guild.channels):,}**\n"
            f"Verification: **{verification}** • 2FA for moderation: **{mfa}**"
        ),
        inline=False,
    )
    embed.add_field(
        name="Bot role and permissions",
        value=(
            f"{role_hierarchy[0]}\n"
            f"{role_hierarchy[1] if len(role_hierarchy) > 1 else ''}\n"
            f"Core permissions missing: {', '.join(required_missing) if required_missing else 'none'}\n"
            f"Feature permissions missing: {', '.join(feature_missing) if feature_missing else 'none'}"
        )[:1024],
        inline=False,
    )
    embed.add_field(
        name=f"Elevated roles ({over_permission_count})",
        value=("\n".join(f"• {name}" for name in owner_admin_mod) or "None found")[:1024],
        inline=True,
    )
    embed.add_field(
        name=f"Permission exposures ({len(override_findings)})",
        value=("\n".join(f"• {item}" for item in override_findings[:6]) or "No findings")[:1024],
        inline=True,
    )
    embed.add_field(
        name="Bots, integrations, and webhooks",
        value=(
            f"Cached bots: **{bot_count}**\nUnverified: **{unverified_bot_count}**"
            f" • High privilege: **{high_privilege_bot_count}**\n"
            f"Integrations: **{len(integrations)}** ({integration_status})\n"
            f"Webhooks: **{len(webhooks)}** ({webhook_status})"
        )[:1024],
        inline=True,
    )
    embed.add_field(
        name="Protection modules",
        value=(
            f"Save Server: {'On' if module_status['save_server'] else 'Off'}\n"
            f"Strict whitelist: {'On' if module_status['whitelist_active'] else 'Off'} "
            f"({module_status['whitelist_count']} entries)\n"
            f"Panic: {'On' if module_status['panic_active'] else 'Off'}\n"
            f"Protected moderators: {module_status['protected_mod_count']}"
        ),
        inline=True,
    )
    embed.set_footer(text=f"{BOT_BRAND} • Owner-only read-only audit")
    report_text = "\n".join(lines)
    attach_report = (
        len(report_text) > 3500
        or over_permission_count > 12
        or len(override_findings) > 6
        or bool(flagged_bot_count)
        or bool(webhooks)
        or bool(integrations)
    )
    return embed, report_text, attach_report


antinuke_group = app_commands.Group(
    name="antinuke",
    description="Owner-only Anti-Nuke controls and server audit tools for Mayanagari Life RP",
)


@antinuke_group.command(name="scan", description="Run a read-only Anti-Nuke and permissions audit")
@app_commands.default_permissions(administrator=True)
async def antinuke_scan_cmd(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return
    if interaction.guild is None:
        return await send_access_denial(interaction, "the server owner")

    now = time.monotonic()
    retry_after = LAST_ANTINUKE_SCAN.get(interaction.guild.id, 0.0) + ANTINUKE_SCAN_COOLDOWN - now
    if retry_after > 0:
        cooldown_embed = build_status_embed(
            "Audit cooling down",
            f"Try again in **{retry_after:.1f} seconds**.",
            color=BRAND_WARNING,
        )
        return await interaction.response.send_message(embed=cooldown_embed, ephemeral=True)
    LAST_ANTINUKE_SCAN[interaction.guild.id] = now

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        embed, report_text, attach_report = await asyncio.wait_for(
            build_antinuke_audit(interaction.guild),
            timeout=22.0,
        )
    except asyncio.TimeoutError:
        timeout_embed = BrandedEmbed(
            title="Audit timed out",
            description="The server scan exceeded its 22-second safety window. Try again after Discord finishes loading the server cache.",
            color=BRAND_WARNING,
            timestamp=discord.utils.utcnow(),
        )
        return await interaction.followup.send(embed=timeout_embed, ephemeral=True)
    except discord.HTTPException:
        LOGGER.exception("Discord API error while scanning guild %s", interaction.guild.id)
        error_embed = BrandedEmbed(
            title="Audit could not finish",
            description="Discord did not provide all requested audit data. Review bot permissions and try again.",
            color=BRAND_WARNING,
            timestamp=discord.utils.utcnow(),
        )
        return await interaction.followup.send(embed=error_embed, ephemeral=True)

    send_kwargs: dict[str, object] = {
        "embed": embed,
        "ephemeral": True,
        "allowed_mentions": discord.AllowedMentions.none(),
    }
    if attach_report:
        send_kwargs["file"] = discord.File(
            io.BytesIO(report_text.encode("utf-8")),
            filename="antinuke-scan-report.txt",
        )
    await interaction.followup.send(**send_kwargs)


bot.tree.add_command(antinuke_group)


def command_tree_names() -> set[str]:
    registered: set[str] = set()
    for command in bot.tree.get_commands():
        if isinstance(command, app_commands.Group):
            registered.update(f"{command.name} {child.name}" for child in command.commands)
        else:
            registered.add(command.name)
    return registered


def validate_help_registry() -> None:
    registered = command_tree_names()
    documented = set(COMMAND_DOCS)
    undocumented = sorted(registered - documented)
    stale = sorted(documented - registered)
    if undocumented or stale:
        problems = []
        if undocumented:
            problems.append("commands missing help entries: " + ", ".join(undocumented))
        if stale:
            problems.append("help entries for unregistered commands: " + ", ".join(stale))
        raise RuntimeError("Help registry mismatch (" + "; ".join(problems) + ")")


validate_help_registry()


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingPermissions):
        message = "You do not have permission to use this command."
    else:
        original = getattr(error, "original", error)
        LOGGER.error(
            "Prefix command failed (%s)", getattr(ctx.command, "qualified_name", "unknown"),
            exc_info=(type(original), original, original.__traceback__),
        )
        message = "The command failed unexpectedly. Please try again shortly."
    try:
        await ctx.reply(message, mention_author=False)
    except discord.HTTPException:
        LOGGER.info("Could not send a prefix command error response in channel %s", ctx.channel.id)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    original = getattr(error, "original", error)
    if isinstance(error, app_commands.MissingPermissions):
        command_name = getattr(interaction.command, "qualified_name", "")
        entry = COMMAND_DOCS.get(command_name)
        required = "the server owner" if entry and entry.owner_only else "Administrator permission"
        embed = BrandedEmbed(
            title="Permission required",
            description=f"This command requires **{required}**.",
            color=BRAND_WARNING,
            timestamp=discord.utils.utcnow(),
        )
    elif isinstance(error, app_commands.CommandOnCooldown):
        embed = BrandedEmbed(
            title="Command cooling down",
            description=f"Try again in **{error.retry_after:.1f} seconds**.",
            color=BRAND_WARNING,
            timestamp=discord.utils.utcnow(),
        )
    elif isinstance(error, app_commands.CheckFailure):
        embed = BrandedEmbed(
            title="Permission required",
            description="You are not allowed to use this command.",
            color=BRAND_WARNING,
            timestamp=discord.utils.utcnow(),
        )
    else:
        command_name = getattr(interaction.command, "qualified_name", "unknown")
        LOGGER.error(
            "Slash command failed (%s)", command_name,
            exc_info=(type(original), original, original.__traceback__),
        )
        embed = BrandedEmbed(
            title="Command could not finish",
            description="The request failed unexpectedly. Please try again shortly.",
            color=BRAND_WARNING,
            timestamp=discord.utils.utcnow(),
        )
    embed.set_footer(text=BOT_BRAND)
    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
    except discord.HTTPException:
        LOGGER.info("Could not send a slash command error response to the interaction.")


def install_shutdown_handlers() -> None:
    """Close the Discord client cleanly on Ctrl+C or a termination signal."""
    loop = asyncio.get_running_loop()
    handled = False

    def request_shutdown(signum, _frame=None) -> None:
        nonlocal handled
        if handled:
            return
        handled = True
        LOGGER.info("Received %s; shutting down cleanly.", signal.Signals(signum).name)
        loop.call_soon_threadsafe(lambda: asyncio.create_task(bot.close()))

    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signum, request_shutdown, signum)
        except (NotImplementedError, RuntimeError, ValueError):
            try:
                signal.signal(signum, request_shutdown)
            except (OSError, RuntimeError, ValueError):
                LOGGER.debug("Could not register shutdown handler for signal %s", signum)


async def run_bot(settings: Settings) -> None:
    bot.settings = settings
    install_shutdown_handlers()
    try:
        await bot.start(settings.token, reconnect=True)
    finally:
        if not bot.is_closed():
            await bot.close()


def main() -> None:
    try:
        settings = load_settings()
    except ValueError as exc:
        logging.basicConfig(level=logging.ERROR, format="%(levelname)s %(message)s")
        logging.getLogger("mayanagari_rp_bot").critical("Startup configuration error: %s", exc)
        raise SystemExit(2) from None

    configure_logging(settings.log_level)
    if ENV_SOURCE_IS_VENV:
        LOGGER.warning(
            "Loaded DISCORD_TOKEN from the active virtual environment's .env; "
            "move this file to %s for a standard project setup.",
            PROJECT_ENV_FILE,
        )
    LOGGER.info("Starting %s for %s", BOT_BRAND, SERVER_BRAND)
    LOGGER.info("discord.py %s; data directory: %s", discord.__version__, DATA_DIR)

    try:
        asyncio.run(run_bot(settings))
    except discord.LoginFailure:
        LOGGER.critical("Discord rejected DISCORD_TOKEN. Check the configured token without sharing it.")
        raise SystemExit(2) from None
    except KeyboardInterrupt:
        LOGGER.info("Bot stopped by keyboard interrupt.")
    except Exception:
        LOGGER.exception("Bot stopped after an unrecoverable startup or runtime error.")
        raise
