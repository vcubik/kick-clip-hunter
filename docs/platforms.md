# Clip creation and the platforms' streams

How video is got from each platform, and why it is done that way. Read before touching `recorder.py`, `kick_stream.py`, a `*_stream.py` module or `clip_creator.py`.
Moved out of CLAUDE.md so that it is read only when needed. Where it says a module is described "below" or "above", see [architecture.md](architecture.md); "Clip creation" is [platforms.md](platforms.md), "Operational quirks" [operations.md](operations.md), "Testing" [testing.md](testing.md) and the dashboard [dashboard.md](dashboard.md).

Two independent, unrelated paths exist. Both required real reverse-engineering because
Kick's official public API has no clip/VOD/playback support at all (confirmed both by
testing — `stream.url`/`stream.key` on the official channels endpoint are always empty
for viewers — and by the fact that none of the app's OAuth scopes relate to media).

**1. Self-hosted recording (the automated path, `recorder.py` + `recording_manager.py`)**
- The `playback_url` embedded in a channel page's server-rendered HTML does not work if
  used directly (fails AWS IVS signature verification) — only the URL the page's own
  player actually requests, once fully loaded, is valid. Capturing that live request is
  what `kick_stream.py` does.
- kick.com's pages can't be fetched with a plain HTTP client (httpx/curl) and don't
  load reliably under plain Playwright/Selenium or in headless mode. The project drives
  a headed browser through `patchright`, so every stream-URL fetch briefly opens a real
  visible browser window; there's no way around that on this stack.
- Once you have the real URL, the recorder follows it like any HLS client (periodic
  playlist re-fetch) indefinitely — no need to refresh preemptively, only restart if it
  dies or stalls. Playlists are Twitch/IVS-style: 2-4s MPEG-TS segments, each with an
  `EXT-X-PROGRAM-DATE-TIME` and an `EXTINF` title of `live`.
- Ad breaks (seen in the Slots & Casino category: a 30s mid-roll every 30 minutes) are
  stitched into the live playlist server-side and *replace* the broadcast for their
  length - the stream's own segments for that stretch are never listed. They are marked
  by `EXT-X-DATERANGE` tags (`live-video-net-stream-source` naming the ad instead of
  `live`, plus `live-video-net-stitched-ad-break-start`/`-end`), a discontinuity on
  either side and the ad's id as the segment title. The recorder stores them as an ad
  group, logs every discontinuity and saves the raw playlist to `data/hls_debug/`.
- What was really on stream during an ad is only in the broadcast's VOD, which Kick
  writes as the stream goes along (12.5s segments, same program clock, roughly 15-25s
  behind live) and serves from `stream.kick.com` to a plain HTTP client. Its URL comes
  from `/api/v2/channels/{slug}/videos`, which is looked up inside the browser session
  that captures the live URL - and, where that comes back empty (it has, for whole
  streams that had a VOD), again over plain HTTP every minute, which the endpoint
  answers as of October 2026 (`kick_stream.vod_at`, see `recorder._look_for_vod`). A moment whose file
  would touch an ad - in the clip or in the context around it - is cut from the VOD
  instead, so its clip comes out up to ~25s longer than usual (whole VOD segments); a
  channel with VODs turned off gets the clip from the live segments, and context only as
  far as the ad.
- A channel can instead have its stream followed from that VOD in the first place ("From
  the VOD" beside its tracking on the Channels page, `streamers.stream_from_vod`,
  `kick_stream.get_stream_urls_from_vod`): the VOD of the stream that is on is listed by
  `/api/v2/channels/{slug}/videos` over plain HTTP, so no browser window opens, and it has
  no ads. Seen in November 2026: its playlist is an `EVENT` one listing every segment from
  the stream's start, with `#EXT-X-ENDLIST` while the stream is still on (the recorder takes
  no notice of it there), written a few segments at a time - every 30-40 s, footage up to
  about 50 s behind the live stream. A clip of such a channel waits for its footage
  (`ChannelRecorder.wait_for_footage`, up to `VOD_FOLLOW_WAIT_SECONDS`) and the buffer
  reaches back that much further. Its master playlist lists the 1080p variant at a tenth of
  the 720p one's bandwidth, which is why a variant is chosen by its picture first. A channel
  that keeps no VOD can't be followed so: no recording starts.

**Twitch (`twitch_stream.py`)** - the same recorder and buffer, no browser. Twitch's API
has no playback either, so where a live stream is comes from streamlink, asked for the
master playlist only. Twitch's playlists are of the same make as Kick's (both are IVS):
2s MPEG-TS segments with their program date-time; an ad replaces the broadcast for its
length and is marked three ways - a stream source of class `twitch-stream-source` other
than "live", a date range of class `twitch-stitched-ad` spanning its segments, "Amazon"
in their titles - any of which the recorder takes for one. Upright (portrait) variants of
a dual-format stream are never picked while there is another. The VOD of the stream that
is on is fragmented MP4 - 10s fragments that play only after the playlist's
initialization segment (`EXT-X-MAP`), on the same program clock - which the recorder
keeps as `.m4s` in a group named for its initialization segment (kept beside them as
`<group>.init`, and written first when a clip is joined from them).

**YouTube (`youtube_stream.py`)** - the same recorder and buffer, no browser. YouTube's
API has no playback either: which video a channel is streaming comes from InnerTube
(`youtube_client.live_video`), and that video's master playlist from streamlink, which
asks YouTube's player API itself (as its Android client). The playlists are plainer than
IVS's: 5s MPEG-TS segments, H.264 and AAC up to 1080p, one program date-time at the top
for the first segment listed (carried forward), titles empty; the live edge is a few
seconds behind the clock. No ads are marked in them - YouTube's ads are played by the
viewer's player - and there is no VOD. Their addresses (master, variants, segments) carry
`/expire/<epoch>/`, six hours after they were handed out, and are bound to the machine's
IP; the recorder renews them ten minutes before (see `recorder.py`). Unverified on a
real stream: how a stream with its own server-side ads, if YouTube serves any, looks.

**TikTok (`tiktok_stream.py`, recording only)** - the same recorder, no browser, no
streamlink: TikTok's own `api-live/user/room` says where a live stream is, in every
quality, as FLV (seen October 2026: H.264 only as `hd` 720x1280; "origin", what the
streamer sends, H.264 or HEVC at up to 1080x1920 upright, at a few Mbps; HLS 403 from
outside TikTok's players; DASH for some streams only, audio and video apart). An FLV
download is the stream itself, so the recorder cuts it into segments of its own (see
`flv.py`): pieces from keyframe to keyframe (TikTok sends one every 2s), timed by
onMetaData's `start_time` (epoch ms when the stream began; the tags' times count from it),
copied into MPEG-TS. TikTok's H.264 carries SEI units (JSON for its own player) before the
picture of every keyframe and one after it; the one after made ffmpeg's MPEG-TS reader
lose the time of the next frame (one untimed frame every 2s, then duplicate timestamps in
the MP4), which is why SEI units are dropped in the copy. No ads, no VOD; an address works
for about two weeks (`expire`). Unverified: streams for adults or subscribers only (the
service is a visitor that is not signed in), and a stream whose encoding changes part-way
(a new run, so a break in the recording).

**Footage from a broadcast's VOD, days later (`vod_footage.py`, `streams.vod_at`)** - what
the dashboard's "Add before" / "Add after" take a moment's file further with. Seen in
October 2026:
- Kick: the site's newer API lists a channel's newest streams (`web.kick.com/api/v1/
  channels/<channel id>/videos`, plain HTTP, no token - see below), and tells its own
  player where one's footage is (`POST web.kick.com/api/v1/stream/<id>/playback`, with a
  JSON body saying which player asks - an empty one is turned away with 400). Its
  `playback_url` points into the directory the VOD is written to, `stream.kick.com/.../
  media/`: `thumbnail` (the preview pictures, `thumbnails/thumbnail-sheet-{index}.webp`)
  and, while the stream is on, `dvr` (`hls/byte-range-multivariant.m3u8`); the VOD's
  master playlist is `hls/master.m3u8` in it (`kick_stream.vod_master`). Its `vod` is the
  same footage through the site (`web.kick.com/api/v1/stream/manifest.m3u8?init=...`, a
  token that runs out in an hour, its playlists on a CloudFront host). Since 4 December
  2026 `thumbnail` is empty once a stream is over, so the directory is found through `vod`
  instead: its playlists list the VOD's own segments by their `stream.kick.com/.../media/
  hls/<rendition>/<n>.ts` address, and `hls/master.m3u8` is still beside them
  (`kick_stream.vod_master_through`; seen 8 December 2026, no ads in it). Until 1 December 2026
  kick.com's older list (`/api/v2/channels/{slug}/videos`) gave the master playlist itself
  (`source`); since then it gives it empty for every VOD, public ones too. That
  address carries no token and does not run out - VODs a month old still played. The
  playlist gives every 12.5s segment its program date-time and has SCTE-35 date ranges
  where the live stream had its ads (the VOD itself has none), and `#EXT-X-ENDLIST` even
  while the stream is on. Of a VOD kept for subscribers only (`status` `sub_only`) the
  site tells a visitor nothing (`playback_url` all empty) - some channels keep all of
  theirs so.
- Twitch: Helix lists a channel's past broadcasts (`videos?type=archive`, up to 100) with
  when each began (`created_at`) and how long it is (`"9h58m16s"`); Twitch keeps them for a
  week to two months, depending on the channel. streamlink gives `twitch.tv/videos/<id>`'s
  master playlist (usher, signed; the variant and its segments on CloudFront are not). A
  past broadcast's playlist is 10s MPEG-TS without a program date-time - footage is placed
  by when it began, which was three seconds off where it was measured - and Twitch marks
  the segments it silenced for music it may not play with `-muted` in their address.
  A past broadcast a channel keeps for its subscribers only is listed by Helix as
  `viewable: public` all the same, and its playlist is refused (`403`, "Manifest is
  restricted" in the log - streamlink then finds no streams). What tells is the playback
  token twitch.tv's own GraphQL API hands a visitor (`PlaybackAccessToken`, the site's
  public client id): its `chansub.restricted_bitrates` names every quality, Source
  (`chunked`) among them, where a public one names none (seen November 2026). Asked as an
  account signed in on twitch.tv (`TWITCH_AUTH_TOKEN`, sent as `Authorization: OAuth
  <token>` - to that API and, through streamlink's `api-header`, to everything streamlink
  asks Twitch) a subscriber is handed the playlist; the token has to be the site's own
  (its `auth-token` cookie), as one an application of ours gets is not taken there.
- YouTube: nothing of a stream that is over in a form that could be taken (streamlink plays
  such a video in 360p only). A stream that is on can be wound back, as its viewers can, up
  to twelve hours: the live playlist lists only its newest segments, but a segment's address
  carries its number (`/sq/<n>/`, from 0 at the stream's start), and an older number in it
  serves that older segment in full quality.
- TikTok: no VOD.
- The VOD is the same encoding as the live stream: decoded, a moment's file and the VOD give
  the very same frames, and the same sound to within rounding. The clocks are another
  matter - a moment's file was found two seconds off Kick's VOD clock, and Twitch's has
  none - so the file is found in the VOD by its pictures.

**A moment's clip cut from the VOD in the first place, and a link to it there
(`vod_footage.cut`, `streams.watch_link`)** - for a channel tracked for moments, of which no
stream comes in. Seen in October 2026:
- With no file to find, the stretch is taken by the VOD's clock; seconds off the live
  stream's, as above - well inside a clip's pre-roll and the footage around it.
- Kick's VOD of a stream that is on is listed (`is_live`), public, and the site tells where
  it is, even on a channel that keeps its VODs for subscribers only: there, once the stream
  is over, the same VOD is listed as `sub_only` and the site tells a visitor nothing of it.
  Such a channel's clips can be cut only while its stream is on - which choosing Moments for
  it says.
- kick.com's own page of a VOD is `kick.com/<slug>/videos/<id>`, where `<id>` is not the
  `video.uuid` kick.com's older list gives (`kick.com/video/<uuid>` and `/<slug>/videos/<uuid>`
  are "page not found") but the id the site's newer API lists: `web.kick.com/api/v1/channels/
  <channel id>/videos` (the channel's id on the site - `id` of `/api/v2/channels/<slug>`,
  not its user id), plain HTTP, no token, answers with `data`: per stream `id`, `start_time`
  and `end_time` (ISO, UTC; no end while it is on), `is_live`, `duration` (s), `status`
  (`public` or `sub_only`) and `original_expires_at` (a month after it began); its
  `recording_url` is empty - where the footage is, `/playback` above tells. The page's player starts at `?t=<seconds>` (its own share button
  writes the same), counted from the VOD's start.
- Twitch: `twitch.tv/videos/<id>?t=1h2m3s`, the past broadcast of a stream that is on as
  well.
- Seen in November 2026: Kick's VOD host (`stream.kick.com`) answers for its playlists and
  segments with `Access-Control-Allow-Origin: *`, so a page elsewhere can play a VOD - the
  review page does, with hls.js. Its playlist is an `EVENT` one from the stream's start, in
  12.5 s segments, each with its program date-time, ended (`#EXT-X-ENDLIST`) once the stream
  is over. Twitch's (`usher.ttvnw.net`, the segments on CloudFront) answers without that
  header, so no page but Twitch's own can play its past broadcasts.
- The VOD begins before the start the site lists for its stream: a VOD's first segment was
  dated 5 s before it (no gaps after). So a link to a moment is counted by the VOD's own
  clock, from its playlist, as the page's player goes and a clip is cut by; counted from the
  start the site lists - where the playlist can't be read - it lands that much earlier.

**2. Manual official clips (`clip_creator.py`, `scripts/create_clip.py`)**
- Kick's own "Create Clip" button hits `POST /api/internal/v1/livestreams/{livestream_slug}/clips`
  (body `{"duration": 180}`, cuts a 180s source buffer *server-side* — not a client-side
  recording buffer, despite what some reverse-engineered docs elsewhere claim) then
  `POST .../clips/{clip_id}/finalize` (body `{"duration", "start_time" (offset into the
  180s source), "title"}`) returning the public clip. `livestream_slug` (distinct from
  the stable numeric livestream id) is embedded in the channel page's HTML and appears
  to rotate, so it's re-extracted fresh each call.
- Requires being logged in as a real Kick account (`scripts/kick_login.py` captures that
  session once) — clips get attributed to whichever account logged in there.
- Not wired into the automatic pipeline; it's a standalone manual tool.
