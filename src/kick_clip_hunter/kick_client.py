"""Thin client for the parts of the Kick Public API this project needs.

Uses an App Access Token (OAuth2 client credentials grant) rather than a
user-authorized token. This is deliberate: app tokens can subscribe to
webhook events for *any* broadcaster_user_id without that streamer having
to authorize our app, which is exactly what a watchlist bot needs.

The one thing an app token can't do is write in a channel's chat as
someone: that takes the user access token of the account the bot writes as
(see kick_auth.py), which is what `get_user` and `send_chat_message` are
handed.
"""

import time

import httpx

ID_BASE = "https://id.kick.com/oauth"
API_BASE = "https://api.kick.com/public/v1"
# The site's own API, which says more of a channel than the public one does
# - its subscriber badges and its streams' VODs, among other things - and
# needs no token.
SITE_API_BASE = "https://kick.com/api/v2"
# The newer API the site's pages ask as well, by a channel's id on the site
# (`id` of get_site_channel): its videos by the ids the site's own addresses
# carry, which the older one does not give. No token either.
WEB_API_BASE = "https://web.kick.com/api/v1"

_token_cache: dict[str, float | str] = {}


class NoSuchChannel(ValueError):
    """Kick knows no channel by that name (or id) - as a rule, because the
    channel has renamed itself, or is gone."""


async def get_app_access_token(client_id: str, client_secret: str) -> str:
    cached = _token_cache.get("token")
    expires_at = _token_cache.get("expires_at", 0.0)
    if cached and time.monotonic() < expires_at:
        return cached  # type: ignore[return-value]

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{ID_BASE}/token",
            data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
            },
        )
        response.raise_for_status()
        payload = response.json()

    token = payload["access_token"]
    # Refresh a little early to avoid using a token that expires mid-request.
    _token_cache["token"] = token
    _token_cache["expires_at"] = time.monotonic() + payload["expires_in"] - 30
    return token


async def get_channel_by_slug(slug: str, token: str) -> dict:
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{API_BASE}/channels",
            params={"slug": slug},
            headers={"Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()
        channels = response.json()["data"]

    if not channels:
        raise NoSuchChannel(f"No Kick channel found for slug {slug!r}")
    return channels[0]


async def get_channel_by_id(broadcaster_user_id: int, token: str) -> dict:
    """A channel by its broadcaster's user id, which stays the same when the
    channel renames itself - so its `slug` is the name it goes by now."""
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{API_BASE}/channels",
            params={"broadcaster_user_id": broadcaster_user_id},
            headers={"Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()
        channels = response.json()["data"]

    if not channels:
        raise NoSuchChannel(f"No Kick channel found for broadcaster user id {broadcaster_user_id}")
    return channels[0]


async def get_event_subscriptions(token: str) -> list[dict]:
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{API_BASE}/events/subscriptions",
            headers={"Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()
        return response.json().get("data", [])


async def subscribe_chat_messages(broadcaster_user_id: int, token: str) -> dict:
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{API_BASE}/events/subscriptions",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "broadcaster_user_id": broadcaster_user_id,
                "events": [{"name": "chat.message.sent", "version": 1}],
                "method": "webhook",
            },
        )
        response.raise_for_status()
        return response.json()


async def unsubscribe(subscription_ids: list[str], token: str) -> None:
    """Removes event subscriptions, by the ids get_event_subscriptions
    lists them with."""
    async with httpx.AsyncClient() as client:
        response = await client.delete(
            f"{API_BASE}/events/subscriptions",
            params=[("id", subscription_id) for subscription_id in subscription_ids],
            headers={"Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()


async def get_site_channel(slug: str) -> dict:
    """A channel as kick.com's own pages are told about it, by its slug -
    where its subscriber badges are (see channel_badges.from_kick)."""
    async with httpx.AsyncClient() as client:
        response = await client.get(f"{SITE_API_BASE}/channels/{slug.lower()}", headers={"Accept": "application/json"})
        response.raise_for_status()
        return response.json()


async def get_site_videos(channel_id: int) -> list[dict]:
    """A channel's newest streams as the site's newer API lists them, by the
    channel's id on the site, newest first - each with the id its page on
    kick.com is addressed by (`id`: kick.com/<channel.slug>/videos/<id>),
    when it began and ended (`start_time`, `end_time`, ISO in UTC; no end
    while it is on, `is_live`) and who may watch it (`status`: "public", or
    "sub_only" for the channel's subscribers). No address of its footage:
    that is get_playback's."""
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{WEB_API_BASE}/channels/{channel_id}/videos", headers={"Accept": "application/json"}
        )
        response.raise_for_status()
        videos = response.json()
    found = videos.get("data") if isinstance(videos, dict) else None
    return found if isinstance(found, list) else []


# What the site's player says of itself when it asks where a stream's footage
# is - the least the site takes: it turns a request without these away (400).
PLAYBACK_REQUEST = {
    "video_player": {"player": {"player_name": "web", "player_software": "IVS Player"}},
    "video_session": {"page_type": "vod"},
    "user_session": {"player_device_id": "unknown", "browser_lang": "en"},
}


async def get_playback(video_id: str) -> dict:
    """Where a stream's footage is, as the site's newer API tells its own
    player, by the id get_site_videos lists the stream under: its
    `playback_url` - `thumbnail`, the preview pictures in the directory its
    VOD is written to, and while the stream is on `dvr`, that VOD's playlist
    (kick_stream.vod_master makes the VOD's address of either) - and `vod`,
    a master playlist through the site, with a token that runs out in an
    hour, whose playlists list the VOD's own segments. Since December 2026
    `thumbnail` is empty once a stream is over, and only `vod` tells
    (kick_stream.vod_master_through). All empty where an anonymous viewer
    may not watch it: a VOD kept for the channel's subscribers once its
    stream is over. No token: anyone may ask."""
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{WEB_API_BASE}/stream/{video_id}/playback",
            headers={"Accept": "application/json"},
            json=PLAYBACK_REQUEST,
        )
        response.raise_for_status()
        answer = response.json()
    playback = answer.get("playback_url") if isinstance(answer, dict) else None
    return playback if isinstance(playback, dict) else {}


async def get_playlist(address: str) -> str:
    """An HLS playlist the site's player is pointed to, as text - the `vod`
    get_playback gives, and the playlists it lists (on another host, which
    the site redirects to as it likes). No token beyond what the address
    carries."""
    async with httpx.AsyncClient(follow_redirects=True) as client:
        response = await client.get(address)
        response.raise_for_status()
        return response.text


async def get_user(token: str) -> dict:
    """The account a user access token is of: its id (`user_id`) and its
    name. Raises ValueError if Kick names none."""
    async with httpx.AsyncClient() as client:
        response = await client.get(f"{API_BASE}/users", headers={"Authorization": f"Bearer {token}"})
        response.raise_for_status()
        users = response.json().get("data") or []
    if not users:
        raise ValueError("Kick did not say whose account the token is")
    return users[0]


async def send_chat_message(broadcaster_user_id: int, content: str, token: str) -> dict:
    """Writes a message in a channel's chat as the account whose user access
    token it is (scope chat:write). Returns what Kick answered of it:
    whether it was sent (`is_sent`) and its id."""
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{API_BASE}/chat",
            headers={"Authorization": f"Bearer {token}"},
            json={"broadcaster_user_id": broadcaster_user_id, "content": content, "type": "user"},
        )
        response.raise_for_status()
        return response.json().get("data") or {}
