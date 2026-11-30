"""
Tests for the revolutioniseSPORT provider.

revolutioniseSPORT has no API, so the provider scrapes the public draws
pages. The HTTP boundary is replaced with an in-memory ``requests.Session``
stand-in that serves pages captured from Central Coast Hockey Association
(the dated archive ``fixtures/revolutionise-<date>.zip``; its ``capture.txt``
gives the URL of each page), so that nothing here depends on the live site.
"""

from datetime import date, time
from unittest import mock
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from freezegun import freeze_time
from test_plus import TestCase

from touchtechnology.admin.tests.shells import by_shell
from touchtechnology.common.tests.caches import WarmCachesMixin
from touchtechnology.common.tests.factories import UserFactory
from tournamentcontrol.competition.forms import CompetitionForm, SeasonForm
from tournamentcontrol.competition.models import (
    Division,
    Ground,
    LadderSummary,
    Match,
    Team,
    Venue,
)
from tournamentcontrol.competition.tests import factories
from tournamentcontrol.competition.tests.upstream import (
    CCHA_INDOOR_URL,
    CCHA_MENS_URL,
    CCHA_URL,
    REVOLUTIONISE_CAPTURE_2026_11,
    FakeResponse,
    FakeSession,
    ccha_session,
)
from tournamentcontrol.competition.upstream import (
    UpstreamResponseError,
    UpstreamTransportError,
    UpstreamURLError,
    get_backend_for_identifier,
    get_backend_for_url,
    get_backends,
)
from tournamentcontrol.competition.upstream.backends.revolutionise import (
    LadderRow,
    RevolutioniseBackend,
    RevolutioniseClient,
    RevolutioniseURL,
    _parse_fixture,
    infer_ladder_template,
)
from tournamentcontrol.competition.upstream.base import USER_AGENT
from tournamentcontrol.competition.upstream.sync import (
    FINALS_STAGE_TITLE,
    REGULAR_STAGE_TITLE,
    synchronise_season,
)

SYDNEY = ZoneInfo("Australia/Sydney")
MENS_DIV_1 = "revolutionise:25527/3741"
MENS_DIV_2 = "revolutionise:25527/11184"
MENS_DIV_3 = "revolutionise:25527/11183"
CRUSHERS = "revolutionise:405394"
GOSFORD = "revolutionise:405375"

# The CCHA Mens Competition had been played to its Grand Final when the
# pages were captured.
CAPTURED_AT = "2026-10-05 14:00:00+11:00"
# The CCHA Indoor 2026 competition was at its eighth round of ten when the
# site's current layout was captured.
CAPTURED_2026_11_AT = "2026-11-30 21:30:00+11:00"
INDOOR_INTERMEDIATE = "revolutionise:27681/30193"
ROUND_PAGE_URL = "https://www.revolutionise.com.au/ccha/games/27681/30193/round/8"


class URLTests(TestCase):
    def test_organisation_urls(self):
        for url in (
            "https://www.revolutionise.com.au/ccha",
            "https://www.revolutionise.com.au/ccha/",
            "https://www.revolutionise.com.au/ccha/games",
            "https://revolutionise.com.au/ccha/pointscores",
        ):
            parsed = RevolutioniseURL(url)
            self.assertEqual(parsed.slug, "ccha", url)
            self.assertEqual(parsed.competition_id, None, url)
            self.assertEqual(parsed.canonical, CCHA_URL, url)
            self.assertEqual(parsed.season_url, CCHA_URL, url)

    def test_competition_and_grade_urls(self):
        for url in (
            "https://www.revolutionise.com.au/ccha/games/25527",
            "https://www.revolutionise.com.au/ccha/games/25527/3741",
            "https://www.revolutionise.com.au/ccha/games/25527/3741/round/4",
            "https://www.revolutionise.com.au/ccha/pointscore/25527/3741",
        ):
            parsed = RevolutioniseURL(url)
            self.assertEqual(parsed.competition_id, 25527, url)
            self.assertEqual(parsed.canonical, CCHA_URL, url)
            self.assertEqual(parsed.season_url, CCHA_MENS_URL, url)
        parsed = RevolutioniseURL(
            "https://www.revolutionise.com.au/ccha/games/25527/3741"
        )
        self.assertEqual(parsed.grade_id, 3741)
        self.assertEqual(
            parsed.round_url(25527, 3741, 2),
            "https://www.revolutionise.com.au/ccha/games/25527/3741/round/2",
        )
        self.assertEqual(
            parsed.team_ical_url(25527, 405386),
            "https://www.revolutionise.com.au/ccha/games/team/export/ical/25527/405386",
        )

    def test_invalid_urls(self):
        for url in (
            "https://tfa.mysideline.com.au/competitions/association/6338",
            "https://www.revolutionise.com.au/",
            "https://www.revolutionise.com.au/ccha/shop",
            "https://www.revolutionise.com.au/ccha/games/x",
            "www.revolutionise.com.au/ccha/games",
        ):
            with self.assertRaises(UpstreamURLError, msg=url):
                RevolutioniseURL(url)


class RegistryTests(TestCase):
    def test_get_backend_for_url(self):
        self.assertEqual(get_backend_for_url(CCHA_URL).key, "revolutionise")
        self.assertEqual(
            get_backend_for_url(
                "https://tfa.mysideline.com.au/competitions/association/6338"
            ).key,
            "mysideline",
        )
        with self.assertRaises(UpstreamURLError):
            get_backend_for_url("https://example.com/ccha/games")

    def test_identifiers(self):
        backend = RevolutioniseBackend()
        self.assertEqual(backend.identifier("25527/3741"), MENS_DIV_1)
        self.assertEqual(backend.remote_id(MENS_DIV_1), "25527/3741")
        self.assertIs(
            get_backend_for_identifier(MENS_DIV_1).__class__, RevolutioniseBackend
        )
        self.assertEqual(get_backend_for_identifier("mysideline:1").key, "mysideline")
        self.assertEqual(get_backend_for_identifier("other:1"), None)
        self.assertEqual(get_backend_for_identifier(None), None)
        self.assertEqual(
            sorted(b.key for b in get_backends()), ["mysideline", "revolutionise"]
        )

    def test_season_url_belongs_to_the_organisation(self):
        backend = RevolutioniseBackend()
        self.assertEqual(
            backend.parse_competition_url("https://www.revolutionise.com.au/ccha"),
            CCHA_URL,
        )
        self.assertEqual(
            backend.parse_season_url(
                "https://www.revolutionise.com.au/ccha/games/25527/3741", CCHA_URL
            ),
            CCHA_MENS_URL,
        )
        self.assertEqual(backend.parse_season_url(CCHA_URL, CCHA_URL), CCHA_URL)
        with self.assertRaises(UpstreamURLError):
            backend.parse_season_url(
                "https://www.revolutionise.com.au/other/games/1", CCHA_URL
            )


class ClientTests(TestCase):
    """Parsing of the captured pages."""

    def setUp(self):
        super().setUp()
        self.session = ccha_session()
        self.client = RevolutioniseClient(session=self.session)
        self.url = RevolutioniseURL(CCHA_MENS_URL)

    def test_index(self):
        grades = self.client.get_index(self.url)
        self.assertEqual(len(grades), 14)
        self.assertEqual(
            [(g.competition_id, g.grade_id, g.grade_name) for g in grades[3:6]],
            [
                (25527, 3741, "Mens Division 1"),
                (25527, 11184, "Mens Division 2"),
                (25527, 11183, "Mens Division 3"),
            ],
        )
        self.assertEqual(grades[3].competition_name, "CCHA Mens Competition")
        self.assertEqual(grades[6].grade_name, "Under 8's")
        self.assertEqual(
            {g.competition_name for g in grades},
            {
                "CCHA Womens Competition",
                "CCHA Mens Competition",
                "CCHA Junior Competition",
                "CCHA Indoor 2026",
            },
        )
        method, url, kwargs = self.session.calls[0]
        self.assertEqual(url, CCHA_URL)
        self.assertEqual(kwargs["timeout"], (5, 30))
        self.assertEqual(self.session.headers["User-Agent"], USER_AGENT)

    def test_grade(self):
        detail = self.client.get_grade(self.url, 25527, 3741)
        self.assertEqual(detail.competition_name, "CCHA Mens Competition")
        self.assertEqual(detail.grade_name, "Mens Division 1")
        self.assertEqual(detail.has_ladder, True)
        self.assertEqual(len(detail.rounds), 23)
        self.assertEqual(
            [(r.number, r.name, r.is_final) for r in detail.rounds[-4:]],
            [
                (20, "Round 20", False),
                (21, "Semi Finals", True),
                (22, "Finals", True),
                (23, "Grand Finals", True),
            ],
        )

    def test_grade_without_ladder_or_draws(self):
        detail = self.client.get_grade(self.url, 25530, 3743)
        self.assertEqual(detail.has_ladder, False)
        self.assertGreater(len(detail.rounds), 0)
        detail = self.client.get_grade(self.url, 27752, 30223)
        self.assertEqual(detail.rounds, ())
        self.assertEqual(detail.has_ladder, True)

    def test_round(self):
        detail = self.client.get_round(self.url, 25527, 3741, 1)
        self.assertEqual(detail.dates, (date(2026, 3, 20), date(2026, 3, 21)))
        self.assertEqual(detail.byes, ())
        self.assertEqual(len(detail.fixtures), 2)
        first = detail.fixtures[0]
        self.assertEqual(first.game_id, 2433163)
        self.assertEqual((first.date, first.time), (date(2026, 3, 20), time(20, 0)))
        self.assertEqual(
            (first.venue_id, first.venue_name), (3007, "Central Coast Hockey Park")
        )
        self.assertEqual(first.field, "Elaine Johnston Pitch")
        self.assertEqual((first.home_team_id, first.home_team_name), (405386, "Erina"))
        self.assertEqual(
            (first.away_team_id, first.away_team_name), (405394, "Crushers")
        )
        self.assertEqual((first.home_score, first.away_score), (6, 1))
        self.assertEqual(first.forfeiting_team_id, None)

    def test_round_with_forfeit(self):
        detail = self.client.get_round(self.url, 25527, 3741, 8)
        forfeit = next(f for f in detail.fixtures if f.game_id == 2433178)
        self.assertEqual(forfeit.forfeiting_team_id, 405375)
        self.assertEqual((forfeit.home_score, forfeit.away_score), (5, 0))
        # A forfeit recorded without a score.
        detail = self.client.get_round(self.url, 25532, 3751, 10)
        forfeit = next(f for f in detail.fixtures if f.game_id == 2418122)
        self.assertEqual(forfeit.forfeiting_team_id, 404540)
        self.assertEqual((forfeit.home_score, forfeit.away_score), (None, None))

    def test_round_with_byes(self):
        detail = self.client.get_round(self.url, 25527, 11184, 1)
        self.assertEqual(detail.dates, (date(2026, 3, 21),))
        self.assertEqual(
            [(b.team_id, b.team_name) for b in detail.byes], [(405387, "Erina")]
        )

    def test_round_not_yet_played(self):
        detail = self.client.get_round(self.url, 27681, 30192, 1)
        self.assertGreater(len(detail.fixtures), 0)
        self.assertEqual({f.home_score for f in detail.fixtures}, {None})
        self.assertEqual(detail.fixtures[0].field, None)
        self.assertEqual(detail.fixtures[0].venue_name, "Hawkesbury Brewing Co")

    def test_round_with_twelve_hour_times(self):
        # Water Polo Australia shows kick-offs as "8:00AM"; CCHA as "20:00".
        url = RevolutioniseURL("https://www.revolutionise.com.au/wpal/games/27412")
        detail = self.client.get_round(url, 27412, 23748, 1)
        self.assertEqual(
            [(f.date, f.time) for f in detail.fixtures[:3]],
            [
                (date(2026, 9, 29), time(8, 0)),
                (date(2026, 9, 29), time(9, 15)),
                (date(2026, 9, 29), time(10, 30)),
            ],
        )
        self.assertEqual(detail.fixtures[0].venue_name, "MSAC")
        self.assertEqual(detail.fixtures[0].field, "Outdoor Scoreboard")
        venue = self.client.get_venue_detail(url, 2637646)
        # The map on this page is an address search without coordinates.
        self.assertEqual(venue.address, "30 Aughtie Drive, Albert Park VIC 3206")
        self.assertEqual((venue.latitude, venue.longitude), (None, None))

    def test_round_with_finalists_to_be_determined(self):
        url = RevolutioniseURL(
            "https://www.revolutionise.com.au/qutnetball/games/26857"
        )
        detail = self.client.get_round(url, 26857, 41355, 10)
        self.assertEqual(len(detail.fixtures), 3)
        tbd = detail.fixtures[0]
        self.assertEqual(tbd.game_id, 2608962)
        self.assertEqual((tbd.home_team_id, tbd.away_team_id), (None, None))
        self.assertEqual((tbd.home_score, tbd.away_score), (None, None))
        self.assertEqual(tbd.time, time(18, 0))
        self.assertEqual(tbd.field, "Court 25")

    def test_ladder_with_bonus_points(self):
        url = RevolutioniseURL("https://www.revolutionise.com.au/wpal/games/27412")
        rows = self.client.get_ladder(url, 27412, 23747)
        self.assertEqual(len(rows), 8)
        self.assertEqual(
            [(r.team_name, r.counts["bonus"], r.points) for r in rows[3:6]],
            [
                ("SOUTH AUSTRALIA W15", 1, 13),
                ("ACT W15", 0, 12),
                ("WESTERN AUSTRALIA W15", -1, 11),
            ],
        )
        template, notes = infer_ladder_template(rows)
        self.assertEqual((template.points_win, template.points_loss), (3, 0))
        self.assertEqual(notes, ["no draws yet; 1 point(s) assumed for a draw"])

    def test_ladder_with_forfeit_penalty(self):
        # QUT Netball: 3/2/1 with a point deducted for a forfeit, ranked by a
        # win ratio column the parser ignores.
        url = RevolutioniseURL(
            "https://www.revolutionise.com.au/qutnetball/games/26857"
        )
        rows = self.client.get_ladder(url, 26857, 41355)
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[3].counts["forfeits"], 1)
        self.assertEqual(rows[3].points, 13)
        template, notes = infer_ladder_template(rows)
        self.assertEqual(notes, [])
        self.assertEqual(
            template.points_formula,
            "3*win + 2*draw + 1*loss + 3*forfeit_for + -1*forfeit_against",
        )

    def test_ladder(self):
        rows = self.client.get_ladder(self.url, 25527, 3741)
        self.assertEqual(
            [(r.team_id, r.team_name, r.points) for r in rows],
            [
                (405394, "Crushers", 41),
                (405386, "Erina", 38),
                (405368, "The Entrance", 33),
                (405375, "Gosford", 31),
            ],
        )
        self.assertEqual(
            rows[3].counts,
            {
                "played": 18,
                "wins": 6,
                "draws": 2,
                "losses": 9,
                "forfeits": 1,
                "for": 40,
                "against": 58,
                "diff": -18,
            },
        )

    def test_timezone_from_ical(self):
        self.assertEqual(
            self.client.get_timezone(self.url, 25527, 405386), "Australia/Sydney"
        )

    def test_venue_detail_from_game_page(self):
        detail = self.client.get_venue_detail(self.url, 2433163)
        self.assertEqual(detail.address, "Hockey Ave, Wyong NSW 2259")
        self.assertAlmostEqual(detail.latitude, -33.2712, places=3)
        self.assertAlmostEqual(detail.longitude, 151.4458, places=3)

    def test_http_error(self):
        with self.assertRaises(UpstreamTransportError):
            self.client.get_round(self.url, 25527, 3741, 99)

    def test_page_without_listing_is_an_error(self):
        self.session.handlers[CCHA_URL] = lambda m, u, k: FakeResponse(
            text="<html><body><main><p>Maintenance</p></main></body></html>",
            content_type="text/html",
        )
        with self.assertRaises(UpstreamResponseError):
            self.client.get_index(self.url)
        self.session.handlers[self.url.round_url(25527, 3741, 1)] = lambda m, u, k: (
            FakeResponse(
                text="<html><body><main><div class='box-shadow-lg'>"
                "<div class='card card-hover'>no links</div></div></main></body></html>",
                content_type="text/html",
            )
        )
        with self.assertRaises(UpstreamResponseError):
            self.client.get_round(self.url, 25527, 3741, 1)


def fixture_card(*columns, game_id=2679268):
    """
    A fixture card of a round page, as the site renders it, with
    ``columns`` (the date and venue columns, as HTML) in place of the
    card's first row.
    """
    return BeautifulSoup(
        f"""
        <div class="card card-hover mb-4"><div class="card-body font-size-sm">
          <div class="row align-items-center">
            <div class="col-lg-4"><div class="row align-items-center">
              {"".join(columns)}
            </div></div>
            <div class="col-lg-3 pb-3 pb-lg-0 text-center">
              <a href="https://www.revolutionise.com.au/ccha/games/team/27681/445976">Purple Pirates</a>
              <div><b>4 - 1</b></div>
              <a href="https://www.revolutionise.com.au/ccha/games/team/27681/446116">Flightless Eagles</a>
            </div>
            <div class="col-md pb-3 pb-lg-0 text-center text-lg-center">
              <a href="https://www.revolutionise.com.au/ccha/game/{game_id}">Details</a>
            </div>
          </div>
        </div></div>
        """,
        "html.parser",
    ).find("div", class_="card-hover")


def venue_column(field=""):
    return (
        '<div class="col-md pb-3 pb-lg-0 text-center text-md-right text-lg-left">'
        '<a href="https://www.revolutionise.com.au/ccha/venues/27681/73377">'
        f"Hawkesbury Brewing Co</a><div>{field}</div></div>"
    )


def date_column(width, text):
    classes = "col-md" if width is None else f"col-md-{width}"
    return f'<div class="{classes} pb-3 pb-lg-0 text-center text-md-left">{text}</div>'


class FixtureParsingTests(TestCase):
    """Where a fixture card's date and time are read from."""

    def parse(self, *columns):
        return _parse_fixture(fixture_card(*columns), ROUND_PAGE_URL)

    def test_date_column_with_a_width(self):
        # The layout since November 2026: the date column is ``col-md-7``
        # and only the venue column is a plain ``col-md``.
        fixture = self.parse(
            date_column(7, "Mon 30 Nov 2026<br/>18:35"), venue_column()
        )
        self.assertEqual(
            (fixture.date, fixture.time), (date(2026, 11, 30), time(18, 35))
        )
        self.assertEqual(
            (fixture.game_id, fixture.venue_id, fixture.venue_name),
            (2679268, 73377, "Hawkesbury Brewing Co"),
        )
        self.assertEqual((fixture.home_score, fixture.away_score), (4, 1))

    def test_date_column_without_a_width(self):
        # The layout of the October 2026 capture.
        fixture = self.parse(
            date_column(None, "Thu 15 Oct 2026<br/>18:15"), venue_column()
        )
        self.assertEqual(
            (fixture.date, fixture.time), (date(2026, 10, 15), time(18, 15))
        )

    def test_venue_column_first(self):
        fixture = self.parse(
            venue_column(), date_column(5, "Mon 30 Nov 2026<br/>18:35")
        )
        self.assertEqual(
            (fixture.date, fixture.time), (date(2026, 11, 30), time(18, 35))
        )
        self.assertEqual(fixture.venue_name, "Hawkesbury Brewing Co")

    def test_no_dated_column(self):
        # A game not yet scheduled. The digits in the field's name are not
        # a kick-off time: the time is read only from the dated column.
        fixture = self.parse(date_column(7, "TBA"), venue_column(field="Court 10:30"))
        self.assertEqual((fixture.date, fixture.time), (None, None))
        self.assertEqual(fixture.field, "Court 10:30")
        fixture = self.parse(venue_column(field="Court 10:30"))
        self.assertEqual((fixture.date, fixture.time), (None, None))

    def test_twelve_and_twenty_four_hour_times(self):
        self.assertEqual(
            [
                self.parse(
                    date_column(7, f"Mon 30 Nov 2026<br/>{at}"), venue_column()
                ).time
                for at in ("8:00AM", "6:30PM", "12:15PM", "20:00")
            ],
            [time(8, 0), time(18, 30), time(12, 15), time(20, 0)],
        )


def round_page(heading_date, *cards):
    """A round page holding ``cards``, its heading dated ``heading_date``."""
    return (
        "<html><body><main><div class='card box-shadow-lg'>"
        "<div class='p-4 border-bottom'><div class='mb-4 mb-lg-0'>"
        "<h2 class='h4 mb-0'>CCHA Indoor 2026 · Intermediate · Round 8</h2>"
        f"{heading_date}</div></div>"
        f"<div class='p-4'>{''.join(str(card) for card in cards)}</div>"
        "</div></main></body></html>"
    )


class RoundGuardTests(TestCase):
    """A dated round none of whose fixtures has a date is not trusted."""

    def setUp(self):
        super().setUp()
        self.session = FakeSession()
        self.client = RevolutioniseClient(session=self.session)
        self.url = RevolutioniseURL(CCHA_INDOOR_URL)

    def serve(self, page):
        self.session.handlers[ROUND_PAGE_URL] = lambda m, u, k: FakeResponse(
            text=page, content_type="text/html"
        )

    def dated(self, game_id, at="18:35"):
        return fixture_card(
            date_column(7, f"Mon 30 Nov 2026<br/>{at}"), venue_column(), game_id=game_id
        )

    def undated(self, game_id):
        # The date column under a class the parser does not know.
        return fixture_card(
            '<div class="col-lg-7">Mon 30 Nov 2026<br/>18:35</div>',
            venue_column(),
            game_id=game_id,
        )

    def test_dated_round_without_any_fixture_date_is_an_error(self):
        self.serve(round_page("Mon 30 Nov 2026", self.undated(1), self.undated(2)))
        with self.assertRaisesMessage(UpstreamResponseError, ROUND_PAGE_URL):
            self.client.get_round(self.url, 27681, 30193, 8)

    def test_one_undated_fixture_is_kept(self):
        self.serve(
            round_page(
                "Mon 30 Nov 2026",
                self.dated(1),
                fixture_card(date_column(7, "TBA"), venue_column(), game_id=2),
                self.dated(3, at="19:10"),
            )
        )
        detail = self.client.get_round(self.url, 27681, 30193, 8)
        self.assertEqual(
            [(f.game_id, f.date, f.time) for f in detail.fixtures],
            [
                (1, date(2026, 11, 30), time(18, 35)),
                (2, None, None),
                (3, date(2026, 11, 30), time(19, 10)),
            ],
        )

    def test_undated_round_without_fixture_dates_is_kept(self):
        # A round the organisation has not scheduled yet, eg. a final.
        self.serve(round_page("", self.undated(1), self.undated(2)))
        detail = self.client.get_round(self.url, 27681, 30193, 8)
        self.assertEqual(detail.dates, ())
        self.assertEqual(
            [(f.game_id, f.date, f.time) for f in detail.fixtures],
            [(1, None, None), (2, None, None)],
        )


class CurrentLayoutClientTests(TestCase):
    """Parsing of the pages captured after the November 2026 layout change."""

    def setUp(self):
        super().setUp()
        self.session = ccha_session(capture=REVOLUTIONISE_CAPTURE_2026_11)
        self.client = RevolutioniseClient(session=self.session)
        self.url = RevolutioniseURL(CCHA_INDOOR_URL)

    def test_round(self):
        detail = self.client.get_round(self.url, 27681, 30193, 8)
        self.assertEqual(detail.dates, (date(2026, 11, 30),))
        self.assertEqual(
            [(f.game_id, f.date, f.time) for f in detail.fixtures],
            [
                (2679268, date(2026, 11, 30), time(18, 35)),
                (2679271, date(2026, 11, 30), time(19, 10)),
                (2679270, date(2026, 11, 30), time(19, 50)),
                (2679269, date(2026, 11, 30), time(20, 30)),
            ],
        )
        first = detail.fixtures[0]
        self.assertEqual(
            (first.venue_id, first.venue_name), (73377, "Hawkesbury Brewing Co")
        )
        self.assertEqual(
            (first.home_team_name, first.away_team_name),
            ("Purple Pirates", "Flightless Eagles"),
        )
        self.assertEqual((first.home_score, first.away_score), (4, 1))


class InferenceTests(TestCase):
    def row(self, team_id, points, **counts):
        return LadderRow(
            team_id=team_id, team_name=str(team_id), counts=counts, points=points
        )

    def test_hockey_ladder(self):
        template, notes = infer_ladder_template(
            [
                self.row(1, 41, wins=10, draws=3, losses=5, forfeits=0),
                self.row(2, 38, wins=8, draws=4, losses=6, forfeits=0),
                self.row(3, 33, wins=6, draws=3, losses=9, forfeits=0),
                self.row(4, 31, wins=6, draws=2, losses=9, forfeits=1),
            ]
        )
        self.assertEqual(notes, [])
        self.assertEqual(
            (template.points_win, template.points_draw, template.points_loss),
            (3, 2, 1),
        )
        self.assertEqual(template.points_forfeit_for, 3)
        self.assertEqual(template.points_forfeit_against, 0)
        self.assertEqual(template.points_bye, 0)
        self.assertEqual(
            template.points_formula, "3*win + 2*draw + 1*loss + 3*forfeit_for"
        )

    def test_nothing_played_yet(self):
        template, notes = infer_ladder_template(
            [
                self.row(1, 0, wins=0, draws=0, losses=0),
                self.row(2, 0, wins=0, losses=0),
            ]
        )
        self.assertEqual(template, None)
        self.assertEqual(infer_ladder_template([]), (None, []))

    def test_underdetermined(self):
        # One result: 3 could be a 3-point win or a 1-point win plus ...
        template, notes = infer_ladder_template(
            [self.row(1, 3, wins=1, losses=0), self.row(2, 1, wins=0, losses=1)]
        )
        self.assertEqual(template.points_win, 3)
        self.assertEqual(template.points_loss, 1)
        self.assertEqual(template.points_draw, 1)
        self.assertEqual(notes, ["no draws yet; 1 point(s) assumed for a draw"])
        template, notes = infer_ladder_template(
            [self.row(1, 4, wins=1, draws=1), self.row(2, 4, wins=1, draws=1)]
        )
        self.assertEqual(template, None)


class SyncTests(TestCase):
    def setUp(self):
        super().setUp()
        self.season = factories.SeasonFactory.create(
            title="2026",
            timezone=SYDNEY,
            competition__title="Central Coast Hockey",
            competition__upstream_url=CCHA_URL,
            upstream_url=CCHA_MENS_URL,
        )
        self.session = ccha_session()
        self.revolutionise = RevolutioniseClient(session=self.session)

    def sync(self, renames=None):
        if renames is not None:
            self.session = ccha_session(renames=renames)
            self.revolutionise = RevolutioniseClient(session=self.session)
        with freeze_time(CAPTURED_AT):
            return synchronise_season(self.season, self.revolutionise)

    def test_import(self):
        result = self.sync()
        self.assertEqual(result.warnings, [])
        self.assertEqual(result.created["division"], 3)
        self.assertEqual(result.created["team"], 15)
        self.assertEqual(result.created["match"], 170)
        self.assertEqual(result.created["venue"], 1)
        self.assertEqual(result.created["ground"], 3)
        self.assertEqual(result.created["stage"], 6)
        self.assertEqual(result.updated, {})
        self.assertEqual(result.deleted, {})

        self.assertEqual(
            list(self.season.divisions.values_list("upstream_id", "title", "order")),
            [
                (MENS_DIV_1, "Mens Division 1", 1),
                (MENS_DIV_2, "Mens Division 2", 2),
                (MENS_DIV_3, "Mens Division 3", 3),
            ],
        )
        division = self.season.divisions.get(upstream_id=MENS_DIV_1)
        self.assertEqual(division.upstream_backend.name, "revolutioniseSPORT")
        self.assertEqual(division.upstream_title, "Mens Division 1")
        # The points scheme was inferred from the ladder, the forfeit score
        # from the forfeit that was played with one.
        self.assertEqual(
            division.points_formula, "3*win + 2*draw + 1*loss + 3*forfeit_for"
        )
        self.assertEqual(division.forfeit_for_score, 5)
        self.assertEqual(division.forfeit_against_score, 0)
        self.assertEqual(
            list(division.stages.values_list("title", "order", "keep_ladder")),
            [(REGULAR_STAGE_TITLE, 1, True), (FINALS_STAGE_TITLE, 2, False)],
        )
        self.assertEqual(
            list(division.teams.values_list("upstream_id", "title")),
            [
                (CRUSHERS, "Crushers"),
                ("revolutionise:405386", "Erina"),
                ("revolutionise:405368", "The Entrance"),
                (GOSFORD, "Gosford"),
            ],
        )
        self.assertEqual(division.stages.get(order=1).pools.count(), 0)

        # Requests: index, then per grade its page, 23 rounds and ladder,
        # plus one iCalendar feed and one game page for the competition.
        self.assertEqual(len(self.session.calls), 1 + 3 * 25 + 1 + 1)

    def test_matches(self):
        self.sync()
        played = Match.objects.get(upstream_id="revolutionise:2433163")
        self.assertEqual(played.stage.title, REGULAR_STAGE_TITLE)
        self.assertEqual(played.round, 1)
        self.assertEqual(played.label, None)
        self.assertEqual(played.home_team.title, "Erina")
        self.assertEqual(played.away_team.title, "Crushers")
        self.assertEqual((played.home_team_score, played.away_team_score), (6, 1))
        self.assertEqual(played.date, date(2026, 3, 20))
        self.assertEqual(played.time, time(20, 0))
        self.assertEqual(played.datetime.astimezone(SYDNEY).hour, 20)
        self.assertEqual(played.play_at.title, "Elaine Johnston Pitch")
        venue = played.play_at.ground.venue
        self.assertEqual(venue.title, "Central Coast Hockey Park")
        self.assertEqual(venue.timezone, SYDNEY)
        self.assertEqual(venue.latlng.split(",")[2], "15")
        self.assertAlmostEqual(float(venue.latlng.split(",")[0]), -33.2712, places=3)
        self.assertEqual(
            sorted(Ground.objects.values_list("title", flat=True)),
            [
                "Elaine Johnston Pitch",
                "Elaine Johnston Pitch (H1)",
                "Garry Denson Pitch",
            ],
        )

        # A forfeit takes the division's forfeit scores, whatever was shown.
        forfeit = Match.objects.get(upstream_id="revolutionise:2433178")
        self.assertEqual(forfeit.is_forfeit, True)
        self.assertEqual(forfeit.forfeit_winner.title, "The Entrance")
        self.assertEqual((forfeit.home_team_score, forfeit.away_team_score), (5, 0))

        # Byes have no page of their own; they are dated by their round and
        # count once it is over.
        bye = Match.objects.get(upstream_id="revolutionise:bye/11184/1/405387")
        self.assertEqual(bye.is_bye, True)
        self.assertEqual(bye.bye_processed, True)
        self.assertEqual(bye.home_team.title, "Erina")
        self.assertEqual(bye.away_team, None)
        self.assertEqual(bye.date, date(2026, 3, 21))
        self.assertEqual((bye.time, bye.datetime, bye.play_at), (None, None, None))
        self.assertEqual(Match.objects.filter(is_bye=True).count(), 19)

        # Finals carry the round names and sit in the finals stage.
        final = Match.objects.get(upstream_id="revolutionise:2638987")
        self.assertEqual(final.stage.title, FINALS_STAGE_TITLE)
        self.assertEqual(final.label, "Grand Finals")
        self.assertEqual(final.round, 23)
        self.assertEqual((final.home_team_score, final.away_team_score), (4, 3))
        # ... and a final yet to be scored has no result.
        unplayed = Match.objects.get(upstream_id="revolutionise:2638985")
        self.assertEqual(
            (unplayed.home_team_score, unplayed.away_team_score), (None, None)
        )

    def test_ladder_matches_the_site(self):
        self.sync()
        division = self.season.divisions.get(upstream_id=MENS_DIV_1)
        ladder = LadderSummary.objects.filter(stage__division=division).order_by(
            "-points", "-difference"
        )
        # The points and positions are the site's. The Entrance's win by
        # forfeit is a forfeit_for here rather than one of its wins, and
        # Gosford's forfeit is a forfeit_against rather than a loss; both
        # count as played, as they do on the site.
        self.assertEqual(
            [
                (
                    row.team.title,
                    row.played,
                    row.win,
                    row.draw,
                    row.loss,
                    row.forfeit_for,
                    row.forfeit_against,
                    int(row.points),
                )
                for row in ladder
            ],
            [
                ("Crushers", 18, 10, 3, 5, 0, 0, 41),
                ("Erina", 18, 8, 4, 6, 0, 0, 38),
                ("The Entrance", 18, 5, 3, 9, 1, 0, 33),
                ("Gosford", 18, 6, 2, 9, 0, 1, 31),
            ],
        )
        self.assertEqual(
            division.stages.get(title=FINALS_STAGE_TITLE).ladder_summary.count(), 0
        )

    def test_repeat_is_idempotent(self):
        self.sync()
        result = self.sync()
        self.assertEqual(result.created, {})
        self.assertEqual(result.updated, {})
        self.assertEqual(result.deleted, {})
        self.assertEqual(result.detached, {})
        self.assertEqual(result.warnings, [])
        self.assertEqual(Match.objects.count(), 170)

    def test_remote_rename_is_applied_or_reported(self):
        self.sync()
        division = self.season.divisions.get(upstream_id=MENS_DIV_1)
        team = Team.objects.get(upstream_id=CRUSHERS)
        team.title = "Toukley Crushers"
        team.save()

        result = self.sync(
            renames={
                "Mens Division 1": "Mens Premier League",
                "Crushers": "Wyong Crushers",
            }
        )
        division.refresh_from_db()
        team.refresh_from_db()
        self.assertEqual(
            (division.title, division.slug),
            ("Mens Premier League", "mens-premier-league"),
        )
        self.assertEqual(team.title, "Toukley Crushers")
        self.assertEqual(team.upstream_title, "Wyong Crushers")
        self.assertIs(team.upstream_title_changed, True)
        # Every grade's Crushers was renamed; only the one with a local name
        # is reported.
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("Wyong Crushers", result.warnings[0])
        self.assertIn(CRUSHERS, result.warnings[0])

    def test_whole_organisation_needs_every_grade(self):
        # The index lists competitions whose pages were not captured, so a
        # season covering the whole organisation cannot be fetched; nothing
        # is written when any page is missing.
        self.season.upstream_url = CCHA_URL
        self.season.save()
        with self.assertRaises(UpstreamTransportError):
            self.sync()
        self.assertEqual(Division.objects.count(), 0)

    def test_competition_must_be_listed(self):
        self.season.upstream_url = "https://www.revolutionise.com.au/ccha/games/99999"
        self.season.save()
        with self.assertRaises(UpstreamResponseError):
            self.sync()
        self.assertEqual(Division.objects.count(), 0)

    def test_connection_failure_changes_nothing(self):
        self.sync()
        self.session.exception = ConnectionError("boom")
        before = list(Match.objects.values_list("pk", "home_team_score"))
        with self.assertRaises(UpstreamTransportError):
            with mock.patch(
                "tournamentcontrol.competition.upstream.base.requests.RequestException",
                ConnectionError,
            ):
                self.sync()
        self.assertEqual(
            list(Match.objects.values_list("pk", "home_team_score")), before
        )

    def test_missing_ical_and_game_page_fall_back(self):
        # The auxiliary pages decorate the import; the season's time zone and
        # no coordinates are used when they cannot be read.
        for url in list(self.session.handlers):
            if "/export/ical/" in url or "/game/" in url:
                del self.session.handlers[url]
        result = self.sync()
        self.assertEqual(result.created["division"], 3)
        venue = Venue.objects.get()
        self.assertEqual(venue.timezone, SYDNEY)
        self.assertEqual(venue.latlng, "")
        played = Match.objects.get(upstream_id="revolutionise:2433163")
        self.assertEqual(played.time, time(20, 0))

    def test_default_points_without_a_ladder(self):
        # Drop the ladder link and the ladder page itself: the division is
        # created with the default formula and the administrator is told.
        grade_url = RevolutioniseURL(CCHA_MENS_URL).grade_url(25527, 3741)
        original = self.session.handlers[grade_url]

        def without_ladder(method, url, kwargs):
            response = original(method, url, kwargs)
            response.text = response.text.replace("pointscore/25527/3741", "nowhere")
            return response

        self.session.handlers[grade_url] = without_ladder
        result = self.sync()
        division = self.season.divisions.get(upstream_id=MENS_DIV_1)
        self.assertEqual(
            division.points_formula, "3*win + 2*draw + 1*loss + 3*bye + 3*forfeit_for"
        )
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("no ladder", result.warnings[0])
        self.assertIn(MENS_DIV_1, result.warnings[0])


class CurrentLayoutSyncTests(TestCase):
    """Synchronisation from the pages in the November 2026 layout."""

    def setUp(self):
        super().setUp()
        self.season = factories.SeasonFactory.create(
            title="Indoor 2026",
            timezone=SYDNEY,
            competition__title="Central Coast Hockey",
            competition__upstream_url=CCHA_URL,
            upstream_url=CCHA_INDOOR_URL,
        )
        self.session = ccha_session(capture=REVOLUTIONISE_CAPTURE_2026_11)
        self.revolutionise = RevolutioniseClient(session=self.session)

    def sync(self):
        with freeze_time(CAPTURED_2026_11_AT):
            return synchronise_season(self.season, self.revolutionise)

    def kick_offs(self):
        return list(
            Match.objects.order_by("pk").values_list("pk", "date", "time", "datetime")
        )

    def test_every_fixture_is_dated(self):
        result = self.sync()
        self.assertEqual(result.created["match"], 110)
        self.assertEqual(Match.objects.filter(is_bye=False).count(), 100)
        self.assertEqual(
            Match.objects.filter(is_bye=False, date__isnull=True).count(), 0
        )
        self.assertEqual(
            Match.objects.filter(is_bye=False, time__isnull=True).count(), 0
        )
        played = Match.objects.get(upstream_id="revolutionise:2679268")
        self.assertEqual(played.stage.division.upstream_id, INDOOR_INTERMEDIATE)
        self.assertEqual((played.date, played.time), (date(2026, 11, 30), time(18, 35)))
        self.assertEqual(played.datetime.astimezone(SYDNEY).hour, 18)

    def test_stored_kick_offs_survive_a_sync(self):
        self.sync()
        before = self.kick_offs()
        result = self.sync()
        self.assertEqual(result.updated, {})
        self.assertEqual(self.kick_offs(), before)

    def test_unreadable_round_changes_nothing(self):
        # Should the site move the date column again, the round's fixtures
        # have no date while its heading has one: the sync stops and no
        # stored kick-off is cleared.
        self.sync()
        before = self.kick_offs()
        url = RevolutioniseURL(CCHA_INDOOR_URL).round_url(27681, 30193, 8)
        original = self.session.handlers[url]

        def moved(method, url, kwargs):
            response = original(method, url, kwargs)
            response.text = response.text.replace('"col-md-7 ', '"col-lg-7 ')
            return response

        self.session.handlers[url] = moved
        with self.assertRaisesMessage(UpstreamResponseError, url):
            self.sync()
        self.assertEqual(self.kick_offs(), before)


class AdminTests(WarmCachesMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.superuser = UserFactory.create(is_staff=True, is_superuser=True)
        self.season = factories.SeasonFactory.create(
            competition__upstream_url=CCHA_URL, upstream_url=CCHA_MENS_URL
        )
        self.args = (self.season.competition_id, self.season.pk)

    def test_season_list_names_the_provider(self):
        sync = self.reverse("admin:fixja:competition:season:upstream-sync", *self.args)
        with self.login(self.superuser):
            self.warm_caches()
            with self.assertNumQueries(by_shell(workbook=18, explorer=15)):
                self.get_check_200(
                    "admin:fixja:competition:edit", self.season.competition_id
                )
            self.assertResponseContains(
                by_shell(
                    workbook=(
                        f'<a href="{sync}">'
                        '<svg class="wb-icon" aria-hidden="true" focusable="false">'
                        '<use href="/static/touchtechnology/admin/workbook/icons.svg#refresh-cw">'
                        "</use></svg>Sync with revolutioniseSPORT</a>"
                    ),
                    explorer=(
                        f'<a href="{sync}">'
                        '<svg class="icon" aria-hidden="true" focusable="false">'
                        '<use href="/static/touchtechnology/admin/explorer/img/icons.svg#refresh">'
                        "</use></svg>Synchronise from revolutioniseSPORT</a>"
                    ),
                )
            )

    @mock.patch("tournamentcontrol.competition.admin.synchronise_upstream_season")
    def test_sync_view(self, task):
        with self.login(self.superuser):
            self.assertGoodView(
                "admin:fixja:competition:season:upstream-sync", *self.args
            )
            self.assertResponseContains("<h1>Synchronise with revolutioniseSPORT</h1>")
            self.assertResponseContains(
                f'<a href="{CCHA_MENS_URL}" target="_blank" rel="noopener">'
                f"{CCHA_MENS_URL}</a>"
            )
            self.post("admin:fixja:competition:season:upstream-sync", *self.args)
            self.assert_http_302_found(url=self.season.urls["edit"])
        task.delay.assert_called_once_with(self.season.pk)

    def test_competition_form_canonicalises(self):
        competition = self.season.competition
        data = {"title": competition.title, "slug": competition.slug, "enabled": True}
        for url in (
            "https://www.revolutionise.com.au/ccha",
            "https://www.revolutionise.com.au/ccha/pointscores",
            "https://www.revolutionise.com.au/ccha/games/25527/3741",
        ):
            form = CompetitionForm(
                data=dict(data, upstream_url=url),
                instance=competition,
                user=self.superuser,
            )
            self.assertEqual(form.errors.get("upstream_url"), None, url)
            self.assertEqual(form.cleaned_data["upstream_url"], CCHA_URL)
        form = CompetitionForm(
            data=dict(data, upstream_url="https://www.revolutionise.com.au/ccha/shop"),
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
            "upstream_url": "https://www.revolutionise.com.au/ccha/games/25527/3741/round/3",
        }
        form = SeasonForm(data=data, instance=self.season, user=self.superuser)
        self.assertEqual(form.errors, {})
        self.assertEqual(form.cleaned_data["upstream_url"], CCHA_MENS_URL)

        form = SeasonForm(
            data=dict(data, upstream_url=CCHA_URL),
            instance=self.season,
            user=self.superuser,
        )
        self.assertEqual(form.errors, {})
        self.assertEqual(form.cleaned_data["upstream_url"], CCHA_URL)

        for url in (
            "https://www.revolutionise.com.au/other/games/25527",
            "https://tfa.mysideline.com.au/competitions/association/6338?season=2026",
        ):
            form = SeasonForm(
                data=dict(data, upstream_url=url),
                instance=self.season,
                user=self.superuser,
            )
            self.assertEqual(len(form.errors["upstream_url"]), 1, url)


class MigrationTests(TransactionTestCase):
    """
    The MySideline link of existing data becomes the generic upstream link.
    """

    migrate_from = [("competition", "0065_compops_live_stream_status")]
    migrate_to = [("competition", "0067_remove_mysideline")]

    def test_mysideline_data_is_carried_over(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        apps = executor.loader.project_state(self.migrate_from).apps
        Competition = apps.get_model("competition", "Competition")
        Season = apps.get_model("competition", "Season")
        Division = apps.get_model("competition", "Division")
        Team = apps.get_model("competition", "Team")

        competition = Competition.objects.create(
            title="State Cup",
            slug="state-cup",
            order=1,
            mysideline_url="https://tfa.mysideline.com.au/competitions/association/299999",
        )
        season = Season.objects.create(
            competition=competition,
            title="2025",
            slug="2025",
            order=1,
            mysideline_season=2025,
            mysideline_season_tag=2,
        )
        unlinked = Season.objects.create(
            competition=competition, title="2024", slug="2024", order=2
        )
        division = Division.objects.create(
            season=season,
            title="Men's Open A",
            slug="mens-open-a",
            order=1,
            mysideline_id=65396575,
            mysideline_title="2025 SC Men's Open A",
            mysideline_title_synced="2025 SC Men's Open A",
            points_formula="3*win",
        )
        team = Team.objects.create(
            division=division,
            title="Doyalson",
            slug="doyalson",
            order=1,
            mysideline_id=65576405,
            mysideline_title="2025 SC Doyalson MOA",
            mysideline_title_synced="2025 SC Doyalson MOA",
        )

        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(self.migrate_to)
        apps = executor.loader.project_state(self.migrate_to).apps
        Competition = apps.get_model("competition", "Competition")
        Season = apps.get_model("competition", "Season")
        Division = apps.get_model("competition", "Division")
        Team = apps.get_model("competition", "Team")

        self.assertEqual(
            Competition.objects.get(pk=competition.pk).upstream_url,
            "https://tfa.mysideline.com.au/competitions/association/299999",
        )
        self.assertEqual(
            Season.objects.get(pk=season.pk).upstream_url,
            "https://tfa.mysideline.com.au/competitions/association/299999"
            "?season=2025&seasonTag=2",
        )
        self.assertEqual(Season.objects.get(pk=unlinked.pk).upstream_url, None)
        division = Division.objects.get(pk=division.pk)
        self.assertEqual(division.upstream_id, "mysideline:65396575")
        self.assertEqual(division.upstream_title, "2025 SC Men's Open A")
        self.assertEqual(division.upstream_title_synced, "2025 SC Men's Open A")
        team = Team.objects.get(pk=team.pk)
        self.assertEqual(team.upstream_id, "mysideline:65576405")
        self.assertEqual(team.upstream_title, "2025 SC Doyalson MOA")

        # Data synchronised from another backend after the upgrade has no
        # MySideline form; rolling back must leave it unlinked, not fail.
        Match = apps.get_model("competition", "Match")
        Stage = apps.get_model("competition", "Stage")
        stage = Stage.objects.create(
            division_id=division.pk,
            title="Regular Season",
            slug="regular-season",
            order=1,
        )
        other = Division.objects.create(
            season_id=season.pk,
            title="Mens Division 1",
            slug="mens-division-1",
            order=2,
            upstream_id="revolutionise:25527/3741",
            upstream_title="Mens Division 1",
            upstream_title_synced="Mens Division 1",
            points_formula="3*win",
        )
        match = Match.objects.create(
            stage_id=stage.pk, home_team_id=team.pk, upstream_id="mysideline:1388870728"
        )

        # ... and back again: the MySideline columns are restored from the
        # qualified identifiers and the filtered season URL.
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(self.migrate_from)
        apps = executor.loader.project_state(self.migrate_from).apps
        Competition = apps.get_model("competition", "Competition")
        Season = apps.get_model("competition", "Season")
        Division = apps.get_model("competition", "Division")
        Team = apps.get_model("competition", "Team")
        Match = apps.get_model("competition", "Match")

        self.assertEqual(
            Competition.objects.get(pk=competition.pk).mysideline_url,
            "https://tfa.mysideline.com.au/competitions/association/299999",
        )
        season = Season.objects.get(pk=season.pk)
        self.assertEqual(
            (season.mysideline_season, season.mysideline_season_tag), (2025, 2)
        )
        unlinked = Season.objects.get(pk=unlinked.pk)
        self.assertEqual(
            (unlinked.mysideline_season, unlinked.mysideline_season_tag),
            (None, None),
        )
        division = Division.objects.get(pk=division.pk)
        self.assertEqual(division.mysideline_id, 65396575)
        self.assertEqual(division.mysideline_title, "2025 SC Men's Open A")
        self.assertEqual(division.mysideline_title_synced, "2025 SC Men's Open A")
        self.assertEqual(Team.objects.get(pk=team.pk).mysideline_id, 65576405)
        self.assertEqual(Match.objects.get(pk=match.pk).mysideline_id, 1388870728)
        other = Division.objects.get(pk=other.pk)
        self.assertEqual(other.mysideline_id, None)
        self.assertEqual(other.mysideline_title, "Mens Division 1")
        self.assertEqual(
            sorted(
                Division._meta.get_field(f.name).name
                for f in Division._meta.fields
                if f.name.startswith(("mysideline", "upstream"))
            ),
            ["mysideline_id", "mysideline_title", "mysideline_title_synced"],
        )

        # Forward once more: the second upgrade reproduces the first.
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(self.migrate_to)
        apps = executor.loader.project_state(self.migrate_to).apps
        Division = apps.get_model("competition", "Division")
        Match = apps.get_model("competition", "Match")
        self.assertEqual(
            Division.objects.get(pk=division.pk).upstream_id, "mysideline:65396575"
        )
        self.assertEqual(Division.objects.get(pk=other.pk).upstream_id, None)
        self.assertEqual(
            Match.objects.get(pk=match.pk).upstream_id, "mysideline:1388870728"
        )

        # Migrate everything else forward again so later tests see the
        # expected schema.
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())
