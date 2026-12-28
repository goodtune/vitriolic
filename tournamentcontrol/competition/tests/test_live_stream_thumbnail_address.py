"""
The address of a season's or match's live stream thumbnail is no longer used:
the picture itself is stored. The ``live_stream_thumbnail`` columns stay until
a later release drops them, so that a process still on the release before
``0083`` can go on reading and writing them.
"""

import io

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import TransactionTestCase
from PIL import Image
from test_plus import TestCase

from touchtechnology.admin.tests.shells import per_shell
from tournamentcontrol.competition.models import Match, Season
from tournamentcontrol.competition.tests import factories

BEFORE = ("competition", "0082_person_remove_personal_details")
AFTER = ("competition", "0083_remove_live_stream_thumbnail")

COLUMN = "live_stream_thumbnail"
SEASON_ADDRESS = "https://example.com/season.jpg"
MATCH_ADDRESS = "https://example.com/match.jpg"


def old_models(apps=None):
    """``Season`` and ``Match`` as the release before ``0083`` has them."""
    if apps is None:
        apps = MigrationLoader(connection).project_state(BEFORE).apps
    return (
        apps.get_model("competition", "Season"),
        apps.get_model("competition", "Match"),
    )


def create_with_addresses(competition, stage, apps=None):
    """A season and a match, added by the release before ``0083``."""
    OldSeason, OldMatch = old_models(apps)
    season = OldSeason.objects.create(
        competition_id=competition.pk,
        title="Old season",
        slug="old-season",
        order=100,
        live_stream_thumbnail=SEASON_ADDRESS,
    )
    match = OldMatch.objects.create(
        stage_id=stage.pk, round=1, live_stream_thumbnail=MATCH_ADDRESS
    )
    return season, match


def addresses(season, match, apps=None):
    """What the two columns hold for the season and the match."""
    OldSeason, OldMatch = old_models(apps)
    return (
        OldSeason.objects.values_list(COLUMN, flat=True).get(pk=season.pk),
        OldMatch.objects.values_list(COLUMN, flat=True).get(pk=match.pk),
    )


def nullable_columns():
    """Whether the column allows NULL, for each table that has it."""
    result = {}
    with connection.cursor() as cursor:
        for model in (Season, Match):
            table = model._meta.db_table
            for column in connection.introspection.get_table_description(cursor, table):
                if column.name == COLUMN:
                    result[table] = column.null_ok
    return result


KEPT = {"competition_season": True, "competition_match": True}


class ModelTests(TestCase):
    def test_models_have_no_address(self):
        for model in (Season, Match):
            with self.subTest(model=model.__name__):
                names = {field.name for field in model._meta.get_fields()}
                self.assertEqual(names & {COLUMN}, set())


class PreviousReleaseTests(TestCase):
    """The release before ``0083`` still reads and writes the columns."""

    @classmethod
    def setUpTestData(cls):
        cls.stage = factories.StageFactory.create()
        cls.competition = cls.stage.division.season.competition

    def test_columns_are_kept_and_nullable(self):
        self.assertEqual(nullable_columns(), KEPT)

    def test_old_release_writes_the_addresses(self):
        season, match = create_with_addresses(self.competition, self.stage)
        self.assertEqual(addresses(season, match), (SEASON_ADDRESS, MATCH_ADDRESS))

    def test_current_models_create_rows_without_them(self):
        match = factories.MatchFactory.create(stage=self.stage)
        self.assertEqual(addresses(self.stage.division.season, match), (None, None))

    def test_current_models_leave_stored_addresses_alone(self):
        old_season, old_match = create_with_addresses(self.competition, self.stage)
        season = Season.objects.get(pk=old_season.pk)
        season.title = "Renamed"
        season.save()
        match = Match.objects.get(pk=old_match.pk)
        match.label = "Final"
        match.save()
        self.assertEqual(
            (
                Season.objects.get(pk=season.pk).title,
                Match.objects.get(pk=match.pk).label,
            ),
            ("Renamed", "Final"),
        )
        self.assertEqual(addresses(season, match), (SEASON_ADDRESS, MATCH_ADDRESS))


class MigrationTests(TransactionTestCase):
    """``0083`` keeps the stored addresses, forwards and backwards."""

    def tearDown(self):
        # Leave the schema as every other test expects it.
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_reverse_and_forward(self):
        stage = factories.StageFactory.create()
        added = factories.MatchFactory.create(stage=stage)

        executor = MigrationExecutor(connection)
        executor.migrate([BEFORE])
        apps = executor.loader.project_state(BEFORE).apps

        with self.subTest("reversed"):
            self.assertEqual(nullable_columns(), KEPT)
            self.assertEqual(
                addresses(stage.division.season, added, apps), (None, None)
            )

        season, match = create_with_addresses(
            stage.division.season.competition, stage, apps
        )

        executor = MigrationExecutor(connection)
        executor.migrate([AFTER])

        with self.subTest("applied again"):
            self.assertEqual(nullable_columns(), KEPT)
            self.assertEqual(addresses(season, match), (SEASON_ADDRESS, MATCH_ADDRESS))


@per_shell
class AdminFormTests(TestCase):
    """The season and match forms save, and still take a picture."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = factories.SuperUserFactory.create()
        cls.stage = factories.StageFactory.create(division__season__live_stream=True)
        cls.season = cls.stage.division.season
        cls.match = factories.MatchFactory.create(
            stage=cls.stage,
            home_team__division=cls.stage.division,
            away_team__division=cls.stage.division,
        )
        image = io.BytesIO()
        Image.new("RGB", (32, 18), "red").save(image, format="PNG")
        cls.picture = image.getvalue()

    def upload(self):
        return SimpleUploadedFile("new.png", self.picture, content_type="image/png")

    def assertFormHasOnlyThePicture(self):
        self.assertEqual(
            [name for name in self.get_context("form").fields if "thumbnail" in name],
            ["live_stream_thumbnail_image"],
        )

    def test_season(self):
        edit = self.season.url_names["edit"]
        with self.login(self.superuser):
            self.get_check_200(edit.url_name, *edit.args)
            self.assertFormHasOnlyThePicture()
            self.post(
                edit.url_name,
                *edit.args,
                data={
                    "title": "Renamed",
                    "slug": self.season.slug,
                    "mode": self.season.mode,
                    "timezone": "Australia/Sydney",
                    "live_stream_privacy": "public",
                    "live_stream_thumbnail_image": self.upload(),
                },
            )
            self.assert_http_302_found(url=str(self.season.competition.urls["edit"]))
        self.season.refresh_from_db()
        self.assertEqual(self.season.title, "Renamed")
        self.assertEqual(bytes(self.season.live_stream_thumbnail_image), self.picture)

    def test_match(self):
        edit = self.match.url_names["edit"]
        with self.login(self.superuser):
            self.get_check_200(edit.url_name, *edit.args)
            self.assertFormHasOnlyThePicture()
            self.post(
                edit.url_name,
                *edit.args,
                data={
                    "home_team": self.match.home_team.pk,
                    "away_team": self.match.away_team.pk,
                    "label": "Final",
                    "round": 1,
                    "date": "2026-10-08",
                    "include_in_ladder": "0",
                    "live_stream": "0",
                    "live_stream_thumbnail_image": self.upload(),
                },
            )
            self.assert_http_302_found(url=str(self.stage.urls["edit"]))
        self.match.refresh_from_db()
        self.assertEqual(self.match.label, "Final")
        self.assertEqual(bytes(self.match.live_stream_thumbnail_image), self.picture)
