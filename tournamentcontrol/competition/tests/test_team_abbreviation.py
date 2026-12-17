"""
A team's own abbreviation, which a scoreboard shows ahead of its club's: how
it is stored, and that a process still on the release before the column was
added can go on entering teams.
"""

from django.db import connection
from django.db.migrations.loader import MigrationLoader
from test_plus import TestCase

from tournamentcontrol.competition.models import Team
from tournamentcontrol.competition.tests import factories


class StorageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.division = factories.DivisionFactory.create()

    def stored(self, value):
        team = factories.TeamFactory.create(division=self.division, abbreviation=value)
        return Team.objects.values_list("abbreviation", flat=True).get(pk=team.pk)

    def test_value_is_stored_stripped_and_upper_case(self):
        self.assertEqual(self.stored(" ab "), "AB")

    def test_spaces_only_are_stored_as_not_set(self):
        self.assertEqual(self.stored("   "), "")

    def test_team_has_none_unless_given_one(self):
        team = factories.TeamFactory.create(division=self.division)
        self.assertEqual(
            Team.objects.values_list("abbreviation", flat=True).get(pk=team.pk), ""
        )


class PreviousReleaseTests(TestCase):
    """
    The release before ``0079_team_abbreviation`` inserts teams without the
    column; the database supplies its default.
    """

    def test_team_inserted_without_the_column_has_none(self):
        state = MigrationLoader(connection).project_state(
            ("competition", "0078_matchevent")
        )
        OldTeam = state.apps.get_model("competition", "Team")
        old = OldTeam.objects.create(title="The Rebounders", slug="the-rebounders")
        self.assertEqual(
            Team.objects.values_list("abbreviation", flat=True).get(pk=old.pk), ""
        )
