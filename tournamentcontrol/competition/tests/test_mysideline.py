"""
Tests for the MySideline provider and the upstream synchronisation.

The HTTP boundary is replaced with an in-memory ``requests.Session`` stand-in
that serves either captured fixtures (for the parsing tests) or responses
generated from a small mutable model of the remote dataset (for the
reconciliation tests), so that nothing here depends on the live site.
"""

import json
from datetime import datetime
from io import StringIO
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import requests
from dateutil.rrule import DAILY
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError
from django.forms.models import model_to_dict
from freezegun import freeze_time
from mcp.server.mcpserver.exceptions import ToolError
from test_plus import TestCase

from touchtechnology.admin.tests.shells import by_shell
from touchtechnology.common.tests.caches import WarmCachesMixin
from touchtechnology.common.tests.factories import UserFactory
from tournamentcontrol.competition.forms import (
    CompetitionForm,
    DivisionForm,
    SeasonForm,
    TeamForm,
)
from tournamentcontrol.competition.mcp import admin as mcp_admin
from tournamentcontrol.competition.models import (
    Division,
    Ground,
    LadderSummary,
    Match,
    MatchEvent,
    Stage,
    StageGroup,
    Team,
    Venue,
    upstream_renamed,
)
from tournamentcontrol.competition.tasks import (
    synchronise_upstream,
    synchronise_upstream_season,
)
from tournamentcontrol.competition.tests import factories
from tournamentcontrol.competition.tests.upstream import (
    CCHA_MENS_URL,
    CCHA_URL,
    STATE_CUP_SEASON_URL,
    STATE_CUP_URL,
    FakeResponse,
    FakeSession,
    fixture,
    rsc_line,
    state_cup_session,
)
from tournamentcontrol.competition.upstream import (
    UpstreamResponseError,
    UpstreamTransportError,
    UpstreamURLError,
)
from tournamentcontrol.competition.upstream.backends.mysideline import (
    GRAPHQL_ENDPOINT,
    MySidelineClient,
    MySidelineURL,
)
from tournamentcontrol.competition.upstream.sync import (
    FINALS_STAGE_TITLE,
    REGULAR_STAGE_TITLE,
    apply_snapshot,
    synchronise_all,
    synchronise_season,
)
from tournamentcontrol.competition.upstream.types import (
    ROUND_REGULAR,
    RemoteCompetition,
    RemoteMatch,
    RemoteTeam,
)

ASSOCIATION_URL = "https://tfa.mysideline.com.au/competitions/association/6338"
SEASON_URL = ASSOCIATION_URL + "?season=2026"
SYDNEY = ZoneInfo("Australia/Sydney")


def upstream_url_input(value):
    """The MySideline link field of the competition and season forms."""
    return by_shell(
        workbook=(
            f'<input type="url" name="upstream_url" value="{value}" maxlength="1024" '
            'class="wb-input" aria-describedby="id_upstream_url_help" '
            'id="id_upstream_url">'
        ),
        explorer=(
            f'<input type="url" name="upstream_url" value="{value}" maxlength="1024" '
            'aria-describedby="id_upstream_url_helptext" id="id_upstream_url">'
        ),
    )


class RemoteWorld:
    """
    A small mutable model of what MySideline publishes for an association,
    rendered into the same response shapes the real service produces.
    """

    VENUE = {
        "_id": 230,
        "name": "Garnet Adcock Memorial Park",
        "venueTimezone": "Australia/Sydney",
    }
    ADDRESS = {"lat": -33.42895924, "lng": 151.3261477}

    LADDER_TEMPLATE = {
        "name": "TFA Standard Ladder",
        "pointsWin": 3,
        "pointsDraw": 2,
        "pointsLoss": 1,
        "pointsBye": 3,
        "pointsFF": 3,
        "defaultScoreFFReceived": 5,
        "ffCountAsPlayed": True,
    }

    def __init__(self):
        self.competitions = []

    def add_competition(
        self, id, name, season=2026, season_tag=2, is_active=True, ladder=None
    ):
        competition = {
            "_id": id,
            "name": name,
            "season": season,
            "seasonTag": season_tag,
            "isActive": is_active,
            "teams": [],
            "matches": [],
            "laddertemplate": dict(self.LADDER_TEMPLATE, **(ladder or {})),
        }
        self.competitions.append(competition)
        return competition

    def competition(self, id):
        return next(c for c in self.competitions if c["_id"] == id)

    def add_team(self, competition_id, id, name, pool=None):
        team = {"_id": id, "name": name, "pool": pool}
        self.competition(competition_id)["teams"].append(team)
        return team

    def team(self, competition_id, id):
        return next(
            t for t in self.competition(competition_id)["teams"] if t["_id"] == id
        )

    def add_match(
        self,
        competition_id,
        id,
        round_number,
        home,
        away,
        when,
        status="pre-game",
        scores=(0, 0),
        round_type="Regular",
        round_name=None,
        field="1",
        is_bye=False,
        is_tba=False,
        forfeiting=None,
        venue=True,
    ):
        match = {
            "_id": id,
            "status": status,
            "dateTime": int(when.timestamp() * 1000) if when else None,
            "round": {
                "number": round_number,
                "type": round_type,
                "displayName": round_name or f"Round {round_number}",
            },
            "homeTeam": self._team_ref(competition_id, home),
            "awayTeam": self._team_ref(competition_id, away),
            "scores": {"homeTeam": scores[0], "awayTeam": scores[1]},
            "meta": {
                "isTba": is_tba,
                "isBye": is_bye,
                "fieldNo": field,
                "forfeitingTeam": (
                    self._team_ref(competition_id, forfeiting) if forfeiting else None
                ),
            },
            "venue": dict(self.VENUE) if venue else None,
            "fullVenue": {"address": dict(self.ADDRESS)} if venue else None,
        }
        self.competition(competition_id)["matches"].append(match)
        return match

    def match(self, competition_id, id):
        return next(
            m for m in self.competition(competition_id)["matches"] if m["_id"] == id
        )

    def _team_ref(self, competition_id, team_id):
        if team_id is None:
            return {"_id": None, "name": None}
        team = self.team(competition_id, team_id)
        return {"_id": team["_id"], "name": team["name"]}

    # -- rendering ---------------------------------------------------------

    def association_rsc(self):
        listing = [
            {
                "_id": c["_id"],
                "name": c["name"],
                "season": c["season"],
                "seasonTag": c["seasonTag"],
                "isActive": c["isActive"],
                "teams": [{"_id": t["_id"], "name": t["name"]} for t in c["teams"]],
            }
            for c in self.competitions
        ]
        payload = ["$", "$L13", None, {"data": {"competitions": listing}}]
        return f'1:"$Sreact.fragment"\n7:{json.dumps(payload)}\n'

    def graphql(self, body):
        query = body["query"]
        variables = body["variables"]
        competition = self.competition(variables["competitionId"])
        if "competitionMatches" in query:
            return {"data": {"competitionMatches": competition["matches"]}}
        return {
            "data": {
                "teams": [
                    {"_id": t["_id"], "name": t["name"]} for t in competition["teams"]
                ],
                "competitionLadder": {
                    "teams": [
                        {"_id": t["_id"], "name": t["name"], "pool": t["pool"]}
                        for t in competition["teams"]
                    ]
                },
            }
        }

    def competition_rsc(self, url):
        competition = self.competition(int(url.rsplit("/", 1)[1]))
        return rsc_line(
            {
                "data": {
                    "competition": {
                        "_id": competition["_id"],
                        "laddertemplate": competition["laddertemplate"],
                    }
                }
            }
        )

    def install(self, session):
        session.handlers[ASSOCIATION_URL] = lambda method, url, kwargs: FakeResponse(
            text=self.association_rsc(), content_type="text/x-component"
        )
        session.handlers[GRAPHQL_ENDPOINT] = lambda method, url, kwargs: FakeResponse(
            text=json.dumps(self.graphql(kwargs["json"]))
        )
        session.default = lambda method, url, kwargs: FakeResponse(
            text=self.competition_rsc(url), content_type="text/x-component"
        )


def sydney(*args):
    return datetime(*args, tzinfo=SYDNEY)


class URLTests(TestCase):
    def test_association_url(self):
        url = MySidelineURL(
            "https://tfa.mysideline.com.au/competitions/association/6338/"
        )
        self.assertEqual(url.association_id, 6338)
        self.assertEqual(url.competition_id, None)
        self.assertEqual(url.national_id, "TFA")
        self.assertEqual(url.canonical, ASSOCIATION_URL)

    def test_competition_url(self):
        url = MySidelineURL(
            "https://tfa.mysideline.com.au/competitions/69295321?type=competition"
        )
        self.assertEqual(url.competition_id, 69295321)
        self.assertEqual(url.association_id, None)
        self.assertEqual(
            url.competition_url(1), "https://tfa.mysideline.com.au/competitions/1"
        )

    def test_invalid_urls(self):
        for url in (
            "https://example.com/competitions/association/6338",
            "https://tfa.mysideline.com.au/register",
            "tfa.mysideline.com.au/competitions/association/6338",
        ):
            with self.assertRaises(UpstreamURLError):
                MySidelineURL(url)


class ClientTests(TestCase):
    """Parsing of captured MySideline responses."""

    def setUp(self):
        super().setUp()
        self.session = FakeSession()
        self.client = MySidelineClient(session=self.session)
        self.url = MySidelineURL(ASSOCIATION_URL)

    def install_association(self, name, content_type):
        text = fixture(name)
        self.session.handlers[ASSOCIATION_URL] = lambda m, u, k: FakeResponse(
            text=text, content_type=content_type
        )

    def install_competition(self, competition_id):
        teams = fixture(f"competition_{competition_id}_teams.json")
        matches = fixture(f"competition_{competition_id}_matches.json")

        def handler(method, url, kwargs):
            if "competitionMatches" in kwargs["json"]["query"]:
                return FakeResponse(text=matches)
            return FakeResponse(text=teams)

        self.session.handlers[GRAPHQL_ENDPOINT] = handler

    def test_user_agent_and_rsc_header(self):
        self.install_association("association_6338.rsc", "text/x-component")
        self.client.get_association(self.url)
        self.assertEqual(
            self.session.headers["User-Agent"].startswith("vitriolic"), True
        )
        method, url, kwargs = self.session.calls[0]
        self.assertEqual(kwargs["headers"]["RSC"], "1")
        self.assertEqual(kwargs["timeout"], (5, 30))

    def test_association_from_rsc_payload(self):
        self.install_association("association_6338.rsc", "text/x-component")
        association = self.client.get_association(self.url)
        self.assertEqual(association.id, 6338)
        self.assertEqual(len(association.competitions), 18)
        u14 = next(c for c in association.competitions if c.id == 69295321)
        self.assertEqual(u14.name, "Born 2014 & 2013 u14 Boys")
        self.assertEqual(u14.season, 2026)
        self.assertEqual(u14.season_tag, 2)
        self.assertEqual(u14.is_active, True)

    def test_association_from_html_fallback(self):
        self.install_association("association_6338.html", "text/html; charset=utf-8")
        association = self.client.get_association(self.url)
        self.assertEqual(
            [c.id for c in association.competitions],
            [
                54622226,
                63613539,
                67513269,
                67513419,
                67513507,
                67513699,
                67513771,
                67513844,
                69295173,
                69295205,
                69295321,
                69295488,
                69295530,
                69295685,
                69295798,
                69295839,
                69295939,
                70466374,
            ],
        )

    def test_association_without_listing_is_an_error(self):
        self.session.handlers[ASSOCIATION_URL] = lambda m, u, k: FakeResponse(
            text='0:{"nothing":true}\n', content_type="text/x-component"
        )
        with self.assertRaises(UpstreamResponseError):
            self.client.get_association(self.url)

    def test_association_http_error(self):
        self.session.handlers[ASSOCIATION_URL] = lambda m, u, k: FakeResponse(
            status_code=503, text="", content_type="text/html"
        )
        with self.assertRaises(UpstreamTransportError):
            self.client.get_association(self.url)

    def test_connection_failure(self):
        self.session.exception = requests.ConnectionError("boom")
        with self.assertRaises(UpstreamTransportError):
            self.client.get_association(self.url)

    def test_pooled_competition(self):
        self.install_competition(66474844)
        competition = self.client.get_competition(66474844, "9/10 Girls", 2026, "TFA")
        self.assertEqual(competition.pools, ("Pool A", "Pool B"))
        self.assertEqual(len(competition.teams), 8)
        self.assertEqual(competition.team_pool["68697946"], "Pool A")
        self.assertEqual(len(competition.matches), 19)
        grand_final = next(
            m for m in competition.matches if m.round_name == "Grand Final"
        )
        self.assertEqual(grand_final.is_final_round, True)
        self.assertEqual(grand_final.has_result, True)
        self.assertEqual((grand_final.home_score, grand_final.away_score), (3, 2))
        self.assertEqual(grand_final.home_team_id, "68697946")
        self.assertEqual(grand_final.field, "4")
        self.assertEqual(grand_final.venue.name, "Adcock Park")
        self.assertEqual(grand_final.venue.timezone, "Australia/Sydney")
        self.assertEqual(
            grand_final.start, datetime(2026, 5, 1, 4, 25, tzinfo=ZoneInfo("UTC"))
        )

    def test_byes_and_tba_finals(self):
        self.install_competition(69295173)
        competition = self.client.get_competition(69295173, "u16 Boys", 2026, "TFA")
        byes = [m for m in competition.matches if m.is_bye]
        self.assertEqual(len(byes), 11)
        played_bye = next(m for m in byes if m.status == "final")
        self.assertEqual(played_bye.has_result, False)
        self.assertEqual(played_bye.away_team_id, None)
        tba = [m for m in competition.matches if m.is_tba]
        self.assertEqual(len(tba), 3)
        self.assertEqual({m.home_team_id for m in tba}, {None})
        self.assertEqual({m.round_type for m in tba}, {"Final"})

    def test_forfeits(self):
        self.install_competition(67513269)
        competition = self.client.get_competition(67513269, "Mixed", 2026, "TFA")
        forfeits = [m for m in competition.matches if m.is_forfeit]
        self.assertEqual(len(forfeits), 2)
        self.assertEqual({m.forfeiting_team_id for m in forfeits}, {"67727471"})
        self.assertEqual({m.has_result for m in forfeits}, {False})

    def test_ladder_template_from_competition_page(self):
        text = fixture("competition_65396575.rsc")
        self.session.handlers["https://tfa.mysideline.com.au/competitions/65396575"] = (
            lambda m, u, k: FakeResponse(text=text, content_type="text/x-component")
        )
        template = self.client.get_ladder_template(self.url, 65396575)
        self.assertEqual(template.name, "Events Ladder - NSWTA")
        self.assertEqual(
            (template.points_win, template.points_draw, template.points_loss),
            (4, 2, 0),
        )
        self.assertEqual(template.points_bye, 0)
        self.assertEqual(template.points_forfeit_for, 4)
        self.assertEqual(template.forfeit_score, 5)
        self.assertEqual(template.forfeit_counts_as_played, True)
        self.assertEqual(template.points_formula, "4*win + 2*draw + 4*forfeit_for")

    def test_ladder_template_missing_is_a_response_error(self):
        self.session.handlers["https://tfa.mysideline.com.au/competitions/1"] = (
            lambda m, u, k: FakeResponse(
                text='0:{"data":{"competition":{"_id":1}}}\n',
                content_type="text/x-component",
            )
        )
        with self.assertRaises(UpstreamResponseError):
            self.client.get_ladder_template(self.url, 1)

    def test_graphql_errors_are_response_errors(self):
        self.session.handlers[GRAPHQL_ENDPOINT] = lambda m, u, k: FakeResponse(
            text=json.dumps({"errors": [{"message": "Cannot query field"}]})
        )
        with self.assertRaises(UpstreamResponseError):
            self.client.get_competition(1, "x", 2026, "TFA")

    def test_malformed_graphql_payloads(self):
        for text in ("<html>", "[]", '{"data": {"teams": {}}}'):
            self.session.handlers[GRAPHQL_ENDPOINT] = lambda m, u, k, t=text: (
                FakeResponse(text=t)
            )
            with self.assertRaises(UpstreamResponseError):
                self.client.get_competition(1, "x", 2026, "TFA")

    def test_malformed_match_entries(self):
        def handler(method, url, kwargs):
            if "competitionMatches" in kwargs["json"]["query"]:
                return FakeResponse(
                    text=json.dumps(
                        {"data": {"competitionMatches": [{"status": "final"}]}}
                    )
                )
            return FakeResponse(text=json.dumps({"data": {"teams": []}}))

        self.session.handlers[GRAPHQL_ENDPOINT] = handler
        with self.assertRaises(UpstreamResponseError):
            self.client.get_competition(1, "x", 2026, "TFA")


class SyncTestCase(TestCase):
    def setUp(self):
        super().setUp()
        self.season = factories.SeasonFactory.create(
            title="2026",
            timezone=SYDNEY,
            competition__upstream_url=ASSOCIATION_URL,
            upstream_url=SEASON_URL,
        )
        self.remote = RemoteWorld()
        self.session = FakeSession()
        self.remote.install(self.session)
        # Not ``self.client``, which is the Django test client used by the
        # tests which exercise the admin.
        self.mysideline = MySidelineClient(session=self.session)

    def sync(self):
        return synchronise_season(self.season, self.mysideline)

    def populate(self):
        """One un-pooled division with two rounds and one pooled division."""
        self.remote.add_competition(100, "Mens Div 1")
        self.remote.add_team(100, 1, "Sharks")
        self.remote.add_team(100, 2, "Dolphins")
        self.remote.add_team(100, 3, "Whales")
        self.remote.add_match(
            100, 1001, 1, 1, 2, sydney(2026, 9, 5, 18, 0), "final", (7, 3), field="1"
        )
        self.remote.add_match(
            100,
            1002,
            1,
            3,
            None,
            sydney(2026, 9, 5, 18, 0),
            "final",
            is_bye=True,
            field=None,
        )
        self.remote.add_match(100, 1003, 2, 2, 3, sydney(2026, 9, 12, 18, 0), field="2")
        self.remote.add_match(
            100, 1004, 2, None, 1, sydney(2026, 9, 12, 18, 0), is_bye=True, field=None
        )
        self.remote.add_match(
            100,
            1005,
            1,
            None,
            None,
            sydney(2026, 9, 19, 18, 0),
            round_type="Final",
            round_name="Grand Final",
            is_tba=True,
            field=None,
        )

        self.remote.add_competition(200, "Womens Div 1")
        self.remote.add_team(200, 11, "Reds", pool="Pool A")
        self.remote.add_team(200, 12, "Blues", pool="Pool A")
        self.remote.add_team(200, 13, "Greens", pool="Pool B")
        self.remote.add_team(200, 14, "Golds", pool="Pool B")
        self.remote.add_match(
            200, 2001, 1, 11, 12, sydney(2026, 9, 5, 19, 0), "final", (5, 5)
        )
        self.remote.add_match(
            200, 2002, 1, 13, 14, sydney(2026, 9, 5, 19, 0), "final", (2, 1)
        )
        self.remote.add_match(200, 2003, 2, 11, 13, sydney(2026, 9, 12, 19, 0))


class InitialImportTests(SyncTestCase):
    def test_structure(self):
        result = self.populate() or self.sync()

        self.assertEqual(result.created["division"], 2)
        self.assertEqual(result.created["team"], 7)
        self.assertEqual(result.created["match"], 8)
        self.assertEqual(result.created["stagegroup"], 2)
        self.assertEqual(result.created["venue"], 1)
        self.assertEqual(result.created["ground"], 2)
        self.assertEqual(result.updated, {})
        self.assertEqual(result.deleted, {})
        self.assertEqual(result.warnings, [])

        mens = self.season.divisions.get(upstream_id="mysideline:100")
        self.assertEqual(mens.title, "Mens Div 1")
        self.assertEqual(mens.slug, "mens-div-1")
        self.assertEqual(mens.order, 1)
        self.assertEqual(
            mens.points_formula, "3*win + 2*draw + 1*loss + 3*bye + 3*forfeit_for"
        )
        self.assertEqual(
            list(mens.stages.values_list("title", "order", "keep_ladder")),
            [(REGULAR_STAGE_TITLE, 1, True), (FINALS_STAGE_TITLE, 2, False)],
        )
        self.assertEqual(
            list(mens.teams.values_list("upstream_id", "title", "order")),
            [
                ("mysideline:1", "Sharks", 1),
                ("mysideline:2", "Dolphins", 2),
                ("mysideline:3", "Whales", 3),
            ],
        )

        womens = self.season.divisions.get(upstream_id="mysideline:200")
        self.assertEqual(womens.order, 2)
        self.assertEqual(
            list(womens.stages.values_list("title", flat=True)), [REGULAR_STAGE_TITLE]
        )
        regular = womens.stages.get()
        self.assertEqual(
            list(regular.pools.values_list("title", "order")),
            [("Pool A", 1), ("Pool B", 2)],
        )
        self.assertEqual(
            {t.title: t.stage_group.title for t in womens.teams.all()},
            {
                "Reds": "Pool A",
                "Blues": "Pool A",
                "Greens": "Pool B",
                "Golds": "Pool B",
            },
        )

    def test_matches(self):
        self.populate()
        self.sync()

        played = Match.objects.get(upstream_id="mysideline:1001")
        self.assertEqual(played.stage.title, REGULAR_STAGE_TITLE)
        self.assertEqual(played.round, 1)
        self.assertEqual(played.label, None)
        self.assertEqual(played.home_team.title, "Sharks")
        self.assertEqual(played.away_team.title, "Dolphins")
        self.assertEqual((played.home_team_score, played.away_team_score), (7, 3))
        self.assertEqual(played.datetime, sydney(2026, 9, 5, 18, 0))
        self.assertEqual(played.date, sydney(2026, 9, 5, 18, 0).date())
        self.assertEqual(played.time, sydney(2026, 9, 5, 18, 0).time())
        self.assertEqual(played.play_at.title, "Field 1")
        self.assertEqual(
            played.play_at.ground.venue.title, "Garnet Adcock Memorial Park"
        )
        self.assertEqual(played.play_at.ground.venue.timezone, SYDNEY)
        self.assertEqual(
            played.play_at.ground.venue.latlng, "-33.42895924,151.3261477,15"
        )
        self.assertEqual(played.is_bye, False)
        self.assertEqual(played.is_forfeit, False)

        unplayed = Match.objects.get(upstream_id="mysideline:1003")
        self.assertEqual(
            (unplayed.home_team_score, unplayed.away_team_score), (None, None)
        )
        self.assertEqual(unplayed.round, 2)
        self.assertEqual(unplayed.play_at.title, "Field 2")

        bye = Match.objects.get(upstream_id="mysideline:1002")
        self.assertEqual(bye.is_bye, True)
        self.assertEqual(bye.bye_processed, True)
        self.assertEqual(bye.home_team.title, "Whales")
        self.assertEqual(bye.away_team, None)
        self.assertEqual(bye.play_at.title, "Garnet Adcock Memorial Park")
        future_bye = Match.objects.get(upstream_id="mysideline:1004")
        self.assertEqual(future_bye.bye_processed, False)

        final = Match.objects.get(upstream_id="mysideline:1005")
        self.assertEqual(final.stage.title, FINALS_STAGE_TITLE)
        self.assertEqual(final.label, "Grand Final")
        self.assertEqual((final.home_team, final.away_team), (None, None))
        self.assertEqual(final.home_team_undecided.label, "TBA")
        self.assertEqual(final.away_team_undecided.label, "TBA")
        self.assertEqual(final.get_home_team_plain(), "TBA")

        # Matches within a pool are attached to it, cross-pool matches are not.
        self.assertEqual(
            Match.objects.get(upstream_id="mysideline:2001").stage_group.title, "Pool A"
        )
        self.assertEqual(
            Match.objects.get(upstream_id="mysideline:2002").stage_group.title, "Pool B"
        )
        self.assertEqual(
            Match.objects.get(upstream_id="mysideline:2003").stage_group, None
        )

    def test_ladder(self):
        self.populate()
        self.sync()
        mens = self.season.divisions.get(upstream_id="mysideline:100")
        summary = {
            row.team.title: (row.played, row.win, row.loss, row.bye, int(row.points))
            for row in LadderSummary.objects.filter(stage__division=mens)
        }
        self.assertEqual(
            summary,
            {
                "Sharks": (1, 1, 0, 0, 3),
                "Dolphins": (1, 0, 1, 0, 1),
                "Whales": (1, 0, 0, 1, 3),
            },
        )

    def test_repeat_is_idempotent(self):
        self.populate()
        self.sync()
        snapshot = list(Match.objects.values_list("pk", "datetime", "home_team_score"))
        result = self.sync()
        self.assertEqual(result.created, {})
        self.assertEqual(result.updated, {})
        self.assertEqual(result.deleted, {})
        self.assertEqual(result.detached, {})
        self.assertEqual(
            list(Match.objects.values_list("pk", "datetime", "home_team_score")),
            snapshot,
        )
        self.assertEqual(Division.objects.count(), 2)
        self.assertEqual(Team.objects.count(), 7)
        self.assertEqual(Match.objects.count(), 8)
        self.assertEqual(Venue.objects.count(), 1)
        self.assertEqual(Ground.objects.count(), 2)

    def test_ladder_template_seeds_new_division(self):
        self.remote.add_competition(
            300, "Cup", ladder={"pointsWin": 4, "pointsLoss": 0, "pointsBye": 0}
        )
        self.populate()
        self.sync()
        cup = self.season.divisions.get(upstream_id="mysideline:300")
        self.assertEqual(cup.points_formula, "4*win + 2*draw + 3*forfeit_for")
        self.assertEqual(cup.forfeit_for_score, 5)

        # Later changes to the template do not overwrite local configuration.
        self.remote.competition(300)["laddertemplate"]["pointsWin"] = 10
        self.sync()
        cup.refresh_from_db()
        self.assertEqual(cup.points_formula, "4*win + 2*draw + 3*forfeit_for")

    def test_unreadable_ladder_template_falls_back_to_default(self):
        self.populate()
        self.session.default = lambda m, u, k: FakeResponse(
            text="0:{}\n", content_type="text/x-component"
        )
        result = self.sync()
        self.assertEqual(result.created["division"], 2)
        self.assertEqual(
            self.season.divisions.get(upstream_id="mysideline:100").points_formula,
            "3*win + 2*draw + 1*loss + 3*bye + 3*forfeit_for",
        )

    def test_adopts_existing_division_and_teams_by_title(self):
        division = factories.DivisionFactory.create(
            season=self.season, title="Mens Div 1", points_formula="4*win"
        )
        team = factories.TeamFactory.create(division=division, title="sharks")
        self.populate()
        self.sync()
        division.refresh_from_db()
        team.refresh_from_db()
        self.assertEqual(division.upstream_id, "mysideline:100")
        self.assertEqual(division.points_formula, "4*win")
        self.assertEqual(team.upstream_id, "mysideline:1")
        self.assertEqual(team.title, "Sharks")
        self.assertEqual(Division.objects.count(), 2)

    def test_reuses_existing_venue_and_ground(self):
        venue = factories.VenueFactory.create(
            season=self.season, title="garnet adcock memorial park"
        )
        ground = factories.GroundFactory.create(venue=venue, title="field 1")
        self.populate()
        self.sync()
        self.assertEqual(
            Match.objects.get(upstream_id="mysideline:1001").play_at_id, ground.pk
        )
        self.assertEqual(Venue.objects.count(), 1)
        self.assertEqual(Ground.objects.count(), 2)

    def test_venue_timezone_drives_local_date_and_time(self):
        self.remote.VENUE = dict(self.remote.VENUE, venueTimezone="Australia/Perth")
        self.populate()
        self.sync()
        match = Match.objects.get(upstream_id="mysideline:1001")
        self.assertEqual(match.datetime, sydney(2026, 9, 5, 18, 0))
        self.assertEqual(match.time, datetime(2026, 9, 5, 16, 0).time())
        self.assertEqual(
            match.play_at.ground.venue.timezone, ZoneInfo("Australia/Perth")
        )


class IncrementalSyncTests(SyncTestCase):
    def setUp(self):
        super().setUp()
        self.populate()
        self.sync()

    def test_add_division_team_and_match(self):
        self.remote.add_competition(300, "Mixed")
        self.remote.add_team(300, 31, "Purples")
        self.remote.add_team(100, 4, "Orcas")
        self.remote.add_match(100, 1006, 3, 4, 1, sydney(2026, 9, 26, 18, 0))
        result = self.sync()
        self.assertEqual(
            result.created, {"division": 1, "stage": 1, "team": 2, "match": 1}
        )
        self.assertEqual(result.updated, {})
        self.assertEqual(
            self.season.divisions.get(upstream_id="mysideline:300").order, 3
        )
        orcas = Team.objects.get(upstream_id="mysideline:4")
        self.assertEqual(
            (orcas.division.upstream_id, orcas.order), ("mysideline:100", 4)
        )
        self.assertEqual(
            Match.objects.get(upstream_id="mysideline:1006").home_team, orcas
        )

    def test_update_result(self):
        pk = Match.objects.get(upstream_id="mysideline:1003").pk
        self.remote.match(100, 1003).update(
            status="final", scores={"homeTeam": 4, "awayTeam": 9}
        )
        result = self.sync()
        self.assertEqual(result.updated, {"match": 1})
        match = Match.objects.get(pk=pk)
        self.assertEqual((match.home_team_score, match.away_team_score), (4, 9))
        self.assertEqual(
            LadderSummary.objects.get(
                stage__division__upstream_id="mysideline:100", team__title="Whales"
            ).win,
            1,
        )

    def test_change_result(self):
        self.remote.match(100, 1001)["scores"] = {"homeTeam": 7, "awayTeam": 8}
        self.sync()
        match = Match.objects.get(upstream_id="mysideline:1001")
        self.assertEqual((match.home_team_score, match.away_team_score), (7, 8))
        self.assertEqual(
            LadderSummary.objects.get(
                stage__division__upstream_id="mysideline:100", team__title="Dolphins"
            ).win,
            1,
        )

    def test_result_withdrawn(self):
        self.remote.match(100, 1001).update(
            status="pre-game", scores={"homeTeam": 0, "awayTeam": 0}
        )
        self.sync()
        match = Match.objects.get(upstream_id="mysideline:1001")
        self.assertEqual((match.home_team_score, match.away_team_score), (None, None))
        self.assertEqual(
            LadderSummary.objects.get(
                stage__division__upstream_id="mysideline:100", team__title="Sharks"
            ).played,
            0,
        )

    def test_forfeit(self):
        self.remote.match(100, 1003).update(status="forfeit")
        self.remote.match(100, 1003)["meta"]["forfeitingTeam"] = {
            "_id": 3,
            "name": "Whales",
        }
        self.sync()
        match = Match.objects.get(upstream_id="mysideline:1003")
        self.assertEqual(match.is_forfeit, True)
        self.assertEqual(match.forfeit_winner.title, "Dolphins")
        self.assertEqual((match.home_team_score, match.away_team_score), (5, 0))

        # ... and back again once MySideline corrects it.
        self.remote.match(100, 1003).update(
            status="final", scores={"homeTeam": 2, "awayTeam": 3}
        )
        self.remote.match(100, 1003)["meta"]["forfeitingTeam"] = None
        self.sync()
        match.refresh_from_db()
        self.assertEqual(match.is_forfeit, False)
        self.assertEqual(match.forfeit_winner, None)
        self.assertEqual((match.home_team_score, match.away_team_score), (2, 3))

    def test_reschedule(self):
        self.remote.match(100, 1003).update(
            dateTime=int(sydney(2026, 9, 13, 10, 30).timestamp() * 1000)
        )
        self.remote.match(100, 1003)["meta"]["fieldNo"] = "3"
        self.sync()
        match = Match.objects.get(upstream_id="mysideline:1003")
        self.assertEqual(match.datetime, sydney(2026, 9, 13, 10, 30))
        self.assertEqual(match.date, sydney(2026, 9, 13, 10, 30).date())
        self.assertEqual(match.play_at.title, "Field 3")

    def test_rename_preserves_identity(self):
        division_pk = self.season.divisions.get(upstream_id="mysideline:100").pk
        team_pk = Team.objects.get(upstream_id="mysideline:1").pk
        self.remote.competition(100)["name"] = "Mens Premier"
        self.remote.team(100, 1)["name"] = "Terrigal Sharks"
        result = self.sync()
        self.assertEqual(result.updated, {"division": 1, "team": 1})
        self.assertEqual(result.created, {})
        self.assertEqual(result.deleted, {})
        division = Division.objects.get(pk=division_pk)
        self.assertEqual(
            (division.title, division.slug), ("Mens Premier", "mens-premier")
        )
        team = Team.objects.get(pk=team_pk)
        self.assertEqual(
            (team.title, team.slug), ("Terrigal Sharks", "terrigal-sharks")
        )
        self.assertEqual(
            Match.objects.get(upstream_id="mysideline:1001").home_team_id, team_pk
        )

    def test_locked_slug_is_kept(self):
        division = self.season.divisions.get(upstream_id="mysideline:100")
        division.slug_locked = True
        division.save()
        self.remote.competition(100)["name"] = "Mens Premier"
        self.sync()
        division.refresh_from_db()
        self.assertEqual(
            (division.title, division.slug), ("Mens Premier", "mens-div-1")
        )

    def test_finals_fixtures_added_later(self):
        womens = self.season.divisions.get(upstream_id="mysideline:200")
        self.assertEqual(womens.stages.count(), 1)
        self.remote.add_match(
            200,
            2004,
            1,
            None,
            None,
            sydney(2026, 9, 19, 19, 0),
            round_type="Final",
            round_name="Semi Final",
            is_tba=True,
        )
        self.sync()
        self.assertEqual(
            list(womens.stages.values_list("title", "order")),
            [(REGULAR_STAGE_TITLE, 1), (FINALS_STAGE_TITLE, 2)],
        )
        self.assertEqual(
            Match.objects.get(upstream_id="mysideline:2004").stage.title,
            FINALS_STAGE_TITLE,
        )

        # Once finalists are known the teams are filled in.
        self.remote.match(200, 2004).update(
            homeTeam={"_id": 11, "name": "Reds"}, awayTeam={"_id": 13, "name": "Greens"}
        )
        self.remote.match(200, 2004)["meta"]["isTba"] = False
        self.sync()
        match = Match.objects.get(upstream_id="mysideline:2004")
        self.assertEqual(
            (match.home_team.title, match.away_team.title), ("Reds", "Greens")
        )
        self.assertEqual(match.home_team_undecided, None)
        self.assertEqual(match.away_team_undecided, None)

    def test_pool_changes(self):
        # Move a team between pools, rename a pool, and un-pool a match.
        self.remote.team(200, 12)["pool"] = "Pool B"
        for team in self.remote.competition(200)["teams"]:
            if team["pool"] == "Pool A":
                team["pool"] = "Pool Alpha"
        self.sync()
        womens = self.season.divisions.get(upstream_id="mysideline:200")
        regular = womens.stages.get(title=REGULAR_STAGE_TITLE)
        self.assertEqual(
            list(regular.pools.values_list("title", flat=True)),
            ["Pool B", "Pool Alpha"],
        )
        self.assertEqual(
            Team.objects.get(upstream_id="mysideline:12").stage_group.title, "Pool B"
        )
        self.assertEqual(
            Team.objects.get(upstream_id="mysideline:11").stage_group.title,
            "Pool Alpha",
        )
        self.assertEqual(
            Match.objects.get(upstream_id="mysideline:2001").stage_group, None
        )
        self.assertEqual(
            Match.objects.get(upstream_id="mysideline:2002").stage_group.title, "Pool B"
        )

    def test_pools_introduced_later(self):
        self.remote.team(100, 1)["pool"] = "Pool A"
        self.remote.team(100, 2)["pool"] = "Pool A"
        self.remote.team(100, 3)["pool"] = "Pool B"
        self.sync()
        mens = self.season.divisions.get(upstream_id="mysideline:100")
        self.assertEqual(
            Match.objects.get(upstream_id="mysideline:1001").stage_group.title, "Pool A"
        )
        self.assertEqual(
            Match.objects.get(upstream_id="mysideline:1003").stage_group, None
        )
        self.assertEqual(mens.stages.get(title=REGULAR_STAGE_TITLE).pools.count(), 2)


class ResultDetectionTests(SyncTestCase):
    """
    MySideline rarely promotes a played match to ``final``; it publishes the
    score and leaves the status at ``pre-game``. A match is therefore taken to
    have been played once it has started and carries a non-zero score, and the
    status is only consulted to rule a match out.

    Time is frozen because whether a match has started is now relative to the
    present, and the fixtures use fixed dates.
    """

    # After rounds 1 and 2 of ``populate``, before round 3.
    NOW = sydney(2026, 9, 15, 9, 0)

    def setUp(self):
        super().setUp()
        self.populate()
        with freeze_time(self.NOW):
            self.sync()

    def sync_now(self):
        with freeze_time(self.NOW):
            return self.sync()

    def test_final_is_still_imported(self):
        """The unambiguous case keeps working."""
        match = Match.objects.get(upstream_id="mysideline:1001")
        self.assertEqual((match.home_team_score, match.away_team_score), (7, 3))

    def test_score_published_while_status_stays_pre_game(self):
        """
        The bug this class exists for: a played match keeps the ``pre-game``
        status it was created with, and only the score changes.
        """
        self.remote.match(100, 1003)["scores"] = {"homeTeam": 6, "awayTeam": 4}
        self.assertEqual(self.remote.match(100, 1003)["status"], "pre-game")
        result = self.sync_now()
        self.assertEqual(result.updated, {"match": 1})
        match = Match.objects.get(upstream_id="mysideline:1003")
        self.assertEqual((match.home_team_score, match.away_team_score), (6, 4))
        self.assertEqual(
            LadderSummary.objects.get(
                stage__division__upstream_id="mysideline:100", team__title="Dolphins"
            ).win,
            1,
        )

    def test_imported_score_is_not_erased_by_a_pre_game_status(self):
        """
        A match reverting to ``pre-game`` while keeping its score must keep the
        score. Previously the reconciler wrote ``None`` over it, so a result
        imported while the status happened to read ``final`` was lost again on
        the next synchronisation.
        """
        self.remote.match(100, 1001)["status"] = "pre-game"
        self.sync_now()
        match = Match.objects.get(upstream_id="mysideline:1001")
        self.assertEqual((match.home_team_score, match.away_team_score), (7, 3))

    def test_future_match_is_never_given_a_result(self):
        """
        A score on a match that has not started is not a result, however it
        got there.
        """
        self.remote.add_match(
            100, 1007, 3, 1, 3, sydney(2026, 9, 26, 18, 0), scores=(5, 2)
        )
        self.sync_now()
        match = Match.objects.get(upstream_id="mysideline:1007")
        self.assertEqual((match.home_team_score, match.away_team_score), (None, None))

    def test_match_in_progress_is_never_given_a_result(self):
        """A match still being played publishes a partial score."""
        self.remote.match(100, 1003).update(
            status="in-progress", scores={"homeTeam": 3, "awayTeam": 1}
        )
        self.sync_now()
        match = Match.objects.get(upstream_id="mysideline:1003")
        self.assertEqual((match.home_team_score, match.away_team_score), (None, None))

    def test_bye_is_never_given_a_result(self):
        """A bye carries no score even once MySideline marks it ``final``."""
        match = Match.objects.get(upstream_id="mysideline:1002")
        self.assertEqual(match.is_bye, True)
        self.assertEqual((match.home_team_score, match.away_team_score), (None, None))

    def test_nil_all_draw_is_indistinguishable_from_unplayed(self):
        """
        The known limitation. A genuine 0-0 draw left at ``pre-game`` cannot be
        told apart from a fixture that has not been played, because an unplayed
        match also reports 0-0. Such a match is treated as unplayed; the
        alternative would fabricate a 0-0 result for every past fixture
        MySideline has not got around to scoring.
        """
        self.assertEqual(self.remote.match(100, 1003)["status"], "pre-game")
        self.assertEqual(
            self.remote.match(100, 1003)["scores"], {"homeTeam": 0, "awayTeam": 0}
        )
        self.sync_now()
        match = Match.objects.get(upstream_id="mysideline:1003")
        self.assertEqual((match.home_team_score, match.away_team_score), (None, None))


class TitleTests(SyncTestCase):
    """
    MySideline is not authoritative for the *name* of a division or team;
    a name chosen locally is kept and an upstream rename is reported.
    """

    def setUp(self):
        super().setUp()
        self.populate()
        self.sync()
        self.division = self.season.divisions.get(upstream_id="mysideline:100")
        self.team = Team.objects.get(upstream_id="mysideline:1")

    def rename_division(self, title="14 Boys"):
        self.division.title = title
        self.division.save()
        self.division.refresh_from_db()
        return self.division

    def test_remote_name_is_recorded(self):
        for obj, name in ((self.division, "Mens Div 1"), (self.team, "Sharks")):
            self.assertEqual(obj.title, name)
            self.assertEqual(obj.upstream_title, name)
            self.assertEqual(obj.upstream_title_synced, name)
            self.assertEqual(obj.upstream_title_overridden, False)
            self.assertEqual(obj.upstream_title_changed, False)

    def test_local_division_name_is_kept(self):
        self.rename_division()
        result = self.sync()
        self.division.refresh_from_db()
        self.assertEqual(self.division.title, "14 Boys")
        self.assertEqual(self.division.upstream_title, "Mens Div 1")
        self.assertEqual(self.division.upstream_title_synced, "Mens Div 1")
        self.assertEqual(self.division.upstream_title_overridden, True)
        self.assertEqual(self.division.upstream_title_changed, False)
        self.assertEqual(result.warnings, [])

    def test_local_team_name_is_kept(self):
        self.team.title = "Terrigal"
        self.team.save()
        result = self.sync()
        self.team.refresh_from_db()
        self.assertEqual(self.team.title, "Terrigal")
        self.assertEqual(self.team.upstream_title, "Sharks")
        self.assertEqual(self.team.upstream_title_overridden, True)
        self.assertEqual(result.warnings, [])

    def test_local_name_does_not_affect_the_rest_of_the_sync(self):
        self.rename_division()
        self.remote.match(100, 1003).update(
            status="final", scores={"homeTeam": 4, "awayTeam": 2}
        )
        self.sync()
        match = Match.objects.get(upstream_id="mysideline:1003")
        self.assertEqual((match.home_team_score, match.away_team_score), (4, 2))
        self.division.refresh_from_db()
        self.assertEqual(self.division.title, "14 Boys")

    def test_remote_rename_of_a_local_name_is_reported(self):
        self.rename_division()
        self.remote.competition(100)["name"] = "Mens Premier"
        result = self.sync()
        self.division.refresh_from_db()
        self.assertEqual(self.division.title, "14 Boys")
        self.assertEqual(self.division.upstream_title, "Mens Premier")
        self.assertEqual(self.division.upstream_title_synced, "Mens Div 1")
        self.assertEqual(self.division.upstream_title_changed, True)
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("renamed remotely", result.warnings[0])
        self.assertIn("'Mens Div 1' to 'Mens Premier'", result.warnings[0])

    def test_remote_rename_is_applied_while_the_name_is_not_local(self):
        self.remote.competition(100)["name"] = "Mens Premier"
        result = self.sync()
        self.division.refresh_from_db()
        self.assertEqual(self.division.title, "Mens Premier")
        self.assertEqual(self.division.upstream_title, "Mens Premier")
        self.assertEqual(self.division.upstream_title_synced, "Mens Premier")
        self.assertEqual(result.warnings, [])

    def test_clashing_remote_rename_is_reported_and_retried(self):
        self.remote.competition(200)["name"] = "Mens Div 1"
        result = self.sync()
        womens = self.season.divisions.get(upstream_id="mysideline:200")
        self.assertEqual(womens.title, "Womens Div 1")
        self.assertEqual(womens.upstream_title, "Mens Div 1")
        self.assertEqual(womens.upstream_title_synced, "Womens Div 1")
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("cannot be renamed", result.warnings[0])

        # Once the name is free the rename is applied by the next sync.
        self.remote.competition(100)["name"] = "Mens Premier"
        result = self.sync()
        womens.refresh_from_db()
        self.assertEqual(womens.title, "Mens Div 1")
        self.assertEqual(womens.upstream_title_synced, "Mens Div 1")
        self.assertEqual(result.warnings, [])

    def test_adopted_records_follow_the_remote_name(self):
        division = factories.DivisionFactory.create(season=self.season, title="tba")
        self.remote.add_competition(300, "TBA")
        self.sync()
        division.refresh_from_db()
        self.assertEqual(division.upstream_id, "mysideline:300")
        self.assertEqual(division.title, "TBA")
        self.assertEqual(division.upstream_title_synced, "TBA")
        self.assertEqual(division.upstream_title_overridden, False)

    def test_renamed_queryset(self):
        self.rename_division()
        self.remote.competition(100)["name"] = "Mens Premier"
        self.remote.team(100, 1)["name"] = "Terrigal Sharks"
        self.team.title = "Terrigal"
        self.team.save()
        self.sync()
        self.assertEqual(
            [d.pk for d in upstream_renamed(self.season.divisions)],
            [self.division.pk],
        )
        self.assertEqual(
            [t.pk for t in upstream_renamed(Team.objects.all())], [self.team.pk]
        )


class AbbreviationTests(SyncTestCase):
    """
    A team's scoreboard abbreviation is the administrator's: the sync never
    sets it, and keeps the one an administrator gave.
    """

    def setUp(self):
        super().setUp()
        self.populate()
        self.sync()

    def test_team_created_by_the_sync_has_none(self):
        self.assertEqual(set(Team.objects.values_list("abbreviation", flat=True)), {""})

    def test_abbreviation_survives_a_remote_rename_and_pool_move(self):
        team = Team.objects.get(upstream_id="mysideline:12")
        team.abbreviation = "BLU"
        team.save()
        self.remote.team(200, 12).update(name="Navy Blues", pool="Pool B")
        self.sync()
        team.refresh_from_db()
        self.assertEqual(
            (team.title, team.stage_group.title, team.abbreviation),
            ("Navy Blues", "Pool B", "BLU"),
        )


class TitleAdminTests(WarmCachesMixin, SyncTestCase):
    """Choosing between the local and the MySideline name in the admin."""

    def setUp(self):
        super().setUp()
        self.superuser = UserFactory.create(is_staff=True, is_superuser=True)
        self.populate()
        self.sync()
        self.division = self.season.divisions.get(upstream_id="mysideline:100")
        self.division.title = "14 Boys"
        self.division.save()
        self.remote.competition(100)["name"] = "Mens Premier"
        self.sync()
        self.division.refresh_from_db()
        self.args = (self.season.competition_id, self.season.pk)

    def division_form(self, **kwargs):
        data = {
            "title": self.division.title,
            "slug": self.division.slug,
            "color": self.division.color,
            "points_formula_0": "3",
            "points_formula_1": "2",
            "points_formula_2": "1",
            "points_formula_3": "3",
            "points_formula_4": "3",
            "points_formula_5": "",
            "forfeit_for_score": self.division.forfeit_for_score,
            "forfeit_against_score": self.division.forfeit_against_score,
        }
        data.update(kwargs)
        return DivisionForm(data=data, instance=self.division, user=self.superuser)

    def test_form_shows_the_remote_name(self):
        form = self.division_form()
        self.assertIn("Mens Premier", form.fields["title"].help_text)
        self.assertIn("Mens Div 1", form.fields["title"].help_text)
        self.assertIn("upstream_title_reset", form.fields)

    def test_form_without_a_link_is_unchanged(self):
        division = factories.DivisionFactory.create(season=self.season)
        form = DivisionForm(instance=division, user=self.superuser)
        self.assertNotIn("upstream_title_reset", form.fields)
        self.assertEqual(form.upstream_unacknowledged, False)

    def test_unchanged_form_still_saves_the_acknowledgement(self):
        # A form which edits no field must still report a change while an
        # upstream rename is unacknowledged, or the admin skips the save.
        form = self.division_form()
        self.assertEqual(form.upstream_unacknowledged, True)
        self.assertEqual(form.has_changed(), True)
        self.assertEqual(form.is_valid(), True, form.errors)
        form.save()
        self.assertEqual(self.division_form().upstream_unacknowledged, False)

    def test_saving_keeps_the_local_name_and_acknowledges_the_change(self):
        form = self.division_form()
        self.assertEqual(form.is_valid(), True, form.errors)
        form.save()
        self.division.refresh_from_db()
        self.assertEqual(self.division.title, "14 Boys")
        self.assertEqual(self.division.upstream_title_synced, "Mens Premier")
        self.assertEqual(self.division.upstream_title_overridden, True)
        self.assertEqual(self.division.upstream_title_changed, False)
        # ... and the synchronisation stops reporting it.
        self.assertEqual(self.sync().warnings, [])

    def test_saving_with_reset_adopts_the_remote_name(self):
        form = self.division_form(upstream_title_reset="1")
        self.assertEqual(form.is_valid(), True, form.errors)
        form.save()
        self.division.refresh_from_db()
        self.assertEqual(self.division.title, "Mens Premier")
        self.assertEqual(self.division.slug, "mens-premier")
        self.assertEqual(self.division.upstream_title_synced, "Mens Premier")
        self.assertEqual(self.division.upstream_title_overridden, False)
        # ... and later renames are applied again without intervention.
        self.remote.competition(100)["name"] = "Mens Division One"
        self.sync()
        self.division.refresh_from_db()
        self.assertEqual(self.division.title, "Mens Division One")

    def test_team_form_offers_the_remote_name(self):
        team = Team.objects.get(upstream_id="mysideline:1")
        team.title = "Terrigal"
        team.save()
        self.remote.team(100, 1)["name"] = "Terrigal Sharks"
        self.sync()
        team.refresh_from_db()
        form = TeamForm(
            team.division,
            data={
                "title": team.title,
                "slug": team.slug,
                "upstream_title_reset": "1",
            },
            instance=team,
            user=self.superuser,
        )
        self.assertIn("Terrigal Sharks", form.fields["title"].help_text)
        self.assertEqual(form.is_valid(), True, form.errors)
        form.save()
        team.refresh_from_db()
        self.assertEqual(team.title, "Terrigal Sharks")
        self.assertEqual(team.upstream_title_synced, "Terrigal Sharks")

    def test_team_form_keeps_local_name_and_acknowledges(self):
        team = Team.objects.get(upstream_id="mysideline:1")
        team.title = "Terrigal"
        team.save()
        self.remote.team(100, 1)["name"] = "Terrigal Sharks"
        self.sync()
        team.refresh_from_db()
        self.assertEqual(team.upstream_title_changed, True)

        form = TeamForm(
            team.division,
            data={"title": team.title, "slug": team.slug},
            instance=team,
            user=self.superuser,
        )
        self.assertEqual(form.is_valid(), True, form.errors)
        # No field was edited, but the acknowledgement must still be saved:
        # the admin skips the save entirely for an unchanged form.
        self.assertEqual(form.upstream_unacknowledged, True)
        self.assertEqual(form.has_changed(), True)
        form.save()
        team.refresh_from_db()
        self.assertEqual(team.title, "Terrigal")
        self.assertEqual(team.upstream_title_synced, "Terrigal Sharks")
        self.assertEqual(team.upstream_title_changed, False)

    def test_sync_page_lists_remote_renames(self):
        with self.login(self.superuser):
            self.warm_caches()
            with self.assertNumQueries(12):
                self.get_check_200(
                    "admin:fixja:competition:season:upstream-sync", *self.args
                )
            edit = self.reverse(
                "admin:fixja:competition:season:division:edit",
                self.season.competition_id,
                self.season.pk,
                self.division.pk,
            )
            self.assertResponseContains(
                f'<li><a href="{edit}">14 Boys</a> &mdash; was &ldquo;Mens Div 1&rdquo;, '
                "now &ldquo;Mens Premier&rdquo; on MySideline</li>"
            )


class SynchronisedDivisionEditTests(SyncTestCase):
    """
    A synchronised division can be edited without the draw-only settings the
    synchronisation never sets (#701), through the admin MCP tools and the
    admin site alike; a division we draw ourselves still needs them.
    """

    #: Fields a rename of a synchronised division may change: the title, and
    #: the slug which follows it while it is not locked.
    RENAMED = ("title", "slug")

    def setUp(self):
        super().setUp()
        # Only a tournament offers games_per_day.
        self.season.mode = DAILY
        self.season.save()
        self.superuser = UserFactory.create(is_staff=True, is_superuser=True)
        self.populate()
        self.sync()
        self.division = self.season.divisions.get(upstream_id="mysideline:100")
        self.assertIsNone(self.division.games_per_day)
        self.hand_made = factories.DivisionFactory.create(
            season=self.season, title="Social", games_per_day=None
        )

    def admin(self):
        return mcp_admin.AdminToolset(request=SimpleNamespace(user=self.superuser))

    def stored(self, division):
        stored = model_to_dict(
            Division.objects.get(pk=division.pk),
            exclude=("id", *self.RENAMED),
        )
        # Every save through the form stores no bonus formula as "", where
        # the synchronisation leaves it None; both mean none.
        stored["bonus_points_formula"] = stored["bonus_points_formula"] or ""
        return stored

    def post_edit(self, division, **kwargs):
        data = {
            "title": division.title,
            "slug": division.slug,
            "slug_locked": "0",
            "color": division.color,
            "points_formula_0": "3",
            "points_formula_1": "2",
            "points_formula_2": "1",
            "points_formula_3": "3",
            "points_formula_4": "3",
            "points_formula_5": "",
            "forfeit_for_score": division.forfeit_for_score,
            "forfeit_against_score": division.forfeit_against_score,
            "include_forfeits_in_played": "1",
            "games_per_day": "",
            "periods": division.periods,
            "break_minutes": division.break_minutes,
        }
        data.update(kwargs)
        with self.login(self.superuser):
            return self.post(
                "admin:fixja:competition:season:division:edit",
                self.season.competition_id,
                self.season.pk,
                division.pk,
                data=data,
            )

    def test_update_division_renames_a_synchronised_division(self):
        before = self.stored(self.division)
        res = self.admin().update_division(self.division.pk, title="Opens")
        self.assertEqual(res["division"]["title"], "Opens")
        self.division.refresh_from_db()
        self.assertEqual(self.division.title, "Opens")
        self.assertIsNone(self.division.games_per_day)
        self.assertEqual(self.stored(self.division), before)

    def test_edit_page_renames_a_synchronised_division(self):
        before = self.stored(self.division)
        self.post_edit(self.division, title="Opens")
        self.response_302()
        self.division.refresh_from_db()
        self.assertEqual(self.division.title, "Opens")
        self.assertIsNone(self.division.games_per_day)
        self.assertEqual(self.stored(self.division), before)

    def test_a_given_value_is_kept_and_an_empty_one_keeps_it(self):
        admin = self.admin()
        admin.update_division(self.division.pk, games_per_day=3)
        self.division.refresh_from_db()
        self.assertEqual(self.division.games_per_day, 3)
        self.post_edit(self.division, title="Opens", games_per_day="")
        self.response_302()
        self.division.refresh_from_db()
        self.assertEqual(
            (self.division.title, self.division.games_per_day), ("Opens", 3)
        )

    def test_an_invalid_value_is_still_refused(self):
        response = self.post_edit(self.division, title="Opens", games_per_day="two")
        self.response_200()
        self.assertFormError(
            response.context["form"], "games_per_day", ["Enter a whole number."]
        )
        self.division.refresh_from_db()
        self.assertEqual(self.division.title, "Mens Div 1")

    def test_a_hand_made_division_still_needs_it(self):
        with self.assertRaisesMessage(
            ToolError, "Validation failed: games_per_day: This field is required."
        ):
            self.admin().update_division(self.hand_made.pk, title="Socials")
        response = self.post_edit(self.hand_made, title="Socials")
        self.response_200()
        self.assertFormError(
            response.context["form"], "games_per_day", ["This field is required."]
        )
        self.hand_made.refresh_from_db()
        self.assertEqual(self.hand_made.title, "Social")

    def test_a_detached_division_needs_it_again(self):
        self.remote.competitions = [
            c for c in self.remote.competitions if c["_id"] != 100
        ]
        self.sync()
        self.division.refresh_from_db()
        self.assertIsNone(self.division.upstream_id)
        with self.assertRaisesMessage(
            ToolError, "Validation failed: games_per_day: This field is required."
        ):
            self.admin().update_division(self.division.pk, title="Opens")


class RemovalTests(SyncTestCase):
    def setUp(self):
        super().setUp()
        self.populate()
        self.sync()

    def test_match_removed(self):
        self.remote.competition(100)["matches"] = [
            m for m in self.remote.competition(100)["matches"] if m["_id"] != 1003
        ]
        result = self.sync()
        self.assertEqual(result.deleted, {"match": 1})
        self.assertEqual(Match.objects.filter(upstream_id="mysideline:1003").count(), 0)
        self.assertEqual(Match.objects.count(), 7)

    def drop_team(self, competition_id, team_id):
        competition = self.remote.competition(competition_id)
        competition["teams"] = [t for t in competition["teams"] if t["_id"] != team_id]
        competition["matches"] = [
            m
            for m in competition["matches"]
            if team_id not in (m["homeTeam"]["_id"], m["awayTeam"]["_id"])
        ]

    def drop_competition(self, competition_id):
        self.remote.competitions = [
            c for c in self.remote.competitions if c["_id"] != competition_id
        ]

    def test_team_removed_with_its_fixtures(self):
        # A team with nothing played goes, with its unplayed fixtures.
        self.remote.add_team(100, 4, "Orcas")
        self.remote.add_match(100, 1006, 3, 4, 2, sydney(2026, 9, 26, 18, 0))
        self.sync()
        self.drop_team(100, 4)
        result = self.sync()
        self.assertEqual(result.deleted, {"match": 1, "team": 1})
        self.assertEqual(result.detached, {})
        self.assertEqual(Team.objects.filter(title="Orcas").count(), 0)
        self.assertEqual(
            list(
                Team.objects.filter(division__upstream_id="mysideline:100").values_list(
                    "order", flat=True
                )
            ),
            [1, 2, 3],
        )

    def test_team_with_history_is_detached(self):
        # Whales' processed bye (1002) counts on the ladder, so it is kept,
        # and Whales with it; the unplayed fixture (1003) goes.
        whales = Team.objects.get(upstream_id="mysideline:3")
        bye = Match.objects.get(upstream_id="mysideline:1002")
        self.drop_team(100, 3)
        result = self.sync()
        self.assertEqual(result.deleted, {"match": 1})
        self.assertEqual(result.detached, {"team": 1, "match": 1})
        self.assertEqual(Match.objects.filter(upstream_id="mysideline:1003").count(), 0)
        whales.refresh_from_db()
        bye.refresh_from_db()
        self.assertEqual(
            (whales.upstream_id, whales.division.upstream_id),
            (None, "mysideline:100"),
        )
        self.assertEqual(
            (bye.upstream_id, bye.home_team, bye.bye_processed), (None, whales, True)
        )

    def test_played_match_gone_from_a_listed_competition_is_detached(self):
        match = Match.objects.get(upstream_id="mysideline:1001")
        self.remote.competition(100)["matches"] = [
            m for m in self.remote.competition(100)["matches"] if m["_id"] != 1001
        ]
        result = self.sync()
        self.assertEqual(result.deleted, {})
        self.assertEqual(result.detached, {"match": 1})
        match.refresh_from_db()
        self.assertEqual(
            (match.upstream_id, match.home_team_score, match.away_team_score),
            (None, 7, 3),
        )

    def test_match_with_events_gone_from_a_listed_competition_is_detached(self):
        match = Match.objects.get(upstream_id="mysideline:1003")
        MatchEvent.objects.create(match=match, kind=MatchEvent.Kind.START)
        self.remote.competition(100)["matches"] = [
            m for m in self.remote.competition(100)["matches"] if m["_id"] != 1003
        ]
        result = self.sync()
        self.assertEqual(result.deleted, {})
        self.assertEqual(result.detached, {"match": 1})
        self.assertEqual(Match.objects.get(pk=match.pk).events.count(), 1)

    def test_detached_played_match_is_adopted_again(self):
        match = Match.objects.get(upstream_id="mysideline:1001")
        listed = self.remote.match(100, 1001)
        self.remote.competition(100)["matches"].remove(listed)
        self.sync()
        self.remote.competition(100)["matches"].append(listed)
        result = self.sync()
        self.assertEqual(result.created, {})
        self.assertEqual(Match.objects.get(pk=match.pk).upstream_id, "mysideline:1001")

    def test_team_protected_by_native_match_is_detached(self):
        whales = Team.objects.get(upstream_id="mysideline:3")
        sharks = Team.objects.get(upstream_id="mysideline:1")
        native = factories.MatchFactory.create(
            stage=whales.division.stages.get(title=REGULAR_STAGE_TITLE),
            home_team=whales,
            away_team=sharks,
        )
        self.drop_team(100, 3)
        result = self.sync()
        self.assertEqual(result.deleted, {"match": 1})
        self.assertEqual(result.detached, {"team": 1, "match": 1})
        self.assertEqual(len(result.warnings), 1)
        whales.refresh_from_db()
        self.assertEqual(whales.upstream_id, None)
        self.assertEqual(whales.division.upstream_id, "mysideline:100")
        self.assertEqual(Match.objects.filter(pk=native.pk).count(), 1)

    def test_unlisted_division_is_detached_with_its_history(self):
        # A provider's index may list only the competitions being played; a
        # competition that drops off it keeps everything it had.
        womens = self.season.divisions.get(upstream_id="mysideline:200")
        ladder = LadderSummary.objects.filter(stage__division=womens).count()
        self.drop_competition(200)
        result = self.sync()
        self.assertEqual(result.deleted, {})
        self.assertEqual(result.detached, {"division": 1, "team": 4, "match": 3})
        self.assertEqual(
            result.warnings,
            [
                "Division 'Womens Div 1' (mysideline:200) is no longer listed by "
                "MySideline; detached, with its teams and matches kept.",
                "1 of the season's 2 MySideline divisions are no longer listed; "
                "check the provider before relying on this run.",
            ],
        )
        womens.refresh_from_db()
        self.assertEqual((womens.upstream_id, womens.draft), (None, False))
        self.assertCountEqual(
            womens.teams.values_list("title", "upstream_id"),
            [("Reds", None), ("Blues", None), ("Greens", None), ("Golds", None)],
        )
        self.assertCountEqual(
            Match.objects.filter(stage__division=womens).values_list(
                "upstream_id", "home_team_score", "away_team_score"
            ),
            [(None, 5, 5), (None, 2, 1), (None, None, None)],
        )
        self.assertEqual(womens.stages.get().pools.count(), 2)
        self.assertEqual(
            LadderSummary.objects.filter(stage__division=womens).count(), ladder
        )
        # Venues are shared with native data and never removed.
        self.assertEqual(Venue.objects.count(), 1)

    def test_detached_division_is_adopted_again(self):
        womens = self.season.divisions.get(upstream_id="mysideline:200")
        teams = dict(womens.teams.values_list("title", "pk"))
        matches = dict(
            Match.objects.filter(stage__division=womens).values_list(
                "upstream_id", "pk"
            )
        )
        listed = self.remote.competition(200)
        self.drop_competition(200)
        self.sync()
        self.remote.competitions.append(listed)
        result = self.sync()
        self.assertEqual(result.created, {})
        self.assertEqual(result.deleted, {})
        womens.refresh_from_db()
        self.assertEqual(womens.upstream_id, "mysideline:200")
        self.assertEqual(dict(womens.teams.values_list("title", "pk")), teams)
        self.assertEqual(
            dict(
                Match.objects.filter(stage__division=womens).values_list(
                    "upstream_id", "pk"
                )
            ),
            matches,
        )

    def test_renamed_detached_division_is_adopted_again(self):
        womens = self.season.divisions.get(upstream_id="mysideline:200")
        womens.title = "Womens Premier"
        womens.save()
        listed = self.remote.competition(200)
        self.drop_competition(200)
        self.sync()
        self.remote.competitions.append(listed)
        result = self.sync()
        self.assertEqual(result.created, {})
        womens.refresh_from_db()
        self.assertEqual(
            (womens.title, womens.upstream_id), ("Womens Premier", "mysideline:200")
        )

    def test_division_with_native_data_is_detached(self):
        division = self.season.divisions.get(upstream_id="mysideline:200")
        native_team = factories.TeamFactory.create(
            division=division, title="Locals", order=10
        )
        native = factories.MatchFactory.create(
            stage=division.stages.get(),
            home_team=native_team,
            away_team=Team.objects.get(upstream_id="mysideline:11"),
        )
        self.remote.competitions = [
            c for c in self.remote.competitions if c["_id"] != 200
        ]
        result = self.sync()
        self.assertEqual(result.deleted, {})
        self.assertEqual(result.detached, {"division": 1, "team": 4, "match": 3})
        division.refresh_from_db()
        self.assertEqual((division.draft, division.upstream_id), (False, None))
        self.assertEqual(Match.objects.filter(pk=native.pk).count(), 1)
        self.assertEqual(Team.objects.filter(pk=native_team.pk).count(), 1)
        self.assertEqual(
            Team.objects.get(upstream_id__isnull=True, title="Reds").pk,
            native.away_team_id,
        )

    def test_pool_removed(self):
        for team in self.remote.competition(200)["teams"]:
            team["pool"] = None
        result = self.sync()
        self.assertEqual(result.deleted, {"stagegroup": 2})
        self.assertEqual(StageGroup.objects.count(), 0)
        self.assertEqual(
            {
                t.stage_group
                for t in Team.objects.filter(division__upstream_id="mysideline:200")
            },
            {None},
        )
        self.assertEqual(
            Match.objects.get(upstream_id="mysideline:2001").stage_group, None
        )

    def test_finals_removed(self):
        self.remote.competition(100)["matches"] = [
            m
            for m in self.remote.competition(100)["matches"]
            if m["round"]["type"] != "Final"
        ]
        result = self.sync()
        self.assertEqual(result.deleted, {"match": 1, "stage": 1})
        self.assertEqual(
            Stage.objects.filter(division__upstream_id="mysideline:100").count(), 1
        )

    def test_finals_stage_with_a_played_final_is_kept(self):
        grand_final = self.remote.match(100, 1005)
        grand_final.update(
            status="final",
            homeTeam={"_id": 1, "name": "Sharks"},
            awayTeam={"_id": 2, "name": "Dolphins"},
            scores={"homeTeam": 6, "awayTeam": 4},
        )
        grand_final["meta"]["isTba"] = False
        self.sync()
        self.remote.competition(100)["matches"].remove(grand_final)
        result = self.sync()
        self.assertEqual(result.deleted, {})
        self.assertEqual(result.detached, {"match": 1})
        finals = Stage.objects.get(
            division__upstream_id="mysideline:100", title=FINALS_STAGE_TITLE
        )
        self.assertEqual(
            list(finals.matches.values_list("home_team_score", "away_team_score")),
            [(6, 4)],
        )

    def test_native_data_is_never_touched(self):
        native_division = factories.DivisionFactory.create(
            season=self.season, title="Locals only"
        )
        native_stage = factories.StageFactory.create(division=native_division)
        native_match = factories.MatchFactory.create(stage=native_stage)
        self.remote.competitions = []
        result = self.sync()
        self.assertEqual(result.detached["division"], 2)
        self.assertEqual(Division.objects.count(), 3)
        self.assertEqual(Match.objects.filter(pk=native_match.pk).count(), 1)


class DivisionChangeTests(SyncTestCase):
    """
    A team MySideline moves to another competition keeps its identity and
    takes the next free place in its new division (#682).
    """

    def setUp(self):
        super().setUp()
        self.populate()
        self.sync()

    def move(self, team_id, source, target):
        """Regrade a team: its fixtures in the old competition go with it."""
        team = self.remote.team(source, team_id)
        competition = self.remote.competition(source)
        competition["teams"].remove(team)
        competition["matches"] = [
            m
            for m in competition["matches"]
            if team_id not in (m["homeTeam"]["_id"], m["awayTeam"]["_id"])
        ]
        self.remote.competition(target)["teams"].append(dict(team, pool=None))

    def orders(self, upstream_id):
        return list(
            Team.objects.filter(division__upstream_id=upstream_id)
            .order_by("order")
            .values_list("title", "order")
        )

    def test_team_moved_into_a_division_reconciled_before_its_old_one(self):
        reds = Team.objects.get(upstream_id="mysideline:11")
        self.move(11, 200, 100)
        self.sync()
        self.assertEqual(
            self.orders("mysideline:100"),
            [("Sharks", 1), ("Dolphins", 2), ("Whales", 3), ("Reds", 4)],
        )
        self.assertEqual(
            self.orders("mysideline:200"),
            [("Blues", 1), ("Greens", 2), ("Golds", 3)],
        )
        reds.refresh_from_db()
        self.assertEqual(
            (reds.division.upstream_id, reds.stage_group), ("mysideline:100", None)
        )

    def test_teams_swap_divisions(self):
        sharks = Team.objects.get(upstream_id="mysideline:1")
        reds = Team.objects.get(upstream_id="mysideline:11")
        self.move(1, 100, 200)
        self.move(11, 200, 100)
        result = self.sync()
        self.assertEqual(result.deleted.get("team"), None)
        self.assertEqual(result.created.get("team"), None)
        self.assertEqual(
            self.orders("mysideline:100"),
            [("Dolphins", 1), ("Whales", 2), ("Reds", 3)],
        )
        self.assertEqual(
            self.orders("mysideline:200"),
            [("Blues", 1), ("Greens", 2), ("Golds", 3), ("Sharks", 4)],
        )
        self.assertEqual(
            Team.objects.get(pk=sharks.pk).division.upstream_id, "mysideline:200"
        )
        self.assertEqual(
            Team.objects.get(pk=reds.pk).division.upstream_id, "mysideline:100"
        )

    def test_team_moved_into_a_division_with_gaps(self):
        Team.objects.filter(upstream_id="mysideline:3").update(order=7)
        self.move(11, 200, 100)
        self.sync()
        self.assertEqual(
            self.orders("mysideline:100"),
            [("Sharks", 1), ("Dolphins", 2), ("Whales", 7), ("Reds", 8)],
        )

    def test_team_listed_by_two_competitions_stays_in_its_division(self):
        # A fixture in another competition lists the team there too; it is
        # not moved back and forth on every sync.
        reds = Team.objects.get(upstream_id="mysideline:11")
        crossover = self.remote.add_match(
            100, 1007, 3, 1, 2, sydney(2026, 9, 26, 18, 0)
        )
        crossover["homeTeam"] = {"_id": 11, "name": "Reds"}
        self.sync()
        reds.refresh_from_db()
        self.assertEqual(
            (reds.division.upstream_id, reds.order, reds.stage_group.title),
            ("mysideline:200", 1, "Pool A"),
        )
        self.assertEqual(
            Match.objects.get(upstream_id="mysideline:1007").home_team, reds
        )
        result = self.sync()
        self.assertEqual(result.updated, {})

    def test_team_that_cannot_be_saved_is_named(self):
        mens = self.season.divisions.get(upstream_id="mysideline:100")
        factories.TeamFactory.create(division=mens, title="Reds", order=10)
        self.move(11, 200, 100)
        with self.assertRaises(IntegrityError) as raised:
            self.sync()
        self.assertEqual(
            raised.exception.__notes__,
            [
                "MySideline team 'Reds' (mysideline:11) could not be saved in "
                "division 'Mens Div 1'."
            ],
        )
        self.assertEqual(
            Team.objects.get(upstream_id="mysideline:11").division.upstream_id,
            "mysideline:200",
        )


class SeasonScopeTests(TestCase):
    """
    A provider may use the same identifier in two seasons. Each season gets
    its own row, and the sync of one never takes a row out of another (#685).
    """

    @classmethod
    def setUpTestData(cls):
        cls.last = factories.SeasonFactory.create(
            title="2025",
            timezone=SYDNEY,
            competition__upstream_url=ASSOCIATION_URL,
            upstream_url=f"{ASSOCIATION_URL}?season=2025",
        )
        cls.this = factories.SeasonFactory.create(
            title="2026",
            timezone=SYDNEY,
            competition=cls.last.competition,
            upstream_url=SEASON_URL,
        )

    def snapshot(self, competition_id, when):
        sharks = RemoteTeam(id="1", name="Sharks")
        dolphins = RemoteTeam(id="2", name="Dolphins")
        return [
            RemoteCompetition(
                id=competition_id,
                name="Mens Div 1",
                teams=(sharks, dolphins),
                matches=(
                    RemoteMatch(
                        id="1001",
                        round_number=1,
                        round_type=ROUND_REGULAR,
                        round_name="Round 1",
                        start=when,
                        home_team_id=sharks.id,
                        away_team_id=dolphins.id,
                    ),
                ),
            )
        ]

    def seasons_of(self, model, lookup, upstream_id):
        return list(
            model.objects.filter(upstream_id=upstream_id)
            .order_by(lookup)
            .values_list(lookup, flat=True)
        )

    def test_team_id_shared_between_seasons(self):
        apply_snapshot(self.last, self.snapshot("100", sydney(2025, 9, 6, 18, 0)))
        sharks = Team.objects.get(upstream_id="mysideline:1")
        apply_snapshot(self.this, self.snapshot("200", sydney(2026, 9, 5, 18, 0)))
        self.assertEqual(
            self.seasons_of(Team, "division__season__title", "mysideline:1"),
            ["2025", "2026"],
        )
        sharks.refresh_from_db()
        self.assertEqual(
            (sharks.division.season, sharks.division.upstream_id, sharks.order),
            (self.last, "mysideline:100", 1),
        )
        # Synchronising last season again finds its own team.
        result = apply_snapshot(
            self.last, self.snapshot("100", sydney(2025, 9, 6, 18, 0))
        )
        self.assertEqual((result.created, result.updated), ({}, {}))

    def test_match_id_shared_between_seasons(self):
        apply_snapshot(self.last, self.snapshot("100", sydney(2025, 9, 6, 18, 0)))
        match = Match.objects.get(upstream_id="mysideline:1001")
        apply_snapshot(self.this, self.snapshot("200", sydney(2026, 9, 5, 18, 0)))
        self.assertEqual(
            self.seasons_of(Match, "stage__division__season__title", "mysideline:1001"),
            ["2025", "2026"],
        )
        match.refresh_from_db()
        self.assertEqual(
            (match.stage.division.season, match.datetime),
            (self.last, sydney(2025, 9, 6, 18, 0)),
        )

    def test_competition_id_shared_between_seasons(self):
        apply_snapshot(self.last, self.snapshot("100", sydney(2025, 9, 6, 18, 0)))
        apply_snapshot(self.this, self.snapshot("100", sydney(2026, 9, 5, 18, 0)))
        self.assertEqual(
            self.seasons_of(Division, "season__title", "mysideline:100"),
            ["2025", "2026"],
        )
        self.assertEqual(
            self.seasons_of(Team, "division__season__title", "mysideline:2"),
            ["2025", "2026"],
        )


class FailureTests(SyncTestCase):
    def setUp(self):
        super().setUp()
        self.populate()
        self.sync()
        self.before = (
            list(
                Division.objects.order_by("pk").values_list(
                    "pk", "title", "upstream_id"
                )
            ),
            list(Team.objects.order_by("pk").values_list("pk", "title", "upstream_id")),
            list(
                Match.objects.order_by("pk").values_list(
                    "pk", "home_team_score", "datetime"
                )
            ),
        )

    def assertUnchanged(self):
        self.assertEqual(
            self.before,
            (
                list(
                    Division.objects.order_by("pk").values_list(
                        "pk", "title", "upstream_id"
                    )
                ),
                list(
                    Team.objects.order_by("pk").values_list(
                        "pk", "title", "upstream_id"
                    )
                ),
                list(
                    Match.objects.order_by("pk").values_list(
                        "pk", "home_team_score", "datetime"
                    )
                ),
            ),
        )

    def test_connection_failure_changes_nothing(self):
        self.session.exception = requests.ConnectionError("boom")
        with self.assertRaises(UpstreamTransportError):
            self.sync()
        self.assertUnchanged()

    def test_http_error_changes_nothing(self):
        self.session.handlers[ASSOCIATION_URL] = lambda m, u, k: FakeResponse(
            status_code=500, text="oops", content_type="text/html"
        )
        with self.assertRaises(UpstreamTransportError):
            self.sync()
        self.assertUnchanged()

    def test_empty_listing_is_not_treated_as_empty_competition(self):
        # A page without a listing is malformed, not empty.
        self.session.handlers[ASSOCIATION_URL] = lambda m, u, k: FakeResponse(
            text="", content_type="text/x-component"
        )
        with self.assertRaises(UpstreamResponseError):
            self.sync()
        self.assertUnchanged()

    def test_graphql_failure_for_one_competition_changes_nothing(self):
        # The first competition fetches fine, the second fails; because the
        # whole snapshot is fetched before anything is written, nothing
        # changes locally.
        self.remote.competition(100)["name"] = "Renamed"
        original = self.session.handlers[GRAPHQL_ENDPOINT]

        def flaky(method, url, kwargs):
            if kwargs["json"]["variables"]["competitionId"] == 200:
                return FakeResponse(status_code=502, text="bad gateway")
            return original(method, url, kwargs)

        self.session.handlers[GRAPHQL_ENDPOINT] = flaky
        with self.assertRaises(UpstreamTransportError):
            self.sync()
        self.assertUnchanged()

    def test_malformed_payload_changes_nothing(self):
        self.session.handlers[GRAPHQL_ENDPOINT] = lambda m, u, k: FakeResponse(
            text='{"data": {"competitionMatches": "nope"}}'
        )
        with self.assertRaises(UpstreamResponseError):
            self.sync()
        self.assertUnchanged()

    def test_database_error_rolls_back_whole_snapshot(self):
        # A write which fails part way through the snapshot must roll back
        # the rename of the first division, applied earlier in the same
        # transaction.
        self.remote.competition(100)["name"] = "Renamed"
        self.remote.competition(200)["name"] = "Taken"
        original = Division.save

        def save(division, *args, **kwargs):
            if division.upstream_id == "mysideline:200":
                raise IntegrityError("duplicate key value violates unique constraint")
            return original(division, *args, **kwargs)

        with mock.patch.object(Division, "save", save):
            with self.assertRaises(IntegrityError):
                self.sync()
        self.assertEqual(
            Division.objects.get(upstream_id="mysideline:100").title, "Mens Div 1"
        )


class SelectionTests(SyncTestCase):
    def test_season_and_tag_filters(self):
        self.remote.add_competition(100, "Winter 2026", season=2026, season_tag=1)
        self.remote.add_competition(200, "Summer 2026/27", season=2026, season_tag=2)
        self.remote.add_competition(300, "Winter 2025", season=2025, season_tag=1)

        self.sync()
        self.assertEqual(
            set(self.season.divisions.values_list("upstream_id", flat=True)),
            {"mysideline:100", "mysideline:200"},
        )

        # A competition that leaves the selection is detached, not deleted.
        self.season.upstream_url = ASSOCIATION_URL + "?season=2026&seasonTag=1"
        self.season.save()
        self.sync()
        self.assertCountEqual(
            self.season.divisions.values_list("title", "upstream_id"),
            [("Winter 2026", "mysideline:100"), ("Summer 2026/27", None)],
        )

        self.season.upstream_url = ASSOCIATION_URL + "?season=2025"
        self.season.save()
        self.sync()
        self.assertCountEqual(
            self.season.divisions.values_list("title", "upstream_id"),
            [
                ("Winter 2026", None),
                ("Summer 2026/27", None),
                ("Winter 2025", "mysideline:300"),
            ],
        )

    def test_sibling_seasons_share_the_association(self):
        # Two seasons of the same competition mirror different MySideline
        # years without interfering with each other.
        self.remote.add_competition(100, "Open 2026", season=2026)
        self.remote.add_competition(300, "Open 2025", season=2025)
        earlier = factories.SeasonFactory.create(
            title="2025",
            competition=self.season.competition,
            timezone=SYDNEY,
            upstream_url=ASSOCIATION_URL + "?season=2025",
        )
        self.sync()
        synchronise_season(earlier, self.mysideline)
        self.assertEqual(
            list(self.season.divisions.values_list("upstream_id", flat=True)),
            ["mysideline:100"],
        )
        self.assertEqual(
            list(earlier.divisions.values_list("upstream_id", flat=True)),
            ["mysideline:300"],
        )
        self.assertEqual(self.season.upstream_enabled, True)
        self.assertEqual(self.season.upstream_backend.name, "MySideline")

    def test_apply_snapshot_directly(self):
        result = apply_snapshot(
            self.season,
            [RemoteCompetition(id=1, name="Direct", teams=(), matches=())],
        )
        self.assertEqual(result.created, {"division": 1, "stage": 1})
        self.assertEqual(
            self.season.divisions.get(upstream_id="mysideline:1").title, "Direct"
        )

    def test_season_without_url(self):
        self.season.upstream_url = None
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(self.season.upstream_enabled, False)

    def test_competition_without_url(self):
        self.season.competition.upstream_url = None
        self.season.competition.save()
        self.assertEqual(self.season.upstream_backend, None)
        with self.assertRaises(ValueError):
            self.sync()


class InvocationTests(SyncTestCase):
    def test_synchronise_all_isolates_failures(self):
        self.remote.add_competition(100, "Mens Div 1")
        other_url = "https://tfa.mysideline.com.au/competitions/association/999"
        other = factories.SeasonFactory.create(
            competition__upstream_url=other_url,
            upstream_url=other_url + "?season=2026",
            timezone=SYDNEY,
        )
        factories.SeasonFactory.create(
            competition=self.season.competition, upstream_url=SEASON_URL, enabled=False
        )
        factories.SeasonFactory.create(
            competition=self.season.competition, upstream_url=SEASON_URL, complete=True
        )
        factories.SeasonFactory.create(
            competition=self.season.competition, upstream_url=None
        )
        factories.SeasonFactory.create(upstream_url=SEASON_URL)
        self.session.handlers[other.competition.upstream_url] = lambda m, u, k: (
            FakeResponse(status_code=404, text="", content_type="text/html")
        )

        results = synchronise_all({"mysideline": self.mysideline})
        self.assertEqual(list(results), [self.season.pk])
        self.assertEqual(results[self.season.pk].created, {"division": 1, "stage": 1})

    def other_provider(self):
        """A season of another provider's, linked and ready to synchronise."""
        return factories.SeasonFactory.create(
            competition__upstream_url=CCHA_URL,
            upstream_url=CCHA_MENS_URL,
            timezone=SYDNEY,
        )

    @mock.patch("tournamentcontrol.competition.upstream.sync.synchronise_season")
    def test_synchronise_all_takes_the_backends_named_and_leaves_those_excluded(
        self, synchronise
    ):
        other = self.other_provider()
        self.assertEqual(
            (self.season.upstream_backend.key, other.upstream_backend.key),
            ("mysideline", "revolutionise"),
        )
        clients = {"mysideline": self.mysideline, "revolutionise": object()}
        both = sorted([self.season.pk, other.pk])
        self.assertEqual(
            [
                sorted(synchronise_all(clients, **filters))
                for filters in (
                    {},
                    {"backends": ["revolutionise"]},
                    {"exclude_backends": ["revolutionise"]},
                    {"backends": ["mysideline", "revolutionise"]},
                    # A backend both named and excluded is excluded.
                    {
                        "backends": ["mysideline", "revolutionise"],
                        "exclude_backends": ["mysideline"],
                    },
                    {"backends": []},
                    {"exclude_backends": []},
                )
            ],
            [both, [other.pk], [self.season.pk], both, [other.pk], [], both],
        )

    @mock.patch("tournamentcontrol.competition.upstream.sync.synchronise_season")
    def test_synchronise_all_makes_no_client_for_a_backend_it_leaves(self, synchronise):
        self.other_provider()
        with mock.patch(
            "tournamentcontrol.competition.upstream.backends.revolutionise."
            "RevolutioniseBackend.new_client"
        ) as new_client:
            synchronise_all(
                {"mysideline": self.mysideline}, exclude_backends=["revolutionise"]
            )
        self.assertEqual(new_client.call_count, 0)

    @mock.patch("tournamentcontrol.competition.tasks._upstream_synchronise_all")
    def test_task_for_every_season_passes_its_filters_on(self, synchronise):
        synchronise.return_value = {}
        synchronise_upstream.delay().get()
        synchronise_upstream.delay(backends=["revolutionise"]).get()
        synchronise_upstream.delay(exclude_backends=["revolutionise"]).get()
        self.assertEqual(
            synchronise.call_args_list,
            [
                mock.call(backends=None, exclude_backends=None),
                mock.call(backends=["revolutionise"], exclude_backends=None),
                mock.call(backends=None, exclude_backends=["revolutionise"]),
            ],
        )

    @mock.patch("tournamentcontrol.competition.tasks._upstream_synchronise_season")
    def test_task(self, synchronise):
        synchronise.return_value = apply_snapshot(self.season, [])
        self.assertEqual(
            synchronise_upstream_season.delay(self.season.pk).get(),
            {
                "created": {},
                "updated": {},
                "deleted": {},
                "detached": {},
                "warnings": [],
            },
        )
        synchronise.assert_called_once_with(self.season)

    @mock.patch(
        "tournamentcontrol.competition.upstream.backends.mysideline.MySidelineBackend.new_client"
    )
    def test_command(self, new_client):
        new_client.return_value = self.mysideline
        self.remote.add_competition(100, "Mens Div 1")
        stdout = StringIO()
        call_command("synchronise_upstream", self.season.pk, stdout=stdout)
        self.assertEqual(
            stdout.getvalue(),
            f"season {self.season.pk}: created: division=1, stage=1; updated: -; "
            "deleted: -; detached: -\n",
        )
        self.assertEqual(
            self.season.divisions.get(upstream_id="mysideline:100").title, "Mens Div 1"
        )

        with self.assertRaises(CommandError):
            call_command("synchronise_upstream", self.season.pk + 1000)

        self.session.exception = requests.ConnectionError("boom")
        with self.assertRaises(CommandError):
            call_command("synchronise_upstream", self.season.pk, stderr=StringIO())


class StateCupTests(TestCase):
    """
    Import the captured NSW State Cup 2025 -- a complete, pooled tournament
    with finals -- and check the hierarchy against what MySideline shows.
    """

    def setUp(self):
        super().setUp()
        self.season = factories.SeasonFactory.create(
            title="2025",
            timezone=SYDNEY,
            competition__title="NSW State Cup",
            competition__upstream_url=STATE_CUP_URL,
            upstream_url=STATE_CUP_SEASON_URL,
        )
        self.client = MySidelineClient(session=state_cup_session())

    def test_import(self):
        result = synchronise_season(self.season, self.client)
        self.assertEqual(result.warnings, [])
        self.assertEqual(result.created["division"], 21)
        self.assertEqual(Team.objects.count(), 242)
        self.assertEqual(Match.objects.count(), 959)

        mens_open_b = self.season.divisions.get(upstream_id="mysideline:65396604")
        self.assertEqual(mens_open_b.title, "2025 SC Men's Open B")
        self.assertEqual(mens_open_b.teams.count(), 31)
        regular = mens_open_b.stages.get(title=REGULAR_STAGE_TITLE)
        self.assertEqual(
            list(regular.pools.values_list("title", flat=True)),
            ["Pool C", "Pool A", "Pool D", "Pool B"],
        )
        finals = mens_open_b.stages.get(title=FINALS_STAGE_TITLE)
        self.assertEqual(finals.matches.count(), 21)
        self.assertEqual(finals.keep_ladder, False)
        self.assertEqual(finals.ladder_summary.count(), 0)
        self.assertEqual(finals.matches.filter(label="Bowl Grand Final").count(), 1)

        # Byes reported with a capitalised status are still processed.
        self.assertEqual(
            Match.objects.filter(is_bye=True, bye_processed=True).count(),
            Match.objects.filter(is_bye=True).count(),
        )
        self.assertEqual(Match.objects.filter(is_forfeit=True).count(), 3)

        # Ladder for Men's Open A pool A matches MySideline's own ladder
        # (Events Ladder - NSWTA: 4 for a win, 2 for a draw, 0 for a loss).
        mens_open_a = self.season.divisions.get(upstream_id="mysideline:65396575")
        self.assertEqual(mens_open_a.points_formula, "4*win + 2*draw + 4*forfeit_for")
        ladder = LadderSummary.objects.filter(
            stage__division=mens_open_a, stage_group__title="Pool A"
        ).order_by("-points", "-difference")
        self.assertEqual(
            [
                (
                    row.team.title,
                    row.played,
                    row.win,
                    int(row.points),
                    int(row.difference),
                )
                for row in ladder
            ],
            [
                ("2025 SC Doyalson MOA", 5, 5, 20, 13),
                ("2025 SC Parramatta MOA", 5, 4, 16, 10),
                ("2025 SC Central Coast MOA", 5, 3, 12, 6),
                ("2025 SC Wests MOA", 5, 2, 8, 1),
                ("2025 SC Penrith MOA", 5, 1, 4, -16),
                ("2025 SC Hills MOA", 5, 0, 0, -14),
            ],
        )

        # "Men's 55s" and "Mens 55s" slugify identically.
        self.assertEqual(
            list(
                self.season.divisions.filter(title__contains="55s")
                .order_by("order")
                .values_list("title", "slug")
            ),
            [
                ("2025 SC Men's 55s", "2025-sc-mens-55s"),
                ("2025 SC Mens 55s", "2025-sc-mens-55s-2"),
            ],
        )

        result = synchronise_season(self.season, self.client)
        self.assertEqual(result.created, {})
        self.assertEqual(result.updated, {})
        self.assertEqual(result.deleted, {})


class AdminTests(WarmCachesMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.superuser = UserFactory.create(is_staff=True, is_superuser=True)
        self.season = factories.SeasonFactory.create(
            competition__upstream_url=ASSOCIATION_URL,
            upstream_url=ASSOCIATION_URL + "?season=2025",
        )
        self.args = (self.season.competition_id, self.season.pk)

    def test_login_required(self):
        self.assertLoginRequired(
            "admin:fixja:competition:season:upstream-sync", *self.args
        )

    # The edit pages cost the same every time, with the caches warm.
    def get_competition_edit(self):
        self.warm_caches()
        with self.assertNumQueries(by_shell(workbook=18, explorer=15)):
            self.get_check_200(
                "admin:fixja:competition:edit", self.season.competition_id
            )

    def get_season_edit(self):
        self.warm_caches()
        with self.assertNumQueries(by_shell(workbook=24, explorer=20)):
            self.get_check_200("admin:fixja:competition:season:edit", *self.args)

    def test_forms_show_mysideline_fields(self):
        with self.login(self.superuser):
            self.get_competition_edit()
            self.assertResponseContains(upstream_url_input(ASSOCIATION_URL))
            self.get_season_edit()
            self.assertResponseContains(
                upstream_url_input(f"{ASSOCIATION_URL}?season=2025")
            )

    def test_season_list_shows_button(self):
        sync = self.reverse("admin:fixja:competition:season:upstream-sync", *self.args)
        with self.login(self.superuser):
            self.get_competition_edit()
            self.assertResponseContains(
                by_shell(
                    workbook=(
                        f'<a href="{sync}"><svg class="wb-icon" aria-hidden="true" '
                        'focusable="false"><use href="/static/touchtechnology/admin/'
                        'workbook/icons.svg#refresh-cw"></use></svg>'
                        "Sync with MySideline</a>"
                    ),
                    explorer=(
                        f'<a href="{sync}"><svg class="icon" aria-hidden="true" '
                        'focusable="false"><use href="/static/touchtechnology/admin/'
                        'explorer/img/icons.svg#refresh"></use></svg>'
                        "Synchronise from MySideline</a>"
                    ),
                )
            )

    @mock.patch("tournamentcontrol.competition.admin.synchronise_upstream_season")
    def test_sync_view(self, task):
        with self.login(self.superuser):
            self.assertGoodView(
                "admin:fixja:competition:season:upstream-sync", *self.args
            )
            self.assertResponseContains(
                by_shell(
                    workbook=(
                        '<button type="submit" class="wb-button wb-button-primary">'
                        '<svg class="wb-icon" aria-hidden="true" focusable="false">'
                        '<use href="/static/touchtechnology/admin/workbook/icons.svg'
                        '#refresh-cw"></use></svg>Synchronise now</button>'
                    ),
                    explorer=(
                        '<button type="submit" form="edit-form" class="button primary">'
                        '<svg class="icon" aria-hidden="true" focusable="false">'
                        '<use href="/static/touchtechnology/admin/explorer/img/icons.svg'
                        '#refresh"></use></svg><span>Synchronise now</span></button>'
                    ),
                )
            )
            self.post("admin:fixja:competition:season:upstream-sync", *self.args)
            self.assert_http_302_found()
        task.delay.assert_called_once_with(self.season.pk)

    def test_sync_view_requires_link(self):
        self.season.upstream_url = None
        self.season.save()
        with self.login(self.superuser):
            self.get("admin:fixja:competition:season:upstream-sync", *self.args)
            self.assert_http_404_not_found()

    def test_competition_form_validation(self):
        competition = self.season.competition
        data = {
            "title": competition.title,
            "slug": competition.slug,
            "enabled": True,
            "upstream_url": (
                "https://tfa.mysideline.com.au/competitions/association/6338/"
                "?season=2025&seasonTag=2"
            ),
        }
        form = CompetitionForm(data=data, instance=competition, user=self.superuser)
        self.assertEqual(form.errors.get("upstream_url"), None)
        self.assertEqual(form.cleaned_data["upstream_url"], ASSOCIATION_URL)

        form = CompetitionForm(
            data=dict(
                data,
                upstream_url="https://tfa.mysideline.com.au/competitions/69295321",
            ),
            instance=competition,
            user=self.superuser,
        )
        self.assertEqual(
            form.errors["upstream_url"],
            [
                "Enter the MySideline association URL, for example "
                "https://tfa.mysideline.com.au/competitions/association/6338"
            ],
        )

        form = CompetitionForm(
            data=dict(
                data, upstream_url="https://example.com/competitions/association/6338"
            ),
            instance=competition,
            user=self.superuser,
        )
        self.assertEqual(len(form.errors["upstream_url"]), 1)

    def test_season_form_validation(self):
        data = {
            "title": self.season.title,
            "slug": self.season.slug,
            "mode": self.season.mode,
            "live_stream_privacy": "public",
            "upstream_url": ASSOCIATION_URL + "/?seasonTag=2&season=2025",
        }
        form = SeasonForm(data=data, instance=self.season, user=self.superuser)
        self.assertEqual(form.errors, {})
        self.assertEqual(
            form.cleaned_data["upstream_url"],
            ASSOCIATION_URL + "?season=2025&seasonTag=2",
        )

        # The year is what selects the season's competitions.
        form = SeasonForm(
            data=dict(data, upstream_url=ASSOCIATION_URL),
            instance=self.season,
            user=self.superuser,
        )
        self.assertEqual(len(form.errors["upstream_url"]), 1)
        self.assertIn("must select a season", form.errors["upstream_url"][0])

        # Another association, or another provider, is not this competition.
        for url in (
            "https://tfa.mysideline.com.au/competitions/association/999?season=2025",
            "https://www.revolutionise.com.au/ccha/games/25527",
        ):
            form = SeasonForm(
                data=dict(data, upstream_url=url),
                instance=self.season,
                user=self.superuser,
            )
            self.assertEqual(len(form.errors["upstream_url"]), 1, url)

        self.season.competition.upstream_url = None
        self.season.competition.save()
        form = SeasonForm(data=data, instance=self.season, user=self.superuser)
        self.assertEqual(
            form.errors["upstream_url"],
            ["Set the upstream URL on the competition first."],
        )
        form = SeasonForm(
            data=dict(data, upstream_url=""),
            instance=self.season,
            user=self.superuser,
        )
        self.assertEqual(form.errors, {})
