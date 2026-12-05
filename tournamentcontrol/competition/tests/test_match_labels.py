"""
How a match is labelled: by its label, else by its round. A match has no
``is_final``; templates used to test it, and the test was always empty
(issue #699).
"""

import re
from datetime import date, time
from pathlib import Path

from django.test import override_settings
from test_plus import TestCase

from touchtechnology.admin.tests.shells import per_shell
from touchtechnology.common.tests.factories import UserFactory
from tournamentcontrol.competition.tests import factories


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class PublicMatchLabelTests(TestCase):
    """
    The public pages show a match's label, else "Round N", whether or not the
    match is a knockout match.
    """

    @classmethod
    def setUpTestData(cls):
        cls.division = factories.DivisionFactory.create(title="Mixed Open")
        cls.stage = factories.StageFactory.create(division=cls.division)
        cls.round_match = factories.MatchFactory.create(
            stage=cls.stage, round=2, label=""
        )
        cls.knockout_match = factories.MatchFactory.create(
            stage=cls.stage, round=None, label="Semi 1"
        )

    def assertLabels(self):
        self.assertResponseContains('<td class="label">Round 2</td>')
        self.assertResponseContains('<td class="label">Semi 1</td>')

    def test_division(self):
        self.get_check_200(
            "competition:division",
            self.division.season.competition.slug,
            self.division.season.slug,
            self.division.slug,
        )
        self.assertLabels()

    def test_stage(self):
        self.get_check_200(
            "competition:stage",
            self.division.season.competition.slug,
            self.division.season.slug,
            self.division.slug,
            self.stage.slug,
        )
        self.assertLabels()

    def test_season_videos(self):
        self.round_match.videos = ["https://youtu.be/jNQXAC9IVRw"]
        self.round_match.save()
        self.get_check_200(
            "competition:season-videos",
            self.division.season.competition.slug,
            self.division.season.slug,
        )
        self.assertResponseContains('<td class="label">Round 2</td>')


@per_shell
class ScorecardLabelTests(TestCase):
    """
    A scorecard's heading names the division, then the pool, or else the label
    of a match outside a pool, such as a knockout match.
    """

    def setUp(self):
        super().setUp()
        self.superuser = UserFactory.create(is_staff=True, is_superuser=True)
        self.division = factories.DivisionFactory.create(title="Mixed Open")
        self.stage = factories.StageFactory.create(division=self.division)
        self.season = self.division.season

    def get_scorecard(self, **kwargs):
        match = factories.MatchFactory.create(stage=self.stage, **kwargs)
        self.stage.matches_needing_printing.set([match])
        with self.login(self.superuser):
            self.get_check_200(
                "admin:fixja:competition:season:division:stage:scorecards",
                self.season.competition.pk,
                self.season.pk,
                self.division.pk,
                self.stage.pk,
                "html",
            )

    def heading(self, text):
        return self.by_shell(
            workbook=f'<th colspan="3" class="division">{text}</th>',
            explorer=f'<th colspan="3">{text}</th>',
        )

    def test_pool(self):
        pool = factories.StageGroupFactory.create(stage=self.stage, title="Pool A")
        self.get_scorecard(stage_group=pool, label="Semi 1")
        self.assertResponseContains(self.heading("Mixed Open<br>Pool A"))

    def test_label_outside_pool(self):
        self.get_scorecard(round=None, label="Semi 1")
        self.assertResponseContains(self.heading("Mixed Open<br>Semi 1"))

    def test_no_label_outside_pool(self):
        self.get_scorecard(round=3, label="")
        self.assertResponseContains(self.heading("Mixed Open"))


class VisualScheduleLabelTests(TestCase):
    def test_match_data_has_no_is_final(self):
        superuser = UserFactory.create(is_staff=True, is_superuser=True)
        season = factories.SeasonFactory.create()
        factories.SeasonMatchTimeFactory.create(
            season=season, start=time(9), interval=30, count=4
        )
        factories.MatchFactory.create(
            date=date(2017, 2, 13), stage__division__season=season, round=4
        )
        with self.login(superuser):
            self.get_check_200(
                "admin:fixja:match-visual-schedule",
                season.competition_id,
                season.pk,
                "20170213",
            )
        self.assertResponseContains("round: 4,", html=False)
        self.assertResponseNotContains("is_final", html=False)


class NoMatchIsFinalInTemplatesTests(TestCase):
    def test_no_template_tests_match_is_final(self):
        """
        No template reads ``is_final`` from a match, which has no such
        attribute (only a draw format has).
        """
        templates = Path(__file__).resolve().parent.parent / "templates"
        dead = re.compile(r"\b(match|instance)\.is_final\b")
        self.assertEqual(
            [
                f"{path.relative_to(templates)}:{number}"
                for path in sorted(templates.rglob("*"))
                if path.is_file()
                for number, line in enumerate(
                    path.read_text(encoding="utf-8").splitlines(), 1
                )
                if dead.search(line)
            ],
            [],
        )
