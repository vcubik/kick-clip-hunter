"""SQLite storage for the streamer watchlist and raw chat messages.

No retention/pruning yet - everything is kept. That's a deliberate,
temporary simplification (see roadmap) so we have real data to build the
detection heuristic against before deciding what's safe to prune.
"""

import json
import sqlite3
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path

from . import channel_badges
from .platforms import KICK

DB_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "kick_clip_hunter.db"

# Manual categorization tags set from the dashboard while reviewing a clip -
# (value, label) pairs so the display text can differ from the stored value
# without a migration. Free-form TEXT columns, not a DB-level enum, so this
# list is the only place the vocabulary is enforced (see the /stream_type
# and /moment_type routes in main.py) - extending it later is just adding a
# tuple here, no schema change needed.
STREAM_TYPES = [
    ("irl", "IRL"),
    ("gaming", "Gaming"),
    ("webcam", "Webcam/PC"),
    ("reaction", "Reaction"),
]

MOMENT_TYPES = [
    ("funny", "Funny"),
    ("fail", "Fail"),
    ("rage", "Rage"),
    ("good_play", "Good play"),
    ("hype", "Hype"),
    ("music", "Music"),
    ("wholesome", "Wholesome"),
    ("boring", "Boring"),
    ("awkward", "Awkward"),
    ("other", "Other"),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS streamers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    broadcaster_user_id INTEGER UNIQUE NOT NULL,
    slug TEXT UNIQUE NOT NULL,
    added_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS chat_messages (
    message_id TEXT PRIMARY KEY,
    broadcaster_user_id INTEGER NOT NULL,
    channel_slug TEXT NOT NULL,
    sender_username TEXT,
    content TEXT,
    emotes TEXT,
    created_at TEXT,
    received_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_chat_messages_channel_time
    ON chat_messages (channel_slug, created_at);

-- Chat is looked up by when it arrived (received_at is the service's own
-- clock, the one moments are timed on), a stretch of one channel at a time.
CREATE INDEX IF NOT EXISTS idx_chat_messages_channel_received
    ON chat_messages (channel_slug, received_at);

-- The same by the channel's id, for what knows a channel by its name on the
-- watchlist: chat is stored under the name Kick sends it with, which need
-- not be spelled the same.
CREATE INDEX IF NOT EXISTS idx_chat_messages_broadcaster_received
    ON chat_messages (broadcaster_user_id, received_at);

CREATE TABLE IF NOT EXISTS moments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    broadcaster_user_id INTEGER NOT NULL,
    channel_slug TEXT NOT NULL,
    detected_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    reason TEXT NOT NULL,
    score REAL NOT NULL,
    message_count INTEGER NOT NULL,
    baseline_message_rate REAL NOT NULL,
    current_message_rate REAL NOT NULL,
    emote_count INTEGER NOT NULL,
    keyword_hits INTEGER NOT NULL,
    stream_elapsed_seconds INTEGER
);

CREATE INDEX IF NOT EXISTS idx_moments_channel_time
    ON moments (channel_slug, detected_at);

CREATE TABLE IF NOT EXISTS channel_keywords (
    broadcaster_user_id INTEGER NOT NULL,
    keyword TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 1.0,
    PRIMARY KEY (broadcaster_user_id, keyword)
);

-- A channel's 7TV emotes as chat types them: the exact name (7TV names are
-- case-sensitive, and a channel can rename an emote in its own set) and the
-- emote it stands for there. channel_keywords above is what the detector
-- listens for; this is what the dashboard draws. 7TV's global emotes, the
-- ones every channel has, are kept here too, under GLOBAL_EMOTES_OWNER.
CREATE TABLE IF NOT EXISTS channel_emotes (
    broadcaster_user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    emote_id TEXT NOT NULL,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (broadcaster_user_id, name)
);

-- Who a chatter is in a channel: the colour of their name and their badges
-- (JSON, see chat_identity.py). One row per chatter, not per message - the
-- latest known state, rewritten only when it changes.
CREATE TABLE IF NOT EXISTS chat_identities (
    broadcaster_user_id INTEGER NOT NULL,
    username TEXT NOT NULL,
    colour TEXT,
    badges TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (broadcaster_user_id, username)
);

-- A channel's own subscriber badges (see channel_badges.py): the picture
-- for subscribers of a tier from so many months on.
CREATE TABLE IF NOT EXISTS channel_badges (
    broadcaster_user_id INTEGER NOT NULL,
    tier INTEGER NOT NULL,
    months INTEGER NOT NULL,
    image TEXT NOT NULL,
    PRIMARY KEY (broadcaster_user_id, tier, months)
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- What was set on the dashboard's Settings page (see tuning.py), by the
-- setting's name, as JSON: under TUNING_FOR_ALL the values for every
-- channel, under a channel's id the ones it has of its own. A setting
-- nobody gave a value has no row.
CREATE TABLE IF NOT EXISTS tuning (
    broadcaster_user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (broadcaster_user_id, name)
);

-- Streams kept whole (see stream_recording.py), one row from the moment a
-- recording is asked for. While it runs the row says little: how it stands
-- (`state`) and when it was asked for. What it holds is filled in once its
-- file has been made: where the file is (relative to the streams folder),
-- how long and how big it is, when its first and last frames were
-- broadcast, and its parts (JSON: when each began and how long it runs, in
-- the order they are in the file) - which is what places chat against the
-- picture. `ended_by` is why it ended. Ids are never used twice: a
-- recording's folder and file are named for it.
CREATE TABLE IF NOT EXISTS stream_recordings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    broadcaster_user_id INTEGER NOT NULL,
    channel_slug TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    state TEXT NOT NULL,
    ended_by TEXT,
    file_path TEXT,
    started_at TEXT,
    ended_at TEXT,
    duration REAL,
    size_bytes INTEGER,
    parts TEXT
);

-- A moment's clip made into a reel by GitHub Actions (see reels.py): where
-- that stands (`state`), when the step it is in was asked for, the
-- storyboard that came back (JSON), the variant and hook it was rendered
-- with, the files kept of it (under the clips folder) and why it failed.
-- Its transcript (JSON, as subtitles.stored keeps one, in seconds of the
-- file) is what its subtitles are made of, and `transcript_edited` whether
-- it was put right by hand; `heard` is the speech model's own, as it heard
-- it. `clip_stamp` says which file of the moment was sent (its size and
-- when it was written), `subtitles` how the last render asked for them.
-- `part_start` and `part_end` are the stretch of the moment's file that was
-- sent, in seconds of it, where only a stretch of it was (none: all of it);
-- the transcript is in seconds of the moment's file all the same.
-- `storyboard_comment` and `render_comment` are what was written on the
-- page to go with the last storyboard and render, `render_note` what Claude
-- made of the render's comment, `feedback` what was written of the reel
-- once it was back and `feedback_sent` whether GitHub took it.
-- `storyboard_answers` are the answers to the questions on the page that
-- went with the last storyboard, as JSON (see reels.answers_asked).
-- `variant_own` is a variant of one's own the last render was asked for
-- with, written on the page (`variant` is then the one it is built on);
-- `kept_lines` the lines of the transcript ticked to be in the reel, and
-- `cut_lines` those marked to be cut out of it, as JSON (see
-- reels.marked_stored); `chat_lines` those shown as a message of chat in
-- place of their subtitles, with the message's id (see reels.chats_stored).
CREATE TABLE IF NOT EXISTS reels (
    moment_id INTEGER PRIMARY KEY,
    state TEXT NOT NULL,
    asked_at TEXT NOT NULL,
    storyboard TEXT,
    contact_path TEXT,
    variant TEXT,
    hook TEXT,
    reel_path TEXT,
    error TEXT,
    transcript TEXT,
    heard TEXT,
    transcript_edited INTEGER NOT NULL DEFAULT 0,
    clip_stamp TEXT,
    subtitles TEXT,
    part_start REAL,
    part_end REAL,
    storyboard_comment TEXT,
    render_comment TEXT,
    render_note TEXT,
    feedback TEXT,
    feedback_sent INTEGER NOT NULL DEFAULT 0,
    storyboard_answers TEXT,
    variant_own TEXT,
    kept_lines TEXT,
    cut_lines TEXT,
    chat_lines TEXT
);

-- Moments opened on the Reels page to make a reel of, kept in its list
-- before anything was sent - to be come back to later. A moment whose reel
-- was asked for is listed by its row in `reels` instead.
CREATE TABLE IF NOT EXISTS reel_drafts (
    moment_id INTEGER PRIMARY KEY,
    added_at TEXT NOT NULL
);

-- Several moments' clips made into one reel (see reels.py): a compilation,
-- `theme` what ties them together, in a few words written on the Reels
-- page. Its parts are in the order they go up in, each a stretch of its
-- moment's file in seconds of that file (none: all of it). The newest
-- compilation that has no reel yet is the one moments are added to.
CREATE TABLE IF NOT EXISTS compilations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    theme TEXT
);

CREATE TABLE IF NOT EXISTS compilation_parts (
    compilation_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    moment_id INTEGER NOT NULL,
    part_start REAL,
    part_end REAL,
    PRIMARY KEY (compilation_id, position)
);

-- A compilation's reel: as a moment's (the reels table), but of the parts
-- joined into one file by the storyboard workflow - its transcript, and
-- every time on the page, in seconds of that joined file; `joined` says
-- where each part lies in it (JSON, see reels.read_joined), `clip_stamp`
-- which stretches of which files were sent.
CREATE TABLE IF NOT EXISTS compilation_reels (
    compilation_id INTEGER PRIMARY KEY,
    state TEXT NOT NULL,
    asked_at TEXT NOT NULL,
    storyboard TEXT,
    contact_path TEXT,
    variant TEXT,
    hook TEXT,
    reel_path TEXT,
    error TEXT,
    transcript TEXT,
    heard TEXT,
    transcript_edited INTEGER NOT NULL DEFAULT 0,
    clip_stamp TEXT,
    subtitles TEXT,
    storyboard_comment TEXT,
    render_comment TEXT,
    render_note TEXT,
    feedback TEXT,
    feedback_sent INTEGER NOT NULL DEFAULT 0,
    storyboard_answers TEXT,
    variant_own TEXT,
    kept_lines TEXT,
    cut_lines TEXT,
    joined TEXT,
    chat_lines TEXT
);

-- Tags of one's own given to a moment on the review page, as many as
-- wanted: a word or a few, kept in small letters, and the review queue
-- narrowed to the moments that have one. The rowid says which were given
-- last, so those can be offered to be given again with a click.
CREATE TABLE IF NOT EXISTS moment_tags (
    moment_id INTEGER NOT NULL,
    tag TEXT NOT NULL,
    PRIMARY KEY (moment_id, tag)
);
CREATE INDEX IF NOT EXISTS moment_tags_by_tag ON moment_tags (tag);
"""


# The broadcaster_user_id 7TV's global emotes are stored under in
# channel_emotes. No channel has it.
GLOBAL_EMOTES_OWNER = 0

# The same for the settings that hold for every channel, in tuning.
TUNING_FOR_ALL = 0


def get_connection() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)

    # The moments table gained columns during M3. It only ever held test
    # data at that point, so that migration just recreated the table.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(moments)")}
    if columns and "reason" not in columns:
        conn.execute("DROP TABLE moments")

    conn.executescript(SCHEMA)

    # stream_elapsed_seconds was added later, after real moments had already
    # been captured - add it in place instead of dropping the table.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(moments)")}
    if "stream_elapsed_seconds" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN stream_elapsed_seconds INTEGER")

    columns = {row[1] for row in conn.execute("PRAGMA table_info(channel_keywords)")}
    if "weight" not in columns:
        conn.execute("ALTER TABLE channel_keywords ADD COLUMN weight REAL NOT NULL DEFAULT 1.0")

    columns = {row[1] for row in conn.execute("PRAGMA table_info(moments)")}
    if "clip_path" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN clip_path TEXT")

    # Started out as a binary accept/reject "feedback" column, replaced before
    # it ever shipped with a 1-5 "rating" scale (some clips are funny but
    # unlikely to go viral - that's a real middle ground, not just yes/no).
    # Renamed in place rather than adding a second column since the old one
    # never held real data.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(moments)")}
    if "rating" not in columns:
        if "feedback" in columns:
            conn.execute("ALTER TABLE moments RENAME COLUMN feedback TO rating")
        else:
            conn.execute("ALTER TABLE moments ADD COLUMN rating INTEGER")

    # The feedback->rating rename kept the old column's TEXT affinity, so
    # ratings were stored (and compared) as strings - "1" != 1, which silently
    # broke the dashboard's active-button check after a reload. Rebuild the
    # column with INTEGER affinity, converting the existing string values. The
    # UPDATE opens an implicit transaction, so this whole block needs an
    # explicit commit; the drop-if-exists makes it recover from a half-applied
    # run rather than tripping over a leftover rating_int column.
    types = {row[1]: (row[2] or "").upper() for row in conn.execute("PRAGMA table_info(moments)")}
    if types.get("rating") != "INTEGER":
        if "rating_int" in types:
            conn.execute("ALTER TABLE moments DROP COLUMN rating_int")
        conn.execute("ALTER TABLE moments ADD COLUMN rating_int INTEGER")
        conn.execute(
            "UPDATE moments SET rating_int = CAST(rating AS INTEGER) WHERE rating IS NOT NULL AND rating != ''"
        )
        conn.execute("ALTER TABLE moments DROP COLUMN rating")
        conn.execute("ALTER TABLE moments RENAME COLUMN rating_int TO rating")
        conn.commit()

    # Free-text notes the reviewer writes about what's good/bad in a moment -
    # the qualitative counterpart to the numeric rating, read back later to
    # inform detector weight tuning.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(moments)")}
    if "notes" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN notes TEXT")

    # A name the reviewer gives a moment, shown in the dashboard's queue in
    # place of what chat said most. NULL until one is given.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(moments)")}
    if "title" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN title TEXT")

    # Local speech-to-text of the cut clip (see transcriber.py) - filled in
    # asynchronously after the clip exists, so it's NULL for a while even on
    # a moment that will eventually have one.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(moments)")}
    if "transcript" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN transcript TEXT")

    # Local audio event/emotion tags (see audio_events.py) and video frame
    # embedding (see frame_encoder.py) - same "filled in asynchronously,
    # NULL until then" story as transcript. Pure data capture for a future
    # learned classifier; nothing reads these yet.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(moments)")}
    if "audio_events" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN audio_events TEXT")
    if "frame_embedding" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN frame_embedding BLOB")

    # Manual categorization tags, set from the dashboard while reviewing a
    # clip (see STREAM_TYPES/MOMENT_TYPES above) - human-labeled context
    # distinct from rating (how good) and notes (free text).
    columns = {row[1] for row in conn.execute("PRAGMA table_info(moments)")}
    if "stream_type" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN stream_type TEXT")
    if "moment_type" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN moment_type TEXT")

    # Local AudioSet sound-event tags + embedding (see sound_events.py) -
    # broader complement to audio_events.py's narrow SenseVoice vocabulary.
    # Same "filled in asynchronously, NULL until then" story as the rest.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(moments)")}
    if "sound_events" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN sound_events TEXT")
    if "sound_embedding" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN sound_embedding BLOB")

    # Which stretch of the broadcast a moment's clip holds: when its first
    # frame was broadcast (the stream's program clock, like the recorder's
    # segments) and how long it runs. A clip is cut on whole segments, so
    # this differs from the window it was asked for by a few seconds - and
    # without it chat can't be lined up with the picture. NULL for clips cut
    # before this was stored; the dashboard fills in the length when it
    # first shows one, and estimates the start.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(moments)")}
    if "clip_start" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN clip_start TEXT")
    if "clip_duration" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN clip_duration REAL")

    # A moment's file holds the clip and the footage either side of it: how
    # many seconds of it come before the clip's first frame, and how many
    # after its last. clip_start and clip_duration are still the clip's own,
    # so the file runs for context_before + clip_duration + context_after.
    # NULL where the file is the clip alone - an imported clip, or one from
    # when context was kept in files of its own next to the clip (see
    # scripts/join_context_clips.py).
    if "context_before" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN context_before REAL")
    if "context_after" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN context_after REAL")

    # When something cut out of a moment's footage was last downloaded from
    # the Trim dialog (see clip_trim.py) - what the queue marks a moment by
    # that an editor has already taken. NULL for one nobody has.
    if "downloaded_at" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN downloaded_at TEXT")

    # When a moment was first watched - its clip played, or its stream's VOD
    # opened - which the queue shows by a row's shade. NULL until then.
    if "watched_at" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN watched_at TEXT")

    # What is said in a moment's footage, line by line with its times, as
    # the reviewer corrected it (see subtitles.py) - JSON, made only when it
    # is asked for on the review page. Not the `transcript` above, which is
    # the clip's speech in one line, for a classifier. NULL until made.
    if "subtitles" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN subtitles TEXT")
    # Which stretches of the moment's file that transcript was heard from,
    # in clip time (see subtitles.spans_stored) - one cut with Trim may be
    # all that was transcribed. NULL for all of the file.
    if "subtitles_heard" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN subtitles_heard TEXT")

    # How many distinct people laughed around a moment, from
    # detector.SHORT_WINDOW_SECONDS before it fired to
    # detector.KEEP_LAUGHING_SECONDS after (see detector.laughing_people) -
    # what the queue can be ordered by, since of everything measured it told
    # a good clip from a poor one best. NULL where it was not counted: an
    # imported clip, or one stored before it was (scripts/backfill_laughing.py).
    if "laughing" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN laughing INTEGER")
    # How many people chatted in the detector's baseline window before the
    # moment fired (detector's baseline_unique_senders), and the chance from
    # its chat that it is rated 4 or 5 (see promise.py) - what the queue is
    # ordered by when the most promising come first. Both kept when the
    # moment closes; NULL where they were not: an imported clip, or one
    # stored before they were (scripts/backfill_promise.py).
    if "chatters" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN chatters INTEGER")
    if "promise" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN promise REAL")

    # A moment of a channel tracked for moments: no clip is cut of it as it
    # is found, only from its stream's VOD once it is asked for (see
    # streamers.moments_only). And where it is watched on its platform - its
    # stream's VOD, from a little before it - where that was found; NULL
    # otherwise.
    if "clip_on_request" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN clip_on_request INTEGER NOT NULL DEFAULT 0")
    if "watch_url" not in columns:
        conn.execute("ALTER TABLE moments ADD COLUMN watch_url TEXT")

    # Per-channel pause switch, independent of the global watching toggle -
    # lets one noisy/offline channel be paused without touching the rest of
    # the watchlist. Defaults to on so existing rows keep behaving as before.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(streamers)")}
    if "tracking_enabled" not in columns:
        conn.execute("ALTER TABLE streamers ADD COLUMN tracking_enabled INTEGER NOT NULL DEFAULT 1")

    # Whether a channel goes by settings of its own where it has them (see
    # tuning.py) or by the ones for all channels. Off to begin with, and
    # switching it off again leaves the channel's values where they are.
    if "own_tuning" not in columns:
        conn.execute("ALTER TABLE streamers ADD COLUMN own_tuning INTEGER NOT NULL DEFAULT 0")

    # Whether every stream of the channel is kept whole, from when it goes
    # live, without anyone starting the recording (see stream_recording.py).
    # Off to begin with: a recording is big.
    if "always_record" not in columns:
        conn.execute("ALTER TABLE streamers ADD COLUMN always_record INTEGER NOT NULL DEFAULT 0")

    # Whether a channel that is not tracked for clips has its chat kept all
    # the same - chat alone, stored and judged by nothing, for what can be
    # read from it afterwards. Off to begin with. A channel tracked for clips
    # has its chat kept anyway, and never has this on as well (see
    # set_streamer_tracking).
    if "chat_only" not in columns:
        conn.execute("ALTER TABLE streamers ADD COLUMN chat_only INTEGER NOT NULL DEFAULT 0")

    # Whether a channel tracked for clips has them made only when asked for:
    # its moments are found in its chat and told of, and no stream of it
    # comes in for them - a moment's clip is cut from the stream's VOD
    # afterwards (see main._cut_from_vod_background). Off to begin with, and
    # never on without tracking_enabled (see set_streamer_tracking).
    if "moments_only" not in columns:
        conn.execute("ALTER TABLE streamers ADD COLUMN moments_only INTEGER NOT NULL DEFAULT 0")

    # Whether a channel tracked for moments has each one's clip cut from its
    # stream's VOD by itself, as soon as the VOD holds it, rather than only
    # once it is asked for (see main._moment_kept). Off to begin with. Kept
    # whatever the channel is tracked for, and heeded only while it is
    # tracked for moments.
    if "moments_auto_cut" not in columns:
        conn.execute("ALTER TABLE streamers ADD COLUMN moments_auto_cut INTEGER NOT NULL DEFAULT 0")

    # Whether a Kick channel's stream is followed from its VOD, as Kick
    # writes it, rather than live - no browser needed to find it, footage
    # coming in up to a minute later (see recorder.ChannelRecorder.from_vod).
    # Off to begin with; heeded only for a Kick channel.
    if "stream_from_vod" not in columns:
        conn.execute("ALTER TABLE streamers ADD COLUMN stream_from_vod INTEGER NOT NULL DEFAULT 0")

    # Which platform a channel is on, and its id there (see platforms.py).
    # Every channel from before there were others is on Kick, where that id
    # is the one it is kept by here as well.
    if "platform" not in columns:
        conn.execute(f"ALTER TABLE streamers ADD COLUMN platform TEXT NOT NULL DEFAULT '{KICK}'")
    if "platform_user_id" not in columns:
        conn.execute("ALTER TABLE streamers ADD COLUMN platform_user_id TEXT")
        conn.execute("UPDATE streamers SET platform_user_id = CAST(broadcaster_user_id AS TEXT)")
        conn.commit()

    # What the channel's platform was last seen to list of its VODs once a
    # stream is over (platforms.VODS_*) - whether footage can still be had
    # from one then - and when that was seen. NULL until it has been asked
    # (see main._look_at_vod_access).
    if "vod_access" not in columns:
        conn.execute("ALTER TABLE streamers ADD COLUMN vod_access TEXT")
    if "vod_access_at" not in columns:
        conn.execute("ALTER TABLE streamers ADD COLUMN vod_access_at TEXT")

    # A reel's transcript, put right on the Reels page, and what goes with
    # it; the comments written there and the feedback on the reel (see the
    # reels table above, and reels.py).
    reel_columns = {row[1] for row in conn.execute("PRAGMA table_info(reels)")}
    for name, kind in (
        ("transcript", "TEXT"),
        ("heard", "TEXT"),
        ("transcript_edited", "INTEGER NOT NULL DEFAULT 0"),
        ("clip_stamp", "TEXT"),
        ("subtitles", "TEXT"),
        ("part_start", "REAL"),
        ("part_end", "REAL"),
        ("storyboard_comment", "TEXT"),
        ("render_comment", "TEXT"),
        ("render_note", "TEXT"),
        ("feedback", "TEXT"),
        ("feedback_sent", "INTEGER NOT NULL DEFAULT 0"),
        ("storyboard_answers", "TEXT"),
        ("variant_own", "TEXT"),
        ("kept_lines", "TEXT"),
        ("cut_lines", "TEXT"),
        ("chat_lines", "TEXT"),
    ):
        if name not in reel_columns:
            conn.execute(f"ALTER TABLE reels ADD COLUMN {name} {kind}")
    compilation_reel_columns = {row[1] for row in conn.execute("PRAGMA table_info(compilation_reels)")}
    for name in ("cut_lines", "chat_lines"):
        if name not in compilation_reel_columns:
            conn.execute(f"ALTER TABLE compilation_reels ADD COLUMN {name} TEXT")

    return conn


def add_streamer(conn: sqlite3.Connection, broadcaster_user_id: int, slug: str) -> None:
    """Puts a Kick channel on the watchlist, unless it is there already. Its
    Kick user id is the id it is kept by."""
    conn.execute(
        "INSERT OR IGNORE INTO streamers (broadcaster_user_id, slug, platform, platform_user_id) VALUES (?, ?, ?, ?)",
        (broadcaster_user_id, slug, KICK, str(broadcaster_user_id)),
    )
    conn.execute("DELETE FROM app_settings WHERE key = ?", (_removed_channel_key(KICK, str(broadcaster_user_id)),))
    conn.commit()


def add_platform_streamer(conn: sqlite3.Connection, platform: str, platform_user_id: str, slug: str) -> int:
    """Puts a channel of any other platform than Kick on the watchlist,
    under `slug` (see platforms.channel_name), and returns the id it is kept
    by - the one it has already if it is there. That id is a negative number
    given out here: Kick's ids, the other ids in the same column, are not."""
    found = conn.execute(
        "SELECT broadcaster_user_id FROM streamers WHERE platform = ? AND platform_user_id = ?",
        (platform, platform_user_id),
    ).fetchone()
    if found is not None:
        return found[0]
    # Added again after it was taken off the watchlist: under the id its
    # chat, moments and recordings were kept by.
    remembered = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?", (_removed_channel_key(platform, platform_user_id),)
    ).fetchone()
    if remembered is not None:
        key = int(remembered[0])
    else:
        # Never one a channel that was taken off the watchlist had: what
        # came of watching it may still be kept by it.
        key = _least_id(conn) - 1
    conn.execute(
        "INSERT INTO streamers (broadcaster_user_id, slug, platform, platform_user_id) VALUES (?, ?, ?, ?)",
        (key, slug, platform, platform_user_id),
    )
    conn.execute("DELETE FROM app_settings WHERE key = ?", (_removed_channel_key(platform, platform_user_id),))
    conn.commit()
    return key


# The tables whose rows are kept by a channel's id.
_KEPT_BY_ID = ("streamers", "chat_messages", "moments", "stream_recordings")


def _least_id(conn: sqlite3.Connection) -> int:
    """The lowest id anything is kept by, or remembered by (see
    remove_streamer) - 0 if none is below it."""
    least = 0
    for table in _KEPT_BY_ID:
        (lowest,) = conn.execute(f"SELECT coalesce(min(broadcaster_user_id), 0) FROM {table}").fetchone()
        least = min(least, lowest)
    for (value,) in conn.execute("SELECT value FROM app_settings WHERE key LIKE 'removed_channel:%'"):
        least = min(least, int(value))
    return least


def _removed_channel_key(platform: str, platform_user_id: str) -> str:
    """Where the id of a channel that was taken off the watchlist is kept,
    until it is added again (see remove_streamer)."""
    return f"removed_channel:{platform}:{platform_user_id}"


def was_removed(conn: sqlite3.Connection, broadcaster_user_id: int) -> bool:
    """Whether a channel that is not on the watchlist was taken off it -
    rather than never put on it here, as one subscribed some other way."""
    found = conn.execute(
        "SELECT 1 FROM app_settings WHERE key LIKE 'removed_channel:%' AND value = ?", (str(broadcaster_user_id),)
    ).fetchone()
    return found is not None


def replace_channel_keywords(
    conn: sqlite3.Connection, broadcaster_user_id: int, keyword_weights: dict[str, float]
) -> None:
    conn.execute("DELETE FROM channel_keywords WHERE broadcaster_user_id = ?", (broadcaster_user_id,))
    conn.executemany(
        "INSERT OR IGNORE INTO channel_keywords (broadcaster_user_id, keyword, weight) VALUES (?, ?, ?)",
        [(broadcaster_user_id, keyword.lower(), weight) for keyword, weight in keyword_weights.items()],
    )
    conn.commit()


def get_channel_keywords(conn: sqlite3.Connection, broadcaster_user_id: int) -> dict[str, float]:
    rows = conn.execute(
        "SELECT keyword, weight FROM channel_keywords WHERE broadcaster_user_id = ?", (broadcaster_user_id,)
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def replace_channel_emotes(
    conn: sqlite3.Connection, broadcaster_user_id: int, emotes: dict[str, tuple[str, int, int]]
) -> None:
    """Stores a channel's 7TV emotes - (emote id, width, height) by the
    name chat types - in place of whatever was stored for it before."""
    conn.execute("DELETE FROM channel_emotes WHERE broadcaster_user_id = ?", (broadcaster_user_id,))
    conn.executemany(
        "INSERT INTO channel_emotes (broadcaster_user_id, name, emote_id, width, height) VALUES (?, ?, ?, ?, ?)",
        [(broadcaster_user_id, name, *emote) for name, emote in emotes.items()],
    )
    conn.commit()


def get_channel_emotes(conn: sqlite3.Connection, broadcaster_user_id: int) -> dict[str, tuple[str, int, int]]:
    rows = conn.execute(
        "SELECT name, emote_id, width, height FROM channel_emotes WHERE broadcaster_user_id = ?",
        (broadcaster_user_id,),
    ).fetchall()
    return {row[0]: (row[1], row[2], row[3]) for row in rows}


def get_chat_emotes(conn: sqlite3.Connection, broadcaster_user_id: int) -> dict[str, tuple[str, int, int]]:
    """Every 7TV emote a word in a channel's chat can stand for: 7TV's
    global ones and the channel's own. Where both have an emote of the same
    name the channel's wins, as it does for its viewers."""
    return {
        **get_channel_emotes(conn, GLOBAL_EMOTES_OWNER),
        **get_channel_emotes(conn, broadcaster_user_id),
    }


def replace_channel_badges(
    conn: sqlite3.Connection, broadcaster_user_id: int, pictures: Iterable[channel_badges.Picture]
) -> None:
    """Stores a channel's subscriber badges in place of whatever was stored
    for it before."""
    conn.execute("DELETE FROM channel_badges WHERE broadcaster_user_id = ?", (broadcaster_user_id,))
    conn.executemany(
        "INSERT INTO channel_badges (broadcaster_user_id, tier, months, image) VALUES (?, ?, ?, ?)",
        [(broadcaster_user_id, picture.tier, picture.months, picture.image) for picture in pictures],
    )
    conn.commit()


def get_channel_badges(conn: sqlite3.Connection, broadcaster_user_id: int) -> list[channel_badges.Picture]:
    rows = conn.execute(
        "SELECT tier, months, image FROM channel_badges WHERE broadcaster_user_id = ? ORDER BY tier, months",
        (broadcaster_user_id,),
    ).fetchall()
    return [channel_badges.Picture(row[0], row[1], row[2]) for row in rows]


def set_chat_identity(
    conn: sqlite3.Connection, broadcaster_user_id: int, username: str, colour: str | None, badges: str
) -> None:
    """Stores a chatter's name colour and badges in a channel, in place of
    what was known of them there."""
    set_chat_identities(conn, [(broadcaster_user_id, username, colour, badges)])


def set_chat_identities(conn: sqlite3.Connection, identities: Iterable[tuple[int, str, str | None, str]]) -> None:
    """The same for several chatters - (channel id, name, colour, badges)
    each - in one go, with one commit."""
    conn.executemany(
        """
        INSERT INTO chat_identities (broadcaster_user_id, username, colour, badges) VALUES (?, ?, ?, ?)
        ON CONFLICT (broadcaster_user_id, username) DO UPDATE SET colour = excluded.colour, badges = excluded.badges
        """,
        identities,
    )
    conn.commit()


# How many names one lookup asks for at a time: under SQLite's limit on the
# parameters of a statement, also the lower one of older builds.
_IDENTITY_LOOKUP_CHUNK = 500


def get_chat_identities(
    conn: sqlite3.Connection, broadcaster_user_id: int, usernames: Iterable[str]
) -> dict[str, tuple[str | None, str]]:
    """(colour, badges) by name for those of the given chatters that are
    known in the channel."""
    names = sorted(set(usernames))
    identities: dict[str, tuple[str | None, str]] = {}
    for start in range(0, len(names), _IDENTITY_LOOKUP_CHUNK):
        chunk = names[start : start + _IDENTITY_LOOKUP_CHUNK]
        rows = conn.execute(
            f"""
            SELECT username, colour, badges FROM chat_identities
            WHERE broadcaster_user_id = ? AND username IN ({", ".join("?" * len(chunk))})
            """,
            (broadcaster_user_id, *chunk),
        ).fetchall()
        identities.update({row[0]: (row[1], row[2]) for row in rows})
    return identities


def get_streamers(conn: sqlite3.Connection, platform: str | None = None) -> list[sqlite3.Row]:
    """The watchlist, the channel added first first - or with `platform` the
    channels of that one."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT slug, broadcaster_user_id, added_at, tracking_enabled, chat_only, moments_only, moments_auto_cut,"
        " stream_from_vod,"
        " own_tuning, always_record, platform, platform_user_id, vod_access, vod_access_at"
        " FROM streamers WHERE ? IS NULL OR platform = ? ORDER BY added_at",
        (platform, platform),
    ).fetchall()


def get_streamer_by_slug(conn: sqlite3.Connection, slug: str) -> sqlite3.Row | None:
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT broadcaster_user_id, tracking_enabled, chat_only, moments_only, moments_auto_cut,"
        " stream_from_vod,"
        " own_tuning, always_record, platform, platform_user_id"
        " FROM streamers WHERE slug = ?",
        (slug,),
    ).fetchone()


def get_streamer_by_id(conn: sqlite3.Connection, broadcaster_user_id: int) -> sqlite3.Row | None:
    """A watched channel by its id, with the name it is on the watchlist
    under - for what starts from its chat, which may spell it otherwise."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT slug, broadcaster_user_id, tracking_enabled, chat_only, moments_only, moments_auto_cut,"
        " stream_from_vod,"
        " own_tuning, always_record, platform, platform_user_id"
        " FROM streamers WHERE broadcaster_user_id = ?",
        (broadcaster_user_id,),
    ).fetchone()


def rename_streamer(conn: sqlite3.Connection, broadcaster_user_id: int, slug: str) -> None:
    """Has a watched channel go by another name on the watchlist: the one it
    renamed itself to on its platform. What is kept of it by its id goes
    with it; what is kept by name stays under the old one. Raises
    sqlite3.IntegrityError if another watched channel goes by that name."""
    conn.execute("UPDATE streamers SET slug = ? WHERE broadcaster_user_id = ?", (slug, broadcaster_user_id))
    conn.commit()


def remove_streamer(conn: sqlite3.Connection, broadcaster_user_id: int) -> None:
    """Takes a channel off the watchlist, with what it had because it was
    on it: its emotes and keywords, its subscriber badges, its own settings.
    What came of watching it - chat, moments, recordings - stays (see
    remove_channel_chat for its chat), and so does its id (was_removed)."""
    row = conn.execute(
        "SELECT platform, platform_user_id FROM streamers WHERE broadcaster_user_id = ?", (broadcaster_user_id,)
    ).fetchone()
    if row is not None:
        # Remembered until it is added again: chat a platform still sends
        # of it is dropped meanwhile, and a channel of another platform than
        # Kick, which is kept by an id given out here, gets the same one
        # again (see add_platform_streamer).
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
            (_removed_channel_key(row[0], row[1]), str(broadcaster_user_id)),
        )
    for table in ("streamers", "channel_keywords", "channel_emotes", "channel_badges", "tuning"):
        conn.execute(f"DELETE FROM {table} WHERE broadcaster_user_id = ?", (broadcaster_user_id,))
    conn.commit()


# How many chat messages are removed in one commit. Removing a busy
# channel's chat at once would hold every other commit off for longer than
# the busy timeout - and with it the chat still coming in (see CHAT_CHUNK).
REMOVE_CHUNK = 5_000


def remove_channel_chat(conn: sqlite3.Connection, broadcaster_user_id: int) -> int:
    """Removes every chat message stored of a channel, and who its chatters
    were, a chunk at a time. Returns how many messages there were."""
    removed = 0
    while True:
        cursor = conn.execute(
            "DELETE FROM chat_messages WHERE rowid IN"
            " (SELECT rowid FROM chat_messages WHERE broadcaster_user_id = ? LIMIT ?)",
            (broadcaster_user_id, REMOVE_CHUNK),
        )
        conn.commit()
        removed += cursor.rowcount
        if cursor.rowcount < REMOVE_CHUNK:
            break
    conn.execute("DELETE FROM chat_identities WHERE broadcaster_user_id = ?", (broadcaster_user_id,))
    conn.commit()
    return removed


def get_streamer_tracking_enabled(conn: sqlite3.Connection, broadcaster_user_id: int) -> bool:
    row = conn.execute(
        "SELECT tracking_enabled FROM streamers WHERE broadcaster_user_id = ?", (broadcaster_user_id,)
    ).fetchone()
    return bool(row[0]) if row else True


def set_streamer_tracking(
    conn: sqlite3.Connection,
    broadcaster_user_id: int,
    enabled: bool,
    *,
    chat_only: bool = False,
    moments_only: bool = False,
) -> None:
    """Sets what a channel is tracked for: clips (`enabled`, which keeps its
    chat too) - made as they are found, or only when asked for
    (`moments_only`) - its chat alone (`chat_only`), or nothing. Never chat
    alone and clips both: clips win."""
    conn.execute(
        "UPDATE streamers SET tracking_enabled = ?, chat_only = ?, moments_only = ? WHERE broadcaster_user_id = ?",
        (
            1 if enabled else 0,
            1 if chat_only and not enabled else 0,
            1 if moments_only and enabled else 0,
            broadcaster_user_id,
        ),
    )
    conn.commit()


def set_vod_access(conn: sqlite3.Connection, broadcaster_user_id: int, access: str, at: datetime) -> None:
    """Keeps what a channel's platform was seen to list of its VODs once a
    stream is over (platforms.VODS_*), at `at`."""
    conn.execute(
        "UPDATE streamers SET vod_access = ?, vod_access_at = ? WHERE broadcaster_user_id = ?",
        (access, at.isoformat(), broadcaster_user_id),
    )
    conn.commit()


def set_streamer_moments_auto_cut(conn: sqlite3.Connection, broadcaster_user_id: int, enabled: bool) -> None:
    """Sets whether a channel tracked for moments has their clips cut from
    its stream's VOD by itself, or only when asked for."""
    conn.execute(
        "UPDATE streamers SET moments_auto_cut = ? WHERE broadcaster_user_id = ?",
        (1 if enabled else 0, broadcaster_user_id),
    )
    conn.commit()


def set_streamer_stream_from_vod(conn: sqlite3.Connection, broadcaster_user_id: int, enabled: bool) -> None:
    """Sets whether a Kick channel's stream is followed from its VOD rather
    than live."""
    conn.execute(
        "UPDATE streamers SET stream_from_vod = ? WHERE broadcaster_user_id = ?",
        (1 if enabled else 0, broadcaster_user_id),
    )
    conn.commit()


def set_streamer_always_record(conn: sqlite3.Connection, broadcaster_user_id: int, enabled: bool) -> None:
    conn.execute(
        "UPDATE streamers SET always_record = ? WHERE broadcaster_user_id = ?",
        (1 if enabled else 0, broadcaster_user_id),
    )
    conn.commit()


def set_streamer_own_tuning(conn: sqlite3.Connection, broadcaster_user_id: int, enabled: bool) -> None:
    conn.execute(
        "UPDATE streamers SET own_tuning = ? WHERE broadcaster_user_id = ?",
        (1 if enabled else 0, broadcaster_user_id),
    )
    conn.commit()


def get_tuning(conn: sqlite3.Connection, owner: int = TUNING_FOR_ALL) -> dict[str, str]:
    """The settings that were given a value, as stored (JSON by name): the
    ones for every channel, or with a channel's id that channel's own -
    whether or not it goes by them right now."""
    rows = conn.execute("SELECT name, value FROM tuning WHERE broadcaster_user_id = ?", (owner,)).fetchall()
    return {row[0]: row[1] for row in rows}


def get_tuning_in_force(conn: sqlite3.Connection, per_channel: Iterable[str] = ()) -> dict[int, dict[str, str]]:
    """Everything stored that the service is to go by, by owner: the
    settings for every channel (TUNING_FOR_ALL) and, by channel id, those of
    the channels that go by their own. Of a watched channel that does not,
    only the settings named in `per_channel`: the ones that are a channel's
    alone, whatever it goes by in the rest."""
    names = tuple(per_channel)
    rows = conn.execute(
        f"""
        SELECT tuning.broadcaster_user_id, tuning.name, tuning.value FROM tuning
        LEFT JOIN streamers ON streamers.broadcaster_user_id = tuning.broadcaster_user_id
        WHERE tuning.broadcaster_user_id = ? OR streamers.own_tuning = 1
           OR (streamers.own_tuning = 0 AND tuning.name IN ({", ".join("?" * len(names))}))
        """,
        (TUNING_FOR_ALL, *names),
    ).fetchall()
    in_force: dict[int, dict[str, str]] = {}
    for owner, name, value in rows:
        in_force.setdefault(owner, {})[name] = value
    return in_force


def replace_tuning(conn: sqlite3.Connection, owner: int, values: dict[str, str]) -> None:
    """Stores an owner's settings in place of whatever it had: a setting
    that is not among them goes back to having no value of its own."""
    conn.execute("DELETE FROM tuning WHERE broadcaster_user_id = ?", (owner,))
    conn.executemany(
        "INSERT INTO tuning (broadcaster_user_id, name, value) VALUES (?, ?, ?)",
        [(owner, name, value) for name, value in values.items()],
    )
    conn.commit()


# What the dashboard and the scripts read of a moment.
_MOMENT_COLUMNS = """
    id, broadcaster_user_id, channel_slug, detected_at, window_start, window_end, reason, score,
    message_count, baseline_message_rate, current_message_rate,
    emote_count, keyword_hits, stream_elapsed_seconds, clip_path, clip_start, clip_duration,
    context_before, context_after, downloaded_at, watched_at,
    rating, notes, title, transcript, audio_events, sound_events, stream_type, moment_type, subtitles,
    subtitles_heard, laughing, chatters, promise, clip_on_request, watch_url
"""


# When a moment's stream went live, as a julian day: when it was detected,
# less how far into the stream it was - or just when it was detected, where
# that was not recorded (an imported clip, or Kick's API not answering).
_STREAM_STARTED = "(julianday(detected_at) - COALESCE(stream_elapsed_seconds, 0) / 86400.0)"


def _moment_filter(
    channel_slug: str | None,
    unrated: bool,
    min_rating: int | None,
    downloaded: bool | None = None,
    on_disk: bool | None = None,
    tag: str | None = None,
    stream_started: tuple[str, str] | None = None,
) -> tuple[str, list]:
    """The WHERE clause (empty when nothing is filtered) and its parameters
    for the ways the dashboard narrows the list of moments down. `downloaded`
    keeps only the moments something cut out of them was downloaded from
    (True) or only the others (False); `on_disk` only the moments whose clip
    is kept here (True) or only those without one - a moment of a channel
    tracked for moments whose clip was never cut from the VOD, or one whose
    recording failed (False). None keeps both. `tag` keeps only the moments
    given that tag. `stream_started` keeps only the moments whose stream went
    live from the first time up to the second (UTC, "YYYY-MM-DDTHH:MM:SS"),
    so a stream that ran past midnight keeps all its moments on one day."""
    conditions: list[str] = []
    params: list = []
    if channel_slug:
        conditions.append("channel_slug = ?")
        params.append(channel_slug)
    if unrated:
        conditions.append("rating IS NULL")
    if min_rating is not None:
        conditions.append("rating >= ?")
        params.append(min_rating)
    if downloaded is not None:
        conditions.append("downloaded_at IS NOT NULL" if downloaded else "downloaded_at IS NULL")
    if on_disk is not None:
        conditions.append("clip_path IS NOT NULL" if on_disk else "clip_path IS NULL")
    if tag:
        conditions.append("id IN (SELECT moment_id FROM moment_tags WHERE tag = ?)")
        params.append(tag)
    if stream_started:
        conditions.append(f"{_STREAM_STARTED} >= julianday(?) AND {_STREAM_STARTED} < julianday(?)")
        params.extend(stream_started)
    return ("WHERE " + " AND ".join(conditions) if conditions else ""), params


def get_recent_moments(
    conn: sqlite3.Connection,
    limit: int = 50,
    offset: int = 0,
    channel_slug: str | None = None,
    *,
    unrated: bool = False,
    min_rating: int | None = None,
    downloaded: bool | None = None,
    on_disk: bool | None = None,
    tag: str | None = None,
    stream_started: tuple[str, str] | None = None,
    most_promising: bool = False,
) -> list[sqlite3.Row]:
    """Moments newest first, optionally only one channel's, only the ones
    not rated yet, only those rated `min_rating` or higher, or only those
    downloaded or not, or with their clip on disk or not, or only those given
    a tag (see _moment_filter). With
    `most_promising`, the most promising come first instead (`promise`, see
    promise.py), then those not yet given one by how many laughed around
    them, those with neither last, and newest first among equals."""
    conn.row_factory = sqlite3.Row
    where, params = _moment_filter(channel_slug, unrated, min_rating, downloaded, on_disk, tag, stream_started)
    order = "promise IS NULL, promise DESC, laughing IS NULL, laughing DESC, " if most_promising else ""
    return conn.execute(
        f"""
        SELECT {_MOMENT_COLUMNS}
        FROM moments
        {where}
        ORDER BY {order}detected_at DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    ).fetchall()


def get_moment(conn: sqlite3.Connection, moment_id: int) -> sqlite3.Row | None:
    conn.row_factory = sqlite3.Row
    return conn.execute(f"SELECT {_MOMENT_COLUMNS} FROM moments WHERE id = ?", (moment_id,)).fetchone()


def count_moments(
    conn: sqlite3.Connection,
    channel_slug: str | None = None,
    *,
    unrated: bool = False,
    min_rating: int | None = None,
    downloaded: bool | None = None,
    on_disk: bool | None = None,
    tag: str | None = None,
    stream_started: tuple[str, str] | None = None,
) -> int:
    where, params = _moment_filter(channel_slug, unrated, min_rating, downloaded, on_disk, tag, stream_started)
    return conn.execute(f"SELECT COUNT(*) FROM moments {where}", params).fetchone()[0]


def get_stream_starts(conn: sqlite3.Connection, channel_slug: str | None = None) -> list[str]:
    """When the streams moments were found in went live (UTC,
    "YYYY-MM-DDTHH:MM:SSZ"; see _STREAM_STARTED), each once - all channels',
    or one's."""
    where, params = ("WHERE channel_slug = ?", [channel_slug]) if channel_slug else ("", [])
    rows = conn.execute(
        f"SELECT DISTINCT strftime('%Y-%m-%dT%H:%M:%SZ', {_STREAM_STARTED}) FROM moments {where}", params
    )
    return [started for (started,) in rows if started]


def count_moments_between(conn: sqlite3.Connection, since: str, until: str) -> dict[str, int]:
    """How many moments each channel had detected from `since` up to
    `until` (UTC, as "YYYY-MM-DDTHH:MM:SS")."""
    rows = conn.execute(
        "SELECT channel_slug, COUNT(*) FROM moments WHERE detected_at >= ? AND detected_at < ? GROUP BY channel_slug",
        (since, until),
    )
    return {channel: count for channel, count in rows}


def count_moments_with_clip(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM moments WHERE clip_path IS NOT NULL").fetchone()[0]


def get_moments_missing_taste_data(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Moments with a clip but missing transcript/audio_events/frame_embedding/
    sound_events/sound_embedding - e.g. imported via import_clip.py/
    import_clips_dir.py, which don't go through the live pipeline's
    background tasks. See scripts/backfill_taste.py.
    """
    conn.row_factory = sqlite3.Row
    return conn.execute(
        """
        SELECT id, channel_slug, clip_path, clip_duration, context_before, context_after,
               transcript, audio_events, frame_embedding, sound_events, sound_embedding
        FROM moments
        WHERE clip_path IS NOT NULL
          AND (transcript IS NULL OR audio_events IS NULL OR frame_embedding IS NULL
               OR sound_events IS NULL OR sound_embedding IS NULL)
        ORDER BY id
        """
    ).fetchall()


def get_moment_channels(conn: sqlite3.Connection) -> list[str]:
    """Distinct channels that have at least one moment, for the dashboard filter -
    covers channels no longer on the watchlist too, so their past moments stay filterable.
    """
    conn.row_factory = sqlite3.Row
    return [row[0] for row in conn.execute("SELECT DISTINCT channel_slug FROM moments ORDER BY channel_slug")]


def get_moment_names(conn: sqlite3.Connection, broadcaster_user_id: int) -> list[str]:
    """The names a channel's moments are stored under - more than one if it
    renamed itself - the one of its newest moment first."""
    return [
        row[0]
        for row in conn.execute(
            "SELECT channel_slug FROM moments WHERE broadcaster_user_id = ?"
            " GROUP BY channel_slug ORDER BY MAX(id) DESC",
            (broadcaster_user_id,),
        )
    ]


def get_chat_between(
    conn: sqlite3.Connection, channel_slug: str, start: datetime, end: datetime, limit: int = 2000
) -> list[sqlite3.Row]:
    """One channel's chat that arrived from `start` up to and including
    `end`, oldest first - at most `limit` messages, the earliest ones.

    The bounds are compared as text, which works because every stored
    received_at is a UTC ISO timestamp; older rows end in "Z" and carry
    milliseconds rather than "+00:00" and microseconds, which can only
    misplace a message by less than a millisecond.
    """
    conn.row_factory = sqlite3.Row
    return conn.execute(
        """
        SELECT message_id, received_at, sender_username, content
        FROM chat_messages
        WHERE channel_slug = ? AND received_at BETWEEN ? AND ?
        ORDER BY received_at
        LIMIT ?
        """,
        (channel_slug, start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat(), limit),
    ).fetchall()


def get_channel_chat_between(
    conn: sqlite3.Connection, broadcaster_user_id: int, start: datetime, end: datetime, limit: int = 2000
) -> list[sqlite3.Row]:
    """As get_chat_between, for a channel told by its id rather than by the
    name its chat came under. That name is Kick's own spelling (all in small
    letters), so it is not what to look chat up by for something that has
    the channel's name from the watchlist - a stream recording."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        """
        SELECT received_at, sender_username, content
        FROM chat_messages
        WHERE broadcaster_user_id = ? AND received_at BETWEEN ? AND ?
        ORDER BY received_at
        LIMIT ?
        """,
        (
            broadcaster_user_id,
            start.astimezone(timezone.utc).isoformat(),
            end.astimezone(timezone.utc).isoformat(),
            limit,
        ),
    ).fetchall()


# How many rows of a channel's chat one statement reads at a time, where
# chat is gone through in bulk.
CHAT_CHUNK = 20_000


def iter_channel_chat_between(
    conn: sqlite3.Connection, broadcaster_user_id: int, start: datetime, end: datetime, *, whole: bool = False
) -> Iterator[sqlite3.Row]:
    """As get_channel_chat_between, but every message there is, one at a
    time and with no name to it - for what goes through the chat of a
    stream of hours to count it and keeps none of it. `whole` adds who wrote
    each message and the emotes Kick found in it: what the detector is fed,
    for what replays the stretch.

    It is read a chunk at a time, each with a statement that is over before
    its rows are handed out: a statement left open while its rows are worked
    through keeps the database locked against the webhook's writes for as
    long as that takes. A chunk goes on from the last message of the one
    before - told by when it arrived and, among those that arrived at the
    same instant, by its row - so a message that arrives meanwhile moves
    none of the others."""
    conn.row_factory = sqlite3.Row
    columns = "received_at, content, rowid" + (", sender_username, emotes" if whole else "")
    last = end.astimezone(timezone.utc).isoformat()
    # Rows are numbered from 1, so to begin with none of the stretch is behind.
    arrived, row = start.astimezone(timezone.utc).isoformat(), 0
    while True:
        rows = conn.execute(
            f"""
            SELECT {columns}
            FROM chat_messages
            WHERE broadcaster_user_id = ? AND received_at BETWEEN ? AND ? AND (received_at > ? OR rowid > ?)
            ORDER BY received_at, rowid
            LIMIT ?
            """,
            (broadcaster_user_id, arrived, last, arrived, row, CHAT_CHUNK),
        ).fetchall()
        yield from rows
        if len(rows) < CHAT_CHUNK:
            return
        arrived, row = rows[-1]["received_at"], rows[-1]["rowid"]


def get_channel_moment_windows(
    conn: sqlite3.Connection, broadcaster_user_id: int, start: datetime, end: datetime
) -> list[sqlite3.Row]:
    """When the reaction of each of a channel's moments ran (`window_start`,
    `window_end`, on chat's clock), for those that ran at any time from
    `start` to `end`, oldest first. The channel is told by its id, and the
    bounds are compared as text, both as in get_channel_chat_between."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        """
        SELECT id, window_start, window_end
        FROM moments
        WHERE broadcaster_user_id = ? AND window_end >= ? AND window_start <= ?
        ORDER BY window_start
        """,
        (broadcaster_user_id, start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat()),
    ).fetchall()


def get_chat_name(conn: sqlite3.Connection, broadcaster_user_id: int) -> str | None:
    """The name a channel's chat is stored under - the one its newest
    message came with - or None if none is stored. It is also the name its
    moments have, and what is kept by channel name is kept under."""
    row = conn.execute(
        "SELECT channel_slug FROM chat_messages WHERE broadcaster_user_id = ? ORDER BY received_at DESC LIMIT 1",
        (broadcaster_user_id,),
    ).fetchone()
    return row[0] if row else None


# -- a channel's stored chat as a whole (the Analyze page, see chat_stats.py) --
#
# A stretch of chat is given as when it starts and when it ends, and holds
# what arrived from the start up to, but not at, the end - so two stretches
# that follow each other share no message. The bounds are compared as text,
# as in get_chat_between.


def _folded(text: str | None) -> str:
    return (text or "").casefold()


def _chat_filter(
    conn: sqlite3.Connection,
    broadcaster_user_id: int,
    start: datetime,
    end: datetime,
    sender: str | None = None,
    text: str | None = None,
) -> tuple[str, list]:
    """The WHERE clause, and its parameters, for a stretch of a channel's
    chat - narrowed to what one chatter wrote (`sender`, in whatever case)
    and to the messages that have `text` in them, however that is capitalised
    in either."""
    conditions = ["broadcaster_user_id = ?", "received_at >= ?", "received_at < ?"]
    params: list = [broadcaster_user_id, start.astimezone(timezone.utc).isoformat()]
    params.append(end.astimezone(timezone.utc).isoformat())
    if sender:
        conditions.append("sender_username = ? COLLATE NOCASE")
        params.append(sender)
    if text:
        # SQLite's own LIKE folds the case of A to Z and nothing else, which
        # is not enough for a chat that is not written in English.
        conn.create_function("folded", 1, _folded, deterministic=True)
        conditions.append("instr(folded(content), ?) > 0")
        params.append(text.casefold())
    return "WHERE " + " AND ".join(conditions), params


def get_chat_channel_ids(conn: sqlite3.Connection) -> list[int]:
    """The id of every channel that has chat stored, on the watchlist or not.

    Asked on every load of a page, so it must not read all of the chat to
    tell a handful of channels apart: it steps through the index from one
    channel's first entry to the next one's."""
    rows = conn.execute(
        """
        WITH RECURSIVE channel(id) AS (
            SELECT MIN(broadcaster_user_id) FROM chat_messages
            UNION ALL
            SELECT (SELECT MIN(broadcaster_user_id) FROM chat_messages WHERE broadcaster_user_id > channel.id)
            FROM channel WHERE channel.id IS NOT NULL
        )
        SELECT id FROM channel WHERE id IS NOT NULL
        """
    ).fetchall()
    return [row[0] for row in rows]


def get_chat_span(conn: sqlite3.Connection, broadcaster_user_id: int) -> tuple[str, str] | None:
    """When a channel's oldest and newest stored messages arrived, or None
    if it has none."""
    ends = [
        conn.execute(
            f"SELECT received_at FROM chat_messages WHERE broadcaster_user_id = ? ORDER BY received_at {order} LIMIT 1",
            (broadcaster_user_id,),
        ).fetchone()
        for order in ("ASC", "DESC")
    ]
    return (ends[0][0], ends[1][0]) if ends[0] else None


def get_chat_sessions(
    conn: sqlite3.Connection,
    broadcaster_user_id: int,
    *,
    gap_seconds: float,
    min_messages: int,
    min_seconds: float,
    limit: int,
    newest: int,
) -> list[sqlite3.Row]:
    """A channel's chat as the sessions it came in, the newest first: when
    the first and the last message of each arrived, and how many there were.
    A session is chat with no silence longer than `gap_seconds` in it; one
    of fewer than `min_messages`, or one that is over within `min_seconds`,
    is left out, and at most `limit` are returned. Only the `newest` that
    many messages are looked at, so that the cost does not grow with
    everything that was ever stored."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        """
        WITH timed AS (
            SELECT received_at, julianday(received_at) AS day FROM (
                SELECT received_at FROM chat_messages
                WHERE broadcaster_user_id = ? ORDER BY received_at DESC LIMIT ?
            )
        ), stepped AS (
            SELECT received_at, day - LAG(day) OVER (ORDER BY received_at) AS silence FROM timed
        ), numbered AS (
            SELECT received_at, SUM(silence IS NOT NULL AND silence > ?) OVER (ORDER BY received_at) AS session
            FROM stepped
        )
        SELECT MIN(received_at) AS first, MAX(received_at) AS last, COUNT(*) AS messages
        FROM numbered GROUP BY session
        HAVING COUNT(*) >= ? AND julianday(MAX(received_at)) - julianday(MIN(received_at)) >= ?
        ORDER BY session DESC LIMIT ?
        """,
        (broadcaster_user_id, newest, gap_seconds / 86400, min_messages, min_seconds / 86400, limit),
    ).fetchall()


def count_channel_chat(
    conn: sqlite3.Connection,
    broadcaster_user_id: int,
    start: datetime,
    end: datetime,
    *,
    sender: str | None = None,
    text: str | None = None,
) -> int:
    """How many messages a stretch of a channel's chat holds (see
    _chat_filter)."""
    where, params = _chat_filter(conn, broadcaster_user_id, start, end, sender, text)
    return conn.execute(f"SELECT COUNT(*) FROM chat_messages {where}", params).fetchone()[0]


def iter_channel_chat(
    conn: sqlite3.Connection,
    broadcaster_user_id: int,
    start: datetime,
    end: datetime,
    *,
    limit: int,
    sender: str | None = None,
    text: str | None = None,
) -> Iterable[sqlite3.Row]:
    """A stretch of a channel's chat (see _chat_filter), the newest message
    first and at most `limit` of them.

    It is read a chunk at a time, each with a statement that is over before
    its rows are handed out: a statement left open while its rows are worked
    through keeps the database locked against the webhook's writes for as
    long as that takes. The stretch must not reach into the future, or a
    message arriving meanwhile would move the ones behind it."""
    conn.row_factory = sqlite3.Row
    where, params = _chat_filter(conn, broadcaster_user_id, start, end, sender, text)
    handed_out = 0
    while handed_out < limit:
        rows = conn.execute(
            f"""
            SELECT message_id, received_at, sender_username, content FROM chat_messages {where}
            ORDER BY received_at DESC LIMIT ? OFFSET ?
            """,
            (*params, min(CHAT_CHUNK, limit - handed_out), handed_out),
        ).fetchall()
        yield from rows
        handed_out += len(rows)
        if len(rows) < CHAT_CHUNK:
            return


def search_channel_chat(
    conn: sqlite3.Connection,
    broadcaster_user_id: int,
    start: datetime,
    end: datetime,
    *,
    sender: str | None = None,
    text: str | None = None,
    newest_first: bool = True,
    limit: int = 100,
    offset: int = 0,
) -> list[sqlite3.Row]:
    """One page of what a search of a stretch of a channel's chat finds (see
    _chat_filter; count_channel_chat says how many that is in all)."""
    conn.row_factory = sqlite3.Row
    where, params = _chat_filter(conn, broadcaster_user_id, start, end, sender, text)
    return conn.execute(
        f"""
        SELECT message_id, received_at, sender_username, content FROM chat_messages {where}
        ORDER BY received_at {"DESC" if newest_first else "ASC"} LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    ).fetchall()


def get_chat_around(
    conn: sqlite3.Connection, broadcaster_user_id: int, message_id: str, *, before: int, after: int
) -> list[sqlite3.Row] | None:
    """A message of a channel's chat with what was written around it, in the
    order it arrived: up to `before` messages ahead of it and `after`
    behind. None if the channel has no such message."""
    conn.row_factory = sqlite3.Row
    found = conn.execute(
        "SELECT received_at FROM chat_messages WHERE message_id = ? AND broadcaster_user_id = ?",
        (message_id, broadcaster_user_id),
    ).fetchone()
    if found is None:
        return None
    columns = "SELECT message_id, received_at, sender_username, content FROM chat_messages"
    earlier = conn.execute(
        f"{columns} WHERE broadcaster_user_id = ? AND received_at < ? ORDER BY received_at DESC LIMIT ?",
        (broadcaster_user_id, found["received_at"], before),
    ).fetchall()
    # The message itself is the first of these, unless another arrived in
    # the very same instant.
    later = conn.execute(
        f"{columns} WHERE broadcaster_user_id = ? AND received_at >= ? ORDER BY received_at LIMIT ?",
        (broadcaster_user_id, found["received_at"], after + 1),
    ).fetchall()
    return [*reversed(earlier), *later]


def get_chatter_counts(
    conn: sqlite3.Connection, broadcaster_user_id: int, start: datetime, end: datetime
) -> list[tuple[str, int]]:
    """Everyone who wrote in a stretch of a channel's chat and how many
    messages each, the most active first."""
    where, params = _chat_filter(conn, broadcaster_user_id, start, end)
    rows = conn.execute(
        f"""
        SELECT sender_username, COUNT(*) FROM chat_messages {where}
        GROUP BY sender_username ORDER BY COUNT(*) DESC, sender_username
        """,
        params,
    ).fetchall()
    return [(row[0] or "", row[1]) for row in rows]


def count_channel_chatters(conn: sqlite3.Connection, broadcaster_user_id: int, start: datetime, end: datetime) -> int:
    """How many different people wrote in a stretch of a channel's chat."""
    where, params = _chat_filter(conn, broadcaster_user_id, start, end)
    return conn.execute(f"SELECT COUNT(DISTINCT sender_username) FROM chat_messages {where}", params).fetchone()[0]


def count_returning_chatters(
    conn: sqlite3.Connection, broadcaster_user_id: int, start: datetime, end: datetime
) -> int | None:
    """How many of those who wrote in a stretch of a channel's chat had
    written there before it - or None if no chat is stored from before it,
    which leaves nothing to tell a new chatter by."""
    where, params = _chat_filter(conn, broadcaster_user_id, start, end)
    before = (broadcaster_user_id, start.astimezone(timezone.utc).isoformat())
    earlier = "FROM chat_messages WHERE broadcaster_user_id = ? AND received_at < ?"
    if conn.execute(f"SELECT 1 {earlier} LIMIT 1", before).fetchone() is None:
        return None
    return conn.execute(
        f"""
        SELECT COUNT(*) FROM (
            SELECT sender_username FROM chat_messages {where}
            INTERSECT
            SELECT sender_username {earlier}
        )
        """,
        (*params, *before),
    ).fetchone()[0]


def get_first_message_time(conn: sqlite3.Connection, broadcaster_user_id: int, sender: str) -> str | None:
    """When the oldest stored message of a chatter in a channel arrived."""
    return conn.execute(
        """
        SELECT MIN(received_at) FROM chat_messages
        WHERE broadcaster_user_id = ? AND sender_username = ? COLLATE NOCASE
        """,
        (broadcaster_user_id, sender),
    ).fetchone()[0]


def get_moment_times(
    conn: sqlite3.Connection, broadcaster_user_id: int, start: datetime, end: datetime, *, not_for: str
) -> list[str]:
    """When each moment of a channel in a stretch of time was detected, the
    oldest first. Moments stored for the reason `not_for` are left out: a
    clip imported from elsewhere is a moment in name only, "detected" when
    it was imported."""
    rows = conn.execute(
        """
        SELECT detected_at FROM moments
        WHERE broadcaster_user_id = ? AND detected_at >= ? AND detected_at < ? AND reason != ?
        ORDER BY detected_at
        """,
        (
            broadcaster_user_id,
            start.astimezone(timezone.utc).isoformat(),
            end.astimezone(timezone.utc).isoformat(),
            not_for,
        ),
    ).fetchall()
    return [row[0] for row in rows]


def insert_chat_message(
    conn: sqlite3.Connection,
    *,
    message_id: str,
    broadcaster_user_id: int,
    channel_slug: str,
    sender_username: str,
    content: str,
    emotes_json: str,
    created_at: str,
    received_at: str,
) -> bool:
    """Stores a chat message. Returns False if a message with this id was
    already stored (a redelivered webhook), in which case nothing changes."""
    row = (
        message_id, broadcaster_user_id, channel_slug, sender_username, content, emotes_json, created_at, received_at
    )
    return message_id in insert_chat_messages(conn, [row])


# A chat message as it is stored: its id, the channel's id and name, who
# wrote it, what it says, its emotes as JSON, when the platform says it was
# sent and when it arrived (both ISO).
ChatRow = tuple[str, int, str, str, str, str, str, str]


def insert_chat_messages(conn: sqlite3.Connection, rows: Iterable[ChatRow]) -> set[str]:
    """Stores chat messages in one go, with one commit however many there
    are - each commit is a tenth of a second on a spinning disk. Returns the
    ids of those that were not stored already; a message given twice is new
    once."""
    new: set[str] = set()
    for row in rows:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO chat_messages
                (message_id, broadcaster_user_id, channel_slug, sender_username, content, emotes, created_at,
                 received_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            row,
        )
        if cursor.rowcount == 1:
            new.add(row[0])
    conn.commit()
    return new


def insert_moment(
    conn: sqlite3.Connection,
    *,
    broadcaster_user_id: int,
    channel_slug: str,
    window_start: str,
    window_end: str,
    reason: str,
    score: float,
    message_count: int,
    baseline_message_rate: float,
    current_message_rate: float,
    emote_count: int,
    keyword_hits: int,
    stream_elapsed_seconds: int | None = None,
    detected_at: str | None = None,
    clip_on_request: bool = False,
) -> int:
    """Stores a moment and returns its id. It is detected now unless
    `detected_at` says when - for one found afterwards, in the chat of a
    stream that was kept whole (see recording_moments.py). `clip_on_request`:
    its clip is cut only when asked for, from its stream's VOD."""
    cursor = conn.execute(
        """
        INSERT INTO moments
            (broadcaster_user_id, channel_slug, window_start, window_end, reason, score,
             message_count, baseline_message_rate, current_message_rate, emote_count, keyword_hits,
             stream_elapsed_seconds, clip_on_request, detected_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')))
        """,
        (
            broadcaster_user_id,
            channel_slug,
            window_start,
            window_end,
            reason,
            score,
            message_count,
            baseline_message_rate,
            current_message_rate,
            emote_count,
            keyword_hits,
            stream_elapsed_seconds,
            1 if clip_on_request else 0,
            detected_at,
        ),
    )
    conn.commit()
    return cursor.lastrowid


def delete_moment(conn: sqlite3.Connection, moment_id: int) -> None:
    """Removes a moment's row and its tags - its files are the caller's to
    remove."""
    conn.execute("DELETE FROM moment_tags WHERE moment_id = ?", (moment_id,))
    conn.execute("DELETE FROM moments WHERE id = ?", (moment_id,))
    conn.commit()


def count_moments_by_channel(conn: sqlite3.Connection) -> dict[int, int]:
    """How many moments each channel has, by its id."""
    return dict(conn.execute("SELECT broadcaster_user_id, COUNT(*) FROM moments GROUP BY broadcaster_user_id"))


def get_channel_moments(conn: sqlite3.Connection, broadcaster_user_id: int) -> list[sqlite3.Row]:
    """Every moment of a channel, by its id: what goes with it when it is
    removed with everything that came of watching it."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT id, channel_slug, clip_path FROM moments WHERE broadcaster_user_id = ? ORDER BY id",
        (broadcaster_user_id,),
    ).fetchall()


def get_moments_with_clip_alone(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Moments whose clip file is recorded as holding the clip and nothing
    else - among them the ones cut when the footage either side of a clip
    was kept in files of its own. See scripts/join_context_clips.py."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        """
        SELECT id, channel_slug, clip_path, clip_duration
        FROM moments
        WHERE clip_path IS NOT NULL AND context_before IS NULL AND context_after IS NULL
        ORDER BY id
        """
    ).fetchall()


def update_moment_clip_path(
    conn: sqlite3.Connection,
    moment_id: int,
    clip_path: str,
    clip_start: str | None = None,
    clip_duration: float | None = None,
    context_before: float | None = None,
    context_after: float | None = None,
) -> None:
    """Records a moment's clip and, where it is known, the stretch of the
    broadcast it holds (see the clip_start/clip_duration columns) and how
    much footage its file has on either side of it (context_before/_after)."""
    conn.execute(
        """
        UPDATE moments
        SET clip_path = ?, clip_start = ?, clip_duration = ?, context_before = ?, context_after = ?
        WHERE id = ?
        """,
        (clip_path, clip_start, clip_duration, context_before, context_after, moment_id),
    )
    conn.commit()


def clear_moment_clip(conn: sqlite3.Connection, moment_id: int) -> None:
    """Forgets a moment's file and what was tied to its seconds - the
    stretch of the broadcast it held and its transcript (`subtitles`) - and
    keeps everything else of the moment: its chat figures, rating, notes,
    title, tags and where it is watched in its VOD. A moment of a channel
    tracked for moments can then have its clip cut from the VOD anew."""
    conn.execute(
        """
        UPDATE moments
        SET clip_path = NULL, clip_start = NULL, clip_duration = NULL, context_before = NULL,
            context_after = NULL, subtitles = NULL, subtitles_heard = NULL
        WHERE id = ?
        """,
        (moment_id,),
    )
    conn.commit()


def old_weak_clips(conn: sqlite3.Connection, before: str, keep_rating: int) -> list[sqlite3.Row]:
    """The moments that still have a clip on the disk, were detected before
    `before` (UTC, as "YYYY-MM-DDTHH:MM:SS") and are rated under
    `keep_rating` or not at all - what "Delete old clips" on the Health page
    removes the files of. Oldest first."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        f"""
        SELECT {_MOMENT_COLUMNS} FROM moments
        WHERE clip_path IS NOT NULL AND detected_at < ? AND (rating IS NULL OR rating < ?)
        ORDER BY detected_at, id
        """,
        (before, keep_rating),
    ).fetchall()


def update_moment_context(
    conn: sqlite3.Connection, moment_id: int, clip_duration: float, context_before: float, context_after: float
) -> None:
    """Records that a moment's file now also holds the footage either side
    of its clip - what joining its context clips into it makes true."""
    conn.execute(
        "UPDATE moments SET clip_duration = ?, context_before = ?, context_after = ? WHERE id = ?",
        (clip_duration, context_before, context_after, moment_id),
    )
    conn.commit()


def update_moment_clip_duration(conn: sqlite3.Connection, moment_id: int, clip_duration: float) -> None:
    conn.execute("UPDATE moments SET clip_duration = ? WHERE id = ?", (clip_duration, moment_id))
    conn.commit()


def update_moment_transcript(conn: sqlite3.Connection, moment_id: int, transcript: str) -> None:
    conn.execute("UPDATE moments SET transcript = ? WHERE id = ?", (transcript, moment_id))
    conn.commit()


def update_moment_subtitles(conn: sqlite3.Connection, moment_id: int, subtitles: str) -> None:
    conn.execute("UPDATE moments SET subtitles = ? WHERE id = ?", (subtitles, moment_id))
    conn.commit()


def update_moment_heard(conn: sqlite3.Connection, moment_id: int, subtitles: str, heard: str | None) -> None:
    """A moment's transcript together with which stretches of its file it
    was heard from (None: all of it)."""
    conn.execute("UPDATE moments SET subtitles = ?, subtitles_heard = ? WHERE id = ?", (subtitles, heard, moment_id))
    conn.commit()


def update_moment_heard_spans(conn: sqlite3.Connection, moment_id: int, heard: str | None) -> None:
    conn.execute("UPDATE moments SET subtitles_heard = ? WHERE id = ?", (heard, moment_id))
    conn.commit()


def update_moment_audio_events(conn: sqlite3.Connection, moment_id: int, audio_events: str) -> None:
    conn.execute("UPDATE moments SET audio_events = ? WHERE id = ?", (audio_events, moment_id))
    conn.commit()


def update_moment_frame_embedding(conn: sqlite3.Connection, moment_id: int, frame_embedding: bytes) -> None:
    conn.execute("UPDATE moments SET frame_embedding = ? WHERE id = ?", (frame_embedding, moment_id))
    conn.commit()


def update_moment_sound_events(conn: sqlite3.Connection, moment_id: int, sound_events: str) -> None:
    conn.execute("UPDATE moments SET sound_events = ? WHERE id = ?", (sound_events, moment_id))
    conn.commit()


def update_moment_sound_embedding(conn: sqlite3.Connection, moment_id: int, sound_embedding: bytes) -> None:
    conn.execute("UPDATE moments SET sound_embedding = ? WHERE id = ?", (sound_embedding, moment_id))
    conn.commit()


def update_moment_stream_type(conn: sqlite3.Connection, moment_id: int, stream_type: str | None) -> None:
    conn.execute("UPDATE moments SET stream_type = ? WHERE id = ?", (stream_type, moment_id))
    conn.commit()


def update_moment_type(conn: sqlite3.Connection, moment_id: int, moment_type: str | None) -> None:
    conn.execute("UPDATE moments SET moment_type = ? WHERE id = ?", (moment_type, moment_id))
    conn.commit()


def update_moment_rating(conn: sqlite3.Connection, moment_id: int, rating: int | None) -> None:
    conn.execute("UPDATE moments SET rating = ? WHERE id = ?", (rating, moment_id))
    conn.commit()


def update_moment_downloaded(conn: sqlite3.Connection, moment_id: int, downloaded_at: str) -> None:
    conn.execute("UPDATE moments SET downloaded_at = ? WHERE id = ?", (downloaded_at, moment_id))
    conn.commit()


def mark_moment_watched(conn: sqlite3.Connection, moment_id: int, watched_at: str) -> bool:
    """Notes that a moment has been watched, keeping when it first was.
    False where there is no such moment."""
    cursor = conn.execute(
        "UPDATE moments SET watched_at = COALESCE(watched_at, ?) WHERE id = ?",
        (watched_at, moment_id),
    )
    conn.commit()
    return cursor.rowcount > 0


def update_moment_window_end(conn: sqlite3.Connection, moment_id: int, window_end: str) -> None:
    conn.execute("UPDATE moments SET window_end = ? WHERE id = ?", (window_end, moment_id))
    conn.commit()


def update_moment_laughing(conn: sqlite3.Connection, moment_id: int, laughing: int) -> None:
    conn.execute("UPDATE moments SET laughing = ? WHERE id = ?", (laughing, moment_id))
    conn.commit()


def update_moment_promise(conn: sqlite3.Connection, moment_id: int, chatters: int, promise: float) -> None:
    """Records how many people chatted before a moment fired and the chance,
    from that, its laughing and its length, that it is rated 4 or 5 (see
    promise.py)."""
    conn.execute("UPDATE moments SET chatters = ?, promise = ? WHERE id = ?", (chatters, promise, moment_id))
    conn.commit()


def get_moments_without_promise(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Moments the detector made whose laughing was counted but which have no
    promise yet - stored before it was kept. See scripts/backfill_promise.py."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        """
        SELECT id, broadcaster_user_id, channel_slug, window_start, window_end, laughing, chatters
        FROM moments
        WHERE promise IS NULL AND laughing IS NOT NULL AND reason != 'manual_import'
        ORDER BY id
        """
    ).fetchall()


def update_moment_watch_url(conn: sqlite3.Connection, moment_id: int, watch_url: str) -> None:
    """Records where a moment is watched on its platform: its stream's VOD,
    from a little before it."""
    conn.execute("UPDATE moments SET watch_url = ? WHERE id = ?", (watch_url, moment_id))
    conn.commit()


def get_moments_without_laughing(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Moments the detector made whose laughing was never counted - stored
    before it was. Imported clips are not among them: no chat set them off.
    See scripts/backfill_laughing.py."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        """
        SELECT id, broadcaster_user_id, channel_slug, window_start
        FROM moments
        WHERE laughing IS NULL AND reason != 'manual_import'
        ORDER BY id
        """
    ).fetchall()


def update_moment_title(conn: sqlite3.Connection, moment_id: int, title: str | None) -> None:
    conn.execute("UPDATE moments SET title = ? WHERE id = ?", (title, moment_id))
    conn.commit()


def get_moment_tags(conn: sqlite3.Connection, moment_id: int) -> list[str]:
    """The tags a moment was given, in the order of the alphabet."""
    rows = conn.execute("SELECT tag FROM moment_tags WHERE moment_id = ? ORDER BY tag", (moment_id,))
    return [row[0] for row in rows]


def add_moment_tag(conn: sqlite3.Connection, moment_id: int, tag: str) -> None:
    """Gives a moment a tag; one it has already is left as it is."""
    conn.execute("INSERT OR IGNORE INTO moment_tags (moment_id, tag) VALUES (?, ?)", (moment_id, tag))
    conn.commit()


def remove_moment_tag(conn: sqlite3.Connection, moment_id: int, tag: str) -> None:
    conn.execute("DELETE FROM moment_tags WHERE moment_id = ? AND tag = ?", (moment_id, tag))
    conn.commit()


def get_recent_tags(conn: sqlite3.Connection, limit: int) -> list[str]:
    """The tags given last, the newest first, each once - what is offered to
    be given again with a click. A tag no moment has any more is not among
    them."""
    rows = conn.execute(
        "SELECT tag FROM moment_tags GROUP BY tag ORDER BY MAX(rowid) DESC LIMIT ?",
        (limit,),
    )
    return [row[0] for row in rows]


def get_tag_counts(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    """Every tag a moment has, with how many moments have it, in the order
    of the alphabet: what the review queue can be narrowed by."""
    return [
        (tag, count)
        for tag, count in conn.execute("SELECT tag, COUNT(*) FROM moment_tags GROUP BY tag ORDER BY tag")
    ]


def update_moment_notes(conn: sqlite3.Connection, moment_id: int, notes: str | None) -> None:
    conn.execute("UPDATE moments SET notes = ? WHERE id = ?", (notes, moment_id))
    conn.commit()


def insert_stream_recording(
    conn: sqlite3.Connection, *, broadcaster_user_id: int, channel_slug: str, requested_at: str, state: str
) -> int:
    """Stores a stream recording that was just asked for (see the
    stream_recordings table) and returns its id."""
    cursor = conn.execute(
        """
        INSERT INTO stream_recordings (broadcaster_user_id, channel_slug, requested_at, state)
        VALUES (?, ?, ?, ?)
        """,
        (broadcaster_user_id, channel_slug, requested_at, state),
    )
    conn.commit()
    return cursor.lastrowid


def get_stream_recording(conn: sqlite3.Connection, recording_id: int) -> sqlite3.Row | None:
    conn.row_factory = sqlite3.Row
    return conn.execute("SELECT * FROM stream_recordings WHERE id = ?", (recording_id,)).fetchone()


def get_stream_recordings(
    conn: sqlite3.Connection, states: Iterable[str] | None = None, *, limit: int = -1, offset: int = 0
) -> list[sqlite3.Row]:
    """Stream recordings, the newest first - all of them, or the ones that
    stand in one of the given states; `limit` of them from `offset` on."""
    conn.row_factory = sqlite3.Row
    states = None if states is None else list(states)
    where = "" if states is None else f"WHERE state IN ({', '.join('?' * len(states))})"
    return conn.execute(
        f"SELECT * FROM stream_recordings {where} ORDER BY id DESC LIMIT ? OFFSET ?", [*(states or []), limit, offset]
    ).fetchall()


def get_stream_recording_offset(conn: sqlite3.Connection, recording_id: int) -> int:
    """How many recordings come before this one in the list, the newest
    first."""
    return conn.execute("SELECT COUNT(*) FROM stream_recordings WHERE id > ?", (recording_id,)).fetchone()[0]


def count_stream_recordings(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM stream_recordings").fetchone()[0]


def set_stream_recording_state(
    conn: sqlite3.Connection, recording_id: int, state: str, ended_by: str | None = None
) -> None:
    """Records how a stream recording stands now and, where that is given,
    why it ended - which otherwise stays as it was."""
    conn.execute(
        "UPDATE stream_recordings SET state = ?, ended_by = COALESCE(?, ended_by) WHERE id = ?",
        (state, ended_by, recording_id),
    )
    conn.commit()


def finish_stream_recording(
    conn: sqlite3.Connection,
    recording_id: int,
    *,
    state: str,
    file_path: str,
    started_at: str,
    ended_at: str,
    duration: float,
    size_bytes: int,
    parts: str,
) -> None:
    """Records the file a stream recording was made into and what it holds."""
    conn.execute(
        """
        UPDATE stream_recordings
        SET state = ?, file_path = ?, started_at = ?, ended_at = ?, duration = ?, size_bytes = ?, parts = ?
        WHERE id = ?
        """,
        (state, file_path, started_at, ended_at, duration, size_bytes, parts, recording_id),
    )
    conn.commit()


def delete_stream_recording(conn: sqlite3.Connection, recording_id: int) -> None:
    conn.execute("DELETE FROM stream_recordings WHERE id = ?", (recording_id,))
    conn.commit()


def get_flag(conn: sqlite3.Connection, key: str, default: bool = True) -> bool:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    return row[0] == "1"


def set_flag(conn: sqlite3.Connection, key: str, value: bool) -> None:
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, "1" if value else "0"),
    )
    conn.commit()


def _chat_delay_key(channel_slug: str) -> str:
    return f"chat_delay:{channel_slug}"


def get_chat_delay(conn: sqlite3.Connection, channel_slug: str) -> int | None:
    """How many seconds behind its broadcast a channel's chat is taken to
    run when it is shown against a clip - or None if that was never set for
    the channel. Kept by channel name rather than with the watchlist, so it
    outlasts the channel being on it, as its moments do."""
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (_chat_delay_key(channel_slug),)).fetchone()
    return int(row[0]) if row else None


def forget_chat_delay(conn: sqlite3.Connection, channel_slug: str) -> None:
    conn.execute("DELETE FROM app_settings WHERE key = ?", (_chat_delay_key(channel_slug),))
    conn.commit()


def set_chat_delay(conn: sqlite3.Connection, channel_slug: str, seconds: int) -> None:
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (_chat_delay_key(channel_slug), str(seconds)),
    )
    conn.commit()


# Kick's public key for webhook signatures, as PEM, the last time it was
# fetched (see webhook_security).
KICK_PUBLIC_KEY_KEY = "kick_public_key"


def get_kick_public_key_pem(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (KICK_PUBLIC_KEY_KEY,)).fetchone()
    return row[0] if row else None


def set_kick_public_key_pem(conn: sqlite3.Connection, pem: str) -> None:
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (KICK_PUBLIC_KEY_KEY, pem),
    )
    conn.commit()


def recordings_saved_between(conn: sqlite3.Connection, since: str, until: str) -> list[tuple[float, int]]:
    """The recordings saved into their file that ended from `since` up to
    `until` (UTC, as "YYYY-MM-DDTHH:MM:SS"): how long each is and how big."""
    rows = conn.execute(
        "SELECT duration, size_bytes FROM stream_recordings WHERE state = 'ready' AND ended_at >= ? AND ended_at < ?",
        (since, until),
    )
    return [(duration or 0.0, size or 0) for duration, size in rows]


# When the day the last daily summary was sent for ended (see notify.Day).
DAILY_SUMMARY_KEY = "daily_summary_sent_for"


def get_daily_summary_sent_for(conn: sqlite3.Connection) -> datetime | None:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (DAILY_SUMMARY_KEY,)).fetchone()
    return datetime.fromisoformat(row[0]) if row else None


def set_daily_summary_sent_for(conn: sqlite3.Connection, ended: datetime) -> None:
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (DAILY_SUMMARY_KEY, ended.isoformat()),
    )
    conn.commit()


def count_chat_between(conn: sqlite3.Connection, broadcaster_user_id: int, since: str, until: str) -> int:
    """How many chat messages of a channel arrived from `since` up to
    `until` - counted on the index, a channel at a time, so that the count
    holds no commit off for long."""
    return conn.execute(
        "SELECT COUNT(*) FROM chat_messages WHERE broadcaster_user_id = ? AND received_at >= ? AND received_at < ?",
        (broadcaster_user_id, since, until),
    ).fetchone()[0]


# Where notifications go, as it was set on the Settings page (see
# notify.Setup): each value under its field's name with this in front - an
# empty one too, which says there is none. What is not kept here comes from
# .env.
NOTIFY_SETUP_PREFIX = "notify_setup:"


def get_notify_setup(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute(
        "SELECT key, value FROM app_settings WHERE substr(key, 1, ?) = ?",
        (len(NOTIFY_SETUP_PREFIX), NOTIFY_SETUP_PREFIX),
    )
    return {key.removeprefix(NOTIFY_SETUP_PREFIX): value for key, value in rows}


def replace_notify_setup(conn: sqlite3.Connection, saved: dict[str, str]) -> None:
    """Keeps `saved` in place of whatever was kept before, in one commit."""
    conn.execute(
        "DELETE FROM app_settings WHERE substr(key, 1, ?) = ?", (len(NOTIFY_SETUP_PREFIX), NOTIFY_SETUP_PREFIX)
    )
    conn.executemany(
        "INSERT INTO app_settings (key, value) VALUES (?, ?)",
        [(NOTIFY_SETUP_PREFIX + name, value) for name, value in saved.items()],
    )
    conn.commit()


# The checks that found Kick without a chat subscription for a watched
# channel (see health.Drop), newest first, as one JSON list: there are a few
# a month at most, and only the Health page reads them.
SUBSCRIPTION_DROPS_KEY = "subscription_drops"
SUBSCRIPTION_DROPS_KEPT = 20


def _stored_list(conn: sqlite3.Connection, key: str) -> list:
    """A list kept in app_settings as JSON, or an empty one if there is none
    that can be read."""
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    try:
        entries = json.loads(row[0]) if row else []
    except ValueError:
        return []
    return entries if isinstance(entries, list) else []


def _store_first(conn: sqlite3.Connection, key: str, entry: dict, kept: int) -> None:
    """Puts an entry at the front of a list kept in app_settings, and
    forgets the oldest past `kept`."""
    entries = [entry, *_stored_list(conn, key)][:kept]
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(entries)),
    )
    conn.commit()


def get_subscription_drops(conn: sqlite3.Connection) -> list:
    return _stored_list(conn, SUBSCRIPTION_DROPS_KEY)


def add_subscription_drop(conn: sqlite3.Connection, drop: dict) -> None:
    """Remembers one more, and forgets the oldest past
    SUBSCRIPTION_DROPS_KEPT."""
    _store_first(conn, SUBSCRIPTION_DROPS_KEY, drop, SUBSCRIPTION_DROPS_KEPT)


# The watched channels that renamed themselves on their platform, and which
# the watchlist followed to their new names (see health.Rename), newest
# first, as one JSON list - for the Health page, like the drops above.
CHANNEL_RENAMES_KEY = "channel_renames"
CHANNEL_RENAMES_KEPT = 20


def get_channel_renames(conn: sqlite3.Connection) -> list:
    return _stored_list(conn, CHANNEL_RENAMES_KEY)


def add_channel_rename(conn: sqlite3.Connection, rename: dict) -> None:
    """Remembers one more, and forgets the oldest past
    CHANNEL_RENAMES_KEPT."""
    _store_first(conn, CHANNEL_RENAMES_KEY, rename, CHANNEL_RENAMES_KEPT)


# -- reels (see reels.py) ------------------------------------------------------

REEL_FIELDS = (
    "state",
    "asked_at",
    "storyboard",
    "contact_path",
    "variant",
    "hook",
    "reel_path",
    "error",
    "transcript",
    "heard",
    "transcript_edited",
    "clip_stamp",
    "subtitles",
    "part_start",
    "part_end",
    "storyboard_comment",
    "render_comment",
    "render_note",
    "feedback",
    "feedback_sent",
    "storyboard_answers",
    "variant_own",
    "kept_lines",
    "cut_lines",
    "chat_lines",
)


# What is kept of a compilation's reel: what is kept of a moment's, but of
# the joined file it was made of, so no stretch of it - and where each part
# lies in that file.
COMPILATION_REEL_FIELDS = (*(name for name in REEL_FIELDS if name not in ("part_start", "part_end")), "joined")
# Each kind of reel's table, the column that says whose it is, its fields.
_REEL_TABLES = {
    "reels": ("moment_id", REEL_FIELDS),
    "compilation_reels": ("compilation_id", COMPILATION_REEL_FIELDS),
}


def _get_reel_in(conn: sqlite3.Connection, table: str, key: int) -> sqlite3.Row | None:
    column, _ = _REEL_TABLES[table]
    conn.row_factory = sqlite3.Row
    return conn.execute(f"SELECT * FROM {table} WHERE {column} = ?", (key,)).fetchone()


def _put_reel_in(conn: sqlite3.Connection, table: str, key: int, fields: dict[str, object]) -> None:
    column, known = _REEL_TABLES[table]
    unknown = set(fields) - set(known)
    if unknown:
        raise ValueError(f"not fields of a reel: {sorted(unknown)}")
    if _get_reel_in(conn, table, key) is None:
        names = (column, *fields)
        conn.execute(
            f"INSERT INTO {table} ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
            (key, *fields.values()),
        )
    elif fields:
        conn.execute(
            f"UPDATE {table} SET {', '.join(f'{name} = ?' for name in fields)} WHERE {column} = ?",
            (*fields.values(), key),
        )
    conn.commit()


def get_reel(conn: sqlite3.Connection, moment_id: int) -> sqlite3.Row | None:
    """Where a moment's reel stands, or None where none was asked for."""
    return _get_reel_in(conn, "reels", moment_id)


def get_reels_in(conn: sqlite3.Connection, states: Iterable[str]) -> list[sqlite3.Row]:
    """The reels in any of these states, oldest moment first."""
    states = tuple(states)
    conn.row_factory = sqlite3.Row
    return conn.execute(
        f"SELECT * FROM reels WHERE state IN ({', '.join('?' * len(states))}) ORDER BY moment_id", states
    ).fetchall()


def put_reel(conn: sqlite3.Connection, moment_id: int, **fields: object) -> None:
    """Stores what is given of a moment's reel (see REEL_FIELDS); a reel
    asked for the first time needs at least `state` and `asked_at`."""
    _put_reel_in(conn, "reels", moment_id, fields)


def get_compilation_reel(conn: sqlite3.Connection, compilation_id: int) -> sqlite3.Row | None:
    """Where a compilation's reel stands, or None where none was asked for."""
    return _get_reel_in(conn, "compilation_reels", compilation_id)


def get_compilation_reels_in(conn: sqlite3.Connection, states: Iterable[str]) -> list[sqlite3.Row]:
    """The compilations' reels in any of these states, oldest first."""
    states = tuple(states)
    conn.row_factory = sqlite3.Row
    return conn.execute(
        f"SELECT * FROM compilation_reels WHERE state IN ({', '.join('?' * len(states))}) ORDER BY compilation_id",
        states,
    ).fetchall()


def put_compilation_reel(conn: sqlite3.Connection, compilation_id: int, **fields: object) -> None:
    """Stores what is given of a compilation's reel (see
    COMPILATION_REEL_FIELDS), as put_reel does a moment's."""
    _put_reel_in(conn, "compilation_reels", compilation_id, fields)


def get_reel_list(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every reel with the moment it is of, and every moment kept to make a
    reel of later that none was asked for yet (`state` None, `asked_at`
    when it was kept), the one asked for last first: the Reels page's
    list."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        """
        SELECT moments.id AS moment_id, reels.state,
               COALESCE(reels.asked_at, reel_drafts.added_at) AS asked_at, reels.error,
               moments.channel_slug, moments.title, moments.detected_at
        FROM moments
        LEFT JOIN reels ON reels.moment_id = moments.id
        LEFT JOIN reel_drafts ON reel_drafts.moment_id = moments.id
        WHERE reels.moment_id IS NOT NULL OR reel_drafts.moment_id IS NOT NULL
        ORDER BY asked_at DESC, moments.id DESC
        """
    ).fetchall()


def keep_reel_draft(conn: sqlite3.Connection, moment_id: int) -> None:
    """Keeps a moment in the Reels page's list to make a reel of later -
    when it was first kept, where it already is."""
    conn.execute(
        "INSERT OR IGNORE INTO reel_drafts (moment_id, added_at) VALUES (?, ?)",
        (moment_id, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()


def is_reel_draft(conn: sqlite3.Connection, moment_id: int) -> bool:
    return conn.execute("SELECT 1 FROM reel_drafts WHERE moment_id = ?", (moment_id,)).fetchone() is not None


def forget_reel_draft(conn: sqlite3.Connection, moment_id: int) -> None:
    """Takes a moment kept to make a reel of out of the Reels page's list."""
    conn.execute("DELETE FROM reel_drafts WHERE moment_id = ?", (moment_id,))
    conn.commit()


def delete_reel(conn: sqlite3.Connection, moment_id: int) -> None:
    """Forgets a moment's reel, and that it was kept to make one of - its
    files are the caller's to remove."""
    conn.execute("DELETE FROM reels WHERE moment_id = ?", (moment_id,))
    conn.execute("DELETE FROM reel_drafts WHERE moment_id = ?", (moment_id,))
    conn.commit()


# -- compilations (see reels.py) ------------------------------------------------


def add_compilation(conn: sqlite3.Connection, theme: str | None = None) -> int:
    """A new compilation with no parts yet: its id."""
    cursor = conn.execute(
        "INSERT INTO compilations (created_at, theme) VALUES (?, ?)",
        (datetime.now(timezone.utc).isoformat(), theme),
    )
    conn.commit()
    return int(cursor.lastrowid)


def get_compilation(conn: sqlite3.Connection, compilation_id: int) -> sqlite3.Row | None:
    conn.row_factory = sqlite3.Row
    return conn.execute("SELECT * FROM compilations WHERE id = ?", (compilation_id,)).fetchone()


def get_open_compilation(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """The compilation moments are added to: the newest one no reel was
    asked for yet - None where there is none."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        """
        SELECT * FROM compilations
        WHERE id NOT IN (SELECT compilation_id FROM compilation_reels)
        ORDER BY id DESC LIMIT 1
        """
    ).fetchone()


def set_compilation_theme(conn: sqlite3.Connection, compilation_id: int, theme: str | None) -> None:
    conn.execute("UPDATE compilations SET theme = ? WHERE id = ?", (theme, compilation_id))
    conn.commit()


def get_compilation_parts(conn: sqlite3.Connection, compilation_id: int) -> list[sqlite3.Row]:
    """A compilation's parts in their order, each with its moment's row as
    the review page has it (`moments.*`), and where its stretch is."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        """
        SELECT moments.*, parts.position, parts.moment_id, parts.part_start, parts.part_end
        FROM compilation_parts AS parts JOIN moments ON moments.id = parts.moment_id
        WHERE parts.compilation_id = ?
        ORDER BY parts.position
        """,
        (compilation_id,),
    ).fetchall()


def set_compilation_parts(
    conn: sqlite3.Connection, compilation_id: int, parts: Iterable[tuple[int, float | None, float | None]]
) -> None:
    """A compilation's parts, in this order, in place of those it had: each
    its moment's id and the stretch of the moment's file (None, None: all
    of it)."""
    conn.execute("DELETE FROM compilation_parts WHERE compilation_id = ?", (compilation_id,))
    conn.executemany(
        "INSERT INTO compilation_parts (compilation_id, position, moment_id, part_start, part_end)"
        " VALUES (?, ?, ?, ?, ?)",
        [(compilation_id, position, *part) for position, part in enumerate(parts)],
    )
    conn.commit()


def get_compilation_list(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every compilation with how many parts it has, the channel of its
    first, where its reel stands (None where none was asked for) and when
    that was: for the Reels page's list."""
    conn.row_factory = sqlite3.Row
    return conn.execute(
        """
        SELECT compilations.id, compilations.created_at, compilations.theme,
               compilation_reels.state, compilation_reels.asked_at, compilation_reels.error,
               (SELECT COUNT(*) FROM compilation_parts WHERE compilation_id = compilations.id) AS parts,
               (SELECT moments.channel_slug FROM compilation_parts
                JOIN moments ON moments.id = compilation_parts.moment_id
                WHERE compilation_id = compilations.id ORDER BY position LIMIT 1) AS channel_slug
        FROM compilations LEFT JOIN compilation_reels ON compilation_reels.compilation_id = compilations.id
        ORDER BY COALESCE(compilation_reels.asked_at, compilations.created_at) DESC, compilations.id DESC
        """
    ).fetchall()


def compilations_with_moment(conn: sqlite3.Connection, moment_id: int) -> list[int]:
    """The compilations a moment is a part of."""
    return [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT compilation_id FROM compilation_parts WHERE moment_id = ? ORDER BY compilation_id",
            (moment_id,),
        )
    ]


def drop_moment_from_compilations(conn: sqlite3.Connection, moment_id: int) -> None:
    """Takes a moment out of every compilation it is a part of, the parts
    after it moving up."""
    for compilation_id in compilations_with_moment(conn, moment_id):
        kept = [
            (row["moment_id"], row["part_start"], row["part_end"])
            for row in get_compilation_parts(conn, compilation_id)
            if row["moment_id"] != moment_id
        ]
        set_compilation_parts(conn, compilation_id, kept)


def delete_compilation(conn: sqlite3.Connection, compilation_id: int) -> None:
    """Forgets a compilation, its parts and its reel - its files are the
    caller's to remove."""
    conn.execute("DELETE FROM compilation_parts WHERE compilation_id = ?", (compilation_id,))
    conn.execute("DELETE FROM compilation_reels WHERE compilation_id = ?", (compilation_id,))
    conn.execute("DELETE FROM compilations WHERE id = ?", (compilation_id,))
    conn.commit()
