"""
A season's YouTube authorisation can expire or be revoked, and Google's client
then raises ``RefreshError`` (#310). Whoever asked for something YouTube could
not do must learn that an administrator has to authorise the season again, and
the log must say which season it is.
"""

from unittest import mock

from django.db import connection
from django.utils import timezone
from freezegun import freeze_time
from google.auth.exceptions import RefreshError, TransportError
from test_plus import TestCase

from tournamentcontrol.competition import youtube_auth
from tournamentcontrol.competition.compops import events
from tournamentcontrol.competition.compops.status import refresh_season_status
from tournamentcontrol.competition.models import Season
from tournamentcontrol.competition.tasks import (
    delete_youtube_broadcast,
    delete_youtube_stream,
    refresh_all_live_stream_status,
    refresh_live_stream_status,
    set_live_stream_event_thumbnail,
    set_youtube_thumbnail,
    sync_live_stream,
    sync_live_stream_event,
)
from tournamentcontrol.competition.tests import factories
from tournamentcontrol.competition.tests.test_compops_tasks import listing
from tournamentcontrol.competition.tests.test_live_stream_transition import (
    YOUTUBE_SEASON,
)
from tournamentcontrol.competition.tests.test_thumbnails import small_png

YOUTUBE = "tournamentcontrol.competition.models.Season.youtube"
LOGGER = "tournamentcontrol.competition"
NEVER_AUTHORISED = {**YOUTUBE_SEASON, "live_stream_refresh_token": None}

EXPIRED = (
    "The YouTube authorisation for this season has expired or been revoked. "
    "An administrator must authorise it again from the YouTube button on the "
    "admin's seasons list."
)
NOT_AUTHORISED = (
    "YouTube access has not been authorised for this season. An administrator "
    "must authorise it from the YouTube button on the admin's seasons list."
)


def expired():
    return RefreshError("invalid_grant: Token has been expired or revoked.")


def season_factory(**kwargs):
    return factories.SeasonFactory.create(
        **{
            "title": "2026",
            "competition__title": "Harbour League",
            "timezone": "UTC",
            **YOUTUBE_SEASON,
            **kwargs,
        }
    )


class YouTubeAuthTests(TestCase):
    def test_only_a_lasting_refresh_error_needs_an_administrator(self):
        cases = {
            "expired": (expired(), True),
            "retryable": (RefreshError("internal_failure", retryable=True), False),
            "transport": (TransportError("unreachable"), False),
            "other": (ValueError("invalid_grant"), False),
        }
        for name, (exc, expected) in cases.items():
            with self.subTest(name):
                self.assertIs(youtube_auth.must_be_authorised(exc), expected)

    def test_message_and_code_follow_what_the_season_holds(self):
        cases = {
            "expired": (YOUTUBE_SEASON, EXPIRED, "youtube_authorisation_expired"),
            "never": (NEVER_AUTHORISED, NOT_AUTHORISED, "youtube_not_authorised"),
        }
        for name, (fields, message, code) in cases.items():
            with self.subTest(name):
                season = factories.SeasonFactory.build(**fields)
                self.assertEqual(
                    (
                        str(youtube_auth.authorisation_message(season)),
                        youtube_auth.authorisation_code(season),
                    ),
                    (message, code),
                )

    def test_season_is_described_with_its_schema_when_there_is_one(self):
        season = season_factory()
        described = f"Harbour League 2026 (season {season.pk}"
        self.assertEqual(youtube_auth.describe_season(season), f"{described})")
        with mock.patch.object(connection, "schema_name", "tenant_a", create=True):
            self.assertEqual(
                youtube_auth.describe_season(season), f"{described}, schema tenant_a)"
            )


class TransitionAPITests(TestCase):
    def transition(self, **season):
        self.season = season_factory(**season)
        match = factories.MatchFactory.create(
            stage__division__season=self.season,
            live_stream=True,
            external_identifier=f"yt-{self.season.pk}",
        )
        with self.login(factories.SuperUserFactory.create()):
            self.post(
                "v1:competition:livestream-transition",
                uuid=match.uuid,
                data={"status": "live"},
                extra={"format": "json"},
            )
        return self.last_response.json()

    def assertRefused(self, message, code, **season):
        with self.assertLogs(LOGGER, "WARNING") as logs:
            body = self.transition(**season)
        self.assert_http_409_conflict()
        self.assertEqual(body, {"success": False, "error": message, "code": code})
        ((level, line, trace),) = logged(logs)
        self.assertEqual((level, trace), ("WARNING", None))
        self.assertIn(f"Harbour League 2026 (season {self.season.pk})", line)

    @mock.patch("tournamentcontrol.competition.models.build")
    def test_expired_authorisation_is_a_conflict(self, build):
        # Raised by the request, as in production, not by the property.
        transition = build.return_value.liveBroadcasts.return_value.transition
        transition.return_value.execute.side_effect = expired()
        self.assertRefused(EXPIRED, "youtube_authorisation_expired")

    @mock.patch("tournamentcontrol.competition.models.build")
    def test_season_never_authorised_is_a_conflict(self, build):
        build.side_effect = expired()
        self.assertRefused(
            NOT_AUTHORISED, "youtube_not_authorised", live_stream_refresh_token=None
        )

    @mock.patch("tournamentcontrol.competition.models.build")
    def test_any_other_failure_is_still_a_server_error(self, build):
        cases = {
            "other": ValueError("boom"),
            "retryable": RefreshError("boom", retryable=True),
        }
        for name, exc in cases.items():
            with self.subTest(name):
                build.side_effect = exc
                body = self.transition()
                self.assert_http_500_internal_server_error()
                self.assertEqual(
                    body, {"success": False, "error": f"Unexpected error: {exc}"}
                )


def logged(logs):
    """The level, message and traceback of each record of an ``assertLogs``."""
    return [(r.levelname, r.getMessage(), r.exc_info) for r in logs.records]


@freeze_time("2026-10-08 10:50 +00:00")
class TaskFixture(TestCase):
    def setUp(self):
        super().setUp()
        events.reset_backend()

    def make(self, **season):
        self.season = season_factory(live_stream_thumbnail_image=small_png(), **season)
        when = timezone.now()
        self.match = factories.MatchFactory.create(
            stage__division__season=self.season,
            live_stream=True,
            external_identifier=f"yt-{self.season.pk}",
            datetime=when,
            date=when.date(),
            time=when.time(),
        )
        self.event = factories.LiveStreamEventFactory.create(
            season=self.season, start=when
        )

    def tasks(self):
        return {
            "sync_live_stream": lambda: sync_live_stream(self.match.pk),
            "sync_live_stream_event": lambda: sync_live_stream_event(self.event.pk),
            "set_youtube_thumbnail": lambda: set_youtube_thumbnail(self.match.pk),
            "set_live_stream_event_thumbnail": lambda: set_live_stream_event_thumbnail(
                self.event.pk
            ),
            "delete_youtube_broadcast": lambda: delete_youtube_broadcast(
                self.season.pk, "yt-9"
            ),
            "delete_youtube_stream": lambda: delete_youtube_stream(
                self.season.pk, "stream-9"
            ),
            "refresh_live_stream_status": lambda: refresh_live_stream_status(
                self.season.pk
            ),
        }


class ExpiredTaskTests(TaskFixture):
    def assertWarnsOnce(self, *expected):
        """Each task raises the very error, after one warning with ``expected``."""
        for name, run in self.tasks().items():
            with self.subTest(name):
                error = self.youtube.side_effect
                with self.assertLogs(LOGGER, "WARNING") as logs:
                    with self.assertRaises(RefreshError) as raised:
                        run()
                self.assertIs(raised.exception, error)
                ((level, line, trace),) = logged(logs)
                self.assertEqual((level, trace), ("WARNING", None))
                for text in (name, *expected):
                    self.assertIn(text, line)

    def setUp(self):
        super().setUp()
        self.make()
        patcher = mock.patch(YOUTUBE, new_callable=mock.PropertyMock)
        self.youtube = patcher.start()
        self.addCleanup(patcher.stop)
        self.youtube.side_effect = expired()

    def test_each_task_names_the_season_and_the_fix(self):
        self.assertWarnsOnce(
            f"Harbour League 2026 (season {self.season.pk})",
            "An administrator must authorise it again",
        )

    def test_the_line_names_the_schema_when_there_is_one(self):
        with mock.patch.object(connection, "schema_name", "tenant_a", create=True):
            self.assertWarnsOnce(f"(season {self.season.pk}, schema tenant_a)")

    def test_a_temporary_fault_asks_nobody_to_authorise(self):
        self.youtube.side_effect = RefreshError("internal_failure", retryable=True)
        self.assertWarnsOnce(
            f"Harbour League 2026 (season {self.season.pk})",
            "YouTube could not be reached",
        )


@mock.patch(YOUTUBE, new_callable=mock.PropertyMock, side_effect=expired())
class NeverAuthorisedTaskTests(TaskFixture):
    def setUp(self):
        super().setUp()
        self.make(live_stream_refresh_token=None)

    def test_thumbnail_tasks_are_skipped_with_a_warning(self, youtube):
        for name in ("set_youtube_thumbnail", "set_live_stream_event_thumbnail"):
            with self.subTest(name):
                with self.assertLogs(LOGGER, "WARNING") as logs:
                    self.assertEqual(self.tasks()[name](), None)
                ((level, line, trace),) = logged(logs)
                self.assertEqual((level, trace), ("WARNING", None))
                self.assertIn(name, line)
                self.assertIn(f"Harbour League 2026 (season {self.season.pk})", line)
                self.assertIn("has not been authorised", line)
        youtube.assert_not_called()

    def test_status_refresh_is_skipped_quietly(self, youtube):
        with self.assertNoLogs(LOGGER, "INFO"):
            self.assertEqual(refresh_live_stream_status(self.season.pk), 0)
            self.assertEqual(refresh_all_live_stream_status(), 0)
        youtube.assert_not_called()

    def test_status_refresh_uses_a_client_it_is_given(self, youtube):
        with self.captureOnCommitCallbacks(execute=True):
            changed = refresh_season_status(
                self.season, youtube=listing(**{f"yt-{self.season.pk}": "live"})
            )
        self.assertEqual(changed, 1)
        youtube.assert_not_called()


class RefreshAllTests(TaskFixture):
    def refresh_all(self, exc):
        """Refresh two seasons of which the first to be asked fails with ``exc``."""
        self.make(competition__title=f"First {exc!r}")
        self.make(competition__title=f"Second {exc!r}")
        first = []

        def youtube(season):
            if not first:
                first.append(season)
                raise exc
            return listing(**{f"yt-{season.pk}": "live"})

        with mock.patch.object(Season, "youtube", property(youtube)):
            with self.assertLogs(LOGGER, "WARNING") as logs:
                with self.captureOnCommitCallbacks(execute=True):
                    changed = refresh_all_live_stream_status()
        self.assertEqual(changed, 1)
        ((level, line, trace),) = logged(logs)
        self.assertEqual(level, "ERROR")
        self.assertIn(f"season {first[0].pk}", line)
        return line, trace, first[0]

    def test_expired_season_is_one_line_and_the_next_is_refreshed(self):
        line, trace, season = self.refresh_all(expired())
        self.assertEqual(trace, None)
        self.assertIn(youtube_auth.describe_season(season), line)
        self.assertIn("An administrator must authorise it again", line)

    def test_any_other_failure_keeps_its_traceback(self):
        for exc in (ValueError("boom"), RefreshError("boom", retryable=True)):
            with self.subTest(exc):
                Season.objects.update(live_stream=False)
                __, trace, __ = self.refresh_all(exc)
                self.assertIs(trace[1], exc)
