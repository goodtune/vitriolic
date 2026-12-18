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
from django.test import override_settings
from guardian.shortcuts import assign_perm
from PIL import Image
from test_plus import TestCase

from tournamentcontrol.competition.models import Competition, Division, Season
from tournamentcontrol.competition.query import can_preview
from tournamentcontrol.competition.sites import competition as competition_site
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
class SeasonNavigationListTests(VisibilityFixture):
    """
    Every season navigation list applies the public rule for everybody: an
    enabled season is listed and a disabled one is not, even though a
    disabled season remains reachable by address to those who may preview
    it. Whole-site caching makes per-user lists risky, so editors reach a
    hidden season by its address or from the admin.
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        Season.objects.filter(pk=cls.season.pk).update(title="Current Season")
        cls.other_season = factories.SeasonFactory.create(
            competition=cls.competition,
            title="Other Public Season",
            slug="other-public",
            slug_locked=True,
            enabled=True,
        )
        cls.hidden_season = factories.SeasonFactory.create(
            competition=cls.competition,
            title="Hidden Season",
            slug="hidden-season",
            slug_locked=True,
            enabled=False,
        )

    def test_index_lists_only_public_seasons(self):
        for user in ("anonymous", "superuser"):
            with self.subTest(user=user):
                response = self.fetch(user, "competition:index")
                self.assert_http_200_ok(response)
                content = response.content.decode()
                self.assertIn("Current Season", content)
                self.assertIn("Other Public Season", content)
                self.assertNotIn("Hidden Season", content)

    def test_competition_page_lists_only_public_seasons(self):
        response = self.fetch(
            "anonymous", "competition:competition", competition="pacific-cup"
        )
        self.assert_http_200_ok(response)
        content = response.content.decode()
        self.assertIn("Current Season", content)
        self.assertIn("Other Public Season", content)
        self.assertNotIn("Hidden Season", content)

    def test_index_seasons_come_from_the_one_prefetch(self):
        # The index list is CompetitionSite.competitions: the competitions,
        # then their seasons in a single prefetch. public() is a filter in
        # that prefetch, so hiding a disabled season costs no extra query.
        with self.assertNumQueries(2):
            slugs = {
                season.slug
                for competition in competition_site.competitions
                for season in competition.seasons.all()
            }
        self.assertEqual(slugs, {"pc26", "other-public"})

    def test_competition_page_seasons_are_prefetched(self):
        # competition_by_slug prefetches the competition's seasons with
        # navigation().public(); reading the list the template loops over
        # asks nothing more of the database.
        response = self.fetch(
            "anonymous", "competition:competition", competition="pacific-cup"
        )
        self.assert_http_200_ok(response)
        with self.assertNumQueries(0):
            slugs = {
                season.slug
                for season in response.context["competition"].seasons.all()
            }
        self.assertEqual(slugs, {"pc26", "other-public"})

    def test_season_page_seasons_context_lists_only_public_seasons(self):
        response = self.fetch("anonymous", "competition:season", **SEASON)
        self.assert_http_200_ok(response)
        with self.assertNumQueries(1):
            slugs = {season.slug for season in response.context["seasons"]}
        self.assertEqual(slugs, {"pc26", "other-public"})

    def test_season_page_other_seasons_context_lists_only_public_seasons(self):
        response = self.fetch("anonymous", "competition:season", **SEASON)
        self.assert_http_200_ok(response)
        with self.assertNumQueries(1):
            slugs = {season.slug for season in response.context["other_seasons"]}
        self.assertEqual(slugs, {"other-public"})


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
