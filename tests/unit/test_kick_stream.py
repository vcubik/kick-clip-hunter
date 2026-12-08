"""Where the recording of a Kick channel's stream is (its VOD): the site's
newer API's list of the channel's streams, asked over plain HTTP, the one a
time was in, and where the site tells its player that one's footage is - and
where a person watches it. The browser that finds a live stream's address is
not tested here (see docs/testing.md)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from kick_clip_hunter import kick_client, kick_stream
from kick_clip_hunter.platforms import (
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
from tests.support.kick_api import FakeChannel, kick_video, site_video, site_video_id

T0 = datetime(2026, 10, 21, 19, 2, 25, tzinfo=timezone.utc)
SOURCE = "https://stream.kick.com/ivs/v1/1/abc/2026/10/21/19/2/xyz/media/hls/master.m3u8"
OLDER = "https://stream.kick.com/ivs/v1/1/abc/2026/10/20/19/2/old/media/hls/master.m3u8"


def minutes(count: float) -> timedelta:
    return timedelta(minutes=count)


def listed(*videos: dict) -> list[dict]:
    """Streams made with kick_video, as the site's newer API lists them."""
    channel = FakeChannel("some_channel", 1)
    return [site_video(video, channel) for video in videos]


class TestWhichStreamATimeWasIn:
    def test_the_stream_whose_time_it_lies_in(self):
        earlier, stream = listed(kick_video(T0 - minutes(600), 3600), kick_video(T0, 4 * 3600))

        assert kick_stream.site_covering([stream, earlier], T0 + minutes(90)) == stream

    def test_one_that_is_on_reaches_to_now(self):
        [stream] = listed(kick_video(T0, 0, live=True))

        assert kick_stream.site_covering([stream], T0 + minutes(500)) == stream

    def test_a_moment_just_outside_a_streams_time_is_still_its(self):
        # The VOD begins a few seconds before the start kick.com gives, and
        # the end it gives is to the second.
        [stream] = listed(kick_video(T0, 3600))

        assert kick_stream.site_covering([stream], T0 - timedelta(seconds=10)) == stream
        assert kick_stream.site_covering([stream], T0 + minutes(60) + timedelta(seconds=10)) == stream

    def test_of_two_near_streams_the_one_it_is_in_wins(self):
        first, second = listed(kick_video(T0, 90), kick_video(T0 + timedelta(seconds=120), 3600))

        assert kick_stream.site_covering([second, first], T0 + timedelta(seconds=80)) == first
        assert kick_stream.site_covering([second, first], T0 + timedelta(seconds=125)) == second

    def test_a_time_far_from_every_stream_is_in_none(self):
        [stream] = listed(kick_video(T0, 3600))

        assert kick_stream.site_covering([stream], T0 + minutes(90)) is None
        assert kick_stream.site_covering([stream], T0 - minutes(5)) is None


class TestTheVodsAddress:
    """The site tells its player where a stream's footage is only by
    addresses in the directory the VOD is written to; the VOD's own master
    playlist is in it."""

    DIRECTORY = "https://stream.kick.com/ivs/v1/1/abc/2026/10/21/19/2/xyz/media/"

    def test_it_is_found_by_the_preview_pictures(self):
        playback = {"thumbnail": self.DIRECTORY + "thumbnails/thumbnail-sheet-{index}.webp", "dvr": ""}

        assert kick_stream.vod_master(playback) == self.DIRECTORY + "hls/master.m3u8"

    def test_while_the_stream_is_on_by_its_own_playlist_too(self):
        playback = {"thumbnail": "", "dvr": self.DIRECTORY + "hls/byte-range-multivariant.m3u8"}

        assert kick_stream.vod_master(playback) == self.DIRECTORY + "hls/master.m3u8"

    def test_the_sites_own_addresses_of_it_are_not_taken(self):
        # Through the site, with a session of its own that ads may be put in.
        playback = {"thumbnail": "", "dvr": "", "vod": "https://web.kick.com/api/v1/stream/manifest.m3u8?init=x"}

        assert kick_stream.vod_master(playback) is None
        assert kick_stream.vod_master({}) is None

    @pytest.mark.anyio
    async def test_a_site_playlist_that_lists_nothing_in_a_vods_directory_gives_none(self, kick_api):
        # Its playlists by addresses relative to it; their segments elsewhere.
        manifest = "https://web.kick.com/api/v1/stream/manifest.m3u8?init=x"
        kick_api.site_playlists[manifest] = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvariant/0.m3u8\n"
        kick_api.site_playlists["https://web.kick.com/api/v1/stream/variant/0.m3u8"] = (
            "#EXTM3U\n#EXTINF:10.0,\nhttps://cdn.example/0.ts\n"
        )

        assert await kick_stream.vod_master_through({"thumbnail": "", "dvr": "", "vod": manifest}) is None

        kick_api.site_playlists[manifest] = "#EXTM3U\n"
        assert await kick_stream.vod_master_through({"vod": manifest}) is None
        assert await kick_stream.vod_master_through({"vod": ""}) is None


class TestFindingTheVod:
    def test_the_vod_of_the_stream_a_time_was_in_is_found_by_its_address(self, kick_api):
        channel = kick_api.add_channel("Some_Channel", 1)
        channel.videos = [kick_video(T0, 4 * 3600, SOURCE), kick_video(T0 - minutes(1440), 3600, OLDER)]

        assert kick_stream.vod_at("Some_Channel", T0 + minutes(60)) == Vod(master=SOURCE)
        # The site's newer list, by the channel's id there; then where that
        # stream's footage is, asked as the site's player asks. No token.
        assert kick_api.calls("GET", "web.kick.com/api/v1/channels/2/videos") == [{}]
        [asked] = kick_api.calls("POST", f"web.kick.com/api/v1/stream/{site_video_id(channel.videos[0])}/playback")
        assert asked == kick_client.PLAYBACK_REQUEST

    def test_the_vod_of_the_stream_that_is_on_is_found_too(self, kick_api):
        kick_api.add_channel("some_channel", 1).videos = [kick_video(T0, 0, SOURCE, live=True)]

        assert kick_stream.vod_at("some_channel", T0 + minutes(5)).master == SOURCE

    def test_one_kept_for_subscribers_is_found_while_its_stream_is_on(self, kick_api):
        # Anyone may watch it then, whatever the channel keeps afterwards.
        kick_api.add_channel("some_channel", 1).videos = [
            kick_video(T0, 0, SOURCE, live=True, status="subscriber_only")
        ]

        assert kick_stream.vod_at("some_channel", T0 + minutes(5)).master == SOURCE

    def test_a_vod_for_subscribers_only_is_none_to_be_had(self, kick_api):
        kick_api.add_channel("some_channel", 1).videos = [kick_video(T0, 3600, SOURCE, status="subscriber_only")]

        with pytest.raises(NoVod, match="for the channel's subscribers only"):
            kick_stream.vod_at("some_channel", T0 + minutes(5))

    def test_a_stream_the_site_gives_no_address_of_has_none(self, kick_api):
        kick_api.add_channel("some_channel", 1).videos = [kick_video(T0, 3600, "", status="public")]

        with pytest.raises(NoVod, match="no address"):
            kick_stream.vod_at("some_channel", T0 + minutes(5))

    def test_a_stream_over_is_found_through_the_sites_own_playlist_where_no_pictures_are_named(self, kick_api):
        # As kick.com has answered since December 2026: once a stream is
        # over, only a playlist through the site, with a token that runs out,
        # says where its footage is - by the segments it lists.
        channel = kick_api.add_channel("some_channel", 1)
        channel.videos = [kick_video(T0, 3600, SOURCE, pictures=False)]

        assert kick_stream.vod_at("some_channel", T0 + minutes(5)) == Vod(master=SOURCE)
        assert kick_api.calls("GET", "web.kick.com/api/v1/stream/manifest.m3u8") == [
            {"init": site_video_id(channel.videos[0])}
        ]

    def test_the_sites_own_playlist_not_answering_is_said(self, kick_api):
        kick_api.add_channel("some_channel", 1).videos = [kick_video(T0, 3600, SOURCE, pictures=False)]
        kick_api.failures["manifest.m3u8"] = 503

        with pytest.raises(NoVod, match=r"could not be asked where the VOD of that stream is .*HTTPStatusError"):
            kick_stream.vod_at("some_channel", T0 + minutes(5))

    def test_a_stream_kick_does_not_list_has_none(self, kick_api):
        kick_api.add_channel("some_channel", 1).videos = [kick_video(T0, 3600, SOURCE)]

        with pytest.raises(NoVod, match="Kick lists no VOD of that stream"):
            kick_stream.vod_at("some_channel", T0 - minutes(600))

    def test_kick_not_answering_is_said(self, kick_api):
        kick_api.add_channel("some_channel", 1).videos = [kick_video(T0, 3600, SOURCE)]
        kick_api.failures["/videos"] = 503

        with pytest.raises(NoVod, match=r"could not be asked .*HTTPStatusError"):
            kick_stream.vod_at("some_channel", T0 + minutes(5))

    def test_kick_not_saying_where_the_footage_is_is_said(self, kick_api):
        kick_api.add_channel("some_channel", 1).videos = [kick_video(T0, 3600, SOURCE)]
        kick_api.failures["/playback"] = 503

        with pytest.raises(NoVod, match=r"could not be asked where the VOD of that stream is .*HTTPStatusError"):
            kick_stream.vod_at("some_channel", T0 + minutes(5))


class TestWhereAVodIsWatched:
    """kick.com's pages address a VOD by an id only the site's newer API
    lists, and start its player at the time the address says."""

    def test_the_page_is_addressed_by_the_sites_own_id_from_a_whole_second(self):
        assert kick_stream.watch_link("some_channel", "01a1-b2", 4003.8) == (
            "https://kick.com/some_channel/videos/01a1-b2?t=4003"
        )

    def test_a_time_before_the_vod_begins_starts_it_at_its_beginning(self):
        assert kick_stream.watch_link("some_channel", "01a1-b2", -12.0).endswith("?t=0")

    def test_the_sites_newer_list_places_a_stream_by_when_it_began_and_ended(self):
        over = {"id": "a", "start_time": "2026-10-21T19:02:25Z", "end_time": "2026-10-21T20:02:25Z", "is_live": False}
        on = {"id": "b", "start_time": "2026-10-21T22:00:00Z", "end_time": None, "is_live": True}

        assert kick_stream.site_covering([on, over], T0 + minutes(30)) == over
        assert kick_stream.site_covering([on, over], T0 + minutes(600)) == on
        assert kick_stream.site_covering([on, over], T0 + minutes(120)) is None
        assert kick_stream.site_covering([{"start_time": None}, "junk", over], T0 + minutes(1)) == over

    @pytest.mark.anyio
    async def test_the_stream_a_time_was_in_is_linked_to_from_then(self, kick_api):
        channel = kick_api.add_channel("Some_Channel", 1)
        channel.videos = [kick_video(T0, 4 * 3600, SOURCE), kick_video(T0 - minutes(1440), 3600, OLDER)]

        link = await kick_stream.watch_link_at("Some_Channel", T0 + minutes(60) + timedelta(seconds=5))

        # A little later than asked: the moment itself comes some way into
        # its clip.
        seconds = 3605 + WATCH_LATER_SECONDS
        assert link == f"https://kick.com/some_channel/videos/{site_video_id(channel.videos[0])}?t={seconds}"
        # By the channel's id on the site, which kick.com's own page of it says.
        assert kick_api.calls("GET", "web.kick.com/api/v1/channels/2/videos") == [{}]

    @pytest.mark.anyio
    async def test_a_time_placed_by_the_vods_own_clock_is_linked_to_from_there(self, kick_api):
        # The VOD begins a few seconds before the start kick.com lists: where
        # the caller read how far into the VOD the time is, that is where the
        # page starts.
        channel = kick_api.add_channel("some_channel", 1)
        channel.videos = [kick_video(T0, 4 * 3600, SOURCE)]

        link = await kick_stream.watch_link_at("some_channel", T0 + minutes(60), into=3604.6)

        seconds = 3604 + WATCH_LATER_SECONDS
        assert link == f"https://kick.com/some_channel/videos/{site_video_id(channel.videos[0])}?t={seconds}"

    @pytest.mark.anyio
    async def test_the_stream_that_is_on_is_linked_to_as_well(self, kick_api):
        channel = kick_api.add_channel("some_channel", 1)
        channel.videos = [kick_video(T0, 0, SOURCE, live=True)]

        link = await kick_stream.watch_link_at("some_channel", T0 + minutes(5))

        assert link.endswith(f"/videos/{site_video_id(channel.videos[0])}?t={300 + WATCH_LATER_SECONDS}")

    @pytest.mark.anyio
    async def test_a_time_no_stream_was_in_has_none(self, kick_api):
        kick_api.add_channel("some_channel", 1).videos = [kick_video(T0, 3600, SOURCE)]

        with pytest.raises(NoVod, match="Kick lists no VOD of that stream"):
            await kick_stream.watch_link_at("some_channel", T0 - minutes(600))

    @pytest.mark.anyio
    async def test_kick_not_answering_is_said(self, kick_api):
        kick_api.add_channel("some_channel", 1).videos = [kick_video(T0, 3600, SOURCE)]
        kick_api.failures["web.kick.com"] = 503

        with pytest.raises(NoVod, match=r"could not be asked .*HTTPStatusError"):
            await kick_stream.watch_link_at("some_channel", T0 + minutes(5))


@pytest.mark.anyio
class TestWhatKickListsOfAChannelsVods:
    async def test_a_channel_whose_vods_stay_public_has_nothing_in_the_way(self, kick_api):
        kick_api.add_channel("some_channel", 1).videos = [
            kick_video(T0, 0, SOURCE, live=True),
            kick_video(T0 - minutes(1440), 3600, SOURCE),
        ]

        assert await kick_stream.vod_access("some_channel") == VODS_PUBLIC
        assert VODS_PUBLIC not in kick_stream.VOD_TROUBLE

    async def test_vods_kept_for_subscribers_once_a_stream_is_over_are_told_apart(self, kick_api):
        # As kick.com lists them: anyone may watch the one of a stream that
        # is still on.
        kick_api.add_channel("some_channel", 1).videos = [
            kick_video(T0, 0, SOURCE, live=True),
            kick_video(T0 - minutes(1440), 3600, SOURCE, status="subscriber_only"),
        ]

        assert await kick_stream.vod_access("some_channel") == VODS_FOR_SUBSCRIBERS
        assert kick_stream.VOD_TROUBLE[VODS_FOR_SUBSCRIBERS] == (
            "Kick keeps this channel's VODs for its subscribers only once a stream is over: "
            "a moment's clip can be cut only while its stream is still on."
        )

    async def test_vods_kept_from_anyone_else_are_hidden(self, kick_api):
        kick_api.add_channel("some_channel", 1).videos = [kick_video(T0, 3600, SOURCE, status="private")]

        assert await kick_stream.vod_access("some_channel") == VODS_HIDDEN
        assert "from the public" in kick_stream.VOD_TROUBLE[VODS_HIDDEN]

    async def test_a_channel_kick_lists_no_vods_of_has_none(self, kick_api):
        kick_api.add_channel("some_channel", 1)

        assert await kick_stream.vod_access("some_channel") == VODS_NONE
        assert kick_stream.VOD_TROUBLE[VODS_NONE].startswith("Kick lists no VODs of this channel")

    async def test_only_a_stream_that_is_on_tells_nothing_either_way(self, kick_api):
        # Anyone may watch it while it is on, whatever the channel keeps
        # afterwards.
        kick_api.add_channel("some_channel", 1).videos = [kick_video(T0, 0, SOURCE, live=True)]

        assert await kick_stream.vod_access("some_channel") is None

    async def test_kick_not_answering_says_nothing_either_way(self, kick_api):
        kick_api.add_channel("some_channel", 1)
        kick_api.failures["web.kick.com"] = 503

        assert await kick_stream.vod_access("some_channel") is None


class TestFollowingAStreamFromItsVod:
    """A stream that is on followed from the VOD Kick writes of it, found
    over plain HTTP - no browser."""

    def test_the_vod_of_the_stream_that_is_on_is_followed(self, kick_api):
        kick_api.add_channel("some_channel", 1).videos = [
            kick_video(T0, 0, SOURCE, live=True),
            kick_video(T0 - minutes(1440), 3600, OLDER),
        ]

        assert kick_stream.get_stream_urls_from_vod("Some_Channel") == StreamUrls(
            live=SOURCE, vod=SOURCE, from_vod=True
        )

    def test_a_channel_with_no_stream_on_has_none(self, kick_api):
        kick_api.add_channel("some_channel", 1).videos = [kick_video(T0, 3600, SOURCE)]

        with pytest.raises(StreamUrlError, match="is it live"):
            kick_stream.get_stream_urls_from_vod("some_channel")

    def test_kick_not_answering_is_said(self, kick_api):
        kick_api.add_channel("some_channel", 1).videos = [kick_video(T0, 0, SOURCE, live=True)]
        kick_api.failures["/playback"] = 503

        with pytest.raises(StreamUrlError, match="HTTPStatusError"):
            kick_stream.get_stream_urls_from_vod("some_channel")
