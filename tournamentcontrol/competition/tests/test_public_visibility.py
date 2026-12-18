"""
What the public site shows of a disabled season and of a draft division: a
plain 404 to the public, and the page itself, marked private, to those who
may preview it (``tournamentcontrol.competition.query.can_preview``).
"""

import io
from datetime import datetime
from zoneinfo import ZoneInfo

from django.contrib.auth.models import AnonymousUser, Permission
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from guardian.shortcuts import assign_perm
from PIL import Image
from test_plus import TestCase

from tournamentcontrol.competition.models import Club, Competition, Division, Season
from tournamentcontrol.competition.query import can_preview
from tournamentcontrol.competition.tests import factories

TZ = ZoneInfo("Australia/Brisbane")
WHEN = datetime(2026, 10, 8, 19, tzinfo=TZ)

# Who sees what is hidden, for each kind of hidden object.
PREVIEWERS = {
    "season": {"season_editor", "superuser"},
    "division": {"division_editor", "superuser"},
}
USERS = ("anonymous", "staff", "season_editor", "division_editor", "superuser")


def png():
    image = io.BytesIO()
    Image.new("RGB", (32, 18), "red").save(image, format="PNG")
    return image.getvalue()


class VisibilityFixture(TestCase):
    """
    A season with two divisions. The one under test (``division``) has the
    team "Draft Dragons" and a match at a ground; the other stays public.
    """

    @classmethod
    def setUpTestData(cls):
        cls.season = factories.SeasonFactory.create(
            slug="pc26",
            slug_locked=True,
            competition__slug="pacific-cup",
            competition__slug_locked=True,
            enable_experimental_views=True,
            live_stream_thumbnail_image=png(),
        )
        cls.competition = cls.season.competition
        cls.club = factories.ClubFactory.create(slug="dragons", slug_locked=True)
        cls.competition.clubs.add(cls.club)
        cls.venue = factories.VenueFactory.create(
            season=cls.season, slug="park", slug_locked=True
        )
        cls.ground = factories.GroundFactory.create(
            venue=cls.venue, slug="field-1", slug_locked=True
        )

        cls.division = factories.DivisionFactory.create(
            season=cls.season, slug="mixed", slug_locked=True
        )
        cls.stage = factories.StageFactory.create(
            division=cls.division, slug="pool", slug_locked=True
        )
        cls.pool = factories.StageGroupFactory.create(
            stage=cls.stage, slug="a", slug_locked=True
        )
        cls.team = factories.TeamFactory.create(
            division=cls.division,
            club=cls.club,
            title="Draft Dragons",
            slug="dragons",
            slug_locked=True,
        )
        cls.match = factories.MatchFactory.create(
            stage=cls.stage,
            home_team=cls.team,
            play_at=cls.ground,
            datetime=WHEN,
            date=WHEN.date(),
            time=WHEN.time(),
            videos=["https://example.com/video"],
        )

        other = factories.StageFactory.create(division__season=cls.season)
        factories.MatchFactory.create(
            stage=other,
            home_team__title="Open Owls",
            home_team__club=cls.club,
            play_at=cls.ground,
            datetime=WHEN,
            date=WHEN.date(),
            time=WHEN.time(),
            videos=["https://example.com/other"],
        )

        cls.users = {
            "staff": factories.UserFactory.create(is_staff=True),
            "season_editor": factories.UserFactory.create(is_staff=True),
            "division_editor": factories.UserFactory.create(is_staff=True),
            "superuser": factories.SuperUserFactory.create(),
        }
        cls.users["season_editor"].user_permissions.add(
            Permission.objects.get(codename="change_season")
        )
        cls.users["division_editor"].user_permissions.add(
            Permission.objects.get(codename="change_division")
        )

    def setUp(self):
        super().setUp()
        # cache_page keeps the thumbnails, and the cache outlives each test
        cache.clear()

    def hide(self, kind):
        if kind == "season":
            Season.objects.filter(pk=self.season.pk).update(enabled=False)
        else:
            Division.objects.filter(pk=self.division.pk).update(draft=True)

    def fetch(self, user, name, **kwargs):
        if user == "anonymous":
            return self.get(name, **kwargs)
        with self.login(self.users[user]):
            return self.get(name, **kwargs)

    def assertPreview(self, response):
        self.assert_http_200_ok(response)
        self.assertIn("private", response["Cache-Control"])
        self.assertNotIn("public", response["Cache-Control"])
        self.assertIn("Cookie", response["Vary"])

    def assertNotPreview(self, response):
        # Only for the public: every page rendered for a signed-in user is
        # private already (touchtechnology.common.sites.Application.render).
        self.assertNotIn("private", response.get("Cache-Control", ""))


SEASON = {"competition": "pacific-cup", "season": "pc26"}
DIVISION = {**SEASON, "division": "mixed"}

# The pages of the division under test, and of what is in it.
DIVISION_PAGES = {
    "division": ("competition:division", DIVISION),
    "stage": ("competition:stage", {**DIVISION, "stage": "pool"}),
    "pool": ("competition:pool", {**DIVISION, "stage": "pool", "pool": "a"}),
    "team": ("competition:team", {**DIVISION, "team": "dragons"}),
    "team timeline": ("competition:team-timeline", {**DIVISION, "team": "dragons"}),
    "division feed": ("competition:calendar", DIVISION),
    "team feed": ("competition:calendar", {**DIVISION, "team": "dragons"}),
}
MATCH_PAGES = ("competition:match", "competition:match-video")

# The pages of the season, which list what is in the division under test,
# or (the season page and its thumbnail) list no division at all.
SEASON_PAGES = {
    "season": ("competition:season", SEASON),
    "fixtures": ("competition:season-fixtures", SEASON),
    "videos": ("competition:season-videos", SEASON),
    "thumbnail": ("competition:season-thumbnail", SEASON),
    "club": ("competition:club", {**SEASON, "club": "dragons"}),
    "venue": ("competition:venue", {**SEASON, "venue": "park"}),
    "ground": (
        "competition:ground",
        {**SEASON, "venue": "park", "ground": "field-1"},
    ),
    "season feed": ("competition:calendar", SEASON),
    "club feed": ("competition:calendar", {**SEASON, "club": "dragons"}),
}
# The season pages whose lists name the team of the division under test.
LISTING_PAGES = {
    "fixtures",
    "videos",
    "club",
    "venue",
    "ground",
    "season feed",
    "club feed",
}


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class PublicPageTests(VisibilityFixture):
    def pages(self):
        pages = dict(DIVISION_PAGES)
        for name in MATCH_PAGES:
            pages[name] = (name, {**DIVISION, "match": self.match.pk})
        pages["match thumbnail"] = (
            "competition:match-thumbnail",
            {**DIVISION, "match": self.match.pk},
        )
        return pages

    def test_every_page_is_public_to_begin_with(self):
        pages = {**self.pages(), **SEASON_PAGES}
        for page, (name, kwargs) in pages.items():
            with self.subTest(page=page):
                response = self.fetch("anonymous", name, **kwargs)
                self.assert_http_200_ok(response)
                self.assertNotPreview(response)

    def test_division_pages_of_a_hidden_season_or_division(self):
        for kind in ("season", "division"):
            self.hide(kind)
            for page, (name, kwargs) in self.pages().items():
                for user in USERS:
                    with self.subTest(hidden=kind, page=page, user=user):
                        response = self.fetch(user, name, **kwargs)
                        if user in PREVIEWERS[kind]:
                            self.assertPreview(response)
                        else:
                            self.assert_http_404_not_found(response)
            Season.objects.filter(pk=self.season.pk).update(enabled=True)
            Division.objects.filter(pk=self.division.pk).update(draft=False)

    def test_season_pages_of_a_disabled_season(self):
        self.hide("season")
        for page, (name, kwargs) in SEASON_PAGES.items():
            for user in USERS:
                with self.subTest(page=page, user=user):
                    response = self.fetch(user, name, **kwargs)
                    if user in PREVIEWERS["season"]:
                        self.assertPreview(response)
                    else:
                        self.assert_http_404_not_found(response)

    def test_season_pages_leave_out_a_draft_division(self):
        self.hide("division")
        for page, (name, kwargs) in SEASON_PAGES.items():
            for user in USERS:
                with self.subTest(page=page, user=user):
                    response = self.fetch(user, name, **kwargs)
                    self.assert_http_200_ok(response)
                    if page not in LISTING_PAGES:
                        if user == "anonymous":
                            self.assertNotPreview(response)
                        continue
                    content = response.content.decode()
                    self.assertIn("Open Owls", content)
                    if user in PREVIEWERS["division"]:
                        self.assertIn("Draft Dragons", content)
                        self.assertPreview(response)
                    else:
                        self.assertNotIn("Draft Dragons", content)
                        if user == "anonymous":
                            self.assertNotPreview(response)

    def test_disabled_competition_is_hidden_from_everyone(self):
        Competition.objects.filter(pk=self.competition.pk).update(enabled=False)
        pages = {**self.pages(), **SEASON_PAGES}
        for page, (name, kwargs) in pages.items():
            for user in USERS:
                with self.subTest(page=page, user=user):
                    self.fetch(user, name, **kwargs)
                    self.assert_http_404_not_found()

    def test_object_permission_lets_staff_preview_that_object_only(self):
        editor = factories.UserFactory.create(is_staff=True)
        assign_perm("competition.change_division", editor, self.division)
        other = factories.DivisionFactory.create(season=self.season, draft=True)
        self.hide("division")
        with self.login(editor):
            self.get("competition:division", **DIVISION)
            self.assertPreview(self.last_response)
            self.get("competition:season-fixtures", **SEASON)
            self.assertIn("Draft Dragons", self.last_response.content.decode())
            self.get("competition:division", **{**SEASON, "division": other.slug})
            self.assert_http_404_not_found()

    def test_object_permission_needs_a_staff_user(self):
        user = factories.UserFactory.create()
        assign_perm("competition.change_division", user, self.division)
        self.hide("division")
        with self.login(user):
            self.get("competition:division", **DIVISION)
        self.assert_http_404_not_found()

    def test_preview_of_a_thumbnail_is_not_cached_for_the_public(self):
        self.hide("division")
        kwargs = {**DIVISION, "match": self.match.pk}
        with self.login(self.users["superuser"]):
            self.get("competition:match-thumbnail", **kwargs)
        self.assertPreview(self.last_response)
        self.get("competition:match-thumbnail", **kwargs)
        self.assert_http_404_not_found()

    def test_preview_of_a_season_thumbnail_is_not_cached_for_the_public(self):
        self.hide("season")
        with self.login(self.users["superuser"]):
            self.get("competition:season-thumbnail", **SEASON)
        self.assertPreview(self.last_response)
        self.get("competition:season-thumbnail", **SEASON)
        self.assert_http_404_not_found()


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class SeasonClubsTests(VisibilityFixture):
    """
    The season page's ``clubs`` list (#730): only clubs with a team in a
    division the user may see, ordered by title, each with its
    ``team_count`` in those divisions.
    """

    def add_club(self, title, slug, division):
        club = factories.ClubFactory.create(title=title, slug=slug, slug_locked=True)
        self.competition.clubs.add(club)
        factories.TeamFactory.create(division=division, club=club)
        return club

    def public_division(self):
        return Division.objects.exclude(pk=self.division.pk).get()

    def clubs_for(self, user):
        response = self.fetch(user, "competition:season", **SEASON)
        self.assert_http_200_ok(response)
        return response, {
            club.slug: club.team_count for club in response.context["clubs"]
        }

    def test_club_with_only_draft_teams_is_left_out_for_the_public(self):
        self.add_club("Secret Club", "secret", self.division)
        self.hide("division")
        for user in ("anonymous", "staff", "season_editor"):
            with self.subTest(user=user):
                response, clubs = self.clubs_for(user)
                # The fixture club keeps only its public-division team.
                self.assertEqual(clubs, {"dragons": 1})
                self.assertNotIn("Secret Club", response.content.decode())
        for user in ("division_editor", "superuser"):
            with self.subTest(user=user):
                response, clubs = self.clubs_for(user)
                self.assertEqual(clubs, {"dragons": 2, "secret": 1})
                self.assertPreview(response)

    def test_draft_clubs_mark_the_season_page_a_preview(self):
        # A previewer sees the draft division's clubs, and the response
        # is marked a preview (Cache-Control: private, Vary: Cookie), so
        # a whole-site cache cannot store it and serve it to the public.
        # The public neither sees the club nor gets a preview response.
        self.add_club("Secret Club", "secret", self.division)
        self.hide("division")

        response, clubs = self.clubs_for("anonymous")
        self.assertEqual(clubs, {"dragons": 1})
        self.assertNotIn("Secret Club", response.content.decode())
        self.assertNotPreview(response)

        response, clubs = self.clubs_for("division_editor")
        self.assertEqual(clubs, {"dragons": 2, "secret": 1})
        self.assertIn("Secret Club", response.content.decode())
        self.assertPreview(response)

    def test_clubs_are_ordered_and_other_seasons_are_left_out(self):
        Club.objects.filter(pk=self.club.pk).update(title="Zebra")
        division = self.public_division()
        self.add_club("banana", "banana", division)
        self.add_club("Apple", "apple-b", division)
        self.add_club("apple", "apple-a", division)
        other_season = factories.SeasonFactory.create(competition=self.competition)
        other_division = factories.DivisionFactory.create(season=other_season)
        self.add_club("Aardvark", "aardvark", other_division)

        response = self.fetch("anonymous", "competition:season", **SEASON)
        self.assert_http_200_ok(response)
        self.assertEqual(
            [club.slug for club in response.context["clubs"]],
            ["apple-a", "apple-b", "banana", "dragons"],
        )

    def test_clubs_list_costs_one_query_and_shows_the_team_count(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.fetch("anonymous", "competition:season", **SEASON)
        self.assert_http_200_ok(response)
        club_queries = [
            query for query in queries if 'FROM "competition_club"' in query["sql"]
        ]
        self.assertEqual(len(club_queries), 1)
        # Both of the fixture club's teams are in public divisions here.
        self.assertIn("(2 teams)", response.content.decode())
        # Reading the evaluated list and its counts asks nothing more.
        with self.assertNumQueries(0):
            self.assertEqual(
                [club.team_count for club in response.context["clubs"]], [2]
            )

    def test_every_listed_club_link_answers_200(self):
        self.add_club("Banana Club", "banana", self.public_division())
        response = self.fetch("anonymous", "competition:season", **SEASON)
        self.assert_http_200_ok(response)
        for club in response.context["clubs"]:
            with self.subTest(club=club.slug):
                self.get("competition:club", **SEASON, club=club.slug)
                self.assert_http_200_ok()

    def test_clubs_section_is_absent_without_a_club_team(self):
        season = factories.SeasonFactory.create(
            competition=self.competition, slug="empty26", slug_locked=True
        )
        division = factories.DivisionFactory.create(season=season)
        factories.TeamFactory.create(division=division, club=None)
        self.get("competition:season", competition="pacific-cup", season="empty26")
        self.assert_http_200_ok()
        self.assertNotIn('id="clubs"', self.last_response.content.decode())


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.live_urls")
class ScoreboardTests(VisibilityFixture):
    """
    A ground's scoreboard is a screen, not a link: it is served for a hidden
    competition, season or division, on purpose, to anyone.
    """

    def test_scoreboard_of_a_hidden_competition_is_still_served(self):
        hidden = (
            (Competition, self.competition.pk, "enabled", False),
            (Season, self.season.pk, "enabled", False),
            (Division, self.division.pk, "draft", True),
        )
        kwargs = {**SEASON, "ground": "field-1"}
        names = (
            "compops:scoreboard",
            "compops:scoreboard-overlay",
            "compops:scoreboard-board",
        )
        for model, pk, field, value in hidden:
            model.objects.filter(pk=pk).update(**{field: value})
            for name in names:
                with self.subTest(hidden=model.__name__, page=name):
                    self.get(name, **kwargs)
                    self.assert_http_200_ok()
            model.objects.filter(pk=pk).update(**{field: not value})


class CanPreviewTests(VisibilityFixture):
    def test_who_may_preview(self):
        cases = {
            "staff": (False, False),
            "season_editor": (True, False),
            "division_editor": (False, True),
            "superuser": (True, True),
        }
        for user, expected in cases.items():
            with self.subTest(user=user):
                user = self.users[user]
                self.assertEqual(
                    (can_preview(user, self.season), can_preview(user, self.division)),
                    expected,
                )

    def test_inactive_superuser_may_not_preview(self):
        user = factories.SuperUserFactory.create(is_active=False)
        self.assertEqual(can_preview(user, Season), False)

    def test_visible_to(self):
        self.hide("division")
        other = Division.objects.exclude(pk=self.division.pk).get()
        editor = factories.UserFactory.create(is_staff=True)
        assign_perm("competition.change_division", editor, self.division)
        cases = {
            "staff": {other},
            "division_editor": {other, self.division},
            "superuser": {other, self.division},
        }
        for user, expected in cases.items():
            with self.subTest(user=user):
                visible = Division.objects.visible_to(self.users[user])
                self.assertEqual(set(visible), expected)
        self.assertEqual(
            set(Division.objects.visible_to(editor)), {other, self.division}
        )

    def test_visible_to_asks_nothing_more_for_the_public(self):
        with self.assertNumQueries(0):
            Division.objects.visible_to(AnonymousUser())
            Season.objects.visible_to(AnonymousUser())
