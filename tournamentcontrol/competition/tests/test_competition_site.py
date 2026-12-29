import io
import re
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from django.apps import apps
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from freezegun import freeze_time
from icalendar import Calendar
from PIL import Image
from test_plus import TestCase

from touchtechnology.common.tests.caches import WarmCachesMixin
from tournamentcontrol.competition.draw import schemas
from tournamentcontrol.competition.draw.builders import build
from tournamentcontrol.competition.models import Match, Team
from tournamentcontrol.competition.sites import competition as competition_site
from tournamentcontrol.competition.tests import factories
from tournamentcontrol.competition.utils import round_robin_format


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class GoodViewTests(TestCase):
    def test_index(self):
        self.assertGoodView("competition:index")

    def test_competition(self):
        competition = factories.CompetitionFactory.create()
        self.assertGoodView("competition:competition", competition.slug)

    def test_season(self):
        season = factories.SeasonFactory.create()
        self.assertGoodView("competition:season", season.competition.slug, season.slug)

    def test_season_calendar(self):
        # TODO load matches to see if the query count is scaled properly
        stage = factories.StageFactory.create()
        factories.MatchFactory.create_batch(
            5, stage=stage, date="2022-07-02", time="09:00", datetime="2022-07-02 09:00"
        )
        self.assertGoodView(
            "competition:calendar",
            stage.division.season.competition.slug,
            stage.division.season.slug,
        )

    def test_season_videos(self):
        season = factories.SeasonFactory.create()
        self.assertGoodView(
            "competition:season-videos", season.competition.slug, season.slug
        )

    def test_club(self):
        club = factories.ClubFactory.create()
        stage = factories.StageFactory.create()
        stage.division.season.competition.clubs.add(club)
        team = factories.TeamFactory.create(club=club, division=stage.division)
        factories.MatchFactory.create_batch(stage=stage, home_team=team, size=10)
        self.assertGoodView(
            "competition:club",
            competition=stage.division.season.competition.slug,
            season=stage.division.season.slug,
            club=club.slug,
        )

    def test_club_calendar(self):
        club = factories.ClubFactory.create()
        stage = factories.StageFactory.create(division__season__disable_calendar=True)
        stage.division.season.competition.clubs.add(club)
        team = factories.TeamFactory.create(club=club, division=stage.division)
        factories.MatchFactory.create_batch(stage=stage, home_team=team, size=10)
        self.get(
            "competition:calendar",
            competition=stage.division.season.competition.slug,
            season=stage.division.season.slug,
            club=club.slug,
        )
        self.assert_http_410_gone()

    def test_division(self):
        division = factories.DivisionFactory.create()
        self.assertGoodView(
            "competition:division",
            division.season.competition.slug,
            division.season.slug,
            division.slug,
        )

    def test_division_calendar(self):
        division = factories.DivisionFactory.create()
        self.assertGoodView(
            "competition:calendar",
            competition=division.season.competition.slug,
            season=division.season.slug,
            division=division.slug,
        )

    def test_stage(self):
        stage = factories.StageFactory.create()
        self.assertGoodView(
            "competition:stage",
            stage.division.season.competition.slug,
            stage.division.season.slug,
            stage.division.slug,
            stage.slug,
        )

    def test_stage_group(self):
        pool = factories.StageGroupFactory.create()
        self.assertGoodView(
            "competition:pool",
            pool.stage.division.season.competition.slug,
            pool.stage.division.season.slug,
            pool.stage.division.slug,
            pool.stage.slug,
            pool.slug,
        )

    def test_team(self):
        stage = factories.StageFactory.create()
        team = factories.TeamFactory.create(division=stage.division)
        factories.MatchFactory.create_batch(
            stage=stage,
            home_team=team,
            size=5,
            datetime=datetime(2022, 7, 2, 9, tzinfo=ZoneInfo("UTC")),
        )
        self.assertGoodView(
            "competition:team",
            stage.division.season.competition.slug,
            stage.division.season.slug,
            stage.division.slug,
            team.slug,
        )

    def test_match(self):
        match = factories.MatchFactory.create()
        self.assertGoodView(
            "competition:match",
            match.stage.division.season.competition.slug,
            match.stage.division.season.slug,
            match.stage.division.slug,
            match.pk,
        )

    def test_match_gone(self):
        opts = [
            {"is_bye": True},
            {"home_team": None},
            {"away_team": None},
        ]
        for kw in opts:
            match = factories.MatchFactory.create(**kw)
            self.get(
                "competition:match",
                match.stage.division.season.competition.slug,
                match.stage.division.season.slug,
                match.stage.division.slug,
                match.pk,
            )
            self.assert_http_410_gone()

    def test_match_video(self):
        match = factories.MatchFactory.create(videos=["https://youtu.be/jNQXAC9IVRw"])
        self.assertGoodView(
            "competition:match-video",
            match.stage.division.season.competition.slug,
            match.stage.division.season.slug,
            match.stage.division.slug,
            match.pk,
        )
        # The page embeds the video; the rest of the iframe's attributes are
        # django-embed-video's own, and 1.5 added ``referrerpolicy`` to them.
        self.assertRegex(
            self.last_response.content.decode(),
            r'<iframe width="480" height="360" '
            r'src="http://www\.youtube\.com/embed/jNQXAC9IVRw\?wmode=opaque"'
            r"[^>]*></iframe>",
        )

    def test_match_video_gone(self):
        opts = [
            {"is_bye": True},
            {"home_team": None},
            {"away_team": None},
        ]
        for kw in opts:
            match = factories.MatchFactory.create(**kw)
            self.get(
                "competition:match-video",
                match.stage.division.season.competition.slug,
                match.stage.division.season.slug,
                match.stage.division.slug,
                match.pk,
            )
            self.assert_http_410_gone()

    def test_venue(self):
        venue = factories.VenueFactory.create()
        factories.MatchFactory.create(
            play_at=venue, stage__division__season=venue.season
        )
        self.assertGoodView(
            "competition:venue",
            venue.season.competition.slug,
            venue.season.slug,
            venue.slug,
        )

    def test_venue_date(self):
        venue = factories.VenueFactory.create()
        factories.MatchFactory.create(
            play_at=venue,
            stage__division__season=venue.season,
            datetime=datetime(2025, 3, 13, 10, tzinfo=ZoneInfo("UTC")),
        )
        self.assertGoodView(
            "competition:venue",
            venue.season.competition.slug,
            venue.season.slug,
            venue.slug,
            "20250313",
        )

    def test_ground(self):
        ground = factories.GroundFactory.create()
        factories.MatchFactory.create(
            play_at=ground, stage__division__season=ground.venue.season
        )
        self.assertGoodView(
            "competition:ground",
            ground.venue.season.competition.slug,
            ground.venue.season.slug,
            ground.venue.slug,
            ground.slug,
        )

    def test_ground_date(self):
        ground = factories.GroundFactory.create()
        factories.MatchFactory.create(
            play_at=ground,
            stage__division__season=ground.venue.season,
            date=date(2025, 3, 13),
            time=time(10, 0),
            datetime=datetime(2025, 3, 13, 10, tzinfo=ZoneInfo("UTC")),
        )
        self.assertGoodView(
            "competition:ground",
            ground.venue.season.competition.slug,
            ground.venue.season.slug,
            ground.venue.slug,
            ground.slug,
            "20250313",
        )


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class FrontEndTests(TestCase):
    def test_competition_list(self):
        comp_1 = factories.CompetitionFactory.create()
        comp_2 = factories.CompetitionFactory.create(enabled=False)
        self.get("competition:index")
        url_1 = self.reverse("competition:competition", comp_1.slug)
        url_2 = self.reverse("competition:competition", comp_2.slug)
        self.assertResponseContains(f'<h2><a href="{url_1}">{comp_1.title}</a></h2>')
        self.assertResponseNotContains(f'<h2><a href="{url_2}">{comp_2.title}</a></h2>')

    def test_season_list(self):
        season = factories.SeasonFactory.create()
        self.assertGoodView("competition:season", season.competition.slug, season.slug)
        self.assertResponseContains(
            f"<h1>{season.competition.title} - {season.title}</h1>"
        )

        season = factories.SeasonFactory.create(competition__enabled=False)
        self.get("competition:competition", season.competition.slug)
        self.assert_http_404_not_found()

    def test_division_list(self):
        division = factories.DivisionFactory.create()
        self.assertGoodView(
            "competition:season", division.season.competition.slug, division.season.slug
        )
        url = self.reverse(
            "competition:division",
            division.season.competition.slug,
            division.season.slug,
            division.slug,
        )
        self.assertResponseContains(f'<a href="{url}">{division.title}</a>')

    def test_division_view(self):
        division = factories.DivisionFactory.create()
        self.assertGoodView(
            "competition:division",
            division.season.competition.slug,
            division.season.slug,
            division.slug,
        )
        self.assertResponseContains(f"<h2>{division.title}</h2>")

    @freeze_time("2013-11-01")
    def test_upcoming_matches(self):
        division = factories.DivisionFactory.create()
        factories.MatchFactory.create_batch(
            stage__division=division,
            datetime=datetime(2013, 11, 22, 10, tzinfo=ZoneInfo("UTC")),
            size=10,
        )
        self.assertGoodView(
            "competition:season", division.season.competition.slug, division.season.slug
        )
        self.assertResponseContains("<h3>Nov. 22, 2013</h3>")

    def test_division_match_list(self):
        division = factories.DivisionFactory.create()
        factories.MatchFactory.create_batch(stage__division=division, size=10)
        self.assertGoodView(
            "competition:division",
            division.season.competition.slug,
            division.season.slug,
            division.slug,
        )
        for team in division.teams.all():
            href = self.reverse(
                "competition:team",
                division.season.competition.slug,
                division.season.slug,
                division.slug,
                team.slug,
            )
            self.assertResponseContains(f'<a href="{href}">{team.title}</a>')

    def test_team_schedule_dates_the_first_game_of_each_day(self):
        """
        The date is written against the first game of a day and left out
        of the rest, instead of repeating on every match, so how many
        games are played on a day can be seen at a glance.
        """
        stage = factories.StageFactory.create()
        team = factories.TeamFactory.create(division=stage.division)
        # One game on the 2nd, two on the 3rd.
        fixtures = (
            ("Ireland", datetime(2022, 7, 2, 9, tzinfo=ZoneInfo("UTC"))),
            ("Wales", datetime(2022, 7, 3, 9, tzinfo=ZoneInfo("UTC"))),
            ("England", datetime(2022, 7, 3, 9, tzinfo=ZoneInfo("UTC"))),
        )
        for title, when in fixtures:
            factories.MatchFactory.create(
                stage=stage,
                home_team=team,
                away_team=factories.TeamFactory.create(
                    division=stage.division, title=title, club__title=title
                ),
                datetime=when,
            )
        self.assertGoodView(
            "competition:team",
            stage.division.season.competition.slug,
            stage.division.season.slug,
            stage.division.slug,
            team.slug,
        )

        def opponent(title):
            href = self.reverse(
                "competition:team",
                stage.division.season.competition.slug,
                stage.division.season.slug,
                stage.division.slug,
                title.lower(),
            )
            return '<td class="team {0}"><a href="{1}">{2}</a></td>'.format(
                title.lower(), href, title
            )

        content = self.last_response.content.decode()
        self.assertHTMLEqual(
            content.split('<table class="team draw">')[1].split("</table>")[0],
            """
            <thead>
                <tr>
                    <th>Date</th>
                    <th>Time</th>
                    <th>Venue</th>
                    <th>Opponent</th>
                    <th>Result</th>
                    <th></th>
                </tr>
            </thead>
            <tbody>
                <tr class="first odd last">
                    <td class="date">July 2, 2022</td>
                    <td class="time">9 a.m.</td>
                    <td class="venue">TBA</td>
                    {ireland}
                    <td>-</td>
                    <td></td>
                </tr>
                <tr class="first even">
                    <td class="date">July 3, 2022</td>
                    <td class="time">9 a.m.</td>
                    <td class="venue">TBA</td>
                    {wales}
                    <td>-</td>
                    <td></td>
                </tr>
                <tr class="odd last">
                    <td class="date"></td>
                    <td class="time">9 a.m.</td>
                    <td class="venue">TBA</td>
                    {england}
                    <td>-</td>
                    <td></td>
                </tr>
            </tbody>
            """.format(
                ireland=opponent("Ireland"),
                wales=opponent("Wales"),
                england=opponent("England"),
            ),
        )

    def test_team_schedule_dates_an_unscheduled_day_tba(self):
        """
        Matches that have no date are grouped under no date at all, and
        that group is headed TBA rather than the literal ``None``.
        """
        stage = factories.StageFactory.create()
        team = factories.TeamFactory.create(division=stage.division)
        # Both games unscheduled, so both land in the ``None`` group.
        for index, title in enumerate(("Fiji", "Samoa"), start=1):
            factories.MatchFactory.create(
                stage=stage,
                home_team=team,
                away_team=factories.TeamFactory.create(
                    division=stage.division, title=title, club__title=title
                ),
                round=index,
                datetime=None,
                date=None,
                time=None,
            )
        self.assertGoodView(
            "competition:team",
            stage.division.season.competition.slug,
            stage.division.season.slug,
            stage.division.slug,
            team.slug,
        )

        def opponent(title):
            href = self.reverse(
                "competition:team",
                stage.division.season.competition.slug,
                stage.division.season.slug,
                stage.division.slug,
                title.lower(),
            )
            return '<td class="team {0}"><a href="{1}">{2}</a></td>'.format(
                title.lower(), href, title
            )

        content = self.last_response.content.decode()
        self.assertHTMLEqual(
            content.split('<table class="team draw">')[1].split("</table>")[0],
            """
            <thead>
                <tr>
                    <th>Date</th>
                    <th>Time</th>
                    <th>Venue</th>
                    <th>Opponent</th>
                    <th>Result</th>
                    <th></th>
                </tr>
            </thead>
            <tbody>
                <tr class="first odd">
                    <td class="date">TBA</td>
                    <td class="time">TBA</td>
                    <td class="venue">TBA</td>
                    {fiji}
                    <td>-</td>
                    <td></td>
                </tr>
                <tr class="even last">
                    <td class="date"></td>
                    <td class="time">TBA</td>
                    <td class="venue">TBA</td>
                    {samoa}
                    <td>-</td>
                    <td></td>
                </tr>
            </tbody>
            """.format(
                fiji=opponent("Fiji"),
                samoa=opponent("Samoa"),
            ),
        )

    def test_team_calendar(self):
        team = factories.TeamFactory.create()
        factories.MatchFactory.create_batch(
            stage__division=team.division, home_team=team, size=5
        )
        self.assertGoodView(
            "competition:calendar",
            team.division.season.competition.slug,
            team.division.season.slug,
            team.division.slug,
            team.slug,
        )
        for opponent in team.division.teams.exclude(pk=team.pk):
            subject = f"{team.title} vs {opponent.title}"
            self.assertResponseContains(subject, html=False)

    @unittest.expectedFailure
    def test_team_calendar_disabled(self):
        season = factories.SeasonFactory.create(disable_calendar=True)
        team = factories.TeamFactory.create(division__season=season)
        factories.MatchFactory.create_batch(
            stage__division=team.division, home_team=team, size=5
        )
        self.assertGoodView(
            "competition:calendar",
            team.division.season.competition.slug,
            team.division.season.slug,
            team.division.slug,
            team.slug,
        )

    def test_division_calendar(self):
        team = factories.TeamFactory.create()
        factories.MatchFactory.create_batch(
            stage__division=team.division, home_team=team, size=5
        )
        self.assertGoodView(
            "competition:calendar",
            team.division.season.competition.slug,
            team.division.season.slug,
            team.division.slug,
        )
        for opponent in team.division.teams.exclude(pk=team.pk):
            subject = f"{team.title} vs {opponent.title}"
            self.assertResponseContains(subject, html=False)

    @unittest.expectedFailure
    def test_division_calendar_disabled(self):
        season = factories.SeasonFactory.create(disable_calendar=True)
        team = factories.TeamFactory.create(division__season=season)
        factories.MatchFactory.create_batch(
            stage__division=team.division, home_team=team, size=5
        )
        self.assertGoodView(
            "competition:calendar",
            team.division.season.competition.slug,
            team.division.season.slug,
            team.division.slug,
        )

    def test_season_calendar(self):
        team = factories.TeamFactory.create()
        factories.MatchFactory.create_batch(
            stage__division=team.division, home_team=team, size=5
        )
        self.assertGoodView(
            "competition:calendar",
            team.division.season.competition.slug,
            team.division.season.slug,
        )
        for opponent in team.division.teams.exclude(pk=team.pk):
            subject = f"{team.title} vs {opponent.title}"
            self.assertResponseContains(subject, html=False)

    @unittest.expectedFailure
    def test_season_calendar_disabled(self):
        season = factories.SeasonFactory.create(disable_calendar=True)
        team = factories.TeamFactory.create(division__season=season)
        factories.MatchFactory.create_batch(
            stage__division=team.division, home_team=team, size=5
        )
        self.assertGoodView(
            "competition:calendar",
            team.division.season.competition.slug,
            team.division.season.slug,
        )


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class CalendarQueryTests(TestCase):
    """Test that calendar views use an efficient number of database queries."""

    @classmethod
    def setUpTestData(cls):
        cls.stage = factories.StageFactory.create()
        cls.division = cls.stage.division
        cls.season = cls.division.season
        cls.competition = cls.season.competition

        cls.team_a = factories.TeamFactory.create(division=cls.division)
        cls.team_b = factories.TeamFactory.create(division=cls.division)

        factories.MatchFactory.create_batch(
            stage=cls.stage,
            home_team=cls.team_a,
            away_team=cls.team_b,
            size=10,
        )

    def setUp(self):
        super().setUp()
        # Archived feeds are stored in the cache, which outlives each test.
        cache.clear()
        # Fetch a feed no test looks at, so that the lookups made by
        # middleware are already cached and do not count against the tests.
        self.get(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
            division=self.division.slug,
            team=self.team_b.slug,
        )

    def test_team_calendar_query_count(self):
        # Middleware redirect check (1) + slug resolution (1) + last match (1)
        # + match query (1)
        with self.assertNumQueries(4):
            self.get(
                "competition:calendar",
                competition=self.competition.slug,
                season=self.season.slug,
                division=self.division.slug,
                team=self.team_a.slug,
            )
        self.assert_http_200_ok()

    def test_division_calendar_query_count(self):
        # Middleware redirect check (1) + slug resolution (1) + last match (1)
        # + match query (1)
        with self.assertNumQueries(4):
            self.get(
                "competition:calendar",
                competition=self.competition.slug,
                season=self.season.slug,
                division=self.division.slug,
            )
        self.assert_http_200_ok()

    def test_season_calendar_query_count(self):
        # Middleware redirect check (1) + slug resolution (1) + last match (1)
        # + match query (1)
        with self.assertNumQueries(4):
            self.get(
                "competition:calendar",
                competition=self.competition.slug,
                season=self.season.slug,
            )
        self.assert_http_200_ok()

    def test_club_calendar_query_count(self):
        club = factories.ClubFactory.create()
        self.team_a.club = club
        self.team_a.save()
        # Middleware (3) + season resolution (1) + club resolution (1)
        # + last match (1) + match query (1)
        with self.assertNumQueries(7):
            self.get(
                "competition:calendar",
                competition=self.competition.slug,
                season=self.season.slug,
                club=club.slug,
            )
        self.assert_http_200_ok()

    def test_no_calendar_query_fetches_a_stream_thumbnail(self):
        # The thumbnails are blobs, and a season's would ride along with
        # every match of a feed. The query counts above cannot see that: the
        # column fetched eagerly is no extra query, only a far wider one (#312).
        self.season.live_stream_thumbnail_image = b"season thumbnail"
        self.season.save()
        Match.objects.filter(stage=self.stage).update(
            live_stream_thumbnail_image=b"match thumbnail"
        )
        club = factories.ClubFactory.create()
        self.team_a.club = club
        self.team_a.save()
        feeds = {
            "season": {},
            "division": {"division": self.division.slug},
            "team": {"division": self.division.slug, "team": self.team_a.slug},
            "club": {"club": club.slug},
        }
        for name, kwargs in feeds.items():
            with self.subTest(name), CaptureQueriesContext(connection) as queries:
                self.get(
                    "competition:calendar",
                    competition=self.competition.slug,
                    season=self.season.slug,
                    **kwargs,
                )
                self.assert_http_200_ok()
                self.assertEqual(len(self._parse_events()[1]), 10)
                self.assertEqual(
                    [
                        query["sql"]
                        for query in queries
                        if "live_stream_thumbnail_image" in query["sql"]
                    ],
                    [],
                )

    def _parse_events(self, response=None):
        if response is None:
            response = self.last_response
        cal = Calendar.from_ical(response.content)
        return cal, [c for c in cal.walk() if c.name == "VEVENT"]

    @freeze_time("2025-06-01 10:00:00")
    def test_team_calendar_event_properties(self):
        match_dt = datetime(2025, 7, 5, 14, 30, tzinfo=ZoneInfo("UTC"))
        match = factories.MatchFactory.create(
            stage=self.stage,
            home_team=self.team_a,
            away_team=self.team_b,
            datetime=match_dt,
            date=match_dt.date(),
            time=match_dt.time(),
        )

        self.get(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
            division=self.division.slug,
            team=self.team_a.slug,
        )
        self.assert_http_200_ok()

        cal, events = self._parse_events()

        # VCALENDAR properties
        self.assertEqual(
            str(cal["prodid"]),
            "-//Tournament Control//testserver//",
        )
        self.assertEqual(str(cal["version"]), "2.0")

        # 10 from setUpTestData + 1 created above
        self.assertEqual(len(events), 11)

        # Find the specific match by UID
        event = next(e for e in events if e["uid"] == match.uuid.hex)

        self.assertEqual(
            str(event["summary"]),
            f"{self.team_a.title} vs {self.team_b.title}",
        )
        self.assertNotIn("location", event)
        self.assertEqual(
            [str(c) for c in event["categories"].cats],
            [self.division.title, self.stage.title],
        )
        self.assertEqual(event["dtstart"].dt, match_dt)
        self.assertEqual(event["dtend"].dt, match_dt + timedelta(minutes=45))
        self.assertEqual(
            event["dtstamp"].dt,
            datetime(2025, 6, 1, 10, 0, 0, tzinfo=ZoneInfo("UTC")),
        )

        expected_path = self.reverse(
            "competition:match",
            competition=self.competition.slug,
            season=self.season.slug,
            division=self.division.slug,
            match=match.pk,
        )
        self.assertEqual(
            str(event["url"]),
            f"http://testserver{expected_path}",
        )
        self.assertEqual(
            str(event["description"]),
            f"{self.division.title} ({self.stage.title})\n\n"
            f"http://testserver{expected_path}",
        )

    def _event_for_match_at(self, play_at):
        match = factories.MatchFactory.create(
            stage=self.stage,
            home_team=self.team_a,
            away_team=self.team_b,
            play_at=play_at,
        )
        self.get(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
            division=self.division.slug,
            team=self.team_a.slug,
        )
        self.assert_http_200_ok()
        _, events = self._parse_events()
        return next(e for e in events if e["uid"] == match.uuid.hex)

    def test_match_at_ground_location_names_ground_and_venue(self):
        ground = factories.GroundFactory.create(
            title="Field 3",
            venue__title="Sydney Olympic Park",
            venue__season=self.season,
            latlng="-33.8471,151.0685,15",
        )
        event = self._event_for_match_at(ground)

        self.assertEqual(str(event["location"]), "Field 3, Sydney Olympic Park")
        self.assertEqual(event["geo"].latitude, -33.8471)
        self.assertEqual(event["geo"].longitude, 151.0685)

    def test_match_at_ground_structured_location_for_apple_devices(self):
        ground = factories.GroundFactory.create(
            title="Field 3",
            venue__title="Sydney Olympic Park",
            venue__season=self.season,
            latlng="-33.8471,151.0685,15",
        )
        event = self._event_for_match_at(ground)

        prop = event["x-apple-structured-location"]
        self.assertEqual(str(prop), "geo:-33.8471,151.0685")
        self.assertEqual(prop.params["VALUE"], "URI")
        self.assertEqual(prop.params["X-TITLE"], "Field 3, Sydney Olympic Park")

    def test_match_at_venue_location_names_venue(self):
        venue = factories.VenueFactory.create(
            title="Sydney Olympic Park",
            season=self.season,
            latlng="-33.8471,151.0685,15",
        )
        event = self._event_for_match_at(venue)

        self.assertEqual(str(event["location"]), "Sydney Olympic Park")
        self.assertEqual(event["geo"].latitude, -33.8471)

    def test_ground_without_coordinates_falls_back_to_venue(self):
        ground = factories.GroundFactory.create(
            title="Field 3",
            venue__title="Sydney Olympic Park",
            venue__season=self.season,
            venue__latlng="-33.8471,151.0685,15",
            latlng="",
        )
        event = self._event_for_match_at(ground)

        self.assertEqual(str(event["location"]), "Field 3, Sydney Olympic Park")
        self.assertEqual(event["geo"].latitude, -33.8471)
        self.assertEqual(event["geo"].longitude, 151.0685)

    def test_place_without_coordinates_omits_geo(self):
        ground = factories.GroundFactory.create(
            title="Field 3",
            venue__title="Sydney Olympic Park",
            venue__season=self.season,
            venue__latlng="",
            latlng="",
        )
        event = self._event_for_match_at(ground)

        self.assertEqual(str(event["location"]), "Field 3, Sydney Olympic Park")
        self.assertNotIn("geo", event)
        self.assertNotIn("x-apple-structured-location", event)

    def test_place_with_incomplete_coordinates_omits_geo(self):
        # LocationField stores "latitude,longitude,zoom"; a half-entered value
        # must not take the calendar down.
        venue = factories.VenueFactory.create(
            title="Sydney Olympic Park", season=self.season, latlng="-33.8471"
        )
        event = self._event_for_match_at(venue)

        self.assertEqual(str(event["location"]), "Sydney Olympic Park")
        self.assertNotIn("geo", event)

    def test_match_without_place_omits_location(self):
        event = self._event_for_match_at(None)

        self.assertNotIn("location", event)
        self.assertNotIn("geo", event)

    def test_division_calendar_contains_all_division_matches(self):
        self.get(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
            division=self.division.slug,
        )
        self.assert_http_200_ok()

        cal, events = self._parse_events()
        self.assertEqual(len(events), 10)

        uids = {e["uid"] for e in events}
        expected_uids = set(self.division.matches.values_list("uuid", flat=True))
        self.assertCountEqual(uids, {u.hex for u in expected_uids})

    def test_disabled_calendar_returns_410(self):
        season = factories.SeasonFactory.create(disable_calendar=True)
        division = factories.DivisionFactory.create(season=season)
        team = factories.TeamFactory.create(division=division)
        stage = factories.StageFactory.create(division=division)
        factories.MatchFactory.create_batch(stage=stage, home_team=team, size=3)
        self.get(
            "competition:calendar",
            competition=season.competition.slug,
            season=season.slug,
            division=division.slug,
            team=team.slug,
        )
        self.assert_http_410_gone()

    def test_draft_division_excluded_for_anonymous(self):
        draft_division = factories.DivisionFactory.create(
            season=self.season, draft=True
        )
        draft_stage = factories.StageFactory.create(division=draft_division)
        factories.MatchFactory.create_batch(stage=draft_stage, size=3)
        self.get(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
        )
        self.assert_http_200_ok()

        cal, events = self._parse_events()
        # Only the 10 non-draft matches, not the 3 draft matches
        self.assertEqual(len(events), 10)

    def test_draft_division_included_for_superuser(self):
        superuser = factories.SuperUserFactory.create()
        draft_division = factories.DivisionFactory.create(
            season=self.season, draft=True
        )
        draft_stage = factories.StageFactory.create(division=draft_division)
        factories.MatchFactory.create_batch(stage=draft_stage, size=3)
        with self.login(superuser):
            self.get(
                "competition:calendar",
                competition=self.competition.slug,
                season=self.season.slug,
            )
        self.assert_http_200_ok()

        cal, events = self._parse_events()
        # Superuser sees all matches: 10 regular + 3 draft
        self.assertEqual(len(events), 13)

    def _cache_control(self):
        return {
            directive.strip()
            for directive in self.last_response["Cache-Control"].split(",")
        }

    def _get_division_calendar(self):
        return self.get(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
            division=self.division.slug,
        )

    def _finish_all_matches(self):
        # The factory picks match times at random between 2008 and now, so
        # one could fall inside the grace period; make them all long past.
        Match.objects.filter(stage__division__season=self.season).update(
            datetime=timezone.now() - timedelta(days=30)
        )

    def _schedule_match_at(self, when, **kwargs):
        return factories.MatchFactory.create(
            stage=self.stage,
            home_team=self.team_a,
            away_team=self.team_b,
            datetime=when,
            date=when.date(),
            time=when.time(),
            **kwargs,
        )

    def test_calendar_cacheable_for_anonymous(self):
        self._schedule_match_at(timezone.now() + timedelta(days=1))
        self._get_division_calendar()
        self.assert_http_200_ok()
        self.assertEqual(
            self._cache_control(),
            {"public", "max-age=600", "stale-while-revalidate=600"},
        )

    def test_calendar_with_all_matches_past_is_cacheable_for_a_week(self):
        self._finish_all_matches()
        self._schedule_match_at(timezone.now() - timedelta(days=4))
        self._get_division_calendar()
        self.assert_http_200_ok()
        self.assertEqual(
            self._cache_control(),
            {"public", "max-age=604800", "stale-while-revalidate=604800"},
        )

    def test_calendar_is_live_until_the_grace_period_has_passed(self):
        self.division.matches.update(datetime=timezone.now() - timedelta(days=30))
        self._schedule_match_at(timezone.now() - timedelta(days=2))
        self._get_division_calendar()
        self.assert_http_200_ok()
        self.assertIn("max-age=600", self._cache_control())

    def test_calendar_without_matches_is_live(self):
        division = factories.DivisionFactory.create(season=self.season)
        self.get(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
            division=division.slug,
        )
        self.assert_http_200_ok()
        self.assertIn("max-age=600", self._cache_control())

    def test_archived_calendar_has_a_stable_dtstamp(self):
        last = self._schedule_match_at(timezone.now() - timedelta(days=10))
        self.division.matches.exclude(pk=last.pk).update(
            datetime=timezone.now() - timedelta(days=20)
        )
        last.refresh_from_db()

        first = self._get_division_calendar()
        with freeze_time(timezone.now() + timedelta(hours=5)):
            second = self._get_division_calendar()

        self.assertEqual(first.content, second.content)
        cal, events = self._parse_events(first)
        for event in events:
            self.assertEqual(event["dtstamp"].dt, last.datetime.replace(microsecond=0))

    def test_live_calendar_dtstamp_is_the_time_of_the_request(self):
        self._schedule_match_at(timezone.now() + timedelta(days=1))
        now = timezone.now()
        with freeze_time(now):
            self._get_division_calendar()
        cal, events = self._parse_events()
        for event in events:
            self.assertEqual(event["dtstamp"].dt, now.replace(microsecond=0))

    def test_calendar_private_for_superuser(self):
        superuser = factories.SuperUserFactory.create()
        with self.login(superuser):
            self.get(
                "competition:calendar",
                competition=self.competition.slug,
                season=self.season.slug,
                division=self.division.slug,
            )
        self.assert_http_200_ok()
        self.assertResponseHeaders({"Cache-Control": "private"})

    @override_settings(
        CACHES={
            "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
        },
        CACHE_MIDDLEWARE_SECONDS=0,
        MIDDLEWARE=[
            "django.middleware.cache.UpdateCacheMiddleware",
            *settings.MIDDLEWARE,
            "django.middleware.cache.FetchFromCacheMiddleware",
        ],
    )
    def test_calendar_cached_for_anonymous_not_served_to_superuser(self):
        draft_division = factories.DivisionFactory.create(
            season=self.season, draft=True
        )
        draft_stage = factories.StageFactory.create(division=draft_division)
        factories.MatchFactory.create_batch(stage=draft_stage, size=3)
        url = self.reverse(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
        )

        # The anonymous feed is stored by the cache middleware...
        self.get(url)
        self.assert_http_200_ok()
        self.assertIn("Cookie", self.last_response["Vary"])
        cal, events = self._parse_events()
        self.assertEqual(len(events), 10)

        # ...but must not be what a superuser receives for the same URL.
        superuser = factories.SuperUserFactory.create()
        with self.login(superuser):
            self.get(url)
        self.assert_http_200_ok()
        cal, events = self._parse_events()
        self.assertEqual(len(events), 13)

    def test_archived_calendar_is_rendered_once(self):
        self._finish_all_matches()
        with CaptureQueriesContext(connection) as first_queries:
            first = self._get_division_calendar()
        with CaptureQueriesContext(connection) as second_queries:
            second = self._get_division_calendar()

        # The match query is not needed once the feed has been rendered.
        self.assertEqual(len(second_queries), len(first_queries) - 1)
        self.assert_http_200_ok(second)
        self.assertEqual(first.content, second.content)
        self.assertResponseHeaders(
            {"Cache-Control": first["Cache-Control"], "Content-Type": "text/calendar"},
            second,
        )

    def test_live_calendar_is_never_rendered_from_the_cache(self):
        self._schedule_match_at(timezone.now() + timedelta(days=1))
        with CaptureQueriesContext(connection) as first_queries:
            self._get_division_calendar()
        with CaptureQueriesContext(connection) as second_queries:
            self._get_division_calendar()

        self.assertEqual(len(second_queries), len(first_queries))

    def test_archived_calendar_cache_follows_a_rescheduled_match(self):
        self._finish_all_matches()
        self._get_division_calendar()

        # A match moved into the future makes the feed live again at once.
        self._schedule_match_at(timezone.now() + timedelta(days=1))
        self._get_division_calendar()

        cal, events = self._parse_events()
        self.assertEqual(len(events), 11)
        self.assertIn("max-age=600", self._cache_control())

    def test_archived_calendar_cache_is_not_shared_with_superuser(self):
        draft_division = factories.DivisionFactory.create(
            season=self.season, draft=True
        )
        draft_stage = factories.StageFactory.create(division=draft_division)
        factories.MatchFactory.create_batch(stage=draft_stage, size=3)
        self._finish_all_matches()

        def get_season_calendar():
            return self.get(
                "competition:calendar",
                competition=self.competition.slug,
                season=self.season.slug,
            )

        get_season_calendar()
        cal, events = self._parse_events()
        self.assertEqual(len(events), 10)

        superuser = factories.SuperUserFactory.create()
        with self.login(superuser):
            get_season_calendar()
        self.assert_http_200_ok()
        cal, events = self._parse_events()
        self.assertEqual(len(events), 13)
        self.assertEqual(self.last_response["Cache-Control"], "private")

        # Nor does the superuser's feed replace the one stored for others.
        get_season_calendar()
        cal, events = self._parse_events()
        self.assertEqual(len(events), 10)

    def test_calendar_excludes_unscheduled_matches(self):
        unscheduled = factories.MatchFactory.create(
            stage=self.stage,
            home_team=self.team_a,
            away_team=self.team_b,
            datetime=None,
            date=None,
            time=None,
        )
        self.get(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
            division=self.division.slug,
            team=self.team_a.slug,
        )
        self.assert_http_200_ok()

        cal, events = self._parse_events()
        # Only the 10 scheduled matches, not the unscheduled one
        self.assertEqual(len(events), 10)
        uids = {e["uid"] for e in events}
        self.assertNotIn(unscheduled.uuid.hex, uids)

    def test_nonexistent_team_returns_404(self):
        self.get(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
            division=self.division.slug,
            team="nonexistent-team",
        )
        self.assert_http_404_not_found()

    def test_season_calendar_contains_all_season_matches(self):
        self.get(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
        )
        self.assert_http_200_ok()

        cal, events = self._parse_events()
        self.assertEqual(len(events), 10)

        uids = {e["uid"] for e in events}
        expected_uids = set(self.season.matches.values_list("uuid", flat=True))
        self.assertCountEqual(uids, {u.hex for u in expected_uids})

    def test_calendar_with_bye_match(self):
        """
        Bye matches with a datetime should appear in the calendar, the bye
        named in plain text.
        """
        match = factories.MatchFactory.create(
            stage=self.stage,
            home_team=self.team_a,
            away_team=None,
            is_bye=True,
        )
        self.get_check_200(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
        )

        cal, events = self._parse_events()
        event = next(e for e in events if e["uid"] == match.uuid.hex)
        self.assertEqual(str(event["summary"]), f"{self.team_a.title} vs Bye")

    def test_calendar_with_undecided_team(self):
        """Matches with undecided teams should appear in the calendar."""
        undecided = factories.UndecidedTeamFactory.create(
            stage=self.stage,
            label="Winner Pool A",
        )
        match = factories.MatchFactory.create(
            stage=self.stage,
            home_team=self.team_a,
            away_team=None,
            away_team_undecided=undecided,
        )
        self.get(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
        )
        self.assert_http_200_ok()

        cal, events = self._parse_events()
        event = next(e for e in events if e["uid"] == match.uuid.hex)
        summary = str(event["summary"])
        self.assertIn(self.team_a.title, summary)
        self.assertIn("Winner Pool A", summary)

    def test_calendar_with_both_teams_undecided(self):
        """Matches where both teams are undecided should appear."""
        home_undecided = factories.UndecidedTeamFactory.create(
            stage=self.stage,
            label="1st Pool A",
        )
        away_undecided = factories.UndecidedTeamFactory.create(
            stage=self.stage,
            label="2nd Pool B",
        )
        match = factories.MatchFactory.create(
            stage=self.stage,
            home_team=None,
            away_team=None,
            home_team_undecided=home_undecided,
            away_team_undecided=away_undecided,
        )
        self.get(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
        )
        self.assert_http_200_ok()

        cal, events = self._parse_events()
        event = next(e for e in events if e["uid"] == match.uuid.hex)
        summary = str(event["summary"])
        self.assertIn("1st Pool A", summary)
        self.assertIn("2nd Pool B", summary)

    def test_calendar_with_no_teams(self):
        """Matches with no teams assigned should not crash."""
        match = factories.MatchFactory.create(
            stage=self.stage,
            home_team=None,
            away_team=None,
        )
        self.get(
            "competition:calendar",
            competition=self.competition.slug,
            season=self.season.slug,
        )
        self.assert_http_200_ok()

        cal, events = self._parse_events()
        event = next(e for e in events if e["uid"] == match.uuid.hex)
        self.assertEqual(str(event["summary"]), "TBD")


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class DivisionViewQueryTests(WarmCachesMixin, TestCase):
    """
    The division view follows ``parent.ladders`` and
    ``parent.matches_by_date``, both of which used to issue at least
    one extra query per stage. Pin the view's query count so the
    Sentry N+1 explosion (600+ model instantiations on a single
    request) cannot silently regress: the same ``test_query_count``
    upper bound is used for a small and a large division, so any
    per-stage scaling trips the large case.
    """

    @classmethod
    def _build_scored_division(cls, spec):
        """
        Build a division from a ``DivisionStructure`` spec and score
        every match so the ladder signals populate ``LadderEntry`` and
        ``LadderSummary`` rows — matching the shape of production data
        the division view has to render.
        """
        division = build(cls.season, spec)
        # DivisionStructure does not carry a points formula, so set one
        # here to match what ``DivisionFactory`` would normally give us
        # and let the ladder signals produce ladder rows.
        division.points_formula = "3*win + 2*draw + 1*loss"
        division.save()
        # ``build`` uses a no-date generator, so matches come back with
        # ``datetime=None``. Scheduling them here both gives the scoring
        # signals realistic data and avoids ``Match.get_datetime``
        # issuing a per-match sibling lookup during template render.
        match_dt = datetime(2025, 8, 22, 9, 0, tzinfo=ZoneInfo("UTC"))
        for i, match in enumerate(division.matches.all()):
            match.date = match_dt.date()
            match.time = match_dt.time()
            match.datetime = match_dt
            match.home_team_score = 10 + (i % 4)
            match.away_team_score = 5 + (i % 3)
            match.save()
        return division

    @classmethod
    def setUpTestData(cls):
        cls.season = factories.SeasonFactory.create()
        cls.competition = cls.season.competition

        # Small: one stage, four teams, six round-robin matches.
        cls.small_division = cls._build_scored_division(
            schemas.DivisionStructure(
                title="Small Division",
                teams=["Alpha", "Beta", "Gamma", "Delta"],
                draw_formats={"rr4": round_robin_format(4)},
                stages=[
                    schemas.StageFixture(title="Round Robin", draw_format_ref="rr4"),
                ],
            )
        )

        # Large: three stages, eight teams, 28 round-robin matches per
        # stage. Enough to make any per-stage N+1 visible against the
        # same query-count bound used by the small case.
        cls.large_division = cls._build_scored_division(
            schemas.DivisionStructure(
                title="Large Division",
                teams=[f"Team {i}" for i in range(1, 9)],
                draw_formats={"rr8": round_robin_format(8)},
                stages=[
                    schemas.StageFixture(title=f"Stage {i}", draw_format_ref="rr8")
                    for i in range(1, 4)
                ],
            )
        )

    # The division page costs the same however many teams and stages it has.
    DIVISION_QUERIES = 9

    def get_division(self, division):
        self.warm_caches()
        with self.assertNumQueries(self.DIVISION_QUERIES):
            self.get_check_200(
                "competition:division",
                self.competition.slug,
                self.season.slug,
                division.slug,
            )

    def test_small_division_query_count(self):
        self.get_division(self.small_division)

    def test_large_division_query_count(self):
        self.get_division(self.large_division)


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class DivisionUndatedMatchQueryTests(WarmCachesMixin, TestCase):
    """
    A match with no time of its own is listed under the day of its round: the
    latest kick-off of the scheduled matches in that round. Working that out
    used to cost a query for every such match, so a division whose draw was
    only partly scheduled got slower the more matches it had. The same query
    budget now holds however many undated matches the division has.
    """

    KICKOFF = datetime(2025, 8, 22, 9, 0, tzinfo=ZoneInfo("UTC"))

    @classmethod
    def _division(cls, title, team_count, stage_count):
        """
        Build a division whose rounds each have one scheduled match, a day
        apart, and leave every other match without a time.
        """
        division = build(
            cls.season,
            schemas.DivisionStructure(
                title=title,
                teams=[f"{title} {i}" for i in range(1, team_count + 1)],
                draw_formats={"rr": round_robin_format(team_count)},
                stages=[
                    schemas.StageFixture(title=f"Stage {i}", draw_format_ref="rr")
                    for i in range(1, stage_count + 1)
                ],
            ),
        )
        for stage in division.stages.all():
            scheduled = set()
            for match in stage.matches.order_by("round", "pk"):
                if match.round in scheduled:
                    continue
                scheduled.add(match.round)
                kickoff = cls.KICKOFF + timedelta(days=match.round)
                match.play_at = cls.ground
                match.date = kickoff.date()
                match.time = kickoff.time()
                match.datetime = kickoff
                match.save()
        return division

    @classmethod
    def setUpTestData(cls):
        cls.season = factories.SeasonFactory.create()
        cls.competition = cls.season.competition
        cls.ground = factories.GroundFactory.create(venue__season=cls.season)
        # Four teams in one stage: three rounds, three undated matches.
        cls.small_division = cls._division("Small", team_count=4, stage_count=1)
        # Eight teams in three stages: 21 rounds, 63 undated matches.
        cls.large_division = cls._division("Large", team_count=8, stage_count=3)

    def test_undated_matches(self):
        self.assertEqual(
            [
                self.small_division.matches.filter(datetime__isnull=True).count(),
                self.large_division.matches.filter(datetime__isnull=True).count(),
            ],
            [3, 63],
        )

    def test_undated_match_listed_on_day_of_its_round(self):
        (dates,) = self.small_division.matches_by_date().values()
        self.assertEqual(
            {day: [match.round for match in matches] for day, matches in dates.items()},
            {
                date(2025, 8, 23): [1, 1],
                date(2025, 8, 24): [2, 2],
                date(2025, 8, 25): [3, 3],
            },
        )

    # The division page costs the same however many undated matches it has.
    DIVISION_QUERIES = 10

    def get_division(self, division):
        self.warm_caches()
        with self.assertNumQueries(self.DIVISION_QUERIES):
            self.get_check_200(
                "competition:division",
                self.competition.slug,
                self.season.slug,
                division.slug,
            )

    def test_small_division_query_count(self):
        self.get_division(self.small_division)

    def test_large_division_query_count(self):
        self.get_division(self.large_division)


class MatchRoundDatetimeTests(TestCase):
    """
    A match with no time of its own takes the latest kick-off of the
    scheduled matches in its round, looking only at its pool when it is in
    one, and the same whether it is looked up alone or with the rest of a
    listing.
    """

    @classmethod
    def setUpTestData(cls):
        cls.stage = factories.StageFactory.create()
        cls.pool_a = factories.StageGroupFactory.create(stage=cls.stage, title="A")
        cls.pool_b = factories.StageGroupFactory.create(stage=cls.stage, title="B")
        ground = factories.GroundFactory.create(venue__season=cls.stage.division.season)
        early = datetime(2025, 8, 22, 9, 0, tzinfo=ZoneInfo("UTC"))
        late = datetime(2025, 8, 22, 15, 0, tzinfo=ZoneInfo("UTC"))
        for pool, kickoff in ((cls.pool_a, early), (cls.pool_b, late)):
            factories.MatchFactory.create(
                stage=cls.stage,
                stage_group=pool,
                round=1,
                play_at=ground,
                datetime=kickoff,
            )
        # Scheduled, but at no ground: not a time the round can borrow.
        factories.MatchFactory.create(
            stage=cls.stage,
            round=1,
            datetime=datetime(2025, 8, 22, 18, 0, tzinfo=ZoneInfo("UTC")),
        )

        def undated(**kwargs):
            return factories.MatchFactory.create(
                stage=cls.stage, datetime=None, date=None, time=None, **kwargs
            )

        cls.in_pool_a = undated(stage_group=cls.pool_a, round=1)
        cls.in_pool_b = undated(stage_group=cls.pool_b, round=1)
        cls.in_no_pool = undated(round=1)
        cls.in_empty_round = undated(round=2)

    def undated_matches(self):
        return [
            Match.objects.get(pk=match.pk)
            for match in (
                self.in_pool_a,
                self.in_pool_b,
                self.in_no_pool,
                self.in_empty_round,
            )
        ]

    EXPECTED = [
        datetime(2025, 8, 22, 9, 0, tzinfo=ZoneInfo("UTC")),
        datetime(2025, 8, 22, 15, 0, tzinfo=ZoneInfo("UTC")),
        datetime(2025, 8, 22, 15, 0, tzinfo=ZoneInfo("UTC")),
        None,
    ]

    def test_looked_up_alone(self):
        self.assertEqual(
            [match.get_datetime() for match in self.undated_matches()],
            self.EXPECTED,
        )

    def test_looked_up_together(self):
        matches = self.undated_matches()
        with self.assertNumQueries(1):
            Match.prime_round_datetimes(matches)
            self.assertEqual([match.get_datetime() for match in matches], self.EXPECTED)


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class DivisionFinalsQueryTests(WarmCachesMixin, TestCase):
    """
    Until a pool stage is over, its finals show placeholders such as
    "1st Pool A" in place of teams. Working one out used to look up the
    stage before, its pools and the stages after it, for every team of every
    final, which made the busiest public page of an event the slowest. The
    same query budget holds however many finals the division has.
    """

    @classmethod
    def _division(cls, title, finals):
        division = factories.DivisionFactory.create(season=cls.season, title=title)
        teams = factories.TeamFactory.create_batch(8, division=division)
        pools_stage = factories.StageFactory.create(
            division=division, title="Pools", order=1
        )
        kickoff = datetime(2026, 10, 6, 9, 0, tzinfo=ZoneInfo("UTC"))
        for number, members in enumerate((teams[:4], teams[4:]), start=1):
            pool = factories.StageGroupFactory.create(
                stage=pools_stage, title=f"Pool {number}"
            )
            for home, away in ((0, 1), (2, 3), (0, 2), (1, 3)):
                factories.MatchFactory.create(
                    stage=pools_stage,
                    stage_group=pool,
                    home_team=members[home],
                    away_team=members[away],
                    datetime=kickoff,
                    date=kickoff.date(),
                    time=kickoff.time(),
                )
        finals_stage = factories.StageFactory.create(
            division=division, title="Finals", order=2
        )
        finals_day = kickoff + timedelta(days=1)
        played = [
            factories.MatchFactory.create(
                stage=finals_stage,
                home_team=None,
                away_team=None,
                home_team_eval=f"G1P{number % 4 + 1}",
                away_team_eval=f"G2P{number % 4 + 1}",
                datetime=finals_day,
                date=finals_day.date(),
                time=kickoff.time(),
                label=f"Final {number + 1}",
            )
            for number in range(finals)
        ]
        # The winners of each pair of finals meet in a later round.
        later = finals_day + timedelta(hours=2)
        for number, (home, away) in enumerate(zip(played[::2], played[1::2]), 1):
            factories.MatchFactory.create(
                stage=finals_stage,
                home_team=None,
                away_team=None,
                home_team_eval="W",
                home_team_eval_related=home,
                away_team_eval="W",
                away_team_eval_related=away,
                datetime=later,
                date=later.date(),
                time=later.time(),
                label=f"Decider {number}",
            )
        # Playoffs between undecided teams: one named by a formula, one by
        # a label alone.
        for number in range(finals):
            factories.MatchFactory.create(
                stage=finals_stage,
                home_team=None,
                away_team=None,
                home_team_undecided=factories.UndecidedTeamFactory.create(
                    stage=finals_stage, formula=f"G1P{number % 4 + 1}", label=""
                ),
                away_team_undecided=factories.UndecidedTeamFactory.create(
                    stage=finals_stage, formula="", label="Host nation"
                ),
                datetime=later,
                date=later.date(),
                time=later.time(),
                label=f"Playoff {number + 1}",
            )
        return division

    @classmethod
    def setUpTestData(cls):
        cls.season = factories.SeasonFactory.create()
        cls.competition = cls.season.competition
        cls.few_finals = cls._division("Few Finals", finals=2)
        cls.many_finals = cls._division("Many Finals", finals=8)

    def test_placeholder_titles(self):
        final = self.few_finals.matches.get(label="Final 1")
        self.assertEqual(final.get_home_team(), {"title": "1st Pool 1"})
        self.assertEqual(final.get_away_team(), {"title": "1st Pool 2"})
        decider = self.few_finals.matches.get(label="Decider 1")
        self.assertEqual(decider.get_home_team(), {"title": "Winner Final 1"})
        self.assertEqual(decider.get_away_team(), {"title": "Winner Final 2"})
        playoff = self.few_finals.matches.get(label="Playoff 1")
        self.assertEqual(playoff.get_home_team(), {"title": "1st Pool 1"})
        self.assertEqual(playoff.get_away_team(), {"title": "Host nation"})

    # The division page costs the same however many finals it has.
    DIVISION_QUERIES = 13

    def get_division(self, division):
        self.warm_caches()
        with self.assertNumQueries(self.DIVISION_QUERIES):
            self.get_check_200(
                "competition:division",
                self.competition.slug,
                self.season.slug,
                division.slug,
            )

    def test_few_finals_query_count(self):
        self.get_division(self.few_finals)

    def test_many_finals_query_count(self):
        self.get_division(self.many_finals)


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class FirstStageReferenceTests(WarmCachesMixin, TestCase):
    """
    A position with no stage in it (P1, G1P2) is a place on the ladder of the
    stage before. The first stage of a division has no stage before it, so
    such a reference names nothing: the public pages show it as written, as
    they show a reference they cannot read, within the same query budget
    however many of them the division has.
    """

    @classmethod
    def _division(cls, title, finals):
        division = factories.DivisionFactory.create(season=cls.season, title=title)
        stage = factories.StageFactory.create(
            division=division, title="Finals", order=1
        )
        kickoff = datetime(2026, 10, 6, 9, 0, tzinfo=ZoneInfo("UTC"))
        for number in range(1, finals + 1):
            factories.MatchFactory.create(
                stage=stage,
                home_team=None,
                away_team=None,
                home_team_eval=f"P{number * 2 - 1}",
                away_team_eval=f"P{number * 2}",
                datetime=kickoff,
                date=kickoff.date(),
                time=kickoff.time(),
                label=f"Final {number}",
            )
            factories.MatchFactory.create(
                stage=stage,
                home_team=None,
                away_team=None,
                home_team_undecided=factories.UndecidedTeamFactory.create(
                    stage=stage, formula=f"G{number}P1", label=""
                ),
                away_team_undecided=factories.UndecidedTeamFactory.create(
                    stage=stage, formula=f"G{number}P2", label=""
                ),
                datetime=kickoff,
                date=kickoff.date(),
                time=kickoff.time(),
                label=f"Playoff {number}",
            )
        return division

    @classmethod
    def setUpTestData(cls):
        cls.season = factories.SeasonFactory.create()
        cls.competition = cls.season.competition
        cls.few_finals = cls._division("Few Finals", finals=1)
        cls.many_finals = cls._division("Many Finals", finals=8)

    def test_division_page_shows_references_as_written(self):
        self.get(
            "competition:division",
            self.competition.slug,
            self.season.slug,
            self.few_finals.slug,
        )
        self.assert_http_200_ok()
        self.assertResponseContains('<td class="team right">P1</td>')
        self.assertResponseContains('<td class="team">P2</td>')
        self.assertResponseContains('<td class="team right">G1P1</td>')
        self.assertResponseContains('<td class="team">G1P2</td>')

    def test_team_page_shows_the_opponent_as_written(self):
        team = factories.TeamFactory.create(division=self.few_finals)
        factories.MatchFactory.create(
            stage=self.few_finals.stages.get(),
            home_team=team,
            away_team=None,
            away_team_eval="P3",
        )
        self.get(
            "competition:team",
            self.competition.slug,
            self.season.slug,
            self.few_finals.slug,
            team.slug,
        )
        self.assert_http_200_ok()
        self.assertResponseContains('<td class="team">P3</td>')

    # The division page costs the same however many finals it has.
    DIVISION_QUERIES = 10

    def get_division(self, division):
        self.warm_caches()
        with self.assertNumQueries(self.DIVISION_QUERIES):
            self.get_check_200(
                "competition:division",
                self.competition.slug,
                self.season.slug,
                division.slug,
            )

    def test_few_finals_query_count(self):
        self.get_division(self.few_finals)

    def test_many_finals_query_count(self):
        self.get_division(self.many_finals)

    def test_second_stage_shows_positions(self):
        """
        In a later stage the same references name places on the ladder of
        the stage before, as they always have.
        """
        division = factories.DivisionFactory.create(season=self.season)
        pools = factories.StageFactory.create(division=division, title="Pools", order=1)
        factories.StageGroupFactory.create(stage=pools, title="Pool 1")
        finals = factories.StageFactory.create(
            division=division, title="Finals", order=2
        )
        final = factories.MatchFactory.create(
            stage=finals,
            home_team=None,
            away_team=None,
            home_team_eval="P1",
            away_team_eval="G1P2",
        )
        self.assertEqual(str(final), "1st vs 2nd Pool 1")

        self.get(
            "competition:division",
            self.competition.slug,
            self.season.slug,
            division.slug,
        )
        self.assert_http_200_ok()
        self.assertResponseContains('<td class="team right">1st</td>')
        self.assertResponseContains('<td class="team">2nd Pool 1</td>')


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class ExplicitStageReferenceTests(TestCase):
    """
    A position may name its stage: ``S1G1P1`` is first place in pool 1 of the
    division's first stage. The division page names it against that stage,
    not the stage before the match's own, within the same query budget
    however many of them the division has.
    """

    @classmethod
    def _division(cls, title, finals):
        division = factories.DivisionFactory.create(season=cls.season, title=title)
        pools = factories.StageFactory.create(division=division, title="Pools", order=1)
        for number in (1, 2):
            factories.StageGroupFactory.create(stage=pools, title=f"Pool {number}")
        quarters = factories.StageFactory.create(
            division=division, title="Quarters", order=2, follows=pools
        )
        # Quarters feeds two stages, so a place on its ladder names it.
        semis = factories.StageFactory.create(
            division=division, title="Semis", order=3, follows=quarters
        )
        factories.StageFactory.create(
            division=division, title="Plate", order=4, follows=quarters
        )
        kickoff = datetime(2026, 10, 6, 9, 0, tzinfo=ZoneInfo("UTC"))
        for number in range(1, finals + 1):
            factories.MatchFactory.create(
                stage=semis,
                home_team=None,
                away_team=None,
                home_team_eval=f"S1G1P{number}",
                away_team_eval=f"S1G2P{number}",
                datetime=kickoff,
                date=kickoff.date(),
                time=kickoff.time(),
                label=f"Semi {number}",
            )
            factories.MatchFactory.create(
                stage=semis,
                home_team=None,
                away_team=None,
                home_team_undecided=factories.UndecidedTeamFactory.create(
                    stage=semis, formula=f"S1P{number * 2 - 1}", label=""
                ),
                away_team_undecided=factories.UndecidedTeamFactory.create(
                    stage=semis, formula=f"S1P{number * 2}", label=""
                ),
                datetime=kickoff,
                date=kickoff.date(),
                time=kickoff.time(),
                label=f"Playoff {number}",
            )
        return division

    @classmethod
    def setUpTestData(cls):
        cls.season = factories.SeasonFactory.create()
        cls.competition = cls.season.competition
        cls.few_finals = cls._division("Few Finals", finals=1)
        cls.many_finals = cls._division("Many Finals", finals=8)

    def test_division_page_names_the_stage_in_the_formula(self):
        self.get(
            "competition:division",
            self.competition.slug,
            self.season.slug,
            self.few_finals.slug,
        )
        self.assert_http_200_ok()
        self.assertResponseContains('<td class="team right">1st Pool 1</td>')
        self.assertResponseContains('<td class="team">1st Pool 2</td>')
        self.assertResponseContains('<td class="team right">1st</td>')
        self.assertResponseContains('<td class="team">2nd</td>')

    def test_few_finals_query_count(self):
        with self.assertNumQueries(13):
            self.get(
                "competition:division",
                self.competition.slug,
                self.season.slug,
                self.few_finals.slug,
            )
        self.assert_http_200_ok()

    def test_many_finals_query_count(self):
        with self.assertNumQueries(13):
            self.get(
                "competition:division",
                self.competition.slug,
                self.season.slug,
                self.many_finals.slug,
            )
        self.assert_http_200_ok()


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class CarriedPoolLadderTests(TestCase):
    """
    The ladder of a pool that carries over points names the stage they come
    from. The first stage of a division has no stage before it and carries
    nothing, so its ladder has no such caption.
    """

    @staticmethod
    def caption(previous):
        return (
            f"<caption>Matches played in <strong>{previous}</strong> between "
            "teams in this pool contribute to this ladder.</caption>"
        )

    def get_division(self, stage):
        division = stage.division
        pool = factories.StageGroupFactory.create(
            stage=stage, title="Pool 1", carry_ladder=True
        )
        home, away = factories.TeamFactory.create_batch(
            2, division=division, stage_group=pool
        )
        factories.MatchFactory.create(
            stage=stage,
            stage_group=pool,
            home_team=home,
            away_team=away,
            home_team_score=5,
            away_team_score=2,
        )
        self.get(
            "competition:division",
            division.season.competition.slug,
            division.season.slug,
            division.slug,
        )
        self.assert_http_200_ok()
        pool_url = self.reverse(
            "competition:pool",
            division.season.competition.slug,
            division.season.slug,
            division.slug,
            stage.slug,
            pool.slug,
        )
        self.assertResponseContains(
            f'<th class="team"><a href="{pool_url}">Pool 1</a></th>'
        )

    def test_caption_names_the_stage_before(self):
        division = factories.DivisionFactory.create()
        factories.StageFactory.create(division=division, title="Round Robin", order=1)
        self.get_division(
            factories.StageFactory.create(division=division, title="Finals", order=2)
        )
        self.assertResponseContains(self.caption("Round Robin"))

    def test_first_stage_has_no_caption(self):
        self.get_division(factories.StageFactory.create(title="Finals", order=1))
        self.assertResponseNotContains(self.caption(""))


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class SeasonThumbnailTests(TestCase):
    """
    A live-streamed season keeps the image it uploads to YouTube as its
    video thumbnail in the database. Every public page used to read it, for
    the season being viewed and for every season of every competition in
    the navigation, which slowed the whole site down. Only the thumbnail
    views need it.
    """

    THUMBNAIL = '"competition_season"."live_stream_thumbnail_image"'

    @classmethod
    def setUpTestData(cls):
        cls.season = factories.SeasonFactory.create(
            live_stream_thumbnail_image=b"\x89PNG" + b"\x00" * 1024
        )
        factories.SeasonFactory.create(
            competition=cls.season.competition,
            live_stream_thumbnail_image=b"\x89PNG" + b"\x00" * 1024,
        )
        cls.competition = cls.season.competition
        cls.division = factories.DivisionFactory.create(season=cls.season)
        cls.stage = factories.StageFactory.create(division=cls.division)
        cls.pool = factories.StageGroupFactory.create(stage=cls.stage)
        cls.team = factories.TeamFactory.create(division=cls.division)
        cls.match = factories.MatchFactory.create(stage=cls.stage, home_team=cls.team)

    def assertThumbnailNotRead(self, *args):
        with CaptureQueriesContext(connection) as queries:
            self.assertGoodView(*args)
        self.assertEqual([q["sql"] for q in queries if self.THUMBNAIL in q["sql"]], [])

    def test_navigation(self):
        with CaptureQueriesContext(connection) as queries:
            seasons = [
                (season.short_title or season.title, season.slug)
                for competition in competition_site.competitions
                for season in competition.seasons.all()
            ]
        self.assertEqual(len(seasons), 2)
        # competitions, then their seasons
        self.assertEqual(len(queries), 2)
        self.assertEqual([q["sql"] for q in queries if self.THUMBNAIL in q["sql"]], [])

    def test_navigation_carries_what_a_menu_needs(self):
        """
        A list of seasons links to each one, hides those that are disabled,
        shows when they run, and puts them in order, so none of that costs a
        query for every season. Everything else stays out.
        """
        navigation = {
            "competition_id",
            "title",
            "short_title",
            "slug",
            "enabled",
            "start_date",
            "order",
            "complete",
        }
        competition = competition_site.competitions.get(pk=self.competition.pk)
        seasons = list(competition.seasons.all())
        self.assertEqual(len(seasons), 2)
        with self.assertNumQueries(0):
            for season in seasons:
                for name in navigation:
                    getattr(season, name)
        for season in seasons:
            deferred = season.get_deferred_fields()
            self.assertEqual(deferred & navigation, set())
            self.assertIn("live_stream_thumbnail_image", deferred)
            self.assertIn("copy", deferred)

    def test_navigation_thumbnail_on_demand(self):
        competition = competition_site.competitions.get(pk=self.competition.pk)
        season = competition.seasons.get(pk=self.season.pk)
        self.assertEqual(
            bytes(season.live_stream_thumbnail_image), b"\x89PNG" + b"\x00" * 1024
        )

    def test_index(self):
        self.assertThumbnailNotRead("competition:index")

    def test_competition(self):
        self.assertThumbnailNotRead("competition:competition", self.competition.slug)

    def test_season(self):
        self.assertThumbnailNotRead(
            "competition:season", self.competition.slug, self.season.slug
        )

    def test_division(self):
        self.assertThumbnailNotRead(
            "competition:division",
            self.competition.slug,
            self.season.slug,
            self.division.slug,
        )

    def test_stage(self):
        self.assertThumbnailNotRead(
            "competition:stage",
            self.competition.slug,
            self.season.slug,
            self.division.slug,
            self.stage.slug,
        )

    def test_pool(self):
        self.assertThumbnailNotRead(
            "competition:pool",
            self.competition.slug,
            self.season.slug,
            self.division.slug,
            self.stage.slug,
            self.pool.slug,
        )

    def test_team(self):
        self.assertThumbnailNotRead(
            "competition:team",
            self.competition.slug,
            self.season.slug,
            self.division.slug,
            self.team.slug,
        )

    def test_match(self):
        self.assertThumbnailNotRead(
            "competition:match",
            self.competition.slug,
            self.season.slug,
            self.division.slug,
            self.match.pk,
        )


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class ThumbnailViewTests(TestCase):
    """
    The public site serves the live-stream thumbnail of a season and of a
    match, in full and resized. The match has its own image, so the match
    view shows that it found the match and not only its season.
    """

    @staticmethod
    def png(size, colour):
        image = io.BytesIO()
        Image.new("RGB", size, colour).save(image, format="PNG")
        return image.getvalue()

    @classmethod
    def setUpTestData(cls):
        cls.season_image = cls.png((64, 36), "red")
        cls.match_image = cls.png((48, 48), "blue")
        cls.match = factories.MatchFactory.create(
            live_stream_thumbnail_image=cls.match_image,
            stage__division__season__live_stream_thumbnail_image=cls.season_image,
        )
        cls.division = cls.match.stage.division
        cls.season = cls.division.season
        cls.competition = cls.season.competition

    def assertImageSize(self, size):
        self.assertEqual(Image.open(io.BytesIO(self.last_response.content)).size, size)

    def test_season_thumbnail(self):
        self.get_check_200(
            "competition:season-thumbnail",
            competition=self.competition.slug,
            season=self.season.slug,
        )
        self.assertResponseHeaders({"Content-Type": "image/png"})
        self.assertEqual(self.last_response.content, self.season_image)

    def test_season_thumbnail_resized(self):
        self.get_check_200(
            "competition:season-thumbnail",
            competition=self.competition.slug,
            season=self.season.slug,
            width=32,
            height=32,
        )
        self.assertResponseHeaders({"Content-Type": "image/jpeg"})
        self.assertImageSize((32, 18))

    def test_match_thumbnail(self):
        self.get_check_200(
            "competition:match-thumbnail",
            competition=self.competition.slug,
            season=self.season.slug,
            division=self.division.slug,
            match=self.match.pk,
        )
        self.assertResponseHeaders({"Content-Type": "image/png"})
        self.assertEqual(self.last_response.content, self.match_image)

    def test_match_thumbnail_resized(self):
        self.get_check_200(
            "competition:match-thumbnail",
            competition=self.competition.slug,
            season=self.season.slug,
            division=self.division.slug,
            match=self.match.pk,
            width=24,
            height=24,
        )
        self.assertResponseHeaders({"Content-Type": "image/jpeg"})
        self.assertImageSize((24, 24))

    def test_season_without_a_thumbnail(self):
        season = factories.SeasonFactory.create()
        self.get(
            "competition:season-thumbnail",
            competition=season.competition.slug,
            season=season.slug,
        )
        self.assert_http_404_not_found()

    def test_match_without_a_thumbnail_has_its_season_thumbnail(self):
        match = factories.MatchFactory.create(stage=self.match.stage)
        self.get_check_200(
            "competition:match-thumbnail",
            competition=self.competition.slug,
            season=self.season.slug,
            division=self.division.slug,
            match=match.pk,
        )
        self.assertResponseHeaders({"Content-Type": "image/png"})
        self.assertEqual(self.last_response.content, self.season_image)

    def test_match_and_season_without_a_thumbnail(self):
        match = factories.MatchFactory.create()
        division = match.stage.division
        self.get(
            "competition:match-thumbnail",
            competition=division.season.competition.slug,
            season=division.season.slug,
            division=division.slug,
            match=match.pk,
        )
        self.assert_http_404_not_found()


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
@freeze_time("2026-10-08 03:00:00")
class ClubPageTests(WarmCachesMixin, TestCase):
    """
    A club's page lists its teams, each with its next match or, once it has
    played them all, its last one. Looking those up cost four queries per
    team, so the page slowed down with every team a nation entered. The same
    query budget now holds however many teams the club has.
    """

    @classmethod
    def _club(cls, title, teams):
        club = factories.ClubFactory.create(title=title)
        cls.competition.clubs.add(club)
        for number in range(teams):
            division = factories.DivisionFactory.create(season=cls.season)
            stage = factories.StageFactory.create(division=division)
            team = factories.TeamFactory.create(club=club, division=division)
            opponent = factories.TeamFactory.create(
                club=cls.opposition, division=division
            )
            days = (-2, -1, 1) if number else (-2, -1)  # the first has no more
            for day in days:
                when = datetime(2026, 10, 8, 9, 0, tzinfo=ZoneInfo("UTC"))
                when += timedelta(days=day)
                factories.MatchFactory.create(
                    stage=stage,
                    home_team=team,
                    away_team=opponent,
                    datetime=when,
                    date=when.date(),
                    time=when.time(),
                )
        return club

    @classmethod
    def setUpTestData(cls):
        cls.season = factories.SeasonFactory.create(timezone="UTC")
        cls.competition = cls.season.competition
        cls.opposition = factories.ClubFactory.create(title="Opposition")
        cls.competition.clubs.add(cls.opposition)
        cls.few = cls._club("Few", teams=2)
        cls.many = cls._club("Many", teams=6)

    def setUp(self):
        super().setUp()
        cache.clear()

    def assertNextOrLastMatch(self, teams):
        for team in teams:
            matches = team.matches.order_by("date", "time")
            if team.future().exists():
                expected = matches.filter(date=date(2026, 10, 9)).get()
            else:
                expected = matches.filter(date=date(2026, 10, 7)).get()
            self.assertEqual(team.next_match() or team.last_match(), expected)

    def test_next_or_last_match(self):
        self.assertGoodView(
            "competition:club",
            competition=self.competition.slug,
            season=self.season.slug,
            club=self.many.slug,
        )
        self.assertNextOrLastMatch(self.last_response.context["teams"])

    def test_prefetch_matches_the_lookup_per_team(self):
        teams = list(self.many.teams.all())
        prefetched = Team.prefetch_next_and_last_match(self.many.teams.all())
        self.assertEqual(
            [(t.next_match(), t.last_match()) for t in prefetched],
            [(t.next_match(), t.last_match()) for t in teams],
        )

    # The club page costs the same however many teams the club has.
    CLUB_PAGE_QUERIES = 9

    def test_few_teams_query_count(self):
        self.warm_caches()
        with self.assertNumQueries(self.CLUB_PAGE_QUERIES):
            self.get_check_200(
                "competition:club",
                competition=self.competition.slug,
                season=self.season.slug,
                club=self.few.slug,
            )

    def test_many_teams_query_count(self):
        self.warm_caches()
        with self.assertNumQueries(self.CLUB_PAGE_QUERIES):
            self.get_check_200(
                "competition:club",
                competition=self.competition.slug,
                season=self.season.slug,
                club=self.many.slug,
            )


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class NextAndLastMatchTimeZoneTests(TestCase):
    """
    A team's next and last match are judged by kick-off instant, not by the
    venue's local date and time against the clock in UTC.

    On the finals day of an event in Japan (UTC+9), Australia played a semi
    final at 11:40 and the gold medal match at 16:20. At 19:05 in Japan,
    10:05 UTC, both still counted as to come, because 11:40 and 16:20 are
    later than 10:05, and the club page showed the semi final as the next
    match instead of the gold medal match as the last.
    """

    tokyo = ZoneInfo("Asia/Tokyo")

    @classmethod
    def _match(cls, stage, round, hour, minute, **kwargs):
        when = datetime(2026, 10, 10, hour, minute, tzinfo=cls.tokyo)
        return factories.MatchFactory.create(
            stage=stage,
            round=round,
            home_team=cls.team,
            away_team=cls.opponent,
            datetime=when,
            date=when.date(),
            time=when.time(),
            **kwargs,
        )

    @classmethod
    def setUpTestData(cls):
        season = factories.SeasonFactory.create(timezone="Asia/Tokyo")
        division = factories.DivisionFactory.create(season=season)
        stage = factories.StageFactory.create(division=division)
        cls.team = factories.TeamFactory.create(division=division)
        cls.opponent = factories.TeamFactory.create(division=division)
        cls.semi_final = cls._match(stage, 7, 11, 40)
        cls.final = cls._match(stage, 8, 16, 20)

    def assertNextAndLast(self, next_match, last_match):
        self.assertEqual(
            (self.team.next_match(), self.team.last_match()),
            (next_match, last_match),
        )
        (prefetched,) = Team.prefetch_next_and_last_match([self.team])
        self.assertEqual(
            (prefetched.next_match(), prefetched.last_match()),
            (next_match, last_match),
        )

    @freeze_time("2026-10-10 10:05:00")  # 19:05 in Japan
    def test_after_the_final(self):
        self.assertNextAndLast(None, self.final)

    @freeze_time("2026-10-10 05:00:00")  # 14:00 in Japan
    def test_between_the_semi_final_and_the_final(self):
        self.assertNextAndLast(self.final, self.semi_final)

    @freeze_time("2026-10-10 02:30:00")  # 11:30 in Japan
    def test_before_the_semi_final(self):
        self.assertNextAndLast(self.semi_final, None)

    @freeze_time("2026-10-10 02:50:00")  # 11:50 in Japan
    def test_still_next_until_fifteen_minutes_after_kick_off(self):
        self.assertNextAndLast(self.semi_final, None)

    @freeze_time("2026-10-10 10:05:00")  # 19:05 in Japan
    def test_kick_off_order_not_stage_order(self):
        # Match's default ordering puts stage ahead of time, so the earlier
        # semi final, in a stage ordered after the final's, would be taken
        # as the last match played.
        self.final.stage.order = 1
        self.final.stage.save()
        self.semi_final.stage = factories.StageFactory.create(
            division=self.team.division, order=2
        )
        self.semi_final.save()
        self.assertNextAndLast(None, self.final)


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class MatchDetailViewQueryTests(WarmCachesMixin, TestCase):
    """
    The public match detail page renders the ``preview`` template tag,
    which iterates ``TeamAssociation`` rows for both teams and
    dereferences ``person`` on each one. Without prefetching, that
    produces one ``competition_person`` query per associated player.
    Pin the view's query count for empty and fully squadded teams - any
    per-player scaling trips the large case.
    """

    @classmethod
    def setUpTestData(cls):
        cls.season = factories.SeasonFactory.create()
        cls.competition = cls.season.competition
        cls.division = factories.DivisionFactory.create(season=cls.season)
        cls.stage = factories.StageFactory.create(division=cls.division)

        # Small: a match with no team associations.
        cls.small_match = factories.MatchFactory.create(stage=cls.stage)

        # Large: a match where each team has 12 associated players.
        cls.large_match = factories.MatchFactory.create(stage=cls.stage)
        for _ in range(12):
            factories.TeamAssociationFactory.create(
                team=cls.large_match.home_team,
                person=factories.PersonFactory.create(
                    club=cls.large_match.home_team.club,
                ),
            )
            factories.TeamAssociationFactory.create(
                team=cls.large_match.away_team,
                person=factories.PersonFactory.create(
                    club=cls.large_match.away_team.club,
                ),
            )

    def get_match(self, match, queries):
        self.warm_caches()
        with self.assertNumQueries(queries):
            self.get_check_200(
                "competition:match",
                self.competition.slug,
                self.season.slug,
                self.division.slug,
                match.pk,
            )

    # One of them asks whether the match is being played, for its live score.
    def test_small_match_query_count(self):
        self.get_match(self.small_match, 12)

    # Two more than the small match: Django skips a prefetch that has no rows
    # to follow, and here each team's players are fetched once.
    def test_large_match_query_count(self):
        self.get_match(self.large_match, 14)


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class VenueViewTests(TestCase):
    """
    Public match listings for a venue and for each of its grounds.
    """

    def setUp(self):
        super().setUp()
        self.season = factories.SeasonFactory.create(timezone=ZoneInfo("UTC"))
        self.venue = factories.VenueFactory.create(
            season=self.season, title="Bill Hartley Fields"
        )
        self.ground_1 = factories.GroundFactory.create(
            venue=self.venue, title="Field 1"
        )
        self.ground_2 = factories.GroundFactory.create(
            venue=self.venue, title="Field 2"
        )
        self.division = factories.DivisionFactory.create(season=self.season)
        self.stage = factories.StageFactory.create(division=self.division)

    def _match(self, play_at, when, **kwargs):
        return factories.MatchFactory.create(
            stage=self.stage,
            play_at=play_at,
            datetime=when,
            **kwargs,
        )

    def _venue_args(self, *args):
        return (self.season.competition.slug, self.season.slug, self.venue.slug) + args

    def test_venue_lists_matches_on_every_ground(self):
        day_1 = datetime(2025, 3, 13, 10, tzinfo=ZoneInfo("UTC"))
        day_2 = datetime(2025, 3, 14, 11, tzinfo=ZoneInfo("UTC"))
        m1 = self._match(self.ground_1, day_1)
        m2 = self._match(self.ground_2, day_2)
        m3 = self._match(self.venue, day_2)
        self.assertGoodView("competition:venue", *self._venue_args())

        self.assertEqual(
            list(self.context["matches_by_date"].items()),
            [(date(2025, 3, 13), [m1]), (date(2025, 3, 14), [m2, m3])],
        )
        self.assertEqual(self.context["dates"], [date(2025, 3, 13), date(2025, 3, 14)])
        self.assertIsNone(self.context["selected_date"])

        # grounds and days are linked from the venue page
        for ground in (self.ground_1, self.ground_2):
            ground_url = self.reverse(
                "competition:ground", *self._venue_args(ground.slug)
            )
            self.assertResponseContains(f'<a href="{ground_url}">{ground.title}</a>')
        day_url = self.reverse("competition:venue", *self._venue_args("20250314"))
        self.assertResponseContains(f'<a href="{day_url}">Fri 14 Mar</a>')
        # each match links to its detail page
        match_url = self.reverse(
            "competition:match",
            self.season.competition.slug,
            self.season.slug,
            self.division.slug,
            m1.pk,
        )
        self.assertResponseContains(f'<a href="{match_url}">Detail</a>')

    def test_venue_single_day(self):
        m1 = self._match(
            self.ground_1, datetime(2025, 3, 13, 10, tzinfo=ZoneInfo("UTC"))
        )
        self._match(self.ground_2, datetime(2025, 3, 14, 10, tzinfo=ZoneInfo("UTC")))
        self.assertGoodView("competition:venue", *self._venue_args("20250313"))
        self.assertEqual(
            list(self.context["matches_by_date"].items()),
            [(date(2025, 3, 13), [m1])],
        )
        # the day navigation still offers every day at the venue
        self.assertEqual(self.context["dates"], [date(2025, 3, 13), date(2025, 3, 14)])
        self.assertEqual(self.context["selected_date"], date(2025, 3, 13))

    def test_ground_lists_only_its_own_matches(self):
        when = datetime(2025, 3, 13, 10, tzinfo=ZoneInfo("UTC"))
        m1 = self._match(self.ground_1, when)
        self._match(self.ground_2, when)
        self._match(self.venue, when)
        self.assertGoodView("competition:ground", *self._venue_args(self.ground_1.slug))
        self.assertEqual(
            list(self.context["matches_by_date"].items()),
            [(date(2025, 3, 13), [m1])],
        )
        self.assertEqual(self.context["ground"], self.ground_1)
        venue_url = self.reverse("competition:venue", *self._venue_args())
        self.assertResponseContains(f'<a href="{venue_url}">{self.venue.title}</a>')

    def test_hidden_matches_excluded(self):
        when = datetime(2025, 3, 13, 10, tzinfo=ZoneInfo("UTC"))
        visible = self._match(self.ground_1, when)
        self._match(self.ground_1, when, is_bye=True)
        draft = factories.DivisionFactory.create(season=self.season, draft=True)
        factories.MatchFactory.create(
            stage__division=draft, play_at=self.ground_1, datetime=when
        )
        self.assertGoodView("competition:venue", *self._venue_args())
        self.assertEqual(
            list(self.context["matches_by_date"].items()),
            [(date(2025, 3, 13), [visible])],
        )

    def test_kick_off_in_local_time_of_ground(self):
        """
        A ground may keep its own timezone; its matches show local kick-off
        times even on the venue page, while other matches use the venue's.
        """
        self.venue.timezone = ZoneInfo("Europe/London")
        self.venue.save()
        self.ground_1.timezone = ZoneInfo("Asia/Tokyo")
        self.ground_1.save()
        self.ground_2.timezone = None
        self.ground_2.save()
        # 18:00 in Tokyo and 15:00 in London on the same day
        self._match(self.ground_1, datetime(2024, 1, 15, 9, tzinfo=ZoneInfo("UTC")))
        self._match(self.ground_2, datetime(2024, 1, 15, 15, tzinfo=ZoneInfo("UTC")))

        self.assertGoodView("competition:venue", *self._venue_args())
        self.assertResponseContains('<td class="time">6 p.m.</td>')
        self.assertResponseContains('<td class="time">3 p.m.</td>')

        self.assertGoodView("competition:ground", *self._venue_args(self.ground_1.slug))
        self.assertResponseContains('<td class="time">6 p.m.</td>')

    def test_season_links_to_venues(self):
        self.assertGoodView(
            "competition:season", self.season.competition.slug, self.season.slug
        )
        venue_url = self.reverse("competition:venue", *self._venue_args())
        self.assertResponseContains(f'<a href="{venue_url}">{self.venue.title}</a>')

    def test_empty_venue(self):
        self.assertGoodView("competition:venue", *self._venue_args())
        self.assertResponseContains("No matches have been scheduled here yet.")

    def test_day_without_matches_404(self):
        self._match(self.ground_1, datetime(2025, 3, 13, 10, tzinfo=ZoneInfo("UTC")))
        self.get("competition:venue", *self._venue_args("20250314"))
        self.assert_http_404_not_found()
        self.get(
            "competition:ground", *self._venue_args(self.ground_2.slug, "20250313")
        )
        self.assert_http_404_not_found()

    def test_invalid_date_404(self):
        self.get("competition:venue", *self._venue_args("20251399"))
        self.assert_http_404_not_found()

    def test_venue_from_another_season_404(self):
        other = factories.VenueFactory.create()
        self.get(
            "competition:venue",
            self.season.competition.slug,
            self.season.slug,
            other.slug,
        )
        self.assert_http_404_not_found()

    def test_ground_from_another_venue_404(self):
        other = factories.GroundFactory.create(venue__season=self.season)
        self.get("competition:ground", *self._venue_args(other.slug))
        self.assert_http_404_not_found()


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class StaffPagesRemovedTests(TestCase):
    """
    The public site had staff pages: result entry, per-player statistics,
    stage progression, live-stream control, runsheets and a team's own
    forfeits. They are gone (#424). Staff use the admin and CompOps. Their
    paths are unknown paths now, for every visitor.
    """

    user_factory = factories.UserFactory

    #: The URL names of the pages that are gone.
    names = (
        "results",
        "match-results",
        "match-details",
        "progression-list",
        "progress-teams",
        "stream",
        "stream-control",
        "runsheet",
        "forfeit-list",
        "forfeit",
    )

    def setUp(self):
        super().setUp()
        self.match = factories.MatchFactory.create(
            datetime=datetime(2026, 10, 17, 18, 0, tzinfo=ZoneInfo("UTC")),
            external_identifier="broadcast-1",
        )
        stage = self.match.stage
        season = stage.division.season
        # The names went with the pages, so nothing reverses to these paths.
        # They are spelled out below the season's own URL.
        season_url = self.reverse(
            "competition:season", season.competition.slug, season.slug
        )
        self.paths = [
            f"{season_url}{page}"
            for page in (
                "results/",
                "results/20261017/",
                "results/20261017/1800/",
                f"results/match/{self.match.pk}/",
                "results/progress/",
                f"results/progress/{stage.division.slug}/{stage.slug}/",
                "stream/",
                "stream/20261017/",
                "stream/20261017/1800/",
                "runsheet/",
                "runsheet/20261017/",
                "forfeit/",
                f"forfeit/{self.match.pk}/",
            )
        ]

    def test_a_visitor_finds_nothing(self):
        for path in self.paths:
            with self.subTest(path=path):
                self.get(path)
                self.assert_http_404_not_found()

    def test_a_scorer_in_the_home_team_finds_nothing(self):
        """
        The user holds every permission the pages accepted, and plays in the
        team the forfeit pages would have offered.
        """
        scorer = self.make_user(
            perms=["competition.change_match", "competition.stream_season"]
        )
        factories.TeamAssociationFactory.create(
            team=self.match.home_team,
            person=factories.PersonFactory.create(
                user=scorer, club=self.match.home_team.club
            ),
        )
        with self.login(scorer):
            for path in self.paths:
                with self.subTest(path=path):
                    self.get(path)
                    self.assert_http_404_not_found()

    def test_no_template_links_to_them(self):
        """
        A public template names a page in full (``competition:results``) or
        through its application (``application.name|add:":results"``). The
        admin's pages of the same names, such as ``admin:fixja:match-results``
        and ``admin:fixja:match-runsheet``, are in the admin's namespace and
        stay.
        """
        names = "|".join(self.names)
        reverses = re.compile(rf"""(?:["']competition|\|add:["']):(?:{names})["']""")
        templates = Path(apps.get_app_config("competition").path, "templates")
        self.assertEqual(
            [
                f"{path.relative_to(templates)}:{number}"
                for path in sorted(templates.rglob("*"))
                if path.is_file()
                for number, line in enumerate(
                    path.read_text(encoding="utf-8").splitlines(), 1
                )
                if reverses.search(line)
            ],
            [],
        )


@override_settings(ROOT_URLCONF="tournamentcontrol.competition.tests.urls")
class MatchPageResultAndRoundTests(TestCase):
    """
    The public match page shows a score only once there is a result, and a
    round only when the match has one (issue #691).
    """

    @classmethod
    def setUpTestData(cls):
        cls.division = factories.DivisionFactory.create(title="Mixed Open")
        cls.stage = factories.StageFactory.create(division=cls.division)

    def get_match(self, **kwargs):
        match = factories.MatchFactory.create(stage=self.stage, **kwargs)
        self.get_check_200(
            "competition:match",
            self.division.season.competition.slug,
            self.division.season.slug,
            self.division.slug,
            match.pk,
        )

    def test_no_result_and_no_round(self):
        self.get_match(round=None)
        self.assertResponseContains("<h2>Mixed Open</h2>")
        self.assertResponseContains(
            "<tfoot><tr>"
            '<td colspan="2"></td><td class="points"></td>'
            '<td colspan="2"></td><td class="points"></td>'
            "</tr></tfoot>"
        )

    def test_nil_all_result(self):
        self.get_match(round=3, home_team_score=0, away_team_score=0)
        self.assertResponseContains("<h2>Mixed Open - Round 3</h2>")
        self.assertResponseContains(
            "<tfoot><tr>"
            '<td colspan="2"></td><td class="points">0</td>'
            '<td colspan="2"></td><td class="points">0</td>'
            "</tr></tfoot>"
        )

    def test_label(self):
        self.get_match(round=None, label="Grand Final")
        self.assertResponseContains("<h2>Mixed Open - Grand Final</h2>")

    def test_season_videos_no_round(self):
        """The season's videos list a match with no round or label unlabelled."""
        factories.MatchFactory.create(
            stage=self.stage, round=None, videos=["https://youtu.be/jNQXAC9IVRw"]
        )
        self.get_check_200(
            "competition:season-videos",
            self.division.season.competition.slug,
            self.division.season.slug,
        )
        self.assertResponseContains('<td class="label"></td>')
