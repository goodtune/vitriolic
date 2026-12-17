"""
Each overlay template has a database default, so that a process still on the
release before ``0080_overlay_template`` added the column can go on creating
competitions, seasons, divisions and stages.
"""

from django.db import connection
from django.db.migrations.loader import MigrationLoader
from test_plus import TestCase

from tournamentcontrol.competition.models import Competition, Division, Season, Stage


class PreviousReleaseTests(TestCase):
    """
    The release before ``0080_overlay_template`` inserts these models without
    the column; the database supplies its default.
    """

    @classmethod
    def setUpTestData(cls):
        state = MigrationLoader(connection).project_state(
            ("competition", "0079_team_abbreviation")
        )
        old = state.apps.get_model
        cls.competition = old("competition", "Competition").objects.create(
            title="Old Cup", slug="old-cup"
        )
        cls.season = old("competition", "Season").objects.create(
            competition_id=cls.competition.pk, title="2026", slug="2026"
        )
        cls.division = old("competition", "Division").objects.create(
            season_id=cls.season.pk, title="Open", slug="open"
        )
        cls.stage = old("competition", "Stage").objects.create(
            division_id=cls.division.pk, title="Regular Season", slug="regular-season"
        )

    def stored(self, model, pk):
        return model.objects.values_list("overlay_template", flat=True).get(pk=pk)

    def test_competition_inserted_without_the_column_has_none(self):
        self.assertEqual(self.stored(Competition, self.competition.pk), "")

    def test_season_inserted_without_the_column_has_none(self):
        self.assertEqual(self.stored(Season, self.season.pk), "")

    def test_division_inserted_without_the_column_has_none(self):
        self.assertEqual(self.stored(Division, self.division.pk), "")

    def test_stage_inserted_without_the_column_has_none(self):
        self.assertEqual(self.stored(Stage, self.stage.pk), "")


class CurrentReleaseTests(TestCase):
    def test_competition_created_without_one_has_none(self):
        competition = Competition.objects.create(title="New Cup", slug="new-cup")
        self.assertEqual(
            Competition.objects.values_list("overlay_template", flat=True).get(
                pk=competition.pk
            ),
            "",
        )
