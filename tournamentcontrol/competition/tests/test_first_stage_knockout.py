"""
A division whose only stage is its finals: two semi finals between teams of
the division, and a final between their winners. No stage comes before the
final's, so ``Stage.comes_after`` raises ``Stage.DoesNotExist`` for it, and
5.0.0a3 failed wherever the final's teams were named: the draw wizard (#239)
and the admin's home page (#709). Naming them must not reach for the stage
before, and each name is the placeholder a later stage's undecided team gets.
"""

import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import override_settings
from freezegun import freeze_time
from test_plus import TestCase

from touchtechnology.common.tests.factories import SuperUserFactory
from tournamentcontrol.competition.forms import MatchEditForm
from tournamentcontrol.competition.models import Match, Stage, Team
from tournamentcontrol.competition.tests import factories

UTC = ZoneInfo("UTC")

KICK_OFF = datetime.datetime(2026, 11, 28, 9, 0, tzinfo=UTC)

KNOCKOUT = "ROUND\n1: 1 vs 4 Semi 1\n2: 2 vs 3 Semi 2\nROUND\n3: W1 vs W2 Final"


def later_stage_final():
    """
    A final between winners of semi finals, in a division whose finals follow
    a round robin: the undecided teams the first stage's are compared with.
    """
    rounds = factories.StageFactory.create(title="Rounds", order=1)
    finals = factories.StageFactory.create(
        division=rounds.division, title="Finals", order=2
    )
    semi_1, semi_2 = (
        factories.MatchFactory.create(stage=finals, label=label)
        for label in ("Semi 1", "Semi 2")
    )
    final = factories.MatchFactory.create(
        stage=finals,
        home_team=None,
        away_team=None,
        home_team_eval="W",
        home_team_eval_related=semi_1,
        away_team_eval="W",
        away_team_eval_related=semi_2,
        label="Final",
    )
    return Match.objects.get(pk=final.pk)


class FirstStageKnockoutMixin:
    """
    One division, one stage ("Finals", the first) with no pools, two semi
    finals with teams and a kick-off, and a final between the semis' winners
    that has a date but no time.
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.division = factories.DivisionFactory.create(season__timezone="UTC")
        cls.finals = factories.StageFactory.create(
            division=cls.division, title="Finals", order=1
        )
        t1, t2, t3, t4 = factories.TeamFactory.create_batch(4, division=cls.division)
        cls.semi_1 = factories.MatchFactory.create(
            stage=cls.finals,
            home_team=t1,
            away_team=t4,
            round=1,
            datetime=KICK_OFF,
            label="Semi 1",
        )
        cls.semi_2 = factories.MatchFactory.create(
            stage=cls.finals,
            home_team=t2,
            away_team=t3,
            round=1,
            datetime=KICK_OFF,
            label="Semi 2",
        )
        cls.final = factories.MatchFactory.create(
            stage=cls.finals,
            home_team=None,
            away_team=None,
            home_team_eval="W",
            home_team_eval_related=cls.semi_1,
            away_team_eval="W",
            away_team_eval_related=cls.semi_2,
            round=2,
            label="Final",
            datetime=None,
            date=KICK_OFF.date(),
            time=None,
        )

    def decide_semis(self):
        """The home team of each semi final wins 4-3."""
        for semi in (self.semi_1, self.semi_2):
            semi.home_team_score = 4
            semi.away_team_score = 3
            semi.save()


class FirstStageKnockoutModelTests(FirstStageKnockoutMixin, TestCase):
    def setUp(self):
        super().setUp()
        # Each test reads the final afresh, with nothing remembered.
        self.final = Match.objects.get(pk=self.final.pk)

    def test_comes_after_still_raises(self):
        with self.assertRaises(Stage.DoesNotExist):
            self.finals.comes_after

    def test_teams_are_the_undecided_placeholder(self):
        later = later_stage_final()
        self.assertEqual(
            (later.get_home_team(), later.get_away_team()),
            ({"title": "Winner Semi 1"}, {"title": "Winner Semi 2"}),
        )
        # The same placeholder, a dict with a title and nothing else: no slug
        # to link and no club to flag.
        self.assertEqual(
            (self.final.get_home_team(), self.final.get_away_team()),
            ({"title": "Winner Semi 1"}, {"title": "Winner Semi 2"}),
        )

    def test_plain_teams_are_the_undecided_placeholder(self):
        later = later_stage_final()
        self.assertEqual(
            (later.get_home_team_plain(), later.get_away_team_plain()),
            ("Winner Semi 1", "Winner Semi 2"),
        )
        self.assertEqual(
            (self.final.get_home_team_plain(), self.final.get_away_team_plain()),
            ("Winner Semi 1", "Winner Semi 2"),
        )

    def test_eval_before_the_semis_are_played(self):
        # No team yet, as for the same final in a later stage.
        self.assertEqual(later_stage_final().eval(lazy=True), (None, None))
        self.assertEqual(self.final.eval(lazy=True), (None, None))

    def test_eval_after_the_semis_are_played(self):
        self.decide_semis()
        self.assertEqual(
            self.final.eval(lazy=True),
            (self.semi_1.home_team, self.semi_2.home_team),
        )

    def test_match_form(self):
        form = MatchEditForm(instance=self.final)
        self.assertEqual(
            (
                form.fields["home_team"].empty_label,
                form.fields["away_team"].empty_label,
            ),
            ("Winner Semi 1", "Winner Semi 2"),
        )


class FirstStagePositionTests(TestCase):
    """
    A place on the ladder of the stage before (P1, G1P2) in a division's first
    stage, as a draw saved before such places were refused may hold: there is
    no stage before, so the place is shown as written and no team fills it.
    """

    def test_position_on_the_stage_before(self):
        stage = factories.StageFactory.create(title="Finals", order=1)
        for formula in ("P1", "G1P2"):
            with self.subTest(formula=formula):
                match = factories.MatchFactory.create(
                    stage=stage, home_team=None, home_team_eval=formula
                )
                match = Match.objects.get(pk=match.pk)
                self.assertEqual(match.get_home_team(), {"title": formula})
                self.assertEqual(match.get_home_team_plain(), formula)
                home, away = match.eval(lazy=True)
                self.assertEqual((home, type(away)), (None, Team))


@freeze_time("2026-11-28 10:00 UTC")
class FirstStageKnockoutAdminTests(FirstStageKnockoutMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login(SuperUserFactory.create())

    def test_admin_home_before_the_semis(self):
        with freeze_time("2026-11-21 10:00 UTC"):
            self.get_check_200("admin:index")

    def test_admin_home_awaiting_the_semis(self):
        """The semis have kicked off: Awaiting Scores offers their day."""
        self.get_check_200("admin:index")
        self.assertResponseContains("Sat 28 Nov 2026")

    def test_admin_home_after_the_semis(self):
        """The final is ready for its teams: Progress Teams offers the stage."""
        self.decide_semis()
        self.get_check_200("admin:index")
        url = self.finals.url_names["progress"]
        self.assertResponseContains(
            f'<a href="{self.reverse(url.url_name, *url.args)}">Finals</a>'
        )

    def test_progress_page(self):
        self.decide_semis()
        url = self.finals.url_names["progress"]
        self.get_check_200(url.url_name, *url.args)

    def test_match_edit_page(self):
        url = self.final.url_names["edit"]
        self.get_check_200(url.url_name, *url.args)
        self.assertResponseContains("Winner Semi 1")

    def test_draw_wizard(self):
        """
        The draw wizard, drawing the same knockout again for the Finals stage:
        one draw format, a start date and two rounds.
        """
        draw_format = factories.DrawFormatFactory.create(
            name="Knockout", teams=4, text=KNOCKOUT
        )
        url = self.finals.url_names["build"]
        self.post(
            url.url_name,
            *url.args,
            data={
                "draw_generation_wizard-current_step": "0",
                "0-TOTAL_FORMS": "1",
                "0-INITIAL_FORMS": "1",
                "0-MIN_NUM_FORMS": "0",
                "0-MAX_NUM_FORMS": "1000",
                "0-0-start_date": "2026-11-29",
                "0-0-format": draw_format.pk,
                "0-0-rounds": "2",
                "0-0-offset": "",
            },
        )
        self.assert_http_200_ok()
        self.assertEqual(self.get_context("wizard")["steps"].current, "1")
        formset = self.get_context("form")
        final = formset.forms[-1]
        self.assertEqual(
            (
                final.instance.label,
                final.fields["home_team"].empty_label,
                final.fields["away_team"].empty_label,
            ),
            ("Final", "Winner Semi 1", "Winner Semi 2"),
        )

        data = {
            "draw_generation_wizard-current_step": "1",
            "1-TOTAL_FORMS": str(formset.total_form_count()),
            "1-INITIAL_FORMS": str(formset.initial_form_count()),
            "1-MIN_NUM_FORMS": "0",
            "1-MAX_NUM_FORMS": "1000",
        }
        for index, form in enumerate(formset.forms):
            for name in form.fields:
                value = form.initial.get(name)
                if isinstance(value, datetime.datetime):
                    value = value.date()
                data[f"1-{index}-{name}"] = "" if value is None else str(value)
            del data[f"1-{index}-DELETE"]
        self.post(url.url_name, *url.args, data=data)
        self.assert_http_302_found()
        drawn = self.finals.matches.exclude(
            pk__in=(self.semi_1.pk, self.semi_2.pk, self.final.pk)
        )
        self.assertEqual(
            sorted(drawn.values_list("label", "home_team_eval", "away_team_eval")),
            [("Final", "W", "W"), ("Semi 1", None, None), ("Semi 2", None, None)],
        )

    @patch(
        "tournamentcontrol.competition.utils.prince",
        return_value=b"%PDF-1.4 fake",
    )
    def test_stage_scorecards(self, prince):
        self.finals.matches_needing_printing.set([self.final])
        self.get(
            "admin:fixja:competition:season:division:stage:scorecards",
            self.division.season.competition_id,
            self.division.season_id,
            self.division.pk,
            self.finals.pk,
            "html",
        )
        self.assert_http_200_ok()
        self.assertResponseContains("Winner Semi 1")
        self.assertResponseContains("Winner Semi 2")


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class FirstStageKnockoutSiteTests(FirstStageKnockoutMixin, TestCase):
    def args(self):
        season = self.division.season
        return (season.competition.slug, season.slug, self.division.slug)

    def test_division_page(self):
        self.get_check_200("competition:division", *self.args())
        self.assertResponseContains("Winner Semi 1")
        self.assertResponseContains("Winner Semi 2")

    def test_match_page(self):
        # A match whose teams are not yet known has no page of its own.
        self.get("competition:match", *self.args(), self.final.pk)
        self.assert_http_410_gone()
