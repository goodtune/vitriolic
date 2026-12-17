import base64
import tempfile
from datetime import date, datetime, time
from pathlib import Path
from unittest.mock import ANY, patch
from zoneinfo import ZoneInfo

import requests
import responses
from celery import states
from celery.exceptions import TaskRevokedError
from celery.result import AsyncResult
from django.test import override_settings
from django.urls import resolve, reverse
from kombu.serialization import dumps, loads
from test_plus import TestCase

from touchtechnology.admin.shells import DEFAULT_SHELL, get_shell
from touchtechnology.admin.tests.shells import by_shell, per_shell
from touchtechnology.common.prince import PrinceError, prince
from touchtechnology.common.tests.factories import UserFactory
from tournamentcontrol.competition.admin import SCORECARD_PDF_WAIT
from tournamentcontrol.competition.tasks import (
    generate_pdf_grid,
    generate_pdf_scorecards,
)
from tournamentcontrol.competition.tests import factories

FAKE_PDF = b"%PDF-1.4 fake scorecards"
UTC = ZoneInfo("UTC")

#: What the "PDF was not generated" page says, when trying again may help.
PDF_FAILED = (
    "The PDF service didn&#x27;t respond, so your PDF could not be generated. "
    "Please try again."
)
#: What it says when ``PRINCE_BINARY`` cannot be run, and trying again won't.
PDF_UNAVAILABLE = (
    "PDF dependencies are unavailable, so your PDF could not be generated. "
    "Trying again will not help; ask an administrator to check the PDF setup."
)


def without_binary(test):
    """
    For the rest of ``test``, make PDFs with no server and a ``PRINCE_BINARY``
    that names a path with nothing there. Return the path.
    """
    binary = Path(test.enterContext(tempfile.TemporaryDirectory()), "prince")
    test.enterContext(test.settings(PRINCE_SERVER=None, PRINCE_BINARY=str(binary)))
    return binary


class PdfFailedAssertions:
    def assertPdfFailed(self, start_again, message=PDF_FAILED):
        """
        The PDF was not generated: the page says so plainly, with ``message``,
        and offers a way to start again, rather than raising a server error.
        """
        self.assert_http_200_ok()
        self.assertResponseContains(
            by_shell(
                workbook=(
                    '<p class="wb-message wb-message-error">'
                    '<svg class="wb-icon" aria-hidden="true" focusable="false">'
                    '<use href="/static/touchtechnology/admin/workbook/icons.svg#circle-alert">'
                    f"</use></svg><span>{message}</span></p>"
                ),
                explorer=(
                    '<div class="message message-error">'
                    '<svg class="icon" aria-hidden="true" focusable="false"><use href="/static/touchtechnology/admin/explorer/img/icons.svg#alert"></use></svg>'
                    f"<p>{message}</p>"
                    '<button type="button" class="message-close">'
                    '<svg class="icon" aria-hidden="true" focusable="false"><use href="/static/touchtechnology/admin/explorer/img/icons.svg#x"></use></svg>'
                    '<span class="visually-hidden">Dismiss</span></button></div>'
                ),
            )
        )
        self.assertResponseContains(
            by_shell(
                workbook=(
                    f'<a class="wb-button wb-button-primary" href="{start_again}">'
                    '<svg class="wb-icon" aria-hidden="true" focusable="false">'
                    '<use href="/static/touchtechnology/admin/workbook/icons.svg#refresh-cw">'
                    "</use></svg>Start again</a>"
                ),
                explorer=(
                    f'<a class="button primary" href="{start_again}">'
                    '<svg class="icon" aria-hidden="true" focusable="false"><use href="/static/touchtechnology/admin/explorer/img/icons.svg#refresh"></use></svg>'
                    "<span>Try again</span></a>"
                ),
            )
        )


class ScorecardTestCase(TestCase):
    """
    Exercise the real keyword argument plumbing from the admin views, through
    the celery task (executed eagerly, and serialized, in the test settings)
    and into the ``prince`` PDF renderer. Refs #42.
    """

    def setUp(self):
        super().setUp()
        self.superuser = UserFactory.create(is_staff=True, is_superuser=True)
        self.stage = factories.StageFactory.create()
        self.season = self.stage.division.season
        self.competition = self.season.competition
        self.matches = [
            factories.MatchFactory.create(
                stage=self.stage, datetime=datetime(2017, 2, 13, 10, 0, tzinfo=UTC)
            ),
            factories.MatchFactory.create(
                stage=self.stage, datetime=datetime(2017, 2, 13, 11, 0, tzinfo=UTC)
            ),
            factories.MatchFactory.create(
                stage=self.stage, datetime=datetime(2017, 2, 14, 10, 0, tzinfo=UTC)
            ),
        ]
        self.patcher = patch(
            "tournamentcontrol.competition.utils.prince", return_value=FAKE_PDF
        )
        self.prince = self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def start_patch(self, patcher):
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def assertRenderedPdf(self, **kwargs):
        """
        The HTML rendered from the scorecard template was handed to prince
        with exactly the given keyword arguments.
        """
        self.prince.assert_called_once()
        self.assertIn("<html", self.prince.call_args.args[0])
        self.assertEqual(self.prince.call_args.kwargs, kwargs)

    def assertRedirectsToAsyncResult(
        self, url_name="admin:fixja:competition:season:scorecards-async"
    ):
        """
        The response redirects to the page that polls for this season's
        result. The task id is generated, so it is read back from the URL.
        """
        result_id = resolve(self.last_response.url).kwargs["result_id"]
        self.assert_http_302_found(
            url=reverse(
                url_name,
                kwargs={
                    "competition_id": self.competition.pk,
                    "season_id": self.season.pk,
                    "result_id": result_id,
                },
            )
        )

    def capture_context(self):
        """
        Replace the template lookup so the context handed to the scorecard
        template can be inspected by the test.
        """
        patcher = patch("tournamentcontrol.competition.utils.select_template")
        select_template = patcher.start()
        self.addCleanup(patcher.stop)
        select_template.return_value.render.return_value = "<html>captured</html>"
        return select_template.return_value.render


class DateScorecardTests(ScorecardTestCase):
    def test_pdf(self):
        render = self.capture_context()
        with self.login(self.superuser):
            self.get(
                "admin:fixja:scorecards",
                self.competition.pk,
                self.season.pk,
                "20170213",
                "pdf",
            )
        self.assertRedirectsToAsyncResult()
        self.assertRenderedPdf()
        context = render.call_args.args[0]
        self.assertCountEqual(context["matches"], self.matches[:2])
        self.assertEqual(context["competition"], self.competition)
        self.assertEqual(context["season"], self.season)
        self.assertEqual(context["date"], date(2017, 2, 13))
        self.assertIsNone(context["time"])
        self.assertIsNone(context.get("stage"))

    def test_pdf_with_time(self):
        render = self.capture_context()
        with self.login(self.superuser):
            self.get(
                "admin:fixja:scorecards",
                self.competition.pk,
                self.season.pk,
                "1100",
                "20170213",
                "pdf",
            )
        self.assertRedirectsToAsyncResult()
        self.assertRenderedPdf()
        context = render.call_args.args[0]
        self.assertCountEqual(context["matches"], self.matches[1:2])
        self.assertEqual(context["date"], date(2017, 2, 13))
        self.assertEqual(context["time"], time(11, 0))

    def test_html(self):
        with self.login(self.superuser):
            self.get(
                "admin:fixja:scorecards",
                self.competition.pk,
                self.season.pk,
                "20170213",
                "html",
            )
        self.assert_http_200_ok()
        self.assertIn("<html", self.last_response.content.decode("utf8"))
        self.prince.assert_not_called()

    def test_login_required(self):
        self.assertLoginRequired(
            "admin:fixja:scorecards",
            self.competition.pk,
            self.season.pk,
            "20170213",
            "pdf",
        )
        self.prince.assert_not_called()


class StageScorecardTests(ScorecardTestCase):
    url = "admin:fixja:competition:season:division:stage:scorecards"

    def test_pdf_clears_matches_needing_printing(self):
        render = self.capture_context()
        self.stage.matches_needing_printing.set(self.matches[:2])
        with self.login(self.superuser):
            self.get(
                self.url,
                self.competition.pk,
                self.season.pk,
                self.stage.division.pk,
                self.stage.pk,
                "pdf",
            )
        self.assertRedirectsToAsyncResult()
        self.assertRenderedPdf()
        context = render.call_args.args[0]
        self.assertCountEqual(context["matches"], self.matches[:2])
        self.assertEqual(context["competition"], self.competition)
        self.assertEqual(context["season"], self.season)
        self.assertEqual(context["stage"], self.stage)
        self.assertEqual(self.stage.matches_needing_printing.count(), 0)

    def test_html(self):
        with self.login(self.superuser):
            self.get(
                self.url,
                self.competition.pk,
                self.season.pk,
                self.stage.division.pk,
                self.stage.pk,
                "html",
            )
        self.assert_http_200_ok()
        self.assertIn("<html", self.last_response.content.decode("utf8"))
        self.prince.assert_not_called()

    def test_login_required(self):
        self.assertLoginRequired(
            self.url,
            self.competition.pk,
            self.season.pk,
            self.stage.division.pk,
            self.stage.pk,
            "pdf",
        )
        self.prince.assert_not_called()


class AsyncResultViewTests(PdfFailedAssertions, ScorecardTestCase):
    """
    The polling views read the task state straight from the result backend.
    They must never build an ``AsyncResult``: when one is ready, or garbage
    collected, it unsubscribes from the Redis result channel, and if that
    needs a reconnect redis-py deadlocks on its own pub/sub lock, hanging the
    request until gunicorn kills the worker.
    """

    url = "admin:fixja:competition:season:scorecards-async"

    def setUp(self):
        super().setUp()
        backend = generate_pdf_scorecards.backend
        self.get_task_meta = self.start_patch(patch.object(backend, "get_task_meta"))
        self.remove_pending_result = self.start_patch(
            patch.object(backend, "remove_pending_result")
        )
        self.async_result_init = self.start_patch(
            patch.object(AsyncResult, "__init__", autospec=True, return_value=None)
        )

    def poll(self, status, result=None):
        self.get_task_meta.return_value = {"status": status, "result": result}
        with self.login(self.superuser):
            self.get(self.url, self.competition.pk, self.season.pk, "abc-123")

    def assertNoAsyncResult(self):
        self.get_task_meta.assert_called_once_with("abc-123")
        self.async_result_init.assert_not_called()
        self.remove_pending_result.assert_not_called()

    def assertWaiting(self):
        self.assert_http_200_ok()
        self.assertResponseHeaders({"Refresh": str(SCORECARD_PDF_WAIT)})
        self.assertResponseContains(
            by_shell(
                workbook='<p class="wb-pane-loading">'
                "Your scorecards will finish generating shortly.</p>",
                explorer="<p>Your scorecards will finish generating shortly.</p>",
            )
        )
        self.assertNoAsyncResult()

    def test_ready(self):
        self.poll(states.SUCCESS, base64.b64encode(FAKE_PDF).decode("utf8"))
        self.assert_http_200_ok()
        self.assertResponseHeaders({"Content-Type": "application/pdf"})
        self.assertEqual(self.last_response.content, FAKE_PDF)
        self.assertNoAsyncResult()

    def test_pending(self):
        self.poll(states.PENDING)
        self.assertWaiting()

    def test_started(self):
        self.poll(states.STARTED)
        self.assertWaiting()

    def test_retry(self):
        """
        A task waiting to retry a failed render is still in progress.
        """
        self.poll(states.RETRY, requests.Timeout("timed out"))
        self.assertWaiting()

    def test_failed(self):
        """
        A render that failed for good shows a plain message and a way to start
        again, rather than re-raising the background error as a server error.
        """
        self.poll(states.FAILURE, requests.HTTPError("504 Server Error"))
        self.assertPdfFailed(self.start_again())
        self.assertResponseHeaders({"Refresh": None})
        self.assertNoAsyncResult()

    def test_failed_unavailable(self):
        """
        A render that failed because the PDF binary cannot be run says that
        trying again will not help. The task failed with the error ``prince``
        raised, as the result backend gives it back.
        """
        without_binary(self)
        with self.assertRaises(PrinceError) as raised:
            prince("<html></html>")
        backend = generate_pdf_scorecards.backend
        stored = backend.prepare_exception(raised.exception)
        self.poll(states.FAILURE, backend.exception_to_python(stored))
        self.assertPdfFailed(self.start_again(), PDF_UNAVAILABLE)
        self.assertNoAsyncResult()

    def test_revoked(self):
        with self.assertRaises(TaskRevokedError):
            self.poll(states.REVOKED, TaskRevokedError("revoked"))
        self.assertNoAsyncResult()

    def test_login_required(self):
        self.assertLoginRequired(self.url, self.competition.pk, self.season.pk, "abc")
        self.get_task_meta.assert_not_called()

    def start_again(self):
        return reverse("admin:fixja:scorecard-report")


class GridAsyncResultViewTests(AsyncResultViewTests):
    url = "admin:fixja:competition:season:grid-async"

    def start_again(self):
        return self.season.urls["edit"]


@override_settings(
    CELERY_TASK_ALWAYS_EAGER=False, TOURNAMENTCONTROL_ASYNC_PDF_GRID=True
)
class QueuePdfTaskTests(ScorecardTestCase):
    """
    Queueing a PDF task from a request must not subscribe the web process to
    the task's Redis result channel (``RedisBackend.on_task_call``), so that
    nothing in the web process ever needs to unsubscribe from it again.

    Running eagerly skips publishing altogether, so eager mode is turned off
    and the publish itself is replaced.
    """

    def setUp(self):
        super().setUp()
        app = generate_pdf_scorecards.app
        self.send_task_message = self.start_patch(
            patch.object(app.amqp, "send_task_message")
        )
        self.on_task_call = self.start_patch(patch.object(app.backend, "on_task_call"))

    def assertQueuedWithoutSubscribing(self, task):
        self.send_task_message.assert_called_once()
        self.assertEqual(self.send_task_message.call_args.args[1], task.name)
        self.on_task_call.assert_not_called()

    def test_scorecards(self):
        with self.login(self.superuser):
            self.get(
                "admin:fixja:scorecards",
                self.competition.pk,
                self.season.pk,
                "20170213",
                "pdf",
            )
        self.assertRedirectsToAsyncResult()
        self.assertQueuedWithoutSubscribing(generate_pdf_scorecards)

    def test_scorecard_report_wizard(self):
        with self.login(self.superuser):
            self.get("admin:fixja:scorecard-report")
            self.assert_http_200_ok()
            self.post(
                "admin:fixja:scorecard-report",
                data={
                    "scorecard_wizard-current_step": "0",
                    "0-season": self.season.pk,
                },
            )
            self.assert_http_200_ok()
            self.post(
                "admin:fixja:scorecard-report",
                data={
                    "scorecard_wizard-current_step": "1",
                    "1-template": "scorecards.html",
                    "1-format": "pdf",
                },
            )
        self.assertRedirectsToAsyncResult()
        self.assertQueuedWithoutSubscribing(generate_pdf_scorecards)

    def test_season_grid(self):
        with self.login(self.superuser):
            self.get(
                "admin:fixja:competition:season:match-grid",
                self.competition.pk,
                self.season.pk,
                "pdf",
            )
        self.assertRedirectsToAsyncResult("admin:fixja:competition:season:grid-async")
        self.assertQueuedWithoutSubscribing(generate_pdf_grid)


#: The value types JSON itself can carry. Anything else would need the
#: serializer's own type markers, or pickle, to reach the worker.
JSON_TYPES = (str, int, float, bool, type(None), list, dict)


@override_settings(
    CELERY_TASK_ALWAYS_EAGER=False, TOURNAMENTCONTROL_ASYNC_PDF_GRID=True
)
class PublishedTaskArgumentsTests(ScorecardTestCase):
    """
    Every PDF task an admin view queues is published with arguments that are
    plain JSON types: model instances travel as primary keys, and dates and
    times as ISO strings. The message is serialized for real and caught only
    after that, as the producer is about to hand it to the broker, then read
    back the way a worker would.
    """

    def setUp(self):
        super().setUp()
        self.publish = self.start_patch(
            patch("kombu.messaging.Producer._publish", autospec=True)
        )
        self.start_patch(
            patch.object(generate_pdf_scorecards.app.backend, "on_task_call")
        )

    def assertJsonTypes(self, value, path="arguments"):
        self.assertIsInstance(value, JSON_TYPES, path)
        if isinstance(value, list):
            for index, item in enumerate(value):
                self.assertJsonTypes(item, f"{path}[{index}]")
        elif isinstance(value, dict):
            for key, item in value.items():
                self.assertIsInstance(key, str, path)
                self.assertJsonTypes(item, f"{path}[{key!r}]")

    def published(self, task):
        """
        The one message published: it is JSON, for ``task``, and its arguments
        survive another JSON round trip unchanged. Return them.
        """
        self.publish.assert_called_once()
        _, body, _, content_type, content_encoding, headers = (
            self.publish.call_args.args[:6]
        )
        self.assertEqual(content_type, "application/json")
        self.assertEqual(headers["task"], task.name)
        args, kwargs, _ = loads(body, content_type, content_encoding)
        self.assertJsonTypes([args, kwargs])
        content_type, content_encoding, data = dumps([args, kwargs], "json")
        again = loads(data, content_type, content_encoding)
        self.assertEqual(again, [args, kwargs])
        return args, kwargs

    def test_scorecards_by_date(self):
        with self.login(self.superuser):
            self.get(
                "admin:fixja:scorecards",
                self.competition.pk,
                self.season.pk,
                "20170213",
                "pdf",
            )
        self.assertRedirectsToAsyncResult()
        args, kwargs = self.published(generate_pdf_scorecards)
        self.assertEqual(args, [])
        self.assertCountEqual(kwargs["match_pks"], [m.pk for m in self.matches[:2]])
        self.assertEqual(kwargs["extra_context"], {"date": "2017-02-13", "time": None})
        self.assertEqual(kwargs["season_pk"], self.season.pk)

    def test_scorecards_by_date_and_time(self):
        with self.login(self.superuser):
            self.get(
                "admin:fixja:scorecards",
                self.competition.pk,
                self.season.pk,
                "1100",
                "20170213",
                "pdf",
            )
        self.assertRedirectsToAsyncResult()
        _, kwargs = self.published(generate_pdf_scorecards)
        self.assertEqual(
            kwargs["extra_context"], {"date": "2017-02-13", "time": "11:00:00"}
        )

    def test_stage_scorecards(self):
        with self.login(self.superuser):
            self.get(
                "admin:fixja:competition:season:division:stage:scorecards",
                self.competition.pk,
                self.season.pk,
                self.stage.division.pk,
                self.stage.pk,
                "pdf",
            )
        self.assertRedirectsToAsyncResult()
        _, kwargs = self.published(generate_pdf_scorecards)
        self.assertEqual(kwargs["stage_pk"], self.stage.pk)
        self.assertEqual(kwargs["extra_context"], {"date": None, "time": None})

    def test_scorecard_report_wizard(self):
        with self.login(self.superuser):
            self.get("admin:fixja:scorecard-report")
            self.post(
                "admin:fixja:scorecard-report",
                data={
                    "scorecard_wizard-current_step": "0",
                    "0-season": self.season.pk,
                },
            )
            self.post(
                "admin:fixja:scorecard-report",
                data={
                    "scorecard_wizard-current_step": "1",
                    "1-template": "scorecards.html",
                    "1-format": "pdf",
                },
            )
        self.assertRedirectsToAsyncResult()
        _, kwargs = self.published(generate_pdf_scorecards)
        self.assertEqual(kwargs["season_pk"], self.season.pk)

    def test_season_grid(self):
        with self.login(self.superuser):
            self.get(
                "admin:fixja:competition:season:match-grid",
                self.competition.pk,
                self.season.pk,
                "pdf",
            )
        self.assertRedirectsToAsyncResult("admin:fixja:competition:season:grid-async")
        args, kwargs = self.published(generate_pdf_grid)
        self.assertEqual(args[0], self.season.pk)
        self.assertNotIn("season", args[1])
        self.assertNotIn("competition", args[1])
        self.assertEqual(len(args), 2)  # no date: the whole season
        self.assertTrue(kwargs["templates"])

    def test_day_grid(self):
        with self.login(self.superuser):
            self.get(
                "admin:fixja:match-grid",
                self.competition.pk,
                self.season.pk,
                "20170213",
                "pdf",
            )
        self.assertRedirectsToAsyncResult("admin:fixja:competition:season:grid-async")
        args, kwargs = self.published(generate_pdf_grid)
        self.assertEqual(args[0], self.season.pk)
        self.assertEqual(args[2], "2017-02-13")
        self.assertTrue(kwargs["templates"])


class GeneratePdfGridTaskTests(ScorecardTestCase):
    """
    The grid task loads the season itself and gives the grid template the same
    context as the grid made within the request.
    """

    templates = tuple(
        get_shell(DEFAULT_SHELL).names("tournamentcontrol/competition/admin/grid.html")
    )

    def test_one_day(self):
        render = self.capture_context()
        result = generate_pdf_grid.delay(
            self.season.pk, {}, "2017-02-13", templates=self.templates
        )
        self.assertEqual(base64.b64decode(result.get()), FAKE_PDF)
        self.assertRenderedPdf()
        context = render.call_args.args[0]
        self.assertEqual(context["season"], self.season)
        self.assertEqual(context["competition"], self.competition)
        self.assertEqual(context["date"], date(2017, 2, 13))
        self.assertEqual(list(context["matrices"]), [date(2017, 2, 13)])

    def test_whole_season(self):
        render = self.capture_context()
        result = generate_pdf_grid.delay(self.season.pk, templates=self.templates)
        self.assertEqual(base64.b64decode(result.get()), FAKE_PDF)
        context = render.call_args.args[0]
        self.assertEqual(context["season"], self.season)
        self.assertEqual(context["competition"], self.competition)
        self.assertNotIn("date", context)
        self.assertEqual(
            list(context["matrices"]), [date(2017, 2, 13), date(2017, 2, 14)]
        )

    def test_season_instance_still_accepted(self):
        """
        A message queued with a ``Season`` instance, by a web process still
        running the previous release, renders, with a warning.
        """
        render = self.capture_context()
        with self.assertLogs("tournamentcontrol.competition.tasks", "WARNING") as logs:
            result = generate_pdf_grid.apply(
                args=(self.season, {}, date(2017, 2, 13)),
                kwargs={"templates": self.templates},
            )
        self.assertEqual(base64.b64decode(result.get()), FAKE_PDF)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("Season instance", logs.records[0].getMessage())
        context = render.call_args.args[0]
        self.assertEqual(context["season"], self.season)
        self.assertEqual(context["date"], date(2017, 2, 13))

    def test_same_context_with_async_setting_on_and_off(self):
        """
        The one-day and whole-season grids hand the template the same season,
        competition and date whether made in the request or by the task.
        """
        for name, args, expected_date in (
            ("admin:fixja:match-grid", ("20170213",), date(2017, 2, 13)),
            ("admin:fixja:competition:season:match-grid", (), None),
        ):
            for async_grid in (False, True):
                with (
                    self.subTest(name, async_grid=async_grid),
                    self.settings(TOURNAMENTCONTROL_ASYNC_PDF_GRID=async_grid),
                ):
                    render = self.capture_context()
                    with self.login(self.superuser):
                        self.get(
                            name, self.competition.pk, self.season.pk, *args, "pdf"
                        )
                    context = render.call_args.args[0]
                    self.assertEqual(context["season"], self.season)
                    self.assertEqual(context["competition"], self.competition)
                    self.assertEqual(context.get("date"), expected_date)


class GeneratePdfScorecardsTaskTests(ScorecardTestCase):
    """
    Call the task with exactly the keyword arguments the admin view builds
    (including the tenant specific ones) so a signature change is caught.
    """

    templates = tuple(
        get_shell(DEFAULT_SHELL).names(
            "tournamentcontrol/competition/admin/scorecards.html"
        )
    )

    def test_stage_keyword_arguments(self):
        render = self.capture_context()
        self.stage.matches_needing_printing.set(self.matches)
        result = generate_pdf_scorecards.delay(
            match_pks=[m.pk for m in self.matches],
            templates=self.templates,
            extra_context={"date": date(2017, 2, 13), "time": None},
            season_pk=self.season.pk,
            stage_pk=self.stage.pk,
            _schema_name="tenant",
            base_url="http://tenant.example.com/",
        )
        self.assertEqual(base64.b64decode(result.get()), FAKE_PDF)
        self.assertRenderedPdf(
            _schema_name="tenant", base_url="http://tenant.example.com/"
        )
        context = render.call_args.args[0]
        self.assertCountEqual(context["matches"], self.matches)
        self.assertEqual(context["competition"], self.competition)
        self.assertEqual(context["season"], self.season)
        self.assertEqual(context["stage"], self.stage)
        self.assertEqual(context["date"], date(2017, 2, 13))
        self.assertIsNone(context["time"])
        self.assertEqual(self.stage.matches_needing_printing.count(), 0)

    def test_date_and_time_as_strings_or_objects(self):
        """
        The admin sends the date and time as ISO strings; a web process still
        on the previous release sends ``date`` and ``time`` objects. Either
        way the template gets a ``date`` and a ``time``.
        """
        for date_value, time_value in (
            ("2017-02-13", "11:00:00"),
            (date(2017, 2, 13), time(11, 0)),
        ):
            with self.subTest(date=date_value, time=time_value):
                render = self.capture_context()
                generate_pdf_scorecards.apply(
                    kwargs={
                        "match_pks": [m.pk for m in self.matches],
                        "templates": self.templates,
                        "extra_context": {"date": date_value, "time": time_value},
                        "season_pk": self.season.pk,
                    }
                ).get()
                context = render.call_args.args[0]
                self.assertEqual(type(context["date"]), date)
                self.assertEqual(context["date"], date(2017, 2, 13))
                self.assertEqual(type(context["time"]), time)
                self.assertEqual(context["time"], time(11, 0))

    def test_season_keyword_arguments(self):
        render = self.capture_context()
        result = generate_pdf_scorecards.delay(
            match_pks=[m.pk for m in self.matches],
            templates=self.templates,
            extra_context={},
            season_pk=self.season.pk,
        )
        self.assertEqual(base64.b64decode(result.get()), FAKE_PDF)
        self.assertRenderedPdf()
        context = render.call_args.args[0]
        self.assertEqual(context["competition"], self.competition)
        self.assertEqual(context["season"], self.season)
        self.assertNotIn("stage", context)

    def test_positional_arguments(self):
        result = generate_pdf_scorecards.delay(
            [m.pk for m in self.matches], self.templates, {}
        )
        self.assertEqual(base64.b64decode(result.get()), FAKE_PDF)
        self.assertRenderedPdf()

    def test_stores_result(self):
        """
        The task is queued with ``ignore_result=True``, so it stores its own
        result for the admin to poll. ``apply_async`` runs eagerly here but
        carries the same options as a queued message.
        """
        with patch.object(generate_pdf_scorecards.backend, "store_result") as store:
            generate_pdf_scorecards.apply_async(
                ([m.pk for m in self.matches], self.templates, {}),
                task_id="abc-123",
            )
        store.assert_called_once_with(
            "abc-123",
            base64.b64encode(FAKE_PDF).decode("utf8"),
            states.SUCCESS,
            request=ANY,
        )

    @override_settings(CELERY_TASK_EAGER_PROPAGATES=False)
    def test_stores_failure(self):
        """
        A worker does not propagate the exception, it stores it as the result
        so the admin can raise it.
        """
        self.prince.side_effect = ValueError("prince failed")
        with patch.object(generate_pdf_scorecards.backend, "store_result") as store:
            result = generate_pdf_scorecards.apply_async(
                ([m.pk for m in self.matches], self.templates, {}),
                task_id="abc-123",
            )
        self.assertEqual(result.state, states.FAILURE)
        store.assert_called_once()
        task_id, exc, state = store.call_args.args
        self.assertEqual(task_id, "abc-123")
        self.assertEqual(str(exc), "prince failed")
        self.assertEqual(state, states.FAILURE)


PDF_SERVICE = "https://pdf.example.com/"


@override_settings(PRINCE_SERVER="pdf.example.com", CELERY_TASK_EAGER_PROPAGATES=False)
class PdfServiceRetryTests(TestCase):
    """
    The PDF tasks retry a render that the remote PDF service failed with a
    timeout, a connection error or a 5xx, but not a 4xx, nor one that failed
    because the PDF binary cannot be run.

    Eager tasks retry inline, without waiting for the countdown, but only when
    eager errors are not propagated; otherwise ``Retry`` itself is raised. So
    these tests turn propagation off and inspect the final result instead.
    """

    templates = tuple(
        get_shell(DEFAULT_SHELL).names(
            "tournamentcontrol/competition/admin/scorecards.html"
        )
    )

    def setUp(self):
        super().setUp()
        self.stage = factories.StageFactory.create()
        self.season = self.stage.division.season
        self.match = factories.MatchFactory.create(
            stage=self.stage, datetime=datetime(2017, 2, 13, 10, 0, tzinfo=UTC)
        )
        self.pdf_service = responses.RequestsMock()
        self.pdf_service.start()
        self.addCleanup(self.pdf_service.reset)
        self.addCleanup(self.pdf_service.stop)

    def reply(self, *replies):
        """
        Queue the PDF service's answers to successive renders: an exception to
        raise, or a status code (a 200 carries the PDF). The last one repeats.
        """
        for reply in replies:
            if isinstance(reply, Exception):
                self.pdf_service.post(PDF_SERVICE, body=reply)
            else:
                body = FAKE_PDF if reply == 200 else b""
                self.pdf_service.post(PDF_SERVICE, status=reply, body=body)

    def generate_scorecards(self):
        return generate_pdf_scorecards.delay(
            match_pks=[self.match.pk],
            templates=self.templates,
            extra_context={},
            season_pk=self.season.pk,
        )

    def assertBinaryMissingNotRetried(self, render):
        """
        A PDF binary that cannot be run will not run on a retry either, so the
        render fails at once: the binary is tried, and its failure logged,
        once.
        """
        binary = without_binary(self)
        with self.assertLogs("touchtechnology.common.prince", "ERROR") as logs:
            result = render()
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [f"PDF binary {binary} cannot be run: No such file or directory"],
        )
        self.assertEqual(result.state, "FAILURE")
        self.assertIsInstance(result.result, PrinceError)
        self.assertIsInstance(result.result.__cause__, FileNotFoundError)

    def test_timeout_then_success(self):
        self.reply(requests.Timeout("timed out"), 200)
        result = self.generate_scorecards()
        self.assertEqual(base64.b64decode(result.get()), FAKE_PDF)
        self.assertEqual(len(self.pdf_service.calls), 2)

    def test_connection_error_then_success(self):
        self.reply(requests.ConnectionError("connection refused"), 200)
        result = self.generate_scorecards()
        self.assertEqual(base64.b64decode(result.get()), FAKE_PDF)
        self.assertEqual(len(self.pdf_service.calls), 2)

    def test_server_error_then_success(self):
        self.reply(504, 200)
        result = self.generate_scorecards()
        self.assertEqual(base64.b64decode(result.get()), FAKE_PDF)
        self.assertEqual(len(self.pdf_service.calls), 2)

    def test_server_error_gives_up_after_two_retries(self):
        self.reply(504)
        result = self.generate_scorecards()
        self.assertEqual(result.state, "FAILURE")
        self.assertIsInstance(result.result, PrinceError)
        self.assertEqual(result.result.__cause__.response.status_code, 504)
        self.assertEqual(len(self.pdf_service.calls), 3)

    def test_timeout_gives_up_after_two_retries(self):
        """
        A PDF service that never answers fails the render after the retries,
        each one logged, and the stage's matches stay waiting to be printed.
        """
        self.stage.matches_needing_printing.set([self.match])
        self.reply(requests.ReadTimeout("read timed out"))
        with self.assertLogs("tournamentcontrol.competition.tasks", "WARNING") as logs:
            result = generate_pdf_scorecards.delay(
                match_pks=[self.match.pk],
                templates=self.templates,
                extra_context={},
                stage_pk=self.stage.pk,
            )
        self.assertEqual(result.state, "FAILURE")
        self.assertIsInstance(result.result, PrinceError)
        self.assertIsInstance(result.result.__cause__, requests.ReadTimeout)
        self.assertEqual(len(self.pdf_service.calls), 3)
        failed = "Remote PDF generation via pdf.example.com failed: read timed out"
        self.assertEqual(
            logs.output,
            [
                "WARNING:tournamentcontrol.competition.tasks:"
                f"PDF service failed ({failed}), retrying in 3s.",
                "WARNING:tournamentcontrol.competition.tasks:"
                f"PDF service failed ({failed}), retrying in 6s.",
                "WARNING:tournamentcontrol.competition.tasks:"
                f"PDF service failed ({failed}), giving up after 2 retries.",
            ],
        )
        self.assertCountEqual(self.stage.matches_needing_printing.all(), [self.match])

    def test_client_error_not_retried(self):
        self.reply(400)
        result = self.generate_scorecards()
        self.assertEqual(result.state, "FAILURE")
        self.assertIsInstance(result.result, PrinceError)
        self.assertEqual(result.result.__cause__.response.status_code, 400)
        self.assertEqual(len(self.pdf_service.calls), 1)

    def test_binary_missing_not_retried(self):
        self.assertBinaryMissingNotRetried(self.generate_scorecards)

    def test_grid_server_error_then_success(self):
        self.reply(503, 200)
        result = generate_pdf_grid.delay(self.season.pk, {})
        self.assertEqual(base64.b64decode(result.get()), FAKE_PDF)
        self.assertEqual(len(self.pdf_service.calls), 2)

    def test_grid_client_error_not_retried(self):
        self.reply(404)
        result = generate_pdf_grid.delay(self.season.pk, {})
        self.assertEqual(result.state, "FAILURE")
        self.assertIsInstance(result.result, PrinceError)
        self.assertEqual(result.result.__cause__.response.status_code, 404)
        self.assertEqual(len(self.pdf_service.calls), 1)

    def test_grid_binary_missing_not_retried(self):
        self.assertBinaryMissingNotRetried(
            lambda: generate_pdf_grid.delay(self.season.pk, {})
        )


class PdfFailedViewTests(PdfFailedAssertions):
    """
    The admin views that make their PDF within the request. When the PDF
    fails, each shows the "PDF was not generated" page with ``message``,
    rather than raise a server error. A subclass makes the PDF fail, and
    ``get_pdf`` asks for it as the superuser.
    """

    user_factory = factories.SuperUserFactory
    message = PDF_FAILED

    def setUp(self):
        super().setUp()
        self.superuser = self.make_user()

    def test_season_grid(self):
        season = factories.SeasonFactory.create()
        self.get_pdf(
            "admin:fixja:competition:season:match-grid",
            season.competition_id,
            season.pk,
            "pdf",
        )
        self.assertPdfFailed(season.urls["edit"], self.message)

    def test_day_grid(self):
        match = factories.MatchFactory.create(
            datetime=datetime(2017, 2, 13, 10, 0, tzinfo=UTC)
        )
        season = match.stage.division.season
        self.get_pdf(
            "admin:fixja:match-grid",
            season.competition_id,
            season.pk,
            "20170213",
            "pdf",
        )
        self.assertPdfFailed(season.urls["edit"], self.message)

    def test_registration_form(self):
        club = factories.ClubFactory.create()
        team = factories.TeamFactory.create(club=club)
        season = team.division.season
        season.competition.clubs.add(club)
        self.get_pdf("admin:fixja:club:registration-form", club.pk, season.pk, "pdf")
        self.assertPdfFailed(club.urls["edit"], self.message)


@override_settings(PRINCE_SERVER="pdf.example.com")
class PdfServiceTimeoutViewTests(PdfFailedViewTests, TestCase):
    """
    The views give up on a PDF service that does not answer in time (#427).
    They log the failure and show the page, rather than hold the worker.
    """

    def setUp(self):
        super().setUp()
        self.pdf_service = responses.RequestsMock()
        self.pdf_service.start()
        self.addCleanup(self.pdf_service.reset)
        self.addCleanup(self.pdf_service.stop)
        self.pdf_service.post(PDF_SERVICE, body=requests.ReadTimeout("read timed out"))

    def get_pdf(self, url_name, *args):
        """
        Ask for the PDF as a superuser. The PDF service is asked once and the
        failure is logged once, as an error that carries the ``PrinceError``.
        """
        with (
            self.login(self.superuser),
            self.assertLogs("tournamentcontrol.competition.admin", "ERROR") as logs,
        ):
            self.get(url_name, *args)
        self.assertEqual(len(self.pdf_service.calls), 1)
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [f"PDF for {self.reverse(url_name, *args)} was not generated."],
        )
        self.assertIsInstance(logs.records[0].exc_info[1], PrinceError)


@per_shell
class PrinceUnavailableViewTests(PdfFailedViewTests, TestCase):
    """
    Without a PDF server, the views run ``PRINCE_BINARY``. When it cannot be
    run, the page says the PDF dependencies are unavailable, and does not ask
    the person to try again (#440).
    """

    message = PDF_UNAVAILABLE

    def setUp(self):
        super().setUp()
        without_binary(self)

    def get_pdf(self, url_name, *args):
        with self.login(self.superuser):
            self.get(url_name, *args)


class ScorecardReportWizardTests(ScorecardTestCase):
    """
    The "Reports" wizard reaches the same task and HTML generator through a
    different call path.
    """

    url = "admin:fixja:scorecard-report"

    def run_wizard(self, mode):
        with self.login(self.superuser):
            self.get(self.url)
            self.assert_http_200_ok()
            self.post(
                self.url,
                data={
                    "scorecard_wizard-current_step": "0",
                    "0-season": self.season.pk,
                },
            )
            self.assert_http_200_ok()
            self.post(
                self.url,
                data={
                    "scorecard_wizard-current_step": "1",
                    "1-template": "scorecards.html",
                    "1-format": mode,
                },
            )

    def test_pdf(self):
        render = self.capture_context()
        self.run_wizard("pdf")
        self.assertRedirectsToAsyncResult()
        self.assertRenderedPdf()
        context = render.call_args.args[0]
        self.assertCountEqual(context["matches"], self.matches)
        self.assertEqual(context["competition"], self.competition)
        self.assertEqual(context["season"], self.season)

    def test_html(self):
        render = self.capture_context()
        self.run_wizard("html")
        self.assert_http_200_ok()
        self.assertEqual(self.last_response.content, b"<html>captured</html>")
        self.prince.assert_not_called()
        context = render.call_args.args[0]
        self.assertCountEqual(context["matches"], self.matches)
        self.assertEqual(context["competition"], self.competition)
        self.assertEqual(context["season"], self.season)

    def test_login_required(self):
        self.assertLoginRequired(self.url)
