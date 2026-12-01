import os
import re
import json
import shutil
import tempfile
import asyncio
import logging
import datetime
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
    "scheduled_overlap_behavior": "wait",
    "pending_scheduled_run": None,
    "skip_next_election": False,
}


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
    """Return the next start-time anchor; later runs follow the repeat interval."""
    tz = get_timezone(cfg)
    after = after or datetime.datetime.now(tz)
    if after.tzinfo is None:
        after = after.replace(tzinfo=tz)
    else:
        after = after.astimezone(tz)

    try:
        hour, minute = map(int, cfg.get("start_time", DEFAULT_START_TIME).split(":"))
        start_clock = datetime.time(hour, minute)
    except (ValueError, TypeError):
        cfg["start_time"] = DEFAULT_START_TIME
        start_clock = datetime.time(12, 0)

    candidate = datetime.datetime.combine(after.date(), start_clock, tzinfo=tz)
    if candidate <= after:
        candidate = datetime.datetime.combine(
            after.date() + datetime.timedelta(days=1), start_clock, tzinfo=tz
        )
    return candidate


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


def schedule_next_run(cfg, previous_run=None):
    """Advance from the scheduled occurrence, skipping missed slots efficiently."""
    current = previous_run or get_next_run(cfg)
    tz = get_timezone(cfg)
    current = current.astimezone(tz)
    now = datetime.datetime.now(tz)
    interval = max(1, int(cfg.get("interval_seconds", DEFAULT_INTERVAL_DAYS * 86400)))

    if interval >= 86400 and interval % 86400 == 0:
        days = interval // 86400
        first_candidate = make_scheduled_datetime(cfg, current.date() + datetime.timedelta(days=days))
        if first_candidate <= now:
            missed_days = (now.date() - first_candidate.date()).days
            steps = max(1, missed_days // days + 1)
            first_candidate = make_scheduled_datetime(
                cfg, first_candidate.date() + datetime.timedelta(days=steps * days)
            )
        candidate = first_candidate
        # Protect against unusual timezone/DST boundary behavior.
        while candidate <= now:
            candidate = make_scheduled_datetime(cfg, candidate.date() + datetime.timedelta(days=days))
    else:
        elapsed = max(0.0, (now - current).total_seconds())
        steps = max(1, int(elapsed // interval) + 1)
        candidate = current + datetime.timedelta(seconds=steps * interval)

    cfg["next_run"] = candidate.isoformat()
    save_config()
    return candidate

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
    election_state["guilds"].pop(str(guild_id), None)
    save_state()

def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)

def iso_utc(value):
    return value.astimezone(datetime.timezone.utc).isoformat()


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
manual_stop_requests = set()
active_views = {}
active_messages = {}
recovery_checked = False
last_disconnect_at = None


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
        return max(0, int((self.end_time - utc_now()).total_seconds()))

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
            seconds = self.get_remaining()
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
            try:
                self.persist(
                    interaction.channel_id,
                    interaction.message.id if interaction.message else None
                )
                await interaction.response.edit_message(embed=self.make_embed(), view=self)
                logger.info(
                    "Vote recorded: guild=%s round=%s voter=%s candidate=%s changed=%s",
                    self.guild_id, self.round_name, interaction.user.id,
                    candidate_id, previous is not None and previous != candidate_id
                )
            except Exception:
                if previous is None:
                    self.votes.pop(interaction.user.id, None)
                else:
                    self.votes[interaction.user.id] = previous
                logger.exception("Vote callback failed in guild %s.", self.guild_id)
                if not interaction.response.is_done():
                    await interaction.response.send_message("The vote could not be saved. Please try again.", ephemeral=True)
        return callback


# ============================================================
# MANUAL TIE WINNER VIEW
# ============================================================

class ManualWinnerView(discord.ui.View):
    def __init__(self, guild, tied_candidates):
        super().__init__(timeout=86400)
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
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the server owner can select the winner.", ephemeral=True)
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
    message = await results_channel.send(
        content="⚖️ **The tie-break poll also ended in a tie!**\n\n"
                f"The tied candidates are: {mentions}\n\n"
                "**Server owner:** Please choose the winner below.",
        view=view
    )
    set_guild_state(guild.id, {
        **(state_for(guild.id) or {}),
        "stage": "manual_winner",
        "manual_channel_id": results_channel.id,
        "manual_message_id": message.id,
        "manual_candidate_ids": [m.id for m in tied_candidates],
        "manual_deadline": iso_utc(utc_now() + datetime.timedelta(hours=24))
    })
    try:
        winner_id = await asyncio.wait_for(asyncio.shield(view.future), timeout=86400)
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

async def announce_results(guild, results_channel, winner_role, view, winner_id=None, manual_selection=False):
    if not view.votes:
        await results_channel.send("No votes were cast. No winner was selected.")
        return
    counts = view.get_counts()
    highest = max(counts.values(), default=0)
    leaders = [cid for cid, amount in counts.items() if amount == highest]
    if winner_id is None:
        if len(leaders) != 1:
            await results_channel.send("⚖️ The election ended in a tie. No winner role was changed.")
            return
        winner_id = leaders[0]

    winner = await fetch_member(guild, winner_id)
    if winner is None:
        await results_channel.send("The winning candidate could not be fetched. No role changes were made.")
        return
    bot_member = await get_bot_member(guild)
    errors = check_winner_role_setup(bot_member, winner_role)
    if errors:
        await results_channel.send("⚠️ **Could not change the Winner role.**\n\n" + "\n".join(f"• {e}" for e in errors))
        logger.error("Winner role setup problem in %s: %s", guild.name, "; ".join(errors))
        return

    # Persist the intended winner before changing roles so a restart can
    # retry the role reconciliation safely.
    current = state_for(guild.id) or {}
    set_guild_state(guild.id, {
        **current, "stage": "finalizing", "winner_id": winner_id,
        "manual_selection": manual_selection,
        "result_votes": {str(k): v for k, v in view.votes.items()},
        "result_candidates": list(view.candidates.keys())
    })

    try:
        await guild.chunk(cache=True)
    except discord.HTTPException:
        logger.warning("Could not refresh member list in %s.", guild.name)

    # Re-fetch role to avoid relying on stale role cache.
    fresh_role = await fetch_role(guild, winner_role.id)
    if fresh_role is not None:
        winner_role = fresh_role

    for member in list(winner_role.members):
        if member.id != winner.id:
            try:
                await member.remove_roles(winner_role, reason="Election winner changed")
            except discord.HTTPException as error:
                errors.append(f"Could not remove role from {member.display_name}: {error}")
                break

    if not errors:
        winner = await fetch_member(guild, winner_id) or winner
        if winner_role not in winner.roles:
            try:
                await winner.add_roles(winner_role, reason="Won the server election")
            except discord.HTTPException as error:
                errors.append(f"Could not assign Winner role: {error}")

    if errors:
        details = "\n".join(f"• {item}" for item in errors)
        await results_channel.send(
            "⚠️ **Winner-role reconciliation failed.** The election remains saved so the role changes can be retried.\n" + details
        )
        await notify_owner(
            f"Winner-role reconciliation failed in **{guild.name}** ({guild.id}); election state was retained: " + "; ".join(errors)
        )
        return

    description = f"Congratulations to {winner.mention}!\n**Winning votes:** {counts.get(winner_id, 0)}"
    if manual_selection:
        description += "\n\n🧑‍⚖️ **Winner selected by the server owner.**"
    embed = discord.Embed(title="🏆 Election Results", description=description, color=discord.Color.gold())
    lines = []
    for cid, amount in sorted(counts.items(), key=lambda item: -item[1]):
        member = await fetch_member(guild, cid)
        lines.append(f"• **{member.display_name if member else cid}** — {amount} vote(s)")
    embed.add_field(name="Final standings", value="\n".join(lines)[:1024] or "No votes.", inline=False)
    if errors:
        embed.add_field(name="⚠️ Role assignment warning", value="\n".join(errors)[:1024], inline=False)
    else:
        embed.add_field(name="Winner role", value=f"✅ {winner_role.name} assigned to {winner.mention}", inline=False)

    # Keep finalizing state until send completes. A crash in the tiny window
    # after Discord accepts the message but before clear may cause a duplicate.
    await results_channel.send(embed=embed)
    clear_guild_state(guild.id)


# ============================================================
# POLL CREATION, RUNNING, AND RECOVERY
# ============================================================

async def run_poll(guild, poll_channel, candidates, duration_seconds, round_name, stage, restored=None):
    if restored:
        end_time = datetime.datetime.fromisoformat(restored["end_time"])
        votes = restored.get("votes", {})
        view = ElectionView(candidates, end_time, round_name, guild.id, stage, votes)
        message = await poll_channel.fetch_message(int(restored["poll_message_id"]))
        view.closed = False
        bot.add_view(view, message_id=message.id)
        logger.warning("Restored %s poll in %s with %s saved votes.", round_name, guild.name, len(view.votes))
    else:
        end_time = utc_now() + datetime.timedelta(seconds=duration_seconds)
        view = ElectionView(candidates, end_time, round_name, guild.id, stage)
        message = await poll_channel.send(
            content=f"@everyone 🗳️ **Election started!**\nVoting closes <t:{int(end_time.timestamp())}:R>.",
            embed=view.make_embed(), view=view,
            allowed_mentions=discord.AllowedMentions(everyone=True)
        )
        view.persist(poll_channel.id, message.id)
        logger.info("%s started in %s.", round_name, guild.name)

    active_views[guild.id] = view
    active_messages[guild.id] = message

    while view.get_remaining() > 0:
        await asyncio.sleep(min(30, max(1, view.get_remaining())))
        if view.get_remaining() > 0:
            try:
                await message.edit(embed=view.make_embed(), view=view)
            except discord.HTTPException:
                logger.exception("Could not update poll message in %s.", guild.name)

    view.closed = True
    for item in view.children:
        item.disabled = True
    try:
        await message.edit(embed=view.make_embed(), view=view)
    except discord.HTTPException:
        logger.exception("Could not close poll message in %s.", guild.name)
    view.stop()
    view.persist(poll_channel.id, message.id)
    return view


async def run_election(guild, duration_seconds, restored_state=None):
    cfg = get_config(guild)
    poll_channel, results_channel, candidate_role, winner_role = get_configured_items(guild, cfg)
    if not all((poll_channel, results_channel, candidate_role, winner_role)):
        logger.error("Election configuration is incomplete for %s.", guild.name)
        await notify_owner(
            f"Election in **{guild.name}** cannot continue because its channel/role configuration is incomplete. "
            "Any saved election state has been retained."
        )
        return

    try:
        if restored_state and restored_state.get("stage") == "finalizing":
            await recover_finalization(guild, cfg, restored_state)
            return

        if restored_state and restored_state.get("stage") == "manual_winner":
            await recover_manual_selection(guild, cfg, restored_state)
            return

        try:
            await guild.chunk(cache=True)
        except discord.HTTPException:
            pass

        if restored_state:
            ids = restored_state.get("candidate_ids", [])
            candidates = []
            for member_id in ids:
                member = await fetch_member(guild, member_id)
                if member and not member.bot:
                    candidates.append(member)
            if not candidates:
                raise RuntimeError("Saved poll candidates are no longer available.")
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
            set_guild_state(guild.id, {
                "stage": "preparing_main", "duration_seconds": duration_seconds,
                "started_at": iso_utc(utc_now())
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
            "started_at": iso_utc(utc_now())
        })
        tie_view = await run_poll(
            guild, poll_channel, tied, cfg["tie_duration_seconds"],
            "⚖️ Tie-Break Election", "tie_poll"
        )
        await finish_tie_round(guild, results_channel, winner_role, tie_view)

    except asyncio.CancelledError:
        if guild.id in manual_stop_requests:
            logger.info("Election explicitly stopped by an administrator in %s.", guild.name)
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
            try:
                await poll_channel.send("🛑 Election stopped. No winner was selected.")
            except Exception:
                pass
            clear_guild_state(guild.id)
        else:
            # Cancellation during process shutdown/restart is not an admin stop.
            # Preserve the saved election so startup recovery can resume it.
            logger.warning("Election task cancelled during shutdown in %s; saved state retained.", guild.name)
        raise
    except Exception as error:
        logger.exception("Unexpected election error in %s.", guild.name)
        error_text = f"{type(error).__name__}: {error}"[:1500]
        error_at = iso_utc(utc_now())
        last_election_errors[guild.id] = {"error": error_text, "at": error_at}
        saved = state_for(guild.id)
        if saved:
            saved["last_error"] = error_text
            saved["last_error_at"] = error_at
            try:
                set_guild_state(guild.id, saved)
            except Exception:
                logger.exception("Could not persist election error in %s.", guild.name)
        try:
            await poll_channel.send("🚨 An election error occurred. Saved election state was retained where possible. Check the bot logs.")
        except Exception:
            pass
        await notify_owner(f"Election error in **{guild.name}** ({guild.id}): {error_text}")
    finally:
        manual_stop_requests.discard(guild.id)
        active_views.pop(guild.id, None)
        active_messages.pop(guild.id, None)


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
        await notify_owner(f"Could not resume winner finalization in {guild.name}; results channel or Winner role is unavailable.")
        return
    winner_id = saved.get("winner_id")
    winner = await fetch_member(guild, winner_id) if winner_id else None
    if winner is None:
        await notify_owner(f"Could not recover winner {winner_id} in {guild.name}. State was retained for investigation.")
        return
    bot_member = await get_bot_member(guild)
    errors = check_winner_role_setup(bot_member, winner_role)
    if errors:
        await notify_owner(f"Winner-role recovery needs attention in {guild.name}: " + "; ".join(errors))
        return
    try:
        await guild.chunk(cache=True)
    except discord.HTTPException:
        pass
    try:
        for member in list(winner_role.members):
            if member.id != winner.id:
                await member.remove_roles(winner_role, reason="Recovering interrupted election finalization")
        winner = await fetch_member(guild, winner.id) or winner
        if winner_role not in winner.roles:
            await winner.add_roles(winner_role, reason="Recovering interrupted election finalization")
    except discord.HTTPException as error:
        await notify_owner(
            f"Winner-role recovery failed in **{guild.name}** ({guild.id}): {error}. Saved state was retained."
        )
        logger.exception("Winner-role recovery failed in %s; state retained.", guild.name)
        return
    await results_channel.send(f"🏆 Election recovery completed. {winner.mention} is the winner and has the Winner role.")
    clear_guild_state(guild.id)


async def recover_manual_selection(guild, cfg, saved):
    results_channel = await fetch_channel(guild, saved.get("manual_channel_id") or cfg.get("results_channel_id"))
    if results_channel is None:
        await notify_owner(f"Manual winner recovery needs attention in {guild.name}: results channel unavailable.")
        return
    deadline = datetime.datetime.fromisoformat(saved["manual_deadline"])
    remaining = max(0, (deadline - utc_now()).total_seconds())
    candidates = []
    for cid in saved.get("manual_candidate_ids", []):
        member = await fetch_member(guild, cid)
        if member:
            candidates.append(member)
    if not candidates:
        await notify_owner(f"Manual winner recovery failed in {guild.name}: tied candidates unavailable.")
        return
    if remaining <= 0:
        await results_channel.send("⌛ The 24-hour manual winner-selection period expired during a bot restart. No Winner role was changed.")
        clear_guild_state(guild.id)
        return
    view = ManualWinnerView(guild, candidates)
    message_id = saved.get("manual_message_id")
    try:
        message = await results_channel.fetch_message(int(message_id))
        bot.add_view(view, message_id=message.id)
    except discord.HTTPException:
        message = await results_channel.send("⚖️ **Election recovery:** server owner, please select the winner.", view=view)
        saved["manual_message_id"] = message.id
        set_guild_state(guild.id, saved)
    try:
        winner_id = await asyncio.wait_for(asyncio.shield(view.future), timeout=remaining)
    except asyncio.TimeoutError:
        winner_id = None
    if winner_id is None:
        await results_channel.send("⌛ Manual winner selection expired. No Winner role was changed.")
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

def launch_election(guild, duration_seconds, restored_state=None, scheduled=False):
    """Start only when there is no active task or unfinished saved election."""
    current = active_election_tasks.get(guild.id)
    if current and not current.done():
        return False
    if restored_state is None and state_for(guild.id) is not None:
        logger.warning(
            "Refusing to start a new election in %s because unfinished saved state exists.",
            guild.name
        )
        return False
    task = asyncio.create_task(run_election(guild, duration_seconds, restored_state))
    active_election_tasks[guild.id] = task
    started_at = iso_utc(utc_now())
    active_election_started[guild.id] = started_at

    def cleanup(done):
        if active_election_tasks.get(guild.id) is done:
            active_election_tasks.pop(guild.id, None)
        started = active_election_started.pop(guild.id, started_at)
        status = "cancelled" if done.cancelled() else "completed"
        if not done.cancelled():
            try:
                if done.exception() is not None:
                    status = "error"
            except Exception:
                status = "error"
                logger.exception("Could not inspect completed election task in %s.", guild.name)
        last_election_errors_for_guild = last_election_errors.get(guild.id)
        if last_election_errors_for_guild and last_election_errors_for_guild.get("at", "") >= started:
            status = "error"
        last_completed_elections[guild.id] = {
            "started_at": started,
            "finished_at": iso_utc(utc_now()),
            "status": status
        }

    task.add_done_callback(cleanup)
    return True


def stop_election(guild):
    task = active_election_tasks.get(guild.id)
    if task and not task.done():
        # Do not repeatedly inject cancellation while the first stop is
        # finishing its Discord message/state cleanup.
        if guild.id not in manual_stop_requests:
            manual_stop_requests.add(guild.id)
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
# SCHEDULED ELECTION SETTINGS
# ============================================================

class ScheduledBehaviorSelect(discord.ui.Select):
    def __init__(self, cfg):
        current = cfg.get("scheduled_overlap_behavior", "wait")
        options = [
            discord.SelectOption(
                label="Wait for current election",
                value="wait",
                description="Queue the scheduled election until the current one finishes.",
                default=current == "wait"
            ),
            discord.SelectOption(
                label="Stop current election",
                value="stop",
                description="Stop the active election and then start the scheduled one.",
                default=current == "stop"
            )
        ]
        super().__init__(placeholder="If a scheduled election is due during another election…", options=options, min_values=1, max_values=1)

    async def callback(self, interaction):
        if not is_config_admin_from_interaction(interaction):
            await interaction.response.send_message("Only an authorized configurator can change settings.", ephemeral=True)
            return
        cfg = get_config(interaction.guild)
        cfg["scheduled_overlap_behavior"] = self.values[0]
        save_config()
        label = "Wait for current election" if self.values[0] == "wait" else "Stop current election"
        await interaction.response.send_message(f"✅ Scheduled election behavior set to **{label}**.", ephemeral=True)


class MoreSettingsView(discord.ui.View):
    def __init__(self, cfg):
        super().__init__(timeout=300)
        self.add_item(ScheduledBehaviorSelect(cfg))

    @discord.ui.button(label="Skip Next Scheduled Election", style=discord.ButtonStyle.secondary, emoji="⏭️")
    async def skip_next_button(self, interaction, button):
        if not is_config_admin_from_interaction(interaction):
            await interaction.response.send_message("Only an authorized configurator can use this setting.", ephemeral=True)
            return
        cfg = get_config(interaction.guild)
        if cfg.get("pending_scheduled_run"):
            skipped = cfg["pending_scheduled_run"]
            cfg["pending_scheduled_run"] = None
            save_config()
            await interaction.response.send_message(
                f"⏭️ Skipped the scheduled election that was waiting ({skipped}). Future scheduled elections remain enabled.",
                ephemeral=True
            )
        else:
            cfg["skip_next_election"] = True
            save_config()
            await interaction.response.send_message(
                "⏭️ The next upcoming scheduled election will be skipped. Automatic elections will remain enabled afterward.",
                ephemeral=True
            )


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
        if launch_election(interaction.guild, cfg["duration_seconds"]):
            await interaction.response.send_message("▶️ Election started.", ephemeral=True)
        else:
            await interaction.response.send_message("An election is already running or an unfinished election needs recovery. Wait for it to finish or use Stop Election first.", ephemeral=True)

    @discord.ui.button(label="Stop Election", style=discord.ButtonStyle.danger, emoji="🛑", row=4)
    async def stop_button(self, interaction, button):
        if not is_config_admin_from_interaction(interaction):
            await interaction.response.send_message("Only an authorized configurator can use this dashboard.", ephemeral=True); return
        if stop_election(interaction.guild):
            await interaction.response.send_message("🛑 Election stop requested.", ephemeral=True)
        else:
            await interaction.response.send_message("No election is running in this server.", ephemeral=True)

    @discord.ui.button(label="More Settings", style=discord.ButtonStyle.secondary, emoji="⚙️", row=4)
    async def more_settings_button(self, interaction, button):
        if not is_config_admin_from_interaction(interaction):
            await interaction.response.send_message("Only an authorized configurator can use this dashboard.", ephemeral=True); return
        cfg = get_config(interaction.guild)
        behavior = cfg.get("scheduled_overlap_behavior", "wait")
        pending = cfg.get("pending_scheduled_run")
        description = (
            f"**When a scheduled election overlaps:** {'Wait for the current election' if behavior == 'wait' else 'Stop the current election'}\n"
            f"**Scheduled election waiting:** {pending or 'None'}\n"
            f"**Skip next flag:** {'Yes' if cfg.get('skip_next_election') else 'No'}\n\n"
            "These settings affect scheduled elections only. Manual starts never interrupt an active election."
        )
        await interaction.response.send_message(description, view=MoreSettingsView(cfg), ephemeral=True)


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
        "`!testpoll` — Run the existing 30-second test election\n"
        "`!testpoll2` — Run an isolated diagnostic poll\n"
        "`!debug` — Check channels, roles, and permissions"
    ), inline=False)
    await ctx.send(embed=embed)

@bot.command(name="egg")
async def egg_command(ctx):
    """Hidden Easter egg; intentionally omitted from !help."""
    art = r"""```
          .-=========-.
        .'  .-===-.   '.
       /   /  🥚  \   \
      |   |       |   |
       \   \     /   /
        '.  '---'  .'
          '-.____.-'

       E A S T E R   E G G
```"""
    await ctx.send(art)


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
            f"**Scheduled overlap:** {'Wait' if cfg.get('scheduled_overlap_behavior', 'wait') == 'wait' else 'Stop current'}\n"
            f"**Waiting scheduled election:** {cfg.get('pending_scheduled_run') or 'None'}\n"
            f"**Next election:** {next_run.strftime('%b %d, %Y at %I:%M %p %Z')}\n\n"
            f"**Poll channel:** {poll.mention if poll else 'Not set'}\n"
            f"**Results channel:** {results.mention if results else 'Not set'}\n"
            f"**Candidate role:** {candidate.name if candidate else 'Not set'}\n"
            f"**Winner role:** {winner.name if winner else 'Not set'}"
        ), color=discord.Color.blurple()
    )
    await ctx.send(embed=embed, view=ElectionDashboard())


# ============================================================
# EXISTING AND NEW COMMANDS
# ============================================================

@bot.command()
async def testpoll(ctx):
    if not is_config_admin(ctx):
        return
    if launch_election(ctx.guild, 30):
        await ctx.send("🧪 Started a 30-second test election.")
    else:
        await ctx.send("An election is already running or an unfinished election needs recovery. Wait for it to finish or use !stopelection first.")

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
    try:
        await ctx.guild.chunk(cache=True)
    except discord.HTTPException:
        pass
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
            fp=__import__("io").BytesIO(report_text.encode("utf-8")),
            filename=f"testpoll2-{ctx.guild.id}.txt"
        ))
    except discord.HTTPException:
        logger.warning("Could not DM testpoll2 report to requester %s.", ctx.author.id)
        await ctx.send("The diagnostic finished, but I couldn't DM the report. Check your Discord DM privacy settings.")

@bot.command()
async def startelection(ctx):
    if not is_config_admin(ctx):
        return
    cfg = get_config(ctx.guild)
    if launch_election(ctx.guild, cfg["duration_seconds"]):
        await ctx.send("▶️ Election started.")
    else:
        await ctx.send("An election is already running or an unfinished election needs recovery. Wait for it to finish or use !stopelection first.")

@bot.command()
async def stopelection(ctx):
    if not is_config_admin(ctx):
        return
    if stop_election(ctx.guild):
        await ctx.send("🛑 Election stop requested.")
    else:
        await ctx.send("No election is running in this server.")

@bot.command()
async def debug(ctx):
    if not is_config_admin(ctx):
        return
    cfg = get_config(ctx.guild)
    poll, results, candidate, winner = get_configured_items(ctx.guild, cfg)
    bot_member = await get_bot_member(ctx.guild)
    role_errors = check_winner_role_setup(bot_member, winner)
    next_run = get_next_run(cfg)
    embed = discord.Embed(title="Election Bot Debug", color=discord.Color.blue())
    fields = [
        ("Server", ctx.guild.name, False),
        ("Poll channel", poll.mention if poll else "❌ Missing", True),
        ("Results channel", results.mention if results else "❌ Missing", True),
        ("Candidate role", candidate.name if candidate else "❌ Missing", True),
        ("Winner role", winner.name if winner else "❌ Missing", True),
        ("Bot member lookup", f"✅ Found: {bot_member.display_name}" if bot_member else "❌ Not found", False),
        ("Manage Roles", "✅ Enabled" if bot_member and bot_member.guild_permissions.manage_roles else "❌ Missing", True),
        ("Role hierarchy", "✅ Above Winner role" if bot_member and winner and bot_member.top_role > winner else "❌ Check role order", True),
        ("Role diagnosis", "\n".join(f"❌ {e}" for e in role_errors) if role_errors else "✅ No detected problems", False),
        ("Automatic elections", "ON" if cfg["auto_start"] else "OFF", True),
        ("Scheduled overlap", "Wait" if cfg.get("scheduled_overlap_behavior", "wait") == "wait" else "Stop current", True),
        ("Waiting scheduled election", cfg.get("pending_scheduled_run") or "None", False),
        ("Skip next scheduled election", "Yes" if cfg.get("skip_next_election") else "No", True),
        ("Repeat interval", format_time(cfg["interval_seconds"]), True),
        ("Start time / timezone", f"{cfg.get('start_time', DEFAULT_START_TIME)} / {cfg['timezone']}", False),
        ("Normal voting", format_time(cfg["duration_seconds"]), True),
        ("Tie-break voting", format_time(cfg["tie_duration_seconds"]), True),
        ("Next election", next_run.strftime("%A, %B %d at %I:%M %p %Z"), False),
        ("State file", str(STATE_FILE), False),
        ("Process ID", str(os.getpid()), True),
        ("Election task", "Running" if (active_election_tasks.get(ctx.guild.id) and not active_election_tasks[ctx.guild.id].done()) else "Not running", True),
        ("Task started", active_election_started.get(ctx.guild.id, "—"), False),
        ("Last task result", str(last_completed_elections.get(ctx.guild.id, "No completed task recorded")), False),
        ("Last error", str(last_election_errors.get(ctx.guild.id, "None recorded")), False),
        ("Saved election stage", (state_for(ctx.guild.id) or {}).get("stage", "None"), True),
        ("Owner notifications", "Configured" if OWNER_USER_ID else "Not configured", True),
    ]
    for name, value, inline in fields:
        embed.add_field(name=name, value=str(value)[:1024], inline=inline)
    await ctx.send(embed=embed)


# ============================================================
# SCHEDULER
# ============================================================

@tasks.loop(seconds=5)
async def scheduled_election():
    for guild in bot.guilds:
        try:
            cfg = get_config(guild)
            if not cfg["auto_start"]:
                continue

            next_run = get_next_run(cfg)
            now = datetime.datetime.now(next_run.tzinfo)

            # Consume a due occurrence once, then persist the next future slot.
            # This prevents five-second retry spam and duplicate launches.
            if now >= next_run:
                if cfg.get("skip_next_election"):
                    cfg["skip_next_election"] = False
                    logger.info("Skipped scheduled occurrence in %s at %s.", guild.name, next_run.isoformat())
                elif not cfg.get("pending_scheduled_run"):
                    cfg["pending_scheduled_run"] = next_run.isoformat()
                    logger.info("Queued scheduled election in %s for %s.", guild.name, next_run.isoformat())
                else:
                    logger.warning(
                        "A scheduled election is already waiting in %s; skipping an additional missed occurrence.",
                        guild.name
                    )
                schedule_next_run(cfg, previous_run=next_run)

            pending = cfg.get("pending_scheduled_run")
            if not pending:
                continue

            task = active_election_tasks.get(guild.id)
            task_running = bool(task and not task.done())
            saved_state = state_for(guild.id)

            if task_running:
                if cfg.get("scheduled_overlap_behavior", "wait") == "stop":
                    # The selected policy applies to scheduled occurrences,
                    # even if the currently active election was started manually.
                    stop_election(guild)
                continue

            # A persisted election without a live task may be an interrupted
            # election awaiting recovery or an unresolved preparation failure.
            if saved_state is not None:
                continue

            try:
                pending_time = datetime.datetime.fromisoformat(pending)
                pending_label = pending_time.strftime("%b %d, %Y %I:%M %p %Z")
            except (TypeError, ValueError):
                pending_label = str(pending)

            if launch_election(guild, cfg["duration_seconds"], scheduled=True):
                cfg["pending_scheduled_run"] = None
                save_config()
                logger.info("Queued scheduled election launched in %s (due %s).", guild.name, pending_label)

        except Exception:
            logger.exception("Scheduler error for guild %s (%s).", guild.name, guild.id)

@scheduled_election.before_loop
async def before_scheduled_election():
    await bot.wait_until_ready()


# ============================================================
# STARTUP RECOVERY AND CONNECTION NOTIFICATIONS
# ============================================================

async def recover_saved_elections():
    global recovery_checked
    if recovery_checked:
        return
    recovery_checked = True
    pending = list(election_state.get("guilds", {}).items())
    for guild_id, saved in pending:
        guild = bot.get_guild(int(guild_id))
        if guild is None:
            logger.warning("Saved election belongs to unavailable guild %s; retaining state.", guild_id)
            continue
        stage = saved.get("stage")
        if stage == "preparing_main":
            # A crash may have happened between Discord accepting the poll
            # message and the state write. Do not risk creating a duplicate.
            await notify_owner(
                f"Interrupted election preparation detected in **{guild.name}** ({guild.id}). "
                "The poll message ID was not saved, so automatic resume was not attempted. "
                "Please inspect the poll channel before starting another election."
            )
            continue
        if stage not in ("main_poll", "tie_poll", "tie_preparing", "manual_winner", "finalizing"):
            await notify_owner(f"Unrecognized saved election state in {guild.name}: {stage!r}. State retained.")
            continue
        await notify_owner(
            f"⚠️ An interrupted election was detected in **{guild.name}** ({guild.id}). "
            f"Stage: **{stage}**. Attempting recovery."
        )
        duration = int(saved.get("duration_seconds", get_config(guild)["duration_seconds"]))
        if launch_election(guild, duration, restored_state=saved):
            logger.warning("Recovery task started for guild %s at stage %s.", guild.id, stage)
        else:
            logger.error("Could not start recovery task for guild %s.", guild.id)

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
        raise RuntimeError("The TOKEN environment variable is required to start the Discord bot.")
    keep_alive()
    bot.run(TOKEN)
