"""
What a row of the Tournament Ops results says about the live score: when it
was last updated, before a result is entered, and that late scores arrived
which the saved result does not have.
"""

import datetime
import uuid
from unittest import mock

from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from freezegun import freeze_time
from test_plus import TestCase

from tournamentcontrol.competition.compops import events, queries
from tournamentcontrol.competition.compops.queries import LiveScore
from tournamentcontrol.competition.compops.sites import CompOpsSite
from tournamentcontrol.competition.models import (
    LadderEntry,
    Match,
    MatchEvent,
    ScorerPress,
)
from tournamentcontrol.competition.tests import factories
from tournamentcontrol.competition.tests.test_compops_presses import (
    PressesFixture,
    press,
)
from tournamentcontrol.competition.tests.test_compops_scoreboard import DAY, at

CHECK = "Check the score with the scorer before saving."


class LiveScoreFixture(PressesFixture):
    """The 19:00 match, its scorer, and a member of staff who enters results."""

    def setUp(self):
        super().setUp()
        self.staff = factories.UserFactory.create(is_staff=True)
        self.staff.user_permissions.add(Permission.objects.get(codename="change_match"))
        self.day_kw = {**self.season_kw, "datestr": f"{DAY:%Y%m%d}"}

    def live_score(self, match=None):
        pk = (match or self.first).pk
        slots = queries.day_results(self.season, DAY)
        return next(
            found.compops_live
            for slot in slots
            for found in slot.matches
            if found.pk == pk
        )

    def set_match(self, **fields):
        Match.objects.filter(pk=self.first.pk).update(**fields)

    def send_scores(self, made, *sides):
        return self.send(*(press("score", made, side=side) for side in sides))

    def save_result(self, home, away):
        with self.login(self.staff):
            self.post(
                "compops:match-result",
                match_pk=self.first.pk,
                data={"home_team_score": home, "away_team_score": away},
                **self.day_kw,
            )

    def assertNote(self, text, css="live", match=None):
        """The whole note of the match's row on the day page is ``text``."""
        pk = (match or self.first).pk
        with self.login(self.staff):
            self.get_check_200("compops:day", **self.day_kw)
        self.assertResponseContains(f'<div id="live-{pk}" class="{css}">{text}</div>')


@freeze_time("2026-10-08 19:05 +10:00")
class NoResultTests(LiveScoreFixture):
    def test_press_gives_the_time_it_arrived(self):
        self.send_scores(at(19, 1), "home")
        self.assertEqual(self.live_score(), LiveScore(1, 0, at(19, 5), late=False))
        self.assertNote(
            f"The scoreboard says 1–0, last updated at 19:05. {CHECK}",
        )

    def test_events_without_presses_give_the_time_of_the_latest(self):
        for when in (at(19, 3), at(19, 2)):
            self.first.record_event(MatchEvent.Kind.SCORE, "away", recorded_at=when)
        self.assertEqual(self.live_score(), LiveScore(0, 2, at(19, 3), late=False))
        self.assertNote(f"The scoreboard says 0–2, last updated at 19:03. {CHECK}")

    def test_event_without_an_id_after_a_press_with_one_is_the_latest(self):
        self.send_scores(at(19, 1), "home")
        self.first.record_event(MatchEvent.Kind.SCORE, "away", recorded_at=at(19, 6))
        self.assertEqual(self.live_score(), LiveScore(1, 1, at(19, 6), late=False))

    def test_score_with_neither_has_no_time(self):
        self.set_match(home_team_progress_score=3)
        self.assertEqual(self.live_score(), LiveScore(3, 0, None, late=False))
        self.assertNote(f"The scoreboard says 3–0. {CHECK}")

    def test_match_not_scored_live_has_no_note(self):
        self.assertEqual(self.live_score(), None)
        self.assertNote("")

    def test_update_on_another_day_gives_its_date(self):
        self.first.record_event(
            MatchEvent.Kind.SCORE,
            "home",
            recorded_at=at(8, 15) + datetime.timedelta(days=1),
        )
        self.assertNote(
            f"The scoreboard says 1–0, last updated at 08:15 on 9 October. {CHECK}"
        )

    def test_staff_who_cannot_enter_the_result_are_not_asked_to_check_it(self):
        self.send_scores(at(19, 1), "home")
        self.staff.user_permissions.clear()
        self.assertNote("")

    def test_refused_save_keeps_the_note(self):
        self.send_scores(at(19, 1), "home")
        self.save_result("4", "")
        self.assertResponseContains(
            f'<div id="live-{self.first.pk}" class="live">'
            f"The scoreboard says 1–0, last updated at 19:05. {CHECK}</div>"
        )


@freeze_time("2026-10-08 19:05 +10:00")
class ResultTests(LiveScoreFixture):
    """Late scores never change a result; they are only pointed out."""

    LATE = "Late scores arrived. The scoreboard now says {}."

    def setUp(self):
        super().setUp()
        self.first.stage.division.points_formula = "3*win + 2*draw + 1*loss"
        self.first.stage.division.save()

    def saved(self):
        """The result, and the ladder's entries of the match."""
        match = Match.objects.get(pk=self.first.pk)
        ladder = LadderEntry.objects.filter(match=match).order_by("team")
        return (
            (match.home_team_score, match.away_team_score),
            list(ladder.values_list("team", "score_for", "score_against", "points")),
        )

    def expected(self, home, away):
        points = (3, 1) if home > away else (1, 3)
        return (
            (home, away),
            sorted(
                [
                    (self.first.home_team_id, home, away, points[0]),
                    (self.first.away_team_id, away, home, points[1]),
                ]
            ),
        )

    def test_late_scores_after_the_result_are_noted_and_change_nothing(self):
        self.send_scores(at(19, 5), "home")
        self.save_result(1, 0)
        self.assertEqual(self.saved(), self.expected(1, 0))
        self.assertNote("")
        self.send_scores(at(19, 1), "away", "away")
        self.assertEqual(self.live_score(), LiveScore(1, 2, at(19, 5), late=True))
        self.assertNote(self.LATE.format("1–2"), css="live late")
        self.assertEqual(self.saved(), self.expected(1, 0))

    def test_late_scores_before_the_result_are_noted_if_it_differs(self):
        self.send_scores(at(19, 1), "home", "home")
        self.save_result(1, 0)
        self.assertEqual(self.saved(), self.expected(1, 0))
        self.assertNote(self.LATE.format("2–0"), css="live late")
        self.save_result(2, 0)
        self.assertEqual(self.saved(), self.expected(2, 0))
        self.assertNote("")

    def test_late_scores_that_agree_with_the_result_have_no_note(self):
        self.save_result(2, 0)
        self.send_scores(at(19, 1), "home", "home")
        self.assertEqual(self.live_score(), None)
        self.assertNote("")

    def test_only_a_late_change_of_the_score_is_late(self):
        """Not one in time, one refused, or the clock started."""
        self.save_result(3, 0)
        half_a_minute = at(19, 4, 30)
        self.send(
            press("score", half_a_minute, side="home"),
            press("undo", at(19, 1), event=0),
            press("start", at(19, 1)),
        )
        self.assertEqual(
            list(
                ScorerPress.objects.order_by("kind").values_list("kind", "outcome"),
            ),
            [("score", "recorded"), ("start", "recorded"), ("undo", "refused")],
        )
        self.assertEqual(self.live_score(), None)

    def test_forfeit_and_washout_have_no_note(self):
        self.send_scores(at(19, 1), "home")
        for field in ("is_forfeit", "is_washout"):
            with self.subTest(field):
                self.set_match(is_forfeit=False, is_washout=False)
                self.set_match(**{field: True})
                self.assertEqual(self.live_score(), None)

    def test_staff_who_only_read_see_the_note(self):
        self.save_result(0, 0)
        self.send_scores(at(19, 1), "home")
        self.staff.user_permissions.clear()
        self.assertNote(self.LATE.format("1–0"), css="live late")


class QueryCountTests(LiveScoreFixture):
    def page_queries(self):
        with self.login(self.staff):
            # What is looked up once a process is looked up here.
            self.get_check_200("compops:day", **self.day_kw)
            with CaptureQueriesContext(
                connection,
            ) as captured:
                self.get_check_200("compops:day", **self.day_kw)
        return len(captured)

    def add_matches(self, hour):
        for minute, result in ((0, {}), (10, {"home_team_score": 1})):
            when = at(hour, minute)
            match = factories.MatchFactory.create(
                stage=self.first.stage,
                play_at=self.first.play_at,
                datetime=when,
                date=when.date(),
                time=when.time(),
                home_team_progress_score=2,
                away_team_progress_score=0,
                away_team_score=0 if result else None,
                **result,
            )
            ScorerPress.objects.create(
                id=uuid.uuid4(),
                match=match,
                device="phone-1",
                kind=ScorerPress.Kind.SCORE,
                made_at=when,
                received_at=when + datetime.timedelta(minutes=1),
                outcome=ScorerPress.Outcome.RECORDED,
            )

    def test_day_page_makes_no_more_queries_for_more_matches(self):
        self.add_matches(9)
        before = self.page_queries()
        for hour in range(10, 15):
            self.add_matches(hour)
        self.assertEqual(self.page_queries(), before)


@freeze_time("2026-10-08 19:05 +10:00")
class PushTests(LiveScoreFixture):
    """What the day page is sent when a scorer's presses arrive."""

    def sent(self, func, *args, **kwargs):
        """The events that ``func`` publishes to the ops desk's channel."""
        backend = events.get_backend()
        with mock.patch.object(
            backend, "publish", side_effect=backend.publish
        ) as publish:
            func(*args, **kwargs)
        name = events.channel(self.season.pk)
        return [call.args[1] for call in publish.call_args_list if call.args[0] == name]

    def push(self, event, day=DAY):
        request = self.get_request()
        return CompOpsSite().event_fragments(request, self.season, day, event)

    def get_request(self):
        with self.login(self.staff):
            self.get_check_200("compops:day", **self.day_kw)
        return self.last_response.wsgi_request

    def test_batch_is_announced_once_and_kept_out_of_the_activity(self):
        sent = self.sent(self.send_scores, at(19, 4), "home", "home", "away")
        self.assertEqual(
            [(event["type"], event["match"]) for event in sent],
            [("live-score-changed", self.first.pk)],
        )
        self.assertEqual(events.recent(self.season.pk), [])

    def test_batch_that_changes_nothing_is_not_announced(self):
        again = press("score", at(19, 4), side="home")
        self.send(again)
        self.assertEqual(self.sent(self.send, again), [])

    def test_push_is_the_note_alone(self):
        (event,) = self.sent(self.send_scores, at(19, 4), "home")
        self.assertEqual(
            self.push(event),
            [
                f'<div id="live-{self.first.pk}" class="live">The scoreboard says '
                f"1–0, last updated at 19:05. {CHECK}</div>"
            ],
        )

    def test_page_of_another_day_is_sent_nothing(self):
        (event,) = self.sent(self.send_scores, at(19, 4), "home")
        self.assertEqual(self.push(event, DAY + datetime.timedelta(days=1)), [])


class BackendKeepTests(TestCase):
    def test_event_not_kept_is_not_recent(self):
        events.reset_backend()
        self.addCleanup(events.reset_backend)
        with self.captureOnCommitCallbacks(execute=True):
            events.publish(1, "live-score-changed", keep=False)
            events.publish(1, "score-entered")
        self.assertEqual(
            [event["type"] for event in events.recent(1)], ["score-entered"]
        )
