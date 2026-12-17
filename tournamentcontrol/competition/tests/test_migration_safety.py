"""
A migration of the library must not add a NOT NULL column without a database
default.

A deploy runs old and new code against one database for a while: extra workers
upgraded after the web tier, instances still serving after a pre-deploy
migrate, a rollback after the migration has run. The old code leaves the new
column out of its INSERT, so the database has to supply a value.
"""

from django.apps import apps
from django.db import migrations, models
from django.db.migrations.loader import MigrationLoader
from django.db.models.fields import NOT_PROVIDED
from django.test import SimpleTestCase

#: The packages whose apps' migrations are the library's own.
PACKAGES = ("touchtechnology.", "tournamentcontrol.")

#: Every migration that existed when the guard was added. Never add a new
#: migration here without a reviewer agreeing to it: give the field a
#: ``db_default=`` or ``null=True`` instead.
EXEMPT = frozenset(
    {
        ("common", "0001_initial"),
        ("common", "0002_sitemapnode_last_modified"),
        ("common", "0003_drop_pythonpackage"),
        ("common", "0004_sitemapnode_kwargs"),
        ("common", "0005_sitemapnode_populate_kwargs"),
        ("common", "0006_model_definition_sync"),
        ("common", "0007_auto_20220808_1144"),
        ("content", "0001_initial"),
        ("content", "0002_last_modified"),
        ("content", "0003_auto_20160831_0608"),
        ("content", "0004_remove_placeholderkeywordargument"),
        ("content", "0005_model_definition_sync"),
        ("content", "0006_list_ordering"),
        ("content", "0007_file_permissions"),
        ("content", "0008_add_file_permission"),
        ("news", "0001_initial"),
        ("news", "0002_article_last_modified"),
        ("news", "0003_category_last_modified"),
        ("news", "0004_model_definition_sync"),
        ("news", "0005_auto_20191122_1340"),
        ("news", "0006_article_copy_field"),
        ("news", "0007_article_copy_field_data"),
        ("news", "0008_delete_articlecontent"),
        ("news", "0009_translation"),
        ("news", "0010_migrate_unique_together_to_constraints"),
        ("news", "0011_list_ordering"),
        ("competition", "0001_initial"),
        ("competition", "0002_division_draft"),
        ("competition", "0003_division_draft_data"),
        ("competition", "0004_alter_person_gender"),
        ("competition", "0005_alter_club_facebook_youtube_position"),
        ("competition", "0006_sportingpulse_import_fields"),
        ("competition", "0007_match_videos"),
        ("competition", "0008_nullable_statistics"),
        ("competition", "0009_remove_byeteam"),
        ("competition", "0010_remove_match_video_approved_by"),
        ("competition", "0011_custom_twitter_ladderpoints_fields"),
        ("competition", "0012_hashtag_include_symbol"),
        ("competition", "0013_statistic_played_field"),
        ("competition", "0014_match_play_at_blank"),
        ("competition", "0015_person_user_relation"),
        ("competition", "0016_season_forfeit_notifications"),
        ("competition", "0017_ranking_feature"),
        ("competition", "0018_resync_field_and_model_defs"),
        ("competition", "0019_auto_20161210_0922"),
        ("competition", "0020_competition__add__person_uuid"),
        ("competition", "0021_competition__data__person_uuid"),
        ("competition", "0022_competition__remove__person_id"),
        ("competition", "0023_competition__add__match_uuid"),
        ("competition", "0023_competition__add__match_uuid_data"),
        ("competition", "0023_competition__add__match_uuid_finalize"),
        ("competition", "0024_auto_20170203_0619"),
        ("competition", "0025_matchvideo_baseline"),
        ("competition", "0026_matchvideo"),
        ("competition", "0027_matchvideo_data"),
        ("competition", "0028_drop_matchvideo"),
        ("competition", "0029_seasonreferee"),
        ("competition", "0030_match_referees"),
        ("competition", "0031_model_definition_sync"),
        ("competition", "0032_resave_all_matches"),
        ("competition", "0033_matchscoresheet"),
        ("competition", "0034_orderedsitemapnode_add_copy_field"),
        ("competition", "0035_season_disable_calendar"),
        ("competition", "0036_auto_20191122_1340"),
        ("competition", "0037_alter_match_evaluated"),
        ("competition", "0038_match_live_stream"),
        ("competition", "0039_season_live_stream"),
        ("competition", "0040_season_live_stream_privacy"),
        ("competition", "0041_ground_live_stream"),
        ("competition", "0042_ground_external_identifier"),
        ("competition", "0043_alter_ground_external_identifier"),
        ("competition", "0044_match_live_stream_bind"),
        ("competition", "0045_ground_stream_key"),
        ("competition", "0046_alter_match_live_stream_bind"),
        ("competition", "0047_season_live_stream_oauth2"),
        ("competition", "0048_season_live_stream_thumbnail"),
        ("competition", "0049_match_live_stream_thumbnail"),
        ("competition", "0050_alter_place_timezone_and_more"),
        ("competition", "0051_plpgsql_vitriolic_stage_group_position"),
        ("competition", "0052_add_club_status"),
        ("competition", "0053_add_thumbnail_image_fields"),
        ("competition", "0054_migrate_thumbnail_urls_to_binary"),
        ("competition", "0055_remove_ranking_fkey_constraints"),
        ("competition", "0056_remove_ranking_tables_and_fields"),
        ("competition", "0057_add_color_fields"),
        ("competition", "0058_populate_color_fields"),
        ("competition", "0059_migrate_unique_together_to_constraints"),
        ("competition", "0060_season_enable_experimental_views"),
        ("competition", "0061_live_stream_event"),
        ("competition", "0062_fix_cross_stage_ladder_summary_pool"),
        ("competition", "0063_mysideline"),
        ("competition", "0064_mysideline_titles"),
        ("competition", "0065_compops_live_stream_status"),
        ("competition", "0066_upstream"),
        ("competition", "0067_remove_mysideline"),
        ("competition", "0068_thumbnail_image_help_text"),
        ("competition", "0069_list_ordering"),
        ("competition", "0070_renumber_shared_orders"),
        ("competition", "0071_unique_order"),
        ("competition", "0072_dense_orders"),
        ("competition", "0073_unique_team_order"),
        ("competition", "0074_season_commentate_permission"),
        ("competition", "0075_shirt_number_not_negative"),
        ("competition", "0076_scoreboard"),
        ("competition", "0077_upstream_id_within_parent"),
        ("competition", "0078_matchevent"),
        ("competition", "0079_team_abbreviation"),
        ("competition", "0080_overlay_template"),
        ("competition", "0081_overlay_template_db_default"),
    }
)


def unsafe_operations(migration):
    """
    Return the operations of ``migration`` that add a column an older process
    cannot insert without: one that is NOT NULL, has no database default and is
    not generated by the database.
    """
    return [
        operation
        for operation in migration.operations
        if isinstance(operation, migrations.AddField)
        and not operation.field.many_to_many
        and not operation.field.null
        and operation.field.db_default is NOT_PROVIDED
        and not operation.field.generated
    ]


def library_migrations():
    """Every migration on disk of the apps that live in the library."""
    loader = MigrationLoader(None, ignore_no_migrations=True)
    labels = {
        config.label
        for config in apps.get_app_configs()
        if (loader.migrations_module(config.label)[0] or "").startswith(PACKAGES)
    }
    return [
        migration
        for (label, _), migration in sorted(loader.disk_migrations.items())
        if label in labels
    ]


def migration(*operations):
    instance = migrations.Migration("0002_example", "example")
    instance.operations = list(operations)
    return instance


def add(field):
    return migrations.AddField(model_name="thing", name="extra", field=field)


class UnsafeOperationsTests(SimpleTestCase):
    def test_not_null_column_without_a_database_default_is_reported(self):
        operation = add(models.TextField(blank=True, default=""))
        self.assertEqual(unsafe_operations(migration(operation)), [operation])

    def test_nullable_column_is_allowed(self):
        self.assertEqual(
            unsafe_operations(migration(add(models.TextField(null=True)))), []
        )

    def test_column_with_a_database_default_is_allowed(self):
        field = models.TextField(blank=True, default="", db_default="")
        self.assertEqual(unsafe_operations(migration(add(field))), [])

    def test_generated_column_is_allowed(self):
        field = models.GeneratedField(
            expression=models.Value(1),
            output_field=models.IntegerField(),
            db_persist=True,
        )
        self.assertEqual(unsafe_operations(migration(add(field))), [])

    def test_many_to_many_is_allowed(self):
        field = models.ManyToManyField("example.Other")
        self.assertEqual(unsafe_operations(migration(add(field))), [])

    def test_new_table_is_allowed(self):
        operation = migrations.CreateModel(
            name="Thing",
            fields=[
                ("id", models.AutoField(primary_key=True)),
                ("extra", models.TextField()),
            ],
        )
        self.assertEqual(unsafe_operations(migration(operation)), [])


class LibraryMigrationsTests(SimpleTestCase):
    maxDiff = None

    def test_every_app_of_the_library_is_checked(self):
        self.assertEqual(
            {migration.app_label for migration in library_migrations()},
            {"common", "competition", "content", "news"},
        )

    def test_no_new_migration_adds_a_column_older_code_cannot_insert(self):
        problems = [
            f"{migration.app_label}.{migration.name} adds {operation.model_name}."
            f"{operation.name}, which is NOT NULL with no database default."
            for migration in library_migrations()
            if (migration.app_label, migration.name) not in EXEMPT
            for operation in unsafe_operations(migration)
        ]
        self.assertEqual(
            problems,
            [],
            "Older processes writing to the same database (extra workers, "
            "instances still serving during a deploy, a rollback) leave a new "
            "column out of their INSERT and need the database to supply a value. "
            "Give the field db_default= or null=True.",
        )
