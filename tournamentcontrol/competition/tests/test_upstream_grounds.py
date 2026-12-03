"""
Where the upstream sync puts a match whose fixture names a venue but no field.

The provider's field wins when it names one. With no field, a match an
administrator moved onto another ground of the same venue stays there; else
it goes on the venue's ground titled like the venue, if there is one, which
the sync never creates; else it stays on the venue (#714).

Pages, feeds and calendars show a match in its place's own time zone, falling
back to the season's, so a match is not moved onto a ground whose zone would
show it at a different local time: it stays on the venue with a warning.
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from test_plus import TestCase

from tournamentcontrol.competition.models import Ground, Match, Venue
from tournamentcontrol.competition.tests import factories
from tournamentcontrol.competition.upstream.sync import apply_snapshot
from tournamentcontrol.competition.upstream.types import (
    ROUND_REGULAR,
    RemoteCompetition,
    RemoteMatch,
    RemoteTeam,
    RemoteVenue,
)

ASSOCIATION_URL = "https://tfa.mysideline.com.au/competitions/association/6338"
SYDNEY = ZoneInfo("Australia/Sydney")
PERTH = ZoneInfo("Australia/Perth")
KICK_OFF = datetime(2026, 9, 5, 18, 0, tzinfo=SYDNEY)
UPSTREAM_ID = "mysideline:1001"


class UpstreamGroundTests(TestCase):
    def setUp(self):
        super().setUp()
        self.season = factories.SeasonFactory.create(
            timezone=SYDNEY,
            competition__upstream_url=ASSOCIATION_URL,
            upstream_url=f"{ASSOCIATION_URL}?season=2026",
        )
        self.venue = factories.VenueFactory.create(
            season=self.season, title="Hawkesbury Brewing Co", timezone=SYDNEY
        )

    def sync(self, venue="Hawkesbury Brewing Co", field=None):
        sharks = RemoteTeam(id="1", name="Sharks")
        dolphins = RemoteTeam(id="2", name="Dolphins")
        snapshot = RemoteCompetition(
            id="100",
            name="Indoor",
            teams=(sharks, dolphins),
            matches=(
                RemoteMatch(
                    id="1001",
                    round_number=1,
                    round_type=ROUND_REGULAR,
                    round_name="Round 1",
                    start=KICK_OFF,
                    home_team_id=sharks.id,
                    away_team_id=dolphins.id,
                    venue=RemoteVenue(id="v", name=venue, timezone="Australia/Sydney"),
                    field=field,
                ),
            ),
        )
        return apply_snapshot(self.season, [snapshot])

    def match(self):
        return Match.objects.get(upstream_id=UPSTREAM_ID)

    def move(self, place):
        Match.objects.filter(upstream_id=UPSTREAM_ID).update(play_at=place)

    def test_same_named_ground_is_used(self):
        ground = factories.GroundFactory.create(
            venue=self.venue, title="HAWKESBURY BREWING CO"
        )
        result = self.sync()
        self.assertEqual(self.match().play_at_id, ground.pk)
        self.assertNotIn("ground", result.created)
        self.assertEqual(Ground.objects.count(), 1)
        self.assertEqual(result.warnings, [])

    def test_venue_without_same_named_ground_is_used(self):
        factories.GroundFactory.create(venue=self.venue, title="Field 1")
        result = self.sync()
        self.assertEqual(self.match().play_at_id, self.venue.pk)
        self.assertNotIn("ground", result.created)
        self.assertEqual(Ground.objects.count(), 1)

    def test_a_ground_set_by_hand_is_kept(self):
        factories.GroundFactory.create(venue=self.venue, title="Hawkesbury Brewing Co")
        court = factories.GroundFactory.create(venue=self.venue, title="Court 2")
        self.sync()
        self.move(court)
        result = self.sync()
        self.assertEqual(self.match().play_at_id, court.pk)
        self.assertEqual(result.updated, {})

    def test_the_providers_field_wins_over_a_ground_set_by_hand(self):
        court = factories.GroundFactory.create(venue=self.venue, title="Court 2")
        self.sync(field="3")
        self.move(court)
        result = self.sync(field="3")
        self.assertEqual(self.match().play_at.title, "Field 3")
        self.assertEqual(result.updated, {"match": 1})

    def test_a_new_venue_drops_the_ground_set_by_hand(self):
        court = factories.GroundFactory.create(venue=self.venue, title="Court 2")
        other = factories.VenueFactory.create(
            season=self.season, title="Leagues Club", timezone=SYDNEY
        )
        hall = factories.GroundFactory.create(venue=other, title="leagues club")
        self.sync()
        self.move(court)
        result = self.sync(venue="Leagues Club")
        self.assertEqual(self.match().play_at_id, hall.pk)
        self.assertEqual(result.updated, {"match": 1})

    def test_a_new_venue_without_same_named_ground(self):
        court = factories.GroundFactory.create(venue=self.venue, title="Court 2")
        self.sync()
        self.move(court)
        self.sync(venue="Leagues Club")
        self.assertEqual(self.match().play_at.title, "Leagues Club")
        self.assertTrue(Venue.objects.filter(pk=self.match().play_at_id).exists())

    def test_a_match_on_the_venue_moves_once(self):
        self.sync()
        self.assertEqual(self.match().play_at_id, self.venue.pk)
        ground = factories.GroundFactory.create(
            venue=self.venue, title="Hawkesbury Brewing Co"
        )
        result = self.sync()
        match = self.match()
        self.assertEqual(match.play_at_id, ground.pk)
        self.assertEqual(match.datetime, KICK_OFF)
        self.assertEqual(result.created, {})
        self.assertEqual(result.updated, {"match": 1})
        self.assertEqual(result.deleted, {})
        result = self.sync()
        self.assertEqual((result.created, result.updated, result.deleted), ({}, {}, {}))

    def test_a_ground_with_no_time_zone_is_not_used(self):
        # Pages read the place's own zone and fall back to the season's, not
        # the venue's: a match on this ground would show in Perth time. A new
        # ground is given its venue's zone, so it is cleared afterwards.
        self.season.timezone = PERTH
        self.season.save()
        ground = factories.GroundFactory.create(
            venue=self.venue, title="Hawkesbury Brewing Co"
        )
        Ground.objects.filter(pk=ground.pk).update(timezone=None)
        result = self.sync()
        match = self.match()
        self.assertEqual(match.play_at_id, self.venue.pk)
        self.assertEqual(match.play_at.timezone, SYDNEY)
        self.assertEqual(match.datetime, KICK_OFF)
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("Hawkesbury Brewing Co", result.warnings[0])

    def test_a_ground_in_another_time_zone_is_not_used(self):
        factories.GroundFactory.create(
            venue=self.venue, title="Hawkesbury Brewing Co", timezone=PERTH
        )
        result = self.sync()
        self.assertEqual(self.match().play_at_id, self.venue.pk)
        self.assertEqual(len(result.warnings), 1)

    def test_one_warning_for_many_matches(self):
        factories.GroundFactory.create(
            venue=self.venue, title="Hawkesbury Brewing Co", timezone=PERTH
        )
        sharks = RemoteTeam(id="1", name="Sharks")
        dolphins = RemoteTeam(id="2", name="Dolphins")
        place = RemoteVenue(id="v", name="Hawkesbury Brewing Co")
        snapshot = RemoteCompetition(
            id="100",
            name="Indoor",
            teams=(sharks, dolphins),
            matches=tuple(
                RemoteMatch(
                    id=str(1000 + n),
                    round_number=n,
                    round_type=ROUND_REGULAR,
                    round_name=f"Round {n}",
                    start=KICK_OFF,
                    home_team_id=sharks.id,
                    away_team_id=dolphins.id,
                    venue=place,
                )
                for n in (1, 2, 3)
            ),
        )
        result = apply_snapshot(self.season, [snapshot])
        self.assertEqual(len(result.warnings), 1)

    def test_blank_zones_on_venue_and_ground_both_show_the_seasons(self):
        self.venue.timezone = None
        self.venue.save()
        ground = factories.GroundFactory.create(
            venue=self.venue, title="Hawkesbury Brewing Co", timezone=None
        )
        self.assertIsNone(Ground.objects.get(pk=ground.pk).timezone)
        result = self.sync()
        self.assertEqual(self.match().play_at_id, ground.pk)
        self.assertEqual(result.warnings, [])
