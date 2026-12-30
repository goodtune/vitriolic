"""
Tests for adhoc live stream events associated with a competition Season.
"""

import datetime
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib import messages
from django.contrib.messages import Message, get_messages
from django.contrib.messages.test import MessagesTestMixin
from django.core.exceptions import ValidationError
from django.db.models import ProtectedError
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
from test_plus import TestCase

from touchtechnology.admin.tests.shells import by_shell
from touchtechnology.common.tests.caches import WarmCachesMixin
from touchtechnology.common.tests.factories import UserFactory
from tournamentcontrol.competition.admin import (
    YOUTUBE_AUTH_EXPIRED_MESSAGE,
    YOUTUBE_NOT_AUTHORISED_MESSAGE,
    YOUTUBE_NOT_UPDATED_MESSAGE,
)
from tournamentcontrol.competition.forms import LiveStreamEventForm
from tournamentcontrol.competition.models import LiveStreamEvent, LiveStreamKey
from tournamentcontrol.competition.tasks import (
    build_live_stream_event_body,
    delete_youtube_broadcast,
    delete_youtube_stream,
    sync_live_stream_event,
)
from tournamentcontrol.competition.tests import factories

UTC = ZoneInfo("UTC")


#: What the season's edit page costs, with the site, the content types and the
#: sitemap's URL tree already looked up (see ``WarmCachesMixin``). The Explorer
#: shell draws fewer panels.
def season_edit_queries():
    return by_shell(workbook=28, explorer=22)


def _http_error(status, message):
    resp = mock.Mock(status=status, reason=message)
    return HttpError(resp=resp, content=message.encode())


#: The button that copies an event's video link, as its row in the season's
#: list of events draws it.
def copy_video_link():
    return by_shell(
        workbook=(
            '<button type="button" class="wb-button wb-button-small" '
            'data-wb-copy="https://youtu.be/adhoc123" data-wb-copied="Copied">'
            '<svg class="wb-icon" aria-hidden="true" focusable="false">'
            '<use href="/static/touchtechnology/admin/workbook/icons.svg#link"></use>'
            "</svg><span>Copy video link</span></button>"
        ),
        explorer=(
            '<button type="button" class="button compact" '
            'data-copy="https://youtu.be/adhoc123" data-copied="Copied">'
            '<svg class="icon" aria-hidden="true" focusable="false">'
            '<use href="/static/touchtechnology/admin/explorer/img/icons.svg#copy">'
            '</use></svg><span class="copy-label">Copy video link</span></button>'
        ),
    )


#: The link to an object from its row in one of the season's lists.
def row_link(url, text, icon):
    return by_shell(
        workbook=f'<a href="{url}">{text}</a>',
        explorer=(
            f'<a href="{url}"><svg class="icon" aria-hidden="true" focusable="false">'
            f'<use href="/static/touchtechnology/admin/explorer/img/icons.svg#{icon}">'
            f"</use></svg><span>{text}</span></a>"
        ),
    )


#: The season's tab of live stream events, holding ``count`` of them.
def events_tab(count):
    return by_shell(
        workbook=(
            '<a class="wb-tab" role="tab" id="live_stream_events-tab" '
            'href="#live_stream_events-pane" aria-controls="live_stream_events-pane" '
            'aria-selected="false" aria-label="Live stream events">Live stream events '
            f'<span class="wb-tab-count" aria-hidden="true">{count}</span></a>'
        ),
        explorer=(
            '<a class="tab" role="tab" id="live_stream_events-tab-link" '
            'href="#live_stream_events-tab" aria-controls="live_stream_events-tab" '
            'aria-selected="false" tabindex="-1">'
            '<svg class="icon" aria-hidden="true" focusable="false">'
            '<use href="/static/touchtechnology/admin/explorer/img/icons.svg#video">'
            "</use></svg><span>Live stream events</span>"
            '<span class="count" aria-hidden="true" '
            'data-count-of="live_stream_events-tab" hidden></span></a>'
        ),
    )


class LiveStreamEventModelTests(TestCase):
    def test_str_is_title(self):
        event = factories.LiveStreamEventFactory.create(title="Opening Ceremony")
        self.assertEqual(str(event), "Opening Ceremony")

    def test_clean_rejects_stop_before_start(self):
        event = factories.LiveStreamEventFactory.create()
        event.stop = event.start - datetime.timedelta(minutes=30)
        with self.assertRaises(ValidationError) as cm:
            event.clean()
        self.assertIn("stop", cm.exception.message_dict)

    def test_clean_rejects_stop_equal_to_start(self):
        event = factories.LiveStreamEventFactory.create()
        event.stop = event.start
        with self.assertRaises(ValidationError) as cm:
            event.clean()
        self.assertIn("stop", cm.exception.message_dict)

    def test_clean_rejects_stream_key_from_another_season(self):
        event = factories.LiveStreamEventFactory.create()
        other_key = factories.LiveStreamKeyFactory.create()
        event.stream_key = other_key
        with self.assertRaises(ValidationError) as cm:
            event.clean()
        self.assertIn("stream_key", cm.exception.message_dict)

    def test_clean_accepts_stream_key_from_same_season(self):
        event = factories.LiveStreamEventFactory.create()
        event.stream_key = factories.LiveStreamKeyFactory.create(season=event.season)
        self.assertEqual(event.clean(), None)

    def test_thumbnail_prefers_event_image(self):
        event = factories.LiveStreamEventFactory.create(
            season__live_stream_thumbnail_image=b"season-bytes",
            live_stream_thumbnail_image=b"event-bytes",
        )
        media = event.get_thumbnail_media_upload()
        self.assertEqual(media.getbytes(0, 11), b"event-bytes")

    def test_thumbnail_falls_back_to_season_image(self):
        event = factories.LiveStreamEventFactory.create(
            season__live_stream_thumbnail_image=b"season-bytes",
        )
        media = event.get_thumbnail_media_upload()
        self.assertEqual(media.getbytes(0, 12), b"season-bytes")

    def test_thumbnail_none_when_no_images(self):
        event = factories.LiveStreamEventFactory.create()
        self.assertEqual(event.get_thumbnail_media_upload(), None)

    def test_admin_urls(self):
        event = factories.LiveStreamEventFactory.create()
        self.assertEqual(
            str(event.urls["edit"]),
            self.reverse(
                "admin:fixja:competition:season:livestreamevent:edit",
                event.season.competition_id,
                event.season_id,
                event.pk,
            ),
        )
        self.assertCountEqual(event.urls.keys(), ["add", "edit", "delete"])

    def test_season_relation(self):
        event = factories.LiveStreamEventFactory.create()
        self.assertCountEqual(event.season.live_stream_events.all(), [event])

    def test_video_url(self):
        event = factories.LiveStreamEventFactory.create(external_identifier="adhoc123")
        self.assertEqual(event.video_url, "https://youtu.be/adhoc123")


class LiveStreamKeyModelTests(TestCase):
    def test_str_without_generated_key_is_title(self):
        stream_key = LiveStreamKey(title="Roaming Camera")
        self.assertEqual(str(stream_key), "Roaming Camera")

    def test_str_with_generated_key_includes_key(self):
        stream_key = factories.LiveStreamKeyFactory.create(
            title="Roaming Camera", stream_key="abcd-1234"
        )
        self.assertEqual(str(stream_key), "Roaming Camera (abcd-1234)")

    def test_season_relation(self):
        stream_key = factories.LiveStreamKeyFactory.create()
        self.assertCountEqual(stream_key.season.live_stream_keys.all(), [stream_key])

    def test_admin_urls(self):
        stream_key = factories.LiveStreamKeyFactory.create()
        self.assertEqual(
            str(stream_key.urls["edit"]),
            self.reverse(
                "admin:fixja:competition:season:livestreamkey:edit",
                stream_key.season.competition_id,
                stream_key.season_id,
                stream_key.pk,
            ),
        )
        self.assertCountEqual(stream_key.urls.keys(), ["add", "edit", "delete"])

    def test_protected_while_referenced_by_event(self):
        stream_key = factories.LiveStreamKeyFactory.create()
        factories.LiveStreamEventFactory.create(
            season=stream_key.season, stream_key=stream_key
        )
        with self.assertRaises(ProtectedError):
            stream_key.delete()


class LiveStreamEventFormTests(TestCase):
    def test_stream_key_choices_limited_to_season_pool(self):
        event = factories.LiveStreamEventFactory.create()
        stream_key = factories.LiveStreamKeyFactory.create(season=event.season)
        factories.LiveStreamKeyFactory.create()  # another season entirely
        form = LiveStreamEventForm(instance=event)
        self.assertCountEqual(form.fields["stream_key"].queryset, [stream_key])

    def test_stop_before_start_is_invalid(self):
        season = factories.SeasonFactory.create(timezone="UTC")
        form = LiveStreamEventForm(
            instance=LiveStreamEvent(season=season),
            data={
                "title": "Opening Ceremony",
                "description": "",
                "start_0_year": "2025",
                "start_0_month": "5",
                "start_0_day": "1",
                "start_1": "19",
                "start_2": "0",
                "stop_0_year": "2025",
                "stop_0_month": "5",
                "stop_0_day": "1",
                "stop_1": "18",
                "stop_2": "0",
            },
        )
        self.assertEqual(form.is_valid(), False)
        self.assertIn("stop", form.errors)

    def test_live_stream_toggle_only_offered_after_creation(self):
        season = factories.SeasonFactory.create()
        add_form = LiveStreamEventForm(instance=LiveStreamEvent(season=season))
        self.assertNotIn("live_stream", add_form.fields)
        edit_form = LiveStreamEventForm(
            instance=factories.LiveStreamEventFactory.create(season=season)
        )
        self.assertIn("live_stream", edit_form.fields)

    def test_valid_form_saves_event(self):
        season = factories.SeasonFactory.create(timezone="UTC")
        stream_key = factories.LiveStreamKeyFactory.create(season=season)
        # The admin assigns the broadcast identifier issued by the YouTube
        # platform before the form is saved; simulate that here.
        form = LiveStreamEventForm(
            instance=LiveStreamEvent(season=season, external_identifier="adhoc999"),
            data={
                "title": "Opening Ceremony",
                "description": "Live from the main field.",
                "start_0_year": "2025",
                "start_0_month": "5",
                "start_0_day": "1",
                "start_1": "19",
                "start_2": "0",
                "stop_0_year": "2025",
                "stop_0_month": "5",
                "stop_0_day": "1",
                "stop_1": "20",
                "stop_2": "30",
                "stream_key": str(stream_key.pk),
            },
        )
        self.assertEqual(form.is_valid(), True, form.errors)
        event = form.save()
        self.assertEqual(event.pk, "adhoc999")
        self.assertEqual(event.season, season)
        self.assertEqual(event.start, datetime.datetime(2025, 5, 1, 19, 0, tzinfo=UTC))
        self.assertEqual(event.stop, datetime.datetime(2025, 5, 1, 20, 30, tzinfo=UTC))
        self.assertEqual(event.stream_key, stream_key)

    def test_times_are_implied_in_season_timezone(self):
        sydney = ZoneInfo("Australia/Sydney")
        season = factories.SeasonFactory.create(timezone="Australia/Sydney")
        form = LiveStreamEventForm(
            instance=LiveStreamEvent(season=season, external_identifier="adhoc998"),
            data={
                "title": "Opening Ceremony",
                "description": "",
                "start_0_year": "2025",
                "start_0_month": "5",
                "start_0_day": "1",
                "start_1": "19",
                "start_2": "0",
                "stop_0_year": "2025",
                "stop_0_month": "5",
                "stop_0_day": "1",
                "stop_1": "20",
                "stop_2": "30",
            },
        )
        self.assertEqual(form.is_valid(), True, form.errors)
        event = form.save()
        # Entered as 19:00 with no timezone component — implied Sydney time.
        self.assertEqual(
            event.start,
            datetime.datetime(2025, 5, 1, 19, 0, tzinfo=sydney),
        )
        self.assertEqual(
            event.start.astimezone(UTC),
            datetime.datetime(2025, 5, 1, 9, 0, tzinfo=UTC),
        )

    def test_initial_values_render_in_season_timezone(self):
        season = factories.SeasonFactory.create(timezone="Australia/Sydney")
        event = factories.LiveStreamEventFactory.create(
            season=season,
            start=datetime.datetime(2025, 5, 1, 6, 0, tzinfo=UTC),
            stop=datetime.datetime(2025, 5, 1, 7, 30, tzinfo=UTC),
        )
        form = LiveStreamEventForm(instance=event)
        # 06:00 UTC is 16:00 in Sydney — components display season-local.
        self.assertEqual(
            form.fields["start"].widget.decompress(event.start),
            [datetime.date(2025, 5, 1), 16, 0],
        )
        self.assertEqual(
            form.fields["stop"].widget.decompress(event.stop),
            [datetime.date(2025, 5, 1), 17, 30],
        )

    def test_help_text_names_the_season_timezone(self):
        season = factories.SeasonFactory.create(timezone="Australia/Sydney")
        form = LiveStreamEventForm(instance=LiveStreamEvent(season=season))
        self.assertIn("Australia/Sydney", form.fields["start"].help_text)
        self.assertIn("Australia/Sydney", form.fields["stop"].help_text)


class BuildLiveStreamEventBodyTests(TestCase):
    def test_body_uses_event_details(self):
        event = factories.LiveStreamEventFactory.create(
            title="Grand Final Presentation",
            description="Trophy presentation and speeches.",
            start=datetime.datetime(2025, 5, 3, 6, 0, tzinfo=UTC),
            stop=datetime.datetime(2025, 5, 3, 7, 30, tzinfo=UTC),
            season__live_stream_privacy="unlisted",
        )
        body = build_live_stream_event_body(event)
        self.assertEqual(body["snippet"]["title"], "Grand Final Presentation")
        self.assertEqual(
            body["snippet"]["description"], "Trophy presentation and speeches."
        )
        self.assertEqual(
            body["snippet"]["scheduledStartTime"], "2025-05-03T06:00:00+00:00"
        )
        self.assertEqual(
            body["snippet"]["scheduledEndTime"], "2025-05-03T07:30:00+00:00"
        )
        self.assertEqual(body["status"]["privacyStatus"], "unlisted")

    def test_body_normalises_to_utc(self):
        sydney = ZoneInfo("Australia/Sydney")
        event = factories.LiveStreamEventFactory.create(
            start=datetime.datetime(2025, 5, 3, 16, 0, tzinfo=sydney),
            stop=datetime.datetime(2025, 5, 3, 17, 0, tzinfo=sydney),
        )
        body = build_live_stream_event_body(event)
        self.assertEqual(
            body["snippet"]["scheduledStartTime"], "2025-05-03T06:00:00+00:00"
        )
        self.assertEqual(
            body["snippet"]["scheduledEndTime"], "2025-05-03T07:00:00+00:00"
        )


class SyncLiveStreamEventTests(TestCase):
    def _event(self, **kwargs):
        kwargs.setdefault("season__live_stream", True)
        kwargs.setdefault("season__live_stream_client_id", "client-id")
        kwargs.setdefault("season__live_stream_client_secret", "client-secret")
        kwargs.setdefault("season__live_stream_refresh_token", "refresh-token")
        return factories.LiveStreamEventFactory.create(**kwargs)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_update_binds_to_selected_stream_key(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube
        mock_youtube.liveBroadcasts.return_value.bind.return_value.execute.return_value = {
            "contentDetails": {"boundStreamId": "stream456"}
        }

        event = self._event(external_identifier="adhoc123")
        event.stream_key = factories.LiveStreamKeyFactory.create(
            season=event.season,
            external_identifier="stream456",
            stream_key="abcd-1234",
        )
        event.save()

        sync_live_stream_event(event.pk)

        mock_youtube.liveBroadcasts.return_value.bind.assert_called_once_with(
            part="id,snippet,contentDetails,status",
            id="adhoc123",
            streamId="stream456",
        )
        event.refresh_from_db()
        self.assertEqual(event.live_stream_bind, "stream456")

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_unbinds_when_stream_key_removed(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        event = self._event(
            external_identifier="adhoc123", live_stream_bind="stream456"
        )
        sync_live_stream_event(event.pk)

        mock_youtube.liveBroadcasts.return_value.bind.assert_called_once_with(
            part="id,snippet,contentDetails,status",
            id="adhoc123",
        )
        event.refresh_from_db()
        self.assertEqual(event.live_stream_bind, None)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_update_existing_broadcast(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        event = self._event(external_identifier="adhoc123")
        sync_live_stream_event(event.pk)

        mock_youtube.liveBroadcasts.return_value.update.assert_called_once()
        body = mock_youtube.liveBroadcasts.return_value.update.call_args.kwargs["body"]
        self.assertEqual(body["id"], "adhoc123")
        mock_youtube.liveBroadcasts.return_value.insert.assert_not_called()

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_disable_live_stream_deletes_broadcast(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        event = self._event(
            external_identifier="adhoc123",
            live_stream=False,
            live_stream_bind="stream456",
        )
        sync_live_stream_event(event.pk)

        mock_youtube.liveBroadcasts.return_value.delete.assert_called_once_with(
            id="adhoc123"
        )
        # The record keeps its (never reused) primary key after the
        # broadcast has been removed from the platform.
        event.refresh_from_db()
        self.assertEqual(event.external_identifier, "adhoc123")
        self.assertEqual(event.live_stream_bind, None)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_disable_live_stream_tolerates_missing_broadcast(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube
        mock_youtube.liveBroadcasts.return_value.delete.return_value.execute.side_effect = _http_error(
            404, "not found"
        )

        event = self._event(
            external_identifier="adhoc123",
            live_stream=False,
            live_stream_bind="stream456",
        )
        sync_live_stream_event(event.pk)

        event.refresh_from_db()
        self.assertEqual(event.live_stream_bind, None)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_update_skips_when_broadcast_removed(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube
        mock_youtube.liveBroadcasts.return_value.update.return_value.execute.side_effect = _http_error(
            404, "not found"
        )

        event = self._event(external_identifier="adhoc123")
        sync_live_stream_event(event.pk)

        # A broadcast that has been removed from the platform cannot be
        # reinstated under the same identifier; nothing further is synced.
        mock_youtube.liveBroadcasts.return_value.bind.assert_not_called()

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_no_credentials_skips_api(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        event = factories.LiveStreamEventFactory.create()
        sync_live_stream_event(event.pk)

        mock_youtube.liveBroadcasts.assert_not_called()

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_returns_quietly_when_event_was_deleted(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        event = self._event()
        pk = event.pk
        event.delete()
        sync_live_stream_event(pk)

        mock_youtube.liveBroadcasts.assert_not_called()

    @mock.patch("tournamentcontrol.competition.tasks.set_live_stream_event_thumbnail")
    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_update_queues_thumbnail_when_available(
        self, mock_youtube_prop, mock_thumbnail
    ):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        event = self._event(live_stream_thumbnail_image=b"event-bytes")
        sync_live_stream_event(event.pk)

        mock_thumbnail.s.assert_called_once_with(event.pk)


class DeleteYoutubeBroadcastTests(TestCase):
    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_deletes_broadcast(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        season = factories.SeasonFactory.create(
            live_stream=True,
            live_stream_client_id="client-id",
            live_stream_client_secret="client-secret",
            live_stream_refresh_token="refresh-token",
        )
        delete_youtube_broadcast(season.pk, "adhoc123")

        mock_youtube.liveBroadcasts.return_value.delete.assert_called_once_with(
            id="adhoc123"
        )

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_no_credentials_skips_api(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        season = factories.SeasonFactory.create()
        delete_youtube_broadcast(season.pk, "adhoc123")

        mock_youtube.liveBroadcasts.assert_not_called()

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_tolerates_already_deleted(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube
        mock_youtube.liveBroadcasts.return_value.delete.return_value.execute.side_effect = _http_error(
            404, "not found"
        )

        season = factories.SeasonFactory.create(
            live_stream=True,
            live_stream_client_id="client-id",
            live_stream_client_secret="client-secret",
            live_stream_refresh_token="refresh-token",
        )
        self.assertEqual(delete_youtube_broadcast(season.pk, "adhoc123"), None)


class LiveStreamEventAdminTests(WarmCachesMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.superuser = UserFactory.create(is_staff=True, is_superuser=True)

    def test_season_edit_lists_events_when_live_stream_enabled(self):
        event = factories.LiveStreamEventFactory.create(
            title="Opening Ceremony", season__live_stream=True
        )
        with self.login(self.superuser):
            self.assertGoodView(
                "admin:fixja:competition:season:edit",
                event.season.competition_id,
                event.season_id,
            )
            self.assertResponseContains(
                row_link(event.urls["edit"], "Opening Ceremony", "video")
            )
            self.assertResponseContains(events_tab(1))

    def test_season_edit_offers_copy_video_link(self):
        event = factories.LiveStreamEventFactory.create(
            season__live_stream=True, external_identifier="adhoc123"
        )
        with self.login(self.superuser):
            self.assertGoodView(
                "admin:fixja:competition:season:edit",
                event.season.competition_id,
                event.season_id,
            )
            self.assertResponseContains(copy_video_link())

    def test_season_edit_hides_copy_video_link_for_removed_broadcast(self):
        event = factories.LiveStreamEventFactory.create(
            season__live_stream=True,
            external_identifier="adhoc123",
            live_stream=False,
        )
        self.warm_caches()
        with self.login(self.superuser), self.assertNumQueries(season_edit_queries()):
            self.get_check_200(
                "admin:fixja:competition:season:edit",
                event.season.competition_id,
                event.season_id,
            )
        self.assertResponseNotContains(copy_video_link())

    def test_season_edit_hides_events_tab_when_not_live_streamed(self):
        season = factories.SeasonFactory.create(live_stream=False)
        with self.login(self.superuser):
            self.assertGoodView(
                "admin:fixja:competition:season:edit",
                season.competition_id,
                season.pk,
            )
            self.assertResponseNotContains(events_tab(0))

    def test_add_event_requires_login(self):
        season = factories.SeasonFactory.create(live_stream=True)
        self.assertLoginRequired(
            "admin:fixja:competition:season:livestreamevent:add",
            season.competition_id,
            season.pk,
        )

    @mock.patch("tournamentcontrol.competition.admin.sync_live_stream_event")
    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_add_event_creates_broadcast_and_queues_sync(
        self, mock_youtube_prop, mock_task
    ):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube
        mock_youtube.liveBroadcasts.return_value.insert.return_value.execute.return_value = {
            "id": "adhoc123"
        }

        season = factories.SeasonFactory.create(
            live_stream=True,
            live_stream_client_id="client-id",
            live_stream_client_secret="client-secret",
            live_stream_refresh_token="refresh-token",
        )
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:livestreamevent:add",
                season.competition_id,
                season.pk,
                data={
                    "title": "Opening Ceremony",
                    "description": "",
                    "start_0_year": "2025",
                    "start_0_month": "5",
                    "start_0_day": "1",
                    "start_1": "19",
                    "start_2": "0",
                    "stop_0_year": "2025",
                    "stop_0_month": "5",
                    "stop_0_day": "1",
                    "stop_1": "20",
                    "stop_2": "30",
                },
            )
            self.assert_http_302_found()

        # The broadcast identifier issued by the platform is the primary key
        event = season.live_stream_events.get()
        self.assertEqual(event.pk, "adhoc123")
        self.assertEqual(event.title, "Opening Ceremony")
        mock_youtube.liveBroadcasts.return_value.insert.assert_called_once()
        mock_task.s.assert_called_once_with("adhoc123")

    @mock.patch("tournamentcontrol.competition.admin.sync_live_stream_event")
    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_add_event_without_credentials_is_refused(
        self, mock_youtube_prop, mock_task
    ):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        season = factories.SeasonFactory.create(live_stream=True)
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:livestreamevent:add",
                season.competition_id,
                season.pk,
                data={
                    "title": "Opening Ceremony",
                    "description": "",
                    "start_0_year": "2025",
                    "start_0_month": "5",
                    "start_0_day": "1",
                    "start_1": "19",
                    "start_2": "0",
                    "stop_0_year": "2025",
                    "stop_0_month": "5",
                    "stop_0_day": "1",
                    "stop_1": "20",
                    "stop_2": "30",
                },
            )
            self.assert_http_302_found()

        self.assertEqual(season.live_stream_events.count(), 0)
        mock_youtube.liveBroadcasts.assert_not_called()
        mock_task.s.assert_not_called()

    @mock.patch(
        "tournamentcontrol.competition.signals.live_streams.delete_youtube_broadcast"
    )
    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_delete_event_destroys_broadcast_before_removal(
        self, mock_youtube_prop, mock_task
    ):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        event = factories.LiveStreamEventFactory.create(
            season__live_stream=True,
            season__live_stream_client_id="client-id",
            season__live_stream_client_secret="client-secret",
            season__live_stream_refresh_token="refresh-token",
            external_identifier="adhoc123",
        )
        with self.login(self.superuser):
            with self.captureOnCommitCallbacks(execute=True):
                self.post(
                    "admin:fixja:competition:season:livestreamevent:delete",
                    event.season.competition_id,
                    event.season_id,
                    event.pk,
                )
            self.assert_http_302_found()

        mock_youtube.liveBroadcasts.return_value.delete.assert_called_once_with(
            id="adhoc123"
        )
        self.assertEqual(LiveStreamEvent.objects.count(), 0)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_delete_event_blocked_when_platform_delete_fails(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube
        mock_youtube.liveBroadcasts.return_value.delete.return_value.execute.side_effect = _http_error(
            500, "backend error"
        )

        event = factories.LiveStreamEventFactory.create(
            season__live_stream=True,
            season__live_stream_client_id="client-id",
            season__live_stream_client_secret="client-secret",
            season__live_stream_refresh_token="refresh-token",
            external_identifier="adhoc123",
        )
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:livestreamevent:delete",
                event.season.competition_id,
                event.season_id,
                event.pk,
            )
            self.assert_http_302_found()

        # Destruction on the platform was not confirmed, the record stays.
        self.assertEqual(LiveStreamEvent.objects.count(), 1)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_delete_event_proceeds_when_broadcast_already_gone(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube
        mock_youtube.liveBroadcasts.return_value.delete.return_value.execute.side_effect = _http_error(
            404, "not found"
        )

        event = factories.LiveStreamEventFactory.create(
            season__live_stream=True,
            season__live_stream_client_id="client-id",
            season__live_stream_client_secret="client-secret",
            season__live_stream_refresh_token="refresh-token",
            external_identifier="adhoc123",
        )
        with self.login(self.superuser):
            with self.captureOnCommitCallbacks(execute=True):
                self.post(
                    "admin:fixja:competition:season:livestreamevent:delete",
                    event.season.competition_id,
                    event.season_id,
                    event.pk,
                )
            self.assert_http_302_found()

        # Already absent from the platform is equally confirmation.
        self.assertEqual(LiveStreamEvent.objects.count(), 0)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_delete_event_without_credentials_is_blocked(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        event = factories.LiveStreamEventFactory.create(season__live_stream=True)
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:livestreamevent:delete",
                event.season.competition_id,
                event.season_id,
                event.pk,
            )
            self.assert_http_302_found()

        # Without credentials destruction cannot be confirmed, the record
        # stays and the platform is never touched.
        mock_youtube.liveBroadcasts.assert_not_called()
        self.assertEqual(LiveStreamEvent.objects.count(), 1)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_add_event_with_expired_authorisation_is_graceful(self, mock_youtube_prop):
        mock_youtube_prop.side_effect = RefreshError(
            "invalid_grant: Token has been expired or revoked."
        )

        season = factories.SeasonFactory.create(
            timezone="UTC",
            live_stream=True,
            live_stream_client_id="client-id",
            live_stream_client_secret="client-secret",
            live_stream_refresh_token="refresh-token",
        )
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:livestreamevent:add",
                season.competition_id,
                season.pk,
                data={
                    "title": "Opening Ceremony",
                    "description": "",
                    "start_0_year": "2025",
                    "start_0_month": "5",
                    "start_0_day": "1",
                    "start_1": "19",
                    "start_2": "0",
                    "stop_0_year": "2025",
                    "stop_0_month": "5",
                    "stop_0_day": "1",
                    "stop_1": "20",
                    "stop_2": "30",
                },
            )
            self.assert_http_302_found()

        self.assertEqual(season.live_stream_events.count(), 0)
        self.assertIn(
            "YouTube authorisation for this season has expired or been revoked.",
            " ".join(
                str(message)
                for message in get_messages(self.last_response.wsgi_request)
            ),
        )

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_delete_event_with_expired_authorisation_is_blocked(
        self, mock_youtube_prop
    ):
        mock_youtube_prop.side_effect = RefreshError(
            "invalid_grant: Token has been expired or revoked."
        )

        event = factories.LiveStreamEventFactory.create(
            season__live_stream=True,
            season__live_stream_client_id="client-id",
            season__live_stream_client_secret="client-secret",
            season__live_stream_refresh_token="refresh-token",
            external_identifier="adhoc123",
        )
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:livestreamevent:delete",
                event.season.competition_id,
                event.season_id,
                event.pk,
            )
            self.assert_http_302_found()

        # Destruction on the platform cannot be confirmed, the record stays.
        self.assertEqual(LiveStreamEvent.objects.count(), 1)

    @mock.patch(
        "tournamentcontrol.competition.signals.live_streams.delete_youtube_broadcast"
    )
    def test_model_delete_queues_platform_cleanup(self, mock_broadcast_task):
        """Deletion outside the admin still queues best-effort cleanup."""
        event = factories.LiveStreamEventFactory.create(
            season__live_stream=True,
            season__live_stream_client_id="client-id",
            season__live_stream_client_secret="client-secret",
            season__live_stream_refresh_token="refresh-token",
            external_identifier="adhoc123",
        )

        with self.captureOnCommitCallbacks(execute=True):
            event.delete()

        mock_broadcast_task.s.assert_called_once_with(event.season.pk, "adhoc123")


class DeleteYoutubeStreamTests(TestCase):
    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_deletes_stream(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        season = factories.SeasonFactory.create(
            live_stream=True,
            live_stream_client_id="client-id",
            live_stream_client_secret="client-secret",
            live_stream_refresh_token="refresh-token",
        )
        delete_youtube_stream(season.pk, "stream456")

        mock_youtube.liveStreams.return_value.delete.assert_called_once_with(
            id="stream456"
        )

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_no_credentials_skips_api(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        season = factories.SeasonFactory.create()
        delete_youtube_stream(season.pk, "stream456")

        mock_youtube.liveStreams.assert_not_called()

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_tolerates_already_deleted(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube
        mock_youtube.liveStreams.return_value.delete.return_value.execute.side_effect = _http_error(
            404, "not found"
        )

        season = factories.SeasonFactory.create(
            live_stream=True,
            live_stream_client_id="client-id",
            live_stream_client_secret="client-secret",
            live_stream_refresh_token="refresh-token",
        )
        self.assertEqual(delete_youtube_stream(season.pk, "stream456"), None)


class LiveStreamKeyAdminTests(MessagesTestMixin, WarmCachesMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.superuser = UserFactory.create(is_staff=True, is_superuser=True)

    def test_season_edit_lists_stream_keys_when_live_stream_enabled(self):
        stream_key = factories.LiveStreamKeyFactory.create(
            title="Roaming Camera", season__live_stream=True
        )
        self.warm_caches()
        with self.login(self.superuser), self.assertNumQueries(season_edit_queries()):
            self.get_check_200(
                "admin:fixja:competition:season:edit",
                stream_key.season.competition_id,
                stream_key.season_id,
            )
        self.assertResponseContains(
            row_link(stream_key.urls["edit"], "Roaming Camera", "key")
        )
        self.assertResponseContains(
            by_shell(
                workbook=(
                    '<a class="wb-tab" role="tab" id="live_stream_keys-tab" '
                    'href="#live_stream_keys-pane" aria-controls="live_stream_keys-pane" '
                    'aria-selected="false" aria-label="Stream keys">Stream keys '
                    '<span class="wb-tab-count" aria-hidden="true">1</span></a>'
                ),
                explorer=(
                    '<a class="tab" role="tab" id="live_stream_keys-tab-link" '
                    'href="#live_stream_keys-tab" aria-controls="live_stream_keys-tab" '
                    'aria-selected="false" tabindex="-1">'
                    '<svg class="icon" aria-hidden="true" focusable="false">'
                    '<use href="/static/touchtechnology/admin/explorer/img/icons.svg#key">'
                    "</use></svg><span>Stream keys</span>"
                    '<span class="count" aria-hidden="true" '
                    'data-count-of="live_stream_keys-tab" hidden></span></a>'
                ),
            )
        )

    def test_edit_view_renders(self):
        stream_key = factories.LiveStreamKeyFactory.create(season__live_stream=True)
        with self.login(self.superuser):
            self.get(
                "admin:fixja:competition:season:livestreamkey:edit",
                stream_key.season.competition_id,
                stream_key.season_id,
                stream_key.pk,
            )
            self.assert_http_200_ok()

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_add_stream_key_generates_key_on_youtube(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube
        mock_youtube.liveStreams.return_value.insert.return_value.execute.return_value = {
            "id": "stream456",
            "cdn": {"ingestionInfo": {"streamName": "abcd-1234"}},
        }

        season = factories.SeasonFactory.create(
            live_stream=True,
            live_stream_client_id="client-id",
            live_stream_client_secret="client-secret",
            live_stream_refresh_token="refresh-token",
        )
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:livestreamkey:add",
                season.competition_id,
                season.pk,
                data={"title": "Roaming Camera"},
            )
            self.assert_http_302_found()

        # The liveStream identifier issued by the platform is the primary key
        stream_key = season.live_stream_keys.get()
        self.assertEqual(stream_key.title, "Roaming Camera")
        self.assertEqual(stream_key.pk, "stream456")
        self.assertEqual(stream_key.stream_key, "abcd-1234")

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_add_stream_key_with_expired_authorisation_is_graceful(
        self, mock_youtube_prop
    ):
        mock_youtube_prop.side_effect = RefreshError(
            "invalid_grant: Token has been expired or revoked."
        )

        season = factories.SeasonFactory.create(
            live_stream=True,
            live_stream_client_id="client-id",
            live_stream_client_secret="client-secret",
            live_stream_refresh_token="refresh-token",
        )
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:livestreamkey:add",
                season.competition_id,
                season.pk,
                data={"title": "Roaming Camera"},
            )
            self.assert_http_302_found()

        self.assertEqual(season.live_stream_keys.count(), 0)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_add_stream_key_without_credentials_is_refused(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        season = factories.SeasonFactory.create(live_stream=True)
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:livestreamkey:add",
                season.competition_id,
                season.pk,
                data={"title": "Roaming Camera"},
            )
            self.assert_http_302_found()

        mock_youtube.liveStreams.assert_not_called()
        self.assertEqual(season.live_stream_keys.count(), 0)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_add_stream_key_before_authorisation_is_refused(self, mock_youtube_prop):
        # Client details alone cannot reach YouTube: nobody has completed the
        # authorisation that grants the refresh token (#658).
        season = factories.SeasonFactory.create(
            live_stream=True,
            live_stream_client_id="client-id",
            live_stream_client_secret="client-secret",
        )
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:livestreamkey:add",
                season.competition_id,
                season.pk,
                data={"title": "Roaming Camera"},
            )
            self.assert_http_302_found()
        self.assertMessages(
            self.last_response,
            [Message(messages.ERROR, str(YOUTUBE_NOT_AUTHORISED_MESSAGE))],
        )
        mock_youtube_prop.assert_not_called()
        self.assertEqual(season.live_stream_keys.count(), 0)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_edit_stream_key_before_authorisation_saves_with_a_warning(
        self, mock_youtube_prop
    ):
        stream_key = factories.LiveStreamKeyFactory.create(
            title="Roaming Camera",
            season__live_stream=True,
            season__live_stream_client_id="client-id",
            season__live_stream_client_secret="client-secret",
        )
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:livestreamkey:edit",
                stream_key.season.competition_id,
                stream_key.season_id,
                stream_key.pk,
                data={"title": "Drone"},
            )
            self.assert_http_302_found()
        self.assertEqual(
            [
                (m.level, m.message)
                for m in get_messages(self.last_response.wsgi_request)
            ][0],
            (messages.WARNING, str(YOUTUBE_NOT_UPDATED_MESSAGE)),
        )
        mock_youtube_prop.assert_not_called()
        stream_key.refresh_from_db()
        self.assertEqual(stream_key.title, "Drone")

    @mock.patch(
        "tournamentcontrol.competition.signals.live_streams.delete_youtube_stream"
    )
    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_delete_stream_key_destroys_stream_before_removal(
        self, mock_youtube_prop, mock_task
    ):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        stream_key = factories.LiveStreamKeyFactory.create(
            season__live_stream=True,
            season__live_stream_client_id="client-id",
            season__live_stream_client_secret="client-secret",
            season__live_stream_refresh_token="refresh-token",
            external_identifier="stream456",
            stream_key="abcd-1234",
        )
        with self.login(self.superuser):
            with self.captureOnCommitCallbacks(execute=True):
                self.post(
                    "admin:fixja:competition:season:livestreamkey:delete",
                    stream_key.season.competition_id,
                    stream_key.season_id,
                    stream_key.pk,
                )
            self.assert_http_302_found()

        mock_youtube.liveStreams.return_value.delete.assert_called_once_with(
            id="stream456"
        )
        self.assertEqual(LiveStreamKey.objects.count(), 0)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_delete_stream_key_blocked_when_platform_delete_fails(
        self, mock_youtube_prop
    ):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube
        mock_youtube.liveStreams.return_value.delete.return_value.execute.side_effect = _http_error(
            500, "backend error"
        )

        stream_key = factories.LiveStreamKeyFactory.create(
            season__live_stream=True,
            season__live_stream_client_id="client-id",
            season__live_stream_client_secret="client-secret",
            season__live_stream_refresh_token="refresh-token",
            external_identifier="stream456",
            stream_key="abcd-1234",
        )
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:livestreamkey:delete",
                stream_key.season.competition_id,
                stream_key.season_id,
                stream_key.pk,
            )
            self.assert_http_302_found()

        # Destruction on the platform was not confirmed, the record stays.
        self.assertEqual(LiveStreamKey.objects.count(), 1)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_delete_stream_key_in_use_is_refused(self, mock_youtube_prop):
        mock_youtube = mock.MagicMock()
        mock_youtube_prop.return_value = mock_youtube

        stream_key = factories.LiveStreamKeyFactory.create(
            season__live_stream=True,
            season__live_stream_client_id="client-id",
            season__live_stream_client_secret="client-secret",
            season__live_stream_refresh_token="refresh-token",
            external_identifier="stream456",
            stream_key="abcd-1234",
        )
        factories.LiveStreamEventFactory.create(
            season=stream_key.season, stream_key=stream_key
        )
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:livestreamkey:delete",
                stream_key.season.competition_id,
                stream_key.season_id,
                stream_key.pk,
            )
            self.assert_http_302_found()

        # The record is protected while an event references it, so it must
        # still exist and the platform must never be touched.
        self.assertEqual(LiveStreamKey.objects.count(), 1)
        mock_youtube.liveStreams.assert_not_called()


class GroundLiveStreamAdminTests(MessagesTestMixin, TestCase):
    """A streamed ground's YouTube stream, made and kept by the ground editor."""

    AUTHORISED = {
        "season__live_stream": True,
        "season__live_stream_client_id": "client-id",
        "season__live_stream_client_secret": "client-secret",
        "season__live_stream_refresh_token": "refresh-token",
    }
    # Client details saved, but nobody has completed the authorisation.
    NOT_AUTHORISED = {**AUTHORISED, "season__live_stream_refresh_token": None}

    def setUp(self):
        super().setUp()
        self.superuser = UserFactory.create(is_staff=True, is_superuser=True)

    def data(self, **changes):
        return {
            "title": "Field 1",
            "short_title": "",
            "abbreviation": "",
            "timezone": "Australia/Brisbane",
            "latlng_0": "-27.470125",
            "latlng_1": "153.021072",
            "latlng_2": "0",
            "slug": "field-1",
            "slug_locked": "0",
            "live_stream": "1",
            **changes,
        }

    def add(self, venue):
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:venue:ground:add",
                venue.season.competition_id,
                venue.season_id,
                venue.pk,
                data=self.data(),
            )

    def edit(self, ground, **changes):
        venue = ground.venue
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:venue:ground:edit",
                venue.season.competition_id,
                venue.season_id,
                venue.pk,
                ground.pk,
                data=self.data(**changes),
            )

    def streamed_ground(self, **season):
        return factories.GroundFactory.create(
            title="Field 1",
            live_stream=True,
            external_identifier="stream123",
            stream_key="abcd-1234",
            **{f"venue__{key}": value for key, value in season.items()},
        )

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_add_streamed_ground_makes_its_stream(self, mock_youtube_prop):
        insert = mock_youtube_prop.return_value.liveStreams.return_value.insert
        insert.return_value.execute.return_value = {
            "id": "stream123",
            "cdn": {"ingestionInfo": {"streamName": "abcd-1234"}},
        }
        venue = factories.VenueFactory.create(**self.AUTHORISED)
        self.add(venue)
        self.assert_http_302_found(url=str(venue.urls["edit"]))
        ground = venue.grounds.get()
        self.assertEqual(
            (ground.external_identifier, ground.stream_key), ("stream123", "abcd-1234")
        )

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_add_streamed_ground_before_authorisation_is_refused(
        self, mock_youtube_prop
    ):
        venue = factories.VenueFactory.create(**self.NOT_AUTHORISED)
        self.add(venue)
        self.assert_http_302_found()
        self.assertMessages(
            self.last_response,
            [Message(messages.ERROR, str(YOUTUBE_NOT_AUTHORISED_MESSAGE))],
        )
        mock_youtube_prop.assert_not_called()
        self.assertEqual(venue.grounds.count(), 0)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_add_ground_that_is_not_streamed_needs_no_authorisation(
        self, mock_youtube_prop
    ):
        venue = factories.VenueFactory.create(**self.NOT_AUTHORISED)
        with self.login(self.superuser):
            self.post(
                "admin:fixja:competition:season:venue:ground:add",
                venue.season.competition_id,
                venue.season_id,
                venue.pk,
                data=self.data(live_stream="0"),
            )
        self.assert_http_302_found(url=str(venue.urls["edit"]))
        mock_youtube_prop.assert_not_called()
        self.assertEqual(venue.grounds.count(), 1)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_add_streamed_ground_with_expired_authorisation_is_graceful(
        self, mock_youtube_prop
    ):
        # Raised by the request itself, as in production, not by the property.
        insert = mock_youtube_prop.return_value.liveStreams.return_value.insert
        insert.return_value.execute.side_effect = RefreshError(
            "The credentials do not contain the necessary fields need to "
            "refresh the access token."
        )
        venue = factories.VenueFactory.create(**self.AUTHORISED)
        self.add(venue)
        self.assert_http_302_found()
        self.assertMessages(
            self.last_response,
            [Message(messages.ERROR, str(YOUTUBE_AUTH_EXPIRED_MESSAGE))],
        )
        self.assertEqual(venue.grounds.count(), 0)

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_edit_streamed_ground_with_expired_authorisation_is_graceful(
        self, mock_youtube_prop
    ):
        update = mock_youtube_prop.return_value.liveStreams.return_value.update
        update.return_value.execute.side_effect = RefreshError(
            "invalid_grant: Token has been expired or revoked."
        )
        ground = self.streamed_ground(**self.AUTHORISED)
        self.edit(ground, title="Main Field")
        self.assert_http_302_found()
        self.assertMessages(
            self.last_response,
            [Message(messages.ERROR, str(YOUTUBE_AUTH_EXPIRED_MESSAGE))],
        )
        ground.refresh_from_db()
        self.assertEqual(ground.title, "Field 1")

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_ground_taken_off_stream_logs_the_stream(self, mock_youtube_prop):
        ground = self.streamed_ground(**self.AUTHORISED)
        with self.assertLogs("tournamentcontrol.competition.admin", "INFO") as logs:
            self.edit(ground, live_stream="0")
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            ["YouTube stream 'stream123' deleted"],
        )
        ground.refresh_from_db()
        self.assertEqual(
            (ground.live_stream, ground.external_identifier), (False, None)
        )

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_ground_taken_off_stream_with_expired_authorisation_is_graceful(
        self, mock_youtube_prop
    ):
        delete = mock_youtube_prop.return_value.liveStreams.return_value.delete
        delete.return_value.execute.side_effect = RefreshError(
            "invalid_grant: Token has been expired or revoked."
        )
        ground = self.streamed_ground(**self.AUTHORISED)
        self.edit(ground, live_stream="0")
        self.assert_http_302_found()
        self.assertMessages(
            self.last_response,
            [Message(messages.ERROR, str(YOUTUBE_AUTH_EXPIRED_MESSAGE))],
        )
        ground.refresh_from_db()
        self.assertEqual(
            (ground.live_stream, ground.external_identifier), (True, "stream123")
        )

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_edit_streamed_ground_before_authorisation_saves_with_a_warning(
        self, mock_youtube_prop
    ):
        ground = self.streamed_ground(**self.NOT_AUTHORISED)
        self.edit(ground, title="Main Field")
        self.assert_http_302_found(url=str(ground.venue.urls["edit"]))
        self.assertEqual(
            [
                (m.level, m.message)
                for m in get_messages(self.last_response.wsgi_request)
            ][0],
            (messages.WARNING, str(YOUTUBE_NOT_UPDATED_MESSAGE)),
        )
        mock_youtube_prop.assert_not_called()
        ground.refresh_from_db()
        self.assertEqual(
            (ground.title, ground.external_identifier), ("Main Field", "stream123")
        )

    @mock.patch(
        "tournamentcontrol.competition.models.Season.youtube",
        new_callable=mock.PropertyMock,
    )
    def test_ground_taken_off_stream_before_authorisation_keeps_its_stream(
        self, mock_youtube_prop
    ):
        # The stream cannot be deleted on YouTube yet, so its identifier is
        # kept for when it can.
        ground = self.streamed_ground(**self.NOT_AUTHORISED)
        self.edit(ground, live_stream="0")
        self.assert_http_302_found(url=str(ground.venue.urls["edit"]))
        mock_youtube_prop.assert_not_called()
        ground.refresh_from_db()
        self.assertEqual(
            (ground.live_stream, ground.external_identifier), (False, "stream123")
        )
