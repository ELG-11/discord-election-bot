import os
import re
import io
import json
import shutil
import tempfile
import asyncio
import logging
import datetime
import uuid
from pathlib import Path
from threading import Thread, RLock
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks
from flask import Flask


# ============================================================
# CONFIGURATION
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("election_bot")

TOKEN = os.environ.get("TOKEN", "").strip()

def read_owner_id():
    raw = os.environ.get("OWNER_USER_ID", "").strip()
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError:
        logger.error("OWNER_USER_ID must be a numeric Discord user ID.")
        return 0

# This single environment variable controls both the global admin
# override and private owner notifications. No user ID is hardcoded.
OWNER_USER_ID = read_owner_id()
AUTHORIZED_CONFIGURATOR_IDS = {OWNER_USER_ID} if OWNER_USER_ID else set()

CONFIG_FILE = Path(os.environ.get("CONFIG_FILE", "election_config.json"))
BACKUP_CONFIG_FILE = CONFIG_FILE.with_name(CONFIG_FILE.name + ".bak")
STATE_FILE = Path(os.environ.get("ELECTION_STATE_FILE", "election_state.json"))
BACKUP_STATE_FILE = STATE_FILE.with_name(STATE_FILE.name + ".bak")

DEFAULT_TIMEZONE = "America/New_York"
DEFAULT_INTERVAL_DAYS = 14
DEFAULT_DURATION_HOURS = 24
DEFAULT_TIE_DURATION_HOURS = 1
DEFAULT_START_TIME = "12:00"
MAX_CANDIDATES = 25
STATE_VERSION = 1

# Reliability tuning (module constants so tests can shorten them).
POLL_REFRESH_SECONDS = 30          # how often the live poll embed is refreshed
MANUAL_WINNER_SECONDS = 86400      # how long the owner has to break a second tie
MAX_ELECTION_ATTEMPTS = 3          # unexpected-error retries before state is abandoned
RETRY_DELAY_SECONDS = 30           # base delay between retries (multiplied by attempt)
CHUNK_TIMEOUT_SECONDS = 15         # never wait forever on a member-list refresh

UTC = datetime.timezone.utc

DEFAULT_CONFIG = {
    "poll_channel_id": 0,
    "results_channel_id": 0,
    "candidate_role_id": 0,
    "winner_role_id": 0,
    "timezone": DEFAULT_TIMEZONE,
    "start_time": DEFAULT_START_TIME,
    "interval_seconds": DEFAULT_INTERVAL_DAYS * 86400,
    "duration_seconds": DEFAULT_DURATION_HOURS * 3600,
    "tie_duration_seconds": DEFAULT_TIE_DURATION_HOURS * 3600,
    "interval_days": DEFAULT_INTERVAL_DAYS,
    "duration_hours": DEFAULT_DURATION_HOURS,
    "tie_duration_hours": DEFAULT_TIE_DURATION_HOURS,
    "auto_start": True,
    "next_run": None,
}


def utc_now():
    return datetime.datetime.now(UTC)

def iso_utc(value):
    return value.astimezone(UTC).isoformat()

BOT_STARTED_AT = utc_now()


# ============================================================
# ATOMIC JSON STORAGE
# ============================================================

storage_lock = RLock()

def atomic_write_json(path, backup_path, data):
    """Atomically write JSON and retain the previous valid file as backup."""
    path = Path(path)
    backup_path = Path(backup_path)
    temp_path = None
    with storage_lock:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            serialized = json.dumps(data, indent=4)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent,
                prefix=path.name + ".", suffix=".tmp", delete=False
            ) as handle:
                temp_path = Path(handle.name)
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())

            if path.exists():
                try:
                    previous = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(previous, dict):
                        shutil.copy2(path, backup_path)
                except Exception:
                    logger.warning("Previous %s was invalid; keeping old backup.", path)

            os.replace(temp_path, path)
            temp_path = None

            try:
                fd = os.open(str(path.parent), os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError:
                pass
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass


def load_json_with_backup(path, backup_path, default, validator):
    for candidate in (path, backup_path):
        if not candidate.exists():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
            if not validator(data):
                raise ValueError("Unexpected JSON structure.")
            if candidate == backup_path:
                logger.warning("Recovered %s from its backup.", path)
                atomic_write_json(path, backup_path, data)
            else:
                logger.info("Loaded %s.", path)
            return data
        except Exception:
            logger.exception("Could not load %s.", candidate)
            # Keep a copy of the unreadable file so a later save can never
            # destroy the only evidence of what was in it.
            try:
                shutil.copy2(candidate, candidate.with_name(candidate.name + ".corrupt"))
            except OSError:
                pass
    return default


# ============================================================
# CONFIGURATION STORAGE AND SCHEDULING
# ============================================================

def valid_config_root(data):
    return isinstance(data, dict) and (
        isinstance(data.get("guilds"), dict) or not data
        or bool(data.get("guild_id"))
    )

def normalize_config_root(saved):
    if isinstance(saved.get("guilds"), dict):
        return {"guilds": saved["guilds"]}
    if saved.get("guild_id"):
        migrated = DEFAULT_CONFIG.copy()
        migrated.update(saved)
        return {"guilds": {str(saved["guild_id"]): migrated}}
    return {"guilds": {}}

all_configs = normalize_config_root(
    load_json_with_backup(CONFIG_FILE, BACKUP_CONFIG_FILE, {"guilds": {}}, valid_config_root)
)

def save_all_configs():
    atomic_write_json(CONFIG_FILE, BACKUP_CONFIG_FILE, all_configs)

def save_config():
    save_all_configs()

def get_timezone(cfg):
    try:
        return ZoneInfo(cfg.get("timezone", DEFAULT_TIMEZONE))
    except Exception:
        logger.warning("Invalid timezone %r; using %s.", cfg.get("timezone"), DEFAULT_TIMEZONE)
        return ZoneInfo(DEFAULT_TIMEZONE)

def parse_start_time(value):
    value = value.strip().upper()
    for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M"):
        try:
            return datetime.datetime.strptime(value, fmt).strftime("%H:%M")
        except ValueError:
            continue
    raise ValueError("Start time must look like 1:11 PM or 13:11.")

def parse_time(value, default_unit, maximum_seconds):
    match = re.fullmatch(r"\s*(\d+)\s*(s|m|h|d)?\s*", value.lower())
    if not match:
        raise ValueError("Use a number followed by s, m, h, or d (examples: 30s, 5m, 2h, 14d).")
    amount = int(match.group(1))
    unit = match.group(2) or default_unit
    seconds = amount * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    if seconds < 1:
        raise ValueError("The minimum setting is 1 second.")
    if seconds > maximum_seconds:
        raise ValueError("That duration is too long.")
    return seconds

def format_time(seconds):
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days: parts.append(f"{days}d")
    if hours: parts.append(f"{hours}h")
    if minutes: parts.append(f"{minutes}m")
    if secs: parts.append(f"{secs}s")
    return " ".join(parts) or "0s"

def make_scheduled_datetime(cfg, date_value):
    hour, minute = map(int, cfg.get("start_time", DEFAULT_START_TIME).split(":"))
    return datetime.datetime.combine(
        date_value, datetime.time(hour, minute), tzinfo=get_timezone(cfg)
    )

def compute_next_run(cfg, after=None):
    """Next scheduled run strictly after `after` (default: now).

    All comparisons and elapsed-time arithmetic are done in UTC. Python compares
    two aware datetimes that share one tzinfo by wall-clock only, and adds
    timedeltas to them as wall-clock time, both of which are wrong around
    daylight-saving transitions.
    """
    tz = get_timezone(cfg)
    after = after or utc_now()
    if after.tzinfo is None:
        after = after.replace(tzinfo=tz)
    after_utc = after.astimezone(UTC)
    start_time = cfg.get("start_time", DEFAULT_START_TIME)
    try:
        hour, minute = map(int, start_time.split(":"))
        datetime.time(hour, minute)
    except Exception:
        cfg["start_time"] = DEFAULT_START_TIME
    interval = int(cfg.get("interval_seconds", DEFAULT_INTERVAL_DAYS * 86400))

    # Whole-day intervals use local calendar dates and preserve wall-clock
    # time through daylight-saving transitions. Shorter intervals are elapsed time.
    if interval >= 86400 and interval % 86400 == 0:
        days = interval // 86400
        local_date = after_utc.astimezone(tz).date()
        candidate = make_scheduled_datetime(cfg, local_date)
        if candidate.astimezone(UTC) <= after_utc:
            candidate = make_scheduled_datetime(cfg, local_date + datetime.timedelta(days=days))
        return candidate
    return (after_utc + datetime.timedelta(seconds=interval)).astimezone(tz)

def get_next_run(cfg):
    value = cfg.get("next_run")
    if value:
        try:
            parsed = datetime.datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=get_timezone(cfg))
            return parsed.astimezone(get_timezone(cfg))
        except (ValueError, TypeError):
            pass
    result = compute_next_run(cfg)
    cfg["next_run"] = result.isoformat()
    save_config()
    return result

def schedule_next_run(cfg):
    tz = get_timezone(cfg)
    current = get_next_run(cfg)
    now = utc_now()
    interval = max(1, int(cfg["interval_seconds"]))
    if interval >= 86400 and interval % 86400 == 0:
        days = interval // 86400
        candidate = current
        while candidate.astimezone(UTC) <= now:
            candidate = make_scheduled_datetime(
                cfg, candidate.astimezone(tz).date() + datetime.timedelta(days=days)
            )
        next_run = candidate
    else:
        current_utc = current.astimezone(UTC)
        if current_utc <= now:
            steps = int((now - current_utc).total_seconds() // interval) + 1
            current_utc += datetime.timedelta(seconds=interval * steps)
        else:
            current_utc += datetime.timedelta(seconds=interval)
        next_run = current_utc.astimezone(tz)
    cfg["next_run"] = next_run.isoformat()
    save_config()
    return next_run

def get_config(guild):
    guild_id = str(guild.id)
    if guild_id not in all_configs["guilds"]:
        cfg = DEFAULT_CONFIG.copy()
        cfg["next_run"] = compute_next_run(cfg).isoformat()
        all_configs["guilds"][guild_id] = cfg
        save_config()
        logger.info("Created configuration for %s (%s).", guild.name, guild.id)
    cfg = all_configs["guilds"][guild_id]
    changed = False
    for key, value in DEFAULT_CONFIG.items():
        if key not in cfg:
            cfg[key] = value
            changed = True
    if changed:
        save_config()
    return cfg


# ============================================================
# ELECTION STATE STORAGE
# ============================================================

def valid_state_root(data):
    return isinstance(data, dict) and isinstance(data.get("guilds", {}), dict)

election_state = load_json_with_backup(
    STATE_FILE, BACKUP_STATE_FILE,
    {"version": STATE_VERSION, "guilds": {}}, valid_state_root
)
election_state.setdefault("version", STATE_VERSION)
election_state.setdefault("guilds", {})

def save_state():
    election_state["version"] = STATE_VERSION
    atomic_write_json(STATE_FILE, BACKUP_STATE_FILE, election_state)

def state_for(guild_id):
    return election_state["guilds"].get(str(guild_id))

def set_guild_state(guild_id, data):
    election_state["guilds"][str(guild_id)] = data
    save_state()

def clear_guild_state(guild_id):
    """Remove a guild's saved election. The in-memory marker is always removed
    first, so a disk error can never leave a stale 'active election' behind in
    the running process."""
    election_state["guilds"].pop(str(guild_id), None)
    try:
        save_state()
    except Exception:
        logger.exception("Could not write cleared election state for guild %s to disk.", guild_id)


# ============================================================
# KEEP-ALIVE AND DISCORD CLIENT
# ============================================================

app = Flask(__name__)

@app.route("/")
def home():
    return "Election bot is running."

def keep_alive():
    port = int(os.environ.get("PORT", 8080))
    Thread(
        target=lambda: app.run(host="0.0.0.0", port=port, use_reloader=False),
        daemon=True
    ).start()

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)

active_election_tasks = {}
active_election_started = {}
last_completed_elections = {}
last_election_errors = {}
active_views = {}
active_messages = {}
stop_requests = set()          # guild IDs whose election was deliberately stopped
due_while_running = set()      # guild IDs already warned about a due-but-blocked schedule
recovery_checked = False
last_disconnect_at = None
last_scheduler_tick = None
last_scheduler_error = None


class ElectionAbort(Exception):
    """An election problem that retrying cannot fix. The saved state is
    abandoned (cleared and reported) instead of being left behind."""


# ============================================================
# PERMISSIONS AND DISCORD FETCH HELPERS
# ============================================================

def is_config_admin(ctx):
    return bool(
        ctx.guild and (
            ctx.author.id == ctx.guild.owner_id
            or ctx.author.id in AUTHORIZED_CONFIGURATOR_IDS
        )
    )

def is_config_admin_from_interaction(interaction):
    return bool(
        interaction.guild and (
            interaction.user.id == interaction.guild.owner_id
            or interaction.user.id in AUTHORIZED_CONFIGURATOR_IDS
        )
    )

def get_configured_items(guild, cfg):
    return (
        guild.get_channel(int(cfg.get("poll_channel_id", 0) or 0)),
        guild.get_channel(int(cfg.get("results_channel_id", 0) or 0)),
        guild.get_role(int(cfg.get("candidate_role_id", 0) or 0)),
        guild.get_role(int(cfg.get("winner_role_id", 0) or 0))
    )

async def fetch_channel(guild, channel_id):
    if not channel_id:
        return None
    channel = guild.get_channel(int(channel_id))
    if channel is not None:
        return channel
    try:
        return await bot.fetch_channel(int(channel_id))
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        logger.exception("Could not fetch channel %s in guild %s.", channel_id, guild.id)
        return None

async def fetch_role(guild, role_id):
    if not role_id:
        return None
    role = guild.get_role(int(role_id))
    if role is not None:
        return role
    try:
        roles = await guild.fetch_roles()
        return discord.utils.get(roles, id=int(role_id))
    except discord.HTTPException:
        logger.exception("Could not fetch roles for guild %s.", guild.id)
        return None

async def fetch_member(guild, member_id):
    member = guild.get_member(int(member_id))
    if member is not None:
        return member
    try:
        return await guild.fetch_member(int(member_id))
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None

async def get_bot_member(guild):
    member = guild.me or (guild.get_member(bot.user.id) if bot.user else None)
    if member is None and bot.user:
        try:
            member = await guild.fetch_member(bot.user.id)
        except discord.HTTPException:
            logger.exception("Could not fetch bot member in %s.", guild.name)
    return member

async def refresh_members(guild):
    """Refresh the member cache without ever waiting forever.

    guild.chunk() has no timeout of its own; if the gateway reconnects while a
    request is outstanding it can hang, which would leave an election task
    'running' forever. With the members intent the cache is normally already
    complete, in which case no request is made at all."""
    if getattr(guild, "chunked", False):
        return
    try:
        await asyncio.wait_for(guild.chunk(cache=True), timeout=CHUNK_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.warning("Timed out refreshing the member list in %s; using cached members.", guild.name)
    except discord.HTTPException:
        logger.warning("Could not refresh member list in %s.", guild.name)

def check_winner_role_setup(bot_member, winner_role):
    problems = []
    if bot_member is None:
        return ["Could not find the bot's member information."]
    if winner_role is None:
        return ["The Winner role has not been configured or could not be fetched."]
    if not bot_member.guild_permissions.manage_roles:
        problems.append("The bot is missing Manage Roles permission.")
    if winner_role.is_default():
        problems.append("@everyone cannot be the Winner role.")
    if winner_role.managed:
        problems.append("The Winner role is managed by an integration.")
    if not bot_member.top_role > winner_role:
        problems.append("The bot's highest role must be above the Winner role.")
    if hasattr(winner_role, "is_assignable") and not winner_role.is_assignable():
        problems.append("Discord reports that the Winner role is not assignable.")
    return problems

def channel_permission_problems(channel, me, label):
    """Report channel permissions the bot needs in order to post polls/results."""
    if channel is None or me is None or not hasattr(channel, "permissions_for"):
        return []
    perms = channel.permissions_for(me)
    needed = ("view_channel", "send_messages", "embed_links")
    missing = [name.replace("_", " ") for name in needed if not getattr(perms, name, True)]
    if missing:
        return [f"The bot lacks {', '.join(missing)} permission in the {label}."]
    return []

def election_config_problems(guild, cfg):
    """Everything that would stop a fresh election from running, in plain words."""
    poll, results, candidate, winner = get_configured_items(guild, cfg)
    problems = []
    if poll is None:
        problems.append("The poll channel is not set, or it no longer exists.")
    if results is None:
        problems.append("The results channel is not set, or it no longer exists.")
    if candidate is None:
        problems.append("The Candidate role is not set, or it no longer exists.")
    if winner is None:
        problems.append("The Winner role is not set, or it no longer exists.")
    me = guild.me
    problems += channel_permission_problems(poll, me, "poll channel")
    if results is not None and results is not poll:
        problems += channel_permission_problems(results, me, "results channel")
    return problems

async def notify_owner(message):
    if not OWNER_USER_ID or bot.user is None:
        logger.warning("Owner notification unavailable: OWNER_USER_ID is not configured.")
        return False
    try:
        user = bot.get_user(OWNER_USER_ID) or await bot.fetch_user(OWNER_USER_ID)
        await user.send(message[:1900])
        return True
    except discord.HTTPException:
        logger.exception("Could not DM OWNER_USER_ID.")
        return False


# ============================================================
# POLL VIEW WITH PERSISTED VOTES
# ============================================================

class ElectionView(discord.ui.View):
    def __init__(self, candidates, end_time, round_name, guild_id, stage, votes=None):
        super().__init__(timeout=None)
        self.candidates = {m.id: m for m in candidates}
        self.end_time = end_time
        self.round_name = round_name
        self.guild_id = guild_id
        self.stage = stage
        valid_candidate_ids = set(self.candidates)
        self.votes = {}
        for voter_id, candidate_id in (votes or {}).items():
            try:
                voter_id, candidate_id = int(voter_id), int(candidate_id)
            except (TypeError, ValueError):
                continue
            if candidate_id in valid_candidate_ids:
                self.votes[voter_id] = candidate_id
        self.closed = False
        for member in candidates:
            button = discord.ui.Button(
                label=member.display_name[:80],
                style=discord.ButtonStyle.primary,
                custom_id=f"election_vote_{member.id}"
            )
            button.callback = self.make_callback(member.id)
            self.add_item(button)

    def snapshot(self, channel_id=None, message_id=None):
        old = state_for(self.guild_id) or {}
        return {
            **old,
            "stage": self.stage,
            "round_name": self.round_name,
            "candidate_ids": list(self.candidates.keys()),
            "candidate_names": {str(k): v.display_name for k, v in self.candidates.items()},
            "votes": {str(k): v for k, v in self.votes.items()},
            "end_time": iso_utc(self.end_time),
            "poll_channel_id": channel_id or old.get("poll_channel_id"),
            "poll_message_id": message_id or old.get("poll_message_id"),
            "updated_at": iso_utc(utc_now())
        }

    def persist(self, channel_id=None, message_id=None):
        set_guild_state(self.guild_id, self.snapshot(channel_id, message_id))

    def get_counts(self):
        counts = {candidate_id: 0 for candidate_id in self.candidates}
        for candidate_id in self.votes.values():
            if candidate_id in counts:
                counts[candidate_id] += 1
        return counts

    def get_remaining(self):
        # Fractional seconds: truncating to whole seconds closed polls up to a
        # second early and rejected votes cast in the final second.
        return max(0.0, (self.end_time - utc_now()).total_seconds())

    def get_leaders(self):
        counts = self.get_counts()
        high = max(counts.values(), default=0)
        return [cid for cid, count in counts.items() if count == high and high > 0]

    def make_embed(self):
        counts = self.get_counts()
        ranked = sorted(self.candidates.items(), key=lambda item: (-counts[item[0]], item[1].display_name.casefold()))
        high = max(counts.values(), default=0)
        if high == 0:
            leader = "Waiting for the first vote."
        else:
            names = [m.display_name for cid, m in ranked if counts[cid] == high]
            leader = f"🏆 **{names[0]}** is leading" if len(names) == 1 else "⚖️ **Tie:** " + ", ".join(names)
        total = len(self.votes)
        lines = []
        for cid, member in ranked:
            amount = counts[cid]
            marker = "🟢" if amount == high and amount > 0 else "▫️"
            percent = round(amount / total * 100) if total else 0
            name = discord.utils.escape_markdown(member.display_name)
            lines.append(f"{marker} **{name}** — {amount} ({percent}%)")
        if self.closed:
            status, color, timer = "🔒 VOTING CLOSED", discord.Color.dark_grey(), "Voting has ended."
        else:
            seconds = int(self.get_remaining())
            h, rem = divmod(seconds, 3600)
            m, s = divmod(rem, 60)
            timer = f"⏳ **Time left:** {h}h {m}m" if h else (f"⏳ **Time left:** {m}m {s}s" if m else f"⏳ **Time left:** {s}s")
            status, color = "🟢 VOTING OPEN", discord.Color.gold()
        embed = discord.Embed(
            title=f"🗳️ {self.round_name}",
            description=f"{status}\n\n**Who's winning?**\n{leader}\n\n{timer}\n\n**Choose a candidate below to vote.**\nYou can change your vote before voting closes.",
            color=color
        )
        embed.add_field(name="📊 Current votes", value="\n".join(lines) or "No candidates.", inline=False)
        embed.set_footer(text=f"{total} total vote(s)")
        return embed

    def make_callback(self, candidate_id):
        async def callback(interaction):
            if self.closed or self.get_remaining() <= 0:
                await interaction.response.send_message("Voting has closed.", ephemeral=True)
                return
            if candidate_id not in self.candidates:
                await interaction.response.send_message("This candidate is no longer available.", ephemeral=True)
                return
            previous = self.votes.get(interaction.user.id)
            self.votes[interaction.user.id] = candidate_id

            # Step 1: save the vote. Only a failure HERE rolls the vote back.
            try:
                self.persist(
                    interaction.channel_id,
                    interaction.message.id if interaction.message else None
                )
            except Exception:
                if previous is None:
                    self.votes.pop(interaction.user.id, None)
                else:
                    self.votes[interaction.user.id] = previous
                logger.exception("Vote could not be saved in guild %s.", self.guild_id)
                if not interaction.response.is_done():
                    await interaction.response.send_message("The vote could not be saved. Please try again.", ephemeral=True)
                return

            # Step 2: refresh the message. The vote is already saved, so a
            # failure here (for example an expired interaction) must NOT undo it.
            try:
                await interaction.response.edit_message(embed=self.make_embed(), view=self)
            except Exception:
                logger.exception("Vote saved but the poll message could not be refreshed in guild %s.", self.guild_id)
                try:
                    if not interaction.response.is_done():
                        await interaction.response.send_message("Your vote was saved.", ephemeral=True)
                except Exception:
                    pass
            logger.info(
                "Vote recorded: guild=%s round=%s voter=%s candidate=%s changed=%s",
                self.guild_id, self.round_name, interaction.user.id,
                candidate_id, previous is not None and previous != candidate_id
            )
        return callback


# ============================================================
# MANUAL TIE WINNER VIEW
# ============================================================

class ManualWinnerView(discord.ui.View):
    def __init__(self, guild, tied_candidates):
        super().__init__(timeout=None)
        self.owner_id = guild.owner_id
        self.future = asyncio.get_running_loop().create_future()
        for candidate in tied_candidates:
            button = discord.ui.Button(
                label=candidate.display_name[:80],
                style=discord.ButtonStyle.success,
                custom_id=f"manual_winner_{candidate.id}"
            )
            button.callback = self.make_callback(candidate)
            self.add_item(button)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id and interaction.user.id not in AUTHORIZED_CONFIGURATOR_IDS:
            await interaction.response.send_message("Only the server owner or authorized configurator can select the winner.", ephemeral=True)
            return False
        return True

    def make_callback(self, candidate):
        async def callback(interaction):
            if self.future.done():
                await interaction.response.send_message("A winner has already been selected.", ephemeral=True)
                return
            self.future.set_result(candidate.id)
            for item in self.children:
                item.disabled = True
            await interaction.response.edit_message(
                content=f"✅ {candidate.mention} was selected as the election winner by the server owner.",
                view=self
            )
            self.stop()
        return callback

    async def on_timeout(self):
        if not self.future.done():
            self.future.set_result(None)
        for item in self.children:
            item.disabled = True


async def ask_owner_to_choose(guild, results_channel, tied_candidates):
    view = ManualWinnerView(guild, tied_candidates)
    mentions = ", ".join(member.mention for member in tied_candidates)
    deadline = utc_now() + datetime.timedelta(seconds=MANUAL_WINNER_SECONDS)
    saved = {
        **(state_for(guild.id) or {}),
        "stage": "manual_winner",
        "manual_channel_id": results_channel.id,
        "manual_message_id": None,
        "manual_candidate_ids": [m.id for m in tied_candidates],
        "manual_deadline": iso_utc(deadline)
    }
    set_guild_state(guild.id, saved)
    message = await results_channel.send(
        content="⚖️ **The tie-break poll also ended in a tie!**\n\n"
                f"The tied candidates are: {mentions}\n\n"
                "**Server owner:** Please choose the winner below.",
        view=view
    )
    saved["manual_message_id"] = message.id
    set_guild_state(guild.id, saved)
    try:
        winner_id = await asyncio.wait_for(asyncio.shield(view.future), timeout=MANUAL_WINNER_SECONDS)
    except asyncio.TimeoutError:
        winner_id = None
    if winner_id is None:
        for item in view.children:
            item.disabled = True
        try:
            await message.edit(content="⌛ No winner was selected within 24 hours. No Winner role was changed.", view=view)
        except discord.HTTPException:
            pass
        return None
    return winner_id


# ============================================================
# RESULTS AND IDEMPOTENT ROLE RECONCILIATION
# ============================================================

async def reconcile_winner_role(guild, winner_role, winner, reason):
    """Make `winner` the only holder of the Winner role.

    Returns a list of plain-language problems; an empty list means success.
    Nothing here raises for ordinary Discord failures, so a role problem can
    never prevent the results announcement or leave the election 'active'."""
    bot_member = await get_bot_member(guild)
    errors = check_winner_role_setup(bot_member, winner_role)
    if errors:
        return errors

    await refresh_members(guild)

    # Re-fetch role to avoid relying on stale role cache.
    fresh_role = await fetch_role(guild, winner_role.id)
    if fresh_role is not None:
        winner_role = fresh_role

    for member in list(winner_role.members):
        if member.id != winner.id:
            try:
                await member.remove_roles(winner_role, reason=reason)
            except discord.HTTPException as error:
                errors.append(f"Could not remove the Winner role from {member.display_name}: {error}")
                break

    if not errors:
        winner = await fetch_member(guild, winner.id) or winner
        if winner_role not in winner.roles:
            try:
                await winner.add_roles(winner_role, reason=reason)
            except discord.HTTPException as error:
                errors.append(f"Could not assign the Winner role: {error}")
    return errors


async def announce_results(guild, results_channel, winner_role, view, winner_id=None, manual_selection=False):
    if not view.votes:
        await results_channel.send("No votes were cast. No winner was selected.")
        clear_guild_state(guild.id)
        return
    counts = view.get_counts()
    highest = max(counts.values(), default=0)
    leaders = [cid for cid, amount in counts.items() if amount == highest]
    if winner_id is None:
        if len(leaders) != 1:
            await results_channel.send("⚖️ The election ended in a tie. No winner role was changed.")
            clear_guild_state(guild.id)
            return
        winner_id = leaders[0]

    winner = await fetch_member(guild, winner_id)
    if winner is None:
        await results_channel.send("The winning candidate could not be fetched. No role changes were made.")
        await notify_owner(f"Election in **{guild.name}** ({guild.id}): winner {winner_id} could not be fetched; no roles were changed.")
        clear_guild_state(guild.id)
        return

    # Crash window marker: if the process dies between here and the final
    # clear, startup recovery re-applies the (idempotent) role change.
    current = state_for(guild.id) or {}
    set_guild_state(guild.id, {
        **current, "stage": "finalizing", "winner_id": winner_id,
        "manual_selection": manual_selection,
        "result_votes": {str(k): v for k, v in view.votes.items()},
        "result_candidates": list(view.candidates.keys()),
        "finalization_started_at": iso_utc(utc_now())
    })

    role_errors = await reconcile_winner_role(guild, winner_role, winner, "Won the server election")
    winner = await fetch_member(guild, winner_id) or winner

    description = f"Congratulations to {winner.mention}!\n**Winning votes:** {counts.get(winner_id, 0)}"
    if manual_selection:
        description += "\n\n🧑‍⚖️ **Winner selected by the server owner.**"
    embed = discord.Embed(title="🏆 Election Results", description=description, color=discord.Color.gold())
    lines = []
    for cid, amount in sorted(counts.items(), key=lambda item: -item[1]):
        member = await fetch_member(guild, cid)
        lines.append(f"• **{member.display_name if member else cid}** — {amount} vote(s)")
    embed.add_field(name="Final standings", value="\n".join(lines)[:1024] or "No votes.", inline=False)
    if role_errors:
        detail = "\n".join(f"• {item}" for item in role_errors)
        embed.add_field(
            name="⚠️ Winner role NOT assigned",
            value=("The result above is final, but the Winner role could not be given:\n" + detail)[:1024],
            inline=False
        )
        logger.error("Winner role problem in %s: %s", guild.name, "; ".join(role_errors))
        last_election_errors[guild.id] = {
            "error": "Winner role not assigned: " + "; ".join(role_errors),
            "at": iso_utc(utc_now())
        }
    else:
        winner_role_name = getattr(winner_role, "name", "Winner")
        embed.add_field(name="Winner role", value=f"✅ {winner_role_name} assigned to {winner.mention}", inline=False)

    # Keep finalizing state until send completes. A crash in the tiny window
    # after Discord accepts the message but before clear may cause a duplicate.
    await results_channel.send(embed=embed)
    clear_guild_state(guild.id)
    if role_errors:
        await notify_owner(
            f"Election finished in **{guild.name}** ({guild.id}) and results were posted, "
            "but the Winner role was NOT assigned: " + "; ".join(role_errors)
        )


# ============================================================
# POLL CREATION, RUNNING, AND RECOVERY
# ============================================================

async def run_poll(guild, poll_channel, candidates, duration_seconds, round_name, stage, restored=None):
    if restored:
        end_time = datetime.datetime.fromisoformat(restored["end_time"])
        votes = restored.get("votes", {})
        view = ElectionView(candidates, end_time, round_name, guild.id, stage, votes)
        message = None
        if restored.get("poll_message_id"):
            try:
                message = await poll_channel.fetch_message(int(restored["poll_message_id"]))
            except discord.NotFound:
                message = None
        if message is None:
            # The poll message was deleted. Re-post it (without another
            # @everyone ping) so votes and the deadline are preserved.
            logger.warning("Saved poll message missing in %s; re-posting it.", guild.name)
            message = await poll_channel.send(
                content=f"🗳️ **Election poll restored.**\nVoting closes <t:{int(end_time.timestamp())}:R>.",
                embed=view.make_embed(), view=view
            )
            view.persist(poll_channel.id, message.id)
        else:
            view.closed = False
            bot.add_view(view, message_id=message.id)
        logger.warning("Restored %s poll in %s with %s saved votes.", round_name, guild.name, len(view.votes))
    else:
        pending = state_for(guild.id) or {}
        if stage == "main_poll" and pending.get("stage") == "preparing_main":
            end_time = datetime.datetime.fromisoformat(pending["end_time"])
            poll_nonce = pending.get("poll_nonce")
        else:
            end_time = utc_now() + datetime.timedelta(seconds=duration_seconds)
            poll_nonce = None
        view = ElectionView(candidates, end_time, round_name, guild.id, stage)
        reference_line = f"\nElection reference: `{poll_nonce}`" if poll_nonce else ""
        message = await poll_channel.send(
            content=f"@everyone 🗳️ **Election started!**\nVoting closes <t:{int(end_time.timestamp())}:R>.{reference_line}",
            embed=view.make_embed(), view=view,
            allowed_mentions=discord.AllowedMentions(everyone=True)
        )
        view.persist(poll_channel.id, message.id)
        logger.info("%s started in %s.", round_name, guild.name)

    active_views[guild.id] = view
    active_messages[guild.id] = message

    while view.get_remaining() > 0:
        await asyncio.sleep(min(POLL_REFRESH_SECONDS, max(0.25, view.get_remaining())))
        if view.get_remaining() > 0:
            try:
                await message.edit(embed=view.make_embed(), view=view)
            except Exception:
                # The live countdown is cosmetic; never let it abort an election.
                logger.exception("Could not update poll message in %s.", guild.name)

    view.closed = True
    for item in view.children:
        item.disabled = True
    try:
        await message.edit(embed=view.make_embed(), view=view)
    except Exception:
        logger.exception("Could not close poll message in %s.", guild.name)
    view.stop()
    view.persist(poll_channel.id, message.id)
    return view


async def find_prepared_poll(guild, saved):
    """Look for a poll message that was sent just before a crash, using the
    unique reference marker embedded in it. Returns the message or None.
    Raises if the channel cannot be inspected (so we never guess)."""
    channel_id = saved.get("poll_channel_id")
    nonce = saved.get("poll_nonce")
    if not channel_id or not nonce:
        return None
    channel = await fetch_channel(guild, channel_id)
    if channel is None or not hasattr(channel, "history"):
        raise RuntimeError("Could not inspect the poll channel for an interrupted election start.")
    marker = f"Election reference: `{nonce}`"
    after = None
    try:
        after = datetime.datetime.fromisoformat(saved["started_at"]) - datetime.timedelta(minutes=1)
    except (KeyError, TypeError, ValueError):
        pass
    me_id = bot.user.id if bot.user else (guild.me.id if guild.me else None)
    async for message in channel.history(limit=500, after=after):
        if me_id is not None and message.author.id == me_id and marker in (message.content or ""):
            return message
    return None


async def _run_election_once(guild, duration_seconds, restored_state=None):
    cfg = get_config(guild)
    poll_channel, results_channel, candidate_role, winner_role = get_configured_items(guild, cfg)

    hint = (restored_state or {}).get("stage")
    missing = []
    if results_channel is None:
        missing.append("results channel")
    if winner_role is None:
        missing.append("Winner role")
    if hint not in ("finalizing", "manual_winner") and poll_channel is None:
        missing.append("poll channel")
    if hint in (None, "preparing_main") and candidate_role is None:
        missing.append("Candidate role")
    if missing:
        raise ElectionAbort("Election configuration is incomplete. Missing or deleted: " + ", ".join(missing) + ".")

    try:
        if restored_state and restored_state.get("stage") == "finalizing":
            await recover_finalization(guild, cfg, restored_state)
            return

        if restored_state and restored_state.get("stage") == "manual_winner":
            await recover_manual_selection(guild, cfg, restored_state)
            return

        if restored_state and restored_state.get("stage") == "preparing_main":
            message = await find_prepared_poll(guild, restored_state)
            if message is not None:
                restored_state = dict(restored_state)
                restored_state.update({
                    "stage": "main_poll",
                    "poll_message_id": message.id,
                    "poll_channel_id": message.channel.id,
                    "updated_at": iso_utc(utc_now())
                })
                set_guild_state(guild.id, restored_state)
                logger.warning("Recovered interrupted main poll in %s using message %s.", guild.name, message.id)
            else:
                logger.warning("Interrupted election start in %s never posted a poll; starting it fresh.", guild.name)
                clear_guild_state(guild.id)
                restored_state = None

        await refresh_members(guild)

        if restored_state:
            ids = restored_state.get("candidate_ids", [])
            candidates = []
            for member_id in ids:
                member = await fetch_member(guild, member_id)
                if member and not member.bot:
                    candidates.append(member)
            if not candidates:
                raise ElectionAbort("Saved poll candidates are no longer available.")
            stage = restored_state.get("stage", "main_poll")
            if stage in ("tie_poll", "tie_preparing"):
                # If the bot stopped after recording the tie but before
                # creating the tie-break message, safely create that round.
                poll_view = await run_poll(
                    guild, poll_channel, candidates,
                    cfg["tie_duration_seconds"], "⚖️ Tie-Break Election",
                    "tie_poll",
                    restored=restored_state if stage == "tie_poll" else None
                )
                await finish_tie_round(guild, results_channel, winner_role, poll_view)
                return
            first_view = await run_poll(
                guild, poll_channel, candidates, duration_seconds,
                "Server Election", "main_poll", restored=restored_state
            )
        else:
            candidates = [
                member for member in guild.members
                if candidate_role in member.roles and not member.bot
            ]
            if not candidates:
                await poll_channel.send("⚠️ Election skipped: no members have the Candidate role.")
                clear_guild_state(guild.id)
                return
            if len(candidates) > MAX_CANDIDATES:
                await poll_channel.send(f"⚠️ There are {len(candidates)} candidates. Maximum supported: {MAX_CANDIDATES}.")
                clear_guild_state(guild.id)
                return
            preparation_started = utc_now()
            poll_nonce = uuid.uuid4().hex
            planned_end = preparation_started + datetime.timedelta(seconds=duration_seconds)
            set_guild_state(guild.id, {
                "stage": "preparing_main",
                "duration_seconds": duration_seconds,
                "started_at": iso_utc(preparation_started),
                "poll_nonce": poll_nonce,
                "poll_channel_id": poll_channel.id,
                "candidate_ids": [m.id for m in candidates],
                "candidate_names": {str(m.id): m.display_name for m in candidates},
                "end_time": iso_utc(planned_end)
            })
            first_view = await run_poll(
                guild, poll_channel, candidates, duration_seconds,
                "Server Election", "main_poll"
            )

        if not first_view.votes:
            await results_channel.send("No votes were cast. No winner was selected.")
            clear_guild_state(guild.id)
            return

        leaders = first_view.get_leaders()
        if len(leaders) == 1:
            await announce_results(guild, results_channel, winner_role, first_view)
            return

        tied = [first_view.candidates[cid] for cid in leaders]
        await results_channel.send("⚖️ **The election ended in a tie!**\nA tie-break poll is starting with only the tied candidates.")
        set_guild_state(guild.id, {
            "stage": "tie_preparing",
            "first_votes": {str(k): v for k, v in first_view.votes.items()},
            "first_candidates": list(first_view.candidates.keys()),
            "candidate_ids": [m.id for m in tied],
            "poll_channel_id": poll_channel.id,
            "started_at": iso_utc(utc_now())
        })
        tie_view = await run_poll(
            guild, poll_channel, tied, cfg["tie_duration_seconds"],
            "⚖️ Tie-Break Election", "tie_poll"
        )
        await finish_tie_round(guild, results_channel, winner_role, tie_view)

    except asyncio.CancelledError:
        if guild.id in stop_requests:
            # A person asked for this election to stop: close it out and clear it.
            logger.info("Election stopped by request in %s.", guild.name)
            view = active_views.get(guild.id)
            message = active_messages.get(guild.id)
            if view:
                view.closed = True
                for item in view.children:
                    item.disabled = True
                view.stop()
            if message and view:
                try:
                    await message.edit(embed=view.make_embed(), view=view)
                except discord.HTTPException:
                    pass
            if poll_channel is not None:
                try:
                    await poll_channel.send("🛑 Election stopped. No winner was selected.")
                except Exception:
                    pass
            clear_guild_state(guild.id)
        else:
            # The process is shutting down (Ctrl+C, host stop, loop teardown).
            # The saved state is exactly what restart recovery needs, so keep it.
            logger.warning("Election task in %s cancelled by shutdown; saved state kept for recovery.", guild.name)
        raise
    finally:
        active_views.pop(guild.id, None)
        active_messages.pop(guild.id, None)


async def abandon_election(guild, reason):
    """Terminal cleanup for an election that cannot be completed. Clears the
    saved state (so nothing is left 'active'), tells the server, and tells the
    owner. The state is written to the log first so nothing is lost."""
    saved = state_for(guild.id)
    logger.error(
        "Abandoning election in %s (%s): %s | saved state: %s",
        guild.name, guild.id, reason,
        json.dumps(saved, default=str)[:3500] if saved else "none"
    )
    last_election_errors[guild.id] = {"error": f"Election abandoned: {reason}"[:1500], "at": iso_utc(utc_now())}
    clear_guild_state(guild.id)
    cfg = get_config(guild)
    poll_channel, results_channel, _, _ = get_configured_items(guild, cfg)
    channel = results_channel or poll_channel
    if channel is not None:
        try:
            await channel.send(
                "🚨 **The election could not be completed and was cancelled so the next one can start.**\n"
                f"Reason: {reason}"[:1900]
            )
        except Exception:
            logger.exception("Could not post the election-abandoned notice in %s.", guild.name)
    await notify_owner(f"Election in **{guild.name}** ({guild.id}) was cancelled: {reason}")


async def run_election(guild, duration_seconds, restored_state=None):
    """Supervisor around one election.

    Guarantees: when this coroutine finishes normally the guild's saved state is
    either cleared or deliberately handed back to recovery. Unexpected errors are
    retried from the saved state a bounded number of times, then the election is
    abandoned and cleared, so a failure can never leave a permanent 'active'
    marker. Returns "completed", "abandoned" or "error"."""
    state = restored_state
    attempt = 0
    while True:
        attempt += 1
        try:
            await _run_election_once(guild, duration_seconds, state)
            return "completed"
        except asyncio.CancelledError:
            raise
        except ElectionAbort as error:
            await abandon_election(guild, str(error))
            return "abandoned"
        except Exception as error:
            logger.exception("Unexpected election error in %s (attempt %s/%s).", guild.name, attempt, MAX_ELECTION_ATTEMPTS)
            error_text = f"{type(error).__name__}: {error}"[:1500]
            last_election_errors[guild.id] = {"error": error_text, "at": iso_utc(utc_now())}
            saved = state_for(guild.id)
            if saved is None:
                await notify_owner(f"Election error in **{guild.name}** ({guild.id}); nothing was saved to retry: {error_text}")
                return "error"
            saved["last_error"] = error_text
            saved["last_error_at"] = iso_utc(utc_now())
            saved["recovery_attempts"] = attempt
            try:
                set_guild_state(guild.id, saved)
            except Exception:
                logger.exception("Could not persist election error state in %s.", guild.name)
            if attempt >= MAX_ELECTION_ATTEMPTS:
                await abandon_election(guild, f"It failed {attempt} times in a row. Last error: {error_text}")
                return "abandoned"
            await notify_owner(
                f"Election error in **{guild.name}** ({guild.id}); retrying from saved state "
                f"(attempt {attempt}/{MAX_ELECTION_ATTEMPTS}): {error_text}"
            )
            await asyncio.sleep(RETRY_DELAY_SECONDS * attempt)
            state = state_for(guild.id)
            if state is None:
                return "error"


async def finish_tie_round(guild, results_channel, winner_role, tie_view):
    if not tie_view.votes:
        await results_channel.send("No votes were cast in the tie-break poll. No winner was selected.")
        clear_guild_state(guild.id)
        return
    leaders = tie_view.get_leaders()
    if len(leaders) == 1:
        await announce_results(guild, results_channel, winner_role, tie_view)
        return
    tied = [tie_view.candidates[cid] for cid in leaders]
    winner_id = await ask_owner_to_choose(guild, results_channel, tied)
    if winner_id is None:
        clear_guild_state(guild.id)
        return
    await announce_results(guild, results_channel, winner_role, tie_view, winner_id, True)


async def recover_finalization(guild, cfg, saved):
    results_channel = await fetch_channel(guild, cfg.get("results_channel_id"))
    winner_role = await fetch_role(guild, cfg.get("winner_role_id"))
    if results_channel is None or winner_role is None:
        raise ElectionAbort("Could not resume winner finalization; the results channel or Winner role is unavailable.")
    winner_id = saved.get("winner_id")
    winner = await fetch_member(guild, winner_id) if winner_id else None
    if winner is None:
        raise ElectionAbort(f"Could not recover the winner (user {winner_id}); they may have left the server.")
    errors = await reconcile_winner_role(guild, winner_role, winner, "Recovering interrupted election finalization")
    winner = await fetch_member(guild, winner.id) or winner
    if errors:
        detail = "\n".join(f"• {item}" for item in errors)
        await results_channel.send(
            f"🏆 Election recovery: {winner.mention} is the winner, but the Winner role could not be assigned:\n{detail}"
        )
        await notify_owner(f"Winner-role recovery in **{guild.name}** ({guild.id}) failed: " + "; ".join(errors))
    else:
        await results_channel.send(f"🏆 Election recovery completed. {winner.mention} is the winner and has the Winner role.")
    clear_guild_state(guild.id)


async def recover_manual_selection(guild, cfg, saved):
    results_channel = await fetch_channel(guild, saved.get("manual_channel_id") or cfg.get("results_channel_id"))
    if results_channel is None:
        raise ElectionAbort("Manual winner recovery failed: the results channel is unavailable.")
    deadline = datetime.datetime.fromisoformat(saved["manual_deadline"])
    remaining = max(0, (deadline - utc_now()).total_seconds())
    candidates = []
    for cid in saved.get("manual_candidate_ids", []):
        member = await fetch_member(guild, cid)
        if member:
            candidates.append(member)
    if not candidates:
        raise ElectionAbort("Manual winner recovery failed: the tied candidates are no longer available.")
    if remaining <= 0:
        await results_channel.send("⌛ The 24-hour manual winner-selection period expired during a bot restart. No Winner role was changed.")
        clear_guild_state(guild.id)
        return
    view = ManualWinnerView(guild, candidates)
    message_id = saved.get("manual_message_id")
    try:
        if message_id is None:
            raise ValueError("No saved manual-winner message ID.")
        message = await results_channel.fetch_message(int(message_id))
        bot.add_view(view, message_id=message.id)
    except (discord.HTTPException, TypeError, ValueError):
        message = await results_channel.send("⚖️ **Election recovery:** server owner, please select the winner.", view=view)
        saved["manual_message_id"] = message.id
        set_guild_state(guild.id, saved)
    try:
        winner_id = await asyncio.wait_for(asyncio.shield(view.future), timeout=remaining)
    except asyncio.TimeoutError:
        winner_id = None
    if winner_id is None:
        for item in view.children:
            item.disabled = True
        try:
            await message.edit(content="⌛ Manual winner selection expired. No Winner role was changed.", view=view)
        except discord.HTTPException:
            pass
        clear_guild_state(guild.id)
        return
    # A minimal result view is rebuilt from saved vote/candidate data.
    members = candidates
    votes = {int(k): int(v) for k, v in saved.get("result_votes", saved.get("votes", {})).items()}
    end_time = utc_now()
    recovered_view = ElectionView(members, end_time, "Recovered Tie-Break Election", guild.id, "tie_poll", votes)
    await announce_results(guild, results_channel, await fetch_role(guild, cfg["winner_role_id"]), recovered_view, winner_id, True)


# ============================================================
# LAUNCH / STOP
# ============================================================

def start_election_task(guild, duration_seconds, restored_state=None):
    """Start (or resume) an election task.

    Returns (started, kind, message). kind is one of "started", "running",
    "saved_state" or "config". The message is safe to show to the person who
    asked, so 'already running' is only ever reported when a task really is."""
    current = active_election_tasks.get(guild.id)
    if current and not current.done():
        return False, "running", "An election is already running in this server."

    if restored_state is None:
        saved = state_for(guild.id)
        if saved:
            # A saved election is authoritative; never start a fresh poll over
            # it. It is not running, so tell the truth about that instead of
            # claiming an election is running.
            return False, "saved_state", (
                f"A saved election (stage `{saved.get('stage')}`) exists but is not running. "
                "The bot will try to recover it automatically; if it stays stuck, "
                "an authorized user can discard it with `!resetelection`."
            )
        problems = election_config_problems(guild, get_config(guild))
        if problems:
            return False, "config", "The election cannot start yet:\n" + "\n".join(f"• {p}" for p in problems)

    stop_requests.discard(guild.id)
    task = asyncio.create_task(run_election(guild, duration_seconds, restored_state))
    active_election_tasks[guild.id] = task
    active_election_started[guild.id] = iso_utc(utc_now())

    def cleanup(done):
        if active_election_tasks.get(guild.id) is done:
            active_election_tasks.pop(guild.id, None)
            started = active_election_started.pop(guild.id, None)
            stop_requests.discard(guild.id)
            try:
                if done.cancelled():
                    status = "cancelled"
                elif done.exception() is not None:
                    status = "error"
                else:
                    status = done.result() or "completed"
            except Exception:
                status = "error"
            last_completed_elections[guild.id] = {
                "started_at": started,
                "finished_at": iso_utc(utc_now()),
                "status": status
            }
    task.add_done_callback(cleanup)
    return True, "started", "Election started."

def launch_election(guild, duration_seconds, restored_state=None):
    return start_election_task(guild, duration_seconds, restored_state)[0]

def stop_election(guild):
    task = active_election_tasks.get(guild.id)
    if task and not task.done():
        stop_requests.add(guild.id)
        task.cancel()
        return True
    return False


# ============================================================
# SCHEDULE SETTINGS MODAL
# ============================================================

class ScheduleModal(discord.ui.Modal):
    def __init__(self, cfg):
        super().__init__(title="Election Settings")
        self.interval = discord.ui.TextInput(
            label="Repeat interval (e.g. 14d, 2h, 5m)",
            default=format_time(cfg["interval_seconds"]), max_length=20
        )
        self.duration = discord.ui.TextInput(
            label="Normal voting duration (e.g. 24h, 5m)",
            default=format_time(cfg["duration_seconds"]), max_length=20
        )
        self.tie_duration = discord.ui.TextInput(
            label="Tie-break duration (e.g. 1h, 2m)",
            default=format_time(cfg["tie_duration_seconds"]), max_length=20
        )
        self.start_time = discord.ui.TextInput(
            label="Local start time (e.g. 1:11 PM)",
            default=cfg.get("start_time", DEFAULT_START_TIME), max_length=12
        )
        self.timezone = discord.ui.TextInput(
            label="Timezone (IANA, e.g. America/New_York)",
            default=cfg.get("timezone", DEFAULT_TIMEZONE), max_length=64
        )
        for item in (self.interval, self.duration, self.tie_duration, self.start_time, self.timezone):
            self.add_item(item)

    async def on_submit(self, interaction):
        if not is_config_admin_from_interaction(interaction):
            await interaction.response.send_message("Only the server owner or authorized configurator can change settings.", ephemeral=True)
            return
        cfg = get_config(interaction.guild)
        try:
            interval = parse_time(self.interval.value, "d", 3650 * 86400)
            duration = parse_time(self.duration.value, "h", 8760 * 3600)
            tie_duration = parse_time(self.tie_duration.value, "h", 8760 * 3600)
            timezone_name = self.timezone.value.strip()
            ZoneInfo(timezone_name)
            start_time = parse_start_time(self.start_time.value)
            cfg.update({
                "interval_seconds": interval,
                "duration_seconds": duration,
                "tie_duration_seconds": tie_duration,
                "interval_days": (interval + 86399) // 86400,
                "duration_hours": (duration + 3599) // 3600,
                "tie_duration_hours": (tie_duration + 3599) // 3600,
                "timezone": timezone_name,
                "start_time": start_time
            })
            next_run = compute_next_run(cfg)
            cfg["next_run"] = next_run.isoformat()
            save_config()
            await interaction.response.send_message(
                "✅ Settings saved!\n"
                f"Repeats every **{format_time(interval)}** at **{start_time}** ({timezone_name}).\n"
                f"Normal voting: **{format_time(duration)}**.\n"
                f"Tie-break voting: **{format_time(tie_duration)}**.\n"
                f"Next election: **{next_run.strftime('%b %d, %Y at %I:%M %p %Z')}**.",
                ephemeral=True
            )
        except (ValueError, KeyError) as error:
            await interaction.response.send_message(f"⚠️ {error}", ephemeral=True)


# ============================================================
# CHANNEL AND ROLE SELECTORS
# ============================================================

class PollChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(placeholder="Poll channel", channel_types=[discord.ChannelType.text], min_values=1, max_values=1)
    async def callback(self, interaction):
        if not is_config_admin_from_interaction(interaction):
            await interaction.response.send_message("Only an authorized configurator can change settings.", ephemeral=True); return
        cfg = get_config(interaction.guild); cfg["poll_channel_id"] = self.values[0].id; save_config()
        await interaction.response.send_message(f"✅ Poll channel: {self.values[0].mention}", ephemeral=True)

class ResultsChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(placeholder="Results channel", channel_types=[discord.ChannelType.text], min_values=1, max_values=1)
    async def callback(self, interaction):
        if not is_config_admin_from_interaction(interaction):
            await interaction.response.send_message("Only an authorized configurator can change settings.", ephemeral=True); return
        cfg = get_config(interaction.guild); cfg["results_channel_id"] = self.values[0].id; save_config()
        await interaction.response.send_message(f"✅ Results channel: {self.values[0].mention}", ephemeral=True)

class CandidateRoleSelect(discord.ui.RoleSelect):
    def __init__(self):
        super().__init__(placeholder="Candidate role", min_values=1, max_values=1)
    async def callback(self, interaction):
        if not is_config_admin_from_interaction(interaction):
            await interaction.response.send_message("Only an authorized configurator can change settings.", ephemeral=True); return
        role = self.values[0]
        if role.is_default() or role.managed:
            await interaction.response.send_message("That role cannot be used as the Candidate role.", ephemeral=True); return
        cfg = get_config(interaction.guild); cfg["candidate_role_id"] = role.id; save_config()
        await interaction.response.send_message(f"✅ Candidate role: **{role.name}**", ephemeral=True)

class WinnerRoleSelect(discord.ui.RoleSelect):
    def __init__(self):
        super().__init__(placeholder="Winner role", min_values=1, max_values=1)
    async def callback(self, interaction):
        if not is_config_admin_from_interaction(interaction):
            await interaction.response.send_message("Only an authorized configurator can change settings.", ephemeral=True); return
        role = self.values[0]
        if role.is_default() or role.managed:
            await interaction.response.send_message("That role cannot be used as the Winner role.", ephemeral=True); return
        cfg = get_config(interaction.guild); cfg["winner_role_id"] = role.id; save_config()
        await interaction.response.send_message(f"✅ Winner role: **{role.name}**", ephemeral=True)


# ============================================================
# ADMIN DASHBOARD
# ============================================================

class ElectionDashboard(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)
        self.add_item(PollChannelSelect())
        self.add_item(ResultsChannelSelect())
        self.add_item(CandidateRoleSelect())
        self.add_item(WinnerRoleSelect())

    @discord.ui.button(label="Schedule", style=discord.ButtonStyle.primary, emoji="⏰", row=4)
    async def schedule_button(self, interaction, button):
        if not is_config_admin_from_interaction(interaction):
            await interaction.response.send_message("Only an authorized configurator can use this dashboard.", ephemeral=True); return
        await interaction.response.send_modal(ScheduleModal(get_config(interaction.guild)))

    @discord.ui.button(label="Auto-start", style=discord.ButtonStyle.secondary, emoji="🔁", row=4)
    async def auto_button(self, interaction, button):
        if not is_config_admin_from_interaction(interaction):
            await interaction.response.send_message("Only an authorized configurator can use this dashboard.", ephemeral=True); return
        cfg = get_config(interaction.guild); cfg["auto_start"] = not cfg["auto_start"]; save_config()
        await interaction.response.send_message(f"🔁 Automatic elections are now **{'ON' if cfg['auto_start'] else 'OFF'}**.", ephemeral=True)

    @discord.ui.button(label="Start Election", style=discord.ButtonStyle.success, emoji="▶️", row=4)
    async def start_button(self, interaction, button):
        if not is_config_admin_from_interaction(interaction):
            await interaction.response.send_message("Only an authorized configurator can use this dashboard.", ephemeral=True); return
        cfg = get_config(interaction.guild)
        started, _, message = start_election_task(interaction.guild, cfg["duration_seconds"])
        await interaction.response.send_message("▶️ Election started." if started else message, ephemeral=True)

    @discord.ui.button(label="Stop Election", style=discord.ButtonStyle.danger, emoji="🛑", row=4)
    async def stop_button(self, interaction, button):
        if not is_config_admin_from_interaction(interaction):
            await interaction.response.send_message("Only an authorized configurator can use this dashboard.", ephemeral=True); return
        if stop_election(interaction.guild):
            await interaction.response.send_message("🛑 Election stop requested.", ephemeral=True)
        else:
            await interaction.response.send_message("No election is running in this server.", ephemeral=True)


# ============================================================
# HELP AND CONFIG COMMANDS
# ============================================================

@bot.command(name="help")
async def help_command(ctx):
    embed = discord.Embed(
        title="Election Bot Commands",
        description="Use `!config` to open the election dashboard (authorized users only).",
        color=discord.Color.blurple()
    )
    embed.add_field(name="Commands", value=(
        "`!help` — Show this command list\n"
        "`!config` — Open the configuration dashboard\n"
        "`!startelection` — Start an election\n"
        "`!stopelection` — Stop the active election\n"
        "`!resetelection` — Discard a stuck saved election (only when none is running)\n"
        "`!testpoll` — Run the existing 30-second test election\n"
        "`!testpoll2` — Run an isolated diagnostic poll\n"
        "`!debug` — Full diagnostic report (channels, roles, scheduler, election state)"
    ), inline=False)
    await ctx.send(embed=embed)

@bot.command(name="config")
async def config_command(ctx):
    if not is_config_admin(ctx):
        await ctx.send("Only the server owner or authorized configurator can open the election dashboard.")
        return
    cfg = get_config(ctx.guild)
    next_run = get_next_run(cfg)
    poll, results, candidate, winner = get_configured_items(ctx.guild, cfg)
    task = active_election_tasks.get(ctx.guild.id)
    status = "🟢 Election running" if task and not task.done() else "⚪ No election running"
    embed = discord.Embed(
        title=f"Election Dashboard — {ctx.guild.name}",
        description=(
            f"{status}\n\n"
            f"**Automatic elections:** {'🟢 ON' if cfg['auto_start'] else '🔴 OFF'}\n"
            f"**Repeats:** Every {format_time(cfg['interval_seconds'])}\n"
            f"**Start time:** {cfg.get('start_time', DEFAULT_START_TIME)} ({cfg['timezone']})\n"
            f"**Voting duration:** {format_time(cfg['duration_seconds'])}\n"
            f"**Tie-break duration:** {format_time(cfg['tie_duration_seconds'])}\n"
            f"**Next election:** {next_run.strftime('%b %d, %Y at %I:%M %p %Z')}\n\n"
            f"**Poll channel:** {poll.mention if poll else 'Not set'}\n"
            f"**Results channel:** {results.mention if results else 'Not set'}\n"
            f"**Candidate role:** {candidate.name if candidate else 'Not set'}\n"
            f"**Winner role:** {winner.name if winner else 'Not set'}"
        ), color=discord.Color.blurple()
    )
    await ctx.send(embed=embed, view=ElectionDashboard())


# ============================================================
# COMMAND DIAGNOSTICS
# ============================================================

@bot.before_invoke
async def log_command_invocation(ctx):
    logger.info(
        "Command invoked: %s by %s (%s) in guild=%s channel=%s",
        ctx.command, getattr(ctx.author, "name", "?"), getattr(ctx.author, "id", "?"),
        getattr(ctx.guild, "id", None), getattr(ctx.channel, "id", None)
    )

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    original = getattr(error, "original", error)
    logger.error(
        "Command %s failed for user %s in guild %s: %s: %s",
        ctx.command, getattr(ctx.author, "id", "?"), getattr(ctx.guild, "id", None),
        type(original).__name__, original, exc_info=original
    )


# ============================================================
# EXISTING AND NEW COMMANDS
# ============================================================

@bot.command()
async def testpoll(ctx):
    if not is_config_admin(ctx):
        return
    started, _, message = start_election_task(ctx.guild, 30)
    await ctx.send("🧪 Started a 30-second test election." if started else message)

@bot.command()
async def testpoll2(ctx):
    """Independent 30-second diagnostic poll; never changes roles or election state."""
    if not is_config_admin(ctx):
        return
    cfg = get_config(ctx.guild)
    poll_channel, _, candidate_role, _ = get_configured_items(ctx.guild, cfg)
    if poll_channel is None or candidate_role is None:
        await ctx.send("Configure the poll channel and Candidate role first.")
        return
    await refresh_members(ctx.guild)
    candidates = [m for m in ctx.guild.members if candidate_role in m.roles and not m.bot]
    if not candidates:
        await ctx.send("No members currently have the Candidate role.")
        return
    if len(candidates) > MAX_CANDIDATES:
        await ctx.send(f"Too many candidates ({len(candidates)}); maximum is {MAX_CANDIDATES}.")
        return

    started = utc_now()
    events = []
    votes = {}
    closed = False

    class DiagnosticView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)
            for member in candidates:
                button = discord.ui.Button(label=member.display_name[:80], style=discord.ButtonStyle.primary, custom_id=f"testpoll2_{ctx.guild.id}_{member.id}")
                button.callback = self.make_callback(member.id)
                self.add_item(button)
        def make_callback(self, candidate_id):
            async def callback(interaction):
                timestamp = utc_now().isoformat()
                if closed:
                    events.append(f"{timestamp} | rejected late vote | user={interaction.user.id}")
                    await interaction.response.send_message("Diagnostic poll is closed.", ephemeral=True)
                    return
                old = votes.get(interaction.user.id)
                votes[interaction.user.id] = candidate_id
                events.append(f"{timestamp} | vote | voter={interaction.user.id} candidate={candidate_id} changed={old is not None and old != candidate_id}")
                try:
                    counts = {m.id: 0 for m in candidates}
                    for cid in votes.values():
                        counts[cid] = counts.get(cid, 0) + 1
                    desc = "\n".join(f"**{discord.utils.escape_markdown(m.display_name)}** — {counts[m.id]}" for m in candidates)
                    await interaction.response.edit_message(embed=discord.Embed(title="🧪 Diagnostic Test Poll", description=desc), view=self)
                except Exception as error:
                    events.append(f"{utc_now().isoformat()} | callback error | {type(error).__name__}: {error}")
                    logger.exception("testpoll2 callback error")
                    if not interaction.response.is_done():
                        await interaction.response.send_message("Vote interaction failed.", ephemeral=True)
            return callback

    view = DiagnosticView()
    try:
        message = await poll_channel.send(
            content=f"🧪 **Isolated diagnostic poll requested by {ctx.author.mention}.** Voting lasts 30 seconds. This does not affect the real election.",
            embed=discord.Embed(title="🧪 Diagnostic Test Poll", description="No votes yet."),
            view=view,
            allowed_mentions=discord.AllowedMentions(users=True)
        )
        events.append(f"{utc_now().isoformat()} | poll message sent | channel={poll_channel.id} message={message.id}")
    except Exception as error:
        await ctx.send(f"Could not send diagnostic poll: {type(error).__name__}")
        return

    await ctx.send("🧪 Diagnostic poll started. I'll DM you its report when it finishes.")
    await asyncio.sleep(30)
    closed = True
    for item in view.children:
        item.disabled = True
    try:
        counts = {m.id: 0 for m in candidates}
        for cid in votes.values():
            counts[cid] = counts.get(cid, 0) + 1
        desc = "\n".join(f"**{discord.utils.escape_markdown(m.display_name)}** — {counts[m.id]}" for m in candidates)
        await message.edit(content="🧪 Diagnostic poll finished.", embed=discord.Embed(title="🧪 Diagnostic Test Poll — Closed", description=desc), view=view)
        events.append(f"{utc_now().isoformat()} | poll closed and message edited")
    except Exception as error:
        events.append(f"{utc_now().isoformat()} | close/edit error | {type(error).__name__}: {error}")
        logger.exception("testpoll2 close error")
    view.stop()
    elapsed = (utc_now() - started).total_seconds()
    report = [
        "ELECTION BOT DIAGNOSTIC REPORT",
        f"Server: {ctx.guild.name} ({ctx.guild.id})",
        f"Requester: {ctx.author} ({ctx.author.id})",
        f"Started: {started.isoformat()}",
        f"Finished: {utc_now().isoformat()}",
        f"Elapsed seconds: {elapsed:.2f}",
        f"Poll channel/message: {poll_channel.id}/{message.id}",
        f"Candidates: {len(candidates)}",
        f"Unique voters: {len(votes)}",
        f"Vote changes: {sum(1 for line in events if 'changed=True' in line)}",
        "",
        "EVENT LOG:",
        *events
    ]
    report_text = "\n".join(report)
    try:
        await ctx.author.send(report_text[:1900])
        await ctx.author.send(file=discord.File(
            fp=io.BytesIO(report_text.encode("utf-8")),
            filename=f"testpoll2-{ctx.guild.id}.txt"
        ))
    except discord.HTTPException:
        logger.warning("Could not DM testpoll2 report to requester %s.", ctx.author.id)
        await ctx.send("The diagnostic finished, but I couldn't DM the report. Check your Discord DM privacy settings.")

@bot.command(name="egg")
async def egg_command(ctx):
    art = r"""```text
                                ████████
                              ██        ██
                            ██▒▒▒▒        ██
                          ██▒▒▒▒▒▒      ▒▒▒▒██
                          ██▒▒▒▒▒▒      ▒▒▒▒██
                        ██  ▒▒▒▒        ▒▒▒▒▒▒██
                        ██                ▒▒▒▒██
                      ██▒▒      ▒▒▒▒▒▒          ██
                      ██      ▒▒▒▒▒▒▒▒▒▒        ██
                      ██      ▒▒▒▒▒▒▒▒▒▒    ▒▒▒▒██
                      ██▒▒▒▒  ▒▒▒▒▒▒▒▒▒▒  ▒▒▒▒▒▒██
                        ██▒▒▒▒  ▒▒▒▒▒▒    ▒▒▒▒██
                        ██▒▒▒▒            ▒▒▒▒██
                          ██▒▒              ██
                            ████        ████
                                ████████
```
🥚 You found the secret egg!"""
    await ctx.send(art)

@bot.command()
async def startelection(ctx):
    if not is_config_admin(ctx):
        return
    cfg = get_config(ctx.guild)
    started, _, message = start_election_task(ctx.guild, cfg["duration_seconds"])
    await ctx.send("▶️ Election started." if started else message)

@bot.command()
async def stopelection(ctx):
    if not is_config_admin(ctx):
        return
    if stop_election(ctx.guild):
        await ctx.send("🛑 Election stop requested.")
    else:
        await ctx.send("No election is running in this server.")

@bot.command()
async def resetelection(ctx):
    """Discard a saved election that is not running (stuck/stale state)."""
    if not is_config_admin(ctx):
        return
    task = active_election_tasks.get(ctx.guild.id)
    if task and not task.done():
        await ctx.send("An election is actually running right now. Use `!stopelection` to stop it first.")
        return
    saved = state_for(ctx.guild.id)
    if not saved:
        await ctx.send("There is no saved election state to reset in this server.")
        return
    logger.warning("!resetelection by %s in guild %s discarding state: %s", ctx.author.id, ctx.guild.id, json.dumps(saved, default=str)[:3500])
    clear_guild_state(ctx.guild.id)
    await ctx.send(f"🧹 Discarded the saved election (stage `{saved.get('stage')}`). A new election can be started now.")


# ============================================================
# DEBUG REPORT
# ============================================================

def split_message(text, limit=1900):
    """Split text into Discord-sized chunks on line boundaries."""
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or [""]

def age_text(iso_value):
    try:
        delta = utc_now() - datetime.datetime.fromisoformat(iso_value)
        return format_time(max(0, delta.total_seconds())) + " ago"
    except (TypeError, ValueError):
        return "unknown"

def stale_state_reason(guild_id):
    """Describe any mismatch between the saved state and the running task."""
    saved = state_for(guild_id)
    task = active_election_tasks.get(guild_id)
    running = bool(task and not task.done())
    if saved and not running:
        return (f"⚠️ STALE: saved stage `{saved.get('stage')}` exists but no election task is running. "
                "The scheduler will try to recover it; if this persists use `!resetelection`.")
    if saved and running and saved.get("stage") in ("main_poll", "tie_poll"):
        try:
            overdue = (utc_now() - datetime.datetime.fromisoformat(saved["end_time"])).total_seconds()
            if overdue > 120:
                return f"⚠️ Poll deadline passed {format_time(overdue)} ago but the task is still running."
        except (KeyError, TypeError, ValueError):
            pass
    if running and not saved:
        return "ℹ️ A task is running but nothing is saved yet (normal for the first moments of a start)."
    return None

async def build_debug_report(guild, requester):
    cfg = get_config(guild)
    poll, results, candidate, winner = get_configured_items(guild, cfg)
    bot_member = await get_bot_member(guild)
    role_errors = check_winner_role_setup(bot_member, winner)
    next_run = get_next_run(cfg)
    task = active_election_tasks.get(guild.id)
    task_running = bool(task and not task.done())
    saved = state_for(guild.id) or {}
    active_message = active_messages.get(guild.id)
    latency = getattr(bot, "latency", None)
    latency_text = "n/a" if latency is None or latency != latency else f"{latency * 1000:.0f} ms"
    scheduler_running = scheduled_election.is_running()
    stale = stale_state_reason(guild.id)

    def mark(ok):
        return "✅" if ok else "❌"

    lines = [
        "**🛠️ Election Man — Debug Report**",
        f"Generated {iso_utc(utc_now())} for {requester} ({requester.id})",
        "",
        "**Bot**",
        f"• Status: {'🟢 online and ready' if bot.is_ready() else '🟠 connected but not ready'}"
        f"{' (CLOSED)' if bot.is_closed() else ''}",
        f"• Gateway latency: {latency_text} • Servers: {len(bot.guilds)}",
        f"• Process ID: {os.getpid()}",
        f"• Started: {iso_utc(BOT_STARTED_AT)} (uptime {format_time((utc_now() - BOT_STARTED_AT).total_seconds())})",
        f"• Last gateway disconnect: {iso_utc(last_disconnect_at) if last_disconnect_at else 'none since start'}",
        f"• Owner notifications: {'configured' if OWNER_USER_ID else 'NOT configured (set OWNER_USER_ID)'}",
        f"• State file: {STATE_FILE}",
        "",
        f"**Server:** {guild.name} ({guild.id}) • owner id {guild.owner_id}",
        "",
        "**Configuration**",
        f"• Poll channel: {poll.mention if poll else '❌ missing or inaccessible'}",
        f"• Results channel: {results.mention if results else '❌ missing or inaccessible'}",
        f"• Candidate role: {candidate.name if candidate else '❌ missing'}",
        f"• Winner role: {winner.name if winner else '❌ missing'}",
        f"• Automatic elections: {'ON' if cfg.get('auto_start', True) else 'OFF'} • "
        f"every {format_time(cfg.get('interval_seconds', DEFAULT_INTERVAL_DAYS * 86400))} at "
        f"{cfg.get('start_time', DEFAULT_START_TIME)} ({cfg.get('timezone', DEFAULT_TIMEZONE)})",
        f"• Voting {format_time(cfg.get('duration_seconds', DEFAULT_DURATION_HOURS * 3600))} • "
        f"tie-break {format_time(cfg.get('tie_duration_seconds', DEFAULT_TIE_DURATION_HOURS * 3600))}",
        f"• Next scheduled election: {next_run.strftime('%A, %B %d at %I:%M %p %Z')}",
    ]
    for problem in election_config_problems(guild, cfg):
        lines.append(f"• ❌ {problem}")

    lines += [
        "",
        "**Winner role check**",
        f"• Bot member found: {mark(bot_member is not None)}"
        + (f" ({bot_member.display_name})" if bot_member else ""),
        f"• Manage Roles: {mark(bool(bot_member and bot_member.guild_permissions.manage_roles))}",
        f"• Hierarchy (bot's top role above Winner role): "
        f"{mark(bool(bot_member and winner and bot_member.top_role > winner))}",
    ]
    if role_errors:
        lines += [f"• ❌ {e}" for e in role_errors]
    else:
        lines.append("• ✅ No role problems detected")

    lines += [
        "",
        "**Election state**",
        f"• Election task: {'🟢 running' if task_running else '⚪ idle'}"
        + (f" (since {active_election_started.get(guild.id, '?')})" if task_running else ""),
        f"• Scheduler: {'🟢 running' if scheduler_running else '🔴 NOT running'}"
        + (f" • last tick {age_text(iso_utc(last_scheduler_tick))}" if last_scheduler_tick else "")
        + (f" • last scheduler error: {last_scheduler_error}" if last_scheduler_error else ""),
        f"• Saved stage: {saved.get('stage', 'none')}",
        f"• Active poll message ID: {active_message.id if active_message else saved.get('poll_message_id', 'none')}",
        f"• Saved votes: {len(saved.get('votes', {}))}" if saved else "• Saved votes: n/a",
        f"• Stale-state check: {stale or '✅ no stale state'}",
        f"• Last completion: {last_completed_elections.get(guild.id, 'none since start')}",
        f"• Last recorded error: {last_election_errors.get(guild.id) or saved.get('last_error') or 'none'}",
    ]
    return "\n".join(lines)

async def deliver_report(ctx, text):
    """Send a multi-message plain-text report. If the bot cannot speak in this
    channel, fall back to a DM to the requester, then to OWNER_USER_ID."""
    chunks = split_message(text)
    try:
        for chunk in chunks:
            await ctx.send(chunk, allowed_mentions=discord.AllowedMentions.none())
        return "channel"
    except discord.HTTPException:
        logger.exception("Could not send the report in channel %s; trying DM fallback.", getattr(ctx.channel, "id", None))
    targets = [ctx.author]
    if OWNER_USER_ID and OWNER_USER_ID != ctx.author.id and bot.user is not None:
        try:
            targets.append(bot.get_user(OWNER_USER_ID) or await bot.fetch_user(OWNER_USER_ID))
        except discord.HTTPException:
            pass
    for target in targets:
        try:
            for chunk in chunks:
                await target.send(chunk)
            return f"dm:{target.id}"
        except discord.HTTPException:
            logger.exception("DM fallback to %s failed.", getattr(target, "id", "?"))
    return "failed"

@bot.command(name="debug")
async def debug(ctx):
    """Show election configuration, permissions, scheduler, and task diagnostics."""
    logger.info("!debug handler entered (user=%s guild=%s).", ctx.author.id, getattr(ctx.guild, "id", None))
    if ctx.guild is None:
        await deliver_report(ctx, "`!debug` must be used inside a Discord server.")
        return
    if not is_config_admin(ctx):
        await deliver_report(ctx, "Only the server owner or authorized configurator can use `!debug`.")
        logger.warning("Unauthorized !debug attempt by %s in guild %s.", ctx.author.id, ctx.guild.id)
        return
    try:
        report = await build_debug_report(ctx.guild, ctx.author)
    except Exception as error:
        logger.exception("!debug failed to build its report in guild %s.", ctx.guild.id)
        report = (f"⚠️ `!debug` hit an error while collecting data: `{type(error).__name__}: {str(error)[:300]}`.\n"
                  "The full traceback is in the bot logs.")
    outcome = await deliver_report(ctx, report)
    logger.info("!debug report delivered via %s for guild %s.", outcome, ctx.guild.id)
    if outcome.startswith("dm:"):
        logger.warning("!debug could not post in the channel; report was sent by DM.")


# ============================================================
# SCHEDULER
# ============================================================

async def process_guild_schedule(guild):
    """One scheduler pass for one server. Errors here affect only this server."""
    cfg = get_config(guild)
    task = active_election_tasks.get(guild.id)
    running = bool(task and not task.done())

    # Self-heal: a saved election with no running task is never left sitting.
    saved = state_for(guild.id)
    if saved and not running:
        await recover_guild_election(guild, saved)
        return

    if not cfg["auto_start"]:
        return
    next_run = get_next_run(cfg)
    if utc_now() < next_run.astimezone(UTC):
        due_while_running.discard(guild.id)
        return

    if running:
        if guild.id not in due_while_running:
            due_while_running.add(guild.id)
            logger.warning("Scheduled time reached in %s while an election is running; will start after it finishes.", guild.name)
        return

    started, kind, message = start_election_task(guild, cfg["duration_seconds"])
    due_while_running.discard(guild.id)
    if started:
        schedule_next_run(cfg)
        logger.info("Scheduled election launched in %s.", guild.name)
    elif kind == "config":
        # Skip this slot instead of retrying every five seconds forever.
        schedule_next_run(cfg)
        logger.error("Scheduled election skipped in %s: %s", guild.name, message)
        await notify_owner(f"Scheduled election was skipped in **{guild.name}** ({guild.id}). {message}")
    else:
        logger.warning("Scheduled election not started in %s: %s", guild.name, message)


@tasks.loop(seconds=5)
async def scheduled_election():
    global last_scheduler_tick, last_scheduler_error
    last_scheduler_tick = utc_now()
    for guild in list(bot.guilds):
        # One broken server must never stop the others from being scheduled.
        try:
            await process_guild_schedule(guild)
        except Exception as error:
            last_scheduler_error = f"{guild.id}: {type(error).__name__}: {error}"[:300]
            logger.exception("Scheduler error in guild %s.", getattr(guild, "id", "?"))

@scheduled_election.before_loop
async def before_scheduled_election():
    await bot.wait_until_ready()


# ============================================================
# STARTUP RECOVERY AND CONNECTION NOTIFICATIONS
# ============================================================

RECOVERABLE_STAGES = ("preparing_main", "main_poll", "tie_poll", "tie_preparing", "manual_winner", "finalizing")

async def recover_guild_election(guild, saved):
    """Resume or discard one server's saved election. Never leaves it dangling."""
    stage = saved.get("stage")
    if stage not in RECOVERABLE_STAGES:
        await abandon_election(guild, f"Unrecognized saved election stage {stage!r}.")
        return False
    await notify_owner(
        f"⚠️ An interrupted election was detected in **{guild.name}** ({guild.id}). "
        f"Stage: **{stage}**. Attempting recovery."
    )
    duration = int(saved.get("duration_seconds") or get_config(guild)["duration_seconds"])
    started, _, message = start_election_task(guild, duration, restored_state=saved)
    if started:
        logger.warning("Recovery task started for guild %s at stage %s.", guild.id, stage)
    else:
        logger.error("Could not start recovery task for guild %s: %s", guild.id, message)
    return started

async def recover_preparing_main(guild, saved):
    """Recover an election that died while its first poll was being posted.
    The recovery task looks for the already-sent poll (by its unique marker)
    and adopts it instead of creating a duplicate."""
    return await recover_guild_election(guild, saved)

async def recover_saved_elections():
    global recovery_checked
    if recovery_checked:
        return
    recovery_checked = True
    pending = list(election_state.get("guilds", {}).items())
    for guild_id, saved in pending:
        guild = bot.get_guild(int(guild_id))
        if guild is None:
            logger.warning("Saved election belongs to unavailable guild %s; the scheduler will retry.", guild_id)
            continue
        task = active_election_tasks.get(guild.id)
        if task and not task.done():
            continue
        await recover_guild_election(guild, saved)

@bot.event
async def on_disconnect():
    global last_disconnect_at
    last_disconnect_at = utc_now()

@bot.event
async def on_resumed():
    global last_disconnect_at
    if last_disconnect_at:
        elapsed = (utc_now() - last_disconnect_at).total_seconds()
        if elapsed >= 60:
            await notify_owner(f"ℹ️ The bot reconnected after a Discord gateway interruption lasting about {int(elapsed)} seconds.")
        last_disconnect_at = None

@bot.event
async def on_guild_join(guild):
    get_config(guild)
    logger.info("Joined server %s (%s).", guild.name, guild.id)

@bot.event
async def on_guild_remove(guild):
    logger.info("Removed from server %s (%s). Configuration retained.", guild.name, guild.id)

@bot.event
async def on_ready():
    logger.info("Logged in as %s (ID: %s)", bot.user, bot.user.id)
    logger.info("Connected to %s server(s).", len(bot.guilds))
    for guild in bot.guilds:
        get_config(guild)
    await recover_saved_elections()
    if not scheduled_election.is_running():
        scheduled_election.start()
        logger.info("Election scheduler started.")


# ============================================================
# START
# ============================================================

if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("The TOKEN environment variable is required to start the bot.")
    keep_alive()
    bot.run(TOKEN)
