"""
What REST API v1 serves of a disabled competition, a disabled season and a
draft division: nothing to the public, and everything, marked private, to
those who may preview it (``tournamentcontrol.competition.query.can_preview``).
"""

from django.test import override_settings
from guardian.shortcuts import assign_perm

from tournamentcontrol.competition.models import Competition, Division, Season
from tournamentcontrol.competition.tests import factories
from tournamentcontrol.competition.tests.test_public_visibility import (
    PREVIEWERS,
    USERS,
    VisibilityFixture,
)

COMPETITION = {"slug": "pacific-cup"}
SEASONS = {"competition_slug": "pacific-cup"}
SEASON = {**SEASONS, "slug": "pc26"}
DIVISIONS = {**SEASONS, "season_slug": "pc26"}
DIVISION = {**DIVISIONS, "slug": "mixed"}
STAGES = {**DIVISIONS, "division_slug": "mixed"}
STAGE = {**STAGES, "slug": "pool"}

# Each endpoint, and the slugs of what it lists (or the slug it serves).
LISTS = {
    "competition list": ("v1:competition:competition-list", {}),
    "season list": ("v1:competition:season-list", SEASONS),
    "division list": ("v1:competition:division-list", DIVISIONS),
    "stage list": ("v1:competition:stage-list", STAGES),
}
DETAILS = {
    "competition detail": ("v1:competition:competition-detail", COMPETITION),
    "season detail": ("v1:competition:season-detail", SEASON),
    "division detail": ("v1:competition:division-detail", DIVISION),
    "stage detail": ("v1:competition:stage-detail", STAGE),
}
# The endpoints under each hidden thing: these list nothing, or serve 404.
UNDER = {
    "competition": set(LISTS) - {"competition list"} | set(DETAILS),
    "season": {"division list", "stage list", "season detail"}
    | {"division detail", "stage detail"},
    "division": {"stage list", "division detail", "stage detail"},
}
# The slug each list under a hidden thing shows to a previewer.
LIST_SLUG = {"season list": "pc26", "division list": "mixed", "stage list": "pool"}
# The endpoint that lists the hidden thing itself, and the slug it lists.
LISTED_IN = {
    "competition": ("competition list", "pacific-cup"),
    "season": ("season list", "pc26"),
    "division": ("division list", "mixed"),
}
# The endpoint whose nested list names the hidden thing, the field, the slug.
NESTED_IN = {
    "season": ("competition detail", "seasons", "pc26"),
    "division": ("season detail", "divisions", "mixed"),
}


def slugs(data):
    return {item["slug"] for item in data}


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class RestVisibilityTests(VisibilityFixture):
    def hide(self, kind):
        if kind == "competition":
            Competition.objects.filter(pk=self.competition.pk).update(enabled=False)
        else:
            super().hide(kind)

    def assertPublicResponse(self, response):
        self.assertNotIn("private", response.get("Cache-Control", ""))

    def test_everything_is_served_to_begin_with(self):
        for endpoint, (name, kwargs) in {**LISTS, **DETAILS}.items():
            with self.subTest(endpoint=endpoint):
                response = self.fetch("anonymous", name, **kwargs)
                self.assert_http_200_ok(response)
                self.assertPublicResponse(response)

    def test_endpoints_under_a_hidden_thing(self):
        endpoints = {**LISTS, **DETAILS}
        for kind in ("competition", "season", "division"):
            self.hide(kind)
            for endpoint in sorted(UNDER[kind]):
                name, kwargs = endpoints[endpoint]
                for user in USERS:
                    with self.subTest(hidden=kind, endpoint=endpoint, user=user):
                        response = self.fetch(user, name, **kwargs)
                        if user in PREVIEWERS.get(kind, ()):
                            self.assert_http_200_ok(response)
                            self.assertPreview(response)
                            if endpoint in LISTS:
                                self.assertIn(
                                    LIST_SLUG[endpoint], slugs(response.json())
                                )
                        elif endpoint in LISTS:
                            self.assert_http_200_ok(response)
                            self.assertEqual(response.json(), [])
                        else:
                            self.assert_http_404_not_found(response)
            self.reveal()

    def test_lists_leave_out_a_hidden_thing(self):
        endpoints = {**LISTS, **DETAILS}
        for kind in ("competition", "season", "division"):
            self.hide(kind)
            endpoint, slug = LISTED_IN[kind]
            name, kwargs = endpoints[endpoint]
            for user in USERS:
                with self.subTest(hidden=kind, user=user):
                    response = self.fetch(user, name, **kwargs)
                    self.assert_http_200_ok(response)
                    listed = slug in slugs(response.json())
                    self.assertEqual(listed, user in PREVIEWERS.get(kind, ()))
                    if user == "anonymous":
                        self.assertPublicResponse(response)
            self.reveal()

    def test_nested_lists_leave_out_a_hidden_thing(self):
        endpoints = {**LISTS, **DETAILS}
        for kind in ("season", "division"):
            self.hide(kind)
            endpoint, field, slug = NESTED_IN[kind]
            name, kwargs = endpoints[endpoint]
            for user in USERS:
                with self.subTest(hidden=kind, user=user):
                    response = self.fetch(user, name, **kwargs)
                    self.assert_http_200_ok(response)
                    listed = slug in slugs(response.json()[field])
                    self.assertEqual(listed, user in PREVIEWERS[kind])
                    if user == "anonymous":
                        self.assertPublicResponse(response)
            self.reveal()

    def test_a_disabled_competition_is_hidden_from_everyone(self):
        self.hide("competition")
        for user in USERS:
            with self.subTest(user=user):
                name, kwargs = DETAILS["competition detail"]
                self.assert_http_404_not_found(self.fetch(user, name, **kwargs))
                response = self.fetch(user, "v1:competition:competition-list")
                self.assertEqual(slugs(response.json()), set())

    def test_object_permission_lets_staff_preview_that_division_only(self):
        editor = factories.UserFactory.create(is_staff=True)
        assign_perm("competition.change_division", editor, self.division)
        other = factories.DivisionFactory.create(season=self.season, draft=True)
        self.hide("division")
        with self.login(editor):
            self.get("v1:competition:division-detail", **DIVISION)
            self.assertPreview(self.last_response)
            self.get(
                "v1:competition:division-detail", **{**DIVISIONS, "slug": other.slug}
            )
            self.assert_http_404_not_found()
            self.get("v1:competition:season-detail", **SEASON)
            self.assertEqual(
                {"mixed", other.slug} & slugs(self.last_response.json()["divisions"]),
                {"mixed"},
            )

    def reveal(self):
        Competition.objects.filter(pk=self.competition.pk).update(enabled=True)
        Season.objects.filter(pk=self.season.pk).update(enabled=True)
        Division.objects.filter(pk=self.division.pk).update(draft=False)
