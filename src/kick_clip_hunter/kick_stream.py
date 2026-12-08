"""Fetches a currently-live channel's real HLS playback URL - and where the
recording of any of its streams is (its VOD).

The playback_url embedded in a channel page's server-rendered HTML fails
AWS IVS signature verification when used directly (confirmed by testing) -
only the URL the page's own player actually requests, once it's loaded and
initialized, works. Capturing that live network request requires a headed
`patchright` browser (the page does not load reliably in a headless one)
using the persisted session from kick_session.py.

Once the live address is found, the stream's own recording (its VOD) is
looked up too, which Kick writes as the broadcast goes along and serves from
a host a plain HTTP client can read. The recorder uses it to replace footage
that an ad stitched into the live playlist covered up, and looks again later
with `vod_at` - which is also where footage of a stream that is over is
found (see vod_footage.py). Both ask over plain HTTP, no browser: the site's
newer API (web.kick.com) lists a channel's streams, and tells the site's
player where each one's footage is (kick_client.get_playback). The VOD's
master playlist sits in the directory that answer points into
(`vod_master`): an address that carries no token and does not run out - one
from weeks ago still plays, as long as the channel keeps it. Once a stream
is over the answer has, since December 2026, pointed there only through a
playlist of the site's own, whose segments are in that directory
(`vod_master_through`). (Until December 2026 kick.com's older list of a
channel's streams gave the address itself, as `source`; it has given it
empty since.)

A channel can also have its stream followed from that VOD in the first
place (`get_stream_urls_from_vod`, streamers.stream_from_vod): no browser at
all, at the cost of footage coming in up to about a minute behind the live
stream, in longer segments.

Where a person watches a VOD is the page the same list addresses it by.
`watch_link_at` gives the page of the stream a moment was in, with the time
to start at (`?t=<seconds>`, which the page's player goes to - counted,
where it is known, by the VOD's own clock, which begins a few seconds before
the start the site lists), and `vod_access` says what it lists of a
channel's VODs: whether they stay public once a stream is over - a channel
can keep them for its subscribers only from then on, and then the site tells
no one without an account where their footage is.
"""

import asyncio
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from urllib.parse import quote, urljoin

import httpx
from patchright.sync_api import sync_playwright

from . import kick_client
from .kick_session import BROWSER_PROFILE_DIR
from .platforms import (
    VODS_FOR_SUBSCRIBERS,
    VODS_HIDDEN,
    VODS_NONE,
    VODS_PUBLIC,
    WATCH_LATER_SECONDS,
    NoVod,
    StreamUrlError,
    StreamUrls,
    Vod,
)

POLL_INTERVAL_SECONDS = 0.5
MAX_WAIT_SECONDS = 15
# How far outside the time kick.com gives a stream a moment of it may lie:
# the start it gives is to the second, while the VOD begins a few seconds
# before it, and the length it gives is whole seconds.
VOD_SLACK_SECONDS = 60
# Where in the addresses the site gives of a stream's footage the directory
# its VOD is written to ends, and the VOD's master playlist in it.
MEDIA = "/media/"
MASTER = "hls/master.m3u8"
# Where the site is, and what its newer API says of a VOD anyone may watch
# and of one kept for the channel's subscribers once its stream is over
# (while it is on, anyone may).
SITE = "https://kick.com"
SITE_PUBLIC = "public"
SITE_SUBSCRIBERS_ONLY = "sub_only"
# What keeps a moment's clip from being cut from a channel's VOD once its
# stream is over, by what the site lists of its VODs (see vod_access).
VOD_TROUBLE = {
    VODS_NONE: "Kick lists no VODs of this channel: if it keeps none, no moment's clip can be cut.",
    VODS_FOR_SUBSCRIBERS: (
        "Kick keeps this channel's VODs for its subscribers only once a stream is over: "
        "a moment's clip can be cut only while its stream is still on."
    ),
    VODS_HIDDEN: "Kick keeps this channel's VODs from the public: no moment's clip can be cut.",
}


def get_stream_urls(channel_slug: str) -> StreamUrls:
    m3u8_url = None

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(BROWSER_PROFILE_DIR),
            headless=False,
        )
        try:
            page = context.new_page()

            def on_request(request):
                nonlocal m3u8_url
                if (
                    m3u8_url is None
                    and "playback.live-video.net" in request.url
                    and ".m3u8" in request.url
                ):
                    m3u8_url = request.url

            page.on("request", on_request)
            page.goto(f"https://kick.com/{channel_slug}", wait_until="load", timeout=30000)

            deadline = time.monotonic() + MAX_WAIT_SECONDS
            while m3u8_url is None and time.monotonic() < deadline:
                page.wait_for_timeout(int(POLL_INTERVAL_SECONDS * 1000))
        finally:
            context.close()

    if m3u8_url is None:
        raise StreamUrlError(f"No live stream URL captured for {channel_slug!r} - is it live?")
    try:
        vod_url = _live_vod(channel_slug)
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        vod_url = None
    return StreamUrls(live=m3u8_url, vod=vod_url)


def get_stream_urls_from_vod(channel_slug: str) -> StreamUrls:
    """Where a live channel's stream is to be followed without a browser:
    the VOD Kick writes of it as it goes along, which the site tells of over
    plain HTTP. Its playlist is an EVENT one from the stream's start, in
    12.5 s segments with their program date-time, and is written in batches -
    seen in November 2026, up to about 50 s behind the live stream - with
    `#EXT-X-ENDLIST` even while the stream is on. No ads: it is the broadcast
    itself. Raises StreamUrlError where the site gives no VOD of a stream
    that is on - the channel is not live, or keeps no VOD."""
    try:
        master = _live_vod(channel_slug)
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
        raise StreamUrlError(f"Kick could not be asked for {channel_slug!r}'s VODs ({type(error).__name__})") from error
    if master is None:
        raise StreamUrlError(f"Kick lists no VOD of a stream of {channel_slug!r} that is on - is it live, with VODs?")
    return StreamUrls(live=master, vod=master, from_vod=True)


def _live_vod(channel_slug: str) -> str | None:
    """The master playlist of the VOD of the channel's stream that is on,
    over plain HTTP - None where none is on, or the site gives no address
    of it. Blocks; raises what asking the site raises."""

    async def ask() -> str | None:
        for video in await _site_videos(channel_slug):
            if isinstance(video, dict) and video.get("is_live") and video.get("id"):
                return await vod_master_through(await kick_client.get_playback(str(video["id"])))
        return None

    # A thread of its own, with no event loop running in it.
    return asyncio.run(ask())


def get_live_stream_url(channel_slug: str) -> str:
    return get_stream_urls(channel_slug).live


def _nearest(spans: Iterable[tuple[datetime, datetime | None, dict]], when: datetime) -> dict | None:
    """Of streams with when each began and ended (None while it is on), the
    one `when` was in, or failing that the nearest that begins or ends no
    more than VOD_SLACK_SECONDS from it. Pure."""
    best: tuple[float, dict] | None = None
    for began, ended, video in spans:
        if when < began:
            outside = (began - when).total_seconds()
        elif ended is not None and when > ended:
            outside = (when - ended).total_seconds()
        else:
            outside = 0.0
        if outside <= VOD_SLACK_SECONDS and (best is None or outside < best[0]):
            best = (outside, video)
    return best[1] if best else None


def _site_time(text: object) -> datetime | None:
    """A time as the site's newer API writes it: ISO, in UTC."""
    try:
        moment = datetime.fromisoformat(str(text or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def site_covering(videos: list, when: datetime) -> dict | None:
    """Which of the streams the site's newer API lists
    (kick_client.get_site_videos) `when` was in: the one whose time it lies
    in, or failing that the nearest that begins or ends no more than
    VOD_SLACK_SECONDS from it - one that is on reaching to now. None if none
    does. Pure."""
    spans = []
    for video in videos:
        began = _site_time(video.get("start_time")) if isinstance(video, dict) else None
        if began is not None:
            ended = None if video.get("is_live") else (_site_time(video.get("end_time")) or began)
            spans.append((began, ended, video))
    return _nearest(spans, when)


def watch_link(slug: str, video_id: str, seconds: float) -> str:
    """Where a VOD is watched on kick.com from `seconds` into it: the
    address of its page there, with the time its player starts at - whole
    seconds, as the page's own share button writes it. Pure."""
    return f"{SITE}/{quote(slug)}/videos/{quote(video_id)}?t={max(int(seconds), 0)}"


async def _site_videos(slug: str) -> list:
    """The channel's newest streams as the site's newer API lists them."""
    channel = await kick_client.get_site_channel(slug)
    return await kick_client.get_site_videos(int(channel["id"]))


async def watch_link_at(slug: str, when: datetime, into: float | None = None) -> str:
    """Where the channel's stream that was on at `when` is watched on
    kick.com from then on - WATCH_LATER_SECONDS later, rather: its VOD's
    page - of a stream that is on as well, which the page plays from its
    start. Asked of the site's newer API, which knows the ids those pages
    are addressed by (the list vod_at asks does not).

    The page's player counts time as the VOD's playlist does. `into` is how
    far into it `when` is by the VOD's own clock, where the caller has read
    the playlist (vod_footage.seconds_in): where the review page's player of
    the VOD goes, and the clip is cut by. Without it, `when` is counted from
    the start the site lists for the stream - which the VOD begins a few
    seconds before, so such a link lands that much earlier. Raises NoVod,
    saying why, where there is none."""
    try:
        videos = await _site_videos(slug)
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
        raise NoVod(f"Kick could not be asked for the channel's VODs ({type(error).__name__}).") from error
    video = site_covering(videos, when)
    began = _site_time(video.get("start_time")) if video else None
    if video is None or began is None or not video.get("id"):
        raise NoVod(
            "Kick lists no VOD of that stream: the channel keeps none, it was deleted, "
            "or it is older than the streams Kick lists."
        )
    channel = video.get("channel")
    page = channel.get("slug") if isinstance(channel, dict) and channel.get("slug") else slug.lower()
    seconds = (when - began).total_seconds() if into is None else into
    return watch_link(str(page), str(video["id"]), seconds + WATCH_LATER_SECONDS)


async def vod_access(slug: str) -> str | None:
    """What the site's newer API lists of the channel's VODs once a stream
    is over (platforms.VODS_*), by the newest such stream it lists - None
    where it could not be asked, or lists only a stream that is on, which is
    public whatever the channel keeps afterwards."""
    try:
        videos = await _site_videos(slug)
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        return None
    if not videos:
        return VODS_NONE
    over = [video for video in videos if isinstance(video, dict) and not video.get("is_live")]
    if not over:
        return None
    status = over[0].get("status")
    if status == SITE_SUBSCRIBERS_ONLY:
        return VODS_FOR_SUBSCRIBERS
    if status != SITE_PUBLIC:
        return VODS_HIDDEN
    return VODS_PUBLIC


def vod_master(playback: dict) -> str | None:
    """The master playlist of a stream's VOD, from where the site tells its
    player the stream's footage is (kick_client.get_playback): the directory
    its preview pictures (`thumbnail`) are in, or, while it is on, its own
    playlist (`dvr`), holds it - plain, no token, no ads. None where the
    site gives neither. Pure."""
    for key in ("thumbnail", "dvr"):
        address = playback.get(key)
        if isinstance(address, str) and MEDIA in address:
            return address.split(MEDIA, 1)[0] + MEDIA + MASTER
    return None


def _addresses(playlist: str, base: str) -> list[str]:
    """The addresses an HLS playlist lists - of its playlists, or of its
    segments - in order, made whole against where it was read. Pure."""
    return [urljoin(base, line.strip()) for line in playlist.splitlines() if line.strip() and not line.startswith("#")]


async def vod_master_through(playback: dict) -> str | None:
    """The master playlist of a stream's VOD, from where the site tells its
    player the stream's footage is - by the directory its preview pictures
    or its own playlist are in (vod_master), or, where the site names
    neither, as it no longer does once a stream is over (seen first in
    December 2026), by the segments its `vod` playlist lists: those are the
    VOD's own, in the same directory, where its master playlist still is.
    The address got is the plain one, which does not run out; `vod`'s token
    does, in an hour. None where the site gives none of these."""
    master = vod_master(playback)
    through = playback.get("vod")
    if master is not None or not isinstance(through, str) or not through:
        return master
    playlists = _addresses(await kick_client.get_playlist(through), through)
    if not playlists:
        return None
    for segment in _addresses(await kick_client.get_playlist(playlists[0]), playlists[0]):
        if MEDIA in segment:
            return segment.split(MEDIA, 1)[0] + MEDIA + MASTER
    return None


async def _vod_at(channel_slug: str, when: datetime) -> Vod:
    try:
        videos = await _site_videos(channel_slug)
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
        raise NoVod(f"Kick could not be asked for the channel's VODs ({type(error).__name__}).") from error
    video = site_covering(videos, when)
    if video is None or not video.get("id"):
        raise NoVod(
            "Kick lists no VOD of that stream: the channel keeps none, it was deleted, "
            "or it is older than the streams Kick lists."
        )
    try:
        master = await vod_master_through(await kick_client.get_playback(str(video["id"])))
    except (httpx.HTTPError, ValueError) as error:
        raise NoVod(f"Kick could not be asked where the VOD of that stream is ({type(error).__name__}).") from error
    if master is None:
        if video.get("status") == SITE_SUBSCRIBERS_ONLY:
            raise NoVod("Kick keeps the VOD of that stream for the channel's subscribers only.")
        raise NoVod("Kick gives no address for the VOD of that stream.")
    return Vod(master=master)


def vod_at(channel_slug: str, when: datetime) -> Vod:
    """The VOD of the channel's stream that was on at `when` - one that is
    on, or one that is over. Asked over plain HTTP; blocks while it is.
    Raises NoVod, saying why, where there is none to be had."""
    # A thread of its own, with no event loop running in it.
    return asyncio.run(_vod_at(channel_slug, when))
