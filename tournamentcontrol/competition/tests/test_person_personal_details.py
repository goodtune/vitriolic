"""
A person's gender, date of birth and phone numbers are no longer used. Their
columns stay, nullable, until a later release drops them, so that a process
still on the release before ``0082`` can go on reading and writing them.
"""

import datetime

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import TransactionTestCase
from test_plus import TestCase

from touchtechnology.admin.tests.shells import per_shell
from tournamentcontrol.competition.models import Person
from tournamentcontrol.competition.tests import factories

BEFORE = ("competition", "0081_overlay_template_db_default")
AFTER = ("competition", "0082_person_remove_personal_details")

REMOVED = ("gender", "date_of_birth", "home_phone", "work_phone", "mobile_phone")

DETAILS = {
    "gender": "F",
    "date_of_birth": datetime.date(1990, 4, 27),
    "home_phone": "02 9999 0000",
    "work_phone": "02 9999 0001",
    "mobile_phone": "0400 000 000",
}


def old_person_model(apps=None):
    """``Person`` as the release before ``0082`` has it."""
    if apps is None:
        apps = MigrationLoader(connection).project_state(BEFORE).apps
    return apps.get_model("competition", "Person")


def nullable_columns():
    with connection.cursor() as cursor:
        description = connection.introspection.get_table_description(
            cursor, Person._meta.db_table
        )
    return {
        column.name: column.null_ok for column in description if column.name in REMOVED
    }


class ModelTests(TestCase):
    def test_person_has_none_of_the_fields(self):
        names = {field.name for field in Person._meta.get_fields()}
        self.assertEqual(names & {*REMOVED, "age"}, set())

    def test_person_has_no_age(self):
        self.assertEqual(hasattr(Person, "age"), False)


class PreviousReleaseTests(TestCase):
    """The release before ``0082`` still reads and writes the columns."""

    @classmethod
    def setUpTestData(cls):
        cls.club = factories.ClubFactory.create()

    def test_columns_are_kept_and_nullable(self):
        self.assertEqual(nullable_columns(), dict.fromkeys(REMOVED, True))

    def test_old_release_creates_a_person_with_every_value(self):
        OldPerson = old_person_model()
        old = OldPerson.objects.create(
            club_id=self.club.pk, first_name="Alice", last_name="Walker", **DETAILS
        )
        self.assertEqual(
            OldPerson.objects.values(*REMOVED).get(pk=old.pk),
            DETAILS,
        )

    def test_current_model_creates_a_person_without_them(self):
        person = Person.objects.create(
            club=self.club, first_name="Bella", last_name="Young"
        )
        self.assertEqual(
            old_person_model().objects.values(*REMOVED).get(pk=person.pk),
            dict.fromkeys(REMOVED),
        )

    def test_current_model_leaves_stored_values_alone(self):
        OldPerson = old_person_model()
        old = OldPerson.objects.create(
            club_id=self.club.pk, first_name="Alice", last_name="Walker", **DETAILS
        )
        person = Person.objects.get(pk=old.pk)
        person.first_name = "Alicia"
        person.save()
        self.assertEqual(OldPerson.objects.values(*REMOVED).get(pk=old.pk), DETAILS)


@per_shell
class SeasonReportTests(TestCase):
    """The season report names each person by their uuid, not their birthday."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = factories.SuperUserFactory.create()
        cls.season = factories.SeasonFactory.create()
        team = factories.TeamFactory.create(
            division__season=cls.season, title="Marlins"
        )
        cls.person = factories.PersonFactory.create(
            club=team.club, first_name="Playa", last_name="McPlay", user=None
        )
        factories.TeamAssociationFactory.create(team=team, person=cls.person, number=7)

    def test_season_report(self):
        with self.login(self.superuser):
            self.get_check_200(
                "admin:fixja:competition:season:report",
                self.season.competition_id,
                self.season.pk,
            )
        self.assertResponseContains(
            self.by_shell(
                workbook='<th scope="col">UUID</th>',
                explorer="<th>UUID</th>",
            )
        )
        self.assertResponseContains(
            self.by_shell(
                workbook=f"<td>McPlay, Playa</td><td>{self.person.pk}</td>",
                explorer=(
                    f'<td>McPlay, Playa</td><td class="nowrap">{self.person.pk}</td>'
                ),
            )
        )
        self.assertResponseNotContains("Birthdate")
        self.assertResponseNotContains("Born")


class ReverseTests(TransactionTestCase):
    """``0082`` reverses to the release before it, and applies again."""

    def tearDown(self):
        # Leave the schema as every other test expects it.
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_reverse_and_forward(self):
        club = factories.ClubFactory.create()
        kept = old_person_model().objects.create(
            club_id=club.pk, first_name="Alice", last_name="Walker", **DETAILS
        )
        added = Person.objects.create(club=club, first_name="Bella", last_name="Young")

        executor = MigrationExecutor(connection)
        executor.migrate([BEFORE])
        OldPerson = old_person_model(executor.loader.project_state(BEFORE).apps)

        with self.subTest("reversed"):
            self.assertEqual(
                nullable_columns(),
                {
                    "gender": False,
                    "date_of_birth": True,
                    "home_phone": False,
                    "work_phone": False,
                    "mobile_phone": False,
                },
            )
            self.assertEqual(
                list(
                    OldPerson.objects.filter(pk__in=[kept.pk, added.pk])
                    .order_by("first_name")
                    .values_list(*REMOVED)
                ),
                [
                    tuple(DETAILS.values()),
                    ("", None, "", "", ""),
                ],
            )

        executor = MigrationExecutor(connection)
        executor.migrate([AFTER])

        with self.subTest("applied again"):
            self.assertEqual(nullable_columns(), dict.fromkeys(REMOVED, True))
            self.assertEqual(
                Person.objects.filter(pk__in=[kept.pk, added.pk]).count(), 2
            )
