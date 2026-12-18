"""
The text representation of an undecided team never logs and never raises
(#739). Error reporters, debuggers, admin widgets and log formatters call
``str()`` and ``repr()``, often while another error is being handled, so
anything a text representation logs or raises can re-enter it.
"""

import logging
import sys

from django.db.models import Model
from test_plus import TestCase

from touchtechnology.common.tests.factories import SuperUserFactory
from tournamentcontrol.competition.tests.factories import (
    MatchFactory,
    StageFactory,
    StageGroupFactory,
    UndecidedTeamFactory,
)

FALLBACK = "To be decided"


class ReportingHandler(logging.Handler):
    """
    A handler that, like an error reporter building an event, renders as text
    every model instance in the local variables of the frames that led to the
    log call. A text representation that logs re-enters it; the depth of that
    re-entry is kept in ``deepest`` and cut off at ``limit`` so that a loop
    shows as a failure rather than a hang.
    """

    limit = 5

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.depth = 0
        self.deepest = 0
        self.records = 0

    def emit(self, record):
        self.records += 1
        if self.depth >= self.limit:
            return
        self.depth += 1
        self.deepest = max(self.deepest, self.depth)
        try:
            frame = sys._getframe(1)
            while frame is not None:
                for value in list(frame.f_locals.values()):
                    if isinstance(value, Model):
                        str(value)
                        repr(value)
                frame = frame.f_back
        finally:
            self.depth -= 1


class UndecidedTeamTextTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.first = StageFactory.create(order=1)
        cls.stage = StageFactory.create(division=cls.first.division, order=2)

    def placeholder(self, formula, label="", stage=None):
        return UndecidedTeamFactory.create(
            stage=stage or self.stage, formula=formula, label=label
        )

    def assertText(self, team, expected):
        with self.assertNoLogs("tournamentcontrol", logging.DEBUG):
            self.assertEqual(str(team), expected)
            self.assertEqual(repr(team), f"<UndecidedTeam: {expected}>")
            self.assertEqual(team.title, expected)

    def test_no_formula_and_no_label(self):
        self.assertText(self.placeholder(""), FALLBACK)

    def test_no_formula_with_a_label(self):
        self.assertText(self.placeholder("", label="Host nation"), "Host nation")

    def test_formula_that_cannot_be_read(self):
        self.assertText(self.placeholder("XYZ"), FALLBACK)

    def test_formula_that_cannot_be_read_with_a_label(self):
        self.assertText(self.placeholder("XYZ", label="Wildcard"), "Wildcard")

    def test_formula_naming_the_stage_before_the_first(self):
        # As before: a formula that names no stage is shown as written.
        self.assertText(self.placeholder("P1", stage=self.first), "P1")

    def test_formula_naming_a_pool_the_stage_does_not_have(self):
        self.assertText(self.placeholder("G3P1"), "G3P1")

    def test_unsaved_placeholder_without_a_stage(self):
        # Its stage cannot even be read: the text still does not raise.
        with self.assertNoLogs("tournamentcontrol", logging.DEBUG):
            team = UndecidedTeamFactory.build(stage=None, formula="P1", label="")
            self.assertEqual(str(team), FALLBACK)
            self.assertEqual(repr(team), f"<UndecidedTeam: {FALLBACK}>")

    def test_match_text_with_such_a_placeholder(self):
        team = self.placeholder("")
        match = MatchFactory.create(
            stage=self.stage,
            home_team=None,
            away_team=None,
            home_team_undecided=team,
            away_team_undecided=self.placeholder("XYZ", label="Wildcard"),
        )
        with self.assertNoLogs("tournamentcontrol", logging.DEBUG):
            self.assertIn(FALLBACK, str(match))
            self.assertIn("Wildcard", repr(match))

    def test_reporting_handler_does_not_loop(self):
        team = self.placeholder("")
        handler = ReportingHandler()
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            # Even when something else logs with the team in scope, the
            # handler renders it without logging again.
            logging.getLogger("tournamentcontrol").error("about %s", team)
            str(team)
            repr(team)
        finally:
            root.removeHandler(handler)
        self.assertEqual(handler.deepest, 1)
        self.assertEqual(handler.records, 1)


class UndecidedTeamPoolPageTests(TestCase):
    """
    The pool page of a stage after the first offers its undecided teams by
    their text: a placeholder with no formula and no label is among them.
    """

    user_factory = SuperUserFactory

    @classmethod
    def setUpTestData(cls):
        cls.superuser = cls.make_user("superuser")
        first = StageFactory.create(division__season__timezone="UTC", order=1)
        cls.stage = StageFactory.create(division=first.division, order=2)
        cls.pool = StageGroupFactory.create(stage=cls.stage, title="Pool A")
        cls.blank = UndecidedTeamFactory.create(stage=cls.stage, formula="", label="")
        cls.unreadable = UndecidedTeamFactory.create(
            stage=cls.stage, formula="XYZ", label=""
        )

    def get_pool_page(self):
        edit = self.pool.url_names["edit"]
        with self.login(self.superuser):
            return self.get_check_200(edit.url_name, *edit.args)

    def test_pool_page_renders(self):
        with self.assertNoLogs("tournamentcontrol", logging.WARNING):
            self.get_pool_page()
        self.assertCountEqual(
            self.get_context("form").fields["teams"].queryset,
            [self.blank, self.unreadable],
        )
        self.assertResponseContains(FALLBACK, html=False)

    def test_pool_page_completes_under_a_reporting_handler(self):
        handler = ReportingHandler()
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            self.get_pool_page()
        finally:
            root.removeHandler(handler)
        # Whatever was logged, rendering it never logged again.
        self.assertLessEqual(handler.deepest, 1)
