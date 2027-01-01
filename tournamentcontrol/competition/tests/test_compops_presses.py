"""
The presses a scorer's page keeps and sends in batches
(``compops:scorer-presses``): each is counted once by its id, at the time it
was made. The buttons that send no id are in ``test_compops_match_events``.
"""

import datetime
import json
import threading
import time
import uuid

from django.db import connection, transaction
from django.test import Client, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from guardian.shortcuts import assign_perm

from tournamentcontrol.competition.compops import events, presses, scoreboard
from tournamentcontrol.competition.models import Match, MatchEvent, ScorerPress
from tournamentcontrol.competition.tests import factories
from tournamentcontrol.competition.tests.test_compops_results import DATASTAR
from tournamentcontrol.competition.tests.test_compops_scoreboard import (
    ScoreboardFixture,
    at,
)

DEVICE = "phone-1"


def press(kind, when, **kwargs):
    return {
        "id": str(uuid.uuid4()),
        "kind": kind,
        "at": int(when.timestamp() * 1000),
        **kwargs,
    }


class PressesFixture(ScoreboardFixture):
    """The 19:00 match on Field 1: halves of 15 minutes, started on time."""

    def setUp(self):
        super().setUp()
        self.season_kw = {"competition": "pacific-cup", "season": "pc26"}

    def url(self, match=None):
        return self.reverse(
            "compops:scorer-presses",
            match_pk=(match or self.first).pk,
            **self.season_kw,
        )

    def send(self, *sent, match=None, user=None, device=DEVICE, **batch):
        """Send a batch as ``user``; return the answer."""
        with (
            self.login(user or self.scorer),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.post(
                self.url(match),
                data=json.dumps({"device": device, "presses": sent, **batch}),
                extra={"content_type": "application/json"},
            )
        return self.last_response.json()

    def score(self, match=None):
        match = Match.objects.get(pk=(match or self.first).pk)
        return (
            match.home_team_progress_score or 0,
            match.away_team_progress_score or 0,
        )

    def refusals(self, answer):
        return [(item["id"], item["code"]) for item in answer["refused"]]

    def boards_told(self):
        """How often the season's boards have been told of a change."""
        name = events.channel(self.season.pk, scoreboard.SCOPE)
        return len(events.get_backend().recent(name))


@freeze_time("2026-10-08 19:05 +10:00")
class CountedOnceTests(PressesFixture):
    def test_score_is_recorded_with_who_when_and_where_the_clock_was(self):
        sent = press("score", at(19, 4), side="home")
        answer = self.send(sent)
        event = self.first.events.get()
        self.assertEqual(
            answer,
            {
                "recorded": [sent["id"]],
                "refused": [],
                "changed": False,
                "score": {"home": 1, "away": 0, "event": event.pk},
            },
        )
        self.assertEqual(
            (
                event.kind,
                event.side,
                event.points,
                event.recorded_by,
                event.recorded_at,
                event.period,
                event.remaining,
            ),
            ("score", "home", 1, self.scorer, at(19, 4), 1, 660),
        )
        self.assertEqual(
            ScorerPress.objects.values().get(),
            {
                "id": uuid.UUID(sent["id"]),
                "match_id": self.first.pk,
                "user_id": self.scorer.pk,
                "device": DEVICE,
                "kind": "score",
                "made_at": at(19, 4),
                "received_at": at(19, 5),
                "outcome": "recorded",
                "refusal": "",
                "event_id": event.pk,
            },
        )

    def test_same_id_again_gets_the_same_answer_and_changes_nothing(self):
        good = press("score", at(19, 4), side="home")
        bad = press("undo", at(19, 4), event=0)
        first = self.send(good, bad)
        self.assertEqual(self.refusals(first), [(bad["id"], "unknown-score")])
        self.assertEqual(self.send(good, bad), first)
        self.assertEqual(self.send(good, good, bad), first)
        self.assertEqual((self.score(), self.first.events.count()), ((1, 0), 1))

    def test_batch_is_recorded_in_order(self):
        one = press("score", at(19, 4), side="home")
        off = press("undo", at(19, 4, 1), press=one["id"])
        two = press("score", at(19, 4, 2), side="away")
        answer = self.send(one, off, two)
        self.assertEqual(answer["recorded"], [one["id"], off["id"], two["id"]])
        self.assertEqual(self.score(), (0, 1))
        self.assertEqual(
            list(
                self.first.events.order_by("pk").values_list(
                    "kind", "side", "recorded_at"
                )
            ),
            [
                ("score", "home", at(19, 4)),
                ("correction", "home", at(19, 4, 1)),
                ("score", "away", at(19, 4, 2)),
            ],
        )

    def test_refused_press_does_not_stop_the_others(self):
        unread = {"id": "not-an-id", "kind": "score", "side": "home", "at": 1}
        sideless = press("score", at(19, 4))
        endless = press("score", at(19, 4), side="home") | {"at": 10**30}
        unknown = press("undo", at(19, 4), press=str(uuid.uuid4()))
        good = press("score", at(19, 4), side="home")
        answer = self.send(unread, sideless, endless, unknown, good)
        self.assertEqual(answer["recorded"], [good["id"]])
        self.assertEqual(
            answer["refused"][0],
            {
                "id": "not-an-id",
                "code": "invalid",
                "reason": "This press could not be read.",
            },
        )
        self.assertEqual(
            self.refusals(answer),
            [
                ("not-an-id", "invalid"),
                (sideless["id"], "invalid"),
                (endless["id"], "invalid"),
                (unknown["id"], "unknown-score"),
            ],
        )
        self.assertEqual(self.score(), (1, 0))

    def test_id_used_for_another_match_or_by_another_user_is_refused(self):
        sent = press("score", at(19, 4), side="home")
        self.send(sent)
        other = factories.UserFactory.create()
        assign_perm("competition.score_season", other, self.season)
        for name, kwargs in (
            ("another match", {"match": self.second}),
            ("another user", {"user": other}),
        ):
            with self.subTest(name):
                answer = self.send(sent, **kwargs)
                self.assertEqual(
                    (answer["recorded"], self.refusals(answer)),
                    ([], [(sent["id"], "id-used")]),
                )
        self.assertEqual((self.score(), self.score(self.second)), ((1, 0), (0, 0)))

    def test_boards_are_told_once_for_a_batch_and_not_for_a_repeat(self):
        sent = [press("score", at(19, 4, n), side="home") for n in range(3)]
        self.send(*sent)
        self.assertEqual(self.boards_told(), 1)
        self.send(*sent)
        self.assertEqual(self.boards_told(), 1)

    def test_match_with_a_result_or_on_another_ground_still_takes_presses(self):
        field2 = factories.GroundFactory.create(venue=self.venue, title="Field 2")
        Match.objects.filter(pk=self.first.pk).update(
            home_team_score=5, away_team_score=4, play_at=field2
        )
        self.send(press("score", at(19, 4), side="home"))
        self.first.refresh_from_db()
        self.assertEqual(
            (self.score(), self.first.home_team_score, self.first.away_team_score),
            ((1, 0), 5, 4),
        )

    def test_match_at_no_ground_takes_presses(self):
        Match.objects.filter(pk=self.first.pk).update(play_at=None)
        self.send(press("score", at(19, 4), side="home"))
        self.assertEqual(self.score(), (1, 0))

    def test_match_with_presses_can_be_deleted(self):
        self.send(press("score", at(19, 4), side="home"))
        self.first.delete()
        self.assertEqual(ScorerPress.objects.count(), 0)


@freeze_time("2026-10-08 19:05 +10:00")
class TakenOffTests(PressesFixture):
    def test_undo_takes_off_the_score_it_names_and_not_a_later_one(self):
        mine = press("score", at(19, 4, 40), side="home")
        self.send(mine)
        self.send(press("score", at(19, 4, 50), side="home"), device="phone-2")
        theirs = self.first.events.latest("pk")
        off = press("undo", at(19, 4, 55), press=mine["id"], side="home")
        self.send(off, last_event=theirs.pk)
        self.assertEqual(self.score(), (1, 0))
        self.assertEqual(list(self.first.events.live()), [theirs])

    def test_undo_may_name_the_event(self):
        event = self.first.record_event(MatchEvent.Kind.SCORE, "away")
        self.send(press("undo", at(19, 5), event=event.pk), last_event=event.pk)
        self.assertEqual(self.score(), (0, 0))

    def test_score_already_taken_off_is_confirmed_and_changes_nothing(self):
        score = press("score", at(19, 4, 50), side="home")
        self.send(score, press("undo", at(19, 4, 51), press=score["id"]))
        again = press("undo", at(19, 4, 52), press=score["id"])
        answer = self.send(again)
        self.assertEqual((answer["recorded"], self.score()), ([again["id"]], (0, 0)))
        self.assertEqual(self.first.events.count(), 2)
        self.assertEqual(
            ScorerPress.objects.values_list("outcome", "event").get(pk=again["id"]),
            ("unchanged", None),
        )
        self.assertEqual(self.boards_told(), 1)

    def test_score_of_another_match_or_side_is_not_taken_off(self):
        other = press("score", at(19, 5), side="home")
        self.send(other, match=self.second)
        event = self.first.record_event(MatchEvent.Kind.SCORE, "home")
        sent = [
            press("undo", at(19, 5), press=other["id"]),
            press("undo", at(19, 5), event=self.second.events.get().pk),
            press("undo", at(19, 5), event=event.pk, side="away"),
        ]
        self.assertEqual(
            self.refusals(self.send(*sent)),
            [(item["id"], "unknown-score") for item in sent],
        )
        self.assertEqual((self.score(), self.score(self.second)), ((1, 0), (1, 0)))

    def test_score_kept_before_the_log_is_taken_off_unnamed(self):
        Match.objects.filter(pk=self.first.pk).update(home_team_progress_score=1)
        sent = [press("undo", at(19, 5), side="home") for _ in range(2)]
        answer = self.send(*sent)
        self.assertEqual(answer["recorded"], [item["id"] for item in sent])
        self.assertEqual((self.score(), self.first.events.count()), ((0, 0), 0))

    def test_unnamed_undo_never_takes_off_a_score_that_has_an_event(self):
        self.first.record_event(MatchEvent.Kind.SCORE, "home")
        sent = press("undo", at(19, 5), side="home")
        self.assertEqual(
            self.refusals(self.send(sent)), [(sent["id"], "unnamed-score")]
        )
        self.assertEqual(self.score(), (1, 0))


class TimeTests(PressesFixture):
    """Presses that arrive long after they were made."""

    def recorded(self):
        return self.first.events.values_list("recorded_at", "period", "remaining").get()

    @freeze_time("2026-10-08 21:00 +10:00")
    def test_late_score_has_the_period_and_clock_of_when_it_was_made(self):
        self.send(press("score", at(19, 20), side="home"))
        # Three minutes into the second half, which began at 19:17.
        self.assertEqual(self.recorded(), (at(19, 20), 2, 720))

    @freeze_time("2026-10-08 19:05 +10:00")
    def test_time_is_never_in_the_future(self):
        self.send(press("score", at(19, 30), side="home"))
        self.assertEqual(self.recorded(), (at(19, 5), 1, 600))

    @freeze_time("2026-10-08 19:05 +10:00")
    def test_time_is_never_before_the_matchs_day(self):
        self.send(press("score", at(0) - datetime.timedelta(hours=3), side="home"))
        self.assertEqual(self.recorded(), (at(0), None, None))

    @freeze_time("2026-10-08 19:10 +10:00")
    def test_late_start_runs_the_clock_from_when_it_was_pressed(self):
        self.venue.scoreboard_auto_start = False
        self.venue.save()
        start = press("start", at(19, 2))
        score = press("score", at(19, 6), side="home")
        self.send(start, score)
        self.first.refresh_from_db()
        self.assertEqual(self.first.clock_started_at, at(19, 2))
        self.assertEqual(
            list(
                self.first.events.order_by("pk").values_list(
                    "kind", "recorded_at", "period", "remaining"
                )
            ),
            [("start", at(19, 2), 1, 900), ("score", at(19, 6), 1, 660)],
        )
        self.assertEqual(
            ScorerPress.objects.get(pk=start["id"]).event,
            self.first.events.get(kind="start"),
        )

    @freeze_time("2026-10-08 19:10 +10:00")
    def test_running_clock_keeps_its_start(self):
        Match.objects.filter(pk=self.first.pk).update(clock_started_at=at(19, 5))
        start = press("start", at(19, 2))
        answer = self.send(start)
        self.first.refresh_from_db()
        self.assertEqual(
            (answer["recorded"], self.first.clock_started_at, self.boards_told()),
            ([start["id"]], at(19, 5), 0),
        )


@freeze_time("2026-10-08 19:05 +10:00")
class ChangedElsewhereTests(PressesFixture):
    """A phone's presses arrive after someone else has kept the score."""

    def setUp(self):
        super().setUp()
        self.known = self.first.record_event(MatchEvent.Kind.SCORE, "home")

    def test_late_press_is_not_recorded_until_the_scorer_confirms_it(self):
        self.first.record_event(MatchEvent.Kind.SCORE, "home")
        sent = press("score", at(19, 4, 29), side="home")
        latest = self.first.events.latest("pk").pk
        self.assertEqual(
            self.send(sent, last_event=self.known.pk),
            {
                "recorded": [],
                "refused": [],
                "changed": True,
                "score": {"home": 2, "away": 0, "event": latest},
            },
        )
        self.assertEqual(
            (self.score(), ScorerPress.objects.count(), self.boards_told()),
            ((2, 0), 0, 0),
        )
        answer = self.send(sent, last_event=self.known.pk, confirmed=True)
        self.assertEqual(
            (answer["recorded"], answer["changed"], self.score()),
            ([sent["id"]], False, (3, 0)),
        )

    def test_late_press_is_still_late_when_the_match_was_put_off_since(self):
        self.first.record_event(MatchEvent.Kind.SCORE, "home")
        Match.objects.filter(pk=self.first.pk).update(date=datetime.date(2026, 10, 9))
        answer = self.send(
            press("score", at(18), side="home"), last_event=self.known.pk
        )
        self.assertEqual((answer["changed"], self.score()), (True, (2, 0)))

    def test_press_of_thirty_seconds_is_not_late(self):
        self.first.record_event(MatchEvent.Kind.SCORE, "home")
        answer = self.send(
            press("score", at(19, 4, 30), side="home"), last_event=self.known.pk
        )
        self.assertEqual((answer["changed"], self.score()), (False, (3, 0)))

    def test_correction_and_dismissal_count_as_changes_and_a_start_does_not(self):
        changes = {
            "correction": (lambda: self.first.reverse_event(self.known), True),
            "dismissal": (
                lambda: self.first.record_event(MatchEvent.Kind.DISMISSAL, "home"),
                True,
            ),
            "start": (lambda: self.first.record_event(MatchEvent.Kind.START), False),
        }
        for name, (change, changed) in changes.items():
            with self.subTest(name):
                known = self.first.events.latest("pk").pk
                change()
                answer = self.send(
                    press("score", at(19, 1), side="home"), last_event=known
                )
                self.assertEqual(answer["changed"], changed)

    def test_phones_own_presses_are_not_a_change_elsewhere(self):
        # The reply to the first was lost, so the page knows only the old event.
        first = press("score", at(19, 1), side="home")
        self.send(first, last_event=self.known.pk)
        second = press("score", at(19, 2), side="home")
        answer = self.send(first, second, last_event=self.known.pk)
        self.assertEqual(
            (answer["recorded"], answer["changed"]),
            ([first["id"], second["id"]], False),
        )
        self.assertEqual(self.score(), (3, 0))

    def test_naming_a_score_does_not_make_it_the_phones_own(self):
        person = factories.TeamAssociationFactory.create(
            team=self.aus, is_player=True
        ).person
        theirs = self.first.record_event(MatchEvent.Kind.SCORE, "home")
        named = press("player", at(19, 5), event=theirs.pk, player=str(person.pk))
        self.assertEqual(self.send(named)["recorded"], [named["id"]])
        answer = self.send(
            press("score", at(19, 1), side="home"), last_event=self.known.pk
        )
        self.assertEqual(answer["changed"], True)

    def test_press_seen_before_is_still_confirmed(self):
        old = press("score", at(19, 1), side="home")
        self.send(old, last_event=self.known.pk)
        self.first.record_event(MatchEvent.Kind.SCORE, "away")
        new = press("score", at(19, 2), side="home")
        answer = self.send(old, new, last_event=self.known.pk)
        self.assertEqual(
            (answer["recorded"], answer["changed"], self.score()),
            ([old["id"]], True, (2, 1)),
        )


@freeze_time("2026-10-08 19:05 +10:00")
class PlayerNamedTests(PressesFixture):
    def setUp(self):
        super().setUp()
        self.seven, self.nine = (
            factories.TeamAssociationFactory.create(
                team=self.aus, number=number, is_player=True
            ).person
            for number in (7, 9)
        )

    def named(self, score, person, when):
        return press(
            "player", when, press=score["id"], player=person and str(person.pk)
        )

    def players(self):
        return list(self.first.events.order_by("pk").values_list("player", flat=True))

    def scored(self):
        """The score the overlay announces, or ``None``."""
        match = Match.objects.get(pk=self.first.pk)
        found = scoreboard.scored(match, None)
        return found and found["pk"]

    def test_each_score_of_a_batch_can_be_named(self):
        one = press("score", at(19, 4, 40), side="home")
        two = press("score", at(19, 4, 50), side="home")
        self.send(
            one,
            self.named(one, self.seven, at(19, 4, 42)),
            two,
            self.named(two, self.nine, at(19, 4, 52)),
        )
        self.assertEqual(self.players(), [self.seven.pk, self.nine.pk])

    def test_name_can_be_taken_away(self):
        score = press("score", at(19, 4, 50), side="home")
        self.send(
            score,
            self.named(score, self.seven, at(19, 4, 51)),
            self.named(score, None, at(19, 4, 52)),
        )
        self.assertEqual(self.players(), [None])

    def test_name_is_refused_for_an_older_score_or_a_person_not_in_the_team(self):
        one = press("score", at(19, 4, 40), side="home")
        two = press("score", at(19, 4, 50), side="home")
        older = self.named(one, self.seven, at(19, 4, 55))
        stranger = self.named(two, factories.PersonFactory.create(), at(19, 4, 55))
        nonsense = press("player", at(19, 4, 55), press=two["id"], player="x")
        unnamed = press("player", at(19, 4, 55), player=str(self.seven.pk))
        self.assertEqual(
            self.refusals(self.send(one, two, older, stranger, nonsense, unnamed)),
            [
                (older["id"], "not-latest"),
                (stranger["id"], "not-a-player"),
                (nonsense["id"], "not-a-player"),
                (unnamed["id"], "unnamed-score"),
            ],
        )
        self.assertEqual(self.players(), [None, None])

    def test_overlay_passes_over_a_score_that_arrived_late(self):
        prompt = press("score", at(19, 4, 30), side="home")
        self.send(prompt, self.named(prompt, self.seven, at(19, 4, 40)))
        event = self.first.events.get()
        self.assertEqual(self.scored(), event.pk)
        with freeze_time(at(19, 7)):
            late = press("score", at(19, 6, 29), side="home")
            self.send(late, self.named(late, self.nine, at(19, 6, 50)))
        self.assertEqual(self.players(), [self.seven.pk, self.nine.pk])
        self.assertEqual(self.scored(), event.pk)

    def test_overlay_passes_over_a_late_score_of_a_match_put_off_since(self):
        Match.objects.filter(pk=self.first.pk).update(date=datetime.date(2026, 10, 9))
        late = press("score", at(18), side="home")
        self.send(late, self.named(late, self.seven, at(19, 5)))
        self.assertEqual((self.players(), self.scored()), ([self.seven.pk], None))

    def test_overlay_passes_over_a_name_that_arrived_late(self):
        score = press("score", at(19, 5), side="home")
        self.send(score)
        with freeze_time(at(19, 7)):
            self.send(self.named(score, self.seven, at(19, 6)))
            self.assertEqual((self.players(), self.scored()), ([self.seven.pk], None))
        with freeze_time(at(19, 8)):
            # Named again, in time: the last name given is what counts.
            self.send(self.named(score, self.nine, at(19, 8)))
        self.assertEqual(self.scored(), self.first.events.get().pk)


@freeze_time("2026-10-08 19:05 +10:00")
class KnownTests(PressesFixture):
    """What the page is told, to tell its own presses from those counted."""

    def test_match_with_no_events_has_nothing_to_know(self):
        self.assertEqual(
            presses.known(self.first),
            {"event": None, "scores": {"home": [], "away": []}, "presses": []},
        )

    def test_live_scores_are_listed_oldest_first_with_the_press_that_made_them(self):
        by_button = self.first.record_event(MatchEvent.Kind.SCORE, "home")
        # Made before the button's, though it arrived after it.
        early = press("score", at(19, 4, 50), side="home")
        taken_off = press("score", at(19, 4, 55), side="away")
        undo = press("undo", at(19, 4, 56), press=taken_off["id"])
        self.send(early, taken_off, undo)
        known = presses.known(self.first)
        self.assertEqual(
            known["scores"],
            {
                "home": [
                    [
                        ScorerPress.objects.get(pk=early["id"]).event_id,
                        early["id"],
                        None,
                        None,
                    ],
                    [by_button.pk, None, None, None],
                ],
                "away": [],
            },
        )
        self.assertEqual(known["event"], self.first.events.latest("pk").pk)
        self.assertCountEqual(
            known["presses"], [item["id"] for item in (early, taken_off, undo)]
        )

    def test_live_scores_say_who_is_named_though_the_player_has_left_the_team(self):
        player = factories.TeamAssociationFactory.create(
            team=self.aus,
            is_player=True,
            person__first_name="Jo",
            person__last_name="Bloggs",
        ).person
        event = self.first.record_event(MatchEvent.Kind.SCORE, "home")
        self.first.name_player(event, player.pk)
        self.aus.people.all().delete()
        self.assertEqual(
            presses.known(self.first)["scores"],
            {"home": [[event.pk, None, str(player.pk), "Jo Bloggs"]], "away": []},
        )


@freeze_time("2026-10-08 19:05 +10:00")
class AccessTests(PressesFixture):
    def test_get_gives_the_user_a_form_token_and_the_score(self):
        event = self.first.record_event(MatchEvent.Kind.SCORE, "away")
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.scorer)
        answer = client.get(self.url())
        data = answer.json()
        token = data.pop("token")
        self.assertEqual(
            data,
            {
                "user": self.scorer.pk,
                "score": {"home": 0, "away": 1, "event": event.pk},
            },
        )
        self.assertEqual("no-store" in answer.headers["Cache-Control"], True)
        # A refused token gets a 403 that is not JSON; the fresh one is taken.
        body = {"device": DEVICE, "presses": [press("score", at(19, 5), side="home")]}
        answers = [
            client.post(
                self.url(),
                data=body,
                content_type="application/json",
                headers={"X-CSRFToken": sent},
            )
            for sent in ("stale", token)
        ]
        self.assertEqual(
            [(a.status_code, a.headers["Content-Type"]) for a in answers],
            [(403, "text/html; charset=utf-8"), (200, "application/json")],
        )
        self.assertEqual(self.score(), (1, 1))

    def test_signed_out_is_told_so_and_not_redirected(self):
        for name, method in (("GET", self.get), ("POST", self.post)):
            with self.subTest(name):
                method(self.url())
                self.assert_http_401_unauthorized()
                self.assertEqual(self.last_response.json()["error"], "signed-out")

    def test_user_who_may_not_score_is_given_the_reason(self):
        for name, method in (("GET", self.get), ("POST", self.post)):
            with self.subTest(name), self.login(self.outsider):
                method(self.url())
                self.assert_http_403_forbidden()
                self.assertEqual(
                    self.last_response.json(),
                    {
                        "error": "not-allowed",
                        "reason": "You may not keep the score of this season.",
                    },
                )

    def test_match_of_another_season_and_a_bye_are_not_found(self):
        elsewhere = factories.MatchFactory.create()
        bye = self.match(21, self.aus, None, is_bye=True)
        for name, match in (("another season", elsewhere), ("a bye", bye)):
            with self.subTest(name), self.login(self.scorer):
                self.post(self.url(match))
                self.assert_http_404_not_found()

    def test_other_methods_are_not_allowed(self):
        with self.login(self.scorer):
            self.put(self.url())
        self.assert_http_405_method_not_allowed()

    def test_body_that_is_not_a_batch_is_refused_whole(self):
        batch = {"device": DEVICE, "presses": []}
        bodies = {
            "not JSON": "score=1",
            "a list": "[]",
            "no device": json.dumps({"presses": []}),
            "a long device": json.dumps(batch | {"device": "x" * 65}),
            "a last event that is no number": json.dumps(batch | {"last_event": "1"}),
            "a press that is no object": json.dumps(batch | {"presses": ["score"]}),
            "nested too deeply": "[" * 200_000,
        }
        for name, body in bodies.items():
            with self.subTest(name), self.login(self.scorer):
                self.post(
                    self.url(), data=body, extra={"content_type": "application/json"}
                )
                self.assert_http_400_bad_request()
                self.assertEqual(self.last_response.json()["error"], "bad-batch")

    def test_buttons_that_send_no_id_go_on_working(self):
        for name, kwargs in (
            ("scorer-score", {"side": "home", "step": "up"}),
            ("scorer-score", {"side": "home", "step": "up"}),
            ("scorer-score", {"side": "home", "step": "down"}),
            ("scorer-start", {}),
        ):
            with self.login(self.scorer):
                self.post(
                    f"compops:{name}",
                    match_pk=self.first.pk,
                    extra=DATASTAR,
                    **self.kw,
                    **kwargs,
                )
                self.assert_http_200_ok()
        self.assertEqual((self.score(), ScorerPress.objects.count()), ((1, 0), 0))


class TogetherTests(TransactionTestCase):
    """Two copies of a press arrive at the same moment."""

    def setUp(self):
        self.now = timezone.now()
        self.season = factories.SeasonFactory.create()
        self.matches = [
            factories.MatchFactory.create(
                stage__division__season=self.season,
                datetime=self.now,
                date=self.now.date(),
            )
            for _ in range(2)
        ]
        self.scorer = factories.UserFactory.create()
        assign_perm("competition.score_season", self.scorer, self.season)

    def wait_for_blocked(self, count):
        """Wait until ``count`` connections wait for a lock that this one has."""
        deadline = time.monotonic() + 30
        with connection.cursor() as cursor:
            while time.monotonic() < deadline:
                cursor.execute(
                    "SELECT count(*) FROM pg_locks WHERE NOT granted AND pid IN "
                    "(SELECT pid FROM pg_stat_activity "
                    "WHERE datname = current_database())"
                )
                if cursor.fetchone()[0] >= count:
                    return
                time.sleep(0.01)
        self.fail("The batches never waited for the match.")

    def send_together(self, sent, matches):
        """Send a batch for each of ``matches``, all held up until all wait."""
        answers = []

        def send(match):
            try:
                client = Client()
                client.force_login(self.scorer)
                url = reverse(
                    "compops:scorer-presses",
                    args=[self.season.competition.slug, self.season.slug, match.pk],
                )
                answer = client.post(
                    url,
                    data={"device": DEVICE, "presses": sent},
                    content_type="application/json",
                )
                answers.append(answer.json())
            finally:
                connection.close()

        threads = [threading.Thread(target=send, args=(m,)) for m in matches]
        with transaction.atomic():
            for match in matches:
                match._lock()
            for thread in threads:
                thread.start()
            self.wait_for_blocked(len(threads))
        for thread in threads:
            thread.join()
        return answers

    def test_for_one_match_it_is_counted_once_and_confirmed_twice(self):
        match = self.matches[0]
        sent = press("score", self.now, side="home")
        answers = self.send_together([sent], [match] * 4)
        match.refresh_from_db()
        self.assertEqual([answer["recorded"] for answer in answers], [[sent["id"]]] * 4)
        self.assertEqual((match.home_team_progress_score, match.events.count()), (1, 1))

    def test_for_two_matches_it_is_counted_for_one_and_refused_for_the_other(self):
        sent = press("score", self.now, side="home")
        answers = self.send_together([sent], self.matches)
        self.assertEqual(
            sorted(
                (len(a["recorded"]), [r["code"] for r in a["refused"]]) for a in answers
            ),
            [(0, ["id-used"]), (1, [])],
        )
        self.assertEqual(MatchEvent.objects.count(), 1)

    def test_an_id_taken_after_it_was_looked_for_undoes_only_its_press(self):
        # As if the other match's batch committed between the look and the save.
        match, other = self.matches
        sent = press("score", self.now, side="home")
        batch = presses.read(json.dumps({"device": DEVICE, "presses": [sent]}))
        (_id, read), now = batch.presses[0], timezone.now()
        args = (None, self.scorer, batch, read, now)
        presses._record_one(other, *args)
        row = presses._record_one(match, *args)
        match.refresh_from_db()
        self.assertEqual(
            (row.outcome, row.refusal, match.home_team_progress_score),
            ("refused", "id-used", None),
        )
        self.assertEqual(ScorerPress.objects.get().match, other)
