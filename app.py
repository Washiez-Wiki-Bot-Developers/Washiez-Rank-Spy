"""
# App.py
Copyright (c) 2026 Rankspy (Washiez Variant) by Washiez Wiki: Bot Developers,
based on original work from MartinAstrea. Made with 🧼🫧 by WW:BD, Martin and MrT!

Licensed under GNU LGPL 3.0 License until further revision.

Washiez-Wiki-Bot-Developers/Washiez-Rank-Spy

:copyright: 2026 Washiez Wiki: Bot Developers (WW:BD)
:license: GNU LGPL 3.0
:original_author: MartinAstrea
:contributors: WW:BD, Martin, MrT
:repository: https://github.com/Washiez-Wiki-Bot-Developers/Washiez-Rank-Spy

### Descriptions
Main entry point for the Washiez Rank Spy bot. Initializes the bot, sets up configurations,
and starts the main event loop. Handles command-line arguments and environment-specific settings.
"""  # pylint: disable-next=C0410

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
import json
import logging
import os
import random
import time
from typing import cast

from aiofiles import open as aiofiles_open
import aiohttp
import discord
from discord.ext import commands
from discord_report_error_logs import DiscordErrorHandler
import dotenv
import logging_setup
from roblox import RobloxUser
import special_patches
from utils import safe_publish, safe_reaction, safe_send, safe_send_and_pub

try:
    import fastjson
except ImportError as e:
    print("fastjson not avail.", str(e))

asyncio.set_event_loop(asyncio.new_event_loop())

intents = discord.Intents.default()
intents.guilds = True


class TypedBot(commands.Bot):
    data: dict | list

    ROLE_PROGRESS_LOCK: asyncio.Lock
    ROLE_PROGRESS: dict[str, dict[str, int | bool | float]]
    roblox_limiter: "RobloxLimiter"  # pyright: ignore[reportUndefinedVariable]
    data_store: "AsyncJSONStore"  # pyright: ignore[reportUndefinedVariable]
    _process_single_user_delta: callable  # type: ignore[valid-type]

    PRESENCE_UPDATE_INTERVAL: float = 10.0  # seconds
    _last_presence_update: float = 0.0  # Timestamp of last presence update

    error_channel_id = 1414253925917393037
    GROUP_ID = 10261023


global bot
intents = discord.Intents.default()
intents.guilds = True
bot = TypedBot(command_prefix="!wwbd ", intents=intents, reconnect=True)

# Set up logging
logger: logging.Logger = logging_setup.setup_logging(
    rankspy_default_level=True,
    bot=bot,
    error_channel_id=os.getenv("TIME_TRACKING_CHANNEL_ID"),
)
logger = cast(logging.Logger, logger)

# Avoid shadowing the module-level `logger` (which is annotated as logging.Logger).
for name, _logger_obj in logging.Logger.manager.loggerDict.items():
    if name.startswith("discord."):
        logging.getLogger(name).setLevel(logging.INFO)

logging.getLogger("async_json").setLevel(logging.INFO)
logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger("bot")

dotenv.load_dotenv()

GROUP_ID = 10261023
TOKEN = os.getenv("DISCORD_BOT_TOKEN")

# Channel IDs
CUSTOMER_HEAD_OP_CHANNEL = 1413577828498276474
SHIFT_LEADER_GEN_MANAGER_CHANNEL = 1413577873159229481
JUNIOR_DIRECTOR_CHAIRMAN_CHANNEL = 1413578146120204298
TIME_TRACKING_CHANNEL_ID = 1413620449912295645

# Role mention IDs
LOW_RANK_ROLE_MENTION = "<@&1328338426713342023>"
MID_RANK_ROLE_MENTION = "<@&1328338484104134688>"
HIGH_RANK_ROLE_MENTION = "<@&1328338542132330506>"

DATA_FILE = "info.json"
file_lock = asyncio.Lock()

try:
    with open(DATA_FILE, "r") as f:
        bot.data = json.load(f)
except (FileNotFoundError, json.JSONDecodeError):
    logger.info("Data file missing or corrupt. Creating fresh.")
    bot.data = {"user_roles": {}}

LOW_RANKS = [
    "Customer",
    "Trainee",
    "Junior Operator",
    "Senior Operator",
    "Head Operator",
]
MID_RANKS = ["Shift Leader", "Supervisor", "Assistant Manager", "General Manager"]
MGMT_RANKS = [
    "Assistant Director",
    "Junior Director",
    "Senior Director",
    "Head Director",
]
CORP_RANKS = [
    "Corporate Intern",
    "Junior Corporate",
    "Senior Corporate",
    "Head Corporate",
]
LS_RANKS = [
    "Chief Human Resources Officer",
    "Chief Public Relations Officer",
    "Chief Operating Officer",
    "Chief Administrative Officer",
    "Developer",
    "Vice Chairman",
    "Chairman",
]
ET_RANKS = LOW_RANKS
ST_RANKS = MID_RANKS
HIGH_RANKS = MGMT_RANKS + CORP_RANKS + LS_RANKS
ALL_RANKS = ET_RANKS + ST_RANKS + HIGH_RANKS
ALL_M_RANKS_LIST = [ET_RANKS, ST_RANKS, MGMT_RANKS, CORP_RANKS, LS_RANKS]

ENABLE_ROPROXY_USAGE_FIRST_PRIORITY = False

# Transient 5xx / 429 retry configuration
MAX_5XX_RETRIES = 4
MAX_429_RETRIES = 5
ROPROXY_AFTER_429S = 2
RETRY_BASE_DELAY = 1.0  # seconds
MAX_BACKOFF_SECONDS = 60.0
CYCLE_INTERVAL_SECONDS = 180.0


@dataclass
class RobloxPacer:
    """Tracks rate-limit cooldowns and 429 streaks per endpoint bucket."""

    cooldowns: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    streaks_429: dict[str, int] = field(default_factory=lambda: defaultdict(int))

    async def wait_if_cooling(self, bucket: str) -> None:
        until = self.cooldowns[bucket]
        now = time.monotonic()
        if now < until:
            await asyncio.sleep(until - now)

    def record_success(self, bucket: str, headers) -> float:
        self.streaks_429[bucket] = 0
        rem = headers.get("x-ratelimit-remaining")
        if rem is not None:
            try:
                if int(rem) <= 1:
                    return 0.2
            except ValueError:
                pass
        return 0.0

    def record_429(self, bucket: str, headers) -> float:
        self.streaks_429[bucket] += 1
        delay = _compute_429_delay(headers, self.streaks_429[bucket] - 1, base_delay=0.5)
        self.cooldowns[bucket] = max(self.cooldowns[bucket], time.monotonic() + delay)
        return delay


roblox_pacer = RobloxPacer()


def _compute_429_delay(headers, attempt: int, base_delay: float = RETRY_BASE_DELAY) -> float:
    """Parse Retry-After or X-RateLimit-Reset; fall back to exponential backoff + jitter."""
    reset_raw = headers.get("Retry-After") or headers.get("X-RateLimit-Reset")
    if reset_raw:
        try:
            val = float(reset_raw)
            delay = max(0.25, val - time.time()) if val > 1e9 else max(0.25, val)
            return min(delay + random.uniform(0.05, 0.35), MAX_BACKOFF_SECONDS)
        except ValueError:
            pass

    exp_delay = base_delay * (2 ** attempt)
    jitter = random.uniform(0.1, 0.5)
    return min(exp_delay + jitter, MAX_BACKOFF_SECONDS)


async def load_data():
    async with file_lock:
        try:
            with open(DATA_FILE, "rb") as f:
                return fastjson.loads(f.read())
        except (FileNotFoundError, fastjson.JSONDecodeError):
            logger.info("Data file missing or corrupt. Creating fresh.")
            return {"user_roles": {}}


async def save_data(data):
    async with file_lock:
        try:
            with open(DATA_FILE, "w") as f:
                json.dump(data, f)with open(DATA_FILE, "wb") as f:
                f.write(fastjson.dumps_bytes(data))
            logger.info("Data saved.")
        except Exception as e:
            logger.error(f"Failed saving data: {e}")


def get_rank_category_and_mention(rank_name):
    if rank_name in LOW_RANKS:
        return CUSTOMER_HEAD_OP_CHANNEL, LOW_RANK_ROLE_MENTION
    elif rank_name in MID_RANKS:
        return SHIFT_LEADER_GEN_MANAGER_CHANNEL, MID_RANK_ROLE_MENTION
    elif rank_name in HIGH_RANKS:
        return JUNIOR_DIRECTOR_CHAIRMAN_CHANNEL, HIGH_RANK_ROLE_MENTION
    return None, None


def get_rank_index(rank_name):
    if rank_name in LOW_RANKS:
        return LOW_RANKS.index(rank_name)
    elif rank_name in MID_RANKS:
        return len(LOW_RANKS) + MID_RANKS.index(rank_name)
    elif rank_name in HIGH_RANKS:
        return len(LOW_RANKS) + len(MID_RANKS) + HIGH_RANKS.index(rank_name)
    return -1


async def retrieve_roproxy_url(url: str) -> str:
    return url.replace("roblox.com", "roproxy.com")


async def _roblox_get_json(
    session: aiohttp.ClientSession,
    url: str,
    bucket: str,
    pacer: RobloxPacer = roblox_pacer,
    *,
    allow_roproxy_fallback: bool = True,
    roproxy_after_429s: int = ROPROXY_AFTER_429S,
) -> dict:
    """GET JSON with per-bucket pacing, sleep-before-retry on 429, and delayed RoProxy fallback."""
    target_url = await retrieve_roproxy_url(url) if ENABLE_ROPROXY_USAGE_FIRST_PRIORITY else url
    tries_5xx = 0
    used_roproxy = ENABLE_ROPROXY_USAGE_FIRST_PRIORITY

    while True:
        await pacer.wait_if_cooling(bucket)
        async with session.get(target_url, timeout=aiohttp.ClientTimeout(total=10)) as response:
            status = response.status

            if status == 200:
                micro_pause = pacer.record_success(bucket, response.headers)
                if micro_pause > 0:
                    await asyncio.sleep(micro_pause)
                return await response.json()

            if status == 429:
                # Bucket cooldown is already updated by record_429; wait_if_cooling handles sleeping.
                delay = pacer.record_429(bucket, response.headers)
                streak = pacer.streaks_429[bucket]

                #if streak > MAX_429_RETRIES:
                #    raise RuntimeError(
                #        f"Exceeded {MAX_429_RETRIES} retries on HTTP 429 for bucket '{bucket}' ({target_url})"
                #    )

                logger.warning(
                    f"HTTP 429 on [{bucket}] ({target_url}). Retry {streak}/{MAX_429_RETRIES} after {delay:.2f}s."
                )
                await pacer.wait_if_cooling(bucket)

                if allow_roproxy_fallback and not used_roproxy and streak >= roproxy_after_429s:
                    used_roproxy = True
                    target_url = await retrieve_roproxy_url(url)
                    logger.warning(
                        f"Switching [{bucket}] to RoProxy ({target_url}) after {streak} consecutive 429s."
                    )
                continue

            if 500 <= status < 600:
                tries_5xx += 1
                if tries_5xx > MAX_5XX_RETRIES:
                    raise RuntimeError(f"Too many 5xx errors (last HTTP {status}) for {target_url}")
                delay = min(
                    RETRY_BASE_DELAY * (2 ** (tries_5xx - 1)) + random.uniform(0.05, 0.3),
                    MAX_BACKOFF_SECONDS,
                )
                logger.warning(
                    f"HTTP {status} from {target_url}. Retry {tries_5xx}/{MAX_5XX_RETRIES} in {delay:.2f}s."
                )
                await asyncio.sleep(delay)
                continue

            raise RuntimeError(f"HTTP {status} from {target_url}")


async def fetch_roles(
    session: aiohttp.ClientSession,
    group_id: int,
    pacer: RobloxPacer = roblox_pacer,
):
    base_url = f"https://groups.roblox.com/v1/groups/{group_id}/roles"
    try:
        data = await _roblox_get_json(
            session, base_url, bucket="roles", pacer=pacer, allow_roproxy_fallback=True
        )
        return data.get("roles", [])
    except Exception as e:
        logger.error(f"Error fetching roles: {e}")
        return []


async def fetch_users_in_role(
    session: aiohttp.ClientSession,
    group_id: int,
    role_id: int,
    role_member_count: int | None = None,
    pacer: RobloxPacer = roblox_pacer,
):
    all_users = []
    cursor = ""
    bucket = f"role_users:{role_id}"

    while True:
        url = f"https://groups.roblox.com/v1/groups/{group_id}/roles/{role_id}/users?limit=100&sortOrder=Asc"
        if cursor:
            url += f"&cursor={cursor}"

        data = await _roblox_get_json(
            session, url, bucket=bucket, pacer=pacer, allow_roproxy_fallback=True
        )
        all_users.extend(data.get("data", []))

        cursor = data.get("nextPageCursor")
        if not cursor:
            break

    return all_users


async def get_group_rank_name(
    session: aiohttp.ClientSession,
    user_id: int,
    group_id: int,
    pacer: RobloxPacer = roblox_pacer,
):
    url = f"https://groups.roblox.com/v2/users/{user_id}/groups/roles"
    data = await _roblox_get_json(
        session, url, bucket="user_groups", pacer=pacer, allow_roproxy_fallback=True
    )
    for group in data.get("data", []):
        if group.get("group", {}).get("id") == group_id:
            return group.get("role", {}).get("name")
    return None


async def monitor_role_changes(disallowed_rank_names=None):
    message = "Bot started! Monitoring role changes..."
    await safe_send(message, channel_id=TIME_TRACKING_CHANNEL_ID, bot=bot)

    ad_plus_user_ids: set[str] = set()
    pacer = RobloxPacer()

    def has_been_promoted_or_demoted(current_index: int, prev_index: int) -> bool:
        return (current_index != -1) and (prev_index != -1) and (current_index != prev_index)

    async with aiohttp.ClientSession() as session:
        while True:
            start_time = time.time()
            logger.info("🔎 Checking for role changes...")
            await safe_send("Starting role check...", channel_id=TIME_TRACKING_CHANNEL_ID, bot=bot)

            roles = await fetch_roles(session, GROUP_ID, pacer=pacer)
            if not roles:
                await asyncio.sleep(10)
                continue

            if disallowed_rank_names:
                logger.debug(
                    "Removing roles from fetched list so only goes through the restricted role."
                )
                for role_name in disallowed_rank_names:
                    roles = [r for r in roles if r["name"] != role_name]

                logger.debug(
                    f"Removed roles to restricted set of roles. \nRestricted for:{disallowed_rank_names}\nWe have {roles}"
                )

            bot.roles_dict = {role["id"]: role["name"] for role in roles}
            bot.data = await load_data()
            data = bot.data
            roles_dict = bot.roles_dict

            roles_processed = 0
            users_checked = 0

            for role in roles:
                logger.info(f"Processing role: {role['name']} (ID: {role['id']})")
                users = await fetch_users_in_role(
                    session,
                    GROUP_ID,
                    role["id"],
                    role_member_count=role.get("memberCount"),
                    pacer=pacer,
                )

                for user in users:
                    user_id = str(user["userId"])

                    if user_id not in data["user_roles"]:
                        data["user_roles"][user_id] = role["id"]
                        users_checked += 1
                        continue

                    current_rank = role["name"]
                    current_index = get_rank_index(current_rank)
                    prev_role_id = data["user_roles"][user_id]
                    prev_role_name = roles_dict.get(prev_role_id, "Unknown")
                    prev_index = get_rank_index(prev_role_name)

                    # 1. Early exit: No rank change
                    if not has_been_promoted_or_demoted(current_index, prev_index):
                        data["user_roles"][user_id] = role["id"]
                        users_checked += 1
                        continue

                    action = "promoted" if current_index > prev_index else "demoted"

                    # 2. Early exit: Special patch filter
                    logger.info(f"Special condition check: {user['username']} {current_rank} <- {prev_role_name} ({action})")
                    sp_ok, sp_save = special_patches.check_user(user, current_rank, prev_role_name, action)
                    if not sp_ok:
                        #data["user_roles"][user_id] = role["id"]
                        users_checked += 1
                        logger.warn(f"SP BAD {str(user)}")
                        continue
                    logger.info(f"SPOK {str(user)}")
                    assert sp_ok, "Passed SP check despite SP BAD"

                    # 3. Verification check (single async lookup)
                    verified_rank = await get_group_rank_name(
                        session, user["userId"], GROUP_ID, pacer=pacer
                    )
                    if verified_rank != current_rank:
                        logger.warning(
                            f"⚠️ Verification failed: {user['username']} is not actually {action} to {current_rank} according to Roblox. Skipping notification."
                        )
                        if bot.get_channel(TIME_TRACKING_CHANNEL_ID):
                            await safe_send(
                                message=(
                                    f"⚠️ User {user['username']} likely has more than one role. "
                                    f"Roblox API returns {verified_rank} when asked directly about user, "
                                    f"found in {current_rank}. <@1114892999474815126>"
                                ),
                                channel_id=TIME_TRACKING_CHANNEL_ID,
                                bot=bot,
                            )
                        data["user_roles"][user_id] = role["id"]
                        users_checked += 1
                        continue

                    logger.info(
                        f"✅ Verified {user['username']} is actually {action} to {current_rank}."
                    )

                    channel_id, mention = get_rank_category_and_mention(
                        prev_role_name
                        if (prev_role_name in HIGH_RANKS and action == "demoted")
                        else current_rank
                    )

                    if prev_role_name in HIGH_RANKS and action == "demoted":
                        logger.info(f"!! Demoted HIGH_RANK: {user['username']} to {current_rank}")

                    if channel_id and bot.get_channel(channel_id):
                        profile_link = (
                            f"[{user['username']}](<https://www.roblox.com/users/{user['userId']}/profile>)"
                        )
                        message = (
                            f"{profile_link} has been {action} from {prev_role_name} to {current_rank} {mention}"
                        )
                        await safe_send_and_pub(message=message, channel_id=channel_id, bot=bot)
                        logger.info(f"📢 {message}")

                    data["user_roles"][user_id] = role["id"]

                    if current_rank in HIGH_RANKS and user_id not in ad_plus_user_ids:
                        ad_plus_user_ids.add(user_id)
                        logger.info(f"AD+ user detected: {user['username']} ({user_id})")

                    users_checked += 1
                roles_processed += 1

            await save_data(data)
            end_time = time.time()
            duration = end_time - start_time
            sleep_for = max(15.0, CYCLE_INTERVAL_SECONDS - duration)

            summary = (
                f"## 📊 **Cycle Summary**\n"
                f"* ✅ Processed {roles_processed}/{len(roles)} roles.\n"
                f"* 👥 Checked **{users_checked}** user entries.\n"
                f"* ⏱ Time taken: **{duration:.2f} seconds**.\n"
                f"* 🕐 Started at <t:{int(start_time)}:T>, ended at <t:{int(end_time)}:T>.\n\n"
                f"* 🔍 Next check in approximately <t:{int(time.time() + sleep_for)}:T>."
            )
            if bot.get_channel(TIME_TRACKING_CHANNEL_ID):
                await safe_send(summary, channel_id=TIME_TRACKING_CHANNEL_ID, bot=bot)
            logger.info("✅ Cycle complete.")

            async with aiofiles_open("AD_plus_user_ids.csv", "w") as f:
                csv_data = ",".join(sorted(ad_plus_user_ids))
                await f.write(csv_data)
                logger.info("AD+ user IDs saved to AD_plus_user_ids.csv")

            await asyncio.sleep(sleep_for)


async def safe_monitor_wrapper(disallowed_rank_names=None):
    while True:
        try:
            await monitor_role_changes(disallowed_rank_names)
        except Exception as e:
            logger.error(f"‼️ monitor_role_changes crashed: {e}", exc_info=True)
            await asyncio.sleep(10)


list_of_channels = [
    TIME_TRACKING_CHANNEL_ID,
    CUSTOMER_HEAD_OP_CHANNEL,
    SHIFT_LEADER_GEN_MANAGER_CHANNEL,
    JUNIOR_DIRECTOR_CHAIRMAN_CHANNEL,
]


# -------------------- CHANNEL TESTING --------------------
async def test_single_channel_send_publish_react(channel):
    chan = bot.get_channel(channel) or await bot.fetch_channel(channel)
    if not chan:
        return False, None

    logger.debug(f"Testing channel: {chan.name} ({chan.id})")
    logger.debug(f"Channel type: {chan.type}")

    logger.debug("Sending test message...")
    success, msg = await chan.send(
        f"-# Testing bot permissions ({chan.name})",
        channel_id=chan.id,
        bot=bot,
        silent=True,
    )

    if not success or not msg:
        return False, None

    logger.debug("Adding reaction to test message...")
    msg = await msg.add_reaction("✅")

    if chan.type == discord.ChannelType.news:
        logger.debug("Publishing test message...")
        msg.publish()

    logger.info(
        f"{'.' * 10}\n✅ Channel test successful for {chan.name} ({chan.id})\n{'*' * 10}"
    )

    return True, msg


@bot.slash_command(
    name="test_publish", description="Test publishing to one or all channels"
)
@discord.guild_only()
@discord.commands.option(
    "channel",
    description="Choose 'all' or a specific channel ID",
    choices=[discord.OptionChoice(name="all", value="all")]
    + [
        discord.OptionChoice(name=f"Channel ({cid})", value=str(cid))
        for cid in list_of_channels
    ],
)
async def test_publish(interaction: discord.Interaction, channel: str):
    await interaction.response.defer(ephemeral=True)
    if channel == "all":
        results = []
        for cid in list_of_channels:
            success, msg = await test_single_channel_send_publish_react(cid)
            results.append(f"{'✅' if success else '❌'} <#{cid}>")
        await interaction.followup.send("\n".join(results))
    else:
        cid = int(channel)
        success, msg = await test_single_channel_send_publish_react(cid)
        await interaction.followup(
            content=f"{'✅' if success else '❌'} <#{cid}> — {msg}"
        )


role_monitor_task = None


@bot.event
async def on_ready():
    global role_monitor_task

    logger.info(f"Logged in as {bot.user.name}")
    await bot.change_presence(activity=discord.Game("Monitoring role changes"))

    if role_monitor_task is None or role_monitor_task.done():
        logger.info("Starting monitor_role_changes task restricted to HO+...")
        all_lower_HO = []
        all_lower_HO.extend(LOW_RANKS)
        ##all_lower_HO.extend(MID_RANKS) #TEMP 13.12.26
        ##all_lower_HO.extend(HIGH_RANKS)
        ##all_lower_HO.remove("Shift Leader")
        ##all_lower_HO.remove("Supervisor")
        all_lower_HO.remove("Head Operator")
        all_lower_HO.append("Member")
        role_monitor_task = bot.loop.create_task(safe_monitor_wrapper(all_lower_HO))
    else:
        logger.info("Monitor task already running, not starting another.")


if __name__ == "__main__":
    try:
        bot.load_extension("commands")
    except Exception as e:
        logger.error(f"Failed to load commands extension: {e}")

    try:
        bot.run(TOKEN)
    except Exception as e:
        logger.error(f"Error running bot: {e}")
