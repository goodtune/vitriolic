"""
What the public MCP tools tell of a disabled competition, a disabled season
and a draft division: nothing to the public, and the same as the public site
to those who may preview it (``tournamentcontrol.competition.query``).

Hiding the competition or the season hides the division under test as well,
so each tool is asked whether it tells of that division (its team, its
match, its ladder) under each of the three switches.
"""

from types import SimpleNamespace

from django.contrib.auth.models import AnonymousUser
from freezegun import freeze_time
from guardian.shortcuts import assign_perm

from tournamentcontrol.competition import mcp
from tournamentcontrol.competition.models import Competition, Division, Season, Stage
from tournamentcontrol.competition.tests import factories
from tournamentcontrol.competition.tests.test_public_visibility import (
    PREVIEWERS,
    USERS,
    VisibilityFixture,
)

# The division under test's match is on 8 October 2026.
BEFORE = "2026-10-01 12:00:00"
AFTER = "2026-10-15 12:00:00"
KINDS = ("competition", "season", "division")


def ids(items, key=None):
    return {(item[key] if key else item)["id"] for item in items}


class MCPVisibilityTests(VisibilityFixture):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        Stage.objects.filter(pk=cls.stage.pk).update(keep_ladder=True)
        # Each user follows the team of the division under test, for whoami.
        for user in cls.users.values():
            person = factories.PersonFactory.create(user=user, club=cls.club)
            factories.TeamAssociationFactory.create(team=cls.team, person=person)

    def toolset(self, user):
        user = AnonymousUser() if user == "anonymous" else self.users[user]
        return mcp.CompetitionToolset(request=SimpleNamespace(user=user))

    def hide(self, kind):
        if kind == "competition":
            Competition.objects.filter(pk=self.competition.pk).update(enabled=False)
        else:
            super().hide(kind)

    def reveal(self):
        Competition.objects.filter(pk=self.competition.pk).update(enabled=True)
        Season.objects.filter(pk=self.season.pk).update(enabled=True)
        Division.objects.filter(pk=self.division.pk).update(draft=False)

    def event_tells(self, events):
        # The season has one match in each division: two tell of both.
        return [
            event["match_count"]
            for event in events["events"]
            if event["season"]["id"] == self.season.pk
        ] == [2]

    # Each tool, and whether what it answers tells of the division under test.
    def probes(self):
        season, team, match = self.season.pk, self.team.pk, self.match.pk
        return {
            "upcoming_events": lambda t: self.event_tells(
                freeze_time(BEFORE)(t.upcoming_events)()
            ),
            "recent_events": lambda t: self.event_tells(
                freeze_time(AFTER)(t.recent_events)()
            ),
            "search": lambda t: team in ids(t.search("Dragons")["teams"], "team"),
            "get_season": lambda t: (
                self.division.pk in ids(t.get_season(season).get("divisions", []))
            ),
            "list_teams": lambda t: (
                team in ids(t.list_teams(season_id=season)["teams"], "team")
            ),
            "get_team": lambda t: "error" not in t.get_team(team),
            "list_matches": lambda t: (
                match in ids(t.list_matches(season_id=season)["matches"])
            ),
            "count_matches": lambda t: t.count_matches(season_id=season)["count"] == 2,
            "get_match": lambda t: "error" not in t.get_match(match),
            "get_ladder": lambda t: (
                "error" not in t.get_ladder(division_id=self.division.pk)
            ),
            "whoami": lambda t: team in ids(t.whoami().get("teams", []), "team"),
        }

    def test_every_tool_tells_of_a_public_division(self):
        for tool, tells in self.probes().items():
            for user in USERS:
                if tool == "whoami" and user == "anonymous":
                    continue
                with self.subTest(tool=tool, user=user):
                    self.assertEqual(tells(self.toolset(user)), True)

    def test_every_tool_leaves_out_what_is_hidden(self):
        for kind in KINDS:
            self.hide(kind)
            for tool, tells in self.probes().items():
                for user in USERS:
                    with self.subTest(hidden=kind, tool=tool, user=user):
                        self.assertEqual(
                            tells(self.toolset(user)),
                            user in PREVIEWERS.get(kind, ()),
                        )
            self.reveal()

    def test_object_permission_lets_staff_preview_that_division_only(self):
        editor = factories.UserFactory.create(is_staff=True)
        assign_perm("competition.change_division", editor, self.division)
        other = factories.DivisionFactory.create(season=self.season, draft=True)
        self.hide("division")
        toolset = mcp.CompetitionToolset(request=SimpleNamespace(user=editor))
        divisions = ids(toolset.get_season(self.season.pk)["divisions"])
        self.assertEqual({self.division.pk, other.pk} & divisions, {self.division.pk})
        self.assertEqual("error" in toolset.get_match(self.match.pk), False)

    def test_without_a_request_only_the_public_is_told(self):
        self.hide("division")
        toolset = mcp.CompetitionToolset()
        self.assertEqual("error" in toolset.get_match(self.match.pk), True)
