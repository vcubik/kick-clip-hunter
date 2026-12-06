import asyncio
import base64
import hashlib
import json
import logging
import logging.handlers
import math
import mimetypes
import os
import shutil
import sqlite3
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import (
    audio_events,
    chat_bot,
    chat_identity,
    chat_stats,
    chat_trace,
    chat_video,
    clip_trim,
    dashboard_view,
    db,
    detector,
    frame_encoder,
    health,
    kick_auth,
    kick_chat,
    kick_client,
    notify,
    platforms,
    promise,
    recorder,
    recording_manager,
    recording_moments,
    reels,
    replay,
    sound_events,
    stream_recording,
    streams,
    subtitles,
    tiktok_chat,
    transcriber,
    tuning,
    tunnel,
    twitch_auth,
    twitch_chat,
    twitch_client,
    vod_footage,
    vod_relay,
    win_console,
    youtube_chat,
)
from .chat_message import ChatMessage
from .config import load_settings
from .db import (
    MOMENT_TYPES,
    STREAM_TYPES,
    TUNING_FOR_ALL,
    ChatRow,
    add_channel_rename,
    add_moment_tag,
    add_subscription_drop,
    count_channel_chat,
    count_channel_chatters,
    count_chat_between,
    count_moments,
    count_moments_between,
    count_moments_by_channel,
    count_moments_with_clip,
    count_returning_chatters,
    count_stream_recordings,
    delete_moment,
    delete_reel,
    delete_stream_recording,
    finish_stream_recording,
    forget_chat_delay,
    get_channel_badges,
    get_channel_chat_between,
    get_channel_keywords,
    get_channel_moment_windows,
    get_channel_moments,
    get_channel_renames,
    get_chat_around,
    get_chat_between,
    get_chat_channel_ids,
    get_chat_delay,
    get_chat_emotes,
    get_chat_identities,
    get_chat_name,
    get_chat_sessions,
    get_chat_span,
    get_chatter_counts,
    get_compilation_reel,
    get_compilation_reels_in,
    get_connection,
    get_daily_summary_sent_for,
    get_first_message_time,
    get_flag,
    get_moment,
    get_moment_channels,
    get_moment_names,
    get_moment_tags,
    get_moment_times,
    get_notify_setup,
    get_recent_moments,
    get_recent_tags,
    get_reel,
    get_reel_list,
    get_reels_in,
    get_stream_recording,
    get_stream_recording_offset,
    get_stream_recordings,
    get_stream_starts,
    get_streamer_by_id,
    get_streamer_by_slug,
    get_streamers,
    get_subscription_drops,
    get_tag_counts,
    get_tuning,
    get_tuning_in_force,
    insert_chat_messages,
    insert_moment,
    insert_stream_recording,
    iter_channel_chat,
    iter_channel_chat_between,
    mark_moment_watched,
    put_compilation_reel,
    put_reel,
    recordings_saved_between,
    remove_channel_chat,
    remove_moment_tag,
    remove_streamer,
    rename_streamer,
    replace_notify_setup,
    replace_tuning,
    search_channel_chat,
    set_chat_delay,
    set_chat_identities,
    set_daily_summary_sent_for,
    set_flag,
    set_stream_recording_state,
    set_streamer_always_record,
    set_streamer_moments_auto_cut,
    set_streamer_own_tuning,
    set_streamer_stream_from_vod,
    set_streamer_tracking,
    set_vod_access,
    update_moment_audio_events,
    update_moment_clip_duration,
    update_moment_clip_path,
    update_moment_context,
    update_moment_downloaded,
    update_moment_frame_embedding,
    update_moment_heard,
    update_moment_heard_spans,
    update_moment_laughing,
    update_moment_notes,
    update_moment_promise,
    update_moment_rating,
    update_moment_sound_embedding,
    update_moment_sound_events,
    update_moment_stream_type,
    update_moment_subtitles,
    update_moment_title,
    update_moment_transcript,
    update_moment_type,
    update_moment_watch_url,
    update_moment_window_end,
    was_removed,
)
from .kick_client import (
    NoSuchChannel,
    get_app_access_token,
    get_channel_by_id,
    get_event_subscriptions,
    subscribe_chat_messages,
)
from .platforms import NoVod, StreamUrlError, Vod
from .recorder import CLIPS_DIR
from .recording_manager import RecorderError
from .stream_recording import STREAMS_DIR
from .timeutil import to_local_datetime
from .watchlist import EMOTE_SOURCES, add_to_watchlist, refresh_badge_pictures, refresh_emote_pictures
from .webhook_security import get_kick_public_key, verify_signature

LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
LOG_FILE = Path("data/logs/kick_clip_hunter.log")
LOG_FILE_MAX_BYTES = 10 * 1024 * 1024
LOG_FILE_BACKUPS = 10

logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
logger = logging.getLogger("kick_clip_hunter")


def _add_log_file() -> None:
    # The console is the only place the log otherwise goes, and its
    # scrollback is gone the moment the window closes or the app restarts -
    # which is exactly when it's needed to work out what went wrong. Capped
    # by rotation (chat logging is chatty) rather than growing forever.
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=LOG_FILE_MAX_BYTES, backupCount=LOG_FILE_BACKUPS, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT))
    logging.getLogger().addHandler(handler)
    # Under uvicorn its loggers don't propagate to the root logger, so its
    # startup lines and unhandled-exception tracebacks need the handler
    # directly.
    uvicorn_logger = logging.getLogger("uvicorn")
    if not uvicorn_logger.propagate:
        uvicorn_logger.addHandler(handler)


class _DropConnectionResetNoise(logging.Filter):
    """Drops asyncio's "Exception in callback ... _call_connection_lost"
    tracebacks for ConnectionResetError.

    On Windows the proactor event loop logs one whenever the other side
    (here: Kick's webhook sender, via the tunnel) closes a connection before
    the server's own shutdown of that socket runs. Nothing is lost - the
    request was already handled - but it's a 7-line ERROR several times an
    hour that buries real errors in the log.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        error = record.exc_info[1] if record.exc_info else None
        return not (isinstance(error, ConnectionResetError) and "_call_connection_lost" in record.getMessage())


logging.getLogger("asyncio").addFilter(_DropConnectionResetNoise())
_add_log_file()
if win_console.disable_quick_edit():
    logger.info("console QuickEdit mode disabled so a click in the window can't pause the app")

# recorder.py polls each live channel's variant playlist via httpx every few
# seconds (normal HLS reload cadence) - at INFO level httpx logs the full
# request line per call, and these playlist URLs run thousands of characters,
# so left alone this drowns out the app's own log within seconds of startup.
logging.getLogger("httpx").setLevel(logging.WARNING)


def _watchlist_slugs() -> list[str]:
    conn = get_connection()
    try:
        return [row["slug"] for row in get_streamers(conn)]
    finally:
        conn.close()


def _is_channel_tracked(slug: str) -> bool:
    """Whether a channel is tracked for clips cut from its stream as they
    are found: the recording loop has its stream come in while it is live."""
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
        return row is not None and _tracking_of(row) == dashboard_view.TRACKING_CLIPS
    finally:
        conn.close()


def _tracking_of(row) -> str:
    """What a watched channel is tracked for (dashboard_view.TRACKING_*). A
    channel of a platform whose channels are only recorded is tracked for
    nothing, whatever is stored."""
    if row["platform"] in platforms.RECORDED_ONLY:
        return dashboard_view.TRACKING_OFF
    return dashboard_view.tracking(bool(row["tracking_enabled"]), bool(row["chat_only"]), bool(row["moments_only"]))


def _is_tracked_by_chat(slug: str) -> bool:
    """Whether a channel is tracked through its chat alone - for the chat
    itself, or for the moments found in it, whose clips are cut from its
    VOD when they are asked for: the recording loop looks at whether it is
    live, and records nothing of it for that."""
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
        return row is not None and _tracking_of(row) in dashboard_view.TRACKED_BY_CHAT
    finally:
        conn.close()


def _streams_from_vod(slug: str) -> bool:
    """Whether a channel's stream is followed from its VOD rather than live:
    a Kick channel's, where that was chosen on the Channels page."""
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
        return row is not None and row["platform"] == platforms.KICK and bool(row["stream_from_vod"])
    finally:
        conn.close()


def _always_recorded_slugs() -> list[str]:
    """The channels whose every stream is kept whole (see
    _record_stream_by_itself). None while the service is shutting down."""
    if _shutdown_requested:
        return []
    conn = get_connection()
    try:
        return [row["slug"] for row in get_streamers(conn) if row["always_record"]]
    finally:
        conn.close()


# Runtime on/off switch, toggled from the dashboard and persisted in
# app_settings so it survives a restart. Held in memory too so the webhook
# hot path and the recording loop don't hit the DB on every message/tick.
# Chat watching and recording used to be two separate toggles, but neither
# one is useful without the other (a moment needs both a chat spike and
# buffered footage to turn into a clip), so they're one switch now. Maps the
# short dashboard name to its stored key.
SETTING_KEYS = {
    "watching": "watching_enabled",
    "transcript": "transcript_enabled",
    "audio_events": "audio_events_enabled",
    "frames": "frames_enabled",
    "sound_events": "sound_events_enabled",
    "notify_clips": "notify_clips_enabled",
    "notify_clip_videos": "notify_clip_videos_enabled",
    "notify_moments": "notify_moments_enabled",
    "notify_recordings": "notify_recordings_enabled",
    "notify_health": "notify_health_enabled",
    "notify_daily": "notify_daily_enabled",
}
# The per-clip analysis steps (everything but "watching") are pure data
# capture for a future classifier, and each one costs real CPU time on every
# single clip. They're individually switchable so that cost is only paid
# while that data is actually wanted; backfill_taste.py can fill in whatever
# was skipped later. (dashboard name, button label) in display order.
ANALYSIS_SETTINGS = [
    ("transcript", "Transcript"),
    ("audio_events", "Audio events"),
    ("sound_events", "Sound events"),
    ("frames", "Frame embeddings"),
]
# What notifications tell of (see notify.py), each switched on its own on
# the Settings page - all of it on to begin with, the clips themselves too:
# the clip alone, half a minute or so, goes where it fits. (dashboard name,
# button label) in display order.
NOTIFY_SETTINGS = [
    ("notify_clips", "Clips"),
    ("notify_clip_videos", "Clip videos"),
    ("notify_moments", "Moments"),
    ("notify_recordings", "Recordings"),
    ("notify_health", "Problems"),
    ("notify_daily", "Daily summary"),
]
# Used until a setting is first toggled from the dashboard.
SETTING_DEFAULTS = {
    "watching_enabled": True,
    "transcript_enabled": False,
    "audio_events_enabled": False,
    "frames_enabled": False,
    "sound_events_enabled": False,
    "notify_clips_enabled": True,
    "notify_clip_videos_enabled": True,
    "notify_moments_enabled": True,
    "notify_recordings_enabled": True,
    "notify_health_enabled": True,
    "notify_daily_enabled": True,
}
_flags: dict[str, bool] = {}

# Graceful shutdown, triggered from the dashboard: stop taking in new chat
# messages immediately (so no new moment starts once this is set), but keep
# the recording loop running as normal - an already-open moment session still
# needs live footage for its post-roll, and the background tasks it eventually
# spawns (clip cut, transcript, audio/frame/sound tagging) still need to run
# to completion. _background_tasks tracks all of that chained work; the
# process only actually exits once it (and any open moment session) is empty.
# A stream that is being kept whole is ended when the shutdown is asked for,
# and the making of its file is one more of those tasks.
_shutdown_requested = False
_background_tasks: set[asyncio.Task] = set()
# The event loop only holds a weak reference to a task, so one that nothing
# else refers to can be garbage-collected before it finishes - which, for the
# task that waits for in-flight work and then exits, would leave a "shutting
# down" service running forever. It deliberately isn't in _background_tasks:
# it is the thing waiting for that set to empty.
_shutdown_task: asyncio.Task | None = None


def _track_task(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


# Whether stored chat is being replayed through the detector right now: for a
# trial of settings, or to find the moments of a recording. One at a time: a
# replay keeps a processor busy for seconds on end, next to a service that
# has chat to keep up with.
_replay_running = False


def _one_replay_at_a_time() -> None:
    """Refuses, with a 409, to start a replay while another is running."""
    if _replay_running:
        raise HTTPException(
            status_code=409, detail="Another replay of stored chat is still running. Try again in a moment."
        )


SHUTDOWN_POLL_SECONDS = 5


async def _shutdown_when_idle() -> None:
    while _moment_sessions or _background_tasks:
        await asyncio.sleep(SHUTDOWN_POLL_SECONDS)
    logger.info("all in-flight moments finished - stopping recorders and exiting")
    await recording_manager.stop_all()
    # A plain process exit (rather than raising/returning) so this actually
    # ends the app regardless of what else the event loop is doing - signals
    # aren't a reliable way to ask a Windows process to shut down gracefully,
    # so this relies on having already stopped every recorder ourselves
    # above instead of leaving that to cleanup handlers that may not run.
    os._exit(0)


def _load_flags() -> None:
    conn = get_connection()
    try:
        for key in SETTING_KEYS.values():
            _flags[key] = get_flag(conn, key, default=SETTING_DEFAULTS[key])
    finally:
        conn.close()


# How often the running service re-checks that Kick still has every watched
# channel's chat subscription.
SUBSCRIPTION_CHECK_SECONDS = 600

# What the Health page is made from (see health.py): what the service has
# noticed since it started of the things it depends on. None of it is
# needed to run, all of it is forgotten by a restart - except the checks
# that found subscriptions missing, which are also kept in the database.
_started_at = datetime.now(timezone.utc)


@dataclass
class _Heard:
    """What has arrived at the webhook receiver: when the last delivery
    did, when the last chat message of each channel did (by broadcaster id,
    kept or not), and the deliveries turned away for their signature."""

    last_at: datetime | None = None
    chat_at: dict[int, datetime] = field(default_factory=dict)
    refused: int = 0
    last_refused_at: datetime | None = None


_heard = _Heard()
# What the last check of Kick's chat subscriptions found, and whether one is
# under way.
_subscriptions: health.SubscriptionCheck | None = None
_subscription_check_running = False


def _subscriptions_checked(watched: int, **found) -> health.SubscriptionCheck:
    """Keeps what a check of the subscriptions found; one that found some
    missing is also remembered past a restart."""
    global _subscriptions
    _subscriptions = check = health.SubscriptionCheck(at=datetime.now(timezone.utc), watched=watched, **found)
    drop = health.drop_of(check)
    if drop is not None:
        try:
            conn = get_connection()
            try:
                add_subscription_drop(conn, drop.stored())
            finally:
                conn.close()
        except Exception:
            # A note for the Health page; the check itself has done its work.
            logger.exception("could not keep a record of the dropped chat subscriptions")
    return check


async def _ensure_chat_subscriptions(report_all_present: bool = True) -> None:
    """Re-subscribe any watchlisted channel that has no chat.message.sent
    subscription on Kick.

    Kick silently drops event subscriptions to zero every so often with no
    error - chat just stops arriving for every channel until they're
    re-subscribed (see docs/operations.md). Reconciling on startup, and then every
    SUBSCRIPTION_CHECK_SECONDS while running, makes that self-healing instead
    of needing a restart or subscribe.py run by hand. It's check-then-subscribe
    (only the missing ones) so it never duplicates an existing subscription,
    and any API failure is logged but never blocks startup or stops the
    periodic check.

    One at a time: a check asked for from the Health page while the periodic
    one is under way would find the same channels missing and subscribe them
    twice. What a check found is kept for that page (_subscriptions_checked).
    """
    global _subscription_check_running
    if _subscription_check_running:
        return
    _subscription_check_running = True
    try:
        await _reconcile_chat_subscriptions(report_all_present)
    finally:
        _subscription_check_running = False


async def _reconcile_chat_subscriptions(report_all_present: bool) -> None:
    conn = get_connection()
    try:
        watch = [(row["broadcaster_user_id"], row["slug"]) for row in get_streamers(conn, platforms.KICK)]
    finally:
        conn.close()
    if not watch:
        _subscriptions_checked(0)
        return

    try:
        token = await get_app_access_token(settings.kick_client_id, settings.kick_client_secret)
        subscribed = {sub.get("broadcaster_user_id") for sub in await get_event_subscriptions(token)}
    except Exception as error:
        logger.exception("could not check chat subscriptions")
        _subscriptions_checked(len(watch), error=type(error).__name__)
        return

    missing = [(bid, slug) for bid, slug in watch if bid not in subscribed]
    if not missing:
        if report_all_present:
            logger.info("chat subscriptions present for all %d watched channels", len(watch))
        _subscriptions_checked(len(watch))
        return

    logger.warning(
        "re-subscribing %d channel(s) with no chat subscription: %s",
        len(missing), ", ".join(slug for _, slug in missing),
    )
    failed = []
    for bid, slug in missing:
        try:
            await subscribe_chat_messages(bid, token)
            logger.info("re-subscribed chat for %s", slug)
        except Exception:
            logger.exception("failed to re-subscribe chat for %s", slug)
            failed.append(slug)
    _subscriptions_checked(len(watch), missing=tuple(slug for _, slug in missing), failed=tuple(failed))


async def _keep_chat_subscriptions() -> None:
    """The periodic half of _ensure_chat_subscriptions: quiet while nothing
    is missing, so the log only shows the checks that found something."""
    while True:
        await asyncio.sleep(SUBSCRIPTION_CHECK_SECONDS)
        try:
            await _ensure_chat_subscriptions(report_all_present=False)
        except Exception:
            logger.exception("periodic chat subscription check failed")


# How often the tunnel Kick reaches the service through is looked at (see
# tunnel.py), and how old a look may be for the Health page to show it
# without looking again.
TUNNEL_CHECK_SECONDS = 300
TUNNEL_FRESH_SECONDS = 30

# The tunnel as it was last looked at, and when. The port is the one the
# service was last seen to answer on, which only a request can tell.
_funnel: tuple[datetime, tunnel.Funnel] | None = None
_served_port: int | None = None
# A look the Health page asked for that is still under way; held so that
# the event loop, which only holds tasks weakly, does not drop it.
_tunnel_look: asyncio.Task | None = None


async def _look_at_tunnel() -> tunnel.Funnel:
    global _funnel
    before = _funnel[1].state if _funnel else None
    funnel = await asyncio.to_thread(tunnel.look, _served_port)
    _funnel = (datetime.now(timezone.utc), funnel)
    if funnel.state != before:
        # Said when it changes, so that the log can be read for when it did.
        up = funnel.state in (tunnel.UP, tunnel.NOT_INSTALLED)
        logger.log(
            logging.INFO if up else logging.WARNING,
            "tunnel: %s%s", funnel.state, f" ({funnel.said})" if funnel.said else "",
        )
    return funnel


async def _keep_looking_at_tunnel() -> None:
    while True:
        try:
            await _look_at_tunnel()
        except Exception:
            logger.exception("could not look at the tunnel")
        await asyncio.sleep(TUNNEL_CHECK_SECONDS)


async def _refresh_emote_pictures() -> None:
    """Fetch every watched channel's 7TV emote set again, and the global
    emotes every channel has on top of its own, so chat on the dashboard is
    drawn with the pictures in use now - and its subscriber badges (see
    channel_badges.py), for the same reason.

    Channels change their sets all the time, and one added before pictures
    were stored has none at all. Only the pictures are refreshed here - what
    the detector listens for changes when someone asks for it (subscribe.py,
    refresh_emotes.py), not behind a restart. A set 7TV can't be asked
    about keeps the pictures it had, and so do badges that can't be.
    """
    try:
        logger.info("%d global 7TV emote picture(s) stored", await refresh_emote_pictures())
    except Exception:
        logger.exception("could not refresh the global 7TV emote pictures")

    conn = get_connection()
    try:
        # A channel of a platform no emote service knows has no set to fetch.
        watch = [
            (row["broadcaster_user_id"], row["slug"], row["platform"], row["platform_user_id"])
            for row in get_streamers(conn)
            if row["platform"] in EMOTE_SOURCES
        ]
    finally:
        conn.close()
    for broadcaster_user_id, slug, platform, platform_user_id in watch:
        try:
            count = await refresh_emote_pictures(broadcaster_user_id, platform, platform_user_id)
            logger.info("%d 7TV emote picture(s) stored for %s", count, slug)
        except Exception:
            logger.exception("could not refresh the 7TV emote pictures of %s", slug)
        try:
            count = await refresh_badge_pictures(broadcaster_user_id, slug, platform_user_id)
            logger.info("%d subscriber badge(s) stored for %s", count, slug)
        except Exception as error:
            logger.warning("could not refresh the subscriber badges of %s: %r", slug, error)


# What reads the chat of the Twitch channels on the watchlist (see
# twitch_chat.py), while the service is set up for Twitch; None otherwise.
_twitch_reader: twitch_chat.ChatReader | None = None


def _twitch_channels() -> list[twitch_chat.Channel]:
    """The Twitch channels whose chat is read: every one on the watchlist.
    What is done with it - kept, looked for moments in - is decided message
    by message, as for Kick's (see _take_chats)."""
    conn = get_connection()
    try:
        return [
            twitch_chat.Channel(row["broadcaster_user_id"], row["slug"], row["platform_user_id"])
            for row in get_streamers(conn, platforms.TWITCH)
        ]
    finally:
        conn.close()


def _start_reading_twitch_chat() -> twitch_chat.ChatReader | None:
    """The reader of Twitch's chat, if the service is set up for Twitch.
    It reads as the account the bot writes in Twitch's chat as, and the two
    share its token (see _twitch_token_keeper)."""
    global _twitch_reader, _twitch_tokens
    if not settings.twitch:
        _twitch_reader = None
        return None
    _twitch_tokens = twitch_auth.TokenKeeper(settings.twitch_client_id, settings.twitch_client_secret)
    _twitch_reader = twitch_chat.ChatReader(_twitch_channels, _take_chats, _twitch_tokens, settings.twitch_client_id)
    return _twitch_reader


# What reads the chat of the YouTube channels on the watchlist while they
# are live (see youtube_chat.py); None until the service has started it.
_youtube_reader: youtube_chat.ChatReader | None = None


def _youtube_channels() -> list[youtube_chat.Channel]:
    """The YouTube channels whose chat is read: every one on the watchlist,
    while it is live. What is done with it is decided message by message,
    as for Kick's (see _take_chats)."""
    conn = get_connection()
    try:
        return [
            youtube_chat.Channel(row["broadcaster_user_id"], row["slug"])
            for row in get_streamers(conn, platforms.YOUTUBE)
        ]
    finally:
        conn.close()


def _start_reading_youtube_chat() -> youtube_chat.ChatReader:
    """The reader of YouTube's chat. YouTube needs nothing set up."""
    global _youtube_reader
    _youtube_reader = youtube_chat.ChatReader(_youtube_channels, _take_chats)
    return _youtube_reader


# What reads the chat of the TikTok channels whose streams are being
# recorded (see tiktok_chat.py); None until the service has started it.
_tiktok_reader: tiktok_chat.ChatReader | None = None


def _tiktok_channels() -> list[tiktok_chat.Channel]:
    """The TikTok channels whose chat is read: those whose stream is being
    kept whole right now - a TikTok channel is watched for nothing else
    (see platforms.RECORDED_ONLY)."""
    return [
        tiktok_chat.Channel(kept.broadcaster_user_id, slug)
        for slug, kept in recording_manager.stream_recordings().items()
        if platforms.platform_of(slug) == platforms.TIKTOK
    ]


def _start_reading_tiktok_chat() -> tiktok_chat.ChatReader:
    """The reader of TikTok's chat. It needs nothing set up: its requests
    are signed without a key of Euler Stream's, up to a few thousand a day."""
    global _tiktok_reader
    tiktok_chat.use_sign_key(settings.euler_stream_api_key)
    _tiktok_reader = tiktok_chat.ChatReader(_tiktok_channels, _take_chats)
    return _tiktok_reader


# -- the bot in chat ----------------------------------------------------------
#
# What the bot writes in a channel's chat, and the commands it takes there
# (see chat_bot.py). Whether it writes in a channel at all, and which
# messages are its commands, is the channel's own to set (tuning.py).

# The token of the account the bot writes in Kick's chat as (kick_auth.py),
# and of the one Twitch's chat is read - and written - as: the chat reader
# and the bot share that, since a refresh token used twice signs the
# account out.
_kick_tokens: kick_auth.TokenKeeper | None = None
_twitch_tokens: twitch_auth.TokenKeeper | None = None
# What writes, and what has become of what it wrote.
_chat_bot: chat_bot.ChatBot | None = None
# The command messages carried out lately: each is carried out once.
_bot_commands = chat_bot.Recent()
# Sign-ins of the bot's Kick account that were started and have not come
# back yet, by what they will come back with (their state).
_kick_sign_ins: dict[str, kick_auth.SignIn] = {}


def _kick_bot_tokens() -> kick_auth.TokenKeeper:
    global _kick_tokens
    if _kick_tokens is None:
        _kick_tokens = kick_auth.TokenKeeper(settings.kick_client_id, settings.kick_client_secret)
    return _kick_tokens


def _twitch_token_keeper() -> twitch_auth.TokenKeeper:
    """The Twitch account's token: the chat reader's, once it has started."""
    global _twitch_tokens
    if _twitch_tokens is None:
        _twitch_tokens = twitch_auth.TokenKeeper(settings.twitch_client_id, settings.twitch_client_secret)
    return _twitch_tokens


def _bot_writer(platform: str) -> chat_bot.Writer | None:
    """How the bot writes on a platform - not at all on YouTube or TikTok,
    nor on Twitch while the service is not set up for it."""
    if platform == platforms.KICK:
        return chat_bot.KickWriter(_kick_bot_tokens())
    if platform == platforms.TWITCH and settings.twitch:
        return chat_bot.TwitchWriter(_twitch_token_keeper(), settings.twitch_client_id)
    return None


def _bot() -> chat_bot.ChatBot:
    global _chat_bot
    if _chat_bot is None:
        _chat_bot = chat_bot.ChatBot(_bot_writer)
    return _chat_bot


def _bot_channel(row) -> chat_bot.Channel:
    return chat_bot.Channel(
        broadcaster_user_id=row["broadcaster_user_id"],
        slug=row["slug"],
        platform=row["platform"],
        platform_user_id=row["platform_user_id"] or str(row["broadcaster_user_id"]),
    )


def _tell(
    broadcaster_user_id: int, text: str, about: chat_bot.Announcement | None = None, **fills: str
) -> None:
    """Has the bot write `text` in a watched channel's chat, if the channel
    has it writing there. A message `about` something the bot tells of by
    itself is written only where the channel has that switched on too, and
    in the channel's own words where it set them, with `fills` (and the
    channel's name) filled in; one about nothing is an answer to a command.
    In the background: nothing waits for it. What holds is the channel's
    settings as they are now."""
    conn = get_connection()
    try:
        row = get_streamer_by_id(conn, broadcaster_user_id)
        tuned = _tuning(conn, broadcaster_user_id)
    finally:
        conn.close()
    if row is None or not tuned.bot_writes:
        return
    if about is not None:
        if not getattr(tuned, about.switch):
            return
        text = chat_bot.worded(getattr(tuned, about.words), text, channel=row["slug"], **fills)
    _track_task(_bot().say(_bot_channel(row), text))


def _bot_command(conn, message: ChatMessage) -> str | None:
    """Which of the bot's commands a chat message is (tuning.RECORD, STOP,
    STATUS): one of its channel's, posted by its streamer or a moderator."""
    if not message.runs_channel:
        return None
    return _tuning(conn, message.broadcaster_user_id).bot_command(message.content)


def _record_on_command(row, asked_by: str) -> str | None:
    """Starts recording a channel's stream, as asked in its chat (by
    `asked_by`). What is answered: why not, where it isn't - otherwise
    nothing, as starting it says so itself (_start_stream_recording)."""
    slug = row["slug"]
    kept = recording_manager.stream_recording_of(slug)
    if kept is not None:
        return chat_bot.recording_already_words(kept.writer.seconds, waiting=not kept.writer.size)
    try:
        recording_id = _start_stream_recording(slug, row["broadcaster_user_id"], notify.CHAT, asked_by)
    except _NotStarted as refused:
        logger.warning("[%s] a recording asked for in chat was not started: %s", slug, refused.words)
        return chat_bot.NOT_STARTED_WORDS[refused.status_code == 409]
    logger.info("[%s] stream recording %d started - asked for in chat", slug, recording_id)
    return None


def _stop_on_command(row) -> str | None:
    """Ends the recording of a channel's stream, as asked in its chat - as
    the button on the Channels page does. What is answered where there was
    none to end; ending one says so itself (_end_stream_recording)."""
    slug = row["slug"]
    if recording_manager.stream_recording_of(slug) is None:
        return chat_bot.NOT_RECORDING_WORDS
    _end_stream_recording(slug, stream_recording.STOPPED)
    return None


def _status_answer(row) -> str:
    """How things stand for a channel, as the bot answers when asked."""
    slug, owner = row["slug"], row["broadcaster_user_id"]
    look = recording_manager.looks().get(slug)
    clips = None
    if look is not None and look.live_since is not None:
        conn = get_connection()
        try:
            clips = len(
                get_moment_times(
                    conn, owner, look.live_since, datetime.now(timezone.utc), not_for=dashboard_view.IMPORT_REASON
                )
            )
        finally:
            conn.close()
    kept = recording_manager.stream_recording_of(slug)
    return chat_bot.status_words(
        chat_bot.Status(
            watching=_flags.get("watching_enabled", True),
            tracked=bool(row["tracking_enabled"]),
            clips=clips,
            recording=kept is not None,
            seconds=kept.writer.seconds if kept else 0.0,
            waiting=kept is not None and not kept.writer.size,
            saving=any(save["channel"] == slug for save in _stream_saves.values()),
        )
    )


def _carry_out(message: ChatMessage, command: str) -> None:
    """Does what one of the bot's commands asks: starts or ends the
    recording of the channel's stream, says how things stand, or what the
    channel's commands are - answering in chat where the channel has the
    bot writing there. A message that comes again is not carried out again."""
    if not _bot_commands.first_time(message.message_id):
        return
    conn = get_connection()
    try:
        row = get_streamer_by_id(conn, message.broadcaster_user_id)
    finally:
        conn.close()
    if row is None:
        return
    logger.info("[%s] %s asked the bot to %s", row["slug"], message.sender or "?", command)
    if command == tuning.RECORD:
        answer = _record_on_command(row, message.sender)
    elif command == tuning.STOP:
        answer = _stop_on_command(row)
    elif command == tuning.HELP:
        answer = chat_bot.help_words(_tuning_now(row["broadcaster_user_id"]))
    else:
        answer = _status_answer(row)
    if answer:
        _tell(row["broadcaster_user_id"], answer)


# How often the bot looks whether a channel's stream has started, and whether
# its message of its own is due (see _bot_round).
BOT_ROUND_SECONDS = 30
# Which channels' streams have started since the last round.
_live_watch = chat_bot.LiveWatch()
# When each channel's message of its own was last said, by its id.
_repeated_at: dict[int, datetime] = {}


def _bot_round(now: datetime) -> None:
    """Has the bot say, in each channel that has it writing there, that the
    stream has started where it just has, and the channel's message of its
    own where that is due - from how the recording loop last saw each
    channel (recording_manager.looks)."""
    looks = recording_manager.looks()
    started = set(_live_watch.started({slug: look.live_since for slug, look in looks.items()}))
    conn = get_connection()
    try:
        streamers = get_streamers(conn)
    finally:
        conn.close()
    for row in streamers:
        owner, slug = row["broadcaster_user_id"], row["slug"]
        look = looks.get(slug)
        if slug in started:
            _tell(owner, chat_bot.live_words(bool(row["tracking_enabled"])), chat_bot.LIVE)
        tuned = _tuning_now(owner)
        live_since = look.live_since if look else None
        if not (tuned.bot_writes and tuned.bot_repeat_message):
            continue
        if chat_bot.repeat_due(now, live_since, _repeated_at.get(owner), tuned.bot_repeat_minutes):
            _repeated_at[owner] = now
            _tell(owner, chat_bot.worded(tuned.bot_repeat_message, "", channel=slug))


async def _keep_the_bot_talking() -> None:
    """Has the bot say what it says by itself at a time of its own (see
    _bot_round)."""
    while True:
        await asyncio.sleep(BOT_ROUND_SECONDS)
        try:
            _bot_round(datetime.now(timezone.utc))
        except Exception:
            logger.exception("the bot's round failed")


# -- notifications -------------------------------------------------------------
#
# What the service tells whoever runs it, on Telegram and Discord (see
# notify.py): where to, and which kinds, is set on the Settings page - and
# where to, for whatever the page never set, in .env.

# How often the Health page's judgement is looked at for what to tell of,
# and how long a part has to have been trouble on end before it is.
HEALTH_NOTE_SECONDS = 60
HEALTH_NOTE_AFTER_SECONDS = 120
# The day's summary goes out at this hour, local time, of the 24 hours
# before it - in the morning, the evening's streams over - and whether it
# is due is looked at this often. One missed while the service was not
# running goes out once it is again.
DAILY_SUMMARY_HOUR = 9
DAILY_SUMMARY_SECONDS = 60

# What sends the notes, and what has become of them - and the setup it was
# made by. Both are made again once the Settings page saves another.
_notifier: notify.Notifier | None = None
_note_setup = notify.Setup()
# The parts of the Health page that were told of as trouble.
_health_watch = notify.HealthWatch(HEALTH_NOTE_AFTER_SECONDS)


def _env_setup() -> notify.Setup:
    """Where .env says notes go."""
    return notify.Setup(
        telegram_bot_token=settings.telegram_bot_token,
        telegram_chat_id=settings.telegram_chat_id,
        telegram_api_url=settings.telegram_api_url,
        discord_webhook_url=settings.discord_webhook_url,
        dashboard_url=settings.dashboard_url,
    )


def _saved_setup() -> dict[str, str]:
    """What of where notes go was saved on the Settings page."""
    conn = get_connection()
    try:
        return get_notify_setup(conn)
    finally:
        conn.close()


def _notes() -> notify.Notifier:
    global _notifier, _note_setup
    if _notifier is None:
        _note_setup = notify.in_force(_env_setup(), _saved_setup())
        found = notify.destinations(
            _note_setup.telegram_bot_token,
            _note_setup.telegram_chat_id,
            _note_setup.discord_webhook_url,
            telegram_api_url=_note_setup.telegram_api_url,
            sleep=asyncio.sleep,
        )
        _notifier = notify.Notifier(found, sleep=asyncio.sleep)
    return _notifier


def _notifying(name: str) -> bool:
    """Whether notes of a kind (its switch's name) go out: there is
    somewhere to send them, and the switch is on."""
    key = SETTING_KEYS[name]
    return bool(_notes().destinations) and _flags.get(key, SETTING_DEFAULTS[key])


def _notify(name: str, note: notify.Note) -> None:
    """Sends a note of a kind where notes go, in the background - where
    notes of that kind go out at all."""
    if _notifying(name):
        _track_task(_notes().notify(note))


def _link(path: str) -> str | None:
    """Where a page of the dashboard is, for a note to lead to."""
    _notes()
    return notify.dashboard_link(_note_setup.dashboard_url, path)


def _clip_to_send(clip_path: Path, extent: "ClipExtent", folder: Path) -> Path:
    """The clip itself, without the footage around it, as a file in
    `folder` - or the clip's own file, where that is all it holds."""
    with recorder.clip_alone(clip_path, *extent) as alone:
        if alone == clip_path:
            return clip_path
        return Path(shutil.move(alone, folder / clip_path.name))


async def _notify_of_clip(moment, channel: str, clip_path: Path, extent: "ClipExtent") -> None:
    """Tells of a clip that was saved - with the clip itself, where that is
    switched on and a destination takes it."""
    conn = get_connection()
    try:
        said = _queue_activity(conn, [moment]).get(moment["id"], {}).get("said")
    finally:
        conn.close()
    note = notify.clip_note(
        channel,
        extent[1],
        moment["stream_elapsed_seconds"],
        said=said,
        reasons=dashboard_view.reason_words(moment["reason"], main_only=True),
        commanded=moment["reason"] == dashboard_view.COMMAND_REASON,
        link=_link(dashboard_view.review_url(moment=moment["id"])),
    )
    if not _notifying("notify_clip_videos"):
        await _notes().notify(note)
        return
    with tempfile.TemporaryDirectory(prefix="notify_") as folder:
        try:
            video = await asyncio.to_thread(_clip_to_send, clip_path, extent, Path(folder))
        except Exception:
            logger.warning(
                "[%s] the clip of moment %d could not be cut out to be sent", channel, moment["id"], exc_info=True
            )
            note, video = note.plus("The clip could not be cut out to be sent."), None
        await _notes().notify(note, video)


async def _notify_of_moment(moment) -> None:
    """Tells of a moment of a channel tracked for moments, no clip of it cut
    yet: with where it is watched in its stream's VOD, where that was found,
    and the dashboard, where its clip is asked for."""
    conn = get_connection()
    try:
        said = _queue_activity(conn, [moment]).get(moment["id"], {}).get("said")
    finally:
        conn.close()
    watch = None
    if moment["watch_url"]:
        title = platforms.TITLES.get(platforms.platform_of(moment["channel_slug"]), "")
        watch = (dashboard_view.watch_words(title), moment["watch_url"])
    await _notes().notify(
        notify.moment_note(
            moment["channel_slug"],
            moment["stream_elapsed_seconds"],
            said=said,
            reasons=dashboard_view.reason_words(moment["reason"], main_only=True),
            commanded=moment["reason"] == dashboard_view.COMMAND_REASON,
            watch=watch,
            link=_link(dashboard_view.review_url(moment=moment["id"])),
        )
    )


async def _keep_telling_of_health() -> None:
    """Looks at the Health page's judgement every HEALTH_NOTE_SECONDS, and
    tells of what changed in it."""
    while True:
        await asyncio.sleep(HEALTH_NOTE_SECONDS)
        try:
            _tell_of_health()
        except Exception:
            logger.exception("the Health page could not be looked at for notifications")


def _tell_of_health(now: datetime | None = None) -> None:
    """Tells of the parts of the Health page that have needed a look for
    HEALTH_NOTE_AFTER_SECONDS, and of the ones told of that look fine again
    (see notify.HealthWatch). With the switch off nothing is kept either:
    what is trouble once it is on again is told of as it is found. Not
    while the service is shutting down, which ends what it depends on."""
    if not _notifying("notify_health"):
        _health_watch.forget()
        return
    if _shutdown_requested:
        return
    conn = get_connection()
    try:
        streamers = get_streamers(conn)
    finally:
        conn.close()
    report = health.report(_health_facts(streamers, _right_now(streamers)["channels"]), _today())
    link = _link("/dashboard/health")
    for change in _health_watch.look(report, health.PARTS, now or datetime.now(timezone.utc)):
        _track_task(
            _notes().notify(notify.health_note(change.words, change.plural, change.said, change.trouble, link=link))
        )


async def _keep_summing_up_days() -> None:
    """Sends the day's summary once it is due (see _sum_up_day)."""
    while True:
        await asyncio.sleep(DAILY_SUMMARY_SECONDS)
        try:
            await _sum_up_day()
        except Exception:
            logger.exception("the day's summary could not be made")


def _utc_words(moment: datetime) -> str:
    """A moment as the database's times are compared with."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _day_figures(streamers, start: datetime, end: datetime) -> notify.Day:
    """What the stored rows say of the day from `start` to `end`."""
    since, until = _utc_words(start), _utc_words(end)
    conn = get_connection()
    try:
        clips = count_moments_between(conn, since, until)
        unrated = count_moments(conn, unrated=True)
        saved = recordings_saved_between(conn, since, until)
        chat = sum(count_chat_between(conn, row["broadcaster_user_id"], since, until) for row in streamers)
    finally:
        conn.close()
    return notify.Day(
        clips=clips,
        unrated=unrated,
        recordings=len(saved),
        recorded_seconds=sum(seconds for seconds, _ in saved),
        recorded_bytes=sum(size for _, size in saved),
        chat_messages=chat,
    )


async def _sum_up_day(now: datetime | None = None) -> bool:
    """Sends the summary of the last day where notes of it go, if one is due
    (see notify.summary_due) - and whether it did. A day is summed up once,
    whether or not its note got through: the Health page says if it did not."""
    if not _notifying("notify_daily") or _shutdown_requested:
        return False
    now = (now or datetime.now()).astimezone()
    conn = get_connection()
    try:
        streamers = get_streamers(conn)
        end = notify.summary_due(now, get_daily_summary_sent_for(conn), DAILY_SUMMARY_HOUR)
        if end is None:
            return False
        set_daily_summary_sent_for(conn, end)
    finally:
        conn.close()
    day = await asyncio.to_thread(_day_figures, streamers, end - timedelta(days=1), end)
    report = health.report(_health_facts(streamers, _right_now(streamers)["channels"]), _today())
    day = replace(
        day,
        health=report["lead"] if report["troubles"] else "Nothing on the Health page needs a look.",
        health_trouble=bool(report["troubles"]),
        free_bytes=stream_recording.free_bytes(),
    )
    _track_task(_notes().notify(notify.daily_note(day, link=_link("/dashboard"))))
    return True


def _say_where_notes_go() -> None:
    """Logs where notifications go, and what in .env keeps them from going
    where it was meant to. What the Settings page saved was checked as it
    was, so whatever is wrong is .env's."""
    names = [destination.name for destination in _notes().destinations]
    setup = _note_setup
    for trouble in notify.setup_trouble(
        setup.telegram_bot_token, setup.telegram_chat_id, setup.discord_webhook_url, setup.telegram_api_url
    ):
        logger.warning("notifications: %s", trouble)
    if names:
        logger.info("notifications go to %s", dashboard_view.list_words(names))


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _started_at
    _started_at = datetime.now(timezone.utc)
    _load_flags()
    _say_where_notes_go()
    _take_up_stream_recordings()
    await _ensure_chat_subscriptions()
    tasks = [
        # In the background: the dashboard works without them, 7TV being
        # slow or down must not hold up the start.
        asyncio.create_task(_refresh_emote_pictures()),
        asyncio.create_task(
            recording_manager.run_forever(
                _watchlist_slugs,
                lambda: _flags.get("watching_enabled", True),
                _is_channel_tracked,
                _stream_recording_over,
                _always_recorded_slugs,
                _record_stream_by_itself,
                _look_failed,
                _buffer_seconds,
                _is_tracked_by_chat,
                _streams_from_vod,
            )
        ),
        asyncio.create_task(_keep_chat_subscriptions()),
        asyncio.create_task(_keep_knowing_vod_access()),
        asyncio.create_task(_keep_looking_at_tunnel()),
        asyncio.create_task(_keep_telling_of_health()),
        asyncio.create_task(_keep_summing_up_days()),
        asyncio.create_task(_keep_the_bot_talking()),
        asyncio.create_task(_keep_making_reels()),
    ]
    reader = _start_reading_twitch_chat()
    if reader is not None:
        tasks.append(asyncio.create_task(reader.run_forever()))
    tasks.append(asyncio.create_task(_start_reading_youtube_chat().run_forever()))
    tasks.append(asyncio.create_task(_start_reading_tiktok_chat().run_forever()))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        # Let each finish what it does when it is stopped - the chat reader
        # closes its connection.
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(lifespan=lifespan)
settings = load_settings()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
# The dashboard's stylesheet, script and font. Their content types are set
# here rather than left to the system: on Windows they come from the
# registry, where ".js" is often mapped to something else, and a browser
# ignores a stylesheet that is not served as text/css.
STATIC_DIR = Path(__file__).parent / "static"
for _content_type, _extension in (
    ("text/css", ".css"),
    ("text/javascript", ".js"),
    ("font/ttf", ".ttf"),
    ("image/svg+xml", ".svg"),
):
    mimetypes.add_type(_content_type, _extension)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

Path("data/clips").mkdir(parents=True, exist_ok=True)
app.mount("/clips", StaticFiles(directory="data/clips"), name="clips")
# The streams that were kept whole, for the Recordings page to play.
STREAMS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/streams", StaticFiles(directory=STREAMS_DIR.as_posix()), name="streams")

# What is stored of the Settings page's values (see tuning.py), by owner:
# the ones for every channel and those of each channel that goes by its own
# (of any other channel, only what is a channel's alone).
# The webhook asks for a channel's settings with every message, so they are
# read once and kept; saving a setting drops them.
_tuning_values: dict[int, dict[str, tuning.Value]] | None = None

# Channel keyword weights rarely change (only when re-subscribing/refreshing
# emotes, or when the channel's settings do), so we cache them per-process
# instead of hitting the DB on every single chat message.
_channel_keywords_cache: dict[int, detector.KeywordWeights] = {}

# Stream start times don't need to be looked up on every message - only when
# a moment fires - and barely change within a single stream, so a short
# cache keeps us from hammering the channels endpoint. Kept by the channel's
# id, as a Kick channel is asked for by it: the name its chat comes under
# need not be one Kick's API finds it by just after it renamed itself.
_stream_start_cache: dict[int, tuple[datetime | None, float]] = {}
STREAM_INFO_CACHE_SECONDS = 120


# What was last stored of each chatter's identity (name colour and badges),
# by (channel, name). A platform sends it with every message and it hardly
# ever changes, so this is what keeps it from being written every time: only
# someone not seen since the start, or seen changed, costs a write.
_chat_identity_cache: dict[tuple[int, str], chat_identity.Identity] = {}
# Past this many chatters the cache is simply started over - each of them
# then costs one more write the next time they speak.
CHAT_IDENTITY_CACHE_LIMIT = 50_000


def _remember_chat_identities(conn, messages: Iterable[ChatMessage]) -> None:
    """Stores the identities of the senders of messages that are new or
    changed since they were last stored - all of them in one go."""
    latest = {
        (message.broadcaster_user_id, message.sender): message.identity
        for message in messages
        if message.identity is not None and message.sender
    }
    changed = {key: identity for key, identity in latest.items() if _chat_identity_cache.get(key) != identity}
    if not changed:
        return
    set_chat_identities(conn, [(owner, name, *identity) for (owner, name), identity in changed.items()])
    for key, identity in changed.items():
        if len(_chat_identity_cache) >= CHAT_IDENTITY_CACHE_LIMIT:
            _chat_identity_cache.clear()
        _chat_identity_cache[key] = identity


def _tuning(conn, broadcaster_user_id: int) -> tuning.Tuning:
    """The settings the service goes by for a channel: what was set for all
    channels, the channel's own on top where it goes by them (what holds of
    a channel's own either way, like its clip commands and what the bot
    says in its chat, either way), and the constants
    for everything nobody set (see tuning.py)."""
    global _tuning_values
    if _tuning_values is None:
        in_force = get_tuning_in_force(conn, tuning.EITHER_WAY)
        _tuning_values = {owner: tuning.stored(texts) for owner, texts in in_force.items()}
    own = _tuning_values.get(broadcaster_user_id) if broadcaster_user_id != TUNING_FOR_ALL else None
    return tuning.tuned(_tuning_values.get(TUNING_FOR_ALL, {}), own)


def _tuning_now(broadcaster_user_id: int) -> tuning.Tuning:
    """The same, for a caller with no connection of its own: one is opened
    only where the settings have to be read."""
    if _tuning_values is not None:
        return _tuning(None, broadcaster_user_id)
    conn = get_connection()
    try:
        return _tuning(conn, broadcaster_user_id)
    finally:
        conn.close()


def _buffer_seconds(slug: str) -> float:
    """How far back a channel's recorder keeps its stream: as far as its
    clips need under its settings now (tuning.buffer_seconds). A channel no
    longer on the watchlist - recorded still, for a stream kept whole - keeps
    as much as any clip could need."""
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
        if row is None:
            return recorder.BUFFER_RETENTION_SECONDS
        return tuning.buffer_seconds(_tuning(conn, row["broadcaster_user_id"]))
    finally:
        conn.close()


def _own_values(conn, streamer) -> dict[str, tuning.Value]:
    """What a watched channel has of its own that is in force: all of it
    where it goes by its own settings, otherwise only what is a channel's
    alone."""
    mine = tuning.stored(get_tuning(conn, streamer["broadcaster_user_id"]))
    return mine if streamer["own_tuning"] else tuning.either_way(mine)


def _forget_tuning() -> None:
    """Has the settings read again the next time they are asked for - and
    the keyword weights, which are worked out from them."""
    global _tuning_values
    _tuning_values = None
    _channel_keywords_cache.clear()


def _channel_keywords(conn, broadcaster_user_id: int) -> detector.KeywordWeights:
    """The channel's 7TV emote names the detector listens for, with what
    each weighs under the channel's settings."""
    if broadcaster_user_id not in _channel_keywords_cache:
        _channel_keywords_cache[broadcaster_user_id] = detector.keyword_weights(
            get_channel_keywords(conn, broadcaster_user_id), _tuning(conn, broadcaster_user_id).detector
        )
    return _channel_keywords_cache[broadcaster_user_id]


async def _stream_elapsed_seconds(channel_slug: str, broadcaster_user_id: int) -> int | None:
    """How far into its stream a channel is now; None while it is not live."""
    cached = _stream_start_cache.get(broadcaster_user_id)
    now = time.monotonic()
    if cached is None or now - cached[1] > STREAM_INFO_CACHE_SECONDS:
        status = await streams.live_status(channel_slug, broadcaster_user_id)
        _stream_start_cache[broadcaster_user_id] = (status.started_at, now)

    start_time, _ = _stream_start_cache[broadcaster_user_id]
    if start_time is None:
        return None
    return int((datetime.now(timezone.utc) - start_time).total_seconds())


# A Kick channel can rename itself. It is kept by its id, which stays, and
# its chat comes under the new name from then on - but the watchlist has the
# old one, by which Kick no longer finds its stream. The rename is noticed
# two ways: chat arriving under a name that is not the watchlist's, or Kick
# knowing no channel by the watchlist's name when the recording loop asks.
# Either way Kick is asked what the channel is called now, by its id, and
# the watchlist follows it (_follow_rename).
#
# The name each Kick channel's chat last came under, by channel id: chat
# under another one is what has the watchlist's name checked.
_chat_names_seen: dict[int, str] = {}
# When Kick was last asked for a channel's name because the loop could not
# find it, by channel id. A channel that is really gone would otherwise be
# asked about every round.
_renames_asked_at: dict[int, float] = {}
RENAME_ASK_SECONDS = 600


def _notice_chat_name(conn, message: ChatMessage) -> None:
    """Has the watchlist's name of a Kick channel checked against Kick's
    when its chat comes under another one."""
    owner, name = message.broadcaster_user_id, message.channel
    if _chat_names_seen.get(owner) == name or platforms.platform_of(name) != platforms.KICK:
        return
    _chat_names_seen[owner] = name
    row = get_streamer_by_id(conn, owner)
    # Kick sends its names in small letters; the watchlist keeps the one a
    # channel was added under, which may have capitals.
    if row is not None and row["platform"] == platforms.KICK and row["slug"].lower() != name.lower():
        _track_task(_follow_rename(owner))


async def _look_failed(slug: str, error: Exception) -> None:
    """What the recording loop calls when a look at a channel fails (see
    recording_manager.run_forever): a Kick channel that Kick knows no
    channel by the name of may have renamed itself."""
    if not isinstance(error, NoSuchChannel):
        return
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
    finally:
        conn.close()
    if row is None or row["platform"] != platforms.KICK:
        return
    owner = row["broadcaster_user_id"]
    asked = _renames_asked_at.get(owner)
    if asked is not None and time.monotonic() - asked < RENAME_ASK_SECONDS:
        return
    _renames_asked_at[owner] = time.monotonic()
    await _follow_rename(owner)


async def _follow_rename(broadcaster_user_id: int) -> str | None:
    """Asks Kick what a watched channel is called now, and has the watchlist
    follow it if it renamed itself. Returns its new name, or None if it is
    still called what the watchlist says (or Kick knows it no more).

    What is kept of a channel by its id goes with it as it is. What is kept
    by name stays under the old one: its past moments and chat, and its
    stream recordings - a recording that runs goes on, in its folder. The
    chat delay set for it is carried over to the new name, which is what its
    chat and moments come under from now on."""
    try:
        token = await get_app_access_token(settings.kick_client_id, settings.kick_client_secret)
        channel = await get_channel_by_id(broadcaster_user_id, token)
    except NoSuchChannel:
        logger.warning("Kick knows no channel of broadcaster %d any more - left on the watchlist", broadcaster_user_id)
        return None
    except httpx.HTTPError as error:
        logger.warning("could not ask Kick what channel %d is called now: %r", broadcaster_user_id, error)
        return None
    new = str(channel.get("slug") or "")
    conn = get_connection()
    try:
        row = get_streamer_by_id(conn, broadcaster_user_id)
        if row is None or row["platform"] != platforms.KICK or not new or new.lower() == row["slug"].lower():
            return None
        old = row["slug"]
        try:
            rename_streamer(conn, broadcaster_user_id, new)
        except sqlite3.IntegrityError:
            logger.error("[%s] renamed itself on Kick to %s, which another watched channel is called", old, new)
            return None
        _carry_chat_delay(conn, broadcaster_user_id, new)
        add_channel_rename(conn, health.Rename(datetime.now(timezone.utc), old, new).stored())
    finally:
        conn.close()
    recording_manager.rename(old, new)
    logger.warning("[%s] renamed itself on Kick to %s - the watchlist follows it", old, new)
    return new


def _carry_chat_delay(conn, broadcaster_user_id: int, new: str) -> None:
    """Gives a channel's new name the chat delay that was set for it under
    the name of its newest moments, unless one is set for the new name."""
    if get_chat_delay(conn, new) is not None:
        return
    for name in get_moment_names(conn, broadcaster_user_id):
        seconds = get_chat_delay(conn, name) if name != new else None
        if seconds is not None:
            set_chat_delay(conn, new, seconds)
            return


async def _create_clip_background(
    moment_id: int,
    channel: str,
    window_start: datetime,
    window_end: datetime,
    tuned: tuning.Tuning,
) -> None:
    # `tuned` is how the channel was set up when the moment fired: how far
    # the clip reaches either side of the reaction and how much footage goes
    # into its file around it.
    #
    # Neither the post-roll footage nor the context that goes into the file
    # after the clip exists yet at the instant a moment closes - wait for it
    # to actually be published and downloaded before looking for it, or the
    # file comes out truncated: without its context, or cut off right at the
    # exciting part.
    await asyncio.sleep(tuned.post_roll_seconds + tuned.context_after_seconds + recorder.CLIP_SETTLE_SECONDS)
    try:
        clip = await recording_manager.create_clip_for_moment(
            channel, window_start, window_end, f"moment_{moment_id}.mp4", **tuned.framing()
        )
    except RecorderError:
        logger.info("[%s] no buffered footage yet for moment %d", channel, moment_id)
        return
    except StreamUrlError:
        logger.info("[%s] moment %d: stream not live, can't fetch fresh URL", channel, moment_id)
        return
    except Exception:
        logger.exception("[%s] clip creation failed for moment %d", channel, moment_id)
        return

    clip_path = clip.path
    conn = get_connection()
    try:
        # Stored with the stretch of the broadcast it really holds, which is
        # what lets the dashboard line chat up with the picture, and with how
        # much footage the file has either side of it.
        update_moment_clip_path(
            conn,
            moment_id,
            clip_path.relative_to(CLIPS_DIR).as_posix(),
            clip_start=clip.started_at.isoformat(),
            clip_duration=clip.duration,
            context_before=clip.context_before,
            context_after=clip.context_after,
        )
        moment = get_moment(conn, moment_id)
    finally:
        conn.close()
    if moment is None:
        # Removed while its clip was being cut.
        clip_path.unlink(missing_ok=True)
        logger.info("[%s] clip of moment %d thrown away: the moment was removed", channel, moment_id)
        return
    _tell(
        moment["broadcaster_user_id"],
        chat_bot.clip_words(clip.duration, moment["stream_elapsed_seconds"]),
        chat_bot.CLIP,
        length=chat_bot.length_words(clip.duration),
        stream_time=dashboard_view.stream_time_words(moment["stream_elapsed_seconds"]) or "",
    )
    logger.info(
        "[%s] clip saved for moment %d: %s (%.0f s, with %.0f s before it and %.0f s after)",
        channel, moment_id, clip_path, clip.duration, clip.context_before, clip.context_after,
    )
    extent = (clip.context_before, clip.duration, clip.context_after)
    if _notifying("notify_clips"):
        _track_task(_notify_of_clip(moment, channel, clip_path, extent))
    for analyse in _analysis_steps():
        _track_task(analyse(moment_id, channel, clip_path, extent))


# Where a clip lies in its file: seconds of context before it, its own
# length, seconds of context after it.
ClipExtent = tuple[float, float, float]


def _on_clip_alone(analyse, clip_path: Path, extent: ClipExtent):
    """Runs an analysis step on the clip itself. Its file also holds the
    footage either side of it, and what a step finds is stored as a
    description of the moment, not of the minute around it."""
    with recorder.clip_alone(clip_path, *extent) as alone:
        return analyse(alone)


async def _transcribe_clip_background(moment_id: int, channel: str, clip_path: Path, extent: ClipExtent) -> None:
    # CPU-bound (faster-whisper) - runs off the event loop via to_thread, and
    # as its own task so a slow transcription never delays the clip being
    # marked ready on the dashboard.
    try:
        transcript = await asyncio.to_thread(_on_clip_alone, transcriber.transcribe_clip, clip_path, extent)
    except Exception:
        logger.exception("[%s] transcription failed for moment %d", channel, moment_id)
        return

    conn = get_connection()
    try:
        update_moment_transcript(conn, moment_id, transcript)
    finally:
        conn.close()
    logger.info("[%s] transcript saved for moment %d (%d chars)", channel, moment_id, len(transcript))


async def _detect_audio_events_background(
    moment_id: int, channel: str, clip_path: Path, extent: ClipExtent
) -> None:
    # CPU-bound (SenseVoice via funasr) - same to_thread/own-task treatment
    # as transcription, and independent of it: one failing never blocks the
    # other or the clip being marked ready on the dashboard.
    try:
        tags = await asyncio.to_thread(_on_clip_alone, audio_events.detect_audio_events, clip_path, extent)
    except Exception:
        logger.exception("[%s] audio event detection failed for moment %d", channel, moment_id)
        return

    conn = get_connection()
    try:
        update_moment_audio_events(conn, moment_id, tags)
    finally:
        conn.close()
    logger.info("[%s] audio events saved for moment %d: %s", channel, moment_id, tags)


async def _encode_frames_background(moment_id: int, channel: str, clip_path: Path, extent: ClipExtent) -> None:
    # CPU-bound (ffmpeg frame extraction + SigLIP2) - same to_thread/own-task
    # treatment as transcription.
    try:
        embedding = await asyncio.to_thread(_on_clip_alone, frame_encoder.encode_clip, clip_path, extent)
    except Exception:
        logger.exception("[%s] frame encoding failed for moment %d", channel, moment_id)
        return
    if not embedding:
        logger.info("[%s] no frames extracted for moment %d, skipping", channel, moment_id)
        return

    conn = get_connection()
    try:
        update_moment_frame_embedding(conn, moment_id, embedding)
    finally:
        conn.close()
    logger.info("[%s] frame embedding saved for moment %d (%d bytes)", channel, moment_id, len(embedding))


async def _tag_sound_events_background(moment_id: int, channel: str, clip_path: Path, extent: ClipExtent) -> None:
    # CPU-bound (ffmpeg audio extraction + PANNs) - same to_thread/own-task
    # treatment as transcription, and independent of audio_events.py's
    # SenseVoice tagging: one failing never blocks the other.
    try:
        tags, embedding = await asyncio.to_thread(
            _on_clip_alone, sound_events.tag_sound_events, clip_path, extent
        )
    except Exception:
        logger.exception("[%s] sound event tagging failed for moment %d", channel, moment_id)
        return

    conn = get_connection()
    try:
        update_moment_sound_events(conn, moment_id, tags)
        if embedding:
            update_moment_sound_embedding(conn, moment_id, embedding)
    finally:
        conn.close()
    logger.info("[%s] sound events saved for moment %d: %s", channel, moment_id, tags)


def _analysis_steps() -> list:
    """The per-clip analysis steps that are switched on right now. Each is
    called with a moment's id, its channel, its file and where the clip
    lies in that file."""
    steps = (
        ("transcript_enabled", _transcribe_clip_background),
        ("audio_events_enabled", _detect_audio_events_background),
        ("frames_enabled", _encode_frames_background),
        ("sound_events_enabled", _tag_sound_events_background),
    )
    return [analyse for flag, analyse in steps if _flags.get(flag)]


# A detected moment isn't cut into a clip right away. It stays "open" for a
# short while, and if new people keep piling into the reaction after it fired
# (detector.reaction_active) its end is pushed out, so a reaction that really
# does keep going gets one clip covering all of it. Most moments don't earn
# that and close at their base length once chat has been quiet for a while;
# there is a hard cap either way. Only then is the clip cut - if enough people
# laughed around the moment for it to be kept at all (_laughing_enough; a
# moment that is not is removed, row and all, before any of it is cut or
# announced). How long quiet,
# how hard a cap and how long a clip are the channel's settings - see
# tuning.py for what they are recommended to be, and why.


@dataclass
class _MomentSession:
    moment_id: int
    channel: str
    window_start: datetime
    trigger_time: datetime
    window_end: datetime  # pushed out while the reaction continues
    last_active: datetime  # last time the reaction was still above sustain
    # When the moment fired on the detector's (monotonic) clock - only
    # reactions newer than this can extend it.
    triggered_at: float
    # The channel's settings as they stood when the moment fired. It is seen
    # through under these - how long it may stay open, what keeps it open,
    # how its clip is cut - whatever is saved in the meantime.
    tuned: tuning.Tuning
    # What it takes to keep the moment once it closes (_laughing_enough): how
    # big the chat was when it fired, and the channel's 7TV laugh emotes.
    baseline_unique_senders: int = 0
    laugh_names: tuple[str, ...] = ()
    # Asked for in chat, when it was made or while it was open: kept however
    # few laughed.
    asked_for: bool = False
    # Of a channel tracked for moments as it fired: no clip is cut when it
    # closes, it is told of, its clip cut from the VOD once asked for.
    on_request: bool = False


# One open moment per channel at a time.
_moment_sessions: dict[str, _MomentSession] = {}

# What a moment made on command is stored with in place of what the detector
# measured: it measured nothing.
_COMMANDED = detector.Spike(
    reasons=[dashboard_view.COMMAND_REASON],
    score=0.0,
    message_count=0,
    baseline_message_rate=0.0,
    current_message_rate=0.0,
    emote_count=0,
    keyword_hits=0,
)


def _session_should_close(session: _MomentSession, reaction_is_active: bool, now: datetime) -> bool:
    """Pure decision for one poll tick: extend the open moment if the reaction
    is still going, and report whether it's time to close it.
    """
    if reaction_is_active:
        session.last_active = now
        session.window_end = now
    if (now - session.trigger_time).total_seconds() >= session.tuned.max_open_seconds:
        return True
    return (now - session.last_active).total_seconds() >= session.tuned.quiet_seconds


def _laughing_enough(session: _MomentSession, laughing: int) -> bool:
    """Whether a closed moment is kept, `laughing` people having laughed
    around it (see detector.KEEP_LAUGHING_PER_ROOT). One asked for in chat
    always is."""
    return session.asked_for or laughing >= detector.laughing_needed(
        session.baseline_unique_senders, session.tuned.detector
    )


async def _run_moment_session(session: _MomentSession) -> None:
    try:
        while True:
            await asyncio.sleep(tuning.MOMENT_SESSION_POLL_SECONDS)
            now = datetime.now(timezone.utc)
            still_reacting = detector.reaction_active(
                session.channel, since=session.triggered_at, settings=session.tuned.detector
            )
            if _session_should_close(session, still_reacting, now):
                break
    finally:
        # Free the channel as soon as the moment closes (or the task is
        # cancelled at shutdown) so a fresh reaction can open a new moment
        # while this one's clip is still being cut.
        _moment_sessions.pop(session.channel, None)

    # Whoever laughs is counted up to a minute after the moment fired,
    # however soon it closed - its clip waits for footage after it anyway. A
    # moment asked for in chat is counted too, though it is kept whatever
    # the count: the queue can be ordered by it.
    until = session.triggered_at + detector.KEEP_LAUGHING_SECONDS
    if until > time.monotonic():
        await asyncio.sleep(until - time.monotonic())
    laughing = detector.laughing_people(
        session.channel,
        session.triggered_at - detector.SHORT_WINDOW_SECONDS,
        until,
        session.laugh_names,
        session.tuned.detector,
    )
    if not _laughing_enough(session, laughing):
        conn = get_connection()
        try:
            delete_moment(conn, session.moment_id)
        finally:
            conn.close()
        logger.info(
            "[%s] moment %d dropped: %d people laughed, %d needed in a chat of %d",
            session.channel, session.moment_id, laughing,
            detector.laughing_needed(session.baseline_unique_senders, session.tuned.detector),
            session.baseline_unique_senders,
        )
        return

    conn = get_connection()
    try:
        update_moment_window_end(conn, session.moment_id, session.window_end.isoformat())
        update_moment_laughing(conn, session.moment_id, laughing)
        reaction = (session.window_end - session.window_start).total_seconds()
        update_moment_promise(
            conn,
            session.moment_id,
            session.baseline_unique_senders,
            promise.promise(laughing, reaction, session.baseline_unique_senders),
        )
    finally:
        conn.close()
    logger.info(
        "[%s] moment %d closed after %.0fs reaction",
        session.channel, session.moment_id,
        (session.window_end - session.window_start).total_seconds(),
    )
    if session.on_request:
        _track_task(_moment_kept(session))
        return
    _track_task(
        _create_clip_background(
            session.moment_id, session.channel, session.window_start, session.window_end, session.tuned
        )
    )


async def _moment_kept(session: _MomentSession) -> None:
    """What becomes of a moment of a channel tracked for moments once it is
    kept, in place of its clip being cut: where it is watched in its stream's
    VOD - from where its clip would begin, by the VOD's own clock on Kick -
    is looked up and kept with it, and it is told of where notes of moments
    go. Its clip is cut from the VOD once it is asked for (POST
    /moments/{id}/clip) - or, where the channel has them cut by themselves
    (streamers.moments_auto_cut), right away: as soon as the VOD holds it."""
    first_at = session.tuned.clip_span(session.window_start, session.window_end)[0]
    # On Kick by the VOD's own clock, where its playlist can be read: where
    # the review page's player of it goes, and the clip is cut by. Twitch's
    # past broadcast has no clock of its own.
    into = None
    if platforms.platform_of(session.channel) == platforms.KICK:
        try:
            into = (await _vod_place(session.channel, first_at))[1]
        except (NoVod, vod_footage.FootageError) as error:
            logger.info(
                "[%s] moment %d is placed in its VOD by the start Kick lists: %s",
                session.channel, session.moment_id, error,
            )
        except Exception:
            logger.warning(
                "[%s] moment %d could not be placed by its VOD's clock",
                session.channel, session.moment_id, exc_info=True,
            )
    try:
        watch = await streams.watch_link(session.channel, first_at, into)
    except NoVod as error:
        watch = None
        logger.info("[%s] moment %d is in no VOD to watch it in: %s", session.channel, session.moment_id, error)
    except Exception:
        watch = None
        logger.warning(
            "[%s] where moment %d is watched could not be found", session.channel, session.moment_id, exc_info=True
        )
    conn = get_connection()
    try:
        if watch is not None:
            update_moment_watch_url(conn, session.moment_id, watch)
        moment = get_moment(conn, session.moment_id)
        streamer = get_streamer_by_id(conn, moment["broadcaster_user_id"]) if moment is not None else None
    finally:
        conn.close()
    if moment is None:
        # Removed meanwhile.
        return
    # As the channel is set now: switched since the moment fired, the switch
    # holds for it too. Not while it is no longer tracked for moments.
    automatic = (
        streamer is not None
        and bool(streamer["moments_auto_cut"])
        and _tracking_of(streamer) == dashboard_view.TRACKING_MOMENTS
    )
    if automatic and not _vod_clip_busy(session.moment_id):
        logger.info("[%s] moment %d kept - its clip is cut from the VOD by itself", session.channel, session.moment_id)
        _vod_clips[session.moment_id] = {"state": dashboard_view.FOOTAGE_FINDING}
        _track_task(
            _cut_from_vod_background(
                session.moment_id, session.channel, moment["broadcaster_user_id"], _moment_window(moment)
            )
        )
    else:
        logger.info(
            "[%s] moment %d kept - its clip is cut from the VOD once asked for", session.channel, session.moment_id
        )
    if _notifying("notify_moments"):
        await _notify_of_moment(moment)


# -- streams kept whole --------------------------------------------------------
#
# A stream recording is started and stopped from the Channels page (see
# stream_recording.py for what one is, recording_manager.py for what keeps
# it going). What is seen to here is its row, and the task that makes its
# file once it is over.

# Stream recordings that are being made into their files right now, by id:
# whose stream it is, and how much footage it had when it ended (None for
# one taken up again after a restart).
_stream_saves: dict[int, dict] = {}


def _stream_recordings_not_over() -> dict[int, dict]:
    """What the pages say of each stream recording that runs or is being
    made into its file (see dashboard_view.recording_state), by recording,
    with the channel it is of."""
    on_air = set(recording_manager.recording_channels())
    states = {
        recording_id: {
            **dashboard_view.recording_state(recording_id, running=False, seconds=save["seconds"]),
            "channel": save["channel"],
        }
        for recording_id, save in _stream_saves.items()
    }
    for slug, kept in recording_manager.stream_recordings().items():
        states[kept.recording_id] = {
            **dashboard_view.recording_state(
                kept.recording_id,
                running=True,
                on_air=slug in on_air,
                seconds=kept.writer.seconds,
                size=kept.writer.size,
            ),
            "channel": slug,
        }
    return states


def _by_channel(not_over: dict[int, dict]) -> dict[str, dict]:
    """The same by channel. One that has a recording running and its last
    one still being saved is said to be recording."""
    states: dict[str, dict] = {}
    for state in sorted(not_over.values(), key=lambda state: state["running"]):
        states[state["channel"]] = state
    return states


def _recordings_mark(not_over: dict[int, dict], total: int) -> str:
    """Different whenever the list of recordings would read differently: one
    was added or removed, or went from running to being saved to done. The
    Recordings page compares it with the one it was made with."""
    standing = (f"{recording_id}{'r' if state['running'] else 's'}" for recording_id, state in sorted(not_over.items()))
    return f"{total}:{','.join(standing)}"


def _save_stream_recording_soon(
    recording_id: int, channel: str, folder: Path, seconds: float | None, size: int
) -> None:
    """Has a stream recording that is over made into its file."""
    _stream_saves[recording_id] = {"channel": channel, "seconds": seconds}
    recording_manager.hold_room(recording_id, size)
    _track_task(_save_stream_recording(recording_id, channel, folder))


async def _save_stream_recording(recording_id: int, channel: str, folder: Path) -> None:
    # Copying hours of footage takes minutes: off the event loop, and as a
    # tracked task so a shutdown waits for it. A save that is cut short all
    # the same leaves the row saying "saving", and the next start takes it
    # up again.
    try:
        parts: list[stream_recording.Part] = []
        started = stream_recording.kept_from(folder)
        if started is not None:
            name = stream_recording.file_name(channel, recording_id, started.astimezone())
            output = stream_recording.channel_folder(channel) / name
            parts = await asyncio.to_thread(stream_recording.save, folder, output)
        conn = get_connection()
        try:
            asked = get_stream_recording(conn, recording_id)
            ended_by = asked["ended_by"] if asked is not None else None
            if parts:
                size = output.stat().st_size
                finish_stream_recording(
                    conn,
                    recording_id,
                    state=stream_recording.READY,
                    file_path=output.relative_to(STREAMS_DIR).as_posix(),
                    started_at=parts[0].started_at.isoformat(),
                    ended_at=parts[-1].ended_at.isoformat(),
                    duration=stream_recording.length(parts),
                    size_bytes=size,
                    parts=stream_recording.encoded(parts),
                )
            else:
                delete_stream_recording(conn, recording_id)
        finally:
            conn.close()
    except Exception:
        logger.exception(
            "[%s] stream recording %d could not be saved - what it kept is in %s", channel, recording_id, folder
        )
        conn = get_connection()
        try:
            set_stream_recording_state(conn, recording_id, stream_recording.FAILED)
        finally:
            conn.close()
        _notify(
            "notify_recordings",
            notify.recording_failed_note(channel, link=_link(dashboard_view.recordings_url(recording_id))),
        )
        return
    finally:
        # From here on its row says how it stands.
        _stream_saves.pop(recording_id, None)
        recording_manager.release_room(recording_id)

    # Only now: until its parts were stored, the folder was what the
    # recording could be made from again.
    await asyncio.to_thread(shutil.rmtree, folder, True)
    if parts:
        logger.info(
            "[%s] stream recording %d saved: %s (%.0f s in %d part(s))",
            channel, recording_id, output, stream_recording.length(parts), len(parts),
        )
        _notify(
            "notify_recordings",
            notify.recording_saved_note(
                channel,
                ended_by,
                stream_recording.length(parts),
                size,
                len(parts),
                link=_link(dashboard_view.recordings_url(recording_id)),
            ),
        )
    else:
        logger.info("[%s] stream recording %d kept no footage - nothing to save", channel, recording_id)


def _end_stream_recording(slug: str, ended_by: str) -> bool:
    """Ends the stream recording of a channel and has what it kept made into
    its file. Returns whether there is anything to make one of; a recording
    that kept nothing - stopped before its stream began - is forgotten."""
    kept = recording_manager.end_stream_recording(slug)
    if kept is None:
        return False
    if ended_by != stream_recording.STREAM_ENDED:
        # Its stream may well be on still. A channel that is recorded always
        # is left alone until it is over - or stopping a recording would
        # only start the next one.
        recording_manager.hold_off(slug)
    writer = kept.writer
    conn = get_connection()
    try:
        # By what it holds, not by how long that runs: footage that could
        # not be measured is still footage.
        if writer.size:
            set_stream_recording_state(conn, kept.recording_id, stream_recording.SAVING, ended_by)
        else:
            delete_stream_recording(conn, kept.recording_id)
    finally:
        conn.close()
    _tell(
        kept.broadcaster_user_id,
        chat_bot.ended_words(ended_by, bool(writer.size), writer.seconds),
        chat_bot.RECORDING_ENDED,
        **chat_bot.ended_fills(ended_by, bool(writer.size), writer.seconds),
    )
    if not writer.size:
        shutil.rmtree(writer.folder, ignore_errors=True)
        logger.info("[%s] stream recording %d ended (%s) before any footage", slug, kept.recording_id, ended_by)
        _notify("notify_recordings", notify.recording_empty_note(slug, ended_by))
        return False
    unasked = ended_by in (stream_recording.DISK_FULL, stream_recording.WRITE_FAILED)
    (logger.warning if unasked else logger.info)(
        "[%s] stream recording %d ended (%s) with %.0f s of footage - saving it",
        slug, kept.recording_id, ended_by, writer.seconds,
    )
    _save_stream_recording_soon(kept.recording_id, slug, writer.folder, writer.seconds, writer.size)
    return True


class _NotStarted(Exception):
    """Why a stream recording was not started, in words for whoever asked
    for it, with the HTTP status that goes with them."""

    def __init__(self, status_code: int, words: str) -> None:
        super().__init__(words)
        self.status_code = status_code
        self.words = words


def _start_stream_recording(
    slug: str, broadcaster_user_id: int, started_by: str = notify.DASHBOARD, asked_by: str | None = None
) -> int:
    """Starts keeping a channel's stream whole and returns the recording's
    id - or says why not (_NotStarted): the channel is being recorded
    already, or the disk is too full. `started_by` is where it was asked
    for (notify.DASHBOARD, CHAT - by `asked_by` - or ALWAYS), which a
    notification says."""
    if recording_manager.stream_recording_of(slug) is not None:
        raise _NotStarted(409, f"{slug} is being recorded already.")
    room = recording_manager.room_left()
    if room < recording_manager.MIN_FREE_BYTES:
        raise _NotStarted(
            409,
            "The disk is too full to start a recording: "
            f"{dashboard_view.size_words(max(room, 0))} would be left once what is being recorded "
            f"is saved, and it takes {dashboard_view.size_words(recording_manager.MIN_FREE_BYTES)}.",
        )
    conn = get_connection()
    try:
        recording_id = insert_stream_recording(
            conn,
            broadcaster_user_id=broadcaster_user_id,
            channel_slug=slug,
            requested_at=datetime.now(timezone.utc).isoformat(),
            state=stream_recording.RECORDING,
        )
    finally:
        conn.close()
    try:
        recording_manager.start_stream_recording(slug, broadcaster_user_id, recording_id)
    except OSError:
        # Nowhere to keep it: there is no recording, so there is no row.
        logger.exception("[%s] stream recording %d could not be started", slug, recording_id)
        conn = get_connection()
        try:
            delete_stream_recording(conn, recording_id)
        finally:
            conn.close()
        raise _NotStarted(500, "Could not make a place to keep the recording. The server log says why.") from None
    look = recording_manager.looks().get(slug)
    live = None if look is None else look.live_since is not None
    _tell(broadcaster_user_id, chat_bot.started_words(live), chat_bot.RECORDING_STARTED)
    _notify(
        "notify_recordings",
        notify.recording_started_note(
            slug, started_by, live=live, asked_by=asked_by, link=_link(dashboard_view.recordings_url(recording_id))
        ),
    )
    return recording_id


async def _record_stream_by_itself(slug: str) -> None:
    """What the recording loop calls when a channel that is recorded always
    is live and nothing is keeping its stream (see
    recording_manager.run_forever): a recording is started, as the button on
    the Channels page starts one. If it can't be, the channel is left alone
    until its next stream instead of being tried again every round."""
    if _shutdown_requested:
        return
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
    finally:
        conn.close()
    if row is None or not row["always_record"]:
        return  # switched off since the loop last looked
    try:
        recording_id = _start_stream_recording(slug, row["broadcaster_user_id"], notify.ALWAYS)
    except _NotStarted as refused:
        recording_manager.hold_off(slug)
        logger.warning(
            "[%s] is live and set to be recorded always, but this stream is not being recorded: %s",
            slug, refused.words,
        )
        return
    logger.info("[%s] stream recording %d started by itself - the channel is recorded always", slug, recording_id)


async def _stream_recording_over(slug: str, why: str) -> None:
    """What the recording loop calls when a stream recording should end
    without anyone stopping it: its stream is over, or the disk is running
    out (see recording_manager.run_forever)."""
    _end_stream_recording(slug, why)


def _take_up_stream_recordings() -> None:
    """Sees to the stream recordings the service was stopped under.

    One that was running goes on: its channel is recorded again from now,
    into the same recording - the stretch in between is a break in it like
    any other. That holds for one that was still waiting for its stream to
    begin, and for one whose footage is fresh. If what it kept is older than
    a stream may be gone for before its recording ends, the stream it was
    started for is over: the recording ends where it was cut short. It, and
    any that was being saved, is made into its file from what its folder
    holds.
    """
    now = datetime.now(timezone.utc)
    stale = timedelta(seconds=recording_manager.STREAM_END_GRACE_SECONDS)
    cut_short = []
    conn = get_connection()
    try:
        # The oldest first: of two that were running on one channel - which
        # nothing lets happen - it is the first that goes on.
        for row in reversed(get_stream_recordings(conn, (stream_recording.RECORDING, stream_recording.SAVING))):
            slug, recording_id = row["channel_slug"], row["id"]
            was_running = row["state"] == stream_recording.RECORDING
            folder = stream_recording.parts_folder(slug, recording_id)
            written = stream_recording.last_written(folder)
            fresh = written is None or now - written < stale
            # Under the name the channel goes by now, which is not the one
            # the recording was started under if the channel renamed itself
            # since. Its footage stays in the folder it was started in.
            watched = get_streamer_by_id(conn, row["broadcaster_user_id"])
            name = watched["slug"] if watched is not None else slug
            if was_running and fresh and recording_manager.stream_recording_of(name) is None:
                kept = recording_manager.start_stream_recording(name, row["broadcaster_user_id"], recording_id, folder)
                logger.warning(
                    "[%s] stream recording %d goes on after the restart, with %.0f s of footage so far",
                    name, recording_id, kept.writer.seconds,
                )
                continue
            if was_running:
                set_stream_recording_state(conn, recording_id, stream_recording.SAVING, stream_recording.INTERRUPTED)
            cut_short.append((recording_id, slug))
    finally:
        conn.close()
    for recording_id, slug in cut_short:
        folder = stream_recording.parts_folder(slug, recording_id)
        logger.warning(
            "[%s] stream recording %d was not finished when the service stopped - saving what it kept",
            slug, recording_id,
        )
        _save_stream_recording_soon(recording_id, slug, folder, None, stream_recording.kept_bytes(folder))


def _stream_file(row) -> Path | None:
    """The file of a stream recording, or None if it has none - or has one
    that is not where recordings are kept."""
    if not row["file_path"]:
        return None
    file = STREAMS_DIR / row["file_path"]
    return file if file.resolve().is_relative_to(STREAMS_DIR.resolve()) else None


def _recording_with_file(conn, recording_id: int, to: str) -> tuple:
    """A stream recording that is over and has its file - what something
    can be cut out of, or looked for in: its row, its parts and the file.
    Otherwise a 404, or a 409 that says there is no file `to` do that
    with."""
    row = get_stream_recording(conn, recording_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown recording {recording_id}")
    parts = stream_recording.decoded(row["parts"])
    file = _stream_file(row)
    over = row["state"] == stream_recording.READY and recording_id not in _stream_recordings_not_over()
    if not over or not parts or file is None or not file.exists():
        raise HTTPException(status_code=409, detail=f"The recording has no file to {to}.")
    return row, parts, file


@app.get("/health")
async def health_check():
    """That the service answers at all - what a script asks. What it
    depends on is the Health page's (`GET /dashboard/health`)."""
    return {"status": "ok"}


MOMENTS_PAGE_SIZE = 50
RECORDINGS_PAGE_SIZE = 50

# Which moments each of the review queue's lists holds, as filters for the
# moment queries.
SHOW_FILTERS: dict[str, dict] = {
    dashboard_view.SHOW_UNRATED: {"unrated": True},
    dashboard_view.SHOW_ALL: {},
    dashboard_view.SHOW_BEST: {"min_rating": dashboard_view.BEST_RATING_MIN},
}

# How long after detection a missing analysis result is still shown as "in
# progress". Cutting the clip and running a step on it takes a minute or two;
# anything older without a result was either never analysed or failed.
ANALYSIS_PENDING_SECONDS = 600
# The analysis steps whose result is text the dashboard shows (frame
# embeddings are stored but there is nothing of them to read).
ANALYSIS_TEXT_RESULTS = ("transcript", "audio_events", "sound_events")
# How long after detection a moment without a clip is still shown as having
# one on the way: for as long as the channel's settings let a moment stay
# open and have it wait for its post-roll and the context after it to be
# broadcast, and this much on top - for the cut itself, and for the VOD to
# be written where the cut has to come from that. Past it, no clip is coming.
CLIP_PENDING_MARGIN_SECONDS = 230
# The most chat lines read for one moment: for the trace and the replay
# beside an open clip, and for a queue row's spark. Two minutes of a chat
# posting ten messages a second stays under the first.
CHAT_REPLAY_LIMIT = 2000
# A moment's name has to fit a queue row; longer ones are cut to this.
MOMENT_TITLE_MAX_LENGTH = 60
QUEUE_CHAT_LIMIT = 1000


def _moment_age_seconds(row) -> float:
    detected = datetime.fromisoformat(row["detected_at"]).astimezone(timezone.utc)
    return (datetime.now(timezone.utc) - detected).total_seconds()


def _pending_analysis(row) -> set[str]:
    """Which analysis results the dashboard should show as still on their way.

    Only a step that is switched on, for a clip recent enough that the step
    can actually be running, with nothing stored yet (an empty result means
    "done, found nothing"). The page used to show "transcribing..." on every
    clip without a transcript - which, with analysis off by default, was
    every clip, forever.
    """
    if not row["clip_path"] or _moment_age_seconds(row) > ANALYSIS_PENDING_SECONDS:
        return set()
    return {
        name for name in ANALYSIS_TEXT_RESULTS if row[name] is None and _flags.get(SETTING_KEYS[name], False)
    }


def _clip_pending_seconds(tuned: tuning.Tuning) -> float:
    return (
        tuned.max_open_seconds
        + tuned.post_roll_seconds
        + tuned.context_after_seconds
        + CLIP_PENDING_MARGIN_SECONDS
    )


def _clip_state(row, tuned: tuning.Tuning) -> str:
    """Whether a moment's clip is there to play ("ready"), is still being cut
    ("pending"), is cut once it is asked for ("on_request": a moment of a
    channel tracked for moments) or is not coming ("missing")."""
    if row["clip_path"]:
        return "ready"
    if row["clip_on_request"]:
        return "on_request"
    return "pending" if _moment_age_seconds(row) <= _clip_pending_seconds(tuned) else "missing"


def _clip_url(clip_path: str, versioned: bool = False) -> str:
    """Where a moment's file is served. `versioned`, with when the file was
    last written in it: a file made longer is another file under the same
    name (see vod_footage.py), which a browser must not play from its cache
    of the one before."""
    url = f"/clips/{quote(clip_path)}"
    if versioned:
        try:
            url += f"?v={int((CLIPS_DIR / clip_path).stat().st_mtime)}"
        except OSError:
            pass
    return url


# Stretches of footage being cut out for an editor right now, the ones that
# failed, and how long before the start that was set the last one of a
# moment begins, by moment id. Any other moment's is told from whether its
# files are there, so a restart forgets nothing that matters.
_trims: dict[int, dict] = {}


def _trim_paths(clip_path: str) -> tuple[Path, Path]:
    """Where a moment's trimmed video and the chat video that goes with it
    are kept, like the clip's own path: under CLIPS_DIR."""
    clip = Path(clip_path)
    video = clip.with_name(clip_trim.video_name(clip.name))
    return video, video.with_name(chat_video.video_name(video.name))


def _cut_record_path(video: Path) -> Path:
    """Where what is kept of a cut video is (see clip_trim.cut_record)."""
    return video.with_name(clip_trim.record_name(video.name))


def _cut_record(video: Path) -> clip_trim.Cut | None:
    """Where a cut video begins in the file it was cut from, how long it
    runs and where it was set to end - or None where that was not kept: a
    cut from before it was, or one whose video is not there."""
    record = _cut_record_path(video)
    if not video.exists() or not record.exists():
        return None
    try:
        return clip_trim.read_cut_record(record.read_text(encoding="utf-8"))
    except OSError:
        return None


def _trim_standing(
    known: dict,
    video: str | None,
    chat: str | None,
    stretch: tuple[float, float] | None = None,
    held: tuple[float, float] | None = None,
    burned: bool = False,
    subtitles_url: str | None = None,
) -> dict:
    """Where a stretch cut out of some footage stands: being cut, its chat
    being made, there to download, failed, or never asked for. `known` is
    what is remembered of it, `video` and `chat` the addresses of its files
    where those are there, `stretch` which seconds of a recording it holds
    going by its name, `held` exactly where its video begins and ends in the
    dialog's times where that was kept (see clip_trim.cut_record) - which
    its chat can be made later by, too - `burned` whether the video has its
    chat drawn into it already, and `subtitles_url` where subtitles timed to
    the video are downloaded from, where there are any (a moment's
    transcript, see _cut_subtitles_url)."""
    state = known.get("state")
    if state in (dashboard_view.TRIM_CUTTING, dashboard_view.TRIM_BURNING, dashboard_view.TRIM_FAILED):
        video = chat = None
    elif state in (dashboard_view.TRIM_CHAT, dashboard_view.TRIM_CHAT_FAILED):
        chat = None
    else:
        state = dashboard_view.TRIM_READY if video else dashboard_view.TRIM_NONE
    burned = burned and bool(video)
    return {
        "state": state,
        "words": dashboard_view.trim_words(state, known.get("early", 0.0), stretch, known.get("done"), burned),
        "video_url": video,
        "chat_url": chat,
        "subtitles_url": subtitles_url if video else None,
        # What the video that is there holds, for the dialog to say in its
        # own way of writing times.
        "cut": {"from": round(held[0], 2), "to": round(held[1], 2)} if held and video else None,
        # A video that is there without its chat can have it made now.
        "chat_later": bool(
            held
            and video
            and not chat
            and not burned
            and state in (dashboard_view.TRIM_READY, dashboard_view.TRIM_CHAT_FAILED)
        ),
    }


def _held(record: clip_trim.Cut | None, lead: float) -> tuple[float, float] | None:
    """Where a cut video begins and was set to end in the dialog's times -
    in the file's seconds less `lead` - from what was kept of it."""
    if record is None:
        return None
    return record.begins - lead, record.end - lead


def _trim_download_url(moment_id: int, what: str, relative: Path) -> str | None:
    """The address a moment's cut video or its chat video is downloaded
    from, or None if it is not there. Not the file's own address under
    /clips: a download through this one is what marks the moment as taken
    (see download_trim)."""
    file = CLIPS_DIR / relative
    if not file.exists():
        return None
    # Made again, it is a different file under the same name.
    return f"/moments/{moment_id}/trim/{what}?v={int(file.stat().st_mtime)}"


def _cut_span(row, record: clip_trim.Cut) -> subtitles.Span:
    """The stretch of a moment's file the video cut out of it holds, in
    clip time."""
    begins = record.begins - (row["context_before"] or 0.0)
    return begins, begins + record.duration


def _trim(row) -> dict:
    """Where the stretch cut out of a moment's footage stands - and whether
    what is said in it can be transcribed, all of the moment's file not
    being needed for that."""
    video, chat = _trim_paths(row["clip_path"])
    record = _cut_record(CLIPS_DIR / video)
    standing = _trim_standing(
        _trims.get(row["id"], {}),
        _trim_download_url(row["id"], "video", video),
        _trim_download_url(row["id"], "chat", chat),
        # A moment's times are clip time.
        held=_held(record, row["context_before"] or 0.0),
        burned=bool(record and record.burned),
        subtitles_url=_cut_subtitles_url(row, record),
    )
    return {**standing, **_cut_transcript(row, record, standing)}


def _cut_transcript(row, record: clip_trim.Cut | None, standing: dict) -> dict:
    """Whether the Trim dialog offers to transcribe the cut that is there:
    one that holds footage the moment's transcript was not heard from, while
    nothing else is being made of it - and what it says while that is
    transcribed, or why it could not be."""
    moment_id = row["id"]
    known = _transcripts.get(moment_id, {})
    if _cut_heard_busy(moment_id):
        return {
            "transcribing": True,
            "transcribe": False,
            "transcript_words": dashboard_view.transcript_words(known["state"], known.get("done")),
        }
    ready = standing["state"] in (dashboard_view.TRIM_READY, dashboard_view.TRIM_CHAT_FAILED)
    # A cut without where it begins can't be placed in the moment's file.
    heard = record is None or (
        subtitles.read(row["subtitles"]) is not None
        and subtitles.heard_in(subtitles.spans_read(row["subtitles_heard"]), *_cut_span(row, record))
    )
    failed = known.get("state") == dashboard_view.TRANSCRIPT_FAILED
    return {
        "transcribing": False,
        # Not while all of the file is being heard: that hears the cut too.
        "transcribe": bool(standing["video_url"] and ready and not heard and not _transcribing(moment_id)),
        "transcript_words": dashboard_view.transcript_words(known["state"]) if failed and not heard else None,
    }


def _trim_refused(error: clip_trim.TrimError) -> HTTPException:
    """What was asked for can't be cut, said as the dialog shows it."""
    return HTTPException(status_code=400, detail=f"{dashboard_view.sentence_case(str(error))}.")


def _write_cut_record(video: Path, cut: clip_trim.Cut, channel: str, what: str) -> None:
    """Keeps what is known of a cut video beside it (see
    clip_trim.cut_record), so that its chat can be asked for later as well
    and the dialog can say which stretch it holds."""
    try:
        _cut_record_path(video).write_text(clip_trim.cut_record(*cut), encoding="utf-8")
    except OSError:
        logger.warning("[%s] where the cut of %s begins could not be kept", channel, what, exc_info=True)


def _making(standing: dict[int, dict], key: int, state: str, early: float = 0.0) -> Callable[[float], None]:
    """What chat that is being made for a cut - or a moment's transcript -
    tells how far it has got: it is kept in `standing` under `key`, for the
    page to say. Once the service is shutting down it gives up (_GivenUp)
    rather than have the shutdown wait minutes for it."""

    def progress(done: float) -> None:
        if _shutdown_requested:
            raise _GivenUp
        standing[key] = {"state": state, "early": early, "done": done}

    return progress


async def _trim_background(
    standing: dict[int, dict],
    key: int,
    what: str,
    channel: str,
    clip: Path,
    span: tuple[float, float],
    lead: float,
    lines: list[dict] | None,
    look: clip_trim.ChatLook,
    video: Path,
    chat: Path,
    replaced: tuple[Path, ...] = (),
) -> None:
    # The cut takes a moment, and its chat as a video of its own a while
    # after it; chat drawn into its picture is made together with it, and
    # takes minutes for a long stretch. All of it off the event loop, and as
    # a tracked task so a shutdown waits for it (or has it give up, see
    # _making). Where it stands is kept in `standing` under `key`: a
    # moment's in _trims, a recording's in _recording_trims; `what` is whose
    # cut it is, for the log.
    #
    # What was cut before goes first: a chat video left over from it would
    # not belong to the new video.
    old = (chat, video, _cut_record_path(video), *replaced)
    if lines is not None and look.where != clip_trim.CHAT_APART:
        # Encoded anew, it begins on the very frame that was set.
        cut = clip_trim.Cut(span[0], span[1] - span[0], span[1], burned=True)
        await _burn_background(
            standing, key, what, channel, source=clip, first=span[0], cut=cut, start=span[0] - lead,
            lines=lines, look=look, video=video, old=old,
        )
        return
    try:
        for path in old:
            path.unlink(missing_ok=True)
        begins, duration = await asyncio.to_thread(recorder.trim_clip, clip, *span, video)
    except Exception:
        logger.exception("[%s] trimming failed for %s", channel, what)
        standing[key] = {"state": dashboard_view.TRIM_FAILED}
        return
    early = max(span[0] - begins, 0.0)
    logger.info("[%s] %s trimmed: %s (%.1f s)", channel, what, video.name, duration)
    _write_cut_record(video, clip_trim.Cut(begins, duration, span[1]), channel, what)
    if lines is None:
        standing[key] = {"early": early}
        return
    # The chat video starts on the trimmed video's first frame, wherever in
    # the file that turned out to be.
    await _trim_chat_background(standing, key, what, channel, lines, begins - lead, duration, look, chat, early)


async def _trim_chat_background(
    standing: dict[int, dict],
    key: int,
    what: str,
    channel: str,
    lines: list[dict],
    start: float,
    duration: float,
    look: clip_trim.ChatLook,
    chat: Path,
    early: float = 0.0,
) -> None:
    # The chat video of a cut, made with it or later for a cut that is
    # there: `start` is where the cut's first frame is on the time its
    # chat lines are placed on, `duration` how long the cut runs.
    standing[key] = {"state": dashboard_view.TRIM_CHAT, "early": early}
    try:
        chat.unlink(missing_ok=True)
        shown = chat_video.lines_from(lines, start, look.shift)
        progress = _making(standing, key, dashboard_view.TRIM_CHAT, early)
        frames = await asyncio.to_thread(chat_video.render, shown, duration, chat, look.background, progress)
    except _GivenUp:
        standing[key] = {"early": early}
        logger.info("[%s] making the chat video of %s given up: shutting down", channel, what)
        return
    except Exception:
        logger.exception("[%s] making the chat video failed for %s", channel, what)
        standing[key] = {"state": dashboard_view.TRIM_CHAT_FAILED, "early": early}
        return
    standing[key] = {"early": early}
    logger.info("[%s] chat video saved for %s: %s (%d frames)", channel, what, chat.name, frames)


async def _burn_background(
    standing: dict[int, dict],
    key: int,
    what: str,
    channel: str,
    source: Path,
    first: float,
    cut: clip_trim.Cut,
    start: float,
    lines: list[dict],
    look: clip_trim.ChatLook,
    video: Path,
    old: tuple[Path, ...] = (),
) -> None:
    # A cut with its chat drawn into its picture, which is encoded anew for
    # it: from the second `first` of `source`, as long as `cut` runs - `cut`
    # being what is kept of it, in seconds of the footage it is a stretch
    # of - with its first frame at `start` on the time its chat lines are
    # placed on. A video that is there already can be the source: then it
    # is replaced only once the new one is whole, and is what is left if
    # that fails.
    standing[key] = {"state": dashboard_view.TRIM_BURNING, "done": 0.0}
    kept = source == video
    try:
        for path in old:
            path.unlink(missing_ok=True)
        shown = chat_video.lines_from(lines, start, look.shift)
        progress = _making(standing, key, dashboard_view.TRIM_BURNING)
        encoder = await asyncio.to_thread(
            chat_video.burn,
            shown,
            source,
            first,
            cut.duration,
            video,
            look.box,
            look.background,
            progress,
        )
    except _GivenUp:
        standing.pop(key, None)
        logger.info("[%s] drawing chat into the cut of %s given up: shutting down", channel, what)
        return
    except Exception:
        logger.exception("[%s] drawing chat into the cut of %s failed", channel, what)
        standing[key] = {"state": dashboard_view.TRIM_CHAT_FAILED if kept else dashboard_view.TRIM_FAILED}
        return
    duration = await asyncio.to_thread(recorder.probe_duration, video) or cut.duration
    _write_cut_record(video, cut._replace(duration=duration, burned=True), channel, what)
    standing[key] = {}
    logger.info(
        "[%s] %s cut with its chat in it: %s (%.1f s, encoded with %s)", channel, what, video.name, duration, encoder
    )


# -- a moment's transcript, as subtitles (see subtitles.py) -------------------

# Moments whose footage is being transcribed right now, and those whose
# transcript could not be made, by moment id. Any other moment's transcript
# is told from its row, so a restart forgets nothing that matters.
_transcripts: dict[int, dict] = {}
# Of those being transcribed, the moments of which only the cut made with
# Trim is being heard: that video is not to be cut anew meanwhile.
_cuts_heard: set[int] = set()
CUT_HEARD_WORDS = "What is said in the cut is being transcribed. Try again once that is done."


def _transcribing(moment_id: int) -> bool:
    return _transcripts.get(moment_id, {}).get("state") == dashboard_view.TRANSCRIPT_MAKING


def _cut_heard_busy(moment_id: int) -> bool:
    return moment_id in _cuts_heard and _transcribing(moment_id)


async def _transcribe_background(
    moment_id: int, channel: str, file: Path, begins: float, span: subtitles.Span | None = None
) -> None:
    """Hears what is said in a moment's `file`, whose first frame is at
    clip time `begins`: all of the moment's file (`span` None), or the cut
    made of it with Trim, which holds `span`. What is heard is added to the
    transcript there is (see subtitles.merged)."""
    # The speech model takes a while over a file of a couple of minutes,
    # and longer the first time, when it is loaded: off the event loop, and
    # as a tracked task, which gives up when the service shuts down rather
    # than hold that up (see _making) - it is made again when asked for.
    progress = _making(_transcripts, moment_id, dashboard_view.TRANSCRIPT_MAKING)
    try:
        heard = await asyncio.to_thread(transcriber.transcribe_words, file, progress)
    except _GivenUp:
        _transcripts.pop(moment_id, None)
        logger.info("[%s] transcribing moment %d given up: shutting down", channel, moment_id)
        return
    except Exception:
        logger.exception("[%s] transcribing the footage of moment %d failed", channel, moment_id)
        _transcripts[moment_id] = {"state": dashboard_view.TRANSCRIPT_FAILED}
        return
    finally:
        _cuts_heard.discard(moment_id)
    lines = subtitles.lines(heard, begins=begins)
    conn = get_connection()
    try:
        # As it is now: a line may have been put right meanwhile.
        row = get_moment(conn, moment_id)
        if row is not None:
            kept = subtitles.read(row["subtitles"])
            spans = subtitles.spans_read(row["subtitles_heard"])
            if kept is None:
                transcript, heard_from = lines, None if span is None else [span]
            else:
                # One heard from all of the file has nothing to add to it.
                everywhere = [(-math.inf, math.inf)] if spans is None else spans
                transcript = subtitles.merged(kept, everywhere, lines)
                heard_from = None if span is None or spans is None else [*spans, span]
            update_moment_heard(
                conn,
                moment_id,
                subtitles.stored(transcript),
                None if heard_from is None else subtitles.spans_stored(heard_from),
            )
    finally:
        conn.close()
    _transcripts.pop(moment_id, None)
    what = "the cut of " if span is not None else ""
    logger.info("[%s] transcript of %smoment %d saved (%d lines)", channel, what, moment_id, len(lines))


def _cut_subtitles_url(row, record: clip_trim.Cut | None) -> str | None:
    """Where the subtitles timed to the video cut out of a moment's footage
    are downloaded from - or None where there are none: no cut kept where it
    begins (see clip_trim.cut_record), no transcript, or nothing in it said
    while the cut runs."""
    transcript = subtitles.read(row["subtitles"])
    if record is None or not transcript:
        return None
    if not subtitles.srt(transcript, record.begins - (row["context_before"] or 0.0), record.duration):
        return None
    return f"/moments/{row['id']}/trim/subtitles"


def _transcript(row) -> dict:
    """What the page shows of a moment's transcript beside its clip: where
    it stands, its lines - each with its times in clip time, and its time
    written as the page writes one - and where its subtitles are downloaded
    from, for the whole file and for the cut made with Trim."""
    moment_id = row["id"]
    transcript = subtitles.read(row["subtitles"])
    # Which stretches it was heard from, where that is not all of the file.
    spans = subtitles.spans_read(row["subtitles_heard"]) if transcript is not None else None
    known = _transcripts.get(moment_id, {})
    # One that is there may be having more added to it, or have failed to.
    if transcript is None or known.get("state") in (dashboard_view.TRANSCRIPT_MAKING, dashboard_view.TRANSCRIPT_FAILED):
        state = known.get("state", dashboard_view.TRANSCRIPT_NONE)
    else:
        state = dashboard_view.TRANSCRIPT_READY
    lines = transcript or []
    video, _chat = _trim_paths(row["clip_path"])
    part = None
    if spans is not None:
        part = dashboard_view.transcript_part_words(spans, row["clip_duration"])
    return {
        "url": f"/moments/{moment_id}/subtitles",
        "page": f"/dashboard/moments/{moment_id}/subtitles",
        "busy": state == dashboard_view.TRANSCRIPT_MAKING,
        "words": dashboard_view.transcript_words(state, known.get("done"), said=bool(lines), part=part is not None),
        # Which stretches it was heard from, where that is not all of it.
        "part": part,
        "can_make": state in (dashboard_view.TRANSCRIPT_NONE, dashboard_view.TRANSCRIPT_FAILED)
        or (part is not None and state == dashboard_view.TRANSCRIPT_READY),
        "make_words": "Transcribe the rest" if spans is not None else "Transcribe",
        # What the browser checks the spelling of a line in.
        "language": transcriber.LANGUAGE,
        "lines": [
            {
                "start": dashboard_view.number_words(line.start, 3),
                "end": dashboard_view.number_words(line.end, 3),
                "time": dashboard_view.clip_time_words(line.start, row["clip_duration"]),
                "text": line.text,
            }
            for line in lines
        ],
        "file_url": f"/moments/{moment_id}/subtitles" if subtitles.said(lines) else None,
        "file_name": Path(row["clip_path"]).name,
        "cut_url": _cut_subtitles_url(row, _cut_record(CLIPS_DIR / video)),
        "cut_name": video.name,
    }


def _subtitles_file(transcript: list[subtitles.Line], start: float, length: float | None, video: str) -> Response:
    """A video's subtitles to save beside it, named for it: the transcript's
    lines from clip time `start`, where the video's first frame is, for as
    long as it runs (see subtitles.srt)."""
    name = subtitles.name(video)
    quoted = quote(name)
    return Response(
        subtitles.srt(transcript, start, length).encode(subtitles.ENCODING),
        media_type="application/x-subrip",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{name}"' if quoted == name else f"attachment; filename*=utf-8''{quoted}"
            ),
            # Corrected, they are other subtitles under the same address.
            "Cache-Control": "no-store",
        },
    )


# -- more footage in a moment's file, from its stream's VOD (see vod_footage.py)

# Moments footage is being added to right now, and how the last time it was
# asked for came out, by moment id. A restart forgets it: what a moment's
# file holds is in its row.
_footage: dict[int, dict] = {}
# A file that is being read - a player fetching the clip - can't have
# another put in its place on Windows: that is tried again this often, this
# many times.
REPLACE_ATTEMPTS = 40
REPLACE_WAIT_SECONDS = 0.25
# The longer file is made beside the moment's own, under its name and this.
LONGER_SUFFIX = ".longer"
FOOTAGE_BUSY_WORDS = "Footage is being added to this moment. Try again once that is done."


# Footage fetched from a VOD - added to a moment's file, or a moment's clip
# cut from it - one moment at a time, the others queued in the order they
# were asked for: each fetches minutes of 1080p, which several at once would
# have share the line and the disk for no sooner an end. Made when first
# wanted, on the loop that wants it.
_vod_fetch: asyncio.Lock | None = None


@asynccontextmanager
async def _vod_turn(queued: Callable[[], None]):
    """Waits for this moment's turn to fetch from a VOD - `queued` is called
    first where another moment's is going on - and holds it meanwhile.
    Raises _GivenUp where the service is shutting down by the time it comes."""
    global _vod_fetch
    if _vod_fetch is None:
        _vod_fetch = asyncio.Lock()
    if _vod_fetch.locked():
        queued()
    async with _vod_fetch:
        if _shutdown_requested:
            raise _GivenUp
        yield


def _footage_busy(moment_id: int) -> bool:
    return _footage.get(moment_id, {}).get("state") in dashboard_view.FOOTAGE_BUSY


def _takes_footage(row) -> bool:
    """Whether footage can be added to a moment's file from its stream's
    recording at all: a clip the service cut from a stream, whose place on
    the stream's clock is kept, on a platform that keeps a VOD - or on
    YouTube, while the stream is still on."""
    if not row["clip_path"] or not row["clip_start"] or not row["clip_duration"]:
        return False
    if row["reason"] == dashboard_view.IMPORT_REASON:
        return False
    return platforms.platform_of(row["channel_slug"]) in (*platforms.KEEP_VODS, platforms.YOUTUBE)


def _footage_standing(moment_id: int) -> dict:
    """Where adding footage to a moment's file stands, as the page says it."""
    known = _footage.get(moment_id, {})
    state = known.get("state", dashboard_view.FOOTAGE_NONE)
    return {
        "state": state,
        "busy": state in dashboard_view.FOOTAGE_BUSY,
        "words": dashboard_view.footage_words(
            state,
            known.get("done"),
            known.get("added"),
            short=known.get("short", False),
            muted=known.get("muted", False),
            why=known.get("why"),
        ),
    }


def _put_in_place(new: Path, target: Path) -> None:
    """Puts a file in another's place - trying again for a few seconds
    while the other is being read, which on Windows holds it."""
    for attempt in range(REPLACE_ATTEMPTS):
        try:
            new.replace(target)
            return
        except PermissionError:
            if attempt == REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(REPLACE_WAIT_SECONDS)


def _shift_cut_record(row, seconds: float) -> None:
    """Moves what is kept of the cut made of a moment's file (see
    clip_trim.cut_record) on by `seconds` added before it: its pictures are
    that much further into the file now."""
    video = CLIPS_DIR / _trim_paths(row["clip_path"])[0]
    record = _cut_record(video)
    if record is None or not seconds:
        return
    _write_cut_record(
        video,
        record._replace(begins=record.begins + seconds, end=record.end + seconds),
        row["channel_slug"],
        f"moment {row['id']}",
    )


async def _add_footage_background(
    moment_id: int, channel: str, clip: Path, first_at: datetime, before: float, after: float
) -> None:
    # Finding the VOD, fetching minutes of it and putting them together
    # takes seconds, sometimes a minute: off the event loop, and as a tracked
    # task, which gives up when the service shuts down.
    def progress(step: str, done: float | None) -> None:
        if _shutdown_requested:
            raise _GivenUp
        _footage[moment_id] = {"state": step, "done": done}

    longer = clip.with_name(f"{clip.stem}{LONGER_SUFFIX}{clip.suffix}")
    try:
        async with _vod_turn(lambda: progress(dashboard_view.FOOTAGE_QUEUED, None)):
            progress(dashboard_view.FOOTAGE_FINDING, None)
            vod = await asyncio.to_thread(streams.vod_at, channel, first_at)
            made = await asyncio.to_thread(vod_footage.lengthen, clip, first_at, vod, before, after, longer, progress)
    except _GivenUp:
        _footage.pop(moment_id, None)
        logger.info("[%s] adding footage to moment %d given up: shutting down", channel, moment_id)
        return
    except (NoVod, vod_footage.FootageError) as error:
        _footage[moment_id] = {"state": dashboard_view.FOOTAGE_FAILED, "why": str(error)}
        logger.info("[%s] no footage added to moment %d: %s", channel, moment_id, error)
        return
    except Exception:
        longer.unlink(missing_ok=True)
        _footage[moment_id] = {"state": dashboard_view.FOOTAGE_FAILED}
        logger.exception("[%s] adding footage to moment %d failed", channel, moment_id)
        return

    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
    finally:
        conn.close()
    if row is None or not row["clip_path"]:
        # Removed meanwhile.
        made.path.unlink(missing_ok=True)
        _footage.pop(moment_id, None)
        return
    try:
        await asyncio.to_thread(_put_in_place, made.path, clip)
    except OSError:
        made.path.unlink(missing_ok=True)
        _footage[moment_id] = {
            "state": dashboard_view.FOOTAGE_FAILED,
            "why": "The clip's file is in use. Pause the player and try again.",
        }
        logger.warning("[%s] the longer file of moment %d could not be put in place", channel, moment_id, exc_info=True)
        return
    # The clip is where it was in the broadcast, and that much further into
    # its file.
    context_before = made.lead + (row["context_before"] or 0.0)
    context_after = max(made.seconds - context_before - row["clip_duration"], 0.0)
    conn = get_connection()
    try:
        update_moment_context(conn, moment_id, row["clip_duration"], context_before, context_after)
        # A transcript heard from all of the file was heard from less of it
        # now: the footage added can be transcribed too.
        if subtitles.read(row["subtitles"]) is not None and subtitles.spans_read(row["subtitles_heard"]) is None:
            was = (-(row["context_before"] or 0.0), row["clip_duration"] + (row["context_after"] or 0.0))
            update_moment_heard_spans(conn, moment_id, subtitles.spans_stored([was]))
    finally:
        conn.close()
    _shift_cut_record(row, made.lead)
    _footage[moment_id] = {
        "state": dashboard_view.FOOTAGE_DONE,
        "added": (made.added_before, made.added_after),
        "short": made.short,
        "muted": made.muted,
    }
    logger.info(
        "[%s] footage added to moment %d from the VOD: %.1f s before, %.1f s after (%.0f s in all)",
        channel, moment_id, made.added_before, made.added_after, made.seconds,
    )


# -- a moment's clip cut from its stream's VOD, once it is asked for: of a
# channel tracked for moments, no stream of which comes in (see
# vod_footage.cut)

# Moments whose clip is being cut from the VOD right now, and how the last
# time it was asked for came out, by moment id. A restart forgets it: a
# moment's clip, once there, is in its row.
_vod_clips: dict[int, dict] = {}
VOD_CLIP_BUSY_WORDS = "Its clip is being cut from the stream's VOD. Try again once that is done."
# The platforms whose VODs the review page plays itself, before a moment's
# clip is cut. Kick lets a page elsewhere fetch its VODs' playlists and
# footage (CORS); Twitch does not, so the service fetches Twitch's for the
# page (vod_relay).
VOD_PLAYED_HERE = {platforms.KICK, platforms.TWITCH}
VOD_RELAYED = {platforms.TWITCH}
# A clip of which the VOD holds less than this is none.
VOD_CLIP_LEAST_SECONDS = 1.0
# The most of the stream a stretch chosen to cut a moment's clip of may
# hold, and how far before the clip or after it it may reach: a stretch is
# chosen to fetch less of the VOD than the footage the settings keep around
# a clip, not to cut a long piece out of the stream.
VOD_CLIP_MOST_SECONDS = 600.0
# How often waiting for the VOD to reach the end of a moment's footage looks
# whether the service is shutting down.
VOD_WAIT_STEP_SECONDS = 1.0


def _vod_clip_busy(moment_id: int) -> bool:
    return _vod_clips.get(moment_id, {}).get("state") in dashboard_view.VOD_CLIP_BUSY


async def _vod_place(channel: str, when: datetime) -> tuple[Vod, float]:
    """The VOD of the channel's stream that was on at `when`, and how far
    into it `when` is by the VOD's own clock, as a player of its playlist
    counts it (vod_footage.seconds_in) - the playlist read, none of the
    footage. Raises NoVod or vod_footage.FootageError, saying why."""
    vod = await asyncio.to_thread(streams.vod_at, channel, when)
    return vod, await asyncio.to_thread(vod_footage.seconds_in, vod, when)


def _vod_clip_stretch(row) -> dict:
    """The stretch of the stream a moment's clip is cut of to begin with, in
    clip time as the page reads it: the clip as the channel's clips are
    framed now, with the footage around it that its settings keep - which
    the page lets be narrowed (or moved) before the clip is cut."""
    clip_from, clip_to, before, after = _vod_clip_framing(row)
    clip_seconds = (clip_to - clip_from).total_seconds()
    return {
        "clip": dashboard_view.number_words(clip_seconds, 3),
        "start": dashboard_view.number_words(-before, 3),
        "end": dashboard_view.number_words(clip_seconds + after, 3),
        "least": dashboard_view.number_words(VOD_CLIP_LEAST_SECONDS, 3),
        "most": dashboard_view.number_words(VOD_CLIP_MOST_SECONDS, 3),
    }


def _vod_clip_standing(moment_id: int) -> dict:
    """Where cutting a moment's clip from its stream's VOD stands, as the
    page says it."""
    known = _vod_clips.get(moment_id, {})
    state = known.get("state", dashboard_view.FOOTAGE_NONE)
    until = known.get("until")
    return {
        "state": state,
        "busy": state in dashboard_view.VOD_CLIP_BUSY,
        "words": dashboard_view.vod_clip_words(
            state,
            known.get("done"),
            wait=(until - datetime.now(timezone.utc)).total_seconds() if until else None,
            short=known.get("short", False),
            muted=known.get("muted", False),
            why=known.get("why"),
        ),
    }


async def _wait_for_vod(moment_id: int, until: datetime) -> None:
    """Waits until `until`, saying so, while the stream's VOD - which runs
    some seconds behind a stream that is on - may not reach the end of a
    moment's footage yet. Raises _GivenUp once the service is shutting
    down."""
    while (left := (until - datetime.now(timezone.utc)).total_seconds()) > 0:
        if _shutdown_requested:
            raise _GivenUp
        _vod_clips[moment_id] = {"state": dashboard_view.VOD_CLIP_WAITING, "until": until}
        await asyncio.sleep(min(left, VOD_WAIT_STEP_SECONDS))


def _asked_stretch(asked: object, clip_seconds: float) -> tuple[float, float] | None:
    """The stretch of the stream a moment's clip is to be cut of, where one
    was chosen: posted as `start` and `end` in clip time - seconds from where
    the clip would begin, framed as the channel's clips are framed now (see
    _vod_clip_framing); before it below zero. None where nothing was posted:
    the clip is then cut with the footage around it that the settings keep."""
    if asked is None:
        return None
    wrong = "Expected start and end of the stretch to cut, in seconds of the clip, as JSON."
    if not isinstance(asked, dict):
        raise HTTPException(status_code=400, detail=wrong)
    start, end = asked.get("start"), asked.get("end")
    if not all(isinstance(value, int | float) and not isinstance(value, bool) for value in (start, end)):
        raise HTTPException(status_code=400, detail=wrong)
    if not (math.isfinite(start) and math.isfinite(end)):
        raise HTTPException(status_code=400, detail=wrong)
    most = VOD_CLIP_MOST_SECONDS
    if end - start < VOD_CLIP_LEAST_SECONDS:
        raise HTTPException(status_code=400, detail="The stretch has to end at least a second after it starts.")
    if end - start > most:
        raise HTTPException(status_code=400, detail=f"A stretch holds at most {most / 60:g} minutes of the stream.")
    if start < -most or end > clip_seconds + most:
        raise HTTPException(
            status_code=400,
            detail=f"A stretch begins and ends at most {most / 60:g} minutes before the clip or after it.",
        )
    return float(start), float(end)


def _vod_clip_framing(row) -> tuple[datetime, datetime, float, float]:
    """Where a moment's clip would begin and end on the stream's clock,
    framed as the channel's clips are framed now - what the trace beside the
    moment is drawn under, its clip not being there - and the footage its
    settings keep before it and after it."""
    tuned = _tuning_now(row["broadcaster_user_id"])
    clip_from, clip_to = tuned.clip_span(*_moment_window(row))
    return clip_from, clip_to, tuned.context_before_seconds, tuned.context_after_seconds


async def _cut_from_vod_background(
    moment_id: int,
    channel: str,
    owner: int,
    window: tuple[datetime, datetime],
    stretch: tuple[float, float] | None = None,
) -> None:
    # Waiting for the VOD, finding the moment in it, fetching a couple of
    # minutes of it and putting them together takes up to a few minutes: off
    # the event loop where it blocks, and as a tracked task, which gives up
    # when the service shuts down.
    def progress(step: str, done: float | None) -> None:
        if _shutdown_requested:
            raise _GivenUp
        _vod_clips[moment_id] = {"state": step, "done": done}

    # Framed as the channel's clips are framed now - what the trace beside
    # the moment was drawn under, its clip not being there - with the
    # footage around it that its settings keep, or the stretch chosen (in
    # clip time) in its place.
    tuned = _tuning_now(owner)
    clip_from, clip_to = tuned.clip_span(*window)
    if stretch is None:
        first = clip_from - timedelta(seconds=tuned.context_before_seconds)
        last = clip_to + timedelta(seconds=tuned.context_after_seconds)
    else:
        first, last = (clip_from + timedelta(seconds=seconds) for seconds in stretch)
    output = CLIPS_DIR / channel / f"moment_{moment_id}.mp4"
    try:
        await _wait_for_vod(moment_id, last + timedelta(seconds=vod_footage.VOD_BEHIND_SECONDS))
        async with _vod_turn(lambda: progress(dashboard_view.FOOTAGE_QUEUED, None)):
            progress(dashboard_view.FOOTAGE_FINDING, None)
            vod = await asyncio.to_thread(streams.vod_at, channel, clip_from)
            made = await asyncio.to_thread(vod_footage.cut, vod, first, last, output, progress)
    except _GivenUp:
        _vod_clips.pop(moment_id, None)
        logger.info("[%s] cutting the clip of moment %d given up: shutting down", channel, moment_id)
        return
    except (NoVod, vod_footage.FootageError) as error:
        _vod_clips[moment_id] = {"state": dashboard_view.FOOTAGE_FAILED, "why": str(error)}
        logger.info("[%s] no clip cut of moment %d: %s", channel, moment_id, error)
        return
    except Exception:
        output.unlink(missing_ok=True)
        _vod_clips[moment_id] = {"state": dashboard_view.FOOTAGE_FAILED}
        logger.exception("[%s] cutting the clip of moment %d from the VOD failed", channel, moment_id)
        return

    # The clip is as much of what was asked for as the file holds, the
    # footage either side of it the rest - or, of a stretch chosen to hold
    # none of the clip, the whole of it.
    clip_start, clip_end = max(clip_from, made.started_at), min(clip_to, made.ended_at)
    if stretch is not None and (clip_end - clip_start).total_seconds() < VOD_CLIP_LEAST_SECONDS:
        clip_start, clip_end = made.started_at, made.ended_at
    clip_seconds = (clip_end - clip_start).total_seconds()
    if clip_seconds < VOD_CLIP_LEAST_SECONDS:
        output.unlink(missing_ok=True)
        _vod_clips[moment_id] = {
            "state": dashboard_view.FOOTAGE_FAILED,
            "why": "The VOD holds nothing of the clip itself, only of the footage around it.",
        }
        logger.info("[%s] no clip cut of moment %d: the VOD does not hold it", channel, moment_id)
        return
    extent = (
        (clip_start - made.started_at).total_seconds(),
        clip_seconds,
        max((made.ended_at - clip_end).total_seconds(), 0.0),
    )
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
        if row is not None:
            update_moment_clip_path(
                conn,
                moment_id,
                output.relative_to(CLIPS_DIR).as_posix(),
                clip_start=clip_start.isoformat(),
                clip_duration=extent[1],
                context_before=extent[0],
                context_after=extent[2],
            )
    finally:
        conn.close()
    if row is None:
        # Removed meanwhile.
        output.unlink(missing_ok=True)
        _vod_clips.pop(moment_id, None)
        return
    _vod_clips[moment_id] = {"state": dashboard_view.FOOTAGE_DONE, "short": made.short, "muted": made.muted}
    logger.info(
        "[%s] clip of moment %d cut from the VOD: %s (%.0f s, with %.0f s before it and %.0f s after)",
        channel, moment_id, output, extent[1], extent[0], extent[2],
    )
    for analyse in _analysis_steps():
        _track_task(analyse(moment_id, channel, output, extent))


def _moment_window(row) -> tuple[datetime, datetime]:
    """When a moment's reaction ran, on chat's clock."""
    return datetime.fromisoformat(row["window_start"]), datetime.fromisoformat(row["window_end"])


async def _with_clip_length(conn, row):
    """The moment with the length of its clip filled in. Clips cut before
    lengths were stored are measured the first time one is opened, and that
    is kept; a file that can't be measured is left as it is."""
    if not row["clip_path"] or row["clip_duration"] is not None:
        return row
    path = CLIPS_DIR / row["clip_path"]
    if not path.exists():
        return row
    duration = await asyncio.to_thread(recorder.probe_duration, path)
    if duration is None:
        return row
    update_moment_clip_duration(conn, row["id"], duration)
    return get_moment(conn, row["id"])


def _chat_delay(conn, channel_slug: str) -> int:
    """How far behind its broadcast a channel's chat is taken to run: what
    was set for the channel on the review page, or what a channel of its
    platform starts out with."""
    stored = get_chat_delay(conn, channel_slug)
    return chat_trace.default_chat_delay(channel_slug) if stored is None else stored


def _chat_against_clip(conn, row, chat_delay: int) -> tuple[dict | None, list[dict]]:
    """The strip under a moment's clip and the chat lines beside it: what
    chat was doing from a little before the clip to a little after it, on
    the clip's own time axis. No strip when the clip can't be placed at all
    (see chat_trace.clip_timeline)."""
    tuned = _tuning(conn, row["broadcaster_user_id"])
    timeline = chat_trace.clip_timeline(
        row,
        pre_roll=tuned.pre_roll_seconds,
        post_roll=tuned.post_roll_seconds,
        playback_delay=tuned.playback_delay_seconds,
        chat_delay=chat_delay,
        context_before=tuned.context_before_seconds,
        context_after=tuned.context_after_seconds,
    )
    if timeline is None:
        return None, []
    if timeline.chat_start is None:
        return chat_trace.trace(timeline, [], [], usual=0.0, window=None), []

    messages = get_chat_between(
        conn,
        row["channel_slug"],
        timeline.chat_start + timedelta(seconds=timeline.start),
        timeline.chat_start + timedelta(seconds=timeline.end),
        CHAT_REPLAY_LIMIT,
    )
    window = _moment_window(row)
    laughing_too = tuned.detector.added_laugh_emote_patterns
    laugh_names = detector.laugh_emote_names(_channel_keywords(conn, row["broadcaster_user_id"]), laughing_too)
    everything, laughing = chat_trace.message_counts(messages, timeline, laugh_names, laughing_too)
    strip = chat_trace.trace(timeline, everything, laughing, usual=row["baseline_message_rate"], window=window)
    emotes = get_chat_emotes(conn, row["broadcaster_user_id"])
    chatters = {message["sender_username"] for message in messages if message["sender_username"]}
    identities = get_chat_identities(conn, row["broadcaster_user_id"], chatters)
    badges = get_channel_badges(conn, row["broadcaster_user_id"])
    return strip, chat_trace.chat_replay(messages, timeline, window, emotes, identities, badges)


def _queue_activity(conn, rows) -> dict[int, dict]:
    """What chat did around each moment of the queue (see
    chat_trace.queue_activity), by moment id. Imported clips have no chat
    and are left out."""
    activity = {}
    for row in rows:
        if row["reason"] == dashboard_view.IMPORT_REASON:
            continue
        window = _moment_window(row)
        start, end = chat_trace.spark_span(window[0])
        end = max(end, window[1] + timedelta(seconds=chat_trace.MOMENT_PADDING_SECONDS))
        messages = get_chat_between(conn, row["channel_slug"], start, end, QUEUE_CHAT_LIMIT)
        activity[row["id"]] = chat_trace.queue_activity(
            messages,
            window,
            _channel_keywords(conn, row["broadcaster_user_id"]),
            _tuning(conn, row["broadcaster_user_id"]).detector.added_laugh_emote_patterns,
        )
    return activity


def _open_moment(conn, row, today: date) -> dict:
    """Everything the review page shows of the one moment that is open."""
    pending = _pending_analysis(row)
    chat_delay = _chat_delay(conn, row["channel_slug"])
    strip, chat = _chat_against_clip(conn, row, chat_delay)
    return {
        "id": row["id"],
        "channel": row["channel_slug"],
        # The day its stream went live, which the queue may be narrowed to.
        "stream_day": dashboard_view.stream_day(row).isoformat(),
        "when": dashboard_view.when_words(to_local_datetime(row["detected_at"]), today),
        "stream_time": dashboard_view.stream_time_words(row["stream_elapsed_seconds"]),
        "clip_url": _clip_url(row["clip_path"], versioned=True) if row["clip_path"] else None,
        "clip_state": _clip_state(row, _tuning(conn, row["broadcaster_user_id"])),
        # Its clip is cut from the VOD, so it can be cut again once deleted.
        "clip_on_request": bool(row["clip_on_request"]),
        # Of a moment of a channel tracked for moments that has no clip yet:
        # where asking for it is, and where that stands.
        "on_request": (
            {
                "url": f"/moments/{row['id']}/clip",
                **_vod_clip_standing(row["id"]),
                "stretch": _vod_clip_stretch(row),
            }
            if row["clip_on_request"] and not row["clip_path"]
            else None
        ),
        # Of such a moment, where the page asks where in its stream's VOD it
        # is, to play it there - on a platform that lets it.
        "vod_watch": (
            f"/moments/{row['id']}/vod"
            if row["clip_on_request"]
            and not row["clip_path"]
            and platforms.platform_of(row["channel_slug"]) in VOD_PLAYED_HERE
            else None
        ),
        # Where the moment is watched on its platform: its stream's VOD,
        # from where its clip begins - where that was found.
        "watch": (
            {
                "url": row["watch_url"],
                "words": dashboard_view.watch_words(
                    platforms.TITLES.get(platforms.platform_of(row["channel_slug"]), "")
                ),
            }
            if row["watch_url"]
            else None
        ),
        # How far into its file the clip begins: the footage that led up to
        # it comes first. The page starts the player there.
        "clip_lead": dashboard_view.number_words(row["context_before"] or 0.0, 3),
        "strip": strip,
        "summary": dashboard_view.summary_words(row),
        "rating": row["rating"],
        "rating_words": dashboard_view.rating_words(row["rating"]),
        # Something cut out of it has been downloaded from Trim.
        "downloaded": row["downloaded_at"] is not None,
        # Its clip has been played, or its stream's VOD opened.
        "watched": row["watched_at"] is not None,
        # Its clip is kept here, not only a link into the VOD.
        "on_disk": row["clip_path"] is not None,
        "stream_type": row["stream_type"],
        "moment_type": row["moment_type"],
        "notes": row["notes"] or "",
        # Tags of one's own, and every tag there is to pick from when another
        # is given.
        "tags": get_moment_tags(conn, row["id"]),
        "quick_tags": _quick_tags(conn, row["id"]),
        "known_tags": [tag for tag, _count in get_tag_counts(conn)],
        "tag_max": dashboard_view.TAG_MAX_LENGTH,
        "title": row["title"] or "",
        "title_max": MOMENT_TITLE_MAX_LENGTH,
        "analysis": [
            {"label": label, "text": row[name] or "", "pending": name in pending}
            for name, label in ANALYSIS_SETTINGS
            if name in ANALYSIS_TEXT_RESULTS and (row[name] or name in pending)
        ],
        "chat": chat,
        # Moving chat against the picture is offered where there is a picture
        # for it to be out of step with.
        "chat_delay": (
            {
                "seconds": chat_delay,
                "least": chat_trace.CHAT_DELAY_MIN_SECONDS,
                "most": chat_trace.CHAT_DELAY_MAX_SECONDS,
                # How far along the slider "as it arrived" is.
                "rest": dashboard_view.number_words(
                    chat_trace.CHAT_DELAY_MAX_SECONDS
                    / (chat_trace.CHAT_DELAY_MAX_SECONDS - chat_trace.CHAT_DELAY_MIN_SECONDS),
                    4,
                ),
            }
            if row["clip_path"] and strip and strip["has_chat"]
            else None
        ),
        # Cutting a stretch of the footage out for an editor: where there is
        # a clip to cut from and a timeline to choose the stretch on.
        "trim": (
            {
                "id": str(row["id"]),
                "url": f"/moments/{row['id']}/trim",
                "video_url": _clip_url(row["clip_path"], versioned=True),
                "lead": dashboard_view.number_words(row["context_before"] or 0.0, 3),
                "last": dashboard_view.number_words(clip_trim.footage(row)[1], 2),
                "chat": bool(chat),
                "chat_rest_words": "Chat where the review page has it",
                "time_hint": (
                    "A time in the clip, written like 0:12.5. With a minus in front it counts back "
                    "from the clip's start, with a plus on from its end."
                ),
                # A moment's strip shows all of its footage at once.
                "window": None,
                # What is said in a moment's cut can be written down alone.
                "transcribes": True,
                **_trim_dialog(),
            }
            if row["clip_path"] and row["clip_duration"] and strip
            else None
        ),
        # What is said in the footage, written down when it is asked for:
        # beside the clip, where there is a clip to write it down from.
        "transcript": _transcript(row) if row["clip_path"] else None,
        # More of the stream in the clip's file, before it or after it, from
        # the stream's own recording: where the clip can be found in one.
        "footage": (
            {
                "url": f"/moments/{row['id']}/footage",
                "choices": [
                    {"seconds": seconds, "words": dashboard_view.footage_choice_words(seconds)}
                    for seconds in dashboard_view.FOOTAGE_CHOICES
                ],
                "default": dashboard_view.FOOTAGE_DEFAULT_SECONDS,
                **_footage_standing(row["id"]),
            }
            if _takes_footage(row) and (CLIPS_DIR / row["clip_path"]).exists()
            else None
        ),
        # The moment's clip made into a reel by GitHub Actions, on the Reels
        # page: where the service is set up for that and there is a clip to
        # make it of.
        "reel": _reel_link(conn, row) if settings.reels and row["clip_path"] else None,
    }


def _quick_tags(conn, moment_id: int) -> list[str]:
    """The tags given last that the moment does not have yet: offered
    beside the field a tag is typed in, to be given with a click. Asked for
    a few more than are shown, as the moment may have some of them."""
    have = set(get_moment_tags(conn, moment_id))
    recent = get_recent_tags(conn, dashboard_view.QUICK_TAGS + len(have))
    return [tag for tag in recent if tag not in have][: dashboard_view.QUICK_TAGS]


def _tag_choices(conn, chosen: str) -> list[dict]:
    """What the review queue can be narrowed to by tag: every tag a moment
    has, with how many have it - and the chosen one even where no moment has
    it any more, so the list still says what was chosen."""
    counts = dict(get_tag_counts(conn))
    if chosen:
        counts.setdefault(chosen, 0)
    return [{"tag": name, "label": f"{name} ({counts[name]})"} for name in sorted(counts)]


def _trim_dialog() -> dict:
    """What every Trim dialog is told, whatever it cuts from."""
    return {
        "min_seconds": dashboard_view.number_words(clip_trim.MIN_SECONDS),
        "chat_shift_limit": dashboard_view.number_words(clip_trim.CHAT_SHIFT_LIMIT_SECONDS),
        "chat_background": clip_trim.DEFAULT_CHAT_BACKGROUND,
        "chat_places": {"video": clip_trim.CHAT_VIDEO, "apart": clip_trim.CHAT_APART},
        # What the dialog's box of chat over the picture keeps to, as the
        # chat drawn into the cut does (see chat_video.placement), and where
        # it starts out.
        "chat_column": {
            "width": chat_video.WIDTH,
            "height": chat_video.HEIGHT,
            "margin": chat_video.MARGIN_PIXELS,
            "scale_least": chat_video.SCALE_LEAST,
            "scale_most": chat_video.SCALE_MOST,
            "least": chat_video.COLUMN_LEAST,
            "bottom": chat_video.BOTTOM_PIXELS,
        },
    }


def _asset_version() -> int:
    """Changes whenever the stylesheet or the script does, so a browser never
    pairs a new page with its cached copy of the old ones."""
    return max(int((STATIC_DIR / name).stat().st_mtime) for name in ("dashboard.css", "dashboard.js"))


def _today() -> date:
    return datetime.now().astimezone().date()


def _right_now(streamers) -> dict:
    """What the watched channels are doing right now, as the bar across the
    top says it of the service and the Channels page of each channel: the
    words (see dashboard_view.now_words), whether the lamp beside them is
    lit, and for the bar how many channels that is of. A page is made with
    this, and kept saying it while a stream is being recorded (see
    recordings_status)."""
    tracked = {row["slug"] for row in streamers if row["tracking_enabled"]}
    # A channel is looked at for any of these reasons: it is tracked for
    # clips or moments, or for its chat alone, or its stream is being kept
    # whole - or will be once it is on. One whose recording was ended is not
    # looked at for that until its next stream.
    chat_only = {row["slug"] for row in streamers if _tracking_of(row) in dashboard_view.TRACKED_BY_CHAT}
    whole_streams = set(recording_manager.stream_recordings())
    awaited = {
        row["slug"] for row in streamers if row["always_record"] and not recording_manager.is_held_off(row["slug"])
    }
    live = set(recording_manager.recording_channels())
    watching = _flags.get("watching_enabled", True)
    # No stream comes in of a channel tracked through its chat alone (for
    # the chat, or for moments), only its chat - while its platform says it
    # is live.
    seen_live = {slug for slug, look in recording_manager.looks().items() if look.live_since is not None}
    chatting = (chat_only & seen_live) - live if watching else set()
    return {
        "live": bool(live),
        "words": dashboard_view.now_words(
            live=bool(live), recorded=bool(live & whole_streams), chat_live=bool(chatting)
        ),
        "count": dashboard_view.channel_count_words(
            len(live | chatting), len(tracked | chat_only | whole_streams | awaited)
        ),
        "channels": {
            slug: {
                "live": slug in live,
                "words": dashboard_view.now_words(
                    live=slug in live,
                    recorded=slug in whole_streams,
                    looked_at=(
                        slug in whole_streams or slug in awaited or (watching and slug in tracked | chat_only)
                    ),
                    chat_live=slug in chatting,
                ),
            }
            for slug in (row["slug"] for row in streamers)
        },
    }


def _health_facts(streamers, right_now: dict, *, stored_chat: dict | None = None, **looked_up) -> health.Facts:
    """What the Health page, and the count beside its name in the bar of
    every page, are made from (see health.py): what the service has noticed
    of the things it depends on. `right_now` is what the channels are doing
    (see _right_now). The page itself adds what it takes the database or a
    walk over the disk to know: `stored_chat`, when each channel's newest
    stored message arrived by broadcaster id, and health.Facts' `drops` and
    `use` - none of which changes what is trouble."""
    looks = recording_manager.looks()
    runs = recording_manager.recorder_runs()
    channels = []
    for row in streamers:
        slug, owner = row["slug"], row["broadcaster_user_id"]
        look, run = looks.get(slug), runs.get(slug)
        chat = [at for at in (_heard.chat_at.get(owner), (stored_chat or {}).get(owner)) if at is not None]
        channels.append(
            health.Channel(
                slug=slug,
                platform=row["platform"],
                now_words=right_now[slug]["words"],
                coming_in=right_now[slug]["live"],
                live_since=look.live_since if look else None,
                trouble=look.trouble if look else None,
                last_chat_at=max(chat, default=None),
                recording_since=run.since if run else None,
                footage_at=run.footage_at if run else None,
                has_vod=bool(run and run.has_vod),
            )
        )
    try:
        free, room = stream_recording.free_bytes(), recording_manager.room_left()
    except OSError:
        # Said on the Health page. Every page asks, and none may fail for it.
        free = room = None
    looked_at, funnel = _funnel or (None, None)
    return health.Facts(
        now=datetime.now(timezone.utc),
        started_at=_started_at,
        channels=tuple(channels),
        watching=_flags.get("watching_enabled", True),
        last_webhook_at=_heard.last_at,
        refused=_heard.refused,
        last_refused_at=_heard.last_refused_at,
        subscriptions=_subscriptions,
        check_seconds=SUBSCRIPTION_CHECK_SECONDS,
        round_finished_at=recording_manager.round_finished_at(),
        round_seconds=recording_manager.TICK_INTERVAL_SECONDS,
        free=free,
        room=room,
        min_free=recording_manager.MIN_FREE_BYTES,
        funnel=funnel,
        funnel_looked_at=looked_at,
        port=_served_port,
        twitch=_twitch_facts(sum(1 for row in streamers if row["platform"] == platforms.TWITCH)),
        youtube=_youtube_facts(sum(1 for row in streamers if row["platform"] == platforms.YOUTUBE)),
        tiktok=_tiktok_facts(sum(1 for row in streamers if row["platform"] == platforms.TIKTOK)),
        bot=_bot_facts(streamers),
        notifications=_notification_facts(),
        **looked_up,
    )


def _notification_facts() -> health.Notifications | None:
    """Where notifications go and what they tell of, for the Health page:
    None while they go nowhere."""
    notes = _notes()
    if not notes.destinations:
        return None
    return health.Notifications(
        destinations=tuple(
            health.NoteDestination(
                destination.name,
                destination.where(),
                notes.sent[destination.name].sent_at,
                notes.sent[destination.name].trouble,
            )
            for destination in notes.destinations
        ),
        clips=_notifying("notify_clips"),
        clip_videos=_notifying("notify_clip_videos"),
        recordings=_notifying("notify_recordings"),
        problems=_notifying("notify_health"),
        dashboard_url=_note_setup.dashboard_url,
    )


def _tiktok_facts(channels: int) -> health.TikTokChat | None:
    """Where reading TikTok's chat stands, for the Health page: None while
    no TikTok channel is watched."""
    if not channels:
        return None
    reader = _tiktok_reader
    if reader is None:
        return health.TikTokChat(channels=channels)
    reading, failing = dict(reader.reading), dict(reader.failing)
    return health.TikTokChat(
        channels=channels,
        recorded=reader.wanted,
        reading=tuple(sorted(reading.items())),
        waiting=tuple(sorted(reader.waiting)),
        failing=tuple(sorted((slug, why, since) for slug, (why, since) in failing.items())),
        last_heard_at=reader.last_heard_at,
    )


def _bot_account(platform: str) -> health.BotAccount:
    """As whom the bot writes on Kick or Twitch, as far as the service knows
    without asking: the account that signed in, and what it let the bot
    do."""
    if platform == platforms.TWITCH:
        if not settings.twitch:
            return health.BotAccount(platform, set_up=False)
        tokens, scope = _twitch_token_keeper(), twitch_auth.WRITE_SCOPE
    else:
        tokens, scope = _kick_bot_tokens(), kick_auth.WRITE_SCOPE
    token = tokens.account
    if token is None:
        # Why there is none, where a token was asked for and none could be
        # had: a sign-in that lapsed says so.
        return health.BotAccount(platform, sign_in=tokens.trouble)
    return health.BotAccount(platform, login=token.login, may_write=token.may(scope))


def _bot_facts(streamers) -> health.ChatBot:
    """Where the bot in chat stands, for the Health page: the channels it
    writes in the chat of, as which accounts."""
    bot = _bot()
    channels = []
    for row in streamers:
        owner = row["broadcaster_user_id"]
        if not _tuning_now(owner).bot_writes:
            continue
        written = bot.written.get(owner) or chat_bot.Written()
        channels.append(health.BotChannel(row["slug"], row["platform"], written.sent_at, written.trouble))
    return health.ChatBot(
        channels=tuple(channels),
        accounts=(_bot_account(platforms.KICK), _bot_account(platforms.TWITCH)),
        sign_in_url=KICK_SIGN_IN_PATH,
        redirect_uri=settings.kick_redirect_uri,
    )


def _youtube_facts(channels: int) -> health.YouTubeChat | None:
    """Where reading YouTube's chat stands, for the Health page: None while
    no YouTube channel is watched."""
    if not channels:
        return None
    reader = _youtube_reader
    if reader is None:
        return health.YouTubeChat(channels=channels)
    reading, unavailable, failing = dict(reader.reading), dict(reader.unavailable), dict(reader.failing)
    return health.YouTubeChat(
        channels=channels,
        reading=tuple(sorted(reading.items())),
        unavailable=tuple(sorted(unavailable.items())),
        failing=tuple(sorted((slug, why, since) for slug, (why, since) in failing.items())),
        last_heard_at=reader.last_heard_at,
    )


def _twitch_facts(channels: int) -> health.TwitchChat | None:
    """Where reading Twitch's chat stands, for the Health page: None while
    the service neither is set up for Twitch nor watches a Twitch channel."""
    if not settings.twitch:
        return health.TwitchChat(set_up=False, channels=channels) if channels else None
    reader = _twitch_reader
    if reader is None:
        return health.TwitchChat(set_up=True, channels=channels)
    return health.TwitchChat(
        set_up=True,
        channels=channels,
        account=reader.account,
        reading=len(reader.subscribed),
        connected_since=reader.connected_since,
        last_heard_at=reader.last_heard_at,
        trouble=reader.trouble,
        trouble_since=reader.trouble_since,
        needs_sign_in=reader.needs_sign_in,
        refused=tuple(reader.refused_channels()),
    )


def _page_context(conn, nav: str) -> dict:
    """What every dashboard page needs: which page it is, and the state of
    the service shown in the bar across its top."""
    streamers = get_streamers(conn)
    tracked = {row["slug"] for row in streamers if row["tracking_enabled"]}
    recording = recording_manager.recording_channels()
    watching = _flags.get("watching_enabled", True)
    now = _right_now(streamers)
    troubles = health.report(_health_facts(streamers, now["channels"]), _today())["troubles"]
    return {
        "nav": nav,
        "asset_version": _asset_version(),
        "watching_enabled": watching,
        "streamers": streamers,
        "now": now,
        # Beside "Health" in the bar: how much there is trouble with.
        "health_flag": health.flag_words(troubles),
        "service_words": dashboard_view.service_words(
            # About moments, so only the channels they can come from count.
            recording=sum(1 for slug in recording if slug in tracked),
            tracked=len(tracked),
            watchlist=len(streamers),
            watching=watching,
            shutting_down=_shutdown_requested,
        ),
        "shutdown_requested": _shutdown_requested,
        "shutdown_words": dashboard_view.shutdown_words(len(_moment_sessions) + len(_background_tasks)),
        # The Reels page is in the bar where the service is set up for reels.
        "reels_on": settings.reels,
    }


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    show: str = dashboard_view.SHOW_UNRATED,
    channel: str | None = None,
    order: str = dashboard_view.ORDER_NEWEST,
    downloaded: str = dashboard_view.DOWNLOADED_ANY,
    on_disk: str = dashboard_view.ON_DISK_ANY,
    tag: str = "",
    day: str = "",
    offset: int = 0,
    moment: int | None = None,
):
    """The review page: a queue of moments and the one that is open.

    `show` picks the list (unrated, all, best), `channel` narrows it to one
    channel, `order` says whether the newest or the most promising come first,
    `downloaded` keeps only the moments downloaded from Trim or only the
    others, `on_disk` only those whose clip is on disk or only the others
    (a link into the VOD and nothing more), `tag` only those given that tag,
    `day` ("2026-11-14") only those from streams that went live that day -
    a stream that ran past midnight keeps its later moments on the day it
    started - and `offset` pages through it. `moment` is the one to open; left
    out, it is the first of the list, and with an empty list the page says
    what the service is doing instead.
    """
    show = show if show in dashboard_view.SHOWS else dashboard_view.SHOW_UNRATED
    channel = channel or None
    order = dashboard_view.ORDER_ALIASES.get(order, order)
    order = order if order in dashboard_view.ORDERS else dashboard_view.ORDER_NEWEST
    downloaded = downloaded if downloaded in dashboard_view.DOWNLOADEDS else dashboard_view.DOWNLOADED_ANY
    taken = dashboard_view.DOWNLOADED_FILTERS[downloaded]
    on_disk = on_disk if on_disk in dashboard_view.ON_DISKS else dashboard_view.ON_DISK_ANY
    kept = dashboard_view.ON_DISK_FILTERS[on_disk]
    tag = dashboard_view.tag_name(tag)
    stream_day = dashboard_view.parse_day(day)
    started = dashboard_view.day_bounds(stream_day) if stream_day is not None else None
    today = _today()

    conn = get_connection()
    try:
        counts = {
            name: count_moments(
                conn, channel_slug=channel, downloaded=taken, on_disk=kept, tag=tag, stream_started=started, **filters
            )
            for name, filters in SHOW_FILTERS.items()
        }
        # A list gets shorter as its moments are rated, so a page that was
        # there a minute ago may be past its end now: show the last one then.
        offset = dashboard_view.page_offset(offset, MOMENTS_PAGE_SIZE, counts[show])
        rows = get_recent_moments(
            conn,
            limit=MOMENTS_PAGE_SIZE,
            offset=offset,
            channel_slug=channel,
            downloaded=taken,
            on_disk=kept,
            tag=tag or None,
            stream_started=started,
            most_promising=order == dashboard_view.ORDER_PROMISE,
            **SHOW_FILTERS[show],
        )
        activity = _queue_activity(conn, rows)
        spark_top = chat_trace.spark_top(chat["all"] for chat in activity.values())
        groups = dashboard_view.queue_groups(rows, today, {key: chat["said"] for key, chat in activity.items()})
        for group in groups:
            for item in group["rows"]:
                item["href"] = dashboard_view.review_url(
                    show,
                    channel,
                    order=order,
                    downloaded=downloaded,
                    on_disk=on_disk,
                    tag=tag,
                    day=stream_day,
                    offset=offset,
                    moment=item["id"],
                )
                chat = activity.get(item["id"])
                item["spark"] = chat_trace.spark_paths(chat["all"], chat["laugh"], spark_top) if chat else None

        opened = get_moment(conn, moment) if moment is not None else None
        if opened is None and rows:
            opened = rows[0]
        if opened is not None:
            opened = await _with_clip_length(conn, opened)

        empty = None
        if not rows:
            newest = get_recent_moments(conn, limit=1, channel_slug=channel)
            empty = dashboard_view.empty_queue_words(
                show,
                channel,
                to_local_datetime(newest[0]["detected_at"]) if newest else None,
                today,
                downloaded,
                on_disk,
                tag,
                stream_day,
            )

        context = _page_context(conn, "review")
        context.update(
            {
                "show": show,
                "tabs": [
                    {
                        "show": name,
                        "label": dashboard_view.SHOW_LABELS[name],
                        "count": counts[name],
                        "href": dashboard_view.review_url(
                            name,
                            channel,
                            order=order,
                            downloaded=downloaded,
                            on_disk=on_disk,
                            tag=tag,
                            day=stream_day,
                        ),
                        "current": name == show,
                    }
                    for name in dashboard_view.SHOWS
                ],
                "channels": get_moment_channels(conn),
                "selected_channel": channel,
                "order": order,
                "orders": [
                    {"order": name, "label": dashboard_view.ORDER_LABELS[name]} for name in dashboard_view.ORDERS
                ],
                "downloaded": downloaded,
                "downloadeds": [
                    {"downloaded": name, "label": dashboard_view.DOWNLOADED_LABELS[name]}
                    for name in dashboard_view.DOWNLOADEDS
                ],
                "on_disk": on_disk,
                "on_disks": [
                    {"on_disk": name, "label": dashboard_view.ON_DISK_LABELS[name]}
                    for name in dashboard_view.ON_DISKS
                ],
                "tag": tag,
                # Every tag there is, and the chosen one even where no moment
                # has it any more, so the list still says what was chosen.
                "tags": _tag_choices(conn, tag),
                # Every day a stream with a moment went live, the channel's
                # where one is chosen.
                "day": stream_day.isoformat() if stream_day is not None else "",
                "days": dashboard_view.day_choices(get_stream_starts(conn, channel), stream_day, today),
                "groups": groups,
                "empty": empty,
                "paging": dashboard_view.pages(
                    offset,
                    MOMENTS_PAGE_SIZE,
                    counts[show],
                    lambda other: dashboard_view.review_url(
                        show,
                        channel,
                        order=order,
                        downloaded=downloaded,
                        on_disk=on_disk,
                        tag=tag,
                        day=stream_day,
                        offset=other,
                    ),
                ),
                # The list's ends in its paging: newer and older, or more and less promising.
                "paging_words": (
                    ("More promising", "Less promising")
                    if order == dashboard_view.ORDER_PROMISE
                    else ("Newer", "Older")
                ),
                "moment": _open_moment(conn, opened, today) if opened is not None else None,
                # Offered from an empty list when there is something to go through elsewhere.
                "rated_href": (
                    dashboard_view.review_url(
                        dashboard_view.SHOW_ALL,
                        channel,
                        order=order,
                        downloaded=downloaded,
                        on_disk=on_disk,
                        tag=tag,
                        day=stream_day,
                    )
                    if show != dashboard_view.SHOW_ALL and counts[dashboard_view.SHOW_ALL]
                    else None
                ),
                "moment_status": _moment_status(conn),
                "best_rating_min": dashboard_view.BEST_RATING_MIN,
                "spark_height": chat_trace.SPARK_HEIGHT,
                "spark_steps": chat_trace.SPARK_STEPS,
                "stream_types": STREAM_TYPES,
                "moment_types": MOMENT_TYPES,
            }
        )
    finally:
        conn.close()

    return templates.TemplateResponse(request, "review.html", context)


@app.get("/dashboard/moments/{moment_id}", response_class=HTMLResponse)
async def dashboard_moment(request: Request, moment_id: int):
    """One moment as the review page shows it, on its own - what the page
    fetches to open another moment from the queue without loading everything
    around it again."""
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        context = {
            "moment": _open_moment(conn, await _with_clip_length(conn, row), _today()),
            "stream_types": STREAM_TYPES,
            "moment_types": MOMENT_TYPES,
        }
    finally:
        conn.close()
    return templates.TemplateResponse(request, "_moment.html", context)


@app.get("/dashboard/channels", response_class=HTMLResponse)
async def dashboard_channels(request: Request):
    """The watchlist and the controls of the service itself."""
    today = _today()
    conn = get_connection()
    try:
        context = _page_context(conn, "channels")
        whole_streams = _by_channel(_stream_recordings_not_over())
        moments = count_moments_by_channel(conn)
        recordings = Counter(row["broadcaster_user_id"] for row in get_stream_recordings(conn))
        context.update(
            {
                "watchlist": [
                    {
                        "slug": row["slug"],
                        "broadcaster_user_id": row["broadcaster_user_id"],
                        "platform": platforms.TITLES.get(row["platform"], row["platform"]),
                        "platform_user_id": row["platform_user_id"],
                        "added": dashboard_view.date_words(to_local_datetime(row["added_at"]).date(), today),
                        "now": context["now"]["channels"][row["slug"]],
                        "tracking": _tracking_of(row),
                        # How the clips of its moments are cut, offered
                        # while it is tracked for moments.
                        "moment_clips": (
                            dashboard_view.MOMENT_CLIPS_AUTOMATIC
                            if row["moments_auto_cut"]
                            else dashboard_view.MOMENT_CLIPS_ON_REQUEST
                        ),
                        # Where its stream is followed from - offered for a
                        # Kick channel alone, whose VOD is written as it goes.
                        "stream_source": (
                            dashboard_view.STREAM_SOURCE_VOD
                            if row["stream_from_vod"]
                            else dashboard_view.STREAM_SOURCE_LIVE
                        ),
                        "stream_source_offered": row["platform"] == platforms.KICK,
                        # Moments only where a clip can be cut afterwards.
                        "tracking_choices": dashboard_view.tracking_choices(row["platform"] in platforms.KEEP_VODS),
                        # What its platform was last seen to list of its
                        # VODs, where that keeps footage from being had from
                        # them once a stream is over - None where it does
                        # not, or nothing has been seen yet.
                        "vods": (
                            {
                                "words": dashboard_view.VOD_ACCESS_WORDS[row["vod_access"]],
                                "said": streams.vod_trouble(row["slug"], row["vod_access"]),
                            }
                            if row["vod_access"] in dashboard_view.VOD_ACCESS_WORDS
                            else None
                        ),
                        # Never tracked: there is no choice for it.
                        "recorded_only": row["platform"] in platforms.RECORDED_ONLY,
                        "always_record": bool(row["always_record"]),
                        # Its stream being kept whole, or the last such
                        # recording still being saved - None if neither.
                        "whole_stream": whole_streams.get(row["slug"]),
                        # What removing it can delete as well.
                        "kept": dashboard_view.kept_words(
                            moments.get(row["broadcaster_user_id"], 0), recordings[row["broadcaster_user_id"]]
                        ),
                    }
                    for row in context["streamers"]
                ],
                "moment_clips_choices": dashboard_view.MOMENT_CLIPS_CHOICES,
                "stream_source_choices": dashboard_view.STREAM_SOURCE_CHOICES,
                "analysis_settings": [
                    {
                        "name": name,
                        "label": label,
                        "caption": dashboard_view.ANALYSIS_CAPTIONS[name],
                        "enabled": _flags.get(SETTING_KEYS[name], False),
                    }
                    for name, label in ANALYSIS_SETTINGS
                ],
            }
        )
    finally:
        conn.close()

    return templates.TemplateResponse(request, "channels.html", context)


# What takes the room on the disk is found by walking the folders, which
# takes a moment once there are thousands of clips - and the Health page
# asks again every few seconds. So what was measured is kept for this long.
DISK_USE_SECONDS = 300
_disk_use: tuple[float, tuple[tuple[str, int], ...]] | None = None


def _size_of(path: Path) -> int:
    """How much room a file takes, or everything under a folder. What can't
    be looked at counts for nothing."""
    try:
        if not path.is_dir():
            return path.stat().st_size
    except OSError:
        return 0
    total = 0
    folders = [path]
    while folders:
        try:
            with os.scandir(folders.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            folders.append(Path(entry.path))
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _measure_disk_use() -> tuple[tuple[str, int], ...]:
    return (
        ("Clips", _size_of(CLIPS_DIR)),
        ("Stream recordings", _size_of(STREAMS_DIR)),
        ("Buffers clips are cut from", _size_of(recorder.RECORDINGS_DIR)),
        ("Database", _size_of(db.DB_PATH)),
        ("Logs", _size_of(LOG_FILE.parent)),
    )


async def _disk_use_now() -> tuple[tuple[str, int], ...]:
    global _disk_use
    if _disk_use is None or time.monotonic() - _disk_use[0] >= DISK_USE_SECONDS:
        _disk_use = (time.monotonic(), await asyncio.to_thread(_measure_disk_use))
    return _disk_use[1]


# What "Delete old clips" would remove, looked at as seldom as the disk's use.
_old_clips_use: tuple[float, tuple[int, int]] | None = None


async def _old_clips_use_now() -> tuple[int, int]:
    global _old_clips_use
    if _old_clips_use is None or time.monotonic() - _old_clips_use[0] >= DISK_USE_SECONDS:
        _old_clips_use = (time.monotonic(), await asyncio.to_thread(_old_weak_clips_use))
    return _old_clips_use[1]


@app.get("/dashboard/health", response_class=HTMLResponse)
async def dashboard_health(request: Request):
    """The Health page: whether what the service depends on is there -
    webhooks arriving, Kick's chat subscriptions, the bot in chat, the
    recorders, room on the disk, the tunnel (see health.py). Its script
    fetches it again every few seconds and puts what it says now in place of
    what it said."""
    global _served_port, _tunnel_look
    server = request.scope.get("server")
    if server and server[1]:
        _served_port = server[1]
    if _funnel is None:
        await _look_at_tunnel()
    elif (datetime.now(timezone.utc) - _funnel[0]).total_seconds() >= TUNNEL_FRESH_SECONDS:
        # Looked at again behind the page rather than before it: a client
        # that takes its time to answer must not hold the page up.
        if _tunnel_look is None or _tunnel_look.done():
            _tunnel_look = asyncio.create_task(_look_at_tunnel())
    use = await _disk_use_now()
    old_clips, old_clips_size = await _old_clips_use_now()

    conn = get_connection()
    try:
        context = _page_context(conn, "health")
        stored_chat = {}
        for row in context["streamers"]:
            span = get_chat_span(conn, row["broadcaster_user_id"])
            if span is not None:
                stored_chat[row["broadcaster_user_id"]] = to_local_datetime(span[1])
        facts = _health_facts(
            context["streamers"],
            context["now"]["channels"],
            stored_chat=stored_chat,
            drops=health.read_drops(get_subscription_drops(conn)),
            renames=health.read_renames(get_channel_renames(conn)),
            use=use,
        )
    finally:
        conn.close()

    report = health.report(facts, _today())
    context.update(
        {
            "health": report,
            "health_flag": health.flag_words(report["troubles"]),
            "log_file": LOG_FILE.as_posix(),
            "old_clips": {
                "count": old_clips,
                "size": dashboard_view.size_words(old_clips_size),
                "days": OLD_CLIP_DAYS,
                "keep_rating": KEEP_CLIP_RATING,
            },
        }
    )
    return templates.TemplateResponse(request, "health.html", context)


# The tabs of the Settings page after the ones of its sections
# (tuning.GROUPS): where notifications go - on the page for all channels, as
# they are the service's - and trying what is in the form on stored chat.
SETTINGS_NOTIFICATIONS = "notifications"
SETTINGS_TRIAL = "trial"


@app.get("/dashboard/settings", response_class=HTMLResponse)
async def dashboard_settings(request: Request, channel: str | None = None, section: str | None = None):
    """The Settings page: what of detection and of clips can be set (see
    tuning.py) - for all channels, or with `channel` for one of the
    watchlist's, which then shows what it has of its own. Its sections are
    tabs, of which `section` is the one shown (the first, unless it names
    one the page has); the script keeps it in the address as they are
    switched, so the page fetched again after a save shows the same one."""
    channel = channel or None
    conn = get_connection()
    try:
        streamers = get_streamers(conn)
        row = next((streamer for streamer in streamers if streamer["slug"] == channel), None)
        if channel and row is None:
            raise HTTPException(status_code=404, detail=f"unknown channel {channel!r}")

        for_all = tuning.stored(get_tuning(conn))
        own = bool(row and row["own_tuning"])
        if row is None:
            every, rest, rest_label = tuning.values(for_all), tuning.recommended_values(), "Recommended"
            address = "/tuning"
        else:
            # A channel that does not go by its own settings is shown the
            # ones it does go by.
            mine = _own_values(conn, row)
            every, rest, rest_label = tuning.values(for_all, mine), tuning.values(for_all), "All channels"
            address = f"/channels/{quote(channel)}/tuning"

        sections = tuning.form(every, rest, rest_label, for_channel=row is not None)
        editable = row is None or own
        # There is chat to try them on once there is a channel to have it.
        trial = editable and bool(streamers)
        notifications = _notification_form() if row is None else None
        tabs = [
            *(item["key"] for item in sections),
            *([SETTINGS_NOTIFICATIONS] if notifications else []),
            *([SETTINGS_TRIAL] if trial else []),
        ]

        context = _page_context(conn, "settings")
        context.update(
            {
                "channel": channel,
                "channels": [
                    {"slug": streamer["slug"], "own": bool(streamer["own_tuning"])} for streamer in streamers
                ],
                "own": own,
                "editable": editable,
                "sections": sections,
                "trial": trial,
                "notifications": notifications,
                "shown": section if section in tabs else tabs[0],
                "save_url": address,
                "trial_url": f"{address}/trial",
                "own_url": f"/channels/{quote(channel)}/own_tuning" if channel else None,
                "own_words": (
                    dashboard_view.own_settings_words(
                        [streamer["slug"] for streamer in streamers if streamer["own_tuning"]]
                    )
                    if row is None
                    else None
                ),
                "trial_messages": dashboard_view.count_words(TRIAL_MESSAGE_LIMIT, "message"),
                "bot": _bot_settings_words(row) if row is not None else None,
            }
        )
    finally:
        conn.close()

    return templates.TemplateResponse(request, "settings.html", context)


def _notification_form() -> dict:
    """The Settings page's Notifications tab: where notes go - each value
    and whether it was saved here or comes from .env, a secret only as
    whether one is set - and which kinds go out."""
    notes, saved, env = _notes(), _saved_setup(), _env_setup()
    groups = []
    for title, names in dashboard_view.NOTIFY_SETUP_GROUPS:
        fields = []
        for name in names:
            value = getattr(_note_setup, name)
            secret = name in notify.SECRETS
            fields.append(
                {
                    "name": name,
                    "label": notify.SETUP_LABELS[name],
                    "value": "" if secret else value,
                    "secret": secret,
                    "set": bool(value),
                    "saved": name in saved,
                    "placeholder": dashboard_view.setup_placeholder(name, bool(value), name in saved),
                    "caption": dashboard_view.setup_caption(name, bool(getattr(env, name)), name in saved),
                }
            )
        groups.append({"title": title, "fields": fields})
    going = [destination.name for destination in notes.destinations]
    return {
        "lead": dashboard_view.notify_lead_words(going),
        "going": bool(going),
        "groups": groups,
        "kinds": [
            {
                "name": name,
                "label": label,
                "caption": dashboard_view.NOTIFY_CAPTIONS[name],
                "enabled": _flags.get(SETTING_KEYS[name], SETTING_DEFAULTS[SETTING_KEYS[name]]),
            }
            for name, label in NOTIFY_SETTINGS
        ],
    }


def _bot_settings_words(row) -> dict:
    """What a channel's Settings say of the bot beside its own section: as
    whom it writes on the channel's platform - and, on Kick, where another
    account signs in."""
    platform = row["platform"]
    account = None if platform in health.NOT_WRITTEN else _bot_account(platform)
    kick = platform == platforms.KICK
    return {
        "words": health.bot_account_words(account, platform),
        "sign_in": (
            {"url": KICK_SIGN_IN_PATH, "words": "Sign in another account" if account.login else "Sign one in"}
            if kick
            else None
        ),
    }


# How much of a recording's chat the page is given at a time: from this long
# before the second it asks about to this long after it, and at most this
# many lines - past which the stretch ends where the lines do, and the page
# asks again from there.
RECORDING_CHAT_BEFORE_SECONDS = 60
RECORDING_CHAT_AFTER_SECONDS = 300
RECORDING_CHAT_LIMIT = 3000


def _recording_chat_delay(conn, row) -> int:
    """How far behind its broadcast a recorded channel's chat is taken to
    run: what the review page has for the channel. That is kept under the
    name the channel's chat and moments have - Kick's spelling of it, where
    a recording has the watchlist's."""
    return _chat_delay(conn, get_chat_name(conn, row["broadcaster_user_id"]) or row["channel_slug"])


def _recording_chat_lines(
    conn, row, parts: list[stream_recording.Part], first: float, last: float, limit: int
) -> list[dict]:
    """The chat lines that go with the stretch of a recording's file from
    its second `first` to its second `last`, each with the second of the
    file it belongs to - `limit` of them at most, the earliest. A message is
    put against the picture its writer was watching, as on the review page
    (see chat_trace.py). The channel's chat is told by the channel's id: its
    name on the watchlist, which is the one a recording has, is not the one
    chat is stored under."""
    delay = timedelta(seconds=_recording_chat_delay(conn, row))
    messages = get_channel_chat_between(
        conn,
        row["broadcaster_user_id"],
        stream_recording.broadcast_time(parts, first) + delay,
        stream_recording.broadcast_time(parts, last) + delay,
        limit,
    )
    chatters = {message["sender_username"] for message in messages if message["sender_username"]}
    return chat_trace.chat_lines(
        messages,
        lambda arrived: stream_recording.file_second(parts, arrived - delay),
        get_chat_emotes(conn, row["broadcaster_user_id"]),
        get_chat_identities(conn, row["broadcaster_user_id"], chatters),
        badges=get_channel_badges(conn, row["broadcaster_user_id"]),
    )


def _recording_chat(conn, row, parts: list[stream_recording.Part], at: float) -> dict:
    """The chat that goes with a stretch of a recording's file, around its
    second `at`: the lines (see _recording_chat_lines) and the stretch they
    cover."""
    whole = stream_recording.length(parts)
    at = min(max(at, 0.0), whole)
    first = max(at - RECORDING_CHAT_BEFORE_SECONDS, 0.0)
    last = min(at + RECORDING_CHAT_AFTER_SECONDS, whole)
    lines = _recording_chat_lines(conn, row, parts, first, last, RECORDING_CHAT_LIMIT)
    if len(lines) == RECORDING_CHAT_LIMIT:
        last = max(float(lines[-1]["at"]), at)
    return {
        "url": f"/dashboard/recordings/{row['id']}/chat",
        "first": dashboard_view.number_words(first, 1),
        "last": dashboard_view.number_words(last, 1),
        "whole": last >= whole,
        "lines": lines,
    }


# Messages in each step of the trace over the whole of a recording, by
# recording, with what they were counted under: going through the chat of a
# stream of hours takes a second or two, and none of it changes once the
# recording is over. A stretch of one is counted each time it is asked for -
# that is a few minutes of chat.
_recording_counts: dict[int, tuple[tuple, tuple[list[int], list[int]]]] = {}


def _recording_strip(
    row,
    parts: list[stream_recording.Part],
    first: float,
    last: float,
    delay_seconds: int,
    laugh_names: tuple[str, ...],
    laugh_patterns: tuple[str, ...],
) -> dict:
    """The strip over the stretch of a recording's file from its second
    `first` to its second `last` (see chat_trace.stretch_trace): what chat
    did there, where the file goes from one part to the next, and where the
    channel's moments were. Chat is placed as beside the recording, and a
    message from a break in the stream is not counted - the file has no
    picture for it to belong to. Goes through all the chat of the stretch,
    so it is run in a thread of its own, with a connection of its own."""
    whole = (first, last) == (0.0, stream_recording.length(parts))
    step = chat_trace.stretch_step(last - first)
    delay = timedelta(seconds=delay_seconds)
    arrived_from = stream_recording.broadcast_time(parts, first) + delay
    arrived_to = stream_recording.broadcast_time(parts, last) + delay
    counted_under = (row["parts"], delay_seconds, laugh_names, laugh_patterns)
    kept = _recording_counts.get(row["id"]) if whole else None
    conn = get_connection()
    try:
        if kept is not None and kept[0] == counted_under:
            counts = kept[1]
        else:
            counts = chat_trace.stretch_counts(
                iter_channel_chat_between(conn, row["broadcaster_user_id"], arrived_from, arrived_to),
                lambda arrived: stream_recording.second_in_file(parts, arrived - delay),
                first,
                last,
                step,
                laugh_names,
                laugh_patterns,
            )
            if whole:
                _recording_counts[row["id"]] = (counted_under, counts)
        windows = get_channel_moment_windows(conn, row["broadcaster_user_id"], arrived_from, arrived_to)
    finally:
        conn.close()
    moments = [
        (
            stream_recording.file_second(parts, datetime.fromisoformat(window["window_start"]) - delay),
            stream_recording.file_second(parts, datetime.fromisoformat(window["window_end"]) - delay),
        )
        for window in windows
    ]
    return chat_trace.stretch_trace(
        first,
        last,
        step,
        *counts,
        breaks=stream_recording.breaks(parts),
        moments=[(began, ended) for began, ended in moments if ended > began],
    )


# As _trims, for the stretches cut out of recordings: by recording id.
_recording_trims: dict[int, dict] = {}

# What the Trim dialog shows of a recording, whose strip can't hold hours at
# a width a handle could be set on: a window of at least this much footage
# around the stretch, which to begin with is this long either side of where
# the recording was being watched.
RECORDING_TRIM_WINDOW_SECONDS = 300
RECORDING_TRIM_AROUND_SECONDS = 30
# The most chat lines the chat of a stretch of a recording is made of: a
# few hours of a busy chat. Each is laid out once (see chat_video.py), but
# all of them at once, on one page of a browser.
RECORDING_CHAT_VIDEO_LIMIT = 50_000


def _stream_url(file: Path) -> str | None:
    """The address of a file under STREAMS_DIR, or None if it is not there."""
    if not file.exists():
        return None
    # Made again, it is a different file under the same name.
    return f"/streams/{quote(file.relative_to(STREAMS_DIR).as_posix())}?v={int(file.stat().st_mtime)}"


def _recording_cuts(file: Path) -> list[tuple[Path, tuple[int, int]]]:
    """The stretches cut out of a recording's file that are kept next to
    it, the newest first, each with the seconds of the recording it holds
    (see clip_trim.recording_video_name). There is one at most, unless
    removing the one before did not work."""
    if not file.parent.is_dir():
        return []
    cuts = []
    for path in file.parent.iterdir():
        stretch = clip_trim.recording_stretch(file.name, path.name)
        if stretch is not None:
            cuts.append((path, stretch))
    return sorted(cuts, key=lambda cut: cut[0].stat().st_mtime, reverse=True)


def _recording_cut_files(file: Path) -> tuple[Path, ...]:
    """Every file that is a stretch cut out of a recording's file, and where
    the chat video of each is or would be."""
    videos = [video for video, _stretch in _recording_cuts(file)]
    return (
        *videos,
        *(video.with_name(chat_video.video_name(video.name)) for video in videos),
        *(_cut_record_path(video) for video in videos),
    )


def _recording_trim(row) -> dict:
    """Where the stretch cut out of a recording stands (see _trim_standing)."""
    file = _stream_file(row)
    known = _recording_trims.get(row["id"], {})
    cuts = _recording_cuts(file) if file is not None else []
    if not cuts:
        return _trim_standing(known, None, None)
    video, stretch = cuts[0]
    chat = video.with_name(chat_video.video_name(video.name))
    record = _cut_record(video)
    held = _held(record, 0.0)
    # Where it is known to the tenth of a second, the stretch is not also
    # named by the seconds in the file's name.
    return _trim_standing(
        known, _stream_url(video), _stream_url(chat), None if held else stretch, held, bool(record and record.burned)
    )


def _recording_has_chat(conn, row, parts: list[stream_recording.Part]) -> bool:
    """Whether any chat was stored for a recording."""
    delay = timedelta(seconds=_recording_chat_delay(conn, row))
    first, last = parts[0].started_at + delay, parts[-1].ended_at + delay
    return bool(get_channel_chat_between(conn, row["broadcaster_user_id"], first, last, 1))


def _recording_trim_dialog(conn, row, parts: list[stream_recording.Part], video_url: str) -> dict:
    """What the Trim dialog of a recording is told (see _trim.html)."""
    recording_id = row["id"]
    return {
        "id": f"recording-{recording_id}",
        "url": f"/recordings/{recording_id}/trim",
        "video_url": video_url,
        # Times in it are seconds of the file, which begins where it begins.
        "lead": "0",
        "last": dashboard_view.number_words(stream_recording.length(parts), 2),
        "chat": _recording_has_chat(conn, row, parts),
        "chat_rest_words": "Chat where it is beside the recording",
        "time_hint": "A time in the recording, written like 1:23:45 or 83:45.5.",
        "window": {
            "seconds": RECORDING_TRIM_WINDOW_SECONDS,
            "around": RECORDING_TRIM_AROUND_SECONDS,
            "strip_url": f"/dashboard/recordings/{recording_id}/trace",
            "chat_url": f"/dashboard/recordings/{recording_id}/chat",
            "chat_most": dashboard_view.duration_words(clip_trim.CHAT_VIDEO_MAX_SECONDS),
        },
        **_trim_dialog(),
    }


# -- the chat of a whole recording ---------------------------------------------
#
# Beside a recording's Download is Download chat: its chat as a video as long
# as the recording, to put next to the picture in an editor - on a colour,
# the one the Trim dialog starts out with unless another is picked - or
# see-through, to lay over it. It is made the first time it is asked for -
# chat is laid out once (see chat_video.py), so an hour of stream takes a few
# minutes - and kept next to the recording's file, which it is removed with.
# On a colour it is tens of megabytes an hour; see-through, every frame is
# whole and it is gigabytes (see clip_trim.CHAT_VIDEO_MAX_SECONDS), which the
# disk is checked for before it is begun.

# Where making it stands, by recording, while it is made or after it failed.
# Once it is there, the file says so.
_recording_chat_files: dict[int, dict] = {}

# What the chat video of a recording is taken to need of the disk, a second
# of the recording - a busy chat on a colour comes to about 20 kB, measured;
# see-through, three to five megabytes (see clip_trim.CHAT_VIDEO_MAX_SECONDS).
RECORDING_CHAT_FILE_BYTES_PER_SECOND = 100_000
RECORDING_CHAT_FILE_SEE_THROUGH_BYTES_PER_SECOND = 5_000_000


def _recording_chat_file_paths(file: Path) -> tuple[Path, Path, Path]:
    """Where the chat video of a recording's file is kept, where it is
    written while it is made - so that one cut short is never taken for
    it - and where the colour it was made on, if any, is noted."""
    chat = file.with_name(chat_video.video_name(file.name))
    return chat, chat.with_name(f"{chat.stem}.part{chat.suffix}"), chat.with_name(f"{chat.stem}.json")


def _recording_chat_file_background_of(record: Path) -> str | None:
    """The colour the chat video of a recording was made on, as noted
    beside it - None for one made see-through - and the Trim dialog's first
    colour for one made before that was noted, or whose note can't be
    read."""
    try:
        noted = json.loads(record.read_text(encoding="utf-8"))
        return clip_trim.chat_background(noted["background"])
    except (OSError, ValueError, LookupError, TypeError, clip_trim.TrimError):
        return clip_trim.DEFAULT_CHAT_BACKGROUND


def _recording_chat_file(conn, row, parts: list[stream_recording.Part], file: Path | None) -> dict:
    """What Download chat on the Recordings page is told of a recording
    (see _recording_chat_file.html)."""
    recording_id = row["id"]
    known = _recording_chat_files.get(recording_id, {})
    state = known.get("state", dashboard_view.CHAT_FILE_NONE)
    download_url = None
    background = None
    see_through = False
    if state != dashboard_view.CHAT_FILE_MAKING and file is not None:
        chat, _partial, record = _recording_chat_file_paths(file)
        download_url = _stream_url(chat)
        if download_url:
            state = dashboard_view.CHAT_FILE_READY
            background = _recording_chat_file_background_of(record)
            see_through = background is None
    return {
        "url": f"/recordings/{recording_id}/chat_video",
        "page_url": f"/dashboard/recordings/{recording_id}/chat_video",
        "state": state,
        "busy": state == dashboard_view.CHAT_FILE_MAKING,
        "download_url": download_url,
        # The colour the video there was made on - None while there is none,
        # or it was made see-through - and the one the page offers to begin
        # with.
        "background": background,
        "see_through": see_through,
        "colour": background or clip_trim.DEFAULT_CHAT_BACKGROUND,
        "chat": bool(parts) and _recording_has_chat(conn, row, parts),
        "words": dashboard_view.chat_file_words(state, known.get("done")),
    }


async def _recording_chat_file_background(
    recording_id: int,
    channel: str,
    lines: list[dict],
    duration: float,
    background: str | None,
    paths: tuple[Path, Path, Path],
) -> None:
    # Off the event loop, and as a tracked task, like the chat of a cut
    # (see _trim_chat_background): minutes for a long recording.
    what = f"stream recording {recording_id}"
    chat, partial, record = paths
    try:
        partial.unlink(missing_ok=True)
        progress = _making(_recording_chat_files, recording_id, dashboard_view.CHAT_FILE_MAKING)
        frames = await asyncio.to_thread(
            chat_video.render,
            chat_video.lines_from(lines, 0.0),
            duration,
            partial,
            background,
            progress,
        )
        partial.replace(chat)
        record.write_text(json.dumps({"background": background}), encoding="utf-8")
    except _GivenUp:
        partial.unlink(missing_ok=True)
        _recording_chat_files.pop(recording_id, None)
        logger.info("[%s] making the chat video of %s given up: shutting down", channel, what)
        return
    except Exception:
        logger.exception("[%s] making the chat video of the whole of %s failed", channel, what)
        partial.unlink(missing_ok=True)
        _recording_chat_files[recording_id] = {"state": dashboard_view.CHAT_FILE_FAILED}
        return
    _recording_chat_files.pop(recording_id, None)
    logger.info("[%s] chat video of the whole of %s saved: %s (%d frames)", channel, what, chat.name, frames)


# -- moments found in a recording after the fact ------------------------------
#
# The chat stored with a recording can be replayed through the detector once
# the stream is over (see recording_moments.py). The Recordings page lists
# what would have been a moment under the channel's settings as they are
# saved, plays the recording from any of them, and makes the ones asked for
# into moments, each with a file cut out of the recording's.

# Where that stands, by recording: its chat being replayed, what was found
# and when, clips being cut, or that it failed. A restart forgets what was
# found; looking again finds it again.
_recording_finds: dict[int, dict] = {}


class _GivenUp(Exception):
    """Work that was not seen through - a replay, chat being made for a
    cut: the service is on its way down."""


def _look_through(
    broadcaster_user_id: int, parts: list[stream_recording.Part], tuned: tuning.Tuning, standing: dict
) -> dict:
    """What replaying a recording's chat under `tuned` comes to: the moments
    found in its file, how many more the file has too little footage of,
    and how many messages were replayed. How far it has got is kept in
    `standing` as it goes, for the page to say. Runs in a thread of its own,
    so with a connection of its own - and gives up (_GivenUp) once the
    service is shutting down, which would otherwise wait minutes for it."""
    conn = get_connection()
    try:
        messages, keywords = replay.load_between(conn, broadcaster_user_id, *recording_moments.chat_span(parts))
    finally:
        conn.close()
    standing["of"] = len(messages)

    def progress(done: int) -> None:
        if _shutdown_requested:
            raise _GivenUp
        standing["done"] = done

    found, missing = recording_moments.find(replay.replay(messages, keywords, tuned, progress), parts, tuned)
    return {"found": found, "missing": missing, "messages": len(messages)}


async def _find_moments_background(
    recording_id: int, channel: str, broadcaster_user_id: int, parts: list[stream_recording.Part], tuned: tuning.Tuning
) -> None:
    # The replay of a long stream with a busy chat takes minutes (see
    # replay.PROGRESS_EVERY): off the event loop, and as a tracked task, so
    # that the page can come and go while it runs.
    global _replay_running
    standing = _recording_finds[recording_id]
    try:
        result = await asyncio.to_thread(_look_through, broadcaster_user_id, parts, tuned, standing)
    except _GivenUp:
        _recording_finds.pop(recording_id, None)
        logger.info("[%s] looking for moments in stream recording %d given up: shutting down", channel, recording_id)
        return
    except Exception:
        logger.exception("[%s] looking for moments in stream recording %d failed", channel, recording_id)
        _recording_finds[recording_id] = {"state": dashboard_view.FIND_FAILED}
        return
    finally:
        _replay_running = False
    # Each moment found is kept with where its clip lies, framed by the
    # settings the chat was replayed under: what is saved later changes
    # nothing of it until the recording is looked through again.
    _recording_finds[recording_id] = {
        "state": dashboard_view.FIND_FOUND,
        **result,
        "looked": datetime.now(timezone.utc),
    }
    logger.info(
        "[%s] stream recording %d: %d moment(s) found in %d messages, %d more without footage",
        channel, recording_id, len(result["found"]), result["messages"], result["missing"],
    )


def _moment_from_recording(
    recording_id: int, broadcaster_user_id: int, channel: str, file: Path, found: recording_moments.Found
) -> tuple[int, Path, ClipExtent]:
    """Makes a moment of one found in a recording, and returns its id, its
    file and where the clip lies in that. The file is cut out of the
    recording's, clip and context in one as for any moment, and the moment
    is stored as the service stores one it detected - with what the replay
    measured, at the time it would have fired.

    The file is cut first, so a cut that fails leaves no moment behind, and
    a moment whose file can then not be put in its place is taken back: it
    is all of a moment or none of it. Blocks for as long as the cut takes:
    run in a thread of its own, hence the connection of its own."""
    cut = CLIPS_DIR / channel / f".recording_{recording_id}_{found.key}.mp4"
    try:
        begins, duration = recorder.trim_clip(file, *found.footage, cut)
        before, length, after = recording_moments.extent(found, begins, duration)
        spike = found.spike
        conn = get_connection()
        try:
            moment_id = insert_moment(
                conn,
                broadcaster_user_id=broadcaster_user_id,
                channel_slug=channel,
                window_start=found.window_start.isoformat(),
                window_end=found.window_end.isoformat(),
                reason=",".join(spike.reasons),
                score=spike.score,
                message_count=spike.message_count,
                baseline_message_rate=spike.baseline_message_rate,
                current_message_rate=spike.current_message_rate,
                emote_count=spike.emote_count,
                keyword_hits=spike.keyword_hits,
                detected_at=found.fired_at.isoformat(),
            )
            if found.laughing is not None:
                update_moment_laughing(conn, moment_id, found.laughing)
                reaction = (found.window_end - found.window_start).total_seconds()
                chatters = spike.baseline_unique_senders
                update_moment_promise(conn, moment_id, chatters, promise.promise(found.laughing, reaction, chatters))
            clip = cut.with_name(f"moment_{moment_id}.mp4")
            try:
                cut.replace(clip)
                update_moment_clip_path(
                    conn,
                    moment_id,
                    clip.relative_to(CLIPS_DIR).as_posix(),
                    clip_start=found.clip_started_at.isoformat(),
                    clip_duration=length,
                    context_before=before,
                    context_after=after,
                )
            except Exception:
                delete_moment(conn, moment_id)
                clip.unlink(missing_ok=True)
                raise
        finally:
            conn.close()
    finally:
        cut.unlink(missing_ok=True)
    return moment_id, clip, (before, length, after)


async def _make_moments_background(
    recording_id: int, broadcaster_user_id: int, channel: str, file: Path, chosen: list[recording_moments.Found]
) -> None:
    # One cut after another, each off the event loop, and as a tracked task
    # so a shutdown waits for them. How far it has got is kept with what was
    # found, which is what the page asks about.
    standing = _recording_finds[recording_id]
    made: list[tuple[int, Path, ClipExtent]] = []
    for found in chosen:
        try:
            made.append(
                await asyncio.to_thread(
                    _moment_from_recording, recording_id, broadcaster_user_id, channel, file, found
                )
            )
        except Exception:
            logger.exception(
                "[%s] the moment at %s of stream recording %d could not be made",
                channel, dashboard_view.stream_time_words(found.clip[0]), recording_id,
            )
        else:
            moment_id, clip, (before, length, after) = made[-1]
            logger.info(
                "[%s] moment %d made from stream recording %d: %s (%.0f s, with %.0f s before it and %.0f s after)",
                channel, moment_id, recording_id, clip, length, before, after,
            )
        standing["done"] += 1
    standing.update(state=dashboard_view.FIND_FOUND, made=len(made), failed=len(chosen) - len(made))
    if made and _analysis_steps():
        _track_task(_analyse_in_turn(channel, made))


async def _analyse_in_turn(channel: str, clips: list[tuple[int, Path, ClipExtent]]) -> None:
    # A clip at a time: each analysis step keeps a processor busy, and a
    # recording can give dozens of clips at once.
    for moment_id, clip, extent in clips:
        await asyncio.gather(*(analyse(moment_id, channel, clip, extent) for analyse in _analysis_steps()))


def _recording_finding(conn, row, parts: list[stream_recording.Part], today: date) -> dict:
    """What the Recordings page shows of the moments looked for in a
    recording (see _recording_moments.html): where that stands, in words,
    and the moments found - where in the file each is, what set it off, and
    the moment it is, if it is one already. That last is looked up every
    time, so a moment the service made of it while the stream was on counts
    as much as one made from here."""
    recording_id = row["id"]
    known = _recording_finds.get(recording_id, {})
    state = known.get("state", dashboard_view.FIND_NONE)
    found: list[recording_moments.Found] = known.get("found", [])
    rows = []
    if found:
        delay = timedelta(seconds=_recording_chat_delay(conn, row))
        windows = get_channel_moment_windows(
            conn, row["broadcaster_user_id"], found[0].window_start, max(one.window_end for one in found)
        )
        for one in found:
            moment_id = recording_moments.moment_of(one, windows)
            rows.append(
                {
                    "key": one.key,
                    # Where its clip begins, which is where the recording is
                    # played from, and where its reaction shows on the trace:
                    # placed as the trace places a moment's.
                    "at": dashboard_view.number_words(one.clip[0], 1),
                    "time": dashboard_view.stream_time_words(one.clip[0]),
                    "began": dashboard_view.number_words(
                        stream_recording.file_second(parts, one.window_start - delay), 1
                    ),
                    "ended": dashboard_view.number_words(
                        stream_recording.file_second(parts, one.window_end - delay), 1
                    ),
                    "words": dashboard_view.found_words(
                        ",".join(one.spike.reasons), one.spike.score, one.clip_seconds
                    ),
                    "moment": (
                        {
                            "id": moment_id,
                            "href": dashboard_view.review_url(dashboard_view.SHOW_ALL, moment=moment_id),
                        }
                        if moment_id is not None
                        else None
                    ),
                }
            )
    new = sum(1 for item in rows if item["moment"] is None)
    looked = known.get("looked")
    return {
        "url": f"/recordings/{recording_id}/moments",
        "page_url": f"/dashboard/recordings/{recording_id}/moments",
        "trace_url": f"/dashboard/recordings/{recording_id}/trace",
        "state": state,
        "busy": state in dashboard_view.FIND_BUSY,
        "looked_before": state in (dashboard_view.FIND_FOUND, dashboard_view.FIND_FAILED),
        "words": dashboard_view.find_words(
            state,
            found=len(rows),
            already=len(rows) - new,
            missing=known.get("missing", 0),
            messages=known.get("messages", 0),
            looked=looked.astimezone() if looked else None,
            today=today,
            done=known.get("done", 0),
            of=known.get("of", 0),
            made=known.get("made", 0),
            failed=known.get("failed", 0),
        ),
        "rows": rows,
        "new": new,
    }


def _open_recording(conn, row, today: date, not_over: dict | None) -> dict:
    """Everything the Recordings page shows of the one that is open."""
    parts = stream_recording.decoded(row["parts"])
    file = _stream_file(row)
    if not_over is not None:
        standing = "running" if not_over["running"] else "saving"
    elif row["state"] == stream_recording.READY and parts and file is not None:
        standing = "playable" if file.exists() else "gone"
    else:
        standing = "failed"
    started = to_local_datetime(row["started_at"] or row["requested_at"])
    delay = _recording_chat_delay(conn, row)
    video_url = f"/streams/{quote(row['file_path'])}" if standing == "playable" else None
    return {
        "id": row["id"],
        "channel": row["channel_slug"],
        "standing": standing,
        "when": dashboard_view.recording_span_words(
            started, to_local_datetime(row["ended_at"]) if row["ended_at"] else None, today
        ),
        "length": dashboard_view.stream_time_words(row["duration"]),
        "words": not_over["words"] if not_over else None,
        "video_url": video_url,
        # What chat did over all of it is counted once the page is there
        # (see dashboard_recording_trace): the script fetches it from here.
        "trace_url": f"/dashboard/recordings/{row['id']}/trace" if video_url else None,
        "trim": _recording_trim_dialog(conn, row, parts, video_url) if video_url else None,
        # Where on this machine: what whoever wants the file itself needs.
        "file": str(file.resolve()) if file is not None else None,
        "folder": str(stream_recording.parts_folder(row["channel_slug"], row["id"]).resolve()),
        "summary": dashboard_view.recording_summary_words(
            row["size_bytes"],
            len(parts),
            stream_recording.missing_seconds(parts),
            row["ended_by"],
            recording_manager.STREAM_END_GRACE_SECONDS,
        ),
        "chat": _recording_chat(conn, row, parts, 0.0) if standing == "playable" else None,
        "chat_delay_words": dashboard_view.chat_delay_words(delay),
        "finding": _recording_finding(conn, row, parts, today) if video_url else None,
        "chat_file": _recording_chat_file(conn, row, parts, file) if video_url else None,
    }


@app.get("/dashboard/recordings", response_class=HTMLResponse)
async def dashboard_recordings(request: Request, recording: int | None = None, offset: int | None = None):
    """The Recordings page: the streams that were kept whole, the newest
    first and a page of them at a time from `offset` on, and the one that is
    open - its video, with the chat that went with it replayed beside it.
    `recording` is the one to open; left out, it is the first of the page.
    With no `offset`, the page is the one that lists the recording to open."""
    today = _today()
    conn = get_connection()
    try:
        opened = get_stream_recording(conn, recording) if recording is not None else None
        total = count_stream_recordings(conn)
        if offset is None:
            offset = get_stream_recording_offset(conn, opened["id"]) if opened is not None else 0
        offset = dashboard_view.page_offset(offset, RECORDINGS_PAGE_SIZE, total)
        rows = get_stream_recordings(conn, limit=RECORDINGS_PAGE_SIZE, offset=offset)
        not_over = _stream_recordings_not_over()
        if opened is None and rows:
            opened = rows[0]
        context = _page_context(conn, "recordings")
        context.update(
            {
                "recordings": [
                    {
                        "id": row["id"],
                        "channel": row["channel_slug"],
                        "when": dashboard_view.since_words(
                            to_local_datetime(row["started_at"] or row["requested_at"]), today
                        ),
                        "length": dashboard_view.stream_time_words(row["duration"]),
                        "words": dashboard_view.recording_row_words(row["state"], not_over.get(row["id"])),
                        "running": row["id"] in not_over,
                        "href": dashboard_view.recordings_url(row["id"], offset=offset),
                        "current": opened is not None and row["id"] == opened["id"],
                    }
                    for row in rows
                ],
                "recording": (
                    _open_recording(conn, opened, today, not_over.get(opened["id"])) if opened is not None else None
                ),
                "paging": dashboard_view.pages(
                    offset, RECORDINGS_PAGE_SIZE, total, lambda other: dashboard_view.recordings_url(offset=other)
                ),
                "mark": _recordings_mark(not_over, total),
                # Whether a recording may begin without anyone on a page
                # having started it - which the page then has to ask about.
                "awaited": any(row["always_record"] for row in context["streamers"]),
                "free_words": dashboard_view.free_room_words(stream_recording.free_bytes()),
            }
        )
    finally:
        conn.close()

    return templates.TemplateResponse(request, "recordings.html", context)


@app.get("/dashboard/recordings/{recording_id}/chat", response_class=HTMLResponse)
async def dashboard_recording_chat(request: Request, recording_id: int, at: float = 0.0):
    """The chat that goes with a stretch of a recording, around second `at`
    of its file - what the Recordings page fetches as its video plays on or
    is moved in."""
    conn = get_connection()
    try:
        row = get_stream_recording(conn, recording_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown recording {recording_id}")
        parts = stream_recording.decoded(row["parts"])
        if not parts:
            raise HTTPException(status_code=409, detail="the recording has no footage to put chat against yet")
        context = {
            "chat": _recording_chat(conn, row, parts, at if math.isfinite(at) else 0.0),
            "asset_version": _asset_version(),
        }
    finally:
        conn.close()
    return templates.TemplateResponse(request, "_recording_chat.html", context)


@app.get("/dashboard/recordings/{recording_id}/trace", response_class=HTMLResponse)
async def dashboard_recording_trace(
    request: Request, recording_id: int, first: float = 0.0, last: float | None = None
):
    """What chat did over a recording, as the strip the Recordings page has
    under its video - or, with `first` and `last`, over the stretch of the
    file between those two seconds, which is what the Trim dialog draws its
    own strip from. The page fetches it once it is there: going through the
    chat of a stream of hours takes a moment."""
    conn = get_connection()
    try:
        row = get_stream_recording(conn, recording_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown recording {recording_id}")
        parts = stream_recording.decoded(row["parts"])
        if not parts:
            raise HTTPException(status_code=409, detail="the recording has no footage to put chat against yet")
        whole = stream_recording.length(parts)
        first = min(max(first, 0.0), whole) if math.isfinite(first) else 0.0
        last = min(max(last, 0.0), whole) if last is not None and math.isfinite(last) else whole
        if last - first < clip_trim.MIN_SECONDS:
            # Nothing to draw a stretch like that on: all of it, then.
            first, last = 0.0, whole
        # What tells a laughing message is looked up here, where what is
        # kept of the channel's settings may be touched.
        tuned = _tuning(conn, row["broadcaster_user_id"])
        laugh_patterns = tuple(tuned.detector.added_laugh_emote_patterns)
        laugh_names = tuple(
            detector.laugh_emote_names(_channel_keywords(conn, row["broadcaster_user_id"]), laugh_patterns)
        )
        delay = _recording_chat_delay(conn, row)
    finally:
        conn.close()
    strip = await asyncio.to_thread(_recording_strip, row, parts, first, last, delay, laugh_names, laugh_patterns)
    return templates.TemplateResponse(
        request, "_recording_trace.html", {"strip": strip, "asset_version": _asset_version()}
    )


# -- the Analyze page: a channel's stored chat in figures (see chat_stats.py) --

# How many of a period's newest messages its figures are worked out from. A
# pass over them takes about a second for every forty thousand, next to a
# service that has chat to keep up with - which is also why it runs on a
# thread of its own.
ANALYZE_MESSAGE_LIMIT = 100_000


def _now() -> datetime:
    return datetime.now().astimezone()


@dataclass(frozen=True)
class _ChatWords:
    """What a channel's chat is read by: its own 7TV emote names, in small
    letters, and what a laughing message is told by there. Looked up once
    for a request, where the service keeps them - the thread that counts
    the chat is given them and stays away from the service's own state."""

    emote_names: tuple[str, ...]
    laugh_names: tuple[str, ...]
    laugh_patterns: tuple[str, ...]


@dataclass(frozen=True)
class _Asked:
    """What a request for the Analyze page asked for, beyond the channel."""

    preset: str | None
    start: datetime | None
    end: datetime | None
    view: str
    chatter: str
    text: str
    order: str
    offset: int
    top: int
    around: str


def _chat_channels(conn, streamers) -> list[dict]:
    """The channels that have chat stored, in the order of their names:
    each one's id, the name the page knows it by - the watchlist's, or for a
    channel that is no longer on it the one its chat came under - and when
    its oldest and newest messages arrived."""
    watched = {row["broadcaster_user_id"]: row["slug"] for row in streamers}
    channels = []
    for owner in get_chat_channel_ids(conn):
        first, last = get_chat_span(conn, owner)
        channels.append(
            {"id": owner, "name": watched.get(owner) or get_chat_name(conn, owner), "first": first, "last": last}
        )
    return sorted(channels, key=lambda channel: channel["name"].lower())


def _named(conn, owner: int, *tables: list[dict]) -> None:
    """Gives every row of the tables that names a chatter the name as the
    page draws it: in their colour, behind their badges."""
    names = {row["name"] for rows in tables for row in rows}
    identities = get_chat_identities(conn, owner, names)
    badges = get_channel_badges(conn, owner)
    for rows in tables:
        for row in rows:
            row["who"] = chat_stats.chatter_name(row["name"], identities, badges)


def _analyze_lines(conn, owner: int, rows, emotes, today: date, url, asked: str = "") -> list[dict]:
    """Stored messages as the page lists them: a line of chat each, with
    when it arrived, where its writer's other messages are and where the
    chat around it is. The one whose surroundings were asked for (`asked`,
    its id) is marked."""
    chatters = {row["sender_username"] for row in rows if row["sender_username"]}
    lines = chat_trace.chat_lines(
        rows,
        lambda arrived: 0.0,
        emotes,
        get_chat_identities(conn, owner, chatters),
        badges=get_channel_badges(conn, owner),
    )
    for line, row in zip(lines, rows, strict=True):
        line["when"] = chat_stats.second_words(datetime.fromisoformat(row["received_at"]), today)
        line["around_href"] = url(around=row["message_id"])
        line["chatter_href"] = url(chatter=row["sender_username"]) if row["sender_username"] else None
        line["asked"] = row["message_id"] == asked
    return lines


def _period_before(
    period: chat_stats.Period, preset: str | None, sessions: list
) -> tuple[chat_stats.Period, str] | None:
    """The period a period is set against, and what it is called: the
    session before for a session, the same stretch of time before for any
    other - none for all of the stored chat."""
    if preset == chat_stats.PRESET_ALL:
        return None
    if preset in chat_stats.PRESETS:
        return chat_stats.Period(period.start - (period.end - period.start), period.start), (
            f"the {chat_stats.PRESETS[preset][0]} before"
        )
    held = [chat_stats.session_period(session) for session in sessions]
    if period in held:
        place = held.index(period)
        # Sessions come newest first.
        return (held[place + 1], "the session before") if place + 1 < len(held) else None
    return chat_stats.Period(period.start - (period.end - period.start), period.start), "the same stretch before"


def _analyze_overview(
    conn,
    owner: int,
    period: chat_stats.Period,
    words: _ChatWords,
    today: date,
    url,
    top: int,
    before: tuple[chat_stats.Period, str] | None = None,
):
    """The overview of a period of a channel's chat: its figures, set
    against the period `before` where there is one, the chart of its
    messages, and the tables. None for a period without chat."""
    total = count_channel_chat(conn, owner, period.start, period.end)
    if not total:
        return None
    against = None
    if before is not None:
        (earlier, before_words) = before
        earlier_total = count_channel_chat(conn, owner, earlier.start, earlier.end)
        if earlier_total:
            against = chat_stats.Before(
                before_words, earlier_total, count_channel_chatters(conn, owner, earlier.start, earlier.end)
            )
    emotes = get_chat_emotes(conn, owner)
    kept = chat_stats.collect(
        iter_channel_chat(conn, owner, period.start, period.end, limit=ANALYZE_MESSAGE_LIMIT),
        chat_stats.columns_for(period),
        emotes=emotes,
        laugh_names=words.laugh_names,
        laugh_patterns=words.laugh_patterns,
    )
    whole = kept.messages == total
    moments = [
        datetime.fromisoformat(detected)
        for detected in get_moment_times(conn, owner, period.start, period.end, not_for=dashboard_view.IMPORT_REASON)
    ]

    def column(columns: chat_stats.Columns, number: int) -> str:
        """A column leads to the stretch it stands for: looked at more
        closely, or read once it is a single minute."""
        stretch = chat_stats.Period(columns.start(number), columns.start(number + 1))
        if columns.seconds == chat_stats.COLUMN_SECONDS[0]:
            return url(stretch, view=chat_stats.VIEW_MESSAGES, order=chat_stats.ORDER_OLDEST)
        return url(stretch)

    busiest = []
    for minute, count in chat_stats.busiest_minutes(kept):
        stretch = chat_stats.Period(minute, minute + timedelta(minutes=1))
        said = search_channel_chat(conn, owner, stretch.start, stretch.end, limit=QUEUE_CHAT_LIMIT)
        busiest.append(
            {
                "when": chat_stats.minute_words(minute, today),
                "href": url(stretch, view=chat_stats.VIEW_MESSAGES, order=chat_stats.ORDER_OLDEST),
                "messages": chat_stats.whole_words(count),
                "said": chat_trace.reaction_words(said, words.emote_names) or "",
            }
        )

    chatters = chat_stats.top_chatters(kept, top, lambda name: url(chatter=name))
    mentioned = chat_stats.mentioned_most(kept, chat_stats.SIDE_ROWS, lambda name: url(chatter=name))
    _named(conn, owner, chatters, mentioned)
    longer = max(len(kept.by_chatter), len(kept.emote_uses)) > chat_stats.TOP_ROWS
    return {
        "figures": chat_stats.overview_figures(
            kept,
            today,
            # Told from everything the period holds, which the figures
            # beside it are not when only its newest messages were counted.
            returning=count_returning_chatters(conn, owner, period.start, period.end) if whole else None,
            moments=len(moments),
            moments_href=dashboard_view.review_url(dashboard_view.SHOW_ALL, get_chat_name(conn, owner)),
            # Set against counts of all the period before, which only all
            # of this one's can be.
            before=against if whole else None,
        ),
        "activity": chat_stats.activity_chart(
            kept, today, one_day=chat_stats.one_day(period), moments=moments, link=column
        ),
        "hours": chat_stats.hours_chart(kept) if len(kept.days) > 1 else None,
        "busiest": busiest,
        "chatters": chatters,
        "emotes": chat_stats.top_emotes(kept, top),
        "said": chat_stats.said_most(kept, chat_stats.SIDE_ROWS, emotes),
        "mentioned": mentioned,
        "groups": chat_stats.badge_groups(kept, get_chat_identities(conn, owner, kept.by_chatter)),
        "words": chat_stats.top_words(kept, chat_stats.SIDE_ROWS),
        "rows": top,
        "more_href": url(top=chat_stats.TOP_ROWS_MORE) if longer and top == chat_stats.TOP_ROWS else None,
        "fewer_href": url(top=chat_stats.TOP_ROWS) if top != chat_stats.TOP_ROWS else None,
        "counted_words": (
            None
            if whole
            else f"Only the newest {chat_stats.whole_words(kept.messages)} "
            f"of this period's {chat_stats.counted_words(total, 'message')} were counted."
        ),
    }


def _analyze_chatter(
    conn,
    owner: int,
    period: chat_stats.Period,
    words: _ChatWords,
    today: date,
    url,
    name: str,
    counts: list[tuple[str, int]],
    emotes,
) -> dict:
    """What the page says of one chatter in a period they wrote in."""
    in_period = {"limit": ANALYZE_MESSAGE_LIMIT}
    kept = chat_stats.collect(
        iter_channel_chat(conn, owner, period.start, period.end, sender=name, **in_period),
        chat_stats.columns_for(period),
        emotes=emotes,
        laugh_names=words.laugh_names,
        laugh_patterns=words.laugh_patterns,
    )
    addressing = iter_channel_chat(conn, owner, period.start, period.end, text=f"@{name}", **in_period)
    first_seen = get_first_message_time(conn, owner, name)

    def column(columns: chat_stats.Columns, number: int) -> str:
        return url(chat_stats.Period(columns.start(number), columns.start(number + 1)), chatter=name)

    talks_to = chat_stats.mentioned_most(kept, chat_stats.CHATTER_ROWS, lambda other: url(chatter=other))
    card = [{"name": name}]
    _named(conn, owner, card, talks_to)
    return {
        "who": card[0]["who"],
        "figures": chat_stats.chatter_figures(
            kept,
            today,
            everyone=sum(count for _name, count in counts),
            rank=chat_stats.rank_of(counts, name),
            chatters=len(counts),
            first_seen=datetime.fromisoformat(first_seen) if first_seen else None,
            mentioned=chat_stats.mentions_of(addressing, name),
        ),
        "activity": chat_stats.activity_chart(kept, today, one_day=chat_stats.one_day(period), link=column),
        "emotes": chat_stats.chatter_emotes(kept),
        "said": chat_stats.said_most(kept, chat_stats.CHATTER_ROWS, emotes),
        "talks_to": talks_to,
    }


def _analyze_messages(conn, owner: int, period: chat_stats.Period, words: _ChatWords, today: date, url, asked: _Asked):
    """A period's messages, a page of them: all, or what a search for a
    chatter, for a text or for both finds - with what there is to say of
    the chatter. A name nobody in the period has gets the names that have
    it in them instead."""
    emotes = get_chat_emotes(conn, owner)
    counts = get_chatter_counts(conn, owner, period.start, period.end)
    text = asked.text.strip()
    name, alike = chat_stats.find_chatter(counts, asked.chatter) if asked.chatter.strip() else (None, [])
    if asked.chatter.strip() and name is None:
        offered = [
            {
                "name": other,
                "href": url(chatter=other, text=text),
                "messages": chat_stats.counted_words(count, "message"),
            }
            for other, count in alike
        ]
        _named(conn, owner, offered)
        return {"nobody": asked.chatter.strip(), "alike": offered}

    found = {"sender": name, "text": text or None}
    total = count_channel_chat(conn, owner, period.start, period.end, **found)
    size = chat_stats.MESSAGES_PAGE_SIZE
    # As in the review queue, a page past the end is the last one.
    offset = dashboard_view.page_offset(asked.offset, size, total)
    oldest_first = asked.order == chat_stats.ORDER_OLDEST
    rows = search_channel_chat(
        conn, owner, period.start, period.end, newest_first=not oldest_first, limit=size, offset=offset, **found
    )

    def page(**changes) -> str:
        shown = {"view": chat_stats.VIEW_MESSAGES, "chatter": name, "text": text, "order": asked.order}
        return url(**{**shown, **changes})

    return {
        "nobody": None,
        "chatter": _analyze_chatter(conn, owner, period, words, today, url, name, counts, emotes) if name else None,
        "found_words": chat_stats.found_words(total, name, text),
        "lines": _analyze_lines(conn, owner, rows, emotes, today, url),
        "orders": [
            {"label": "Newest first", "href": page(order=chat_stats.ORDER_NEWEST), "current": not oldest_first},
            {"label": "Oldest first", "href": page(order=chat_stats.ORDER_OLDEST), "current": oldest_first},
        ],
        # Another page opens at its messages, not at what is said of the
        # chatter above them.
        "paging": dashboard_view.pages(
            offset, size, total, lambda other: f"{page(offset=other)}#{chat_stats.MESSAGES_ANCHOR}"
        ),
    }


def _analyze_around(conn, owner: int, today: date, url, message_id: str) -> dict:
    """The chat around one message, in the order it was written - what its
    writer was answering, and what was answered. A message the channel does
    not have leaves nothing to show."""
    reach = chat_stats.CONTEXT_MESSAGES
    rows = get_chat_around(conn, owner, message_id, before=reach, after=reach)
    if rows is None:
        return {"lines": [], "when": None, "earlier_href": None, "later_href": None}
    place = next(index for index, row in enumerate(rows) if row["message_id"] == message_id)
    return {
        "lines": _analyze_lines(conn, owner, rows, get_chat_emotes(conn, owner), today, url, asked=message_id),
        "when": chat_stats.second_words(datetime.fromisoformat(rows[place]["received_at"]), today),
        # Offered where there may be more that way: as many lines as were
        # asked for came back.
        "earlier_href": url(around=rows[0]["message_id"]) if place == reach else None,
        "later_href": url(around=rows[-1]["message_id"]) if len(rows) - place - 1 == reach else None,
    }


def _analyze_audience(conn, channel: dict, channels: list[dict], period: chat_stats.Period, url, channel_url) -> dict:
    """The audience a channel shares with the others of its platform in a
    period (see chat_stats.Audience): figures, the channels it shares most
    with, its chatters who wrote in the most other chats, and the map of
    what every two of those channels share. `channels` are all that have
    chat stored, each with the accounts it ignores; `channel_url` leads to
    another channel's shared audience in the same period. None where the
    channel had no chatter in the period."""
    platform = platforms.platform_of(channel["name"])
    audiences = []
    for item in channels:
        if platforms.platform_of(item["name"]) != platform:
            continue
        counts = get_chatter_counts(conn, item["id"], period.start, period.end)
        found = chat_stats.audience(item["name"], counts, item["ignored"])
        if found.chatters:
            audiences.append(found)
    own = next((found for found in audiences if found.channel == channel["name"]), None)
    if own is None:
        return None
    others = [found for found in audiences if found is not own]

    def chatter_url(name: str) -> str:
        return url(chatter=name)

    shared = chat_stats.shared_channels(own, others, channel_link=channel_url, chatter_link=chatter_url)
    elsewhere = chat_stats.chatters_elsewhere(own, others, chat_stats.TOP_ROWS, chatter_link=chatter_url)
    _named(conn, channel["id"], elsewhere, *(row["names"] for row in shared))
    return {
        "platform": platforms.TITLES.get(platform, platform),
        "figures": chat_stats.audience_figures(own, others),
        "others": len(others),
        "channels": shared,
        "elsewhere": elsewhere,
        "map": chat_stats.audience_map(audiences, own.channel, channel_url) if others else None,
    }


def _analysis(
    channel: dict, channels: list[dict], words: _ChatWords, asked: _Asked, now: datetime, today: date
) -> dict:
    """Everything the Analyze page shows of a channel's chat: the periods
    on offer, the one that is open, and of that its overview, its messages
    or the audience it shares with the other channels (`channels`, all that
    have chat stored). Runs in a thread of its own - a pass over a long
    period takes seconds - so with a connection of its own."""
    owner, name = channel["id"], channel["name"]
    stored = chat_stats.whole_minutes(
        datetime.fromisoformat(channel["first"]), datetime.fromisoformat(channel["last"])
    )
    conn = get_connection()
    try:
        sessions = get_chat_sessions(
            conn,
            owner,
            gap_seconds=chat_stats.SESSION_GAP_SECONDS,
            min_messages=chat_stats.SESSION_MIN_MESSAGES,
            min_seconds=chat_stats.SESSION_MIN_SECONDS,
            limit=chat_stats.SESSIONS_LISTED,
            newest=chat_stats.SESSION_MESSAGE_LIMIT,
        )
        period, preset = chat_stats.chosen_period(
            asked.preset,
            asked.start,
            asked.end,
            now=now,
            stored=stored,
            newest_session=chat_stats.session_period(sessions[0]) if sessions else None,
        )

        # Messages are what is shown as soon as anything about them is asked.
        searching = asked.chatter.strip() or asked.text.strip()
        reading = bool(asked.around or searching or asked.view == chat_stats.VIEW_MESSAGES)
        # The shared audience is looked at over one period after another, so
        # another period, or another channel, keeps showing it.
        sharing = not reading and asked.view == chat_stats.VIEW_AUDIENCE
        lens = chat_stats.VIEW_AUDIENCE if sharing else chat_stats.VIEW_OVERVIEW

        def url(other: chat_stats.Period | None = None, **shown) -> str:
            """The page for this channel and what it is to show: of the
            period that is open, or of another."""
            if other is not None:
                shown.setdefault("view", lens)
                return chat_stats.analyze_url(name, period=other, **shown)
            shown.setdefault("top", asked.top)
            return chat_stats.analyze_url(name, preset=preset, period=period, **shown)

        def channel_url(other: str) -> str:
            return chat_stats.analyze_url(other, preset=preset, period=period, view=chat_stats.VIEW_AUDIENCE)
        page = {
            "channel": name,
            "period_words": chat_stats.period_words(period, today),
            "start": chat_stats.local_text(period.start),
            "end": chat_stats.local_text(period.end),
            # What a form on the page sends along to stay in the period.
            "kept": (
                [("period", preset)]
                if preset
                else [("from", chat_stats.local_text(period.start)), ("to", chat_stats.local_text(period.end))]
            ),
            "presets": [
                {
                    "label": label,
                    "href": chat_stats.analyze_url(name, preset=key, view=lens),
                    "current": key == preset,
                }
                for key, label in chat_stats.preset_labels()
            ],
            "sessions": chat_stats.session_rows(sessions, today, period, url),
            "stored_words": chat_stats.stored_words(stored, today),
            "views": [
                {"label": "Overview", "href": url(), "current": not reading and not sharing},
                {"label": "Messages", "href": url(view=chat_stats.VIEW_MESSAGES), "current": reading},
                {"label": "Shared audience", "href": url(view=chat_stats.VIEW_AUDIENCE), "current": sharing},
            ],
            # The view another channel or period is opened in, where it is not
            # the overview.
            "lens": lens if sharing else None,
            "chatter": asked.chatter.strip(),
            "text": asked.text.strip(),
            "all_href": chat_stats.analyze_url(name, preset=chat_stats.PRESET_ALL),
            "overview": None,
            "messages": None,
            "around": None,
            "audience": None,
        }
        if asked.around:
            page["around"] = _analyze_around(conn, owner, today, url, asked.around)
        elif reading:
            page["messages"] = _analyze_messages(conn, owner, period, words, today, url, asked)
        elif sharing:
            page["audience"] = _analyze_audience(conn, channel, channels, period, url, channel_url)
        else:
            page["overview"] = _analyze_overview(
                conn, owner, period, words, today, url, asked.top, _period_before(period, preset, sessions)
            )
        return page
    finally:
        conn.close()


@app.get("/dashboard/analyze", response_class=HTMLResponse)
async def dashboard_analyze(
    request: Request,
    channel: str | None = None,
    period: str | None = None,
    start: str | None = Query(None, alias="from"),
    end: str | None = Query(None, alias="to"),
    view: str = chat_stats.VIEW_OVERVIEW,
    chatter: str = "",
    q: str = "",
    order: str = chat_stats.ORDER_NEWEST,
    offset: int = 0,
    top: int = chat_stats.TOP_ROWS,
    around: str = "",
):
    """The Analyze page: a channel's stored chat in figures.

    `channel` is whose - left out, the one whose chat is the newest. The
    period is a preset by its name (`period`: day, week, month, all) or any
    other by its two ends (`from` and `to`, local time); left out, it is
    the channel's newest session. Of that period the page shows the
    overview, or - with `view=messages`, a `chatter` or a text to look for
    (`q`) - its messages, a page at a time from `offset` on, in `order`,
    or - with `view=audience` - the audience it shares with other channels.
    `around` is a message to show the chat around instead, and `top` how
    long the overview's tables are.
    """
    conn = get_connection()
    try:
        context = _page_context(conn, "analyze")
        channels = _chat_channels(conn, context["streamers"])
        chosen = next((item for item in channels if item["name"].lower() == (channel or "").lower()), None)
        if channel and chosen is None:
            raise HTTPException(status_code=404, detail=f"no chat is stored for a channel called {channel!r}")
        if chosen is None and channels:
            chosen = max(channels, key=lambda item: item["last"])
        words = None
        if chosen is not None:
            keywords = _channel_keywords(conn, chosen["id"])
            patterns = tuple(_tuning(conn, chosen["id"]).detector.added_laugh_emote_patterns)
            words = _ChatWords(tuple(keywords), tuple(detector.laugh_emote_names(keywords, patterns)), patterns)
        for item in channels:
            item["ignored"] = _tuning(conn, item["id"]).detector.ignored_senders
    finally:
        conn.close()

    context["channels"] = [item["name"] for item in channels]
    context["analysis"] = None
    if chosen is not None:
        asked = _Asked(
            preset=period,
            start=chat_stats.parse_local(start),
            end=chat_stats.parse_local(end),
            view=view,
            chatter=chatter,
            text=q,
            order=chat_stats.ORDER_OLDEST if order == chat_stats.ORDER_OLDEST else chat_stats.ORDER_NEWEST,
            offset=offset,
            top=top if top in (chat_stats.TOP_ROWS, chat_stats.TOP_ROWS_MORE) else chat_stats.TOP_ROWS,
            around=around,
        )
        context["analysis"] = await asyncio.to_thread(_analysis, chosen, channels, words, asked, _now(), _today())
    return templates.TemplateResponse(request, "analyze.html", context)


def _moment_status(conn) -> dict[str, int]:
    return {"moments": count_moments(conn), "clips": count_moments_with_clip(conn)}


@app.get("/moments/status")
async def moments_status():
    """Totals the dashboard polls to tell whether anything new has arrived
    since it was loaded, without reloading the page."""
    conn = get_connection()
    try:
        return _moment_status(conn)
    finally:
        conn.close()


@app.post("/moments/{moment_id}/rating")
async def set_moment_rating(moment_id: int, value: int = 0):
    if not 0 <= value <= 5:
        raise HTTPException(status_code=400, detail="value must be 1-5, or 0 to clear")

    conn = get_connection()
    try:
        update_moment_rating(conn, moment_id, value or None)
    finally:
        conn.close()
    return {"moment_id": moment_id, "rating": value or None}


@app.post("/moments/{moment_id}/watched")
async def set_moment_watched(moment_id: int):
    """Notes that a moment has been watched, which shades its row in the
    review queue. Asking again changes nothing."""
    conn = get_connection()
    try:
        if not mark_moment_watched(conn, moment_id, datetime.now(timezone.utc).isoformat()):
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
    finally:
        conn.close()
    return {"moment_id": moment_id, "watched": True}


def _moment_files(row) -> list[Path]:
    """Every file a moment has, or may have, next to its clip: the clip,
    what was cut out of it with Trim and the chat video that went with
    that, what was kept of the cut, and the context clips of a moment from
    before a moment had one file. Only within the clips folder, whatever
    the row says."""
    if not row["clip_path"]:
        return []
    clip = CLIPS_DIR / row["clip_path"]
    if not clip.resolve().is_relative_to(CLIPS_DIR.resolve()):
        return []
    video, chat = (CLIPS_DIR / path for path in _trim_paths(row["clip_path"]))
    context = [clip.with_name(name) for name in recorder.context_clip_names(clip.name).values()]
    return [clip, video, chat, _cut_record_path(video), *context, *_reel_files(row["id"])]


def _moment_busy(moment_id: int) -> str | None:
    """Why a moment can't be removed right now - something is being made of
    its file - or None if it can be."""
    if _trims.get(moment_id, {}).get("state") in dashboard_view.TRIM_BUSY:
        return "A stretch of this moment is being cut out. Try again once that is done."
    if _transcripts.get(moment_id, {}).get("state") == dashboard_view.TRANSCRIPT_MAKING:
        return "This moment is being transcribed. Try again once that is done."
    if _footage_busy(moment_id):
        return FOOTAGE_BUSY_WORDS
    if _vod_clip_busy(moment_id):
        return VOD_CLIP_BUSY_WORDS
    if _moment_reel(moment_id) in _reels_sending:
        return "This moment's clip is being sent to GitHub for a reel. Try again once that is done."
    if any(reel_of.compilation for reel_of in _reels_sending):
        conn = get_connection()
        try:
            compilations = set(db.compilations_with_moment(conn, moment_id))
        finally:
            conn.close()
        if any(reel_of.compilation and reel_of.id in compilations for reel_of in _reels_sending):
            return "This moment's clip is being sent to GitHub for a compilation's reel. Try again once that is done."
    return None


def _remove_moment(conn, row) -> None:
    """Removes a moment for good: its files, then its row. Raises OSError,
    with the row left where it is, if a file can't be removed - on Windows,
    one that something still has open."""
    for file in _moment_files(row):
        file.unlink(missing_ok=True)
    delete_moment(conn, row["id"])
    delete_reel(conn, row["id"])
    db.drop_moment_from_compilations(conn, row["id"])
    _trims.pop(row["id"], None)
    _transcripts.pop(row["id"], None)
    _cuts_heard.discard(row["id"])
    _footage.pop(row["id"], None)
    _vod_clips.pop(row["id"], None)


@app.post("/moments/{moment_id}/delete")
async def remove_moment(moment_id: int):
    """Removes a moment for good - its clip, whatever was cut out of it,
    and its row. A moment whose clip is still being cut can be removed too:
    the clip is thrown away once it is there (see _create_clip_background)."""
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        if (busy := _moment_busy(moment_id)) is not None:
            raise HTTPException(status_code=409, detail=busy)
        try:
            _remove_moment(conn, row)
        except OSError:
            logger.warning("moment %d could not be removed", moment_id, exc_info=True)
            raise HTTPException(
                status_code=409, detail="The clip could not be removed. Something may still have its file open."
            ) from None
    finally:
        conn.close()
    logger.info("[%s] moment %d deleted", row["channel_slug"], moment_id)
    return {"deleted": moment_id}


@app.post("/moments/{moment_id}/clip/delete")
async def remove_moment_clip(moment_id: int):
    """Removes a moment's file from the disk - the clip with the footage
    around it, whatever was cut out of it and its chat video - and keeps the
    moment itself (see db.clear_moment_clip). Its reel, if it has one, is
    kept too. A moment of a channel tracked for moments can then have its
    clip cut from the VOD again; any other's clip is gone for good."""
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        if not row["clip_path"]:
            raise HTTPException(status_code=409, detail="The moment has no clip on the disk.")
        if (busy := _moment_busy(moment_id)) is not None:
            raise HTTPException(status_code=409, detail=busy)
        try:
            _drop_moment_clip(conn, row)
        except OSError:
            logger.warning("the clip of moment %d could not be removed", moment_id, exc_info=True)
            raise HTTPException(
                status_code=409, detail="The clip could not be removed. Something may still have its file open."
            ) from None
    finally:
        conn.close()
    logger.info("[%s] clip of moment %d deleted, the moment kept", row["channel_slug"], moment_id)
    return {"moment_id": moment_id, "clip_deleted": True}


def _drop_moment_clip(conn, row) -> int:
    """Removes a moment's files but those of its reel, forgets them (see
    db.clear_moment_clip) and returns how many bytes that freed. Raises
    OSError, with the row left as it is, if a file can't be removed - on
    Windows, one that something still has open."""
    moment_id = row["id"]
    reel_files = set(_reel_files(moment_id))
    freed = 0
    for file in _moment_files(row):
        if file in reel_files:
            continue
        try:
            size = file.stat().st_size
        except FileNotFoundError:
            continue
        file.unlink(missing_ok=True)
        freed += size
    db.clear_moment_clip(conn, moment_id)
    _trims.pop(moment_id, None)
    _transcripts.pop(moment_id, None)
    _cuts_heard.discard(moment_id)
    _footage.pop(moment_id, None)
    _vod_clips.pop(moment_id, None)
    return freed


# "Delete old clips" on the Health page removes the files of the moments
# detected at least this long ago that are rated under KEEP_CLIP_RATING or
# not at all; the moments themselves stay.
OLD_CLIP_DAYS = 3
KEEP_CLIP_RATING = 4


def _old_weak_clips(conn, now: datetime | None = None) -> list:
    before = (now or datetime.now(timezone.utc)) - timedelta(days=OLD_CLIP_DAYS)
    return db.old_weak_clips(conn, _utc_words(before), KEEP_CLIP_RATING)


def _old_weak_clips_use() -> tuple[int, int]:
    """How many clips "Delete old clips" would remove, and the room their
    files take."""
    conn = get_connection()
    try:
        rows = _old_weak_clips(conn)
    finally:
        conn.close()
    reel_files = {file for row in rows for file in _reel_files(row["id"])}
    size = 0
    for row in rows:
        for file in _moment_files(row):
            if file not in reel_files:
                try:
                    size += file.stat().st_size
                except OSError:
                    pass
    return len(rows), size


@app.post("/disk/old-clips/delete")
async def remove_old_weak_clips():
    """Removes the files of every moment detected OLD_CLIP_DAYS or more ago
    that is rated under KEEP_CLIP_RATING or not at all, as "Delete the clip"
    does for one (the moments, their ratings, chat and reels stay). One that
    something is being made of, or whose file is held open, is left for
    another time and counted as skipped."""
    global _disk_use, _old_clips_use
    deleted = skipped = freed = 0
    conn = get_connection()
    try:
        for row in _old_weak_clips(conn):
            if _moment_busy(row["id"]) is not None:
                skipped += 1
                continue
            try:
                freed += _drop_moment_clip(conn, row)
            except OSError:
                logger.warning("the clip of moment %d could not be removed", row["id"], exc_info=True)
                skipped += 1
                continue
            deleted += 1
    finally:
        conn.close()
    _disk_use = None
    _old_clips_use = None
    logger.info(
        "old clips rated under %d deleted: %d (%s freed), %d left for later",
        KEEP_CLIP_RATING,
        deleted,
        dashboard_view.size_words(freed),
        skipped,
    )
    return {"deleted": deleted, "skipped": skipped, "freed": freed}


async def _asked_trim(request: Request) -> dict:
    """What a Trim dialog asks to have cut, as it was posted - unless the
    service is on its way down, or what was posted says nothing of the
    kind."""
    if _shutdown_requested:
        raise HTTPException(status_code=409, detail="The service is shutting down.")
    try:
        asked = await request.json()
    except ValueError:
        asked = None
    if not isinstance(asked, dict):
        raise HTTPException(status_code=400, detail="Expected start, end, chat and chat_where as JSON.")
    return asked


@app.post("/moments/{moment_id}/trim")
async def trim_moment(moment_id: int, request: Request):
    """Starts cutting a stretch of a moment's footage out as a video of its
    own (see clip_trim.py), and with `chat` its chat (chat_video.py): drawn
    into its picture if `chat_where` says "video" - in `chat_box`, its
    left, top, width and height as shares of the picture, or at the bottom
    on the right without one - otherwise a video of its own to lay over it.
    `start` and `end` are clip time; `chat_shift` moves chat
    that many seconds later than the channel's chat delay has it,
    `chat_background` ("#rrggbb") puts a colour behind it instead of
    nothing. Its animated emotes move. What was cut
    for the moment before is replaced."""
    asked = await _asked_trim(request)
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        row = await _with_clip_length(conn, row)
        if not row["clip_path"] or not row["clip_duration"] or not (CLIPS_DIR / row["clip_path"]).exists():
            raise HTTPException(status_code=409, detail="The moment has no clip to trim.")
        if _footage_busy(moment_id):
            raise HTTPException(status_code=409, detail=FOOTAGE_BUSY_WORDS)
        if _cut_heard_busy(moment_id):
            raise HTTPException(status_code=409, detail=CUT_HEARD_WORDS)
        try:
            span = clip_trim.file_span(row, asked.get("start"), asked.get("end"))
            look = clip_trim.chat_look(asked)
            if asked.get("chat"):
                clip_trim.with_chat(span[1] - span[0], look.where, look.background)
        except clip_trim.TrimError as e:
            raise _trim_refused(e) from None
        lines = None
        if asked.get("chat"):
            _strip, lines = _chat_against_clip(conn, row, _chat_delay(conn, row["channel_slug"]))
            if not lines:
                raise HTTPException(status_code=409, detail="No chat was stored for this moment.")
    finally:
        conn.close()

    if _trims.get(moment_id, {}).get("state") not in dashboard_view.TRIM_BUSY:
        _trims[moment_id] = {"state": _first_trim_state(lines, look.where)}
        video, chat = (CLIPS_DIR / path for path in _trim_paths(row["clip_path"]))
        _track_task(
            _trim_background(
                _trims,
                moment_id,
                f"moment {moment_id}",
                row["channel_slug"],
                CLIPS_DIR / row["clip_path"],
                span,
                row["context_before"] or 0.0,
                lines,
                look,
                video,
                chat,
            )
        )
    return {"moment_id": moment_id, **_trim(row)}


@app.get("/moments/{moment_id}/trim")
async def trim_state(moment_id: int):
    """Where the stretch cut out of a moment's footage stands - what the
    Trim dialog asks when it is opened and while one is being made."""
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
    if not row["clip_path"]:
        state = dashboard_view.TRIM_NONE
        return {
            "moment_id": moment_id,
            "state": state,
            "words": dashboard_view.trim_words(state),
            "video_url": None,
            "chat_url": None,
            "subtitles_url": None,
            "cut": None,
            "chat_later": False,
            "transcribing": False,
            "transcribe": False,
            "transcript_words": None,
        }
    return {"moment_id": moment_id, **_trim(row)}


def _no_cut_record() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail="Where this video begins was not kept when it was cut, so its chat can't be made now. Export it again.",
    )


def _asked_chat_look(asked: dict, seconds: float) -> clip_trim.ChatLook:
    """How the chat of a cut `seconds` long that is there already is to
    be, as asked for (see clip_trim.chat_look), refused in words where it
    can't."""
    try:
        look = clip_trim.chat_look(asked)
        clip_trim.with_chat(seconds, look.where, look.background)
    except clip_trim.TrimError as e:
        raise _trim_refused(e) from None
    return look


def _first_trim_state(lines: list[dict] | None, where: str) -> str:
    """What a cut that is asked for is doing to begin with: being cut - or,
    with its chat to be drawn into it, made together with that."""
    if lines is not None and where != clip_trim.CHAT_APART:
        return dashboard_view.TRIM_BURNING
    return dashboard_view.TRIM_CUTTING


def _burned_already() -> HTTPException:
    return HTTPException(status_code=409, detail="This video has its chat in it already.")


def _chat_later(
    standing: dict[int, dict],
    key: int,
    what: str,
    channel: str,
    video: Path,
    chat: Path,
    record: clip_trim.Cut,
    lines: list[dict],
    start: float,
    look: clip_trim.ChatLook,
) -> None:
    """Starts making the chat of a cut video that is there (see
    trim_moment_chat): `record` is what was kept of it, `start` where its
    first frame is on the time its chat `lines` are placed on."""
    if look.where == clip_trim.CHAT_APART:
        early = standing.get(key, {}).get("early", 0.0)
        standing[key] = {"state": dashboard_view.TRIM_CHAT, "early": early}
        task = _trim_chat_background(standing, key, what, channel, lines, start, record.duration, look, chat, early)
    else:
        standing[key] = {"state": dashboard_view.TRIM_BURNING, "done": 0.0}
        task = _burn_background(
            standing, key, what, channel, source=video, first=0.0, cut=record, start=start,
            lines=lines, look=look, video=video, old=(chat,),
        )
    _track_task(task)


@app.post("/moments/{moment_id}/trim/chat")
async def trim_moment_chat(moment_id: int, request: Request):
    """Starts making the chat of the video already cut out of a moment's
    footage, for an editor who took the video without it at first: for the
    stretch that video holds, as trim_moment would have made it then.
    `chat_where`, `chat_shift` and `chat_background` are as there - drawn
    into the picture, the chat takes the place of the video there was once
    it is made."""
    asked = await _asked_trim(request)
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        row = await _with_clip_length(conn, row)
        if not row["clip_path"] or not row["clip_duration"]:
            raise HTTPException(status_code=409, detail="The moment has no clip to trim.")
        video, chat = (CLIPS_DIR / path for path in _trim_paths(row["clip_path"]))
        if _trims.get(moment_id, {}).get("state") in dashboard_view.TRIM_BUSY:
            return {"moment_id": moment_id, **_trim(row)}
        if _footage_busy(moment_id):
            raise HTTPException(status_code=409, detail=FOOTAGE_BUSY_WORDS)
        if _cut_heard_busy(moment_id):
            raise HTTPException(status_code=409, detail=CUT_HEARD_WORDS)
        if not video.exists():
            raise HTTPException(status_code=409, detail="Nothing has been cut out of this moment yet.")
        record = _cut_record(video)
        if record is None:
            raise _no_cut_record()
        if record.burned:
            raise _burned_already()
        look = _asked_chat_look(asked, record.duration)
        _strip, lines = _chat_against_clip(conn, row, _chat_delay(conn, row["channel_slug"]))
        if not lines:
            raise HTTPException(status_code=409, detail="No chat was stored for this moment.")
    finally:
        conn.close()

    # Chat lines are placed in clip time.
    start = record.begins - (row["context_before"] or 0.0)
    what = f"moment {moment_id}"
    channel = row["channel_slug"]
    _chat_later(_trims, moment_id, what, channel, video, chat, record, lines, start, look)
    return {"moment_id": moment_id, **_trim(row)}


@app.get("/moments/{moment_id}/trim/{what}")
async def download_trim(moment_id: int, what: str):
    """The video cut out of a moment's footage (`video`), its chat video
    (`chat`) or the moment's transcript as subtitles timed to that video
    (`subtitles`), to save. Downloading any of them marks the moment as
    taken by an editor, which the review queue shows."""
    if what not in ("video", "chat", "subtitles"):
        raise HTTPException(status_code=404, detail=f"no such file of a cut: {what}")
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        file = None
        if row["clip_path"]:
            video, chat = _trim_paths(row["clip_path"])
            file = CLIPS_DIR / (chat if what == "chat" else video)
        if file is None or not file.exists():
            raise HTTPException(status_code=404, detail="That file has not been made.")
        answer = _cut_subtitles(row, file) if what == "subtitles" else FileResponse(file, filename=file.name)
        update_moment_downloaded(conn, moment_id, datetime.now(timezone.utc).isoformat())
    finally:
        conn.close()
    return answer


def _cut_subtitles(row, video: Path) -> Response:
    """A moment's transcript as subtitles timed to the video cut out of its
    footage: from where that video really begins, for as long as it runs
    (see clip_trim.cut_record)."""
    transcript = subtitles.read(row["subtitles"])
    if transcript is None:
        raise HTTPException(status_code=404, detail="The moment has no transcript yet.")
    record = _cut_record(video)
    if record is None:
        raise HTTPException(
            status_code=409,
            detail="Where this video begins was not kept when it was cut, so subtitles can't be timed to it. "
            "Export it again.",
        )
    return _subtitles_file(transcript, record.begins - (row["context_before"] or 0.0), record.duration, video.name)


@app.post("/moments/{moment_id}/subtitles")
async def transcribe_moment(moment_id: int):
    """Starts writing down what is said in a moment's footage, line by line
    with its times (see subtitles.py): all of its file, the clip and the
    footage either side of it, to be corrected on the review page and taken
    into an editor as subtitles. Asked again while that goes on, nothing
    more is started; a transcript that is there is kept - one heard from a
    stretch of the file only (see transcribe_cut) has the rest added to it."""
    if _shutdown_requested:
        raise HTTPException(status_code=409, detail="The service is shutting down.")
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
    if not row["clip_path"] or not (CLIPS_DIR / row["clip_path"]).exists():
        raise HTTPException(status_code=409, detail="The moment has no clip to transcribe.")
    if not _transcribing(moment_id):
        if subtitles.read(row["subtitles"]) is not None and subtitles.spans_read(row["subtitles_heard"]) is None:
            raise HTTPException(status_code=409, detail="The moment has its transcript already.")
        if _footage_busy(moment_id):
            raise HTTPException(status_code=409, detail=FOOTAGE_BUSY_WORDS)
        _transcripts[moment_id] = {"state": dashboard_view.TRANSCRIPT_MAKING}
        # Heard on the file's time, whose first frame is before the clip's.
        _track_task(
            _transcribe_background(
                moment_id, row["channel_slug"], CLIPS_DIR / row["clip_path"], -(row["context_before"] or 0.0)
            )
        )
    known = _transcripts[moment_id]
    return {
        "moment_id": moment_id,
        "state": known["state"],
        "words": dashboard_view.transcript_words(known["state"], known.get("done")),
    }


@app.post("/moments/{moment_id}/trim/subtitles")
async def transcribe_cut(moment_id: int):
    """Starts writing down what is said in the video cut out of a moment's
    footage with Trim, and no more: a few seconds are heard in a moment,
    where all of the file takes a while. What is heard is the moment's
    transcript, as transcribe_moment's is - shown and put right beside the
    clip, its subtitles timed to the cut - or is added to the one there is,
    where that was not heard from this stretch yet. Answers as the Trim
    dialog asks where the cut stands (trim_state)."""
    if _shutdown_requested:
        raise HTTPException(status_code=409, detail="The service is shutting down.")
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
    if not row["clip_path"]:
        raise HTTPException(status_code=409, detail="The moment has no clip to transcribe.")
    if not _transcribing(moment_id):
        video = CLIPS_DIR / _trim_paths(row["clip_path"])[0]
        if not video.exists():
            raise HTTPException(status_code=409, detail="Nothing has been cut out of this moment yet.")
        if _trims.get(moment_id, {}).get("state") in dashboard_view.TRIM_BUSY:
            raise HTTPException(status_code=409, detail="The cut is being made. Try again once that is done.")
        if _footage_busy(moment_id):
            raise HTTPException(status_code=409, detail=FOOTAGE_BUSY_WORDS)
        record = _cut_record(video)
        if record is None:
            raise HTTPException(
                status_code=409,
                detail="Where this video begins was not kept when it was cut, so it can't be transcribed. "
                "Export it again.",
            )
        span = _cut_span(row, record)
        if subtitles.read(row["subtitles"]) is not None and subtitles.heard_in(
            subtitles.spans_read(row["subtitles_heard"]), *span
        ):
            raise HTTPException(status_code=409, detail="What is said in this cut is transcribed already.")
        _transcripts[moment_id] = {"state": dashboard_view.TRANSCRIPT_MAKING}
        _cuts_heard.add(moment_id)
        _track_task(_transcribe_background(moment_id, row["channel_slug"], video, span[0], span))
    return {"moment_id": moment_id, **_trim(row)}


@app.get("/moments/{moment_id}/subtitles")
async def download_subtitles(moment_id: int):
    """A moment's transcript as subtitles timed to its whole file - the
    clip and the footage either side of it - to save beside that."""
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
    transcript = subtitles.read(row["subtitles"])
    if transcript is None or not row["clip_path"]:
        raise HTTPException(status_code=404, detail="The moment has no transcript yet.")
    return _subtitles_file(transcript, -(row["context_before"] or 0.0), None, Path(row["clip_path"]).name)


def _same_time(kept: float, said: float) -> bool:
    """Whether a time the page was given is the one kept: it was written to
    the thousandth (see _transcript)."""
    return abs(kept - said) < 0.0005


@app.post("/moments/{moment_id}/subtitles/{line}")
async def correct_transcript(moment_id: int, line: int, request: Request):
    """Puts a line of a moment's transcript right: `text` is what it says
    instead (see subtitles.corrected). It keeps the times it was heard at;
    left empty, it is left out of the subtitles. `start`, where it is
    given, is when the line begins, as the page had it: lines heard in
    another stretch of the footage may have been added before it since."""
    try:
        asked = await request.json()
    except ValueError:
        asked = None
    text = asked.get("text") if isinstance(asked, dict) else None
    if not isinstance(text, str):
        raise HTTPException(status_code=400, detail="Expected the line's text as JSON.")
    start = asked.get("start")
    if start is not None and (isinstance(start, bool) or not isinstance(start, int | float)):
        raise HTTPException(status_code=400, detail="Expected when the line begins as a number.")
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        transcript = subtitles.read(row["subtitles"])
        if transcript is None:
            raise HTTPException(status_code=409, detail="The moment has no transcript yet.")
        if start is not None and not (0 <= line < len(transcript) and _same_time(transcript[line].start, start)):
            moved = [index for index, kept in enumerate(transcript) if _same_time(kept.start, start)]
            if not moved:
                raise HTTPException(
                    status_code=409, detail="The transcript has changed. Reload the page and put the line right again."
                )
            line = moved[0]
        try:
            transcript = subtitles.corrected(transcript, line, text)
        except IndexError:
            raise HTTPException(status_code=404, detail=f"The transcript has no line {line}.") from None
        update_moment_subtitles(conn, moment_id, subtitles.stored(transcript))
    finally:
        conn.close()
    return {"moment_id": moment_id, "line": line, "text": transcript[line].text}


@app.get("/dashboard/moments/{moment_id}/subtitles", response_class=HTMLResponse)
async def dashboard_transcript(request: Request, moment_id: int):
    """A moment's transcript as the review page shows it beside the clip,
    on its own - what the page fetches after asking for one to be made, and
    every couple of seconds while it is."""
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
    if not row["clip_path"]:
        raise HTTPException(status_code=404, detail="The moment has no clip, so nothing to transcribe.")
    return templates.TemplateResponse(request, "_transcript.html", {"transcript": _transcript(row)})


def _asked_footage(asked: object) -> tuple[float, float]:
    """How much footage was asked for before a moment's file and after it,
    from what was posted: `side` ("before" or "after") and `seconds`."""
    if not isinstance(asked, dict) or asked.get("side") not in ("before", "after"):
        raise HTTPException(status_code=400, detail="Expected side (before or after) and seconds as JSON.")
    seconds = asked.get("seconds")
    if not isinstance(seconds, int | float) or isinstance(seconds, bool) or not math.isfinite(seconds):
        raise HTTPException(status_code=400, detail="Expected side (before or after) and seconds as JSON.")
    least, most = vod_footage.ADD_LEAST_SECONDS, vod_footage.ADD_MOST_SECONDS
    if not least <= seconds <= most:
        raise HTTPException(status_code=400, detail=f"Footage is added {least} to {most} seconds at a time.")
    return (float(seconds), 0.0) if asked["side"] == "before" else (0.0, float(seconds))


@app.post("/moments/{moment_id}/footage")
async def add_footage(moment_id: int, request: Request):
    """Starts adding `seconds` of the stream to a moment's file - `side`
    "before" its first frame or "after" its last - from the stream's own
    recording (its VOD, see vod_footage.py): the file is made anew from that,
    longer, and put in the old one's place, the clip where it was in the
    broadcast. Asked again while that goes on, nothing more is started."""
    if _shutdown_requested:
        raise HTTPException(status_code=409, detail="The service is shutting down.")
    try:
        asked = await request.json()
    except ValueError:
        asked = None
    before, after = _asked_footage(asked)
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        row = await _with_clip_length(conn, row)
    finally:
        conn.close()
    if not row["clip_path"] or not (CLIPS_DIR / row["clip_path"]).exists():
        raise HTTPException(status_code=409, detail="The moment has no clip to add footage to.")
    if not _takes_footage(row):
        raise HTTPException(
            status_code=409,
            detail="Footage can be added only to a clip the service cut from a Kick, Twitch or YouTube stream.",
        )
    if not _footage_busy(moment_id):
        if (busy := _moment_busy(moment_id)) is not None:
            raise HTTPException(status_code=409, detail=busy)
        first_at = datetime.fromisoformat(row["clip_start"]) - timedelta(seconds=row["context_before"] or 0.0)
        _footage[moment_id] = {"state": dashboard_view.FOOTAGE_FINDING}
        _track_task(
            _add_footage_background(
                moment_id, row["channel_slug"], CLIPS_DIR / row["clip_path"], first_at, before, after
            )
        )
    return {"moment_id": moment_id, **_footage_standing(moment_id)}


@app.get("/moments/{moment_id}/footage")
async def footage_state(moment_id: int):
    """Where adding footage to a moment's file stands - what the page asks
    while it goes on."""
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
    return {"moment_id": moment_id, **_footage_standing(moment_id)}


@app.post("/moments/{moment_id}/clip")
async def cut_moment_clip(moment_id: int, request: Request):
    """Starts cutting the clip of a moment of a channel tracked for moments
    from its stream's VOD (see vod_footage.cut): framed as the channel's
    clips are framed now, with the footage around it that its settings
    keep - or only the stretch posted as JSON `start` and `end`, in clip
    time (see _asked_stretch), which fetches no more of the VOD than that -
    once the VOD reaches that far. Not while the moment is still open, or
    whether it is kept still being counted. Asked again while that goes on,
    nothing more is started."""
    if _shutdown_requested:
        raise HTTPException(status_code=409, detail="The service is shutting down.")
    body = await request.body()
    try:
        asked = json.loads(body) if body.strip() else None
    except ValueError:
        asked = {}
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
    if row["clip_path"]:
        raise HTTPException(status_code=409, detail="The moment has its clip already.")
    if not row["clip_on_request"]:
        raise HTTPException(
            status_code=409, detail="Only a moment of a channel tracked for moments has its clip cut when asked for."
        )
    if not _vod_clip_busy(moment_id):
        if row["laughing"] is None or any(session.moment_id == moment_id for session in _moment_sessions.values()):
            raise HTTPException(
                status_code=409,
                detail="Chat is still reacting to the moment: whether it is kept is known a minute after it fired.",
            )
        if (busy := _moment_busy(moment_id)) is not None:
            raise HTTPException(status_code=409, detail=busy)
        clip_from, clip_to, _before, _after = _vod_clip_framing(row)
        stretch = _asked_stretch(asked, (clip_to - clip_from).total_seconds())
        _vod_clips[moment_id] = {"state": dashboard_view.FOOTAGE_FINDING}
        _track_task(
            _cut_from_vod_background(
                moment_id, row["channel_slug"], row["broadcaster_user_id"], _moment_window(row), stretch
            )
        )
    return {"moment_id": moment_id, **_vod_clip_standing(moment_id)}


@app.get("/moments/{moment_id}/clip")
async def moment_clip_state(moment_id: int):
    """Where cutting a moment's clip from its stream's VOD stands - what the
    page asks while it goes on."""
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
    return {"moment_id": moment_id, **_vod_clip_standing(moment_id)}


# -- reels (see reels.py) ------------------------------------------------------

# Where what comes back of a moment's reel is kept: under the clips folder,
# so it is served as the clips are.
REELS_DIR = CLIPS_DIR / "reels"
# "part.mp4": the stretch of the moment's file that was sent in its place.
REEL_PARTS = ("contact.jpg", "reel.mp4", "part.mp4")
# A compilation's: and the clip its parts were joined into (reels.CLIP).
COMPILATION_REEL_PARTS = ("contact.jpg", "reel.mp4", reels.CLIP)
MOMENT = "moment"
COMPILATION = "compilation"


@dataclass(frozen=True)
class ReelOf:
    """Whose reel it is: a moment's, or a compilation's - several moments'
    clips made into one reel (see reels.py). Either goes the same way once
    its clip is sent; this says where each keeps what it has."""

    kind: str
    id: int

    @property
    def compilation(self) -> bool:
        return self.kind == COMPILATION

    @property
    def tag(self) -> str:
        return reels.compilation_tag(self.id) if self.compilation else reels.tag(self.id)

    @property
    def url(self) -> str:
        """Where the Reels page has it open."""
        return dashboard_view.compilation_url(self.id) if self.compilation else dashboard_view.reels_url(self.id)

    @property
    def own_url(self) -> str:
        """The Reels page's part showing it alone, which the page fetches."""
        return f"/dashboard/reels/compilations/{self.id}" if self.compilation else f"/dashboard/reels/{self.id}"

    @property
    def asked_url(self) -> str:
        """Where its steps are asked for: `/reel`, `/reel/render` and so on."""
        return f"/compilations/{self.id}" if self.compilation else f"/moments/{self.id}"

    def file(self, name: str) -> Path:
        return REELS_DIR / f"{self.kind}_{self.id}_{name}"

    def files(self) -> list[Path]:
        return [self.file(name) for name in (COMPILATION_REEL_PARTS if self.compilation else REEL_PARTS)]

    def get(self, conn):
        return get_compilation_reel(conn, self.id) if self.compilation else get_reel(conn, self.id)

    def put(self, conn, **fields) -> None:
        if self.compilation:
            put_compilation_reel(conn, self.id, **fields)
        else:
            put_reel(conn, self.id, **fields)

    def __str__(self) -> str:
        return f"{self.kind} {self.id}"


def _moment_reel(moment_id: int) -> ReelOf:
    return ReelOf(MOMENT, moment_id)


def _compilation_reel(compilation_id: int) -> ReelOf:
    return ReelOf(COMPILATION, compilation_id)


# The reels whose clip - or clips - are being sent to GitHub right now. A
# reel stored as being sent that is not among them was cut short by a
# restart.
_reels_sending: set[ReelOf] = set()
REELS_NOT_SET_UP_WORDS = "Reels are not set up: REELS_REPO and REELS_GITHUB_TOKEN go in .env."
# While a new storyboard is being made, the transcript is not put right:
# the one that comes with it takes its place.
REEL_TRANSCRIPT_COMING = frozenset({reels.SENDING, reels.STORYBOARDING})


def _github() -> reels.GitHub | None:
    """The repository reels are made in, where the service is set up for it."""
    if not settings.reels:
        return None
    return reels.GitHub(settings.reels_repo, settings.reels_github_token)


def _reel_file(moment_id: int, part: str) -> Path:
    return _moment_reel(moment_id).file(part)


def _reel_files(moment_id: int) -> list[Path]:
    return _moment_reel(moment_id).files()


def _file_length(row) -> float | None:
    """How long a moment's file runs - the footage before its clip, the clip
    and the footage after it - where the clip's length is known."""
    if not row["clip_duration"]:
        return None
    return (row["context_before"] or 0.0) + row["clip_duration"] + (row["context_after"] or 0.0)


def _reel_part(reel) -> tuple[float, float] | None:
    """The stretch of the moment's file that was sent for a reel, in seconds
    of the file - None where the whole file was, and for a compilation's
    reel, whose times are all of the clip its parts were joined into."""
    if reel is None or "part_start" not in reel.keys() or reel["part_start"] is None or reel["part_end"] is None:
        return None
    return reel["part_start"], reel["part_end"]


def _reel_subtitles(transcript: list[subtitles.Line], part: tuple[float, float] | None) -> str:
    """A reel's transcript as the subtitles of what was sent: of the stretch
    alone, timed to it, where only a stretch was (see reels.py)."""
    if part is None:
        return subtitles.srt(transcript, 0.0)
    return subtitles.srt(transcript, part[0], part[1] - part[0])


def _reel_context(
    conn,
    row,
    *,
    corrected: bool = False,
    part: tuple[float, float] | None = None,
    comment: str = "",
    answers: dict | None = None,
) -> dict:
    """What goes up with a moment's file (see reels.context): its chat over
    the whole file, placed against the picture as the review page places it
    - or over the stretch of it sent in its place (`part`), and timed to that
    - and the comment written for the storyboard, and the answers to the
    questions on the page, timed as the chat is."""
    before = row["context_before"] or 0.0
    after = row["context_after"] or 0.0
    clip_seconds = row["clip_duration"]
    lines: list[reels.ChatLine] = []
    if row["reason"] != dashboard_view.IMPORT_REASON:
        tuned = _tuning(conn, row["broadcaster_user_id"])
        timeline = chat_trace.clip_timeline(
            row,
            pre_roll=tuned.pre_roll_seconds,
            post_roll=tuned.post_roll_seconds,
            playback_delay=tuned.playback_delay_seconds,
            chat_delay=_chat_delay(conn, row["channel_slug"]),
            context_before=tuned.context_before_seconds,
            context_after=tuned.context_after_seconds,
        )
        if timeline is not None and timeline.chat_start is not None:
            messages = get_chat_between(
                conn,
                row["channel_slug"],
                timeline.chat_start - timedelta(seconds=before),
                timeline.chat_start + timedelta(seconds=timeline.clip_seconds + after),
                reels.CONTEXT_CHAT_LIMIT,
            )
            laughing_too = tuned.detector.added_laugh_emote_patterns
            laugh_names = detector.laugh_emote_names(_channel_keywords(conn, row["broadcaster_user_id"]), laughing_too)
            lines = [
                reels.ChatLine(
                    timeline.at(datetime.fromisoformat(message["received_at"])) + before,
                    message["sender_username"] or "",
                    message["content"] or "",
                    detector.is_laughing(message["content"] or "", laugh_names, laughing_too),
                )
                for message in messages
            ]
    clip_start = before if clip_seconds else None
    clip_end = before + clip_seconds if clip_seconds else None
    if part is not None:
        offset, length = part[0], part[1] - part[0]
        lines = [
            reels.ChatLine(line.second - offset, line.sender, line.text, line.laughing)
            for line in lines
            if offset <= line.second <= part[1]
        ]
        if clip_start is not None and clip_end is not None:
            clip_start, clip_end = max(clip_start - offset, 0.0), min(clip_end - offset, length)
            if clip_end <= clip_start:
                # None of the clip the service cut is in the stretch.
                clip_start = clip_end = None
    return reels.context(
        moment_id=row["id"],
        channel=row["channel_slug"],
        title=row["title"],
        notes=row["notes"],
        rating=row["rating"],
        clip_start=clip_start,
        clip_end=clip_end,
        chat=lines,
        transcript_corrected=corrected,
        comment=comment,
        answers=reels.answers_moved(answers or {}, part),
    )


def _reel_chat(conn, row) -> list[dict]:
    """A moment's chat as the review page shows it beside its clip (see
    chat_trace.chat_lines), each line with the second of the moment's file
    it belongs to (`second`): what a line of its reel's transcript can be
    shown as. Nothing for a clip that cannot be placed against chat - an
    imported one."""
    _, lines = _chat_against_clip(conn, row, _chat_delay(conn, row["channel_slug"]))
    before = row["context_before"] or 0.0
    return [{**line, "second": float(line["at"]) + before} for line in lines if line.get("id")]


# The page the messages of chat a reel shows are drawn from (see
# reels.CHAT_PAGE): its stylesheet and font go in it, as the browser that
# draws it has nothing else of the service's.
REEL_CHAT_CSS = Path(__file__).parent / "static" / "reel_chat.css"
REEL_CHAT_FONT = Path(__file__).parent / "static" / "fonts" / "Archivo-Variable.ttf"
BADGES_DIR = Path(__file__).parent / "static" / "badges"


def _data_url(path: Path, kind: str) -> str:
    return f"data:{kind};base64,{base64.b64encode(path.read_bytes()).decode()}"


def _reel_chat_cards(
    conn, row, transcript: list[subtitles.Line], chosen: dict[subtitles.Span, str], part: tuple[float, float] | None
) -> tuple[str | None, list[dict]]:
    """The messages of chat a moment's reel shows in place of some lines'
    subtitles (see reels.CHAT_PAGE): the page they are drawn from, each in
    a box named `card-1`, `card-2`, ..., as chat showed it - and when each is
    shown, timed to what was sent (see reels.chat_times), with its box's
    name (`card`). A message no longer found in the moment's chat is left
    out, and its line keeps its subtitles; (None, []) where none is left."""
    found = {line["id"]: line for line in _reel_chat(conn, row)}
    times, cards = [], []
    for shown in reels.chat_times(transcript, chosen, part):
        line = found.get(shown.pop("message"))
        if line is None:
            continue
        card = f"card-{len(cards) + 1}"
        # The placeholder badges in the page itself, as the stylesheet is.
        badges = [
            {**badge, "image": badge["image"] or _data_url(BADGES_DIR / f"{badge['icon']}.svg", "image/svg+xml")}
            for badge in line["badges"]
        ]
        cards.append({"id": card, "line": {**line, "badges": badges, "in_moment": False}})
        times.append({**shown, "card": card})
    if not cards:
        return None, []
    font = _data_url(REEL_CHAT_FONT, "font/ttf")
    css = REEL_CHAT_CSS.read_text(encoding="utf-8").replace('url("fonts/Archivo-Variable.ttf")', f'url("{font}")')
    page = templates.get_template("reel_chat.html").render(cards=cards, css=css, asset_version=_asset_version())
    return page, times


def _update_reel(reel_of: ReelOf, **fields) -> None:
    """Stores what became of a reel - unless its moment, or compilation,
    was removed meanwhile."""
    conn = get_connection()
    try:
        if reel_of.get(conn) is not None:
            reel_of.put(conn, **fields)
    finally:
        conn.close()


def _reel_failed(reel_of: ReelOf, why: str) -> None:
    logger.warning("the reel of %s did not work: %s", reel_of, why)
    _update_reel(reel_of, state=reels.FAILED, error=why)


def _now_text() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _send_for_storyboard(
    github: reels.GitHub,
    reel_of: ReelOf,
    clips: list[tuple[str, Path]],
    context: dict,
    *,
    keep_transcript: bool = False,
    corrected: str | None = None,
) -> None:
    """Sends a reel's clip - a moment's file, or a compilation's parts - and
    what goes with it to GitHub, and starts the storyboard workflow (see
    reels.py): `clips` are each file with what it goes up as. Where the
    transcript is kept, a moment's file is not sent again if the release
    has it, nor are a compilation's parts, which the release has joined
    already; `corrected` - the transcript put right by hand, as SubRip -
    goes up as its subtitles. A compilation's parts were cut out for this
    alone, and are removed once they are sent."""
    release_tag = reel_of.tag
    try:
        release = await github.ensure_release(release_tag, f"{reel_of.kind.capitalize()} {reel_of.id}")
        gone = list(reels.STORYBOARD_ANSWERS)
        if not keep_transcript:
            gone.extend(reels.TRANSCRIPT_FILES)
            if reel_of.compilation:
                # The compilation's parts as they were, and the clip they
                # were joined into: joined anew.
                gone.extend([reels.CLIP, reels.JOINED])
                gone.extend(asset.name for asset in release.assets if asset.name.startswith("part-"))
        elif corrected is None:
            gone.append(reels.SUBTITLES)
        await github.remove_assets(release, gone)
        for name, clip in clips:
            there = release.asset(name)
            same = there is not None and there.size == clip.stat().st_size
            if not (keep_transcript and (reel_of.compilation or same)):
                await github.upload(release, name, path=clip)
        await github.upload(release, reels.CONTEXT, data=json.dumps(context, ensure_ascii=False, indent=1).encode())
        if corrected is not None:
            await github.upload(release, reels.SUBTITLES, data=corrected.encode(subtitles.ENCODING))
        asked_at = _now_text()
        await github.dispatch("storyboard", {"tag": release_tag})
    except reels.GitHubTrouble as trouble:
        _reel_failed(reel_of, str(trouble))
        return
    except Exception:
        logger.exception("the clip of %s could not be sent for a reel", reel_of)
        _reel_failed(reel_of, "Something went wrong. The server log says what.")
        return
    finally:
        _reels_sending.discard(reel_of)
        if reel_of.compilation:
            for _, clip in clips:
                clip.unlink(missing_ok=True)
    logger.info("the clip of %s was sent for a storyboard", reel_of)
    _update_reel(reel_of, state=reels.STORYBOARDING, asked_at=asked_at)


async def _send_for_render(
    github: reels.GitHub,
    reel_of: ReelOf,
    variant: str,
    hook: str,
    choice: str,
    said: str | None,
    unsaid: bool,
    comment: str = "",
    own: str = "",
    keep: list[dict] | None = None,
    cut: list[dict] | None = None,
    chat_page: str | None = None,
    chat_times: list[dict] | None = None,
) -> None:
    """Starts the render workflow for a moment's reel: with the transcript as
    its subtitles (`said`, as SubRip), or with the subtitles taken out of the
    release where there is nothing left to say (`unsaid`) - and with the
    comment on what to change in the variant, where one was written, the
    variant of one's own to build in its place, where one was, the lines of
    the transcript that have to be in the reel (`keep`) and those to be cut
    out of it (`cut`), each timed to what was sent (see reels.marked_lines),
    and the messages of chat some lines are shown as in place of their
    subtitles: the page they are drawn from (`chat_page`) and when each is
    shown (`chat_times`, see _reel_chat_cards). A render without them
    takes those of the one before out of the release."""
    release_tag = reel_of.tag
    try:
        release = await github.release(release_tag)
        if release is None:
            _reel_failed(reel_of, f"The {reel_of.kind}'s release is gone from GitHub. Make a new storyboard.")
            return
        gone = [*reels.RENDER_ANSWERS, *reels.CHAT_FILES, *([reels.SUBTITLES] if unsaid else [])]
        await github.remove_assets(release, gone)
        if said is not None:
            await github.upload(release, reels.SUBTITLES, data=said.encode(subtitles.ENCODING))
        if chat_page is not None and chat_times:
            await github.upload(release, reels.CHAT_PAGE, data=chat_page.encode())
            times = json.dumps(chat_times, ensure_ascii=False, indent=1)
            await github.upload(release, reels.CHAT_TIMES, data=times.encode())
        await github.dispatch(
            "render",
            {
                "tag": release_tag,
                "variant": variant,
                "hook": hook,
                "subtitles": choice,
                "comment": comment,
                "own": own,
                "keep": keep or [],
                "cut": cut or [],
            },
        )
    except reels.GitHubTrouble as trouble:
        _reel_failed(reel_of, str(trouble))
        return
    except Exception:
        logger.exception("the reel of %s could not be asked for", reel_of)
        _reel_failed(reel_of, "Something went wrong. The server log says what.")
        return
    logger.info(
        "the reel of %s was asked for: variant %s%s, hook %r, subtitles %s%s, %d lines to keep, %d to cut out,"
        " %d shown as chat",
        reel_of,
        variant,
        " (one of your own built on it)" if own else "",
        hook,
        choice,
        ", with a comment" if comment else "",
        len(keep or []),
        len(cut or []),
        len(chat_times or []) if chat_page is not None else 0,
    )


async def _keep_making_reels() -> None:
    """Looks every reels.POLL_SECONDS at what GitHub has made of the reels
    that were asked for."""
    while True:
        await asyncio.sleep(reels.POLL_SECONDS)
        try:
            await _look_at_reels()
        except Exception:
            logger.exception("could not look at the reels being made")


async def _look_at_reels() -> None:
    github = _github()
    if github is None:
        return
    conn = get_connection()
    try:
        waiting = [(_moment_reel(reel["moment_id"]), reel) for reel in get_reels_in(conn, reels.BUSY)]
        waiting += [
            (_compilation_reel(reel["compilation_id"]), reel) for reel in get_compilation_reels_in(conn, reels.BUSY)
        ]
    finally:
        conn.close()
    for reel_of, reel in waiting:
        try:
            await _look_at_reel(github, reel_of, reel)
        except reels.GitHubTrouble as trouble:
            # Most likely passing; looked at again next time.
            logger.warning("could not look at the reel of %s: %s", reel_of, trouble)


async def _look_at_reel(github: reels.GitHub, reel_of: ReelOf, reel) -> None:
    """Takes what came back of one reel, or gives up on it."""
    state = reel["state"]
    if state == reels.SENDING:
        if reel_of not in _reels_sending:
            _reel_failed(reel_of, "Sending the clip was cut short. Make a new storyboard.")
        return
    asked_at = datetime.fromisoformat(reel["asked_at"])
    release_tag = reel_of.tag
    release = await github.release(release_tag)
    if state == reels.STORYBOARDING:
        asset = release.asset(reels.STORYBOARD) if release else None
        if asset is not None:
            await _take_storyboard(github, reel_of, reel, release, asset)
            return
        workflow, limit = "storyboard", reels.STORYBOARD_LIMIT
    else:
        asset = release.asset(reels.REEL) if release else None
        if asset is not None:
            await _take_reel(github, reel_of, release, asset, reel)
            return
        workflow, limit = "render", reels.RENDER_LIMIT
    ended = await github.failed_run(reels.run_name(workflow, release_tag), asked_at)
    if ended is not None:
        _reel_failed(reel_of, f"The {workflow} workflow ended in {ended}. Its run on GitHub says why.")
    elif datetime.now(timezone.utc) - asked_at > limit:
        minutes = int(limit.total_seconds() // 60)
        _reel_failed(reel_of, f"Nothing came back from the {workflow} workflow in {minutes} minutes.")


async def _fetched(github: reels.GitHub, asset: reels.Asset) -> bytes:
    """A small file of a release, as its bytes."""
    with tempfile.TemporaryDirectory(prefix="reel_") as folder:
        path = Path(folder) / "file"
        await github.download(asset, path)
        return path.read_bytes()


async def _fetched_lines(
    github: reels.GitHub, release: reels.Release, name: str, part: tuple[float, float] | None = None
) -> list[subtitles.Line] | None:
    """The lines of a SubRip file of a release, timed to the moment's file -
    from the stretch of it that was sent (`part`), where only that was - or
    None where it has none."""
    asset = release.asset(name)
    if asset is None:
        return None
    lines = subtitles.from_srt((await _fetched(github, asset)).decode("utf-8", errors="replace"))
    return reels.moved(lines, part[0]) if part is not None else lines


async def _take_storyboard(
    github: reels.GitHub, reel_of: ReelOf, reel, release: reels.Release, asset: reels.Asset
) -> None:
    try:
        storyboard = reels.read_storyboard(await _fetched(github, asset))
    except reels.BadStoryboard as bad:
        _reel_failed(reel_of, str(bad))
        return
    joined_fields = {}
    if reel_of.compilation:
        # The clip the parts were joined into, which the transcript's times
        # are of, and where each part lies in it.
        joined, clip = release.asset(reels.JOINED), release.asset(reels.CLIP)
        if joined is None or clip is None:
            _reel_failed(reel_of, "The storyboard workflow did not join the clips into one.")
            return
        try:
            spans = reels.read_joined(await _fetched(github, joined))
        except reels.BadStoryboard as bad:
            _reel_failed(reel_of, str(bad))
            return
        await github.download(clip, reel_of.file(reels.CLIP))
        joined_fields["joined"] = reels.joined_stored(spans)
    contact = release.asset(reels.CONTACT)
    contact_path = None
    if contact is not None:
        await github.download(contact, reel_of.file("contact.jpg"))
        contact_path = reel_of.file("contact.jpg").relative_to(CLIPS_DIR).as_posix()
    # Timed to what was sent; kept timed to the moment's file.
    part = _reel_part(reel)
    heard = await _fetched_lines(github, release, reels.HEARD, part)
    fields = {
        "state": reels.CHOOSING,
        "storyboard": json.dumps(storyboard, ensure_ascii=False),
        "contact_path": contact_path,
        "error": None,
        **joined_fields,
    }
    if heard is not None:
        fields["heard"] = subtitles.stored(heard)
    # A transcript put right by hand is kept; otherwise the subtitles Claude
    # proposed are the transcript, or what was heard where it proposed none.
    if not reel["transcript_edited"]:
        proposed = await _fetched_lines(github, release, reels.SUBTITLES, part)
        transcript = proposed if proposed is not None else heard
        fields["transcript"] = subtitles.stored(transcript) if transcript is not None else None
        # Lines marked to be in the reel or cut out of it were of the
        # transcript that is gone.
        fields["kept_lines"] = None
        fields["cut_lines"] = None
        fields["chat_lines"] = None
    _update_reel(reel_of, **fields)
    logger.info("the storyboard of %s came back", reel_of)
    if _reel_answers(reel).get("render_now"):
        _render_straight_away(github, reel_of, storyboard)
    channel = _channel_of(reel_of)
    if channel is not None and _notes().destinations:
        note = notify.storyboard_note(channel, str(storyboard.get("summary") or ""), link=_link(reel_of.url))
        _track_task(_notes().notify(note))


def _reel_answers(reel) -> dict:
    """The answers to the questions on the page that went with a reel's last
    storyboard (see reels.answers_asked) - none where there were none."""
    if reel is None or not reel["storyboard_answers"]:
        return {}
    try:
        answers = json.loads(reel["storyboard_answers"])
    except ValueError:
        return {}
    return answers if isinstance(answers, dict) else {}


def _render_straight_away(github: reels.GitHub, reel_of: ReelOf, storyboard: dict) -> None:
    """Renders the reel its storyboard recommends - the variant, the hook,
    the subtitles as the variant has them - as soon as the storyboard is
    back, where the answers to the questions asked for that."""
    variant, hook = reels.recommended(storyboard)
    conn = get_connection()
    try:
        reel = reel_of.get(conn)
        if reel is None or reel["state"] != reels.CHOOSING:
            return
        _start_render(github, conn, reel_of, reel, storyboard, variant, hook, reels.SUBTITLES_AS_THE_VARIANT)
    except ValueError as wrong:
        logger.warning("the reel of %s could not be rendered straight away: %s", reel_of, wrong)
        return
    finally:
        conn.close()
    logger.info("the reel of %s is rendered straight away: variant %s, hook %s", reel_of, variant, hook)


async def _take_reel(github: reels.GitHub, reel_of: ReelOf, release: reels.Release, asset: reels.Asset, reel) -> None:
    # What Claude made of the comment the reel was rendered with: put into
    # the release before the reel itself.
    rendered = release.asset(reels.RENDERED)
    note = reels.rendered_note(await _fetched(github, rendered)) if rendered is not None else ""
    path = reel_of.file("reel.mp4")
    await github.download(asset, path)
    _update_reel(
        reel_of,
        state=reels.DONE,
        reel_path=path.relative_to(CLIPS_DIR).as_posix(),
        render_note=note or None,
        error=None,
    )
    logger.info("the reel of %s came back", reel_of)
    channel = _channel_of(reel_of)
    if channel is not None and _notes().destinations:
        note = notify.reel_note(
            channel, reel["variant"] or "", reels.hook_said(reel["hook"]), link=_link(reel_of.url)
        )
        _track_task(_notes().notify(note, path))


def _channel_of(reel_of: ReelOf) -> str | None:
    """The channel a reel is of - a compilation's, its first part's."""
    conn = get_connection()
    try:
        if reel_of.compilation:
            parts = db.get_compilation_parts(conn, reel_of.id)
            return parts[0]["channel_slug"] if parts else None
        row = get_moment(conn, reel_of.id)
    finally:
        conn.close()
    return row["channel_slug"] if row is not None else None


def _stored_storyboard(reel) -> dict | None:
    if reel is None or not reel["storyboard"]:
        return None
    try:
        return json.loads(reel["storyboard"])
    except ValueError:
        return None


def _reel_link(conn, row) -> dict:
    """What the review page says of a moment's reel: where it stands, and
    the way to the Reels page, where everything about it is done - and the
    way to add its clip to the compilation clips are added to, and to that
    compilation, with how many clips it has and whether this is one."""
    reel = get_reel(conn, row["id"])
    compilation = db.get_open_compilation(conn)
    parts = db.get_compilation_parts(conn, compilation["id"]) if compilation is not None else []
    return {
        "url": dashboard_view.reels_url(row["id"]),
        "state": reel["state"] if reel is not None else "",
        "words": reels.state_words(reel["state"], reel["error"]) if reel is not None else "",
        "compilation": {
            "add_url": f"/moments/{row['id']}/compilation",
            "url": dashboard_view.compilation_url(compilation["id"]) if compilation is not None else None,
            "parts": len(parts),
            "in_it": any(part["moment_id"] == row["id"] for part in parts),
        },
    }


def _transcript_lines(
    lines: list[subtitles.Line],
    kept: set[subtitles.Span] | None = None,
    cut: set[subtitles.Span] | None = None,
    chats: dict[subtitles.Span, str] | None = None,
    chat: dict[str, dict] | None = None,
) -> list[dict]:
    """A transcript's lines as the Reels page has them: each with whether
    it is ticked to be in the reel or cut out of it, and the id of the
    message of chat it is shown as (`chats`), with that message as chat
    showed it where it is among `chat` (by id)."""
    return [
        {
            "keep": reels.is_marked(line, kept or set()),
            "cut": reels.is_marked(line, cut or set()),
            "chat": reels.chat_of(line, chats or {}) or "",
            "chat_line": (chat or {}).get(reels.chat_of(line, chats or {}) or ""),
            "start": dashboard_view.number_words(line.start, 3),
            "end": dashboard_view.number_words(line.end, 3),
            "start_words": reels.clock(line.start),
            "end_words": reels.clock(line.end),
            "text": line.text,
        }
        for line in lines
    ]


def _reel_storyboard(storyboard: dict, reel) -> dict:
    """A storyboard as the Reels page offers it: the variant and the hook the
    reel was last rendered with chosen - or the recommended variant and the
    first hook, or none where the reel was rendered without one - and the
    words of one's own it was rendered with offered again."""
    variants = [variant for variant in storyboard.get("variants", []) if isinstance(variant, dict)]
    recommended = next((str(variant.get("id")) for variant in variants if variant.get("recommended")), None)
    # A variant of one's own the reel was last rendered with: none of the
    # storyboard's chosen, and the words offered again.
    own_variant = reel["variant_own"] or ""
    chosen = None if own_variant else (reel["variant"] or recommended)
    hooks = [hook for hook in storyboard.get("hooks", []) if isinstance(hook, dict) and hook.get("text")]
    used = reel["hook"]
    no_hook = used == reels.NO_HOOK
    chosen_hook = used if used or no_hook else (str(hooks[0]["text"]) if hooks else None)
    own = used if used and all(str(hook["text"]) != used for hook in hooks) else ""
    return {
        "summary": str(storyboard.get("summary") or ""),
        "thoughts": str(storyboard.get("thoughts") or ""),
        "question": str(storyboard.get("question") or ""),
        "own_variant": own_variant,
        "own_variant_most": reels.COMMENT_MOST_CHARACTERS,
        "own_hook": own,
        "no_hook": no_hook,
        "own_pieces": reels.hook_pieces(own) if own else [],
        "own_most": reels.HOOK_MOST_TYPED,
        "emoji": reels.EMOJI_PICKS,
        "emoji_codes": reels.EMOJI_CODES,
        "variants": [
            {
                "id": str(variant.get("id")),
                "title": str(variant.get("title") or variant.get("structure") or ""),
                "why": str(variant.get("why") or ""),
                "duration": (
                    dashboard_view.number_words(float(variant["duration"]), 1)
                    if isinstance(variant.get("duration"), int | float)
                    else None
                ),
                "recommended": bool(variant.get("recommended")),
                "chosen": str(variant.get("id")) == chosen,
                "subtitles": reels.subtitled(variant),
            }
            for variant in variants
        ],
        "hooks": [
            {
                "id": str(hook.get("id")),
                "type": str(hook.get("type") or ""),
                "words": reels.hook_shown(str(hook["text"])),
                "pieces": reels.hook_pieces(str(hook["text"])),
                "chosen": str(hook["text"]) == chosen_hook,
            }
            for hook in hooks
        ],
    }


# The questions on the Reels page that go with a storyboard, each with its
# choices as the page words them (see reels.ANSWER_CHOICES); the first, ""
# for each, leaves it to Claude.
REEL_QUESTIONS = (
    ("cut", "Cutting", (("", "Claude decides"), ("raw", "Don't cut, keep it all"), ("tighten", "Cut out dead air"))),
    (
        "layout",
        "On screen",
        (
            ("", "Claude decides"),
            ("cam", "Webcam only"),
            ("cam_game", "Webcam above gameplay"),
            ("full", "The whole picture"),
            ("react", "Webcam on top, screen below (reaction / gaming)"),
        ),
    ),
    (
        "kind",
        "What it is",
        (
            ("", "Claude decides"),
            ("reaction", "Reaction"),
            ("fail", "Fail"),
            ("casino", "Casino"),
            ("talk", "Talk"),
            ("game", "Game"),
            ("irl", "IRL"),
            ("other", "Other"),
        ),
    ),
    (
        "length",
        "Length",
        (("", "Claude decides"), ("short", "Short, ~15 s"), ("normal", "~23 s"), ("long", "30 s and more")),
    ),
    ("hook_style", "Hook", (("", "Claude decides"), ("question", "Question"), ("shock", "Shock"), ("irony", "Irony"))),
    ("subtitles", "Subtitles", (("", "Claude decides"), ("yes", "Yes"), ("no", "No"))),
    ("teaser", "Teaser first", (("", "Claude decides"), ("yes", "Yes"), ("no", "No"))),
    ("sfx", "Sound effect", (("", "Claude decides"), ("yes", "Yes"), ("no", "No"))),
    ("emoji", "Emoji in the hook", (("", "Claude decides"), ("yes", "Yes"), ("no", "No"))),
)


# A compilation's questions (see reels.COMPILATION_ANSWER_CHOICES): a
# moment's that are of the reel as a whole, and its own.
COMPILATION_QUESTIONS = (
    *(question for question in REEL_QUESTIONS if question[0] in ("cut", "layout")),
    (
        "order",
        "Order",
        (("", "Claude decides"), ("mine", "As I put them"), ("best_last", "Claude's, the best last")),
    ),
    (
        "transition",
        "Between clips",
        (("", "Claude decides"), ("cut", "A plain cut"), ("flash", "A white flash"), ("whoosh", "A whoosh sound")),
    ),
    (
        "labels",
        "On each clip",
        (
            ("", "Claude decides"),
            ("none", "Nothing, the hook alone"),
            ("numbers", "Its number: #1, #2"),
            ("captions", "A few words: AND THEN THIS…"),
        ),
    ),
    (
        "length",
        "Length",
        (("", "Claude decides"), ("short", "Short, ~20 s"), ("normal", "~35 s"), ("long", "45 s and more")),
    ),
    *(question for question in REEL_QUESTIONS if question[0] in ("hook_style", "subtitles", "teaser", "sfx", "emoji")),
)


def _reel_questions(answers: dict, questions=REEL_QUESTIONS) -> dict:
    """The questions on the Reels page, with the answers that went with the
    last storyboard chosen again (see reels.answers_asked) - a moment's, or
    a compilation's (COMPILATION_QUESTIONS), which has none of a time in a
    file (`timed`)."""
    choices_of = reels.ANSWER_CHOICES if questions is REEL_QUESTIONS else reels.COMPILATION_ANSWER_CHOICES
    peak = answers.get("peak")
    return {
        "choices": [
            {
                "name": name,
                "label": label,
                "options": [
                    {"value": value, "label": words, "chosen": answers.get(name, "") == value}
                    for value, words in options
                ],
                # An answer in words of one's own: none of the choices then.
                "own": "" if answers.get(name, "") in choices_of[name] else answers.get(name, ""),
            }
            for name, label, options in questions
        ],
        "timed": questions is REEL_QUESTIONS,
        "who": answers.get("who", ""),
        "who_most": reels.ANSWER_WHO_MOST,
        "own_most": reels.ANSWER_OWN_MOST,
        "note_most": reels.ANSWER_NOTE_MOST,
        "keep_most": reels.ANSWER_KEEP_MOST,
        "peak": reels.clock(peak) if isinstance(peak, int | float) else "",
        "keep": [
            {"start": reels.clock(part["start"]), "end": reels.clock(part["end"]), "note": part.get("note", "")}
            for part in answers.get("keep", [])
            if isinstance(part, dict)
        ],
        "render_now": bool(answers.get("render_now")),
        "answered": bool(answers),
    }


def _reel_view(
    reel_of: ReelOf,
    reel,
    *,
    length: float | None,
    clip_url: str | None,
    questions: dict,
    chat: dict[str, dict] | None = None,
) -> dict:
    """What the Reels page shows of a reel once it was asked for - its
    storyboard, the reel, its transcript - and the way to each step, of a
    moment's reel or a compilation's alike: `length` is how long the file
    its times are of runs, `clip_url` where that file is played. `chat` is
    the chat the transcript's lines can be shown as (see _reel_chat), by
    id - None where none can be: then no line is offered it."""
    state = reel["state"] if reel is not None else None
    storyboard = _stored_storyboard(reel)
    transcript = subtitles.read(reel["transcript"]) if reel is not None else None
    heard = subtitles.read(reel["heard"]) if reel is not None else None
    view = {
        "id": reel_of.id,
        "kind": reel_of.kind,
        # What the Reels page's list has it as.
        "row_key": f"c{reel_of.id}" if reel_of.compilation else str(reel_of.id),
        "url": reel_of.own_url,
        "ask_url": f"{reel_of.asked_url}/reel",
        "render_url": f"{reel_of.asked_url}/reel/render",
        "transcript_url": f"{reel_of.asked_url}/reel/transcript",
        # Where the chat a line can be shown as is offered.
        "chat_url": f"{reel_of.own_url}/chat" if chat is not None else None,
        "feedback_url": f"{reel_of.asked_url}/reel/feedback",
        "download_name": f"{reel_of.kind}_{reel_of.id}_reel.mp4",
        "state": state or "",
        "busy": state in reels.BUSY,
        "editable": state not in REEL_TRANSCRIPT_COMING,
        "words": reels.state_words(state, reel["error"] if reel is not None else None, several=reel_of.compilation),
        "row_words": reels.row_words(state),
        "clip_url": clip_url,
        "board": _stored_storyboard_version(reel),
        "storyboard": _reel_storyboard(storyboard, reel) if storyboard is not None else None,
        "contact_url": None,
        "reel_url": None,
        "result_words": None,
        "subtitles_on": False,
        "transcript": None,
        "heard": None,
        # What was written to go with the last storyboard and render, offered
        # again; what Claude made of the render's; feedback on the reel.
        "comment_most": reels.COMMENT_MOST_CHARACTERS,
        "storyboard_comment": (reel["storyboard_comment"] or "") if reel is not None else "",
        "questions": questions,
        "render_comment": (reel["render_comment"] or "") if reel is not None else "",
        "render_note": None,
        "feedback_open": False,
        "feedback": (reel["feedback"] or "") if reel is not None else "",
        "feedback_sent": bool(reel is not None and reel["feedback_sent"]),
        "compilation": None,
        "part": None,
        "stale": False,
    }
    if storyboard is not None:
        chosen = next((variant for variant in view["storyboard"]["variants"] if variant["chosen"]), None)
        # As the last render had them, where it said; otherwise as the
        # chosen variant has them.
        last = reel["subtitles"]
        if last in (reels.WITH_SUBTITLES, reels.WITHOUT_SUBTITLES):
            view["subtitles_on"] = last == reels.WITH_SUBTITLES
        else:
            view["subtitles_on"] = bool(chosen and chosen["subtitles"])
    if reel is not None and reel["contact_path"] and (CLIPS_DIR / reel["contact_path"]).exists():
        view["contact_url"] = _clip_url(reel["contact_path"], versioned=True)
    if reel is not None and reel["reel_path"] and (CLIPS_DIR / reel["reel_path"]).exists():
        view["reel_url"] = _clip_url(reel["reel_path"], versioned=True)
        with_subtitles = {reels.WITH_SUBTITLES: ", with subtitles", reels.WITHOUT_SUBTITLES: ", without subtitles"}
        variant_words = "Your own variant" if reel["variant_own"] else f"Variant {reel['variant']}"
        view["result_words"] = (
            f"{variant_words}, hook: {reels.hook_said(reel['hook'])}"
            f"{with_subtitles.get(reel['subtitles'] or '', '')}"
        )
        if state == reels.DONE:
            view["render_note"] = reel["render_note"]
            view["feedback_open"] = True
    if transcript is not None:
        view["transcript"] = {
            "lines": _transcript_lines(
                transcript,
                reels.marked_read(reel["kept_lines"]),
                reels.marked_read(reel["cut_lines"]),
                reels.chats_read(reel["chat_lines"]),
                chat,
            ),
            "edited": bool(reel["transcript_edited"]),
            "length": dashboard_view.number_words(length, 3) if length is not None else "",
        }
        if heard is not None:
            view["heard"] = _transcript_lines(heard)
    return view


def _reel_workspace(conn, row, today: date) -> dict:
    """Everything the Reels page shows of one moment's reel
    (_reel_workspace.html) - one that has not been asked for yet too."""
    moment_id = row["id"]
    reel = get_reel(conn, moment_id)
    clip = CLIPS_DIR / row["clip_path"] if row["clip_path"] else None
    has_clip = clip is not None and clip.exists()
    chosen = reels.chats_read(reel["chat_lines"]) if reel is not None else {}
    view = _reel_view(
        _moment_reel(moment_id),
        reel,
        length=_file_length(row),
        clip_url=_clip_url(row["clip_path"], versioned=True) if has_clip else None,
        questions=_reel_questions(_reel_answers(reel)),
        # The chat a line is shown as, looked up only where one is.
        chat={line["id"]: line for line in _reel_chat(conn, row)} if chosen else {},
    )
    view.update(
        {
            "channel": row["channel_slug"],
            "title": row["title"] or "",
            "when": dashboard_view.when_words(to_local_datetime(row["detected_at"]), today),
            "review_url": dashboard_view.review_url(dashboard_view.SHOW_ALL, moment=moment_id),
            "has_clip": has_clip,
            # Footage was added to the moment's file since its clip was sent:
            # the transcript's times are of the file as it was.
            "stale": bool(
                reel is not None
                and reel["clip_stamp"]
                and has_clip
                and reels.stamp(clip, _reel_part(reel)) != reel["clip_stamp"]
            ),
            # The stretch of the file to send: the one sent last, or all of it.
            "part": _reel_part_view(row, reel) if has_clip else None,
            # Kept in the list to come back to, nothing sent yet: the way
            # to take it out of the list again.
            "forget_url": f"/moments/{moment_id}/reel/forget"
            if reel is None and db.is_reel_draft(conn, moment_id)
            else None,
        }
    )
    return view


def _compilation_workspace(conn, compilation, today: date) -> dict:
    """Everything the Reels page shows of a compilation's reel
    (_reel_workspace.html): what a moment's reel shows once it was asked
    for, and in place of the stretch of the moment's file, the parts - each
    a stretch of its moment's file, in their order - and what ties them
    together."""
    compilation_id = compilation["id"]
    reel_of = _compilation_reel(compilation_id)
    reel = get_compilation_reel(conn, compilation_id)
    joined = reels.joined_read(reel["joined"] if reel is not None else None)
    clip = reel_of.file(reels.CLIP)
    has_joined = reel is not None and reel["joined"] is not None and clip.exists()
    view = _reel_view(
        reel_of,
        reel,
        length=joined[-1][1] if joined else None,
        clip_url=_clip_url(clip.relative_to(CLIPS_DIR).as_posix(), versioned=True) if has_joined else None,
        questions=_reel_questions(_reel_answers(reel), COMPILATION_QUESTIONS),
    )
    parts = []
    for row in db.get_compilation_parts(conn, compilation_id):
        file = CLIPS_DIR / row["clip_path"] if row["clip_path"] else None
        has_clip = file is not None and file.exists()
        length = _file_length(row)
        start, end = (row["part_start"], row["part_end"]) if row["part_start"] is not None else (0.0, length)
        parts.append(
            {
                "moment_id": row["moment_id"],
                "channel": row["channel_slug"],
                "title": row["title"] or "",
                "when": dashboard_view.when_words(to_local_datetime(row["detected_at"]), today),
                "review_url": dashboard_view.review_url(dashboard_view.SHOW_ALL, moment=row["moment_id"]),
                "reel_url": dashboard_view.reels_url(row["moment_id"]),
                "has_clip": has_clip,
                "clip_url": _clip_url(row["clip_path"], versioned=True) if has_clip else None,
                "stretch": (
                    {
                        "start": dashboard_view.number_words(start, 3),
                        "end": dashboard_view.number_words(min(end, length), 3),
                        "length": dashboard_view.number_words(length, 3),
                        "least": dashboard_view.number_words(reels.PART_LEAST_SECONDS, 3),
                    }
                    if has_clip and length is not None
                    else None
                ),
            }
        )
    count = len(parts)
    view.update(
        {
            "channel": compilation["theme"] or "Compilation",
            "title": ", ".join(dict.fromkeys(part["channel"] for part in parts)),
            "when": f"{count} clip{'' if count == 1 else 's'}",
            "review_url": None,
            "has_clip": reels.COMPILATION_LEAST_PARTS <= count and all(part["has_clip"] for part in parts),
            "compilation": {
                "theme": compilation["theme"] or "",
                "theme_most": reels.THEME_MOST_CHARACTERS,
                "save_url": f"/compilations/{compilation_id}",
                "delete_url": f"/compilations/{compilation_id}/delete",
                "least": reels.COMPILATION_LEAST_PARTS,
                "most": reels.COMPILATION_MOST_PARTS,
                "parts": parts,
                # Where each part lies in the clip they were joined into, as
                # the transcript's times are.
                "joined": [
                    {
                        "number": number,
                        "start": dashboard_view.number_words(start, 3),
                        "start_words": reels.clock(start),
                        "end_words": reels.clock(end),
                    }
                    for number, (start, end) in enumerate(joined, start=1)
                ]
                if has_joined
                else [],
            },
        }
    )
    return view


def _reel_part_view(row, reel) -> dict | None:
    """The stretch of a moment's file the Reels page offers to send, in
    seconds of the file: the one sent last, or all of it - which is what it
    goes back to. None where the file's length is not known."""
    length = _file_length(row)
    if length is None:
        return None
    start, end = _reel_part(reel) or (0.0, length)
    return {
        "start": dashboard_view.number_words(start, 3),
        "end": dashboard_view.number_words(min(end, length), 3),
        "length": dashboard_view.number_words(length, 3),
        "least": dashboard_view.number_words(reels.PART_LEAST_SECONDS, 3),
        "sent": _reel_part(reel) is not None,
    }


def _stored_storyboard_version(reel) -> str:
    """What changes when another storyboard comes back: the page then shows
    the reel anew rather than only where it stands."""
    if reel is None:
        return ""
    return hashlib.sha1(f"{reel['storyboard'] or ''}|{reel['transcript'] is not None}".encode()).hexdigest()[:12]


def _reel_rows(conn, today: date, show: str = dashboard_view.REELS_ALL) -> list[dict]:
    """The Reels page's list: every moment's reel that was asked for, every
    moment kept to make one of later (see db.keep_reel_draft) and every
    compilation, the one asked for (or begun) last first - each with
    whether its reel is `ready`. Links keep listing `show`."""
    rows = [
        {
            "key": str(row["moment_id"]),
            "at": row["asked_at"],
            "channel": row["channel_slug"],
            "title": row["title"] or "",
            "when": dashboard_view.since_words(to_local_datetime(row["detected_at"]), today),
            "words": reels.row_words(row["state"]) or "Not sent",
            "href": dashboard_view.reels_url(row["moment_id"], show=show),
            "ready": row["state"] == reels.DONE,
            "current": False,
        }
        for row in get_reel_list(conn)
    ]
    rows += [
        {
            "key": f"c{row['id']}",
            "at": row["asked_at"] or row["created_at"],
            "channel": f"{row['parts']} clips" + (f", {row['channel_slug']}" if row["channel_slug"] else ""),
            "title": row["theme"] or "Compilation",
            "when": dashboard_view.since_words(
                to_local_datetime(row["asked_at"] or row["created_at"]), today
            ),
            "words": reels.row_words(row["state"]) or "Not sent",
            "href": dashboard_view.compilation_url(row["id"], show=show),
            "ready": row["state"] == reels.DONE,
            "current": False,
        }
        for row in db.get_compilation_list(conn)
    ]
    return sorted(rows, key=lambda row: row["at"] or "", reverse=True)


def _reel_tabs(rows: list[dict], show: str) -> list[dict]:
    """The Reels page's tabs: which reels to list, each with how many."""
    return [
        {
            "show": tab,
            "label": dashboard_view.REELS_SHOW_LABELS[tab],
            "count": sum(dashboard_view.reel_shown(tab, row["ready"]) for row in rows),
            "href": dashboard_view.reels_url(show=tab),
            "current": tab == show,
        }
        for tab in dashboard_view.REELS_SHOWS
    ]


@app.get("/dashboard/reels", response_class=HTMLResponse)
async def dashboard_reels(
    request: Request, moment: int | None = None, compilation: int | None = None, show: str | None = None
):
    """The Reels page: every reel that was asked for, every moment kept to
    make one of later, and every compilation, the last first - all of them,
    or only those `show` says (unfinished or ready) - and the one that is
    open: its storyboard, the choice of a variant and a hook, its
    transcript to put right, the reel itself. `moment` is the moment whose
    reel to open - one that has none yet too, to make one of it, which keeps
    it in the list to come back to - or `compilation` the compilation; left
    out, the first of the list."""
    today = _today()
    show = dashboard_view.reels_show(show)
    conn = get_connection()
    try:
        opened_moment = get_moment(conn, moment) if moment is not None else None
        if settings.reels and opened_moment is not None and opened_moment["clip_path"]:
            db.keep_reel_draft(conn, opened_moment["id"])
        every_row = _reel_rows(conn, today, show)
        tabs = _reel_tabs(every_row, show)
        rows = [row for row in every_row if dashboard_view.reel_shown(show, row["ready"])]
        opened_compilation = db.get_compilation(conn, compilation) if compilation is not None else None
        if moment is None and compilation is None and rows:
            first = rows[0]
            if first["key"].startswith("c"):
                opened_compilation = db.get_compilation(conn, int(first["key"][1:]))
            else:
                opened_moment = get_moment(conn, int(first["key"]))
        opened = (
            _compilation_reel(opened_compilation["id"])
            if opened_compilation is not None
            else _moment_reel(opened_moment["id"])
            if opened_moment is not None
            else None
        )
        opened_key = None if opened is None else f"c{opened.id}" if opened.compilation else str(opened.id)
        for row in rows:
            row["current"] = row["key"] == opened_key
        view = None
        if settings.reels and opened_compilation is not None:
            view = _compilation_workspace(conn, opened_compilation, today)
        elif settings.reels and opened_moment is not None:
            view = _reel_workspace(conn, opened_moment, today)
        context = _page_context(conn, "reels")
        context.update(
            {
                "reel_list": rows,
                "reel_tabs": tabs,
                "reel_show": show,
                "reel": view,
                "missing": (moment is not None and opened_moment is None)
                or (compilation is not None and opened_compilation is None),
            }
        )
    finally:
        conn.close()
    return templates.TemplateResponse(request, "reels.html", context)


@app.get("/dashboard/reels/{moment_id}", response_class=HTMLResponse)
async def dashboard_reel(request: Request, moment_id: int):
    """One moment's reel as the Reels page shows it, on its own - what the
    page fetches after asking for a step, and while one goes on."""
    if not settings.reels:
        raise HTTPException(status_code=404, detail=REELS_NOT_SET_UP_WORDS)
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        view = _reel_workspace(conn, row, _today())
    finally:
        conn.close()
    return templates.TemplateResponse(request, "_reel_workspace.html", {"reel": view})


@app.get("/dashboard/reels/{moment_id}/chat", response_class=HTMLResponse)
async def dashboard_reel_chat(request: Request, moment_id: int, start: float = 0.0, end: float | None = None):
    """The chat a line of a moment's reel's transcript can be shown as -
    the line from `start` to `end`, in seconds of the moment's file: what
    was written from a while before it to a little after it (see
    reels.CHAT_OFFERED_BEFORE), as chat showed it, each to be picked."""
    if not settings.reels:
        raise HTTPException(status_code=404, detail=REELS_NOT_SET_UP_WORDS)
    end = start if end is None or end < start else end
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        lines = [
            line
            for line in _reel_chat(conn, row)
            if start - reels.CHAT_OFFERED_BEFORE <= line["second"] <= end + reels.CHAT_OFFERED_AFTER
        ]
    finally:
        conn.close()
    for line in lines:
        line["second_words"] = reels.clock(max(line["second"], 0.0))
    return templates.TemplateResponse(
        request, "_reel_chat_pick.html", {"lines": lines, "asset_version": _asset_version()}
    )


@app.get("/dashboard/reels/compilations/{compilation_id}", response_class=HTMLResponse)
async def dashboard_compilation(request: Request, compilation_id: int):
    """A compilation's reel as the Reels page shows it, on its own."""
    if not settings.reels:
        raise HTTPException(status_code=404, detail=REELS_NOT_SET_UP_WORDS)
    conn = get_connection()
    try:
        compilation = db.get_compilation(conn, compilation_id)
        if compilation is None:
            raise HTTPException(status_code=404, detail=f"unknown compilation {compilation_id}")
        view = _compilation_workspace(conn, compilation, _today())
    finally:
        conn.close()
    return templates.TemplateResponse(request, "_reel_workspace.html", {"reel": view})


@app.post("/moments/{moment_id}/reel/forget")
async def forget_reel_draft(moment_id: int):
    """Takes a moment kept to make a reel of later out of the Reels page's
    list. A moment whose reel was asked for stays: that is the reel's."""
    conn = get_connection()
    try:
        if get_moment(conn, moment_id) is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        if get_reel(conn, moment_id) is not None:
            raise HTTPException(status_code=409, detail="This moment's reel was asked for: it stays in the list.")
        db.forget_reel_draft(conn, moment_id)
    finally:
        conn.close()
    return {"moment_id": moment_id, "forgotten": True, "url": dashboard_view.reels_url()}


@app.post("/moments/{moment_id}/reel")
async def ask_for_reel(moment_id: int, request: Request):
    """Sends a moment's file to GitHub and starts its storyboard (see
    reels.py) - anew, where one was made before: from the same transcript
    while the moment's file, and the stretch of it sent, is the one it was
    heard from. Only a stretch of the file is sent where one is posted as
    JSON `start` and `end`, in seconds of the file: cut out of it, nothing
    re-encoded, so it begins on the last frame a cut can begin on at or
    before `start`. A `comment` posted with it goes up for the storyboard to
    go by. Asked again while a step of the reel goes on, nothing more is
    started."""
    if _shutdown_requested:
        raise HTTPException(status_code=409, detail="The service is shutting down.")
    github = _github()
    if github is None:
        raise HTTPException(status_code=409, detail=REELS_NOT_SET_UP_WORDS)
    body = await request.body()
    try:
        asked = json.loads(body) if body.strip() else {}
    except ValueError:
        asked = None
    if not isinstance(asked, dict):
        raise HTTPException(status_code=400, detail="Expected the start and end of the stretch to send as JSON.")
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        row = await _with_clip_length(conn, row)
        if not row["clip_path"] or not (CLIPS_DIR / row["clip_path"]).exists():
            raise HTTPException(status_code=409, detail="The moment has no clip to make a reel of.")
        reel = get_reel(conn, moment_id)
        if reel is None or reel["state"] not in reels.BUSY:
            if (busy := _moment_busy(moment_id)) is not None:
                raise HTTPException(status_code=409, detail=busy)
            try:
                part = reels.part_asked(asked.get("start"), asked.get("end"), _file_length(row))
                comment = reels.comment_asked(asked.get("comment"))
                answers = reels.answers_asked(asked.get("answers"), _file_length(row))
            except ValueError as wrong:
                raise HTTPException(status_code=400, detail=str(wrong)) from None
            clip = CLIPS_DIR / row["clip_path"]
            source = clip
            if part is not None:
                # Where the stretch really begins: on the last frame a cut
                # can begin on, at or before where it was asked to.
                source = _reel_file(moment_id, "part.mp4")
                try:
                    begins, seconds = await asyncio.to_thread(recorder.trim_clip, clip, part[0], part[1], source)
                except Exception:
                    logger.exception("the stretch of moment %d's file to make a reel of could not be cut", moment_id)
                    raise HTTPException(
                        status_code=500, detail="The stretch could not be cut. The server log says why."
                    ) from None
                part = (round(begins, 3), round(begins + seconds, 3))
            for file in _reel_files(moment_id):
                if file != source:
                    file.unlink(missing_ok=True)
            sent = reels.stamp(clip, part)
            keep = reel is not None and reel["heard"] is not None and reel["clip_stamp"] == sent
            transcript = subtitles.read(reel["transcript"]) if keep else None
            edited = keep and bool(reel["transcript_edited"])
            # Of the stretch alone, where only that is sent: none where
            # nothing of it is said in the stretch.
            corrected = None
            if edited and transcript and subtitles.said(transcript):
                corrected = _reel_subtitles(transcript, part) or None
            context = _reel_context(
                conn, row, corrected=corrected is not None, part=part, comment=comment, answers=answers
            )
            fields = {
                "state": reels.SENDING,
                "asked_at": _now_text(),
                "storyboard": None,
                "contact_path": None,
                "variant": None,
                "hook": None,
                "reel_path": None,
                "error": None,
                "subtitles": None,
                "clip_stamp": sent,
                "part_start": part[0] if part else None,
                "part_end": part[1] if part else None,
                "storyboard_comment": comment or None,
                "storyboard_answers": json.dumps(answers, ensure_ascii=False) if answers else None,
                # Of the storyboard before, and of its reel.
                "render_comment": None,
                "render_note": None,
                "feedback": None,
                "feedback_sent": 0,
            }
            if not keep:
                fields.update(transcript=None, heard=None, transcript_edited=0)
            put_reel(conn, moment_id, **fields)
            reel_of = _moment_reel(moment_id)
            _reels_sending.add(reel_of)
            _track_task(
                _send_for_storyboard(
                    github, reel_of, [(reels.CLIP, source)], context, keep_transcript=keep, corrected=corrected
                )
            )
        reel = get_reel(conn, moment_id)
    finally:
        conn.close()
    return {"moment_id": moment_id, "state": reel["state"], "words": reels.state_words(reel["state"], reel["error"])}


# -- compilations: several moments' clips in one reel (see reels.py) -------------


def _compilation_busy(conn, compilation_id: int) -> str | None:
    """Why a compilation's parts can't be changed right now - a step of its
    reel goes on - or None if they can."""
    reel = get_compilation_reel(conn, compilation_id)
    if _compilation_reel(compilation_id) in _reels_sending or (reel is not None and reel["state"] in reels.BUSY):
        return "A step of this compilation's reel goes on. Try again once it is done."
    return None


def _default_part(row) -> tuple[float | None, float | None]:
    """The stretch of a moment's file a compilation takes to begin with: the
    clip the service cut, without the footage around it - or all of the file
    where where that is in it is not known."""
    if not row["clip_duration"]:
        return None, None
    before = row["context_before"] or 0.0
    return round(before, 3), round(before + row["clip_duration"], 3)


def _compilation_standing(conn, compilation_id: int) -> dict:
    parts = db.get_compilation_parts(conn, compilation_id)
    count = len(parts)
    return {
        "compilation_id": compilation_id,
        "parts": count,
        "moments": [part["moment_id"] for part in parts],
        "url": dashboard_view.compilation_url(compilation_id),
        "words": f"In the compilation: {count} clip{'' if count == 1 else 's'}.",
    }


@app.post("/moments/{moment_id}/compilation")
async def add_to_compilation(moment_id: int):
    """Adds a moment's clip to the compilation moments are added to - the
    newest one no reel was asked for yet, made where there is none - as its
    last part: the clip the service cut, without the footage around it,
    which the Reels page can change. Refused for a moment with no clip, one
    the compilation has already, and one more than it can hold."""
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        if not row["clip_path"] or not (CLIPS_DIR / row["clip_path"]).exists():
            raise HTTPException(status_code=409, detail="The moment has no clip to add.")
        row = await _with_clip_length(conn, row)
        compilation = db.get_open_compilation(conn)
        compilation_id = compilation["id"] if compilation is not None else db.add_compilation(conn)
        stored = db.get_compilation_parts(conn, compilation_id)
        parts = [(part["moment_id"], part["part_start"], part["part_end"]) for part in stored]
        if any(part[0] == moment_id for part in parts):
            raise HTTPException(status_code=409, detail="The compilation has this clip already.")
        if len(parts) >= reels.COMPILATION_MOST_PARTS:
            raise HTTPException(
                status_code=409, detail=f"A compilation holds at most {reels.COMPILATION_MOST_PARTS} clips."
            )
        db.set_compilation_parts(conn, compilation_id, [*parts, (moment_id, *_default_part(row))])
        standing = _compilation_standing(conn, compilation_id)
    finally:
        conn.close()
    logger.info("moment %d was added to compilation %d", moment_id, compilation_id)
    return standing


def _parts_asked(conn, posted: object) -> list[tuple[dict, tuple[float, float] | None]]:
    """A compilation's parts as they were posted - a list, in their order,
    each with its `moment_id` and the `start` and `end` of the stretch of its
    moment's file (both left out: all of it) - each as its moment's row and
    its stretch (reels.part_asked). Raises ValueError, in words for the
    page, for a moment that is gone or has no clip, one that is there
    twice, too many parts, or a stretch that cannot be cut."""
    if not isinstance(posted, list):
        raise ValueError("Expected the clips as a list.")
    if len(posted) > reels.COMPILATION_MOST_PARTS:
        raise ValueError(f"A compilation holds at most {reels.COMPILATION_MOST_PARTS} clips.")
    parts, seen = [], set()
    for number, part in enumerate(posted, start=1):
        moment_id = part.get("moment_id") if isinstance(part, dict) else None
        if isinstance(moment_id, bool) or not isinstance(moment_id, int):
            raise ValueError(f"Clip {number}: expected the moment it is of.")
        if moment_id in seen:
            raise ValueError(f"Clip {number}: the compilation has it already.")
        seen.add(moment_id)
        row = get_moment(conn, moment_id)
        if row is None or not row["clip_path"] or not (CLIPS_DIR / row["clip_path"]).exists():
            raise ValueError(f"Clip {number}: its moment is gone, or has no clip.")
        try:
            stretch = reels.part_asked(part.get("start"), part.get("end"), _file_length(row))
        except ValueError as wrong:
            raise ValueError(f"Clip {number}: {wrong}") from None
        parts.append((row, stretch))
    return parts


def _stored_parts(parts) -> list[tuple[int, float | None, float | None]]:
    return [(row["id"], *(stretch or (None, None))) for row, stretch in parts]


@app.post("/compilations/{compilation_id}")
async def save_compilation(compilation_id: int, request: Request):
    """Keeps a compilation as it was put together on the Reels page: what
    ties its clips together (`theme`) and its parts (`parts`, see
    _parts_asked) in their order - either left out, as it is. Not while a
    step of its reel goes on."""
    asked = await _asked_json(request, "the compilation")
    conn = get_connection()
    try:
        if db.get_compilation(conn, compilation_id) is None:
            raise HTTPException(status_code=404, detail=f"unknown compilation {compilation_id}")
        if (busy := _compilation_busy(conn, compilation_id)) is not None:
            raise HTTPException(status_code=409, detail=busy)
        try:
            theme = reels.theme_asked(asked.get("theme")) if "theme" in asked else None
            parts = _parts_asked(conn, asked["parts"]) if "parts" in asked else None
        except ValueError as wrong:
            raise HTTPException(status_code=400, detail=str(wrong)) from None
        if theme is not None:
            db.set_compilation_theme(conn, compilation_id, theme or None)
        if parts is not None:
            db.set_compilation_parts(conn, compilation_id, _stored_parts(parts))
        standing = _compilation_standing(conn, compilation_id)
    finally:
        conn.close()
    return standing


@app.post("/compilations/{compilation_id}/delete")
async def delete_compilation(compilation_id: int):
    """Forgets a compilation, its reel and the files kept of it - not the
    moments it was made of. Not while a step of its reel goes on."""
    conn = get_connection()
    try:
        if db.get_compilation(conn, compilation_id) is None:
            raise HTTPException(status_code=404, detail=f"unknown compilation {compilation_id}")
        if (busy := _compilation_busy(conn, compilation_id)) is not None:
            raise HTTPException(status_code=409, detail=busy)
        for file in _compilation_reel(compilation_id).files():
            file.unlink(missing_ok=True)
        db.delete_compilation(conn, compilation_id)
    finally:
        conn.close()
    logger.info("compilation %d was deleted", compilation_id)
    return {"compilation_id": compilation_id, "deleted": True, "url": dashboard_view.reels_url()}


@app.post("/compilations/{compilation_id}/reel")
async def ask_for_compilation(compilation_id: int, request: Request):
    """Sends a compilation's parts to GitHub and starts its storyboard (see
    reels.py), as a moment's file is sent: posted as JSON with the parts as
    they are now (`parts`, see _parts_asked - kept, in place of those it
    had), what ties them together (`theme`), a `comment` and the `answers`
    to its questions. Each part is the stretch of its moment's file, cut out
    of it with nothing re-encoded; the transcript is kept while every part
    is the stretch of the file it was heard from. Asked again while a step
    of the reel goes on, nothing more is started."""
    if _shutdown_requested:
        raise HTTPException(status_code=409, detail="The service is shutting down.")
    github = _github()
    if github is None:
        raise HTTPException(status_code=409, detail=REELS_NOT_SET_UP_WORDS)
    asked = await _asked_json(request, "the clips")
    reel_of = _compilation_reel(compilation_id)
    conn = get_connection()
    try:
        compilation = db.get_compilation(conn, compilation_id)
        if compilation is None:
            raise HTTPException(status_code=404, detail=f"unknown compilation {compilation_id}")
        reel = reel_of.get(conn)
        if _compilation_busy(conn, compilation_id) is None:
            try:
                theme = reels.theme_asked(asked.get("theme", compilation["theme"]))
                if "parts" in asked:
                    parts = _parts_asked(conn, asked["parts"])
                else:
                    stored = db.get_compilation_parts(conn, compilation_id)
                    parts = _parts_asked(
                        conn,
                        [
                            {"moment_id": part["moment_id"], "start": part["part_start"], "end": part["part_end"]}
                            for part in stored
                        ],
                    )
                comment = reels.comment_asked(asked.get("comment"))
                answers = reels.answers_asked(asked.get("answers"), None, reels.COMPILATION_ANSWER_CHOICES)
            except ValueError as wrong:
                raise HTTPException(status_code=400, detail=str(wrong)) from None
            db.set_compilation_theme(conn, compilation_id, theme or None)
            db.set_compilation_parts(conn, compilation_id, _stored_parts(parts))
            if len(parts) < reels.COMPILATION_LEAST_PARTS:
                raise HTTPException(
                    status_code=409,
                    detail=f"A compilation is made of at least {reels.COMPILATION_LEAST_PARTS} clips. "
                    "Add them from the review page.",
                )
            # Each part cut out of its moment's file: where it really begins
            # is on the last frame a cut can begin on, at or before where it
            # was asked to.
            clips, cut = [], []
            for number, (row, stretch) in enumerate(parts, start=1):
                row = await _with_clip_length(conn, row)
                file = CLIPS_DIR / row["clip_path"]
                where = reel_of.file(reels.part_name(number))
                start, end = stretch or (0.0, _file_length(row) or recorder.probe_duration(file) or 0.0)
                try:
                    begins, seconds = await asyncio.to_thread(recorder.trim_clip, file, start, end, where)
                except Exception:
                    for _, made in clips:
                        made.unlink(missing_ok=True)
                    logger.exception("clip %d of compilation %d could not be cut", number, compilation_id)
                    raise HTTPException(
                        status_code=500, detail=f"Clip {number} could not be cut. The server log says why."
                    ) from None
                clips.append((reels.part_name(number), where))
                # Where it ends: as asked - the cut may run a frame or two past
                # it - so that the same stretch asked again is the same.
                cut.append((row, (round(begins, 3), round(min(end, begins + seconds), 3))))
            sent = "|".join(f"{row['id']}={reels.stamp(CLIPS_DIR / row['clip_path'], part)}" for row, part in cut)
            keep = reel is not None and reel["heard"] is not None and reel["clip_stamp"] == sent
            transcript = subtitles.read(reel["transcript"]) if keep else None
            edited = keep and bool(reel["transcript_edited"])
            corrected = None
            if edited and transcript and subtitles.said(transcript):
                corrected = _reel_subtitles(transcript, None) or None
            context = reels.compilation_context(
                compilation_id=compilation_id,
                theme=theme,
                parts=[_part_context(conn, row, part) for row, part in cut],
                transcript_corrected=corrected is not None,
                comment=comment,
                answers=answers,
            )
            db.set_compilation_parts(conn, compilation_id, _stored_parts(cut))
            fields = {
                "state": reels.SENDING,
                "asked_at": _now_text(),
                "storyboard": None,
                "contact_path": None,
                "variant": None,
                "hook": None,
                "reel_path": None,
                "error": None,
                "subtitles": None,
                "clip_stamp": sent,
                "storyboard_comment": comment or None,
                "storyboard_answers": json.dumps(answers, ensure_ascii=False) if answers else None,
                "render_comment": None,
                "render_note": None,
                "feedback": None,
                "feedback_sent": 0,
            }
            if not keep:
                fields.update(transcript=None, heard=None, transcript_edited=0, joined=None)
                reel_of.file(reels.CLIP).unlink(missing_ok=True)
            for name in ("contact.jpg", "reel.mp4"):
                reel_of.file(name).unlink(missing_ok=True)
            reel_of.put(conn, **fields)
            _reels_sending.add(reel_of)
            _track_task(
                _send_for_storyboard(github, reel_of, clips, context, keep_transcript=keep, corrected=corrected)
            )
        reel = reel_of.get(conn)
    finally:
        conn.close()
    return {
        "compilation_id": compilation_id,
        "state": reel["state"],
        "words": reels.state_words(reel["state"], reel["error"], several=True),
    }


def _part_context(conn, row, part: tuple[float, float]) -> dict:
    """What goes up of one part of a compilation: its moment's context, as a
    moment's goes up (see reels.context), of the stretch of its file that
    goes up - without what is the compilation's own."""
    whole = _reel_context(conn, row, part=part)
    return {
        name: whole[name]
        for name in ("moment_id", "streamer", "platform", "credit", "title", "notes", "rating", "clip", "peak", "chat")
    }


def _unknown(reel_of: ReelOf) -> HTTPException:
    return HTTPException(status_code=404, detail=f"unknown {reel_of}")


def _reel_length(conn, reel_of: ReelOf, reel) -> float | None:
    """How long the file a reel's times are of runs: the moment's file, or
    the clip a compilation's parts were joined into - where that is known."""
    if reel_of.compilation:
        joined = reels.joined_read(reel["joined"] if reel is not None else None)
        return joined[-1][1] if joined else None
    row = get_moment(conn, reel_of.id)
    return _file_length(row) if row is not None else None


def _reel_subject(conn, reel_of: ReelOf):
    """The moment, or the compilation, a reel is of - None where it is gone."""
    return db.get_compilation(conn, reel_of.id) if reel_of.compilation else get_moment(conn, reel_of.id)


async def _asked_json(request: Request, what: str) -> dict:
    try:
        asked = await request.json()
    except ValueError:
        asked = None
    if not isinstance(asked, dict):
        raise HTTPException(status_code=400, detail=f"Expected {what} as JSON.")
    return asked


@app.post("/moments/{moment_id}/reel/transcript")
async def save_reel_transcript(moment_id: int, request: Request):
    """Keeps a reel's transcript as it was put right on the Reels page -
    posted as JSON `lines`, each with its `start` and `end` in seconds of the
    moment's file and its `text` (see reels.checked_transcript), `keep`
    true where the line has to be in the reel and `cut` true where it is to
    be cut out of it (see reels.marks_asked). The reel's subtitles are made
    of it from then on, a new storyboard goes by it, and a render keeps the
    lines ticked in the reel and leaves out those marked to be cut out."""
    return await _save_reel_transcript(_moment_reel(moment_id), request)


@app.post("/compilations/{compilation_id}/reel/transcript")
async def save_compilation_transcript(compilation_id: int, request: Request):
    """A compilation's reel's transcript put right, as a moment's is - in
    seconds of the clip its parts were joined into."""
    return await _save_reel_transcript(_compilation_reel(compilation_id), request)


async def _save_reel_transcript(reel_of: ReelOf, request: Request) -> dict:
    asked = await _asked_json(request, "the transcript's lines")
    conn = get_connection()
    try:
        if _reel_subject(conn, reel_of) is None:
            raise _unknown(reel_of)
        reel = reel_of.get(conn)
        if reel is None or reel["transcript"] is None:
            raise HTTPException(status_code=409, detail="The reel has no transcript yet: it comes with its storyboard.")
        if reel["state"] in REEL_TRANSCRIPT_COMING:
            raise HTTPException(
                status_code=409, detail="A new storyboard is being made, and a transcript with it. Try again then."
            )
        length = _reel_length(conn, reel_of, reel)
        try:
            lines = reels.checked_transcript(asked.get("lines"), length)
            kept, cut = reels.marks_asked(asked.get("lines"), length)
            chats = reels.chats_asked(asked.get("lines"), length)
        except ValueError as wrong:
            raise HTTPException(status_code=400, detail=str(wrong)) from None
        if chats and reel_of.compilation:
            raise HTTPException(status_code=400, detail="A compilation's lines cannot be shown as chat yet.")
        reel_of.put(
            conn,
            transcript=subtitles.stored(lines),
            transcript_edited=1,
            kept_lines=reels.marked_stored(kept),
            cut_lines=reels.marked_stored(cut),
            chat_lines=reels.chats_stored(chats),
        )
    finally:
        conn.close()
    logger.info(
        "the transcript of the reel of %s was put right: %d lines, %d to be in the reel, %d to be cut out,"
        " %d shown as chat",
        reel_of,
        len(lines),
        len(kept),
        len(cut),
        len(chats),
    )
    return {
        f"{reel_of.kind}_id": reel_of.id,
        "lines": len(lines),
        "kept": len(kept),
        "cut": len(cut),
        "chat": len(chats),
    }


@app.post("/moments/{moment_id}/reel/render")
async def render_reel(moment_id: int, request: Request):
    """Renders a moment's reel with a variant of its storyboard and a hook -
    the storyboard's (by its id) or words of one's own, or none at all
    where `no_hook` is true (nothing at the top of the reel) - and its subtitles
    as the variant has them, or with them or without them: posted as JSON
    `variant`, `hook` and `subtitles` ("auto", "on" or "off"; "auto" left
    out), and a `comment` on what to change in the variant, which Claude
    reworks it by before it is rendered. In place of a variant ("" for
    none), `variant_own` describes one of one's own, which Claude builds
    before it is rendered. The subtitles are made of the reel's transcript,
    and its lines ticked to be in the reel go along for Claude to keep in
    it. Again with another choice once one is there - a new reel, so the
    feedback on the one before is done with."""
    return await _render_reel(_moment_reel(moment_id), request)


@app.post("/compilations/{compilation_id}/reel/render")
async def render_compilation(compilation_id: int, request: Request):
    """Renders a compilation's reel, as a moment's is rendered."""
    return await _render_reel(_compilation_reel(compilation_id), request)


async def _render_reel(reel_of: ReelOf, request: Request) -> dict:
    if _shutdown_requested:
        raise HTTPException(status_code=409, detail="The service is shutting down.")
    github = _github()
    if github is None:
        raise HTTPException(status_code=409, detail=REELS_NOT_SET_UP_WORDS)
    try:
        asked = await request.json()
    except ValueError:
        asked = None
    if not isinstance(asked, dict) or not all(isinstance(asked.get(name), str) for name in ("variant", "hook")):
        raise HTTPException(status_code=400, detail="Expected variant and hook as JSON.")
    # Asked for with no hook at all: the hook's words are then not looked at.
    no_hook = asked.get("no_hook", False)
    if not isinstance(no_hook, bool):
        raise HTTPException(status_code=400, detail="Expected no_hook as true or false.")
    choice = asked.get("subtitles", reels.SUBTITLES_AS_THE_VARIANT)
    if choice not in reels.SUBTITLE_CHOICES:
        raise HTTPException(status_code=400, detail="Subtitles are auto, on or off.")
    try:
        comment = reels.comment_asked(asked.get("comment"))
        own = reels.comment_asked(asked.get("variant_own"))
    except ValueError as wrong:
        raise HTTPException(status_code=400, detail=str(wrong)) from None
    conn = get_connection()
    try:
        if _reel_subject(conn, reel_of) is None:
            raise _unknown(reel_of)
        reel = reel_of.get(conn)
        storyboard = _stored_storyboard(reel)
        if storyboard is None:
            raise HTTPException(
                status_code=409, detail=f"The {reel_of.kind} has no storyboard to render a reel from yet."
            )
        if reel["state"] in reels.BUSY:
            raise HTTPException(status_code=409, detail=reels.state_words(reel["state"]))
        try:
            _start_render(
                github,
                conn,
                reel_of,
                reel,
                storyboard,
                asked["variant"],
                None if no_hook else asked["hook"],
                choice,
                comment,
                own,
            )
        except ValueError as wrong:
            raise HTTPException(status_code=400, detail=str(wrong)) from None
    finally:
        conn.close()
    return {f"{reel_of.kind}_id": reel_of.id, "state": reels.RENDERING, "words": reels.state_words(reels.RENDERING)}


def _start_render(
    github: reels.GitHub,
    conn,
    reel_of: ReelOf,
    reel,
    storyboard: dict,
    variant_asked: str,
    hook_asked: str | None,
    choice: str,
    comment: str = "",
    own: str = "",
) -> None:
    """Stores that a reel is being rendered with a variant of its
    storyboard - or one of one's own (`own`, where no variant is asked
    for), built on the one the storyboard recommends - and a hook (none
    at all where `hook_asked` is None: reels.NO_HOOK), and
    starts the render (see render_reel) - asked for on the page, or straight
    away where the answers to the questions asked for that. Raises
    ValueError, in words for the page, for neither, a variant or a hook the
    storyboard has not, or subtitles where nothing is said."""
    if variant_asked.strip():
        variant, own = reels.chosen_variant(storyboard, variant_asked), ""
    elif own:
        variant = reels.recommended(storyboard)[0]
    else:
        raise ValueError("Choose a variant, or describe your own.")
    hook = reels.NO_HOOK if hook_asked is None else reels.chosen_hook(storyboard, hook_asked)
    # A reel from before transcripts were kept goes by what the release has.
    transcript = subtitles.read(reel["transcript"])
    said = None
    if transcript is not None:
        # Of the stretch that was sent alone, where only that was.
        if subtitles.said(transcript) and (cues := _reel_subtitles(transcript, _reel_part(reel))):
            said = cues
        elif choice == reels.WITH_SUBTITLES:
            raise ValueError("The transcript is empty: there is nothing to subtitle.")
        else:
            choice = reels.WITHOUT_SUBTITLES
    unsaid = transcript is not None and said is None
    keep = reels.marked_lines(transcript or [], reels.marked_read(reel["kept_lines"]), _reel_part(reel))
    cut = reels.marked_lines(transcript or [], reels.marked_read(reel["cut_lines"]), _reel_part(reel))
    chat_page, chat_times = None, []
    chosen = reels.chats_read(reel["chat_lines"])
    if chosen and transcript and not reel_of.compilation and (row := get_moment(conn, reel_of.id)) is not None:
        chat_page, chat_times = _reel_chat_cards(conn, row, transcript, chosen, _reel_part(reel))
    reel_of.put(
        conn,
        state=reels.RENDERING,
        asked_at=_now_text(),
        variant=variant,
        variant_own=own or None,
        hook=hook,
        subtitles=choice,
        render_comment=comment or None,
        render_note=None,
        feedback=None,
        feedback_sent=0,
        error=None,
    )
    _track_task(
        _send_for_render(
            github, reel_of, variant, hook, choice, said, unsaid, comment, own, keep, cut, chat_page, chat_times
        )
    )


async def _send_feedback(github: reels.GitHub, reel_of: ReelOf, record: dict) -> None:
    """Puts feedback on a reel into its release and starts the feedback
    workflow, which records it in the repository (see reels.py). Raises
    reels.GitHubTrouble."""
    release_tag = reel_of.tag
    release = await github.release(release_tag)
    if release is None:
        raise reels.GitHubTrouble(f"The {reel_of.kind}'s release is gone from GitHub.")
    await github.upload(release, reels.FEEDBACK, data=json.dumps(record, ensure_ascii=False, indent=1).encode())
    await github.dispatch("feedback", {"tag": release_tag})


@app.post("/moments/{moment_id}/reel/feedback")
async def give_reel_feedback(moment_id: int, request: Request):
    """Keeps feedback on a moment's reel once it is back - posted as JSON
    `feedback` - and sends it to GitHub with what the reel was made of and
    with, where the feedback workflow records it for later storyboards to
    go by (see reels.py). Sent again, it takes the place of what was sent of
    the same reel. Kept here even where GitHub does not take it (502), to be
    sent again."""
    return await _give_reel_feedback(_moment_reel(moment_id), request)


@app.post("/compilations/{compilation_id}/reel/feedback")
async def give_compilation_feedback(compilation_id: int, request: Request):
    """Feedback on a compilation's reel, as on a moment's."""
    return await _give_reel_feedback(_compilation_reel(compilation_id), request)


async def _give_reel_feedback(reel_of: ReelOf, request: Request) -> dict:
    if _shutdown_requested:
        raise HTTPException(status_code=409, detail="The service is shutting down.")
    github = _github()
    if github is None:
        raise HTTPException(status_code=409, detail=REELS_NOT_SET_UP_WORDS)
    asked = await _asked_json(request, "the feedback")
    try:
        words = reels.comment_asked(asked.get("feedback"))
    except ValueError as wrong:
        raise HTTPException(status_code=400, detail=str(wrong)) from None
    if not words:
        raise HTTPException(status_code=400, detail="Write what you think of the reel first.")
    conn = get_connection()
    try:
        subject = _reel_subject(conn, reel_of)
        if subject is None:
            raise _unknown(reel_of)
        reel = reel_of.get(conn)
        if reel is None or reel["state"] != reels.DONE or not reel["reel_path"]:
            raise HTTPException(status_code=409, detail="There is no reel to give feedback on yet.")
        if reel_of.compilation:
            parts = db.get_compilation_parts(conn, reel_of.id)
            channel = parts[0]["channel_slug"] if parts else ""
            title = subject["theme"]
        else:
            channel, title = subject["channel_slug"], subject["title"]
        reel_of.put(conn, feedback=words, feedback_sent=0)
        record = reels.feedback(
            moment_id=None if reel_of.compilation else reel_of.id,
            compilation_id=reel_of.id if reel_of.compilation else None,
            channel=channel,
            title=title,
            storyboard=_stored_storyboard(reel),
            storyboard_comment=reel["storyboard_comment"],
            variant=reel["variant"],
            variant_own=reel["variant_own"],
            hook=reel["hook"],
            subtitles_asked=reel["subtitles"],
            render_comment=reel["render_comment"],
            render_note=reel["render_note"],
            rendered_at=reel["asked_at"],
            words=words,
        )
    finally:
        conn.close()
    try:
        await _send_feedback(github, reel_of, record)
    except reels.GitHubTrouble as trouble:
        logger.warning("the feedback on the reel of %s did not reach GitHub: %s", reel_of, trouble)
        raise HTTPException(status_code=502, detail=f"Kept here, but not sent: {trouble}") from None
    conn = get_connection()
    try:
        # Unless another reel was asked for meanwhile, or other words kept.
        reel = reel_of.get(conn)
        if reel is not None and reel["asked_at"] == record["rendered_at"] and reel["feedback"] == words:
            reel_of.put(conn, feedback_sent=1)
    finally:
        conn.close()
    logger.info("feedback on the reel of %s was sent", reel_of)
    return {f"{reel_of.kind}_id": reel_of.id, "sent": True}


@app.get("/moments/{moment_id}/vod")
async def moment_vod(moment_id: int):
    """Where the page plays a moment that has no clip from its stream's VOD:
    the VOD's playlist (`source`), how many seconds into it the moment's clip
    would begin (`lead`) - framed as the channel's clips are framed now, as
    the strip under it is - and how far into the clip to start (`start`):
    where the link to the VOD on its platform starts. Only of a moment of a
    platform the page plays VODs of (VOD_PLAYED_HERE); Twitch's playlist is
    one the service fetches for the page (VOD_RELAYED). Asks the platform
    each time: a VOD can be kept for subscribers once its stream is over,
    and a stream that is on reaches further every few seconds."""
    conn = get_connection()
    try:
        row = get_moment(conn, moment_id)
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
    if row["clip_path"]:
        raise HTTPException(status_code=409, detail="The moment has its clip already.")
    platform = platforms.platform_of(row["channel_slug"])
    if platform not in VOD_PLAYED_HERE:
        title = platforms.TITLES.get(platform, platform)
        raise HTTPException(status_code=409, detail=f"{title} does not let its VODs be played on this page.")
    clip_from = _tuning_now(row["broadcaster_user_id"]).clip_span(*_moment_window(row))[0]
    try:
        vod, lead = await _vod_place(row["channel_slug"], clip_from)
    except (NoVod, vod_footage.FootageError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {
        "moment_id": moment_id,
        "source": vod_relay.address(vod.master) if platform in VOD_RELAYED else vod.master,
        "lead": round(lead, 3),
        # Played from a little into the clip, as the link to its page is.
        "start": platforms.WATCH_LATER_SECONDS,
    }


@app.get(vod_relay.ROUTE)
async def vod_relay_get(u: str = "", s: str = ""):
    """A VOD's playlist or footage fetched for the review page's player,
    from a host that keeps a page elsewhere from fetching it (see
    vod_relay.py). Only an address the service handed out is fetched."""
    if not u or not vod_relay.signed(u, s):
        raise HTTPException(status_code=403, detail="Not an address the service handed out.")
    try:
        fetched = await asyncio.to_thread(vod_relay.fetch, u)
    except vod_relay.RelayError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    # A playlist of a stream that is on changes; footage does not.
    headers = {"Cache-Control": "no-store" if fetched.playlist else "private, max-age=3600"}
    return Response(fetched.body, media_type=fetched.media_type, headers=headers)


@app.post("/moments/{moment_id}/stream_type")
async def set_moment_stream_type(moment_id: int, value: str = ""):
    valid_values = {v for v, _ in STREAM_TYPES}
    if value and value not in valid_values:
        raise HTTPException(status_code=400, detail=f"value must be one of {sorted(valid_values)}, or empty to clear")

    conn = get_connection()
    try:
        update_moment_stream_type(conn, moment_id, value or None)
    finally:
        conn.close()
    return {"moment_id": moment_id, "stream_type": value or None}


@app.post("/moments/{moment_id}/moment_type")
async def set_moment_moment_type(moment_id: int, value: str = ""):
    valid_values = {v for v, _ in MOMENT_TYPES}
    if value and value not in valid_values:
        raise HTTPException(status_code=400, detail=f"value must be one of {sorted(valid_values)}, or empty to clear")

    conn = get_connection()
    try:
        update_moment_type(conn, moment_id, value or None)
    finally:
        conn.close()
    return {"moment_id": moment_id, "moment_type": value or None}


@app.post("/moments/{moment_id}/title")
async def set_moment_title(moment_id: int, request: Request):
    """Names a moment; an empty name takes the name away again."""
    data = await request.json()
    title = " ".join((data.get("title") or "").split())[:MOMENT_TITLE_MAX_LENGTH]

    conn = get_connection()
    try:
        update_moment_title(conn, moment_id, title or None)
    finally:
        conn.close()
    return {"moment_id": moment_id, "title": title or None}


@app.post("/moments/{moment_id}/tags")
async def add_tag(moment_id: int, request: Request):
    """Gives a moment a tag of one's own (`tag`, kept as
    dashboard_view.tag_name has it); answers with every tag it has now, and
    the tags given last it does not have (`quick`, see _quick_tags)."""
    data = await request.json()
    tag = dashboard_view.tag_name(str(data.get("tag") or ""))
    if not tag:
        raise HTTPException(status_code=400, detail="A tag needs a word in it.")

    conn = get_connection()
    try:
        if get_moment(conn, moment_id) is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        tags = get_moment_tags(conn, moment_id)
        if tag not in tags and len(tags) >= dashboard_view.TAGS_PER_MOMENT:
            raise HTTPException(
                status_code=400, detail=f"A moment can have {dashboard_view.TAGS_PER_MOMENT} tags at the most."
            )
        add_moment_tag(conn, moment_id, tag)
        tags, quick = get_moment_tags(conn, moment_id), _quick_tags(conn, moment_id)
    finally:
        conn.close()
    return {"moment_id": moment_id, "tag": tag, "tags": tags, "quick": quick}


@app.post("/moments/{moment_id}/tags/remove")
async def remove_tag(moment_id: int, request: Request):
    """Takes a tag away from a moment; answers with the tags it has left,
    and the tags given last it does not have (`quick`)."""
    data = await request.json()
    tag = dashboard_view.tag_name(str(data.get("tag") or ""))

    conn = get_connection()
    try:
        if get_moment(conn, moment_id) is None:
            raise HTTPException(status_code=404, detail=f"unknown moment {moment_id}")
        remove_moment_tag(conn, moment_id, tag)
        tags, quick = get_moment_tags(conn, moment_id), _quick_tags(conn, moment_id)
    finally:
        conn.close()
    return {"moment_id": moment_id, "tags": tags, "quick": quick}


@app.post("/moments/{moment_id}/notes")
async def set_moment_notes(moment_id: int, request: Request):
    data = await request.json()
    notes = (data.get("notes") or "").strip()

    conn = get_connection()
    try:
        update_moment_notes(conn, moment_id, notes or None)
    finally:
        conn.close()
    return {"moment_id": moment_id, "notes": notes or None}


@app.post("/settings/{name}")
async def set_setting(name: str, enabled: int = 1):
    if name not in SETTING_KEYS:
        raise HTTPException(status_code=404, detail=f"unknown setting {name!r}")
    key = SETTING_KEYS[name]
    value = bool(enabled)

    conn = get_connection()
    try:
        set_flag(conn, key, value)
    finally:
        conn.close()
    _flags[key] = value
    logger.info("setting %s -> %s", key, "on" if value else "off")
    return {"setting": name, "enabled": value}


# Where Kick sends the browser back to once the bot's account has signed in:
# the redirect URL the Kick app has (see config.DEFAULT_KICK_REDIRECT_URI).
KICK_SIGNED_IN_PATH = "/bot/kick/signed_in"
KICK_SIGN_IN_PATH = "/bot/kick/sign_in"


@app.get(KICK_SIGN_IN_PATH)
async def sign_in_kick_bot():
    """Sends the browser to Kick, for the account the bot is to write in
    Kick's chat as to sign in (see kick_auth.py). Kick sends it back to
    KICK_SIGNED_IN_PATH."""
    now = time.monotonic()
    for state, started in list(_kick_sign_ins.items()):
        if started.gone_by(now):
            del _kick_sign_ins[state]
    address, sign_in = kick_auth.start_sign_in(settings.kick_client_id, settings.kick_redirect_uri)
    _kick_sign_ins[sign_in.state] = sign_in
    logger.info("bot: an account is signing in on Kick")
    return RedirectResponse(address, status_code=303)


@app.get(KICK_SIGNED_IN_PATH, response_class=HTMLResponse)
async def kick_bot_signed_in(
    request: Request, code: str = "", state: str = "", error: str = "", error_description: str = ""
):
    """Where Kick sends the browser back to once the account has signed in -
    or has not, which the page says. The tokens Kick hands out for the code
    are kept, and the bot writes in Kick's chat as that account from then
    on."""
    sign_in = _kick_sign_ins.pop(state, None)
    account = why = None
    if sign_in is None or sign_in.gone_by(time.monotonic()):
        why = "This sign-in was not started here, or it took too long. Start it again."
    elif error:
        why = f"Kick did not sign the account in ({error_description or error})."
    elif not code:
        why = "Kick sent no code back."
    else:
        try:
            token = await kick_auth.finish_sign_in(
                settings.kick_client_id, settings.kick_client_secret, settings.kick_redirect_uri, sign_in, code
            )
        except kick_auth.SignInNeeded as refused:
            why = str(refused)
        except httpx.HTTPError as failed:
            logger.warning("bot: Kick could not be asked to sign the account in", exc_info=True)
            why = f"Kick could not be asked ({type(failed).__name__}). Try again."
        else:
            _kick_bot_tokens().keep(token)
            account = token.login
    if account:
        logger.info("bot: signed in on Kick as %s", account)
    else:
        logger.warning("bot: signing in on Kick failed: %s", why)
    conn = get_connection()
    try:
        context = _page_context(conn, "health")
    finally:
        conn.close()
    context.update({"account": account, "why": why, "sign_in_url": KICK_SIGN_IN_PATH})
    return templates.TemplateResponse(request, "signed_in.html", context, status_code=200 if account else 400)


@app.post("/subscriptions/check")
async def check_subscriptions():
    """Checks Kick's chat subscriptions now rather than at the next round,
    and subscribes what is missing - the button on the Health page."""
    if _subscription_check_running:
        raise HTTPException(status_code=409, detail="A check is under way already.")
    logger.info("chat subscriptions checked from the dashboard")
    await _ensure_chat_subscriptions(report_all_present=False)
    return {"status": "checked"}


@app.post("/notifications/test")
async def test_notifications():
    """Sends a note everywhere notifications go, whatever the switches say -
    the button on the Health page - and says to how many of them it went.
    The Health page says why not, where it did not."""
    notes = _notes()
    if not notes.destinations:
        raise HTTPException(status_code=409, detail="Notifications go nowhere: the Settings page sets up none.")
    logger.info("a test notification was asked for from the dashboard")
    sent = await notes.notify(notify.test_note(link=_link("/dashboard/health")))
    return {"sent": sent, "of": len(notes.destinations)}


async def _json_object(request: Request) -> dict:
    """A request's JSON, where it is an object; an empty one otherwise."""
    try:
        asked = await request.json()
    except ValueError:
        return {}
    return asked if isinstance(asked, dict) else {}


@app.post("/notifications/setup")
async def set_notifications(request: Request):
    """Saves where notifications go and which kinds go out - the Settings
    page's Notifications tab: `setup`, the fields of notify.Setup by name (a
    secret left out stays as it is; an empty value says there is none), and
    `kinds`, each kind's switch by name (NOTIFY_SETTINGS). A value that is
    what .env has goes back to following .env. It holds at once: the next
    note goes by it."""
    global _notifier
    asked = await _json_object(request)
    setup, kinds = asked.get("setup", {}), asked.get("kinds", {})
    names = {name for name, _label in NOTIFY_SETTINGS}
    if (
        not isinstance(setup, dict)
        or not isinstance(kinds, dict)
        or not all(name in notify.SETUP_LABELS and isinstance(value, str) for name, value in setup.items())
        or not all(name in names and isinstance(value, bool) for name, value in kinds.items())
    ):
        raise HTTPException(status_code=400, detail="expected where notifications go and which kinds, as JSON")

    env = _env_setup()
    conn = get_connection()
    try:
        saved = get_notify_setup(conn)
        for name, value in setup.items():
            if value.strip() == getattr(env, name):
                saved.pop(name, None)
            else:
                saved[name] = value.strip()
        try:
            notify.check_setup(notify.in_force(env, saved))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
        replace_notify_setup(conn, saved)
        for name, value in kinds.items():
            set_flag(conn, SETTING_KEYS[name], value)
            _flags[SETTING_KEYS[name]] = value
    finally:
        conn.close()
    _notifier = None
    going = [destination.name for destination in _notes().destinations]
    logger.info(
        "notifications set up from the dashboard -> %s", dashboard_view.list_words(going) if going else "nowhere"
    )
    return {"destinations": going}


@app.post("/notifications/telegram/chats")
async def find_telegram_chats(request: Request):
    """The chats that wrote to a Telegram bot lately, for the Settings page
    to pick the one notes go to (see notify.telegram_chats): the bot of the
    token given (`token`), or of the one in force, asked through the Bot API
    server given (`api_url`) or the one in force."""
    asked = await _json_object(request)
    _notes()
    token = asked.get("token") if isinstance(asked.get("token"), str) else ""
    token = token.strip() or _note_setup.telegram_bot_token
    api_url = asked.get("api_url")
    api_url = api_url.strip() if isinstance(api_url, str) else _note_setup.telegram_api_url
    token_label, server_label = notify.SETUP_LABELS["telegram_bot_token"], notify.SETUP_LABELS["telegram_api_url"]
    if not token:
        raise HTTPException(status_code=400, detail=f'"{token_label}" is needed first: @BotFather has it.')
    if not notify.TELEGRAM_TOKEN_SHAPE.fullmatch(token):
        raise HTTPException(status_code=400, detail=f"\"{token_label}\" is not a bot's token.")
    if api_url and not notify.WEB_ADDRESS.fullmatch(api_url):
        raise HTTPException(status_code=400, detail=f'"{server_label}" is not a web address.')
    try:
        bot = await notify.telegram_bot(token, api_url)
        chats = await notify.telegram_chats(token, api_url)
    except notify.CannotSend as e:
        raise HTTPException(status_code=502, detail=str(e)) from None
    return {"bot": bot, "chats": [{"id": str(chat.id), "kind": chat.kind, "name": chat.name} for chat in chats]}


@app.post("/shutdown")
async def shutdown():
    global _shutdown_requested, _shutdown_task
    if _shutdown_requested:
        pending = len(_moment_sessions) + len(_background_tasks)
        return {"status": "already shutting down", "pending_work_count": pending}
    _shutdown_requested = True
    # Chat stops being taken in right now, so a stream that is being kept
    # whole ends here too. Making its file is one of the things waited for.
    for slug in recording_manager.stream_recordings():
        _end_stream_recording(slug, stream_recording.SHUTDOWN)
    pending = len(_moment_sessions) + len(_background_tasks)
    logger.info(
        "shutdown requested from dashboard - watching stopped, waiting on %d pending item(s) before exiting",
        pending,
    )
    _shutdown_task = asyncio.create_task(_shutdown_when_idle())
    return {"status": "shutting down", "pending_work_count": pending}


@app.post("/channels")
async def add_channel(slug: str):
    """Puts a channel on the watchlist: `slug` is what was typed - a Kick
    channel's name, a link to a channel's page, `login@twitch`,
    `handle@youtube`, `handle@tiktok`."""
    slug = slug.strip()
    if not slug:
        raise HTTPException(status_code=400, detail="slug must not be empty")
    try:
        result = await add_to_watchlist(slug)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except twitch_client.NotSetUp as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 400:
            # Kick's API returns 400, not an empty result, for an unknown slug.
            raise HTTPException(status_code=404, detail=f"no such Kick channel: {slug!r}") from e
        logger.exception("failed to add %s to the watchlist", slug)
        raise HTTPException(status_code=502, detail=f"could not add {slug!r} - see server log") from e
    except Exception as e:
        logger.exception("failed to add %s to the watchlist", slug)
        raise HTTPException(status_code=502, detail=f"could not add {slug!r} - see server log") from e
    logger.info(
        "added %s to the watchlist (broadcaster_user_id=%s, %d emote keyword(s))",
        result["slug"], result["broadcaster_user_id"], result["emote_count"],
    )
    return result


# How long setting a channel to be tracked for moments waits for its
# platform to say what it lists of the channel's VODs before saying nothing.
VOD_TROUBLE_SECONDS = 10
# How often the platforms are asked what they list of the watched channels'
# VODs, and how long what was seen of a channel's is taken to hold - a
# channel keeps its VODs as it did, as a rule, for months.
VOD_ACCESS_CHECK_SECONDS = 3600
VOD_ACCESS_FRESH = timedelta(days=1)


def _keep_vod_access(broadcaster_user_id: int, access: str, at: datetime | None = None) -> None:
    conn = get_connection()
    try:
        set_vod_access(conn, broadcaster_user_id, access, at or datetime.now(timezone.utc))
    finally:
        conn.close()


async def _look_at_vod_access(now: datetime | None = None) -> None:
    """Asks the platform of each channel on the watchlist that keeps VODs
    what it lists of them once a stream is over (streams.vod_access) - where
    what was seen of the channel's is older than VOD_ACCESS_FRESH, or nothing
    was - and keeps it: the Channels page says where that stands in the way
    of footage being had from them afterwards. A channel its platform could
    not be asked about keeps what was seen before, and is asked again the
    next time."""
    now = now or datetime.now(timezone.utc)
    conn = get_connection()
    try:
        due = [
            (row["broadcaster_user_id"], row["slug"], row["vod_access"])
            for row in get_streamers(conn)
            if row["platform"] in platforms.KEEP_VODS
            and (row["vod_access_at"] is None or now - datetime.fromisoformat(row["vod_access_at"]) >= VOD_ACCESS_FRESH)
        ]
    finally:
        conn.close()
    for broadcaster_user_id, slug, before in due:
        try:
            access = await asyncio.wait_for(streams.vod_access(slug), VOD_TROUBLE_SECONDS)
        except Exception:
            logger.warning("[%s] what its platform keeps of its VODs could not be asked", slug, exc_info=True)
            continue
        if access is None:
            continue
        _keep_vod_access(broadcaster_user_id, access, now)
        if access != before:
            logger.info("[%s] VODs once a stream is over: %s", slug, access)


async def _keep_knowing_vod_access() -> None:
    while True:
        try:
            await _look_at_vod_access()
        except Exception:
            logger.exception("could not ask what the platforms keep of the channels' VODs")
        await asyncio.sleep(VOD_ACCESS_CHECK_SECONDS)


@app.post("/channels/{slug}/tracking")
async def set_channel_tracking(slug: str, what: str):
    """Sets what a channel is tracked for (dashboard_view.TRACKING_*):
    clips, cut from its stream as they are found, or moments, told of and
    their clips cut from the stream's VOD when asked for - which only a
    platform that keeps a VOD of a stream once it is over can have - its
    chat alone - kept, and judged by nothing - or nothing. A recording of
    its stream keeps its chat whatever this says. Set to moments, it says
    (`said`) what its platform lists of the channel's VODs that would keep a
    clip from being cut afterwards, where it lists anything - and keeps what
    it lists, as _look_at_vod_access does."""
    if what not in dict(dashboard_view.TRACKING_CHOICES):
        raise HTTPException(status_code=400, detail=f"unknown tracking {what!r}")
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown channel {slug!r}")
        title = platforms.TITLES[row["platform"]]
        if row["platform"] in platforms.RECORDED_ONLY and what != dashboard_view.TRACKING_OFF:
            raise HTTPException(
                status_code=409,
                detail=f"{title} channels are only recorded: their chat is read while they are, and no clips are "
                "looked for in them.",
            )
        if row["platform"] not in platforms.KEEP_VODS and what == dashboard_view.TRACKING_MOMENTS:
            raise HTTPException(
                status_code=409,
                detail=f"{title} keeps no VOD of a stream once it is over, which a moment's clip would be cut "
                "from. Track the channel for clips instead.",
            )
        set_streamer_tracking(
            conn,
            row["broadcaster_user_id"],
            what in (dashboard_view.TRACKING_CLIPS, dashboard_view.TRACKING_MOMENTS),
            chat_only=what == dashboard_view.TRACKING_CHAT,
            moments_only=what == dashboard_view.TRACKING_MOMENTS,
        )
    finally:
        conn.close()
    logger.info("tracking for %s -> %s", slug, what)
    said = ""
    if what == dashboard_view.TRACKING_MOMENTS:
        try:
            access = await asyncio.wait_for(streams.vod_access(slug), VOD_TROUBLE_SECONDS)
        except Exception:
            logger.warning("[%s] what its platform keeps of its VODs could not be asked", slug, exc_info=True)
        else:
            if access is not None:
                _keep_vod_access(row["broadcaster_user_id"], access)
            said = streams.vod_trouble(slug, access) or ""
    return {"slug": slug, "tracking": what, "said": said}


@app.post("/channels/{slug}/chat_delay")
async def set_channel_chat_delay(slug: str, seconds: int):
    """Sets how far behind its broadcast a channel's chat is taken to run
    when it is shown against a clip (see chat_trace.CHAT_DELAY_SECONDS). Any
    channel there are moments from, on the watchlist or not."""
    least, most = chat_trace.CHAT_DELAY_MIN_SECONDS, chat_trace.CHAT_DELAY_MAX_SECONDS
    if not least <= seconds <= most:
        raise HTTPException(status_code=400, detail=f"seconds must be from {least} to {most}")

    conn = get_connection()
    try:
        if slug not in get_moment_channels(conn):
            raise HTTPException(status_code=404, detail=f"no moments from channel {slug!r}")
        set_chat_delay(conn, slug, seconds)
    finally:
        conn.close()
    logger.info("chat delay for %s -> %d s", slug, seconds)
    return {"slug": slug, "chat_delay_seconds": seconds}


@app.post("/channels/{slug}/recording/start")
async def start_channel_recording(slug: str):
    """Starts keeping a channel's stream whole (see stream_recording.py).
    Whether the channel is tracked for clips makes no difference, and its
    chat is kept with it either way. A channel that is not live yet is
    recorded from when it goes live."""
    if _shutdown_requested:
        raise HTTPException(status_code=409, detail="The service is shutting down.")
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown channel {slug!r}")
    try:
        recording_id = _start_stream_recording(slug, row["broadcaster_user_id"])
    except _NotStarted as refused:
        raise HTTPException(status_code=refused.status_code, detail=refused.words) from None
    logger.info("[%s] stream recording %d started", slug, recording_id)
    return {"slug": slug, "recording": _by_channel(_stream_recordings_not_over()).get(slug)}


@app.post("/channels/{slug}/recording/stop")
async def stop_channel_recording(slug: str):
    """Ends the stream recording of a channel. What it kept is made into
    its file in the background; one that kept nothing is forgotten."""
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown channel {slug!r}")
    if recording_manager.stream_recording_of(slug) is None:
        raise HTTPException(status_code=409, detail=f"{slug} is not being recorded.")
    kept = _end_stream_recording(slug, stream_recording.STOPPED)
    return {
        "slug": slug,
        "recording": _by_channel(_stream_recordings_not_over()).get(slug),
        "said": dashboard_view.recording_stopped_words(kept, bool(row["always_record"])),
    }


@app.post("/channels/{slug}/always_record")
async def set_channel_always_record(slug: str, enabled: int = 1):
    """Sets whether every stream of a channel is kept whole: with it on, a
    recording is started whenever the channel is live and none is running -
    as soon as the recording loop has looked, if it is live now. A recording
    that is running is left as it is either way, and the buttons that start
    and stop one work as they do without it. Stopping one ends it for that
    stream, not for the next."""
    value = bool(enabled)
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown channel {slug!r}")
        set_streamer_always_record(conn, row["broadcaster_user_id"], value)
    finally:
        conn.close()
    # Set afresh, it holds for the stream that is on as well - whatever was
    # stopped in it before.
    recording_manager.stop_holding_off(slug)
    recording_manager.wake()
    logger.info("always recording %s -> %s", slug, "on" if value else "off")
    return {
        "slug": slug,
        "always_record": value,
        "said": dashboard_view.ALWAYS_RECORD_WORDS[value].format(channel=slug),
    }


@app.post("/channels/{slug}/moments_auto_cut")
async def set_channel_moments_auto_cut(slug: str, how: str):
    """Sets how the clips of a channel tracked for moments are cut from its
    stream's VOD (dashboard_view.MOMENT_CLIPS_*): when asked for on the
    review page, or by themselves, each as soon as the VOD holds it. Kept
    whatever the channel is tracked for, and heeded only while it is tracked
    for moments; moments already kept are left as they are."""
    if how not in dict(dashboard_view.MOMENT_CLIPS_CHOICES):
        raise HTTPException(status_code=400, detail=f"unknown way of cutting clips {how!r}")
    value = how == dashboard_view.MOMENT_CLIPS_AUTOMATIC
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown channel {slug!r}")
        set_streamer_moments_auto_cut(conn, row["broadcaster_user_id"], value)
    finally:
        conn.close()
    logger.info("clips of %s's moments cut -> %s", slug, how)
    return {"slug": slug, "how": how, "said": dashboard_view.MOMENT_CLIPS_WORDS[how].format(channel=slug)}


@app.post("/channels/{slug}/stream_source")
async def set_channel_stream_source(slug: str, source: str):
    """Sets where a Kick channel's stream is followed from, for its clips
    and its recordings (dashboard_view.STREAM_SOURCE_*): live, its address
    found in a browser window, or from the VOD Kick writes as it goes along.
    A recorder that is running starts over on the other at its next tick.
    Refused for a channel of any other platform, which needs no browser."""
    if source not in dict(dashboard_view.STREAM_SOURCE_CHOICES):
        raise HTTPException(status_code=400, detail=f"unknown stream source {source!r}")
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown channel {slug!r}")
        if row["platform"] != platforms.KICK:
            raise HTTPException(status_code=400, detail="Only a Kick channel's stream can be followed from its VOD.")
        set_streamer_stream_from_vod(conn, row["broadcaster_user_id"], source == dashboard_view.STREAM_SOURCE_VOD)
    finally:
        conn.close()
    logger.info("stream of %s followed -> %s", slug, source)
    return {"slug": slug, "source": source, "said": dashboard_view.STREAM_SOURCE_WORDS[source].format(channel=slug)}


async def _unsubscribe_kick_chat(broadcaster_user_id: int, slug: str) -> None:
    """Has Kick stop sending the chat of a channel that is no longer
    watched. Chat that still arrives is dropped (see _take_in), so a
    failure here is logged and nothing more."""
    try:
        token = await get_app_access_token(settings.kick_client_id, settings.kick_client_secret)
        ids = [
            sub["id"]
            for sub in await get_event_subscriptions(token)
            if sub.get("broadcaster_user_id") == broadcaster_user_id and sub.get("id")
        ]
        if ids:
            await kick_client.unsubscribe(ids, token)
    except Exception:
        logger.warning("[%s] its chat subscription on Kick could not be removed", slug, exc_info=True)


async def _remove_everything_of(conn, broadcaster_user_id: int, slug: str) -> dict:
    """Removes what came of watching a channel: its moments with their
    files, its stream recordings with theirs, and its chat. Raises
    HTTPException (409) before removing anything if something is being
    made of one of them, and OSError if a file can't be removed - what was
    removed by then stays removed."""
    moments = get_channel_moments(conn, broadcaster_user_id)
    recordings = [row for row in get_stream_recordings(conn) if row["broadcaster_user_id"] == broadcaster_user_id]
    busy = [row["id"] for row in moments if _moment_busy(row["id"]) is not None]
    if busy:
        raise HTTPException(
            status_code=409, detail=f"Something is being made of moment {busy[0]}. Try again once that is done."
        )
    busy = [row["id"] for row in recordings if _recording_busy(row["id"]) is not None]
    if busy:
        raise HTTPException(
            status_code=409, detail=f"Something is being made of recording {busy[0]}. Try again once that is done."
        )
    for row in moments:
        _remove_moment(conn, row)
    for row in recordings:
        await _remove_recording(conn, row)
    # What is kept by the name its chat comes under.
    for name in {row["channel_slug"] for row in moments} | {get_chat_name(conn, broadcaster_user_id) or slug}:
        forget_chat_delay(conn, name)

    def remove_chat() -> int:
        # A connection of its own: a busy channel's chat takes a while.
        own = get_connection()
        try:
            return remove_channel_chat(own, broadcaster_user_id)
        finally:
            own.close()

    messages = await asyncio.to_thread(remove_chat)
    for key in [key for key in _chat_identity_cache if key[0] == broadcaster_user_id]:
        del _chat_identity_cache[key]
    return {"moments": len(moments), "recordings": len(recordings), "messages": messages}


@app.post("/channels/{slug}/delete")
async def remove_channel(slug: str, everything: int = 0):
    """Takes a channel off the watchlist: it is watched no more, its chat no
    longer taken in, and what it had for being on it - its emotes, badges,
    own settings - is gone. What came of watching it stays, unless
    `everything`: then its moments, stream recordings and chat are removed
    for good as well. Not while its stream is being recorded, or its last
    recording saved."""
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown channel {slug!r}")
        broadcaster_user_id = row["broadcaster_user_id"]
        whole = _by_channel(_stream_recordings_not_over()).get(slug)
        if recording_manager.stream_recording_of(slug) is not None or whole is not None:
            raise HTTPException(
                status_code=409,
                detail=f"{slug} is being recorded, or its recording saved. Stop it, or wait until it is saved.",
            )
        removed = None
        if everything:
            try:
                removed = await _remove_everything_of(conn, broadcaster_user_id, slug)
            except OSError:
                logger.warning("[%s] what came of watching it could not all be removed", slug, exc_info=True)
                raise HTTPException(
                    status_code=409,
                    detail="Not everything could be removed. Something may still have a file open.",
                ) from None
        remove_streamer(conn, broadcaster_user_id)
    finally:
        conn.close()
    _forget_tuning()
    _stream_start_cache.pop(broadcaster_user_id, None)
    await recording_manager.forget(slug)
    if row["platform"] == platforms.KICK:
        await _unsubscribe_kick_chat(broadcaster_user_id, slug)
    if removed is None:
        logger.info("[%s] taken off the watchlist", slug)
    else:
        logger.info(
            "[%s] taken off the watchlist, with %d moment(s), %d recording(s) and %d chat message(s)",
            slug, removed["moments"], removed["recordings"], removed["messages"],
        )
    return {"slug": slug, "removed": removed}


@app.get("/recordings/status")
async def recordings_status():
    """What the stream recordings that are not over yet are doing - by
    channel for the Channels page and by recording for the Recordings one,
    which both ask every couple of seconds while there is one - with the
    mark of the list as it stands (see _recordings_mark) and what the
    channels are doing right now, for the bar and the watchlist (see
    _right_now)."""
    conn = get_connection()
    try:
        total = count_stream_recordings(conn)
        now = _right_now(get_streamers(conn))
    finally:
        conn.close()
    not_over = _stream_recordings_not_over()
    return {
        "channels": _by_channel(not_over),
        "recordings": {str(recording_id): state for recording_id, state in not_over.items()},
        "mark": _recordings_mark(not_over, total),
        "now": now,
    }


def _stream_recording_at_rest(conn, recording_id: int):
    """A stream recording nothing is being done with right now - which is
    when it can be removed or saved again. Otherwise a 404 or a 409."""
    row = get_stream_recording(conn, recording_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown recording {recording_id}")
    if recording_id in _stream_recordings_not_over():
        raise HTTPException(status_code=409, detail="This recording is not over yet.")
    return row


def _recording_busy(recording_id: int) -> str | None:
    """Why a recording that is over can't be removed right now - something
    is being made of its file - or None if it can be."""
    if _recording_trims.get(recording_id, {}).get("state") in dashboard_view.TRIM_BUSY:
        return "A stretch of this recording is being cut out. Try again once that is done."
    if _recording_chat_files.get(recording_id, {}).get("state") == dashboard_view.CHAT_FILE_MAKING:
        return "The chat video of this recording is being made. Try again once that is done."
    if _recording_finds.get(recording_id, {}).get("state") in dashboard_view.FIND_BUSY:
        return "Moments are being looked for in this recording, or cut out of it. Try again once that is done."
    return None


async def _remove_recording(conn, row) -> None:
    """Removes a stream recording that is over for good: its file, what was
    cut out of it, whatever is left of its parts, then its row. Raises
    OSError, with the row left where it is, if a file can't be removed."""
    recording_id = row["id"]
    file = _stream_file(row)
    if file is not None:
        # What was cut out of it goes with it.
        for cut in (*_recording_cut_files(file), *_recording_chat_file_paths(file)):
            cut.unlink(missing_ok=True)
        file.unlink(missing_ok=True)
    folder = stream_recording.parts_folder(row["channel_slug"], recording_id)
    if folder.exists():
        await asyncio.to_thread(shutil.rmtree, folder)
    delete_stream_recording(conn, recording_id)
    _recording_trims.pop(recording_id, None)
    _recording_counts.pop(recording_id, None)
    _recording_finds.pop(recording_id, None)
    _recording_chat_files.pop(recording_id, None)


@app.post("/recordings/{recording_id}/delete")
async def delete_recording(recording_id: int):
    """Removes a stream recording for good: its file, whatever is left of
    its parts, and its row. Not one that is still running or being saved."""
    conn = get_connection()
    try:
        row = _stream_recording_at_rest(conn, recording_id)
        if (busy := _recording_busy(recording_id)) is not None:
            raise HTTPException(status_code=409, detail=busy)
        try:
            await _remove_recording(conn, row)
        except OSError:
            logger.warning("stream recording %d could not be removed", recording_id, exc_info=True)
            raise HTTPException(
                status_code=409, detail="The recording could not be removed. Something may still have its file open."
            ) from None
    finally:
        conn.close()
    logger.info("[%s] stream recording %d deleted", row["channel_slug"], recording_id)
    return {"deleted": recording_id}


@app.post("/recordings/{recording_id}/trim")
async def trim_recording(recording_id: int, request: Request):
    """Starts cutting a stretch of a recording out as a video of its own,
    as trim_moment does of a moment's footage - `start` and `end` are
    seconds of the recording's file here - and with `chat` its chat, drawn
    into the picture or as a video of its own, which a stretch can be too
    long for as a see-through one (see clip_trim.with_chat). The file is
    kept next to the recording's, named for the stretch it holds; what was
    cut out of the recording before is replaced."""
    asked = await _asked_trim(request)
    conn = get_connection()
    try:
        row, parts, file = _recording_with_file(conn, recording_id, "cut from")
        whole = stream_recording.length(parts)
        try:
            start, end = clip_trim.stretch(0.0, whole, asked.get("start"), asked.get("end"))
            look = clip_trim.chat_look(asked)
            if asked.get("chat"):
                clip_trim.with_chat(end - start, look.where, look.background)
        except clip_trim.TrimError as e:
            raise _trim_refused(e) from None
        lines = None
        if asked.get("chat"):
            # From far enough back to fill the column the video starts out
            # with, and on for as far as its lines can be moved.
            lines = _recording_chat_lines(
                conn,
                row,
                parts,
                start - clip_trim.CHAT_VIDEO_LEAD_SECONDS,
                end + clip_trim.CHAT_SHIFT_LIMIT_SECONDS,
                RECORDING_CHAT_VIDEO_LIMIT,
            )
            if not lines:
                raise HTTPException(status_code=409, detail="No chat was stored for this stretch of the recording.")
    finally:
        conn.close()
    # A cut is a copy of that share of the file, on the disk recordings are
    # kept on - which must not be what fills it under one that is running.
    takes = (row["size_bytes"] or 0) * (end - start) / whole
    if recording_manager.room_left() - takes < recording_manager.MIN_FREE_BYTES:
        raise HTTPException(
            status_code=409,
            detail=f"The disk is too full to cut that out: it takes about {dashboard_view.size_words(round(takes))}.",
        )

    if _recording_trims.get(recording_id, {}).get("state") not in dashboard_view.TRIM_BUSY:
        _recording_trims[recording_id] = {"state": _first_trim_state(lines, look.where)}
        video = file.with_name(clip_trim.recording_video_name(file.name, start, end))
        _track_task(
            _trim_background(
                _recording_trims,
                recording_id,
                f"stream recording {recording_id}",
                row["channel_slug"],
                file,
                (start, end),
                0.0,
                lines,
                look,
                video,
                video.with_name(chat_video.video_name(video.name)),
                _recording_cut_files(file),
            )
        )
    return {"recording_id": recording_id, **_recording_trim(row)}


@app.get("/recordings/{recording_id}/trim")
async def recording_trim_state(recording_id: int):
    """Where the stretch cut out of a recording stands - what its Trim
    dialog asks when it is opened and while one is being made."""
    conn = get_connection()
    try:
        row = get_stream_recording(conn, recording_id)
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown recording {recording_id}")
    return {"recording_id": recording_id, **_recording_trim(row)}


@app.post("/recordings/{recording_id}/trim/chat")
async def trim_recording_chat(recording_id: int, request: Request):
    """Starts making the chat of the stretch already cut out of a
    recording, as trim_moment_chat does for a moment's."""
    asked = await _asked_trim(request)
    conn = get_connection()
    try:
        row, parts, file = _recording_with_file(conn, recording_id, "make chat for")
        if _recording_trims.get(recording_id, {}).get("state") in dashboard_view.TRIM_BUSY:
            return {"recording_id": recording_id, **_recording_trim(row)}
        cuts = _recording_cuts(file)
        if not cuts:
            raise HTTPException(status_code=409, detail="Nothing has been cut out of this recording yet.")
        video = cuts[0][0]
        record = _cut_record(video)
        if record is None:
            raise _no_cut_record()
        if record.burned:
            raise _burned_already()
        look = _asked_chat_look(asked, record.duration)
        # As trim_recording takes them, for the stretch the video holds.
        lines = _recording_chat_lines(
            conn,
            row,
            parts,
            record.begins - clip_trim.CHAT_VIDEO_LEAD_SECONDS,
            record.begins + record.duration + clip_trim.CHAT_SHIFT_LIMIT_SECONDS,
            RECORDING_CHAT_VIDEO_LIMIT,
        )
        if not lines:
            raise HTTPException(status_code=409, detail="No chat was stored for this stretch of the recording.")
    finally:
        conn.close()

    chat = video.with_name(chat_video.video_name(video.name))
    what = f"stream recording {recording_id}"
    channel = row["channel_slug"]
    _chat_later(_recording_trims, recording_id, what, channel, video, chat, record, lines, record.begins, look)
    return {"recording_id": recording_id, **_recording_trim(row)}


def _chat_file_answer(recording_id: int) -> dict:
    """Where the chat video of a whole recording stands, as its requests
    answer."""
    conn = get_connection()
    try:
        row = get_stream_recording(conn, recording_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown recording {recording_id}")
        parts = stream_recording.decoded(row["parts"])
        return {"recording_id": recording_id, **_recording_chat_file(conn, row, parts, _stream_file(row))}
    finally:
        conn.close()


@app.post("/recordings/{recording_id}/chat_video")
async def make_recording_chat_video(recording_id: int, request: Request):
    """Starts making the chat of a whole recording as a video of its own,
    on a colour - `chat_background` ("#rrggbb") if it is posted, the Trim
    dialog's first colour if nothing is - or see-through, if it is posted
    as null; unless it is being made already, or is there as asked (see
    _recording_chat_file). One there on another colour, or see-through when
    a colour is asked for or the other way round, is made anew in its
    place. Lines are placed as beside the recording: by its parts, with the
    channel's chat delay."""
    try:
        asked = await request.json() if await request.body() else {}
    except ValueError:
        asked = None
    if not isinstance(asked, dict):
        raise HTTPException(status_code=400, detail="Expected chat_background as JSON.")
    try:
        background = (
            clip_trim.chat_background(asked["chat_background"])
            if "chat_background" in asked
            else clip_trim.DEFAULT_CHAT_BACKGROUND
        )
    except clip_trim.TrimError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    conn = get_connection()
    try:
        row, parts, file = _recording_with_file(conn, recording_id, "make chat for")
        paths = _recording_chat_file_paths(file)
        chat, _partial, record = paths
        making = _recording_chat_files.get(recording_id, {}).get("state") == dashboard_view.CHAT_FILE_MAKING
        if making or (chat.exists() and _recording_chat_file_background_of(record) == background):
            return {"recording_id": recording_id, **_recording_chat_file(conn, row, parts, file)}
        whole = stream_recording.length(parts)
        lines = _recording_chat_lines(conn, row, parts, 0.0, whole, RECORDING_CHAT_VIDEO_LIMIT + 1)
    finally:
        conn.close()
    if not lines:
        raise HTTPException(status_code=409, detail="No chat was stored for this recording.")
    if len(lines) > RECORDING_CHAT_VIDEO_LIMIT:
        raise HTTPException(
            status_code=409,
            detail=(
                f"This recording has more chat than one chat video can hold ({RECORDING_CHAT_VIDEO_LIMIT:,} lines). "
                "Cut a stretch of it out with Trim and take its chat with it."
            ),
        )
    takes = whole * (
        RECORDING_CHAT_FILE_BYTES_PER_SECOND if background else RECORDING_CHAT_FILE_SEE_THROUGH_BYTES_PER_SECOND
    )
    if recording_manager.room_left() - takes < recording_manager.MIN_FREE_BYTES:
        raise HTTPException(
            status_code=409,
            detail=(
                "The disk is too full to make the chat video: "
                f"it takes up to {dashboard_view.size_words(round(takes))}."
            ),
        )
    _recording_chat_files[recording_id] = {"state": dashboard_view.CHAT_FILE_MAKING, "done": 0.0}
    _track_task(_recording_chat_file_background(recording_id, row["channel_slug"], lines, whole, background, paths))
    return _chat_file_answer(recording_id)


@app.get("/recordings/{recording_id}/chat_video")
async def recording_chat_video_state(recording_id: int):
    """Where the chat video of a whole recording stands."""
    return _chat_file_answer(recording_id)


@app.get("/dashboard/recordings/{recording_id}/chat_video", response_class=HTMLResponse)
async def dashboard_recording_chat_video(request: Request, recording_id: int):
    """Download chat as the Recordings page shows it - what the page fetches
    after asking for the video, and every couple of seconds while it is
    made."""
    conn = get_connection()
    try:
        row = get_stream_recording(conn, recording_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown recording {recording_id}")
        parts = stream_recording.decoded(row["parts"])
        context = {"chat_file": _recording_chat_file(conn, row, parts, _stream_file(row))}
    finally:
        conn.close()
    return templates.TemplateResponse(request, "_recording_chat_file.html", context)


def _find_standing(recording_id: int) -> dict:
    """Where looking for moments in a recording stands, as its two
    requests answer. What was found is on the page (see
    dashboard_recording_moments)."""
    known = _recording_finds.get(recording_id, {})
    return {"recording_id": recording_id, "state": known.get("state", dashboard_view.FIND_NONE)}


@app.post("/recordings/{recording_id}/moments")
async def find_recording_moments(recording_id: int):
    """Starts looking for moments in a recording: the chat stored with it
    is replayed through the detector under the channel's settings as they
    are saved now (see recording_moments.py). Nothing is stored - what was
    found is kept until the service stops or the recording is looked through
    again, and shown by dashboard_recording_moments. Asked again while it is
    being looked through, or while clips are being cut, nothing more is
    started."""
    global _replay_running
    if _shutdown_requested:
        raise HTTPException(status_code=409, detail="The service is shutting down.")
    conn = get_connection()
    try:
        row, parts, _file = _recording_with_file(conn, recording_id, "look for moments in")
        tuned = _tuning(conn, row["broadcaster_user_id"])
    finally:
        conn.close()
    if _recording_finds.get(recording_id, {}).get("state") not in dashboard_view.FIND_BUSY:
        _one_replay_at_a_time()
        _replay_running = True
        _recording_finds[recording_id] = {"state": dashboard_view.FIND_LOOKING, "done": 0, "of": 0}
        _track_task(
            _find_moments_background(recording_id, row["channel_slug"], row["broadcaster_user_id"], parts, tuned)
        )
    return _find_standing(recording_id)


@app.post("/recordings/{recording_id}/moments/clips")
async def make_recording_moments(recording_id: int, request: Request):
    """Makes moments of the ones found in a recording, each with its file
    cut out of the recording's: clip and context, framed by the settings the
    chat was replayed under. `moments` says which, by the key the page has
    for each; left out, it is all of them. One that is a moment already is
    left as it is. They are stored like moments the service detected, at the
    time they would have fired, so they are in the review queue from then
    on."""
    if _shutdown_requested:
        raise HTTPException(status_code=409, detail="The service is shutting down.")
    try:
        asked = await request.json()
    except ValueError:
        asked = None
    keys = asked.get("moments") if isinstance(asked, dict) else ()
    if keys is not None and (not isinstance(keys, list) or not all(type(key) is int for key in keys)):
        raise HTTPException(status_code=400, detail="Expected the moments to make clips of as JSON.")

    conn = get_connection()
    try:
        row, parts, file = _recording_with_file(conn, recording_id, "cut clips from")
        known = _recording_finds.get(recording_id, {})
        if known.get("state") == dashboard_view.FIND_CUTTING:
            raise HTTPException(status_code=409, detail="Clips are still being cut. Try again once that is done.")
        if known.get("state") != dashboard_view.FIND_FOUND:
            raise HTTPException(status_code=409, detail="Look for moments in the recording first.")
        found: list[recording_moments.Found] = known["found"]
        if keys is not None and (unknown := set(keys) - {one.key for one in found}):
            raise HTTPException(
                status_code=400, detail=f"{len(unknown)} of the moments asked for were not found in this recording."
            )
        windows = (
            get_channel_moment_windows(
                conn, row["broadcaster_user_id"], found[0].window_start, max(one.window_end for one in found)
            )
            if found
            else []
        )
        chosen = [
            one
            for one in found
            if (keys is None or one.key in keys) and recording_moments.moment_of(one, windows) is None
        ]
        # Moments are kept under the name the channel's chat comes with.
        channel = get_chat_name(conn, row["broadcaster_user_id"]) or row["channel_slug"]
    finally:
        conn.close()
    if not chosen:
        raise HTTPException(status_code=409, detail="There is nothing here that is not a moment already.")
    # Each file is a copy of its share of the recording's. Clips are not
    # what may fill the disk under a recording that is running.
    whole = stream_recording.length(parts)
    takes = (row["size_bytes"] or 0) * sum(one.footage[1] - one.footage[0] for one in chosen) / whole
    if recording_manager.room_left() - takes < recording_manager.MIN_FREE_BYTES:
        raise HTTPException(
            status_code=409,
            detail=f"The disk is too full to cut that: it takes about {dashboard_view.size_words(round(takes))}.",
        )

    known.update(state=dashboard_view.FIND_CUTTING, done=0, of=len(chosen), made=0, failed=0)
    _track_task(_make_moments_background(recording_id, row["broadcaster_user_id"], channel, file, chosen))
    return _find_standing(recording_id)


@app.get("/dashboard/recordings/{recording_id}/moments", response_class=HTMLResponse)
async def dashboard_recording_moments(request: Request, recording_id: int):
    """What looking for moments in a recording has come to, as the
    Recordings page shows it - what the page fetches after asking for
    something, and every couple of seconds while that is being done."""
    conn = get_connection()
    try:
        row = get_stream_recording(conn, recording_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown recording {recording_id}")
        parts = stream_recording.decoded(row["parts"])
        context = {"finding": _recording_finding(conn, row, parts, _today())}
    finally:
        conn.close()
    return templates.TemplateResponse(request, "_recording_moments.html", context)


@app.post("/recordings/{recording_id}/save")
async def save_recording_again(recording_id: int):
    """Tries once more to make a stream recording that could not be saved
    into its file, from the parts still in its folder."""
    if _shutdown_requested:
        raise HTTPException(status_code=409, detail="The service is shutting down.")
    conn = get_connection()
    try:
        row = _stream_recording_at_rest(conn, recording_id)
        if row["state"] != stream_recording.FAILED:
            raise HTTPException(status_code=409, detail="Only a recording that could not be saved can be saved again.")
        set_stream_recording_state(conn, recording_id, stream_recording.SAVING)
    finally:
        conn.close()
    folder = stream_recording.parts_folder(row["channel_slug"], recording_id)
    _save_stream_recording_soon(recording_id, row["channel_slug"], folder, None, stream_recording.kept_bytes(folder))
    return {"recording": recording_id, "state": stream_recording.SAVING}


async def _posted_values(request: Request, for_all: bool = False) -> dict[str, tuning.Value]:
    """The settings' values a request brings (`values`, by name), each as
    the value its setting takes. One that can't be taken is a 400 that says
    why in words for the page - as is, among values `for_all` channels, one
    that is a channel's alone."""
    try:
        asked = await request.json()
    except ValueError:
        asked = None
    posted = asked.get("values") if isinstance(asked, dict) else None
    if not isinstance(posted, dict):
        raise HTTPException(status_code=400, detail="expected the settings' values as JSON")
    try:
        given = tuning.cleaned(posted)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    if for_all and (apart := sorted(tuning.per_channel(given))):
        label = tuning.BY_NAME[apart[0]].label
        raise HTTPException(status_code=400, detail=f'"{label}" is set for each channel by itself.')
    return given


def _checked(every: dict[str, tuning.Value], whose: str | None = None) -> None:
    """Refuses, with a 400, values that contradict each other - a channel's
    (`whose`) when it is not the ones being saved that do."""
    try:
        tuning.check(every)
    except ValueError as e:
        about = f" That is what {whose}'s own settings would then come to." if whose else ""
        raise HTTPException(status_code=400, detail=f"{e}{about}") from None


def _saved_words(kept: dict[str, tuning.Value]) -> str:
    """What was stored, for the log."""
    return ", ".join(f"{name}={value!r}" for name, value in sorted(kept.items())) or "nothing set"


@app.post("/tuning")
async def set_tuning(request: Request):
    """Saves settings for all channels (see tuning.py): `values`, by name.
    One given what is recommended goes back to following the code, and one
    that is not mentioned stays as it is. Chat is judged by them from the
    next message on; a moment that is open keeps the ones it fired with."""
    given = await _posted_values(request, for_all=True)
    conn = get_connection()
    try:
        for_all = tuning.shared({**tuning.stored(get_tuning(conn)), **given})
        _checked(tuning.values(for_all))
        # A channel with a value of its own for one half of a pair must not
        # be left with the pair the wrong way round.
        for row in get_streamers(conn):
            if row["own_tuning"]:
                mine = tuning.stored(get_tuning(conn, row["broadcaster_user_id"]))
                _checked(tuning.values(for_all, mine), whose=row["slug"])
        kept = tuning.differing(for_all, tuning.recommended_values())
        replace_tuning(conn, TUNING_FOR_ALL, tuning.encoded(kept))
    finally:
        conn.close()
    _forget_tuning()
    logger.info("settings for all channels -> %s", _saved_words(kept))
    return {"channel": None, "set": sorted(kept)}


@app.post("/channels/{slug}/tuning")
async def set_channel_tuning(slug: str, request: Request):
    """Saves a channel's own settings: `values`, by name. One given what
    all channels have goes back to following them. They are in force while
    the channel goes by its own settings (see set_channel_own_tuning), and
    kept either way - all but what is a channel's alone, which is in force
    either way."""
    given = await _posted_values(request)
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown channel {slug!r}")
        for_all = tuning.stored(get_tuning(conn))
        mine = {**tuning.stored(get_tuning(conn, row["broadcaster_user_id"])), **given}
        _checked(tuning.values(for_all, mine))
        kept = tuning.differing(mine, tuning.values(for_all))
        replace_tuning(conn, row["broadcaster_user_id"], tuning.encoded(kept))
    finally:
        conn.close()
    _forget_tuning()
    logger.info("settings of %s -> %s", slug, _saved_words(kept))
    return {"channel": slug, "set": sorted(kept)}


@app.post("/channels/{slug}/own_tuning")
async def set_channel_own_tuning(slug: str, enabled: int = 1):
    """Whether a channel goes by settings of its own where it has them, or
    by the ones for all channels in everything. Switching it off leaves the
    channel's values where they are, for when it is switched on again."""
    value = bool(enabled)
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown channel {slug!r}")
        set_streamer_own_tuning(conn, row["broadcaster_user_id"], value)
    finally:
        conn.close()
    _forget_tuning()
    logger.info("own settings for %s -> %s", slug, "on" if value else "off")
    return {"slug": slug, "own_tuning": value}


# How much of a channel's newest stored chat settings are tried on. A replay
# takes about half a second per thousand messages, and a trial is two.
TRIAL_MESSAGE_LIMIT = 10_000


def _replay_both(slug: str, saved: tuning.Tuning, proposed: tuning.Tuning) -> dict | None:
    """A channel's newest stored chat replayed under two sets of settings,
    as the page shows it - or None if there is no chat to replay. Runs in a
    thread of its own, so with a connection of its own."""
    conn = get_connection()
    try:
        messages, keywords = replay.load_messages(conn, slug, limit=TRIAL_MESSAGE_LIMIT)
    finally:
        conn.close()
    if not messages:
        return None
    hours = replay.chat_hours(messages)
    rows = [
        (label, replay.summarise(replay.replay(messages, keywords, tuned), hours, tuned))
        for label, tuned in (("As saved", saved), ("With these values", proposed))
    ]
    first, last = (datetime.fromtimestamp(message.time).astimezone() for message in (messages[0], messages[-1]))
    return dashboard_view.trial_words(len(messages), hours, first, last, _today(), rows)


async def _trial(slug: str, saved: tuning.Tuning, proposed: tuning.Tuning) -> dict:
    global _replay_running
    _one_replay_at_a_time()
    _replay_running = True
    try:
        result = await asyncio.to_thread(_replay_both, slug, saved, proposed)
    finally:
        _replay_running = False
    if result is None:
        raise HTTPException(status_code=409, detail=f"No chat is stored for {slug} yet.")
    return result


@app.post("/tuning/trial")
async def try_tuning(request: Request, chat: str):
    """What `values` would do if they were saved for all channels, shown on
    the newest stored chat of the channel `chat`: how many moments it would
    have made with the settings as they are saved, and with these. Nothing
    is saved."""
    given = await _posted_values(request, for_all=True)
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, chat)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown channel {chat!r}")
        owner = row["broadcaster_user_id"]
        for_all = {**tuning.stored(get_tuning(conn)), **given}
        mine = _own_values(conn, row)
        _checked(tuning.values(for_all))
        _checked(tuning.values(for_all, mine), whose=chat)
        saved = _tuning(conn, owner)
    finally:
        conn.close()
    return await _trial(chat, saved, tuning.tuned(for_all, mine))


@app.post("/channels/{slug}/tuning/trial")
async def try_channel_tuning(slug: str, request: Request):
    """The same for a channel's own settings, on its own stored chat."""
    given = await _posted_values(request)
    conn = get_connection()
    try:
        row = get_streamer_by_slug(conn, slug)
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown channel {slug!r}")
        owner = row["broadcaster_user_id"]
        for_all = tuning.stored(get_tuning(conn))
        mine = {**tuning.stored(get_tuning(conn, owner)), **given}
        _checked(tuning.values(for_all, mine))
        saved = _tuning(conn, owner)
    finally:
        conn.close()
    return await _trial(slug, saved, tuning.tuned(for_all, mine))


@app.post("/webhooks/kick")
async def kick_webhook(
    request: Request,
    kick_event_message_id: str = Header(...),
    kick_event_message_timestamp: str = Header(...),
    kick_event_signature: str = Header(...),
    kick_event_type: str = Header(...),
):
    body = await request.body()

    try:
        public_key = await get_kick_public_key()
    except httpx.HTTPError as error:
        # Never fetched, and Kick cannot be reached for it now: a refusal
        # Kick can see, rather than a traceback.
        logger.warning("a webhook could not be verified: Kick's public key could not be fetched (%r)", error)
        raise HTTPException(status_code=503, detail="Kick's public key could not be fetched") from None
    if not verify_signature(
        public_key, kick_event_message_id, kick_event_message_timestamp, body, kick_event_signature
    ):
        _heard.refused += 1
        _heard.last_refused_at = datetime.now(timezone.utc)
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    payload = await request.json()
    # For the Health page: that Kick got through, whatever is done with it.
    _heard.last_at = datetime.now(timezone.utc)

    if kick_event_type != "chat.message.sent":
        logger.info("Received %s event: %s", kick_event_type, payload)
        return {"status": "received"}
    return {"status": await _take_chat(kick_chat.chat_message(payload))}


async def _take_chat(message: ChatMessage) -> str:
    """What becomes of one chat message (see _take_chats)."""
    (status,) = await _take_chats([message])
    return status


async def _take_chats(messages: Sequence[ChatMessage]) -> list[str]:
    """What becomes of chat messages, whichever platform they came from:
    stored with their channel's chat, counted by the detector, made a moment
    of - or dropped. Returns what was done with each, in a word or two.

    However many there are, they are stored in one go: a commit takes a
    tenth of a second on a spinning disk, longer than a busy chat leaves
    between two messages. A platform that delivers chat in bulk hands it
    over a batch at a time; Kick's webhooks come one message each.

    The bot's commands among them are carried out once they are stored
    (_carry_out) - whatever the switches say, as the buttons on the
    Channels page work whatever they say. Not if they could not be stored:
    the platform delivers them again."""
    asked: list[tuple[ChatMessage, str]] = []
    statuses = await _take_in(messages, asked)
    for message, command in asked:
        _carry_out(message, command)
    return statuses


async def _take_in(messages: Sequence[ChatMessage], asked: list[tuple[ChatMessage, str]]) -> list[str]:
    """_take_chats but for the bot's commands, which are put in `asked`
    for it to carry out."""
    now = datetime.now(timezone.utc)
    statuses = ["watching disabled"] * len(messages)
    watching = _flags.get("watching_enabled", True)
    taken: list[tuple[int, ChatMessage, bool]] = []
    tracked: dict[int, bool] = {}
    chat_only: dict[int, bool] = {}
    watched: dict[int, bool] = {}
    conn = get_connection()
    try:
        for index, message in enumerate(messages):
            owner = message.broadcaster_user_id
            # For the Health page: that the channel's chat is coming in, kept
            # or not.
            _heard.chat_at[owner] = message.received_at or now
            _notice_chat_name(conn, message)
            if not _shutdown_requested and (command := _bot_command(conn, message)) is not None:
                asked.append((message, command))
            # The switches are about looking for clips. A channel whose stream
            # is being kept whole has its chat kept with it whatever they say.
            kept_whole = recording_manager.keeps_chat_of(owner)
            if _shutdown_requested or not (watching or kept_whole):
                # Watching paused (or a shutdown is in progress) - drop the
                # message without storing or running detection, so no new
                # moments pile up.
                continue
            if owner not in tracked:
                streamer = get_streamer_by_id(conn, owner)
                # A channel missing from the watchlist is processed - Kick
                # delivers only what was subscribed to, so the watchlist is
                # behind - unless it was taken off it, after which a
                # platform may go on sending its chat for a while.
                watched[owner] = streamer is not None or not was_removed(conn, owner)
                tracked[owner] = (
                    watching
                    and platforms.platform_of(message.channel) not in platforms.RECORDED_ONLY
                    and (streamer is None or bool(streamer["tracking_enabled"]))
                )
                # Tracked for its chat alone: kept like a tracked channel's,
                # and judged by nothing.
                chat_only[owner] = (
                    watching and streamer is not None and _tracking_of(streamer) == dashboard_view.TRACKING_CHAT
                )
            if not watched[owner] and not kept_whole:
                statuses[index] = "not on the watchlist"
                continue
            if not (tracked[owner] or chat_only[owner] or kept_whole):
                # Tracking paused for this one channel - same drop as the
                # global pause, scoped to it.
                statuses[index] = "channel tracking disabled"
                continue
            logger.info("[%s] %s: %s", message.channel, message.sender or "?", message.content)
            taken.append((index, message, tracked[owner]))
        if not taken:
            return statuses

        new = insert_chat_messages(conn, [_chat_row(message, now) for _, message, _ in taken])
        fresh = []
        for index, message, judged in taken:
            if message.message_id not in new:
                # A platform delivers a message again when it doesn't see it
                # acknowledged in time - i.e. exactly when this service is
                # struggling. The message is already stored and counted;
                # feeding it to the detector a second time would inflate the
                # very burst it is trying to measure.
                statuses[index] = "duplicate"
                continue
            new.discard(message.message_id)
            fresh.append((index, message, judged))
        _remember_chat_identities(conn, (message for _, message, _ in fresh))

        for index, message, judged in fresh:
            if not judged:
                # Kept for itself, or to go with the recording of the
                # stream. Nobody is looking for moments in it.
                statuses[index] = "stored"
                continue
            await _detect(conn, message)
            statuses[index] = "received"
    finally:
        conn.close()
    return statuses


def _chat_row(message: ChatMessage, now: datetime) -> ChatRow:
    """A message as it is stored, arrived when it says or else `now`."""
    return (
        message.message_id,
        message.broadcaster_user_id,
        message.channel,
        message.sender,
        message.content,
        message.emotes_json(),
        message.created_at,
        (message.received_at or now).isoformat(),
    )


async def _detect(conn, message: ChatMessage) -> None:
    """Counts a stored message of a tracked channel, and makes a moment of
    the reaction it completes - or of the clip it asks for."""
    channel, broadcaster_user_id = message.channel, message.broadcaster_user_id
    # Everything from here on is judged by the channel's settings as they
    # stand for this message.
    tuned = _tuning(conn, broadcaster_user_id)
    if tuned.bot_command(message.content) is not None:
        # Asks the bot for something (see _carry_out). No reaction either.
        return
    commanded = False
    if tuned.is_clip_command(message.content):
        # One of the channel's clip commands. It is no reaction, so the
        # detector never sees it, whoever posted it; from someone who may ask,
        # it is a moment by itself, with none of the detector's figures to its
        # name.
        commanded = tuned.clip_command_from_anyone or message.runs_channel
        spike = _COMMANDED if commanded else None
    else:
        emote_weight = detector.classify_native_emotes(message.content, tuned.detector)
        laugh_weight, mention_weight = detector.classify_message(
            message.content, _channel_keywords(conn, broadcaster_user_id), tuned.detector
        )
        spike = detector.record_message(
            channel,
            sender=message.sender,
            content=message.content,
            emote_count=message.emote_count,
            emote_weight=emote_weight,
            laugh_weight=laugh_weight,
            mention_weight=mention_weight,
            settings=tuned.detector,
        )
    if spike is not None and channel in _moment_sessions:
        # A moment is already open for this channel (a re-fire past the
        # cooldown) - it's the same reaction continuing, so just keep it alive
        # rather than opening a duplicate.
        session = _moment_sessions[channel]
        session.last_active = datetime.now(timezone.utc)
        if commanded:
            # What was asked for is what was on screen just now: the open
            # moment's clip is made to reach it, and it is kept.
            session.window_end = session.last_active
            session.asked_for = True
            logger.info("[%s] clip asked for by %s: moment %d extended", channel, message.sender, session.moment_id)
    elif spike is not None:
        await _open_moment_session(conn, message, spike, tuned)


async def _open_moment_session(conn, message: ChatMessage, spike: detector.Spike, tuned: tuning.Tuning) -> None:
    """Stores the moment a message set off and holds it open while the
    reaction lasts; its clip is cut once it closes (_run_moment_session)."""
    channel = message.channel
    window_end = datetime.now(timezone.utc)
    window_start = window_end - timedelta(seconds=detector.SHORT_WINDOW_SECONDS)
    reason = ",".join(spike.reasons)
    try:
        stream_elapsed = await _stream_elapsed_seconds(channel, message.broadcaster_user_id)
    except Exception:
        # Stream time is a label on the dashboard. The detector has already
        # started its cooldown, so a moment dropped here because the
        # platform's API hiccuped would simply be gone.
        logger.warning("[%s] could not look up the stream's start time", channel, exc_info=True)
        stream_elapsed = None
    streamer = get_streamer_by_id(conn, message.broadcaster_user_id)
    on_request = streamer is not None and _tracking_of(streamer) == dashboard_view.TRACKING_MOMENTS
    moment_id = insert_moment(
        conn,
        broadcaster_user_id=message.broadcaster_user_id,
        channel_slug=channel,
        window_start=window_start.isoformat(),
        window_end=window_end.isoformat(),
        reason=reason,
        score=spike.score,
        message_count=spike.message_count,
        baseline_message_rate=spike.baseline_message_rate,
        current_message_rate=spike.current_message_rate,
        emote_count=spike.emote_count,
        keyword_hits=spike.keyword_hits,
        stream_elapsed_seconds=stream_elapsed,
        clip_on_request=on_request,
    )
    # Open a moment session: hold it open and extend the clip while the
    # reaction lasts, then cut one clip covering all of it - or, for a
    # channel tracked for moments, tell of it.
    session = _MomentSession(
        moment_id=moment_id,
        channel=channel,
        window_start=window_start,
        trigger_time=window_end,
        window_end=window_end,
        last_active=window_end,
        triggered_at=time.monotonic(),
        tuned=tuned,
        baseline_unique_senders=spike.baseline_unique_senders,
        laugh_names=tuple(
            detector.laugh_emote_names(
                _channel_keywords(conn, message.broadcaster_user_id), tuned.detector.added_laugh_emote_patterns
            )
        ),
        asked_for=spike is _COMMANDED,
        on_request=on_request,
    )
    _moment_sessions[channel] = session
    # Tracked (not just held via _moment_sessions) so there's no gap between
    # the session closing and its clip-cut task existing - both would
    # otherwise look "idle" to _shutdown_when_idle for the moment in between.
    _track_task(_run_moment_session(session))
    asked_by = message.sender if spike is _COMMANDED else None
    _tell(
        message.broadcaster_user_id,
        chat_bot.moment_words(stream_elapsed, asked_by),
        chat_bot.MOMENT,
        stream_time=dashboard_view.stream_time_words(stream_elapsed) or "",
        by=asked_by or "",
    )
    stream_time = str(timedelta(seconds=stream_elapsed)) if stream_elapsed is not None else "unknown"
    logger.info(
        "MOMENT detected in [%s] (%s) at stream time %s: %d msgs, %d emotes, %d keyword hits in %ds, score=%.2f",
        channel,
        reason,
        stream_time,
        spike.message_count,
        spike.emote_count,
        spike.keyword_hits,
        detector.SHORT_WINDOW_SECONDS,
        spike.score,
    )
