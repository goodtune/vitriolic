"""
Model Context Protocol (MCP) tools for *administering* the competition
management system.

Where ``tournamentcontrol.competition.mcp`` answers the questions people ask
about a competition, this toolset does the work a competition administrator
does in the admin site: building a competition up from scratch
(competitions, seasons, venues and grounds, divisions, teams, stages and
pools, matches), clubs, people and team squads, scheduling, result entry,
referee appointments and live streaming.

Reuse of business rules
-----------------------
Every change goes through the same ``ModelForm`` the admin site uses for
that record (``CompetitionForm``, ``SeasonForm``, ``MatchEditForm``,
``MatchResultForm``, ``PersonEditForm``, ``TeamAssociationFormSet`` and so
on), so the validation and side effects those
forms carry apply here too; the YouTube side effects the admin views add
around the forms are mirrored for the live stream tools. A form is bound to
the record's current values with the requested changes laid over them, so
a tool only needs the arguments that change.

Authentication and authorization
--------------------------------
The toolset is served by ``views.AdminMCPView`` which only admits staff
users (``user.is_staff``), the same gate as the admin site. Each tool then
checks the model permission the equivalent admin view checks
(``competition.add_<model>`` to create, ``competition.change_<model>`` to
change and ``competition.delete_<model>`` to delete), accepted either
globally or on the specific object through django-guardian, exactly as
``touchtechnology.common.sites.generic_edit`` and ``generic_delete`` do.
Read-only administration tools need a staff user; those that reveal stream
keys need ``competition.change_season`` for the season.

Errors
------
A tool that cannot do what was asked raises ``ToolError`` (permission
denied, record not found, validation failure, a rule such as "a match
being live streamed cannot be moved"), which the client receives as an
error result carrying the message.
"""

import datetime
import html
import logging
import re
from typing import Any, Literal

from dateutil.rrule import DAILY, WEEKLY
from django.conf import settings
from django.contrib.postgres.forms import SplitArrayWidget
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, ProtectedError, Q
from django.forms.formsets import DELETION_FIELD_NAME
from django.forms.widgets import MultiWidget
from django.utils import timezone
from django.utils.text import slugify
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError as PydanticValidationError,
)

from tournamentcontrol.competition.admin import (
    YOUTUBE_AUTH_EXPIRED_MESSAGE,
    YOUTUBE_NOT_AUTHORISED_MESSAGE,
    next_related_factory,
)
from tournamentcontrol.competition.compops.scoreboard import timing
from tournamentcontrol.competition.dashboard import (
    matches_require_basic_results,
)
from tournamentcontrol.competition.draw.generators import DrawGenerator
from tournamentcontrol.competition.draw.schemas import WIN_LOSE_RE
from tournamentcontrol.competition.draw.services import (
    draw_generator,
    draw_target_team_count,
    generate_stage_draw,
    suitable_draw_formats,
)
from tournamentcontrol.competition.forms import (
    ClubEditForm,
    CompetitionForm,
    DivisionForm,
    DrawFormatForm,
    GroundForm,
    LiveStreamEventForm,
    LiveStreamKeyForm,
    MatchRefereeForm,
    MatchResultForm,
    MatchScheduleForm,
    MatchStreamForm,
    PersonEditForm,
    SeasonForm,
    StageForm,
    StageGroupForm,
    TeamAssociationFormSet,
    TeamForm,
    TeamRoleForm,
    VenueForm,
    has_statistics_error,
)
from tournamentcontrol.competition.mcp import (
    MAX_LIMIT,
    CompetitionToolset,
    _clamp,
    _match_status,
    _match_summary,
    _place,
    _ref,
    _team_ref,
    _tzname,
    _words_query,
    build_server,
    sensitive_arguments,
    tool_annotations,
)
from tournamentcontrol.competition.mcp.admin.forms import (
    AgentMatchEditForm,
    AgentMatchStreamForm,
    SeasonMatchTimeForm,
    position_eval_error,
)
from tournamentcontrol.competition.mcp.admin.scheduling import (
    ScheduleValidator,
    validation_message as _validation_message,
)
from tournamentcontrol.competition.models import (
    Club,
    Competition,
    Division,
    DivisionExclusionDate,
    DrawFormat,
    Ground,
    LiveStreamEvent,
    LiveStreamKey,
    Match,
    Person,
    Place,
    Season,
    SeasonExclusionDate,
    SeasonMatchTime,
    Stage,
    StageGroup,
    Team,
    TeamAssociation,
    TeamRole,
    Venue,
)
from tournamentcontrol.competition.tasks import (
    build_live_stream_event_body,
    sync_live_stream,
    sync_live_stream_event,
)
from tournamentcontrol.competition.utils import convert_to_byes

logger = logging.getLogger(__name__)

#: The most builds ``build_draw`` and items ``schedule_matches`` take at once.
MAX_BUILDS = 50
MAX_SCHEDULE_ITEMS = 500
#: The most records a bulk create tool (``create_divisions``, ...) takes at once.
MAX_BULK_CREATE = 50
#: The most people ``set_team_squad`` takes at once.
MAX_SQUAD = 100

#: Text inputs that agents (or the clients relaying them) sometimes send
#: HTML-escaped; they are stored as plain text and escaped when rendered.
PLAIN_TEXT_FIELDS = {"title", "short_title", "label", "name"}

SeasonMode = Literal["season", "tournament"]
SEASON_MODES = {"season": WEEKLY, "tournament": DAILY}
LiveStreamPrivacyName = Literal["public", "private", "unlisted"]
Gender = Literal["M", "F", "X"]
ClubStatusName = Literal["active", "inactive", "hidden"]

ADMIN_INSTRUCTIONS = """
Competition administration tools
================================

These tools act on behalf of the signed-in administrator and apply the same
permissions as the admin site. Build a competition top down: `create_competition`,
`create_season`, then `create_venue` and `create_ground` for where matches
are played, `create_division`, `create_team` (per division), `create_stage`
and `create_pool` (teams are placed in pools with `update_pool`). Use the read
tools (`search`, `get_season`, `list_teams`, `list_matches`, `get_match`,
`get_ladder`) to find identifiers and to confirm each step; as an
administrator you also see disabled competitions and draft divisions.

When there are several records of the same kind to add, add them in one call
with the bulk tool rather than one at a time: `create_grounds`,
`create_divisions`, `create_teams`, `create_stages`, `create_pools` and
`create_people`. Each
takes a list of the same arguments as its single-record tool (each naming its
parent, so one call can fill several parents, such as the same stages in
every division) and saves all of them or, if any is refused, none, reporting
every item that failed.

Draws: do not create a season's matches one by one. Configure the season the
way the admin site's Draw Generation wizard expects and let the server build
the draw:

1. `create_timeslot` for the kick-off times (check with `get_timeslots`) and
   `add_season_exclusion_dates` / `add_division_exclusion_dates` for breaks;
2. find or create a draw format (`list_draw_formats`, `preview_draw_format`,
   `create_draw_format`): round robins for the regular season, and finals
   formats using ladder positions (P1), pool positions (G1P2) and winners or
   losers of earlier matches (W1, L1);
3. `build_draw` for every stage or pool in one call, first with `dry_run` to
   check the plan; dates follow the season's mode and skip excluded dates;
4. `schedule_matches` (or `auto_schedule`, a date at a time) to give the
   matches their times and grounds in one call.

`create_match` remains for one-off matches and repairs; it accepts the same
evals (`home_team_eval`, `home_team_eval_related_id`, ...) as a draw format,
and `is_bye` for a single bye. `update_match` converts a match to a bye
(`is_bye=true` with `clear_home_team` / `clear_away_team`) and back.

Clubs, people and squads: a person belongs to a club, and a team's squad is
drawn from the people of its club. `set_team_squad` adds people to a team and
sets their numbers, roles (`list_team_roles`, `create_team_role`) and whether
they play, all in one call; give a new person's `first_name`, `last_name` and
`gender` in place of a `person_uuid` to create them in the team's club at the
same time. A team that has no club (a social competition, where the team is
all there is) is given a club named after it by `set_team_squad`, so "add
these players to this team" is always one call. `get_team` lists the squad
and `remove_team_member` takes one person out. `create_people`,
`list_people`, `update_person` and `delete_person` manage a club's people
directly. In a competition with clubs, `create_club` and `list_clubs` manage
them; a team can only be given a club linked to its competition, so use
`link_competition_clubs` (or `create_club(competition_ids=…)`) before
`update_team(club_id=…)`; `unlink_competition_clubs` withdraws a club.

Scoreboards: a division's `periods`, `period_minutes`, `break_minutes` and
`half_time_minutes` time the scoreboard clock of its matches; without
`period_minutes` a board has a score and no clock. A stage or a match may
give any of them, and `period_name`, for itself (`create_stage`,
`update_stage`, `create_match`, `update_match`); left empty, each is the
parent's, and the `clear_*` arguments empty one again. `scoreboard_template`
on a competition, season, division or stage draws its boards in place of the
usual one, `overlay_template` is a whole 1920x1080 frame laid over a
ground's live stream in place of the usual one (the nearest one set wins,
stage first, as for `scoreboard_template`), and a venue's
`scoreboard_auto_start` starts each clock at the scheduled time. `get_season`
and `get_match` report them. A template is a whole page, so a tool that lists
many records (`list_competitions`, the divisions and stages of `get_season`,
`create_divisions` and `create_stages`) gives `has_scoreboard_template` and
`has_overlay_template` instead; the text comes back for one record:
read it with `get_competition`, `get_season`, `get_division` or `get_stage`,
and from the tools that create or update it.

Withdrawals: `withdraw_team` takes a team out of its division part way
through a season, turning its unplayed matches into byes for the opponents
and leaving every other match untouched; `delete_team` is only for a team
with no matches.

Scheduling: `reschedule_match` sets the date, time and place (venue or
ground) of one match and `schedule_matches` of many at once. Every path that
sets a date or time applies the same rules: not before the season starts or
on a date excluded for the season or division; a time from the season's
time slots when it has any; the teams' time preferences; and, unless
`ignore_clashes`, no clash of place and time, of a team with itself or with
a team it declares a clash with. `ignore_clashes` waives the clash checks
and time preferences only, never excluded dates or time slots.
`swap_match_allocations` exchanges the date, time and place of two matches.
None of them will move a match that is being live streamed; remove the live
stream first.

Results: `list_matches_awaiting_results` finds matches that have been played
without a result; `record_match_result` enters or revises scores, forfeits
and bye processing, which updates the ladders.

Live streaming (seasons with live streaming enabled and YouTube credentials
configured): `list_streamed_grounds` and `enable_ground_live_stream` /
`disable_ground_live_stream` manage the camera positions and their stream
keys; `enable_match_live_stream` / `disable_match_live_stream` schedule or
withdraw the broadcast of a match; `list_season_stream_keys`,
`create_season_stream_key` and `delete_season_stream_key` manage the pool of
keys used by ad-hoc events, which `list_season_stream_events`,
`create_season_stream_event`, `update_season_stream_event` and
`delete_season_stream_event` manage. `resync_match_live_stream` and
`resync_season_stream_event` bring a broadcast into line with its match or
event right away (creating a missing match broadcast, otherwise updating the
title, description, schedule and stream binding) and report the outcome,
including any rejection by YouTube; both are safe to repeat.

Every tool that changes data reports the record as saved. Match tools take
`verbose`: false returns only the identifiers and the scheduling fields, which
keeps long sessions small. A tool that cannot proceed (missing permission, a
rule such as "the stream key is in use", or a validation failure) returns an
error explaining why.
""".strip()


class BuildSpec(BaseModel):
    """One stage or pool to build a draw for (see ``build_draw``)."""

    stage_id: int | None = Field(
        None, description="The stage to build (a stage without pools)."
    )
    pool_id: int | None = Field(None, description="The pool to build.")
    draw_format_id: int | None = Field(
        None, description="A saved draw format (see list_draw_formats)."
    )
    draw_format_text: str | None = Field(
        None, description="Draw format text, instead of a saved format."
    )
    start_date: datetime.date | None = Field(
        None,
        description="The date of the first round; defaults to the season's start date.",
    )
    rounds: int | None = Field(
        None,
        ge=1,
        description="How many rounds to build; defaults to one pass of the "
        "format, more repeat it.",
    )
    offset: int = Field(0, description="Added to every round number.")
    alternate_home_away_on_repeat: bool = Field(
        False,
        description="Swap home and away on every second pass through the format.",
    )


class ScheduleItem(BaseModel):
    """The new date, time and/or place of one match (see ``schedule_matches``)."""

    match_id: int
    date: datetime.date | None = None
    time: datetime.time | None = None
    place_id: int | None = Field(
        None, description="A venue of the season or one of its grounds."
    )


class BulkSpec(BaseModel):
    """One record to create with a bulk tool; unknown arguments are refused."""

    model_config = ConfigDict(extra="forbid")


class DivisionSpec(BulkSpec):
    """One division to create (see ``create_divisions``)."""

    season_id: int
    title: str
    short_title: str | None = None
    draft: bool = False
    points_formula: str | None = None
    bonus_points_formula: str | None = None
    forfeit_for_score: int | None = None
    forfeit_against_score: int | None = None
    include_forfeits_in_played: bool = True
    games_per_day: int | None = None
    periods: int | None = None
    period_minutes: int | None = None
    break_minutes: int | None = None
    half_time_minutes: int | None = None
    period_name: str | None = None
    scoreboard_template: str | None = None
    overlay_template: str | None = None
    color: str | None = None
    # "copy" would shadow ``BaseModel.copy``.
    copy_: str | None = Field(None, alias="copy")
    slug: str | None = None


class TeamSpec(BulkSpec):
    """One team to enter (see ``create_teams``)."""

    division_id: int
    title: str | None = None
    club_id: int | None = None
    short_title: str | None = None
    abbreviation: str | None = None
    # "copy" would shadow ``BaseModel.copy``.
    copy_: str | None = Field(None, alias="copy")
    timeslots_after: datetime.time | None = None
    timeslots_before: datetime.time | None = None
    team_clash_ids: list[int] | None = None
    slug: str | None = None


class GroundSpec(BulkSpec):
    """One ground to create (see ``create_grounds``)."""

    venue_id: int
    title: str
    short_title: str | None = None
    abbreviation: str | None = None
    timezone: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    zoom: int | None = None
    slug: str | None = None


class StageSpec(BulkSpec):
    """One stage to create (see ``create_stages``)."""

    division_id: int
    title: str
    short_title: str | None = None
    keep_ladder: bool = True
    scale_group_points: bool = False
    carry_ladder: bool = False
    keep_mvp: bool = True
    follows_id: int | None = None
    periods: int | None = None
    period_minutes: int | None = None
    break_minutes: int | None = None
    half_time_minutes: int | None = None
    period_name: str | None = None
    scoreboard_template: str | None = None
    overlay_template: str | None = None
    color: str | None = None
    slug: str | None = None


class PoolSpec(BulkSpec):
    """One pool to create (see ``create_pools``)."""

    stage_id: int
    title: str
    short_title: str | None = None
    carry_ladder: bool = False
    slug: str | None = None


class PersonSpec(BulkSpec):
    """One person to add to a club (see ``create_people``)."""

    club_id: int
    first_name: str
    last_name: str
    gender: Gender = Field(description="M (male), F (female) or X (unspecified).")
    date_of_birth: datetime.date | None = None
    email: str | None = None
    home_phone: str | None = None
    work_phone: str | None = None
    mobile_phone: str | None = None

    @property
    def title(self):
        return f"{self.first_name} {self.last_name}"


class SquadMember(BulkSpec):
    """One person of a team's squad (see ``set_team_squad``)."""

    person_uuid: str | None = Field(
        None, description="A person of the team's club (see list_people)."
    )
    first_name: str | None = Field(
        None,
        description="With last_name and gender, in place of person_uuid: a "
        "new person, created in the team's club.",
    )
    last_name: str | None = None
    gender: Gender | None = None
    date_of_birth: datetime.date | None = None
    email: str | None = None
    mobile_phone: str | None = None
    number: int | None = Field(
        None, description="The number they wear; nobody else in the team has it."
    )
    clear_number: bool = Field(
        False, description="Take the number away from a person already in the team."
    )
    is_player: bool | None = Field(
        None, description="False for staff who do not play. Defaults to true."
    )
    role_ids: list[int] | None = Field(
        None, description="Their roles in the team (see list_team_roles)."
    )

    @property
    def is_new(self):
        return self.person_uuid is None

    @property
    def title(self):
        if self.is_new:
            return f"{self.first_name or ''} {self.last_name or ''}".strip() or "new"
        return self.person_uuid


def _coerce(model, value, what):
    if isinstance(value, model):
        return value
    try:
        return model.model_validate(value)
    except PydanticValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'value'}: {e['msg']}"
            for e in exc.errors()
        )
        raise ToolError(f"{what}: {problems}")


def _hhmm(time):
    return time.strftime("%H:%M") if time else None


def _iso(date):
    return date.isoformat() if date else None


def _compact_match(match, now, today):
    """
    The identifiers and scheduling fields of a match, for tools called
    with ``verbose=False``.
    """
    return {
        "id": match.pk,
        "round": match.round,
        "date": _iso(match.date),
        "time": _hhmm(match.time),
        "place_id": match.play_at_id,
        "home_team_id": match.home_team_id,
        "away_team_id": match.away_team_id,
        "status": _match_status(match, now, today),
    }


def _draw_format_summary(draw_format, text=True):
    res = {
        "id": draw_format.pk,
        "name": draw_format.name,
        "teams": draw_format.teams,
        "is_final": draw_format.is_final,
    }
    if text:
        res["text"] = draw_format.text
    return res


def _format_structure(generator, teams=None):
    """
    The rounds and matches of a parsed draw format, with the warnings an
    agent should know about before using it.
    """
    rounds = []
    warnings = []
    seen = {}
    highest = 0
    for round in generator.rounds:
        matches = []
        in_round = {}
        for descriptor in round.matches:
            for ref in (descriptor.home_team, descriptor.away_team):
                if ref.isdigit():
                    highest = max(highest, int(ref))
                    if ref in in_round:
                        warnings.append(
                            f"Team {ref} plays more than once in round {round.count}."
                        )
                    in_round[ref] = True
                win_lose = WIN_LOSE_RE.fullmatch(ref)
                if win_lose and win_lose.group("match_id") not in seen:
                    warnings.append(
                        f"Match {descriptor.match_id} refers to {ref}, but match "
                        f"{win_lose.group('match_id')} is not in an earlier round."
                    )
            matches.append(
                {
                    "id": descriptor.match_id,
                    "home": descriptor.home_team,
                    "away": descriptor.away_team,
                    "label": descriptor.match_label or round.round_label or None,
                }
            )
        for descriptor in round.matches:
            seen[descriptor.match_id] = round.count
        rounds.append(
            {
                "round": round.count,
                "label": round.round_label or None,
                "matches": matches,
            }
        )
    res = {
        "rounds": rounds,
        "round_count": len(rounds),
        "match_count": sum(len(r["matches"]) for r in rounds),
        "highest_team_number": highest,
    }
    if teams is not None:
        if highest > teams:
            byes = ", ".join(str(n) for n in range(teams + 1, highest + 1))
            warnings.append(f"Teams {byes} are byes for {teams} teams.")
        pairings = set()
        for round in rounds:
            for m in round["matches"]:
                if m["home"].isdigit() and m["away"].isdigit():
                    a, b = int(m["home"]), int(m["away"])
                    if a <= teams and b <= teams:
                        pairings.add(frozenset((a, b)))
        expected = teams * (teams - 1) // 2
        res["pairings"] = {"covered": len(pairings), "possible": expected}
    res["warnings"] = warnings
    return res


def _exclusion_summary(exclusion):
    return {"id": exclusion.pk, "date": exclusion.date.isoformat()}


def _timeslot_summary(timeslot):
    return {
        "id": timeslot.pk,
        "start": _hhmm(timeslot.start),
        "interval": timeslot.interval,
        "count": timeslot.count,
        "start_date": _iso(timeslot.start_date),
        "end_date": _iso(timeslot.end_date),
    }


def _perm(model, action):
    return f"{model._meta.app_label}.{action}_{model._meta.model_name}"


def _clearable(name, value, clear):
    """
    The change for the optional number ``name``: ``value``, or an empty
    value when ``clear`` (``None`` leaves the field as it is, see ``_bind``).
    """
    if clear and value is not None:
        raise ToolError(f"Give {name} or clear_{name}, not both.")
    return "" if clear else value


def _timing(owner):
    """
    The scoreboard timing a division, stage or match gives itself; on a
    stage or match ``None`` is its parent's (see ``scoreboard.timing``).
    """
    return {
        "periods": owner.periods,
        "period_minutes": owner.period_minutes,
        "break_minutes": owner.break_minutes,
        "half_time_minutes": owner.half_time_minutes,
        "period_name": owner.period_name or None,
    }


#: The templates a competition, season, division or stage may have.
TEMPLATE_FIELDS = ("scoreboard_template", "overlay_template")


def _templates(owner, text=True):
    """
    The scoreboard and overlay templates of a competition, season, division
    or stage. A template is a whole page, so a record in a list
    (``text=False``) only says whether it has each one.
    """
    if text:
        return {name: getattr(owner, name) or None for name in TEMPLATE_FIELDS}
    return {f"has_{name}": bool(getattr(owner, name)) for name in TEMPLATE_FIELDS}


def _scoreboard(owner, text=True):
    """The scoreboard timing and templates of a division or stage."""
    return {**_timing(owner), **_templates(owner, text)}


def _match_timing(match):
    """A match's own scoreboard timing, and the timing its scoreboard runs."""
    periods, period_minutes, break_minutes, period_name, half_time_minutes = timing(
        match
    )
    res = _timing(match)
    res["scoreboard_timing"] = {
        "periods": periods,
        "period_minutes": period_minutes,
        "break_minutes": break_minutes,
        "half_time_minutes": half_time_minutes,
        "period_name": period_name or None,
    }
    return res


def _label(obj):
    return obj._meta.verbose_name


def _ground(place):
    """The ``Ground`` a place is, or ``None`` for a venue."""
    if place is None:
        return None
    try:
        return place.ground
    except Ground.DoesNotExist:
        return None


def _stream_body(season, title):
    """
    The YouTube ``liveStream`` resource the admin site creates for a ground
    or a season stream key (mirrors ``edit_ground`` and
    ``edit_livestreamkey`` in ``tournamentcontrol.competition.admin``).
    """
    return {
        "snippet": {"title": f"{season.competition} {season} ({title})"},
        "cdn": {
            "ingestionType": "rtmp",
            "frameRate": "variable",
            "resolution": "variable",
        },
    }


def _season_summary(season, text=True):
    return {
        "id": season.pk,
        "title": season.title,
        "short_title": season.short_title or None,
        "slug": season.slug,
        "competition": _ref(season.competition),
        "enabled": season.enabled,
        "complete": season.complete,
        "hashtag": season.hashtag or None,
        "timezone": _tzname(season.timezone),
        "start_date": season.start_date.isoformat() if season.start_date else None,
        "mode": "tournament" if season.mode == DAILY else "season",
        "statistics": season.statistics,
        "live_stream": season.live_stream,
        "live_stream_privacy": season.live_stream_privacy,
        "youtube_credentials_configured": bool(
            season.live_stream_client_id and season.live_stream_client_secret
        ),
        "youtube_authorised": bool(season.live_stream_refresh_token),
        **_templates(season, text),
    }


def _competition_summary(competition, seasons=True, text=True):
    """
    A competition and its seasons. A season here is one of a list, so it only
    says whether it has a scoreboard template and an overlay template.
    """
    res = {
        "id": competition.pk,
        "title": competition.title,
        "short_title": competition.short_title or None,
        "slug": competition.slug,
        "enabled": competition.enabled,
        **_templates(competition, text),
        "clubs": [_ref(club) for club in competition.clubs.all()],
    }
    if seasons:
        res["seasons"] = [
            _season_summary(season, text=False)
            for season in competition.seasons.order_by("order")
        ]
    return res


def _place_summary(place):
    res = {
        "id": place.pk,
        "title": place.title,
        "short_title": place.short_title or None,
        "abbreviation": place.abbreviation or None,
        "timezone": _tzname(place.timezone),
        "latitude": float(place.latitude) if place.latitude else None,
        "longitude": float(place.longitude) if place.longitude else None,
    }
    return res


def _venue_summary(venue):
    res = _place_summary(venue)
    res["season"] = _ref(venue.season)
    res["scoreboard_auto_start"] = venue.scoreboard_auto_start
    res["grounds"] = [_ground_summary(g) for g in venue.grounds.order_by("order")]
    return res


def _ground_summary(ground, keys=False):
    res = _place_summary(ground)
    res["venue"] = {"id": ground.venue_id, "title": ground.venue.title}
    res["live_stream"] = ground.live_stream
    if keys:
        res["youtube_stream_id"] = ground.external_identifier or None
        res["stream_key"] = ground.stream_key or None
    return res


def _division_summary(division, text=True):
    return {
        "id": division.pk,
        "title": division.title,
        "short_title": division.short_title or None,
        "slug": division.slug,
        "season": _ref(division.season),
        "draft": division.draft,
        "points_formula": division.points_formula or None,
        "bonus_points_formula": division.bonus_points_formula or None,
        "forfeit_for_score": division.forfeit_for_score,
        "forfeit_against_score": division.forfeit_against_score,
        "include_forfeits_in_played": division.include_forfeits_in_played,
        "games_per_day": division.games_per_day,
        **_scoreboard(division, text),
        "stages": [
            {**_ref(stage), **_templates(stage, text=False)}
            for stage in division.stages.order_by("order")
        ],
        "team_count": division.teams.count(),
    }


def _team_summary(team):
    res = _team_ref(team)
    res.update(
        {
            "short_title": team.short_title or None,
            "abbreviation": team.abbreviation or None,
            "division": _ref(team.division),
            "pool": _ref(team.stage_group),
            "timeslots_after": (
                team.timeslots_after.strftime("%H:%M") if team.timeslots_after else None
            ),
            "timeslots_before": (
                team.timeslots_before.strftime("%H:%M")
                if team.timeslots_before
                else None
            ),
            "team_clashes": [_ref(t) for t in team.team_clashes.all()],
        }
    )
    return res


def _club_summary(club):
    return {
        "id": club.pk,
        "title": club.title,
        "short_title": club.short_title or None,
        "slug": club.slug,
        "abbreviation": club.abbreviation or None,
        "status": club.status,
        "email": club.email or None,
        "website": club.website or None,
        "twitter": club.twitter or None,
        "facebook": club.facebook or None,
        "youtube": club.youtube or None,
        "primary": _person_ref(club.primary),
        "primary_position": club.primary_position or None,
        "competitions": [_ref(c) for c in club.competitions.all()],
    }


def _person_ref(person):
    if person is None:
        return None
    return {"uuid": str(person.pk), "name": person.get_full_name}


def _person_summary(person):
    res = _person_ref(person)
    res.update(
        {
            "first_name": person.first_name,
            "last_name": person.last_name,
            "gender": person.gender,
            "date_of_birth": _iso(person.date_of_birth),
            "email": person.email or None,
            "home_phone": person.home_phone or None,
            "work_phone": person.work_phone or None,
            "mobile_phone": person.mobile_phone or None,
            "club": _ref(person.club),
        }
    )
    return res


def _role_summary(role):
    return {"id": role.pk, "name": role.name}


def _squad_member(association):
    return {
        "id": association.pk,
        "person": _person_ref(association.person),
        "number": association.number,
        "is_player": association.is_player,
        "roles": [_role_summary(role) for role in association.roles.all()],
    }


def _stage_summary(stage, text=True):
    return {
        "id": stage.pk,
        "title": stage.title,
        "short_title": stage.short_title or None,
        "slug": stage.slug,
        "order": stage.order,
        "division": _ref(stage.division),
        "follows": _ref(stage.follows),
        "keep_ladder": stage.keep_ladder,
        "scale_group_points": stage.scale_group_points,
        "carry_ladder": stage.carry_ladder,
        "keep_mvp": stage.keep_mvp,
        **_scoreboard(stage, text),
        "pools": [_pool_summary(pool) for pool in stage.pools.order_by("order")],
    }


def _pool_summary(pool):
    return {
        "id": pool.pk,
        "title": pool.title,
        "short_title": pool.short_title or None,
        "slug": pool.slug,
        "order": pool.order,
        "carry_ladder": pool.carry_ladder,
        "teams": [_team_ref(team) for team in pool.teams.order_by("order")],
        "undecided_teams": [
            {"id": t.pk, "title": t.title} for t in pool.undecided_teams.all()
        ],
    }


def _referee_summary(referee):
    return {
        "id": referee.pk,
        "name": referee.person.get_full_name,
        "person_id": str(referee.person_id),
        "club": _ref(referee.club),
    }


def _stream_key_summary(key):
    return {
        "id": key.pk,
        "title": key.title,
        "youtube_stream_id": key.external_identifier,
        "stream_key": key.stream_key,
        "events": key.live_stream_events.count(),
    }


def _stream_event_summary(event):
    tzinfo = event.season.timezone or timezone.get_current_timezone()
    return {
        "id": event.pk,
        "title": event.title,
        "description": event.description or None,
        "start": (
            timezone.localtime(event.start, tzinfo).isoformat() if event.start else None
        ),
        "stop": (
            timezone.localtime(event.stop, tzinfo).isoformat() if event.stop else None
        ),
        "live_stream": event.live_stream,
        "stream_key": (
            {"id": event.stream_key.pk, "title": event.stream_key.title}
            if event.stream_key_id
            else None
        ),
        "youtube_broadcast_id": event.external_identifier,
        "video_url": event.video_url,
    }


class AdminToolset(CompetitionToolset):
    """
    Administration tools. Every public method is published as an MCP tool
    by ``build_admin_server``; the read-only tools of ``CompetitionToolset``
    are inherited, with administrator visibility (disabled competitions and
    seasons and draft divisions included).
    """

    # -- visibility: administrators see everything ------------------------

    def _visible_competitions(self):
        return Competition.objects.all()

    def _visible_seasons(self):
        return Season.objects.select_related("competition")

    def _visible_venues(self):
        return Venue.objects.select_related("season__competition")

    def _visible_divisions(self):
        return Division.objects.select_related("season__competition")

    def _visible_teams(self):
        return Team.objects.select_related("club", "division__season__competition")

    def _visible_stages(self):
        return Stage.objects.select_related("division__season__competition")

    def _visible_matches(self, annotated=True):
        manager = Match.objects if annotated else Match._base_manager
        return manager.all()

    def _season_q(self, path=""):
        return Q()

    def _division_q(self, path=""):
        # Draft divisions are visible to every administrator.
        return Q()

    # -- authorization -------------------------------------------------------

    def _staff(self):
        user = self._user()
        if (
            user is None
            or not getattr(user, "is_authenticated", False)
            or not user.is_active
            or not user.is_staff
        ):
            raise ToolError(
                "The competition administration tools require a signed-in staff user."
            )
        return user

    def _require(self, action, model, obj=None):
        """
        Require the ``action`` permission (``add``, ``change`` or ``delete``)
        on ``model``, globally or on ``obj`` through django-guardian, as the
        admin site's ``generic_edit`` and ``generic_delete`` do.
        """
        user = self._staff()
        perm = _perm(model, action)
        if user.has_perm(perm):
            return user
        if obj is not None and obj.pk is not None and user.has_perm(perm, obj):
            return user
        scope = "" if obj is None or obj.pk is None else f" for this {_label(model)}"
        raise ToolError(
            f"Permission denied: {action} {_label(model)} requires the {perm} "
            f"permission{scope}."
        )

    def _require_season_access(self, season):
        """Stream keys are secrets: seeing them requires change on the season."""
        self._require("change", Season, season)

    # -- lookups -------------------------------------------------------------

    def _get(self, queryset, pk, what=None):
        model = queryset.model
        try:
            return queryset.get(pk=pk)
        except (model.DoesNotExist, ValueError, TypeError, ValidationError):
            raise ToolError(
                f"{(what or _label(model)).capitalize()} {pk} was not found."
            )

    def _competition(self, pk):
        return self._get(Competition.objects.all(), pk)

    def _club(self, pk):
        return self._get(Club.objects.all(), pk)

    def _person(self, pk):
        return self._get(Person.objects.select_related("club"), pk)

    def _season(self, pk):
        return self._get(Season.objects.select_related("competition"), pk)

    def _venue(self, pk):
        return self._get(Venue.objects.select_related("season__competition"), pk)

    def _ground_obj(self, pk):
        return self._get(
            Ground.objects.select_related("venue__season__competition"), pk
        )

    def _division(self, pk):
        return self._get(Division.objects.select_related("season__competition"), pk)

    def _team(self, pk):
        return self._get(
            Team.objects.select_related("club", "division__season__competition"), pk
        )

    def _stage(self, pk):
        return self._get(
            Stage.objects.select_related("division__season__competition"), pk
        )

    def _pool(self, pk):
        return self._get(
            StageGroup.objects.select_related("stage__division__season__competition"),
            pk,
            "pool",
        )

    def _match(self, pk):
        return self._get(
            Match.objects.select_related(
                "stage__division__season__competition",
                "stage_group",
                "play_at",
                "home_team__club",
                "away_team__club",
            ),
            pk,
        )

    def _stream_event(self, season, pk):
        """An ad-hoc live stream event of the season."""
        return self._get(
            season.live_stream_events.select_related("season", "stream_key"), pk
        )

    def _place_obj(self, season, pk):
        """A venue of the season or one of its grounds."""
        place = self._get(
            Place.objects.filter(
                Q(venue__season=season) | Q(ground__venue__season=season)
            ).distinct(),
            pk,
            "venue or ground",
        )
        return place

    # -- forms ---------------------------------------------------------------

    def _bind(self, form_class, instance, changes, *form_args, **form_kwargs):
        """
        Bind ``form_class`` to ``instance`` with ``changes`` laid over the
        record's current values, so the form validates and saves exactly as
        a submission of the admin site's form would, without the caller
        having to repeat every field.

        A change whose value is ``None`` means "leave as is". A change to a
        field the form does not offer for this record (for example a pool
        for a stage that has none, or the slug for a user who is not a
        superuser) is refused rather than silently ignored.

        Titles, labels and names are plain text, escaped when they are
        rendered; some clients HTML-escape the arguments they relay
        ("Hit &amp; Run"), so entities in them are decoded first.
        """
        unbound = form_class(*form_args, instance=instance, **form_kwargs)
        data = {}
        for name, field in unbound.fields.items():
            self._put(data, name, field, unbound.get_initial_for_field(field, name))
        for name, value in changes.items():
            if value is None:
                continue
            if name in PLAIN_TEXT_FIELDS and isinstance(value, str):
                value = html.unescape(value)
            if name not in unbound.fields:
                raise ToolError(
                    f"{name} cannot be set for this {_label(instance._meta.model)}."
                )
            self._put(data, name, unbound.fields[name], value)
        return form_class(*form_args, data=data, instance=instance, **form_kwargs)

    @staticmethod
    def _put(data, name, field, value):
        """
        Place ``value`` in ``data`` the way the field's widget expects to
        read it back (as a rendered form would post it): a multi-widget
        (coordinates, points formula) and the split array widget (video
        links) read one key per part, and a choice field compares against
        its prepared value (a yes/no field posts "1" or "0").
        """
        widget = field.widget
        value = field.prepare_value(value)
        if isinstance(widget, MultiWidget):
            try:
                parts = widget.decompress(value)
            except Exception as exc:
                # The points formula widget parses the formula to split it.
                raise ToolError(f"Validation failed: {name}: {exc}")
            for suffix, part in zip(widget.widgets_names, parts):
                data[name + suffix] = part
        elif isinstance(widget, SplitArrayWidget):
            values = list(value or [])
            for index in range(widget.size):
                data[f"{name}_{index}"] = values[index] if index < len(values) else ""
        else:
            data[name] = value

    def _save(
        self, form_class, instance, changes, *form_args, pre_save=None, **form_kwargs
    ):
        """
        Validate and save ``instance`` through ``form_class`` (see ``_bind``).
        ``pre_save`` runs on the validated instance before it is written,
        the hook the admin site uses for its YouTube side effects.
        """
        form = self._bind(form_class, instance, changes, *form_args, **form_kwargs)
        self._validate(form)
        with transaction.atomic():
            if pre_save is not None:
                pre_save(form.instance)
            return form.save()

    @staticmethod
    def _validate(form):
        """
        Raise ``ToolError`` with the form's errors unless it is valid.

        When ``Model.clean()`` reports an error on a field the form does not
        offer (a match on a date since excluded, edited through the result
        or schedule form, whose ``date`` the model rejects) Django cannot
        attach the error to the form and raises ``ValueError`` instead; the
        model's own message is reported in that case.
        """
        try:
            valid = form.is_valid()
        except ValueError:
            try:
                form.instance.clean()
            except ValidationError as exc:
                raise ToolError("Validation failed: " + _validation_message(exc))
            raise
        if not valid:
            raise ToolError("Validation failed: " + _validation_message(form.errors))

    def _delete(self, action_label, instance):
        try:
            with transaction.atomic():
                instance.delete()
        except ProtectedError as exc:
            dependents = ", ".join(
                sorted({_label(o._meta.model) for o in exc.protected_objects})
            )
            raise ToolError(
                f"This {_label(instance._meta.model)} cannot be deleted while "
                f"other records depend on it: {dependents}."
            )
        return {"deleted": action_label}

    # -- YouTube -------------------------------------------------------------

    @staticmethod
    def _credentials(season):
        return bool(season.live_stream_client_id and season.live_stream_client_secret)

    def _youtube(self, season):
        if not self._credentials(season):
            raise ToolError(
                "YouTube credentials must be configured for this season before "
                "live streams can be managed."
            )
        if not season.youtube_ready:
            # The client details are saved, but nobody has completed the
            # authorisation that grants the refresh token.
            raise ToolError(str(YOUTUBE_NOT_AUTHORISED_MESSAGE))
        try:
            return season.youtube
        except RefreshError:
            raise ToolError(str(YOUTUBE_AUTH_EXPIRED_MESSAGE))

    @staticmethod
    def _youtube_call(request):
        try:
            return request.execute()
        except RefreshError:
            raise ToolError(str(YOUTUBE_AUTH_EXPIRED_MESSAGE))
        except HttpError as exc:
            raise ToolError(f"YouTube API error: {exc.reason}")

    def _youtube_delete(self, youtube, collection, external_identifier):
        """
        Destroy a resource on the platform; already gone is as good as
        destroyed (mirrors ``_confirm_youtube_destroyed`` in the admin).
        """
        try:
            getattr(youtube, collection)().delete(id=external_identifier).execute()
        except RefreshError:
            raise ToolError(str(YOUTUBE_AUTH_EXPIRED_MESSAGE))
        except HttpError as exc:
            if getattr(exc.resp, "status", None) != 404:
                raise ToolError(f"YouTube API error: {exc.reason}")
            logger.info("YouTube resource %r already deleted", external_identifier)
        else:
            logger.info("YouTube resource %r deleted", external_identifier)

    def _base_url(self):
        request = self.request
        if request is not None and hasattr(request, "build_absolute_uri"):
            return request.build_absolute_uri("/").rstrip("/")
        return None

    def _sync_match_live_stream(self, match):
        """
        Queue the broadcast synchronisation the admin's match edit view
        queues after saving: an existing broadcast always needs it (update
        or delete); a new one additionally needs a scheduled time.
        """
        season = match.stage.division.season
        if not season.youtube_ready:
            return False
        if not match.external_identifier:
            if not match.live_stream:
                return False
            if match.get_datetime(datetime.timezone.utc) is None:
                return False
        sync_live_stream.s(match.pk, base_url=self._base_url()).apply_async()
        return True

    def _sync_stream_event(self, event):
        """
        Queue the broadcast synchronisation the admin's live stream event
        view queues after saving (update, binding, thumbnail or removal).
        """
        if not event.season.youtube_ready:
            return False
        sync_live_stream_event.s(event.pk).apply_async()
        return True

    @staticmethod
    def _run_sync(task, *args, **kwargs):
        """
        Run a broadcast synchronisation task in the request rather than
        queueing it, so its outcome is reported in the tool result. A
        rejection by YouTube or an expired authorisation is reported as the
        error rather than logged and lost in the worker. The task itself
        locks the record's row, so a resync and a queued synchronisation of
        the same record are serialised rather than each creating a broadcast.
        """
        try:
            return task(*args, **kwargs)
        except RefreshError:
            raise ToolError(str(YOUTUBE_AUTH_EXPIRED_MESSAGE))
        except HttpError as exc:
            raise ToolError(f"YouTube API error: {exc.reason}")

    def _bulk_create(self, model, items, spec_class, create):
        """
        Create a ``model`` record from each of ``items`` (validated as
        ``spec_class``) with ``create``, in one transaction: every item is
        tried so that all the failures are reported together, and unless all
        of them succeed nothing is saved. Records are created in the order
        given, so each is ordered after those before it.
        """
        what = _label(model)
        plural = model._meta.verbose_name_plural
        self._require("add", model)
        if not items:
            raise ToolError(f"Give one or more {plural}.")
        if len(items) > MAX_BULK_CREATE:
            raise ToolError(f"Give at most {MAX_BULK_CREATE} {plural} at once.")
        specs = [
            _coerce(spec_class, item, f"{what} {index}")
            for index, item in enumerate(items)
        ]
        created, errors = [], []
        with transaction.atomic():
            for index, spec in enumerate(specs):
                try:
                    with transaction.atomic():
                        created.append(create(spec))
                except ToolError as exc:
                    title = f" ({spec.title})" if spec.title else ""
                    errors.append(f"{what} {index}{title}: {exc}")
            if errors:
                transaction.set_rollback(True)
        if errors:
            raise ToolError("Nothing was saved. " + " ".join(errors))
        return created

    # ======================================================================
    # Competitions
    # ======================================================================

    def list_competitions(self) -> dict[str, Any]:
        """
        Every competition, enabled or not, with its seasons (including
        disabled and completed ones) and whether live streaming and YouTube
        credentials are configured for each season. Each competition and
        season says only whether it has a scoreboard template
        (``has_scoreboard_template``) and an overlay template
        (``has_overlay_template``); the text is a whole page, so it is
        returned only for one record: read it with ``get_competition`` or
        ``get_season``.
        """
        self._staff()
        return {
            "competitions": [
                _competition_summary(c, text=False)
                for c in Competition.objects.prefetch_related("clubs").order_by("order")
            ]
        }

    def get_competition(self, competition_id: int) -> dict[str, Any]:
        """
        One competition, enabled or not, in full, as ``update_competition``
        returns it: its ``scoreboard_template``, ``overlay_template`` and
        clubs, and its seasons, each saying only whether it has a template
        (``has_scoreboard_template``, ``has_overlay_template``). Requires
        change permission on the competition, as ``update_competition`` does.
        """
        competition = self._competition(competition_id)
        self._require("change", Competition, competition)
        return {"competition": _competition_summary(competition)}

    @tool_annotations()
    def create_competition(
        self,
        title: str,
        short_title: str | None = None,
        enabled: bool = True,
        copy: str | None = None,
        club_ids: list[int] | None = None,
        upstream_url: str | None = None,
        scoreboard_template: str | None = None,
        overlay_template: str | None = None,
        slug: str | None = None,
    ) -> dict[str, Any]:
        """
        Create a competition (the top of the hierarchy, for example "European
        Championships"). ``club_ids`` restricts which clubs may enter teams;
        leave it empty for a competition without clubs. ``slug`` can only be
        set by a superuser; otherwise it is derived from the title.

        ``scoreboard_template`` is a whole page, a Django template, that
        draws the competition's scoreboards in place of the usual one; it
        must mark the part the live updates replace with ``{% board %}`` and
        ``{% endboard %}``, and is tried out before it is saved.
        ``overlay_template`` is a whole 1920x1080 frame, a Django template
        written the same way, laid over the live stream of a ground in place
        of the usual one.
        """
        self._require("add", Competition)
        competition = next_related_factory(Competition)
        competition = self._save(
            CompetitionForm,
            competition,
            {
                "title": title,
                "short_title": short_title,
                "enabled": enabled,
                "copy": copy,
                "clubs": club_ids,
                "upstream_url": upstream_url,
                "scoreboard_template": scoreboard_template,
                "overlay_template": overlay_template,
                "slug": slug,
            },
            user=self._user(),
        )
        return {"saved": True, "competition": _competition_summary(competition)}

    @tool_annotations(idempotent=True)
    def update_competition(
        self,
        competition_id: int,
        title: str | None = None,
        short_title: str | None = None,
        enabled: bool | None = None,
        copy: str | None = None,
        club_ids: list[int] | None = None,
        upstream_url: str | None = None,
        scoreboard_template: str | None = None,
        overlay_template: str | None = None,
        slug: str | None = None,
        slug_locked: bool | None = None,
    ) -> dict[str, Any]:
        """
        Change a competition. Only the arguments given are changed; ``club_ids``
        replaces the full list of clubs. ``scoreboard_template`` and
        ``overlay_template`` are those of ``create_competition``; an empty
        one goes back to the usual board or overlay.
        """
        competition = self._competition(competition_id)
        self._require("change", Competition, competition)
        competition = self._save(
            CompetitionForm,
            competition,
            {
                "title": title,
                "short_title": short_title,
                "enabled": enabled,
                "copy": copy,
                "clubs": club_ids,
                "upstream_url": upstream_url,
                "scoreboard_template": scoreboard_template,
                "overlay_template": overlay_template,
                "slug": slug,
                "slug_locked": slug_locked,
            },
            user=self._user(),
        )
        return {"saved": True, "competition": _competition_summary(competition)}

    @tool_annotations(destructive=True)
    def delete_competition(self, competition_id: int) -> dict[str, Any]:
        """
        Delete a competition. Refused while it still has seasons.
        """
        competition = self._competition(competition_id)
        self._require("delete", Competition, competition)
        return self._delete(f"competition {competition.title}", competition)

    # ======================================================================
    # Clubs
    # ======================================================================

    def list_clubs(
        self,
        query: str | None = None,
        competition_id: int | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """
        The clubs, narrowed by a name ``query`` (every word must appear in
        the title) and/or to those of a competition, with the competitions
        each is linked to. A team's club is one of its competition's clubs,
        and a person belongs to a club.
        """
        self._staff()
        limit = _clamp(limit, 100, MAX_LIMIT)
        offset = max(offset, 0)
        clubs = Club.objects.select_related("primary").prefetch_related("competitions")
        if competition_id is not None:
            clubs = clubs.filter(competitions=self._competition(competition_id))
        if query:
            clubs = clubs.filter(_words_query(query, ["title"]))
        return {
            "total": clubs.count(),
            "offset": offset,
            "clubs": [_club_summary(c) for c in clubs[offset : offset + limit]],
        }

    @tool_annotations()
    def create_club(
        self,
        title: str,
        short_title: str | None = None,
        abbreviation: str | None = None,
        email: str | None = None,
        website: str | None = None,
        twitter: str | None = None,
        facebook: str | None = None,
        youtube: str | None = None,
        competition_ids: list[int] | None = None,
        slug_locked: bool = False,
        slug: str | None = None,
    ) -> dict[str, Any]:
        """
        Create a club. ``abbreviation`` is up to 3 letters, for scoreboards.
        ``competition_ids`` links the new club to competitions in the same
        call (as ``link_competition_clubs`` does), so it can be given to
        their teams straight away with ``update_team``. The club's address
        (slug) is derived from its title unless ``slug_locked`` with a
        ``slug``; two clubs cannot share one.
        """
        self._require("add", Club)
        competitions = [self._competition(pk) for pk in competition_ids or []]
        for competition in competitions:
            self._require("change", Competition, competition)
        with transaction.atomic():
            club = self._save(
                ClubEditForm,
                Club(),
                {
                    "title": title,
                    "short_title": short_title,
                    "abbreviation": abbreviation,
                    "email": email,
                    "website": website,
                    "twitter": twitter,
                    "facebook": facebook,
                    "youtube": youtube,
                    # The form asks for a slug; the model replaces it with
                    # the title's unless it is locked.
                    "slug": slug or slugify(html.unescape(title)),
                    "slug_locked": slug_locked,
                },
            )
            for competition in competitions:
                self._set_competition_clubs(competition, add=[club])
        return {"saved": True, "club": _club_summary(club)}

    @tool_annotations(idempotent=True)
    def update_club(
        self,
        club_id: int,
        title: str | None = None,
        short_title: str | None = None,
        abbreviation: str | None = None,
        email: str | None = None,
        website: str | None = None,
        twitter: str | None = None,
        facebook: str | None = None,
        youtube: str | None = None,
        status: ClubStatusName | None = None,
        primary_person_uuid: str | None = None,
        primary_position: str | None = None,
        slug: str | None = None,
        slug_locked: bool | None = None,
    ) -> dict[str, Any]:
        """
        Change a club. Only the arguments given are changed. The primary
        contact (``primary_person_uuid``) is one of the club's own people.
        Use ``link_competition_clubs`` / ``unlink_competition_clubs`` to
        change which competitions the club is in.
        """
        club = self._club(club_id)
        self._require("change", Club, club)
        club = self._save(
            ClubEditForm,
            club,
            {
                "title": title,
                "short_title": short_title,
                "abbreviation": abbreviation,
                "email": email,
                "website": website,
                "twitter": twitter,
                "facebook": facebook,
                "youtube": youtube,
                "status": status,
                "primary": primary_person_uuid,
                "primary_position": primary_position,
                "slug": slug,
                "slug_locked": slug_locked,
            },
        )
        return {"saved": True, "club": _club_summary(club)}

    def _set_competition_clubs(self, competition, add=(), remove=()):
        """
        Add clubs to and remove clubs from a competition through
        ``CompetitionForm``, leaving its other clubs as they are.
        """
        clubs = [club for club in competition.clubs.all() if club not in remove]
        clubs += [club for club in add if club not in clubs]
        return self._save(
            CompetitionForm,
            competition,
            {"clubs": [club.pk for club in clubs]},
            user=self._user(),
        )

    @tool_annotations(idempotent=True)
    def link_competition_clubs(
        self, competition_id: int, club_ids: list[int]
    ) -> dict[str, Any]:
        """
        Add clubs to a competition's clubs, leaving those already linked as
        they are (``update_competition(club_ids=…)`` replaces the full
        list). A team can only be given a club that is linked to its
        competition, so link the club before ``update_team(club_id=…)``.
        """
        competition = self._competition(competition_id)
        self._require("change", Competition, competition)
        clubs = [self._club(pk) for pk in club_ids]
        if not clubs:
            raise ToolError("Give one or more clubs to link.")
        linked = set(competition.clubs.all())
        competition = self._set_competition_clubs(competition, add=clubs)
        return {
            "saved": True,
            "linked": [_ref(club) for club in clubs if club not in linked],
            "already_linked": [_ref(club) for club in clubs if club in linked],
            "competition": _competition_summary(competition, seasons=False),
        }

    @tool_annotations(destructive=True, idempotent=True)
    def unlink_competition_clubs(
        self, competition_id: int, club_ids: list[int]
    ) -> dict[str, Any]:
        """
        Remove clubs from a competition's clubs, leaving the others linked.
        The clubs, their people and the teams they have entered are kept;
        the clubs are only no longer offered to the competition's teams.
        """
        competition = self._competition(competition_id)
        self._require("change", Competition, competition)
        clubs = [self._club(pk) for pk in club_ids]
        if not clubs:
            raise ToolError("Give one or more clubs to unlink.")
        linked = set(competition.clubs.all())
        competition = self._set_competition_clubs(competition, remove=clubs)
        return {
            "saved": True,
            "unlinked": [_ref(club) for club in clubs if club in linked],
            "not_linked": [_ref(club) for club in clubs if club not in linked],
            "competition": _competition_summary(competition, seasons=False),
        }

    def _check_team_club(self, division, club_id):
        """
        A team's club is one of its competition's clubs (``TeamForm`` only
        offers those); say how to make it one rather than leave the caller
        with "select a valid choice".
        """
        if club_id is None:
            return
        competition = division.season.competition
        if competition.clubs.filter(pk=club_id).exists():
            return
        club = self._club(club_id)
        raise ToolError(
            f"{club.title} is not one of the clubs of {competition.title}. Link "
            f"it first: link_competition_clubs(competition_id={competition.pk}, "
            f"club_ids=[{club.pk}])."
        )

    # ======================================================================
    # Team roles
    # ======================================================================

    def list_team_roles(self, competition_id: int) -> dict[str, Any]:
        """
        The roles a competition's teams can give their people (Captain,
        Coach, Manager, ...), with the identifiers ``set_team_squad`` takes
        as ``role_ids``.
        """
        self._staff()
        competition = self._competition(competition_id)
        return {
            "competition": _ref(competition),
            "team_roles": [_role_summary(r) for r in competition.team_roles.all()],
        }

    @tool_annotations()
    def create_team_role(self, competition_id: int, name: str) -> dict[str, Any]:
        """
        Add a role to those a competition's teams can give their people, for
        example "Captain", "Coach" or "Manager".
        """
        competition = self._competition(competition_id)
        self._require("add", TeamRole)
        role = self._save(
            TeamRoleForm, TeamRole(competition=competition), {"name": name}
        )
        return {"saved": True, "team_role": _role_summary(role)}

    # ======================================================================
    # People
    # ======================================================================

    @sensitive_arguments("query")
    def list_people(
        self,
        club_id: int | None = None,
        team_id: int | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """
        The people of a club (``club_id``), of a team's squad (``team_id``)
        and/or matching a name ``query`` (every word must appear in the
        first or last name), in last name order. At least one filter is
        required. ``uuid`` identifies a person to ``update_person``,
        ``delete_person`` and ``set_team_squad``.

        People's contact details are personal: as on the admin site, seeing
        them takes ``competition.change_person``, or ``change_club`` for the
        club when ``club_id`` is given. ``get_team`` lists a squad by name
        for any administrator.
        """
        user = self._staff()
        if club_id is None and team_id is None and not query:
            raise ToolError("Provide at least one of club_id, team_id or query.")
        limit = _clamp(limit, 50, MAX_LIMIT)
        offset = max(offset, 0)
        people = Person.objects.select_related("club")
        club = None if club_id is None else self._club(club_id)
        if club is None:
            self._require("change", Person)
        elif not user.has_perm(_perm(Person, "change")):
            # The club's own page lists its people.
            self._require("change", Club, club)
        if club is not None:
            people = people.filter(club=club)
        if team_id is not None:
            people = people.filter(teamassociation__team=self._team(team_id))
        if query:
            people = people.filter(_words_query(query, ["first_name", "last_name"]))
        return {
            "total": people.count(),
            "offset": offset,
            "people": [_person_summary(p) for p in people[offset : offset + limit]],
        }

    @tool_annotations()
    @sensitive_arguments("people")
    def create_people(self, people: list[PersonSpec]) -> dict[str, Any]:
        """
        Add several people in one call (up to 50), each to the club named by
        its ``club_id``. Each item takes ``first_name``, ``last_name`` and
        ``gender`` ("M", "F" or "X"), and optionally ``date_of_birth``,
        ``email``, ``home_phone``, ``work_phone`` and ``mobile_phone``. All
        of them are saved or, if any is refused, none; the error then names
        every item that failed and why.

        A person belongs to one club, and only the people of a team's club
        can be in its squad. To add new people straight to a team, give
        them to ``set_team_squad`` instead.

        Example: ``people=[{"club_id": 3, "first_name": "Alice", "last_name":
        "Walker", "gender": "F"}, {"club_id": 3, "first_name": "Ben",
        "last_name": "Young", "gender": "M", "date_of_birth": "1994-02-11"}]``.
        """
        created = self._bulk_create(
            Person,
            people,
            PersonSpec,
            lambda spec: self._create_person(**spec.model_dump()),
        )
        return {"saved": True, "people": [_person_summary(p) for p in created]}

    def _create_person(self, club_id, **changes):
        club = self._club(club_id)
        self._require("add", Person)
        return self._save(PersonEditForm, Person(club=club), changes)

    @tool_annotations(idempotent=True)
    @sensitive_arguments(
        "first_name",
        "last_name",
        "date_of_birth",
        "email",
        "home_phone",
        "work_phone",
        "mobile_phone",
    )
    def update_person(
        self,
        person_uuid: str,
        first_name: str | None = None,
        last_name: str | None = None,
        gender: Gender | None = None,
        date_of_birth: datetime.date | None = None,
        email: str | None = None,
        home_phone: str | None = None,
        work_phone: str | None = None,
        mobile_phone: str | None = None,
    ) -> dict[str, Any]:
        """
        Change a person. Only the arguments given are changed. Their club is
        changed from the admin site (a transfer), and their number and roles
        in a team with ``set_team_squad``.
        """
        person = self._person(person_uuid)
        self._require("change", Person, person)
        person = self._save(
            PersonEditForm,
            person,
            {
                "first_name": first_name,
                "last_name": last_name,
                "gender": gender,
                "date_of_birth": date_of_birth,
                "email": email,
                "home_phone": home_phone,
                "work_phone": work_phone,
                "mobile_phone": mobile_phone,
            },
        )
        return {"saved": True, "person": _person_summary(person)}

    @tool_annotations(destructive=True)
    def delete_person(self, person_uuid: str) -> dict[str, Any]:
        """
        Delete a person. Refused, as the admin site refuses it, for a person
        who has statistics recorded or is in a team of a season that has
        started, and while they are still in a team, an official of a club
        or a referee (``remove_team_member`` takes them out of a team).
        """
        person = self._person(person_uuid)
        self._require("delete", Person, person)
        if not person.can_delete:
            raise ToolError(
                f"{person.get_full_name} cannot be deleted: they have statistics "
                "recorded, or are in a team of a season that has started."
            )
        return self._delete(f"person {person.get_full_name}", person)

    # ======================================================================
    # Seasons
    # ======================================================================

    def get_season(self, season_id: int) -> dict[str, Any]:
        """
        Describe one season (event): its divisions with their stages and
        pools, the venues and grounds it is played at, the span of match
        dates, and how many matches are scheduled, completed, still to come
        and live streamed.

        Use the division, stage, pool and venue identifiers it returns to
        filter ``list_matches``, ``count_matches`` and ``get_ladder``.

        The scoreboard settings are included: the season's
        ``scoreboard_template`` and ``overlay_template``, each division's
        and stage's timing (on a stage ``null`` is the division's) and
        ``has_scoreboard_template`` and ``has_overlay_template``, whether it
        has a template of its own (read the text with ``get_division`` or
        ``get_stage``), and each venue's ``scoreboard_auto_start``.
        """
        self._staff()
        res = super().get_season(season_id)
        if "error" in res:
            return res
        season = self._season(season_id)
        res.update(_templates(season))
        divisions = season.divisions.prefetch_related("stages").in_bulk()
        for division in res["divisions"]:
            owner = divisions[division["id"]]
            division.update(_scoreboard(owner, text=False))
            stages = {stage.pk: stage for stage in owner.stages.all()}
            for stage in division["stages"]:
                stage.update(_scoreboard(stages[stage["id"]], text=False))
        venues = season.venues.in_bulk()
        for venue in res["venues"]:
            venue["scoreboard_auto_start"] = venues[venue["id"]].scoreboard_auto_start
        return res

    @tool_annotations()
    def create_season(
        self,
        competition_id: int,
        title: str,
        short_title: str | None = None,
        timezone: str | None = None,
        start_date: datetime.date | None = None,
        mode: SeasonMode = "season",
        enabled: bool = True,
        hashtag: str | None = None,
        statistics: bool = True,
        live_stream: bool = False,
        live_stream_privacy: LiveStreamPrivacyName | None = None,
        copy: str | None = None,
        upstream_url: str | None = None,
        scoreboard_template: str | None = None,
        overlay_template: str | None = None,
        slug: str | None = None,
    ) -> dict[str, Any]:
        """
        Create a season (one edition of a competition, for example "2026").
        ``timezone`` is an IANA name such as "Europe/Amsterdam" and is used for
        kick-off times unless a venue has its own. ``mode`` is "season" for
        a weekly competition or "tournament" for an event played over
        consecutive days. ``start_date`` prevents matches being scheduled
        earlier. Live streaming also needs YouTube credentials
        (``update_season``) and authorisation from the admin site.
        ``scoreboard_template`` draws the season's scoreboards, and
        ``overlay_template`` its live stream overlays, in place of the
        competition's (see ``create_competition``).
        """
        competition = self._competition(competition_id)
        self._require("add", Season)
        season = next_related_factory(Season, competition)
        season = self._save(
            SeasonForm,
            season,
            {
                "title": title,
                "short_title": short_title,
                "timezone": timezone,
                "start_date": start_date,
                "mode": SEASON_MODES[mode],
                "enabled": enabled,
                "hashtag": hashtag,
                "statistics": statistics,
                "live_stream": live_stream,
                "live_stream_privacy": live_stream_privacy,
                "copy": copy,
                "upstream_url": upstream_url,
                "scoreboard_template": scoreboard_template,
                "overlay_template": overlay_template,
                "slug": slug,
            },
            user=self._user(),
        )
        return {"saved": True, "season": _season_summary(season)}

    @tool_annotations(idempotent=True)
    @sensitive_arguments("live_stream_client_secret")
    def update_season(
        self,
        season_id: int,
        title: str | None = None,
        short_title: str | None = None,
        timezone: str | None = None,
        start_date: datetime.date | None = None,
        mode: SeasonMode | None = None,
        enabled: bool | None = None,
        complete: bool | None = None,
        hashtag: str | None = None,
        statistics: bool | None = None,
        live_stream: bool | None = None,
        live_stream_privacy: LiveStreamPrivacyName | None = None,
        live_stream_project_id: str | None = None,
        live_stream_client_id: str | None = None,
        live_stream_client_secret: str | None = None,
        copy: str | None = None,
        upstream_url: str | None = None,
        scoreboard_template: str | None = None,
        overlay_template: str | None = None,
        slug: str | None = None,
        slug_locked: bool | None = None,
    ) -> dict[str, Any]:
        """
        Change a season. Only the arguments given are changed. Marking a
        season ``complete`` stops it appearing as needing results. The
        YouTube project, client id and client secret enable live stream
        management once the season has been authorised with YouTube from
        the admin site. An empty ``scoreboard_template`` or
        ``overlay_template`` goes back to the competition's.
        """
        season = self._season(season_id)
        self._require("change", Season, season)
        season = self._save(
            SeasonForm,
            season,
            {
                "title": title,
                "short_title": short_title,
                "timezone": timezone,
                "start_date": start_date,
                "mode": None if mode is None else SEASON_MODES[mode],
                "enabled": enabled,
                "complete": complete,
                "hashtag": hashtag,
                "statistics": statistics,
                "live_stream": live_stream,
                "live_stream_privacy": live_stream_privacy,
                "live_stream_project_id": live_stream_project_id,
                "live_stream_client_id": live_stream_client_id,
                "live_stream_client_secret": live_stream_client_secret,
                "copy": copy,
                "upstream_url": upstream_url,
                "scoreboard_template": scoreboard_template,
                "overlay_template": overlay_template,
                "slug": slug,
                "slug_locked": slug_locked,
            },
            user=self._user(),
        )
        return {"saved": True, "season": _season_summary(season)}

    @tool_annotations(destructive=True)
    def delete_season(self, season_id: int) -> dict[str, Any]:
        """
        Delete a season. Refused while it still has divisions, venues or
        referees.
        """
        season = self._season(season_id)
        self._require("delete", Season, season)
        return self._delete(f"season {season.competition.title} {season.title}", season)

    # ======================================================================
    # Venues and grounds
    # ======================================================================

    def list_venues(self, season_id: int) -> dict[str, Any]:
        """
        The venues of a season with their grounds (fields, courts), time
        zones and coordinates. Use the identifiers with ``reschedule_match``
        (a match is played at a venue or at one of its grounds).
        """
        self._staff()
        season = self._season(season_id)
        return {
            "season": _ref(season),
            "venues": [
                _venue_summary(venue)
                for venue in season.venues.prefetch_related("grounds").order_by("order")
            ],
        }

    @tool_annotations()
    def create_venue(
        self,
        season_id: int,
        title: str,
        short_title: str | None = None,
        abbreviation: str | None = None,
        timezone: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        zoom: int | None = None,
        scoreboard_auto_start: bool = True,
        slug: str | None = None,
    ) -> dict[str, Any]:
        """
        Create a venue in a season. ``latitude``, ``longitude`` and map
        ``zoom`` (1-20) locate it and are required; the time zone defaults to
        the season's. ``scoreboard_auto_start`` starts the clock of each
        scoreboard at the venue at the match's scheduled time; false leaves
        the scorer to start each clock by hand.
        """
        season = self._season(season_id)
        self._require("add", Venue)
        venue = next_related_factory(Venue, season)
        venue.timezone = season.timezone
        venue = self._save(
            VenueForm,
            venue,
            {
                "title": title,
                "short_title": short_title,
                "abbreviation": abbreviation,
                "timezone": timezone,
                "latlng": self._latlng(venue, latitude, longitude, zoom),
                "scoreboard_auto_start": scoreboard_auto_start,
                "slug": slug,
            },
            user=self._user(),
        )
        return {"saved": True, "venue": _venue_summary(venue)}

    @tool_annotations(idempotent=True)
    def update_venue(
        self,
        venue_id: int,
        title: str | None = None,
        short_title: str | None = None,
        abbreviation: str | None = None,
        timezone: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        zoom: int | None = None,
        scoreboard_auto_start: bool | None = None,
        slug: str | None = None,
        slug_locked: bool | None = None,
    ) -> dict[str, Any]:
        """
        Change a venue. Only the arguments given are changed. Changing the
        time zone recomputes the kick-off instant of its matches.
        ``scoreboard_auto_start`` is that of ``create_venue``.
        """
        venue = self._venue(venue_id)
        self._require("change", Venue, venue)
        venue = self._save(
            VenueForm,
            venue,
            {
                "title": title,
                "short_title": short_title,
                "abbreviation": abbreviation,
                "timezone": timezone,
                "latlng": self._latlng(venue, latitude, longitude, zoom),
                "scoreboard_auto_start": scoreboard_auto_start,
                "slug": slug,
                "slug_locked": slug_locked,
            },
            user=self._user(),
        )
        return {"saved": True, "venue": _venue_summary(venue)}

    @tool_annotations(destructive=True)
    def delete_venue(self, venue_id: int) -> dict[str, Any]:
        """
        Delete a venue. Refused while it still has grounds or matches.
        """
        venue = self._venue(venue_id)
        self._require("delete", Venue, venue)
        return self._delete(f"venue {venue.title}", venue)

    @staticmethod
    def _latlng(place, latitude, longitude, zoom):
        if latitude is None and longitude is None and zoom is None:
            return None
        current = (place.latlng or "").split(",") + ["", "", ""]
        parts = [
            current[0] if latitude is None else str(latitude),
            current[1] if longitude is None else str(longitude),
            current[2] if zoom is None else str(zoom),
        ]
        if not all(parts):
            raise ToolError("Give latitude, longitude and zoom together.")
        return ",".join(parts)

    @tool_annotations(open_world=True)
    def create_ground(
        self,
        venue_id: int,
        title: str,
        short_title: str | None = None,
        abbreviation: str | None = None,
        timezone: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        zoom: int | None = None,
        live_stream: bool = False,
        slug: str | None = None,
    ) -> dict[str, Any]:
        """
        Create a ground (field, court, pitch) at a venue. It inherits the
        venue's time zone and coordinates unless given. ``live_stream`` marks
        it as a camera position, which in a live streamed season creates its
        YouTube stream and key straight away (as ``enable_ground_live_stream``
        does).
        """
        ground = self._create_ground(
            venue_id,
            title=title,
            short_title=short_title,
            abbreviation=abbreviation,
            timezone=timezone,
            latitude=latitude,
            longitude=longitude,
            zoom=zoom,
            live_stream=live_stream,
            slug=slug,
        )
        return {"saved": True, "ground": _ground_summary(ground, keys=True)}

    @tool_annotations()
    def create_grounds(
        self, grounds: list[GroundSpec], verbose: bool = False
    ) -> dict[str, Any]:
        """
        Create several grounds in one call (up to 50), each after the
        grounds already at its venue, in the order given. Each item takes
        the arguments of ``create_ground``, including its ``venue_id``,
        except ``live_stream``: make a camera position of a ground with
        ``enable_ground_live_stream`` afterwards. All of them are saved or,
        if any is refused, none; the error then names every item that
        failed and why.

        ``verbose=false`` returns each ground's id, title and slug;
        ``verbose=true`` the full record, as ``create_ground`` does.

        Example: ``grounds=[{"venue_id": 5, "title": "Field 1"}, {"venue_id":
        5, "title": "Field 2"}]``.
        """
        created = self._bulk_create(
            Ground,
            grounds,
            GroundSpec,
            lambda spec: self._create_ground(**spec.model_dump()),
        )
        if verbose:
            return {
                "saved": True,
                "grounds": [_ground_summary(g, keys=True) for g in created],
            }
        return {"saved": True, "grounds": [_ref(g) for g in created]}

    def _create_ground(self, venue_id, latitude, longitude, zoom, **changes):
        venue = self._venue(venue_id)
        self._require("add", Ground)
        ground = next_related_factory(Ground, venue, "venue")
        ground.timezone = venue.timezone
        ground.latlng = venue.latlng
        changes["latlng"] = self._latlng(ground, latitude, longitude, zoom)
        return self._save_ground(ground, changes)

    @tool_annotations(idempotent=True, open_world=True)
    def update_ground(
        self,
        ground_id: int,
        title: str | None = None,
        short_title: str | None = None,
        abbreviation: str | None = None,
        timezone: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        zoom: int | None = None,
        slug: str | None = None,
        slug_locked: bool | None = None,
    ) -> dict[str, Any]:
        """
        Change a ground. Only the arguments given are changed; in a live
        streamed season the title of its YouTube stream is updated too. Use
        ``enable_ground_live_stream`` / ``disable_ground_live_stream`` to
        change whether it is streamed.
        """
        ground = self._ground_obj(ground_id)
        self._require("change", Ground, ground)
        ground = self._save_ground(
            ground,
            {
                "title": title,
                "short_title": short_title,
                "abbreviation": abbreviation,
                "timezone": timezone,
                "latlng": self._latlng(ground, latitude, longitude, zoom),
                "slug": slug,
                "slug_locked": slug_locked,
            },
        )
        return {"saved": True, "ground": _ground_summary(ground, keys=True)}

    @tool_annotations(destructive=True)
    def delete_ground(self, ground_id: int) -> dict[str, Any]:
        """
        Delete a ground. Refused while matches are scheduled on it.
        """
        ground = self._ground_obj(ground_id)
        self._require("delete", Ground, ground)
        return self._delete(f"ground {ground.title}", ground)

    def _save_ground(self, ground, changes):
        """
        Save a ground through ``GroundForm`` with the YouTube ``liveStream``
        kept in step, as the admin's ``edit_ground`` does when the season is
        live streamed: a streamed ground gets a stream (and its key) created
        or its title updated, a ground no longer streamed has its stream
        removed.
        """
        season = ground.venue.season
        if not season.live_stream and not changes.get("live_stream"):
            # The form only offers the flag in a live streamed season.
            changes.pop("live_stream", None)

        def pre_save(obj):
            if not season.live_stream:
                return
            if obj.external_identifier and not obj.live_stream:
                youtube = self._youtube(season)
                self._youtube_delete(youtube, "liveStreams", obj.external_identifier)
                obj.external_identifier = None
                obj.stream_key = None
                return
            if not (obj.external_identifier or obj.live_stream):
                return
            youtube = self._youtube(season)
            body = _stream_body(season, obj.title)
            if obj.external_identifier:
                body["id"] = obj.external_identifier
                stream = self._youtube_call(
                    youtube.liveStreams().update(part="snippet,cdn", body=body)
                )
                logger.info("YouTube stream %(id)r updated", stream)
            else:
                stream = self._youtube_call(
                    youtube.liveStreams().insert(part="snippet,cdn", body=body)
                )
                obj.external_identifier = stream["id"]
                logger.info("YouTube stream %(id)r inserted", stream)
            obj.stream_key = stream["cdn"]["ingestionInfo"]["streamName"]

        return self._save(
            GroundForm, ground, changes, pre_save=pre_save, user=self._user()
        )

    # ======================================================================
    # Divisions
    # ======================================================================

    @tool_annotations()
    def create_division(
        self,
        season_id: int,
        title: str,
        short_title: str | None = None,
        draft: bool = False,
        points_formula: str | None = None,
        bonus_points_formula: str | None = None,
        forfeit_for_score: int | None = None,
        forfeit_against_score: int | None = None,
        include_forfeits_in_played: bool = True,
        games_per_day: int | None = None,
        periods: int | None = None,
        period_minutes: int | None = None,
        break_minutes: int | None = None,
        half_time_minutes: int | None = None,
        period_name: str | None = None,
        scoreboard_template: str | None = None,
        overlay_template: str | None = None,
        color: str | None = None,
        copy: str | None = None,
        slug: str | None = None,
    ) -> dict[str, Any]:
        """
        Create a division (a category contested in a season, for example
        "Men's Open"). ``draft`` hides it from the public site. The ladder
        ``points_formula`` is written with the identifiers win, draw, loss,
        bye, forfeit_for and forfeit_against, for example
        "3*win + 2*draw + 1*loss"; ``games_per_day`` only applies to
        tournament seasons.

        The scoreboard clock of its matches counts ``periods`` (2 unless
        given) of ``period_minutes`` with ``break_minutes`` (0 unless given)
        between them; ``half_time_minutes`` is the break in the middle of a
        match with an even number of periods, where it is longer than the
        others (netball: 4 periods of 15, breaks of 4, half time of 12).
        Without ``period_minutes`` the board shows the score and no clock.
        ``period_name`` is what a period is called ("Chukka"); empty, it is
        named from the number of periods. ``scoreboard_template`` draws the
        division's boards, and ``overlay_template`` its live stream
        overlays, in place of the season's (see ``create_competition``).
        """
        division = self._create_division(
            season_id,
            title=title,
            short_title=short_title,
            draft=draft,
            points_formula=points_formula,
            bonus_points_formula=bonus_points_formula,
            forfeit_for_score=forfeit_for_score,
            forfeit_against_score=forfeit_against_score,
            include_forfeits_in_played=include_forfeits_in_played,
            games_per_day=games_per_day,
            periods=periods,
            period_minutes=period_minutes,
            break_minutes=break_minutes,
            half_time_minutes=half_time_minutes,
            period_name=period_name,
            scoreboard_template=scoreboard_template,
            overlay_template=overlay_template,
            color=color,
            copy=copy,
            slug=slug,
        )
        return {"saved": True, "division": _division_summary(division)}

    @tool_annotations()
    def create_divisions(
        self, divisions: list[DivisionSpec], verbose: bool = False
    ) -> dict[str, Any]:
        """
        Create several divisions in one call (up to 50), each after the
        divisions already in its season, in the order given. Each item takes
        the arguments of ``create_division``, including its ``season_id``.
        All of them are saved or, if any is refused, none; the error then
        names every item that failed and why.

        ``verbose=false`` returns each division's id, title and slug;
        ``verbose=true`` the full record, as ``create_division`` does, but
        with ``has_scoreboard_template`` and ``has_overlay_template`` in
        place of the templates' text.

        Example: ``divisions=[{"season_id": 4, "title": "Men's Open",
        "points_formula": "3*win + 2*draw + 1*loss", "forfeit_for_score": 5,
        "forfeit_against_score": 0}, {"season_id": 4, "title": "Women's Open",
        "points_formula": "3*win + 2*draw + 1*loss", "forfeit_for_score": 5,
        "forfeit_against_score": 0}]``.
        """
        created = self._bulk_create(
            Division,
            divisions,
            DivisionSpec,
            lambda spec: self._create_division(**spec.model_dump(by_alias=True)),
        )
        return {
            "saved": True,
            "divisions": [
                _division_summary(d, text=False) if verbose else _ref(d)
                for d in created
            ],
        }

    def _create_division(self, season_id, **changes):
        season = self._season(season_id)
        self._require("add", Division)
        division = next_related_factory(Division, season)
        return self._save(DivisionForm, division, changes, user=self._user())

    @tool_annotations(idempotent=True)
    def update_division(
        self,
        division_id: int,
        title: str | None = None,
        short_title: str | None = None,
        draft: bool | None = None,
        points_formula: str | None = None,
        bonus_points_formula: str | None = None,
        forfeit_for_score: int | None = None,
        forfeit_against_score: int | None = None,
        include_forfeits_in_played: bool | None = None,
        games_per_day: int | None = None,
        periods: int | None = None,
        period_minutes: int | None = None,
        break_minutes: int | None = None,
        half_time_minutes: int | None = None,
        period_name: str | None = None,
        scoreboard_template: str | None = None,
        overlay_template: str | None = None,
        clear_period_minutes: bool = False,
        clear_half_time_minutes: bool = False,
        color: str | None = None,
        copy: str | None = None,
        slug: str | None = None,
        slug_locked: bool | None = None,
    ) -> dict[str, Any]:
        """
        Change a division. Only the arguments given are changed. Changing the
        points formula recalculates every ladder of the division.

        The scoreboard arguments are those of ``create_division``.
        ``clear_period_minutes`` takes the clock off its boards and
        ``clear_half_time_minutes`` makes half time as long as the other
        breaks; ``period_name=""``, ``scoreboard_template=""`` and
        ``overlay_template=""`` go back to the usual name, board and overlay.
        """
        division = self._division(division_id)
        self._require("change", Division, division)
        division = self._save(
            DivisionForm,
            division,
            {
                "title": title,
                "short_title": short_title,
                "draft": draft,
                "points_formula": points_formula,
                "bonus_points_formula": bonus_points_formula,
                "forfeit_for_score": forfeit_for_score,
                "forfeit_against_score": forfeit_against_score,
                "include_forfeits_in_played": include_forfeits_in_played,
                "games_per_day": games_per_day,
                "periods": periods,
                "period_minutes": _clearable(
                    "period_minutes", period_minutes, clear_period_minutes
                ),
                "break_minutes": break_minutes,
                "half_time_minutes": _clearable(
                    "half_time_minutes", half_time_minutes, clear_half_time_minutes
                ),
                "period_name": period_name,
                "scoreboard_template": scoreboard_template,
                "overlay_template": overlay_template,
                "color": color,
                "copy": copy,
                "slug": slug,
                "slug_locked": slug_locked,
            },
            user=self._user(),
        )
        return {"saved": True, "division": _division_summary(division)}

    def get_division(self, division_id: int) -> dict[str, Any]:
        """
        One division, draft or not, in full, as ``update_division`` returns
        it: its ladder settings, scoreboard timing, ``scoreboard_template``
        and ``overlay_template``, and its stages, each saying only whether it
        has a template (``has_scoreboard_template``,
        ``has_overlay_template``). Requires change permission on the
        division, as ``update_division`` does.
        """
        division = self._division(division_id)
        self._require("change", Division, division)
        return {"division": _division_summary(division)}

    @tool_annotations(destructive=True)
    def delete_division(self, division_id: int) -> dict[str, Any]:
        """
        Delete a division. Refused while it still has teams or stages.
        """
        division = self._division(division_id)
        self._require("delete", Division, division)
        return self._delete(f"division {division.title}", division)

    # ======================================================================
    # Teams
    # ======================================================================

    @tool_annotations()
    def create_team(
        self,
        division_id: int,
        title: str | None = None,
        club_id: int | None = None,
        short_title: str | None = None,
        abbreviation: str | None = None,
        copy: str | None = None,
        timeslots_after: datetime.time | None = None,
        timeslots_before: datetime.time | None = None,
        team_clash_ids: list[int] | None = None,
        slug: str | None = None,
        verbose: bool = True,
    ) -> dict[str, Any]:
        """
        Enter a team in a division. In a competition with clubs the team
        belongs to ``club_id`` (one of the competition's clubs, see
        ``link_competition_clubs``) and its title defaults to the club's;
        otherwise ``title`` is required. The title
        is stored as plain text ("Hit & Run"). ``abbreviation`` is up to 3
        letters for scoreboards, stored upper case; it is shown ahead of the
        club's, which keeps its meaning everywhere else. ``timeslots_after`` /
        ``timeslots_before`` (weekly seasons only) record when the team can
        play and ``team_clash_ids`` the teams in other divisions that must
        not play at the same time (shared players), both enforced when
        scheduling. ``verbose=false`` returns just the team's id, title and
        slug.
        """
        team = self._create_team(
            division_id,
            title=title,
            club_id=club_id,
            short_title=short_title,
            abbreviation=abbreviation,
            copy=copy,
            timeslots_after=timeslots_after,
            timeslots_before=timeslots_before,
            team_clash_ids=team_clash_ids,
            slug=slug,
        )
        if not verbose:
            return {"saved": True, "team": _ref(team)}
        return {"saved": True, "team": _team_summary(team)}

    @tool_annotations()
    def create_teams(
        self, teams: list[TeamSpec], verbose: bool = False
    ) -> dict[str, Any]:
        """
        Enter several teams in one call (up to 50), each after the teams
        already in its division, in the order given. Each item takes the
        arguments of ``create_team``, including its ``division_id``, so one
        call can enter a club's team in every division it plays in. All of
        them are saved or, if any is refused, none; the error then names
        every item that failed and why.

        ``verbose=false`` returns each team's id, title and slug;
        ``verbose=true`` the full record, as ``create_team`` does.

        Example: ``teams=[{"division_id": 7, "club_id": 3}, {"division_id": 8,
        "club_id": 3}, {"division_id": 7, "title": "Barbarians"}]``.
        """
        created = self._bulk_create(
            Team,
            teams,
            TeamSpec,
            lambda spec: self._create_team(**spec.model_dump(by_alias=True)),
        )
        summary = _team_summary if verbose else _ref
        return {"saved": True, "teams": [summary(t) for t in created]}

    def _create_team(self, division_id, club_id, team_clash_ids, **changes):
        division = self._division(division_id)
        self._require("add", Team)
        self._check_team_club(division, club_id)
        team = next_related_factory(Team, division)
        changes.update(club=club_id, team_clashes=team_clash_ids)
        return self._save(TeamForm, team, changes, division, user=self._user())

    @tool_annotations(idempotent=True)
    def update_team(
        self,
        team_id: int,
        title: str | None = None,
        club_id: int | None = None,
        short_title: str | None = None,
        abbreviation: str | None = None,
        copy: str | None = None,
        names_locked: bool | None = None,
        timeslots_after: datetime.time | None = None,
        timeslots_before: datetime.time | None = None,
        team_clash_ids: list[int] | None = None,
        slug: str | None = None,
        slug_locked: bool | None = None,
    ) -> dict[str, Any]:
        """
        Change a team. Only the arguments given are changed; ``team_clash_ids``
        replaces the full list. ``abbreviation`` (up to 3 letters, shown on
        scoreboards ahead of the club's) is cleared with "". ``club_id`` is one of the competition's clubs
        (``link_competition_clubs`` adds a club to them). Pool membership is
        set with ``update_pool`` and the squad with ``set_team_squad``.
        """
        team = self._team(team_id)
        self._require("change", Team, team)
        self._check_team_club(team.division, club_id)
        team = self._save(
            TeamForm,
            team,
            {
                "title": title,
                "club": club_id,
                "short_title": short_title,
                "abbreviation": abbreviation,
                "copy": copy,
                "names_locked": names_locked,
                "timeslots_after": timeslots_after,
                "timeslots_before": timeslots_before,
                "team_clashes": team_clash_ids,
                "slug": slug,
                "slug_locked": slug_locked,
            },
            team.division,
            user=self._user(),
        )
        return {"saved": True, "team": _team_summary(team)}

    @tool_annotations(destructive=True)
    def delete_team(self, team_id: int) -> dict[str, Any]:
        """
        Remove a team from its division. Refused once the team has matches,
        as the admin site refuses it: use ``withdraw_team`` to take a team
        out part way through a season.
        """
        team = self._team(team_id)
        self._require("delete", Team, team)
        if team.home_games.exists() or team.away_games.exists():
            raise ToolError(
                "This team cannot be deleted because it has matches scheduled "
                "or played; use withdraw_team to take it out of the draw."
            )
        return self._delete(f"team {team.title}", team)

    @tool_annotations(destructive=True)
    def withdraw_team(
        self,
        team_id: int,
        from_date: datetime.date | None = None,
        void_played_results: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """
        Withdraw a team from its division part way through a season. Every
        other match keeps its id, time, ground, referees and broadcast.

        Each unplayed match of the team dated on or after ``from_date``
        (default: the date of its first unplayed match) becomes a bye for
        the opponent: the team's side is cleared, the referees are removed
        and the time and ground are released for ``auto_schedule`` /
        ``schedule_matches``; the date is kept, so
        ``list_matches_awaiting_results`` lists the bye once its season has
        played that day and ``record_match_result(bye_processed=true)``
        awards the division's bye points. A match whose other side is
        already empty (two withdrawn teams drawn together, or an unprocessed
        bye of the team) is deleted.
        Played matches, forfeits and processed byes are kept; with
        ``void_played_results`` they are taken out of the ladder
        (``include_in_ladder=false``) and the ladders rebuilt, so the
        opponents who already played the team are treated like those who
        get a bye. The team is also removed from the clash lists of other
        teams.

        Refused while the team is in an unplayed match of a later stage (it
        has progressed to finals: repair those matches first) or in a live
        streamed match (``disable_match_live_stream`` first). ``dry_run``
        reports the same plan, and anything that blocks it, without saving.
        Safe to repeat: a second call finds nothing left to change. Warns
        when the division's points formula has no ``bye`` term, as the
        opponents then score nothing for their byes. ``delete_team`` removes
        a team that has no matches.
        """
        team = self._team(team_id)
        self._require("change", Team, team)
        division = team.division
        with transaction.atomic():
            self._lock_seasons([division.season_id])
            matches = list(
                team.matches.select_related(
                    "stage", "play_at", "home_team__club", "away_team__club"
                ).order_by("date", "stage__order", "round", "pk")
            )
            played = [m for m in matches if self._has_result(m)]
            unplayed = [m for m in matches if not self._has_result(m)]
            if from_date is None:
                from_date = min(
                    (m.date for m in unplayed if m.date is not None), default=None
                )
            pending = [
                m
                for m in unplayed
                if m.date is not None and from_date is not None and m.date >= from_date
            ]
            first_stage_order = min((m.stage.order for m in matches), default=None)
            now, today = self._now()

            convert, delete, blocked = [], [], []
            for match in pending:
                opponent_side = "away" if match.home_team_id == team.pk else "home"
                if match.stage.order > first_stage_order:
                    blocked.append(
                        (match, f"the team has progressed to {match.stage.title}")
                    )
                elif match.live_stream:
                    blocked.append(
                        (
                            match,
                            "the match is live streamed; remove the live stream first",
                        )
                    )
                elif self._side_is_empty(match, opponent_side):
                    delete.append(match)
                else:
                    convert.append(match)

            def entry(match, **extra):
                opponent_side = "away" if match.home_team_id == team.pk else "home"
                res = {
                    "id": match.pk,
                    "round": match.round,
                    "date": _iso(match.date),
                    "stage": _ref(match.stage),
                    "opponent": _team_ref(getattr(match, f"{opponent_side}_team")),
                }
                res.update(extra)
                return res

            report = {
                "saved": False,
                "dry_run": dry_run,
                "team": _team_ref(team),
                "from_date": _iso(from_date),
                "converted_to_bye": [
                    entry(
                        m,
                        time=_hhmm(m.time),
                        **_place(m.play_at),
                        referees_removed=m.referees.count(),
                    )
                    for m in convert
                ],
                "deleted": [entry(m) for m in delete],
                "kept_with_results": [
                    entry(
                        m,
                        status=_match_status(m, now, today),
                        voided=void_played_results or not m.include_in_ladder,
                    )
                    for m in played
                ],
                "blocked": [entry(m, reason=reason) for m, reason in blocked],
                "clashes_removed": [
                    _ref(t) for t in team.team_clashes.select_related("division")
                ],
                "warnings": [],
            }
            if (convert or delete) and not re.search(
                r"\bbye\b", division.points_formula or ""
            ):
                report["warnings"].append(
                    f"The points formula of {division.title} has no bye term, so "
                    "the opponents score nothing for these byes; teams that had "
                    f"not yet played {team.title} are disadvantaged unless the "
                    "formula is changed with update_division."
                )
            if blocked:
                if dry_run:
                    return report
                reasons = "; ".join(
                    f"match {m.pk} (round {m.round}, {_iso(m.date)}) {reason}"
                    for m, reason in blocked
                )
                raise ToolError(f"{team.title} cannot be withdrawn: {reasons}.")
            if dry_run:
                return report

            for match in convert:
                self._require("change", Match, match)
            for match in delete:
                self._require("delete", Match, match)
            if void_played_results:
                for match in played:
                    self._require("change", Match, match)

            for match in convert:
                match.referees.clear()
            if convert or delete:
                convert_to_byes(team, from_date)
            for match in delete:
                match.delete()
            if void_played_results:
                for match in played:
                    if match.include_in_ladder:
                        match.include_in_ladder = False
                        # The ladders are rebuilt by the save signal.
                        match.save(update_fields=["include_in_ladder"])
            team.team_clashes.clear()
        report["saved"] = True
        return report

    @staticmethod
    def _has_result(match):
        """A match the ladder counts: scored, forfeited or a processed bye."""
        return (
            match.is_forfeit
            or (match.home_team_score is not None and match.away_team_score is not None)
            or (match.is_bye and match.bye_processed)
        )

    @staticmethod
    def _side_is_empty(match, side):
        """Whether ``side`` of ``match`` has no team, undecided team or eval."""
        return not (
            getattr(match, f"{side}_team_id")
            or getattr(match, f"{side}_team_undecided_id")
            or (getattr(match, f"{side}_team_eval") or "").strip()
        )

    # -- squads ----------------------------------------------------------

    def get_team(self, team_id: int) -> dict[str, Any]:
        """
        Describe one team: its club, division, season and competition, its
        next match and last match (byes excluded), its position on each
        ladder it appears on, and its squad.

        ``people`` lists the squad, players first and in number order, each
        with their number, whether they play and their roles; change it with
        ``set_team_squad`` and ``remove_team_member``.
        """
        self._staff()
        res = super().get_team(team_id)
        if "error" not in res:
            res["people"] = self._squad(self._get_team(team_id))
        return res

    def _team_detail(self, team):
        return {**super()._team_detail(team), "abbreviation": team.abbreviation or None}

    @staticmethod
    def _squad(team):
        return [
            _squad_member(association)
            for association in team.people.select_related("person").prefetch_related(
                "roles"
            )
        ]

    @tool_annotations()
    @sensitive_arguments("members")
    def set_team_squad(
        self, team_id: int, members: list[SquadMember], replace: bool = False
    ) -> dict[str, Any]:
        """
        Add people to a team's squad, or change those already in it, in one
        call (up to 100). Each member is a person of the team's club, by
        ``person_uuid`` (see ``list_people``), or a new person, by
        ``first_name``, ``last_name`` and ``gender`` ("M", "F" or "X";
        optionally ``date_of_birth``, ``email`` and ``mobile_phone``), who is
        created in the team's club. Each can be given a ``number`` (nobody
        else in the team may wear it), ``is_player`` (false for staff who do
        not play) and ``role_ids`` (see ``list_team_roles``); for a person
        already in the team only what is given changes (``clear_number``
        takes their number away, an empty ``role_ids`` their roles). All of
        it is saved or, if anything is refused, none of it.

        ``replace=true`` makes the squad exactly the members given, taking
        everybody else out of the team; a person with statistics for the
        team cannot be taken out.

        A team that has no club (a social competition, where the team is all
        there is) is given one first: the club of its competition that has
        its name or, when there is none, a new club named after the team,
        which is added to the competition's clubs. That is refused when the
        name already belongs to a club outside the competition: link that
        club with ``link_competition_clubs`` and give it to the team with
        ``update_team``, or ``create_club`` one of another name.

        Example: ``members=[{"first_name": "Alice", "last_name": "Walker",
        "gender": "F", "number": 1}, {"person_uuid":
        "0b0c6a2e-6a5e-4c8e-9a39-0b6a1c3c9d0e", "number": 2, "role_ids": [4]}]``.
        """
        team = self._team(team_id)
        if len(members) > MAX_SQUAD:
            raise ToolError(f"Give at most {MAX_SQUAD} members at once.")
        specs = [
            _coerce(SquadMember, member, f"member {index}")
            for index, member in enumerate(members)
        ]
        if not specs and not replace:
            raise ToolError(
                "Give one or more members, or replace=true to empty the squad."
            )
        with transaction.atomic():
            club_created = None
            if specs and team.club is None:
                club_created = self._give_team_a_club(team)
            people, errors = [], []
            for index, spec in enumerate(specs):
                try:
                    with transaction.atomic():
                        people.append(self._squad_person(team, spec, people))
                except ToolError as exc:
                    errors.append(f"member {index} ({spec.title}): {exc}")
            if errors:
                raise ToolError("Nothing was saved. " + " ".join(errors))
            formset = self._squad_formset(team, people, specs, replace)
            formset.save()
        return {
            "saved": True,
            "team": _team_ref(team),
            "club_created": _ref(club_created),
            "people_created": [
                _person_ref(person)
                for person, spec in zip(people, specs)
                if spec.is_new
            ],
            "added": [_person_ref(a.person) for a in formset.new_objects],
            "updated": [_person_ref(a.person) for a, _ in formset.changed_objects],
            "removed": [_person_ref(a.person) for a in formset.deleted_objects],
            "people": self._squad(team),
        }

    def _give_team_a_club(self, team):
        """
        Give a team without a club one of its own (``Team.ensure_club``),
        with the permissions the model says it takes. Returns the club when
        it had to be created.
        """
        for action, model, obj in team.ensure_club_permissions():
            self._require(action, model, obj)
        creating = team.matching_club() is None
        try:
            club = team.ensure_club()
        except ValidationError as exc:
            raise ToolError(f"{team.title} has no club. {' '.join(exc.messages)}")
        return club if creating else None

    def _squad_person(self, team, spec, people):
        """The person a squad member names, created when they are new."""
        named = [spec.first_name, spec.last_name, spec.gender]
        if spec.number is not None and spec.clear_number:
            raise ToolError("Give a number or clear_number, not both.")
        if spec.is_new:
            if not all(named):
                raise ToolError(
                    "Give person_uuid, or first_name, last_name and gender for "
                    "a new person."
                )
            return self._create_person(
                team.club_id,
                first_name=spec.first_name,
                last_name=spec.last_name,
                gender=spec.gender,
                date_of_birth=spec.date_of_birth,
                email=spec.email,
                mobile_phone=spec.mobile_phone,
            )
        if any(named):
            raise ToolError(
                "Give person_uuid or the names of a new person, not both; "
                "update_person changes a person's details."
            )
        person = self._person(spec.person_uuid)
        if person in people:
            raise ToolError(f"{person.get_full_name} is listed more than once.")
        if person.club_id != team.club_id:
            raise ToolError(
                f"{person.get_full_name} belongs to {person.club.title}, not to "
                f"{team.club.title}, the club of {team.title}."
            )
        return person

    def _squad_formset(self, team, people, specs, replace):
        """
        The admin site's formset of a team's people (``TeamAssociationFormSet``),
        bound as a submission of it would be: a form for each person given,
        holding their current values with the changes laid over them, and,
        with ``replace``, a form removing each of the others. Validated, with
        the permission to make each change checked.
        """
        changes = {
            person.pk: {
                "person": person,
                # An empty value clears the field; ``None`` leaves it alone.
                "number": "" if spec.clear_number else spec.number,
                "is_player": spec.is_player,
                "roles": spec.role_ids,
            }
            for person, spec in zip(people, specs)
        }
        staying, removing = [], []
        for association in team.people.select_related("person"):
            if association.person_id in changes:
                staying.append(association)
            elif replace:
                removing.append(association)
        if len(staying) < len(changes):
            self._require("add", TeamAssociation)
        for association in staying:
            self._require("change", TeamAssociation, association)
        for association in removing:
            self._require("delete", TeamAssociation, association)

        # Only the people this call touches are submitted, so somebody else
        # in the team who would not pass the form today does not stand in
        # the way; the form still checks numbers against the whole team.
        kwargs = {
            "instance": team,
            "user": self._user(),
            "queryset": team.people.filter(
                pk__in=[association.pk for association in staying + removing]
            ),
        }
        unbound = TeamAssociationFormSet(**kwargs)
        rows = [
            (form, changes.pop(form.instance.person_id, {DELETION_FIELD_NAME: True}))
            for form in unbound.forms
        ]
        rows += [(unbound.empty_form, new) for new in changes.values()]
        data = {
            f"{unbound.prefix}-TOTAL_FORMS": len(rows),
            f"{unbound.prefix}-INITIAL_FORMS": len(unbound.forms),
        }
        for index, (form, values) in enumerate(rows):
            for name, field in form.fields.items():
                value = values.get(name)
                if value is None:
                    value = form.get_initial_for_field(field, name)
                self._put(data, f"{unbound.prefix}-{index}-{name}", field, value)

        formset = TeamAssociationFormSet(data=data, **kwargs)
        if not formset.is_valid():
            problems = [
                f"{form.cleaned_data.get('person') or f'member {index}'}: "
                f"{_validation_message(form.errors)}"
                for index, form in enumerate(formset.forms)
                # A form that removes somebody is not validated.
                if form.errors and not form.cleaned_data.get(DELETION_FIELD_NAME)
            ]
            problems += [str(error) for error in formset.non_form_errors()]
            raise ToolError("Validation failed: " + "; ".join(problems))
        return formset

    @tool_annotations(destructive=True)
    def remove_team_member(self, team_id: int, person_uuid: str) -> dict[str, Any]:
        """
        Take a person out of a team's squad. The person is kept, with their
        club. Refused, as ``set_team_squad(replace=true)`` and the admin site
        refuse it, for a person with statistics for the team.
        """
        team = self._team(team_id)
        person = self._person(person_uuid)
        association = team.people.filter(person=person).first()
        if association is None:
            raise ToolError(f"{person.get_full_name} is not in {team.title}.")
        self._require("delete", TeamAssociation, association)
        if not team.people.removable().filter(pk=association.pk).exists():
            raise ToolError(" ".join(has_statistics_error(association).messages))
        return self._delete(f"{person.get_full_name} from {team.title}", association)

    # ======================================================================
    # Stages and pools
    # ======================================================================

    @tool_annotations()
    def create_stage(
        self,
        division_id: int,
        title: str,
        short_title: str | None = None,
        keep_ladder: bool = True,
        scale_group_points: bool = False,
        carry_ladder: bool = False,
        keep_mvp: bool = True,
        follows_id: int | None = None,
        periods: int | None = None,
        period_minutes: int | None = None,
        break_minutes: int | None = None,
        half_time_minutes: int | None = None,
        period_name: str | None = None,
        scoreboard_template: str | None = None,
        overlay_template: str | None = None,
        color: str | None = None,
        slug: str | None = None,
    ) -> dict[str, Any]:
        """
        Add a stage to a division, after its existing stages (for example a
        "Pool Stage" followed by "Finals"). ``keep_ladder`` keeps standings
        for the stage; ``carry_ladder`` carries points over from the stage
        it ``follows`` (defaults to the previous stage).

        The scoreboard arguments are those of ``create_division``, for the
        stage's matches; each one left out is the division's (rugby sevens
        finals: ``period_minutes=10``, the rest from the division).
        ``scoreboard_template`` draws the stage's boards, and
        ``overlay_template`` its live stream overlays, in place of the
        division's.
        """
        stage = self._create_stage(
            division_id,
            title=title,
            short_title=short_title,
            keep_ladder=keep_ladder,
            scale_group_points=scale_group_points,
            carry_ladder=carry_ladder,
            keep_mvp=keep_mvp,
            follows_id=follows_id,
            periods=periods,
            period_minutes=period_minutes,
            break_minutes=break_minutes,
            half_time_minutes=half_time_minutes,
            period_name=period_name,
            scoreboard_template=scoreboard_template,
            overlay_template=overlay_template,
            color=color,
            slug=slug,
        )
        return {"saved": True, "stage": _stage_summary(stage)}

    @tool_annotations()
    def create_stages(
        self, stages: list[StageSpec], verbose: bool = False
    ) -> dict[str, Any]:
        """
        Add several stages in one call (up to 50), each after the stages
        already in its division, in the order given, so the same stages can
        be added to every division at once ("Pool Stage" then "Finals" for
        each). Each item takes the arguments of ``create_stage``, including
        its ``division_id``. All of them are saved or, if any is refused,
        none; the error then names every item that failed and why.

        ``verbose=false`` returns each stage's id, title and slug;
        ``verbose=true`` the full record, as ``create_stage`` does, but with
        ``has_scoreboard_template`` and ``has_overlay_template`` in place of
        the templates' text.

        Example: ``stages=[{"division_id": 7, "title": "Pool Stage"},
        {"division_id": 7, "title": "Finals", "keep_ladder": false},
        {"division_id": 8, "title": "Pool Stage"}, {"division_id": 8,
        "title": "Finals", "keep_ladder": false}]``.
        """
        created = self._bulk_create(
            Stage,
            stages,
            StageSpec,
            lambda spec: self._create_stage(**spec.model_dump()),
        )
        return {
            "saved": True,
            "stages": [
                _stage_summary(s, text=False) if verbose else _ref(s) for s in created
            ],
        }

    def _create_stage(self, division_id, follows_id, **changes):
        division = self._division(division_id)
        self._require("add", Stage)
        stage = next_related_factory(Stage, division)
        changes["follows"] = follows_id
        return self._save(StageForm, stage, changes, user=self._user())

    @tool_annotations(idempotent=True)
    def update_stage(
        self,
        stage_id: int,
        title: str | None = None,
        short_title: str | None = None,
        keep_ladder: bool | None = None,
        scale_group_points: bool | None = None,
        carry_ladder: bool | None = None,
        keep_mvp: bool | None = None,
        follows_id: int | None = None,
        periods: int | None = None,
        period_minutes: int | None = None,
        break_minutes: int | None = None,
        half_time_minutes: int | None = None,
        period_name: str | None = None,
        scoreboard_template: str | None = None,
        overlay_template: str | None = None,
        clear_periods: bool = False,
        clear_period_minutes: bool = False,
        clear_break_minutes: bool = False,
        clear_half_time_minutes: bool = False,
        color: str | None = None,
        slug: str | None = None,
        slug_locked: bool | None = None,
    ) -> dict[str, Any]:
        """
        Change a stage. Only the arguments given are changed.

        The scoreboard arguments are those of ``create_stage``. To go back
        to the division's value, ``clear_periods``, ``clear_period_minutes``,
        ``clear_break_minutes`` and ``clear_half_time_minutes`` empty a
        number, and ``period_name=""``, ``scoreboard_template=""`` and
        ``overlay_template=""`` the text.
        """
        stage = self._stage(stage_id)
        self._require("change", Stage, stage)
        stage = self._save(
            StageForm,
            stage,
            {
                "title": title,
                "short_title": short_title,
                "keep_ladder": keep_ladder,
                "scale_group_points": scale_group_points,
                "carry_ladder": carry_ladder,
                "keep_mvp": keep_mvp,
                "follows": follows_id,
                "periods": _clearable("periods", periods, clear_periods),
                "period_minutes": _clearable(
                    "period_minutes", period_minutes, clear_period_minutes
                ),
                "break_minutes": _clearable(
                    "break_minutes", break_minutes, clear_break_minutes
                ),
                "half_time_minutes": _clearable(
                    "half_time_minutes", half_time_minutes, clear_half_time_minutes
                ),
                "period_name": period_name,
                "scoreboard_template": scoreboard_template,
                "overlay_template": overlay_template,
                "color": color,
                "slug": slug,
                "slug_locked": slug_locked,
            },
            user=self._user(),
        )
        return {"saved": True, "stage": _stage_summary(stage)}

    def get_stage(self, stage_id: int) -> dict[str, Any]:
        """
        One stage in full, as ``update_stage`` returns it: its ladder
        settings, scoreboard timing, ``scoreboard_template`` and
        ``overlay_template`` (``null`` is the division's), and its pools.
        Requires change permission on the stage, as ``update_stage`` does.
        """
        stage = self._stage(stage_id)
        self._require("change", Stage, stage)
        return {"stage": _stage_summary(stage)}

    @tool_annotations(destructive=True)
    def delete_stage(self, stage_id: int) -> dict[str, Any]:
        """
        Delete a stage. Refused while it still has matches or pools.
        """
        stage = self._stage(stage_id)
        self._require("delete", Stage, stage)
        return self._delete(f"stage {stage.title}", stage)

    @tool_annotations()
    def create_pool(
        self,
        stage_id: int,
        title: str,
        short_title: str | None = None,
        carry_ladder: bool = False,
        slug: str | None = None,
    ) -> dict[str, Any]:
        """
        Add a pool (group) to a stage, for example "Pool A". Place teams in it
        afterwards with ``update_pool``.
        """
        pool = self._create_pool(
            stage_id,
            title=title,
            short_title=short_title,
            carry_ladder=carry_ladder,
            slug=slug,
        )
        return {"saved": True, "pool": _pool_summary(pool)}

    @tool_annotations()
    def create_pools(
        self, pools: list[PoolSpec], verbose: bool = False
    ) -> dict[str, Any]:
        """
        Add several pools in one call (up to 50), each after the pools
        already in its stage, in the order given. Each item takes the
        arguments of ``create_pool``, including its ``stage_id``. All of
        them are saved or, if any is refused, none; the error then names
        every item that failed and why. Place teams in the pools afterwards
        with ``update_pool``.

        ``verbose=false`` returns each pool's id, title and slug;
        ``verbose=true`` the full record, as ``create_pool`` does.

        Example: ``pools=[{"stage_id": 12, "title": "Pool A"}, {"stage_id":
        12, "title": "Pool B"}]``.
        """
        created = self._bulk_create(
            StageGroup,
            pools,
            PoolSpec,
            lambda spec: self._create_pool(**spec.model_dump()),
        )
        summary = _pool_summary if verbose else _ref
        return {"saved": True, "pools": [summary(p) for p in created]}

    def _create_pool(self, stage_id, **changes):
        stage = self._stage(stage_id)
        self._require("add", StageGroup)
        pool = next_related_factory(StageGroup, stage)
        return self._save(StageGroupForm, pool, changes, user=self._user())

    @tool_annotations(idempotent=True)
    def update_pool(
        self,
        pool_id: int,
        title: str | None = None,
        short_title: str | None = None,
        carry_ladder: bool | None = None,
        team_ids: list[int] | None = None,
        slug: str | None = None,
        slug_locked: bool | None = None,
    ) -> dict[str, Any]:
        """
        Change a pool. ``team_ids`` sets exactly which teams of the division
        are in the pool (a team can only be in one pool per stage; in a
        later stage with no teams yet the identifiers are those of the
        stage's undecided teams). Membership can only be changed while the
        pool has no matches.
        """
        pool = self._pool(pool_id)
        self._require("change", StageGroup, pool)
        pool = self._save(
            StageGroupForm,
            pool,
            {
                "title": title,
                "short_title": short_title,
                "carry_ladder": carry_ladder,
                "teams": team_ids,
                "slug": slug,
                "slug_locked": slug_locked,
            },
            user=self._user(),
        )
        return {"saved": True, "pool": _pool_summary(pool)}

    @tool_annotations(destructive=True)
    def delete_pool(self, pool_id: int) -> dict[str, Any]:
        """
        Delete a pool. Refused while it still has matches.
        """
        pool = self._pool(pool_id)
        self._require("delete", StageGroup, pool)
        return self._delete(f"pool {pool.title}", pool)

    # ======================================================================
    # Matches
    # ======================================================================

    @tool_annotations(open_world=True)
    def create_match(
        self,
        stage_id: int,
        home_team_id: int | None = None,
        away_team_id: int | None = None,
        home_team_undecided_id: int | None = None,
        away_team_undecided_id: int | None = None,
        pool_id: int | None = None,
        round: int | None = None,
        label: str | None = None,
        date: datetime.date | None = None,
        time: datetime.time | None = None,
        place_id: int | None = None,
        include_in_ladder: bool | None = None,
        ignore_clashes: bool = False,
        home_team_eval: str | None = None,
        home_team_eval_related_id: int | None = None,
        away_team_eval: str | None = None,
        away_team_eval_related_id: int | None = None,
        is_bye: bool = False,
        periods: int | None = None,
        period_minutes: int | None = None,
        break_minutes: int | None = None,
        half_time_minutes: int | None = None,
        period_name: str | None = None,
        verbose: bool = True,
    ) -> dict[str, Any]:
        """
        Schedule one match in a stage. Prefer ``build_draw`` for a whole
        draw; use this for one-off matches and repairs.

        Each side is one of: a team of the division (``home_team_id``), one
        of the stage's undecided teams such as "1st Pool A"
        (``home_team_undecided_id``), or an eval decided by earlier results
        (``home_team_eval``):

        - "P1", "P2", ...: ladder position in the stage this one follows;
        - "G2P3": position 3 in pool 2 of that stage; "S1G1P2": stage 1,
          pool 1, position 2;
        - "W" or "L": winner or loser of the match given as
          ``home_team_eval_related_id``, which must be in an earlier stage
          or an earlier ``round`` of this stage.

        For example a grand final in round 14: ``home_team_eval="W"``,
        ``home_team_eval_related_id=<semi 1>``, ``away_team_eval="W"``,
        ``away_team_eval_related_id=<semi 2>``. The teams are filled in when
        the matches are progressed after the results are in.

        ``pool_id`` places the match in a pool of the stage, in which case
        both teams must be in that pool. ``date``, ``time`` and ``place_id``
        (a venue or ground) are checked with the rules of
        ``reschedule_match``; ``ignore_clashes`` waives the clash checks only,
        never excluded dates or the season's time slots.
        ``include_in_ladder`` defaults to whether the stage keeps a ladder.

        ``is_bye`` creates a bye: exactly one side is a team
        (``home_team_id`` or ``away_team_id``), the other side is left empty,
        and there is no ``time`` or ``place_id`` (a ``date`` puts the bye in
        its round). ``verbose=false`` returns just the identifiers and
        scheduling fields.

        ``periods``, ``period_minutes``, ``break_minutes``,
        ``half_time_minutes`` and ``period_name`` time this match's
        scoreboard clock, as on ``create_division``; each one left out is
        the stage's, else the division's. ``scoreboard_timing`` in the
        result is the timing the board runs.
        """
        stage = self._stage(stage_id)
        self._require("add", Match)
        match = Match(stage=stage, include_in_ladder=stage.keep_ladder)
        if is_bye:
            self._check_bye_sides(
                home_team_id,
                away_team_id,
                home_team_undecided_id or home_team_eval,
                away_team_undecided_id or away_team_eval,
            )
            if time is not None or place_id is not None:
                raise ToolError(
                    "A bye has no time or place: leave time and place_id out."
                )
            match.is_bye = True
        changes = {
            "home_team": home_team_id,
            "away_team": away_team_id,
            "home_team_undecided": home_team_undecided_id,
            "away_team_undecided": away_team_undecided_id,
            "stage_group": pool_id,
            "round": round,
            "label": label,
            "date": date,
            "include_in_ladder": include_in_ladder,
            "periods": periods,
            "period_minutes": period_minutes,
            "break_minutes": break_minutes,
            "half_time_minutes": half_time_minutes,
            "period_name": period_name,
        }
        changes.update(
            self._eval_changes(
                match,
                home_team_eval=home_team_eval,
                home_team_eval_related_id=home_team_eval_related_id,
                away_team_eval=away_team_eval,
                away_team_eval_related_id=away_team_eval_related_id,
                changes=changes,
            )
        )
        with transaction.atomic():
            # The date is validated and saved under the season lock, like
            # every other scheduling change (see _lock_seasons).
            self._lock_seasons([stage.division.season_id])
            match = self._save(AgentMatchEditForm, match, changes)
            if time is not None or place_id is not None:
                match = self._reschedule(
                    match, time=time, place_id=place_id, ignore_clashes=ignore_clashes
                )
        return {"saved": True, "match": self._match_result(match, verbose)}

    @tool_annotations(idempotent=True, open_world=True)
    def update_match(
        self,
        match_id: int,
        home_team_id: int | None = None,
        away_team_id: int | None = None,
        home_team_undecided_id: int | None = None,
        away_team_undecided_id: int | None = None,
        pool_id: int | None = None,
        round: int | None = None,
        label: str | None = None,
        include_in_ladder: bool | None = None,
        videos: list[str] | None = None,
        home_team_eval: str | None = None,
        home_team_eval_related_id: int | None = None,
        away_team_eval: str | None = None,
        away_team_eval_related_id: int | None = None,
        clear_home_team: bool = False,
        clear_away_team: bool = False,
        is_bye: bool | None = None,
        periods: int | None = None,
        period_minutes: int | None = None,
        break_minutes: int | None = None,
        half_time_minutes: int | None = None,
        period_name: str | None = None,
        clear_periods: bool = False,
        clear_period_minutes: bool = False,
        clear_break_minutes: bool = False,
        clear_half_time_minutes: bool = False,
        verbose: bool = True,
    ) -> dict[str, Any]:
        """
        Change the teams, evals, pool, round, label, ladder inclusion or
        video links of a match. Only the arguments given are changed. Giving
        a side a team, an undecided team or an eval replaces whichever of
        the three it had (``home_team_eval=""`` clears an eval);
        ``clear_home_team`` / ``clear_away_team`` empty a side altogether;
        the evals are those of ``create_match``. Use ``reschedule_match``
        for the date, time and place, ``record_match_result`` for scores
        and ``set_match_referees`` for appointments. In a live streamed
        season the broadcast of a streamed match is resynchronised.

        ``is_bye=true`` with one side cleared converts an unplayed match
        into a bye for the team that remains: its time and ground are
        released (for ``auto_schedule`` / ``schedule_matches`` to reuse) and
        its referee appointments removed. Refused for a match with a result,
        a forfeit or a live stream. ``is_bye=false`` with the empty side
        given a team turns a bye back into a match, left unscheduled;
        refused once the bye has been processed.

        The scoreboard timing arguments are those of ``create_match``. To go
        back to the stage's value, ``clear_periods``,
        ``clear_period_minutes``, ``clear_break_minutes`` and
        ``clear_half_time_minutes`` empty a number, and ``period_name=""``
        the name.
        """
        match = self._match(match_id)
        self._require("change", Match, match)
        season = match.stage.division.season
        changes = {
            "home_team": home_team_id,
            "away_team": away_team_id,
            "home_team_undecided": home_team_undecided_id,
            "away_team_undecided": away_team_undecided_id,
            "stage_group": pool_id,
            "round": round,
            "label": label,
            "include_in_ladder": include_in_ladder,
            "periods": _clearable("periods", periods, clear_periods),
            "period_minutes": _clearable(
                "period_minutes", period_minutes, clear_period_minutes
            ),
            "break_minutes": _clearable(
                "break_minutes", break_minutes, clear_break_minutes
            ),
            "half_time_minutes": _clearable(
                "half_time_minutes", half_time_minutes, clear_half_time_minutes
            ),
            "period_name": period_name,
        }
        clearing = (
            ("home", clear_home_team, home_team_eval, home_team_eval_related_id),
            ("away", clear_away_team, away_team_eval, away_team_eval_related_id),
        )
        for side, clear, team_eval, related_id in clearing:
            if not clear:
                continue
            given = (
                changes[f"{side}_team"],
                changes[f"{side}_team_undecided"],
                team_eval,
                related_id,
            )
            if any(value is not None for value in given):
                raise ToolError(
                    f"clear_{side}_team cannot be combined with giving the "
                    f"{side} side a team, an undecided team or an eval."
                )
            for attname in ("team", "team_undecided", "team_eval", "team_eval_related"):
                setattr(match, f"{side}_{attname}", None)
        changes.update(
            self._eval_changes(
                match,
                home_team_eval=home_team_eval,
                home_team_eval_related_id=home_team_eval_related_id,
                away_team_eval=away_team_eval,
                away_team_eval_related_id=away_team_eval_related_id,
                changes=changes,
            )
        )
        converted = self._bye_changes(match, changes, is_bye)
        if season.live_stream:
            if videos is not None:
                raise ToolError(
                    "Video links of a live streamed season are managed by the "
                    "broadcast synchronisation."
                )
            match = self._save(AgentMatchStreamForm, match, changes)
            synced = self._sync_match_live_stream(match)
        else:
            changes["videos"] = videos
            match = self._save(AgentMatchEditForm, match, changes)
            synced = False
        res = {"saved": True, "live_stream_sync_queued": synced}
        if converted:
            res["referees_removed"] = match.referees.count()
            match.referees.clear()
        res["match"] = self._match_result(match, verbose)
        return res

    @staticmethod
    def _check_bye_sides(home_team, away_team, home_other, away_other):
        """
        A bye is exactly one team with nothing on the other side: refuse
        an undecided team or eval on either side, two teams, or none.
        """
        if home_other or away_other:
            raise ToolError(
                "A bye is one team with no opponent: it cannot have an "
                "undecided team or an eval."
            )
        if bool(home_team) == bool(away_team):
            raise ToolError(
                "A bye is one team with no opponent: exactly one side must have a team."
            )

    def _bye_changes(self, match, changes, is_bye):
        """
        Apply ``is_bye`` of ``update_match`` to ``match`` (whose sides
        ``changes`` and the instance already describe as they will be
        saved), checking the rules of a conversion either way. Returns
        whether the match is being converted into a bye.
        """

        def side(name):
            team = changes[f"{name}_team"]
            if team is None:
                team = getattr(match, f"{name}_team_id")
            other = changes[f"{name}_team_undecided"]
            if other is None:
                other = getattr(match, f"{name}_team_undecided_id")
            if not other:
                if f"{name}_team_eval" in changes:
                    other = (changes[f"{name}_team_eval"] or "").strip()
                else:
                    other = (getattr(match, f"{name}_team_eval") or "").strip()
            return team, other

        was_bye = match.is_bye
        if is_bye is None:
            is_bye = was_bye
        if not is_bye:
            if was_bye:
                if match.bye_processed:
                    raise ToolError(
                        "This bye has been processed; revert it with "
                        "record_match_result(bye_processed=false) before "
                        "turning it into a match."
                    )
                for name in ("home", "away"):
                    if not any(side(name)):
                        raise ToolError(
                            f"A match has two sides: give the {name} side a team, "
                            "an undecided team or an eval."
                        )
                match.is_bye = False
            return False
        home_team, home_other = side("home")
        away_team, away_other = side("away")
        self._check_bye_sides(home_team, away_team, home_other, away_other)
        if was_bye:
            return False
        if self._has_result(match):
            raise ToolError("This match has a result; it cannot be converted to a bye.")
        if match.live_stream:
            raise ToolError(
                "A live streamed match cannot be converted to a bye; remove "
                "the live stream first with disable_match_live_stream."
            )
        match.is_bye = True
        match.time = None
        match.play_at = None
        return True

    @staticmethod
    def _eval_changes(match, *, changes, **evals):
        """
        Lay the eval arguments of ``create_match`` / ``update_match`` over
        ``changes``. A side is given one of a team, an undecided team or an
        eval; giving one replaces the others the match had for that side.
        """
        res = {}
        for side in ("home", "away"):
            team_eval = evals[f"{side}_team_eval"]
            related_id = evals[f"{side}_team_eval_related_id"]
            given = [
                name
                for name, value in (
                    (f"{side}_team_id", changes[f"{side}_team"]),
                    (
                        f"{side}_team_undecided_id",
                        changes[f"{side}_team_undecided"],
                    ),
                    (f"{side}_team_eval", team_eval or None),
                )
                if value is not None
            ]
            if len(given) > 1:
                raise ToolError(
                    f"Give the {side} side one of {' or '.join(given)}, "
                    "not more than one."
                )
            if team_eval is not None:
                res[f"{side}_team_eval"] = team_eval
                res[f"{side}_team_eval_related"] = related_id
                if team_eval.strip().upper() not in ("W", "L"):
                    # Only a W or L eval refers to a match: clearing the eval,
                    # or replacing it with a position, drops the reference.
                    setattr(match, f"{side}_team_eval_related", None)
            elif related_id is not None:
                res[f"{side}_team_eval_related"] = related_id
            if given:
                # The side is being replaced: forget what it had.
                keep = given[0].removeprefix(f"{side}_").removesuffix("_id")
                for attname in ("team", "team_undecided", "team_eval"):
                    if attname != keep:
                        setattr(match, f"{side}_{attname}", None)
                if keep != "team_eval":
                    setattr(match, f"{side}_team_eval_related", None)
        return res

    @tool_annotations(destructive=True)
    def delete_match(self, match_id: int) -> dict[str, Any]:
        """
        Delete a match (its ladder entries go with it). As in the admin site
        a YouTube broadcast of the match is not removed; disable its live
        stream first if it has one.
        """
        match = self._match(match_id)
        self._require("delete", Match, match)
        return self._delete(f"match {match.pk}", match)

    def get_match(self, match_id: int) -> dict[str, Any]:
        """
        Full detail of one match by its identifier: teams, local kick-off
        time, venue and ground with coordinates and time zone, scores and
        result, live stream and video links.

        Its scoreboard timing is included: ``periods``, ``period_minutes``,
        ``break_minutes``, ``half_time_minutes`` and ``period_name`` as the
        match gives them (``null`` is the stage's), and
        ``scoreboard_timing``, the timing its board runs.
        """
        self._staff()
        res = super().get_match(match_id)
        if "error" not in res:
            res.update(_match_timing(self._match(match_id)))
        return res

    def _admin_match(self, match):
        match = self._match(match.pk)
        now, today = self._now()
        res = _match_summary(match, now, today)
        res.update(_place(match.play_at, detail=True))
        res["is_bye"] = match.is_bye
        res["is_forfeit"] = match.is_forfeit
        res["is_washout"] = match.is_washout
        res["bye_processed"] = match.bye_processed
        res["include_in_ladder"] = match.include_in_ladder
        res["youtube_broadcast_id"] = match.external_identifier or None
        res.update(_match_timing(match))
        res["referees"] = [
            _referee_summary(r) for r in match.referees.select_related("person", "club")
        ]
        return res

    def _match_result(self, match, verbose, **extra):
        """The full or compact (``verbose=False``) description of a match."""
        if verbose:
            return self._admin_match(match)
        now, today = self._now()
        res = _compact_match(match, now, today)
        res.update(extra)
        return res

    # -- scheduling ----------------------------------------------------------

    @staticmethod
    def _owner_season_id(owner):
        """The season of an exclusion date's owner (a season or division)."""
        return owner.pk if isinstance(owner, Season) else owner.season_id

    @staticmethod
    def _lock_seasons(season_ids):
        """
        Serialise scheduling within the seasons: a match has no database
        constraint against two of them taking the same place and time, so
        every tool that checks clashes and then saves holds a lock on the
        season rows (inside the caller's transaction) for the duration.
        """
        list(
            Season.objects.select_for_update()
            .filter(pk__in=set(season_ids))
            .order_by("pk")
            .values_list("pk", flat=True)
        )

    @staticmethod
    def _raise_schedule_errors(errors):
        if errors:
            raise ToolError(" ".join(errors))

    def _reschedule(
        self,
        match,
        *,
        date=None,
        time=None,
        place_id=None,
        ignore_clashes=False,
        validator=None,
        places=None,
        save=True,
        description=None,
    ):
        """
        Give ``match`` a new date, time and/or place, applying every
        scheduling rule (see ``scheduling.ScheduleValidator``): the admin
        scheduler's ``MatchScheduleForm`` checks the place and the teams'
        time preferences, the model checks the dates, the validator the
        season's time slots and the clashes. ``validator`` carries the
        places and times already handed out in a batch; ``places`` the
        season's places, to spare a batch looking them up per match.

        With ``save=False`` the validated form is returned for the caller to
        save (holding the season lock, see ``_lock_seasons``); otherwise the
        match is validated and saved under the lock.
        """
        if save:
            with transaction.atomic():
                self._lock_seasons([match.stage.division.season_id])
                # Another call may have moved the match while this one waited
                # for the lock: start from what is saved now.
                return self._reschedule(
                    self._match(match.pk),
                    date=date,
                    time=time,
                    place_id=place_id,
                    ignore_clashes=ignore_clashes,
                    validator=validator,
                    places=places,
                    save=False,
                    description=description,
                ).save()
        season = match.stage.division.season
        if validator is None:
            validator = ScheduleValidator(
                ignore_clashes=ignore_clashes, moving={match.pk}
            )
        place = None
        if place_id is not None:
            place = self._place_obj(season, place_id)
        if match.live_stream:
            ground = _ground(place if place is not None else match.play_at)
            if (
                ground is None
                or not ground.live_stream
                or not ground.external_identifier
            ):
                raise ToolError(
                    "A live streamed match can only be played on a ground that "
                    "is live streamed. Remove the live stream from the match "
                    "first, or choose a streamed ground."
                )
        if date is not None:
            match.date = date
        form = self._bind(
            MatchScheduleForm,
            match,
            {"time": time, "play_at": None if place is None else place.pk},
            ignore_clashes,
            places,
        )
        self._validate(form)
        self._raise_schedule_errors(
            validator.errors(
                form.instance,
                dates=False,  # checked by the form, through the model
                time=time is not None or date is not None,
            )
        )
        validator.claim(form.instance, description or f"match {match.pk}")
        return form

    @tool_annotations(idempotent=True, open_world=True)
    def reschedule_match(
        self,
        match_id: int,
        date: datetime.date | None = None,
        time: datetime.time | None = None,
        place_id: int | None = None,
        ignore_clashes: bool = False,
        verbose: bool = True,
    ) -> dict[str, Any]:
        """
        Move a match: set its date, time and/or place (a venue of the season
        or one of its grounds; see ``list_venues``). Arguments left out are
        unchanged. Use ``schedule_matches`` to move many matches at once.

        The rules of the admin scheduler apply:

        - the date must not be before the season starts or on a date
          excluded for the season or the division;
        - when the season has time slot rules (``get_timeslots``) the time
          must be one of that date's slots, for example "19:00 is not a time
          slot on 2026-10-14; valid: 18:40, 19:30, 20:20";
        - the time must respect the teams' time preferences;
        - no other match may be at the same place and time that day, no team
          may play twice at the same time, and no team the sides clash with
          may play at that time.

        ``ignore_clashes`` waives the last two (the clash checks and the
        time preferences, as in the admin scheduler); it never waives an
        excluded date or the time slots. The kick-off instant is recomputed
        in the place's time zone. A match that is live streamed can only be
        moved between streamed grounds, and its broadcast is then
        resynchronised; remove the live stream first to move it elsewhere.
        ``verbose=false`` returns just the identifiers and scheduling fields.
        """
        match = self._match(match_id)
        self._require("change", Match, match)
        if date is None and time is None and place_id is None:
            raise ToolError("Give a date, time or place_id to change.")
        match = self._reschedule(
            match,
            date=date,
            time=time,
            place_id=place_id,
            ignore_clashes=ignore_clashes,
        )
        synced = self._sync_match_live_stream(match) if match.live_stream else False
        return {
            "saved": True,
            "live_stream_sync_queued": synced,
            "match": self._match_result(match, verbose),
        }

    @tool_annotations(open_world=False)
    def swap_match_allocations(
        self, match_id: int, other_match_id: int, ignore_clashes: bool = False
    ) -> dict[str, Any]:
        """
        Exchange the date, time and place of two matches of the same season
        (for example to move a game into an earlier slot). The rules of
        ``reschedule_match`` apply to each match in its new slot: excluded
        dates, time slots and, unless ``ignore_clashes``, clashes with any
        other match (a team already playing then, or a declared team
        clash). Refused if either
        match is live streamed: remove the live stream from both first
        (``disable_match_live_stream``), swap, then enable it again.
        """
        if match_id == other_match_id:
            raise ToolError("Give two different matches to swap.")
        first = self._match(match_id)
        second = self._match(other_match_id)
        self._require("change", Match, first)
        self._require("change", Match, second)
        if first.stage.division.season_id != second.stage.division.season_id:
            raise ToolError("Both matches must belong to the same season.")
        with transaction.atomic():
            # Read the slots under the lock, so a concurrent change to either
            # match is swapped from rather than overwritten.
            self._lock_seasons([first.stage.division.season_id])
            first = self._match(first.pk)
            second = self._match(second.pk)
            for match in (first, second):
                if match.live_stream:
                    raise ToolError(
                        f"Match {match.pk} is live streamed; remove its live "
                        "stream before swapping its allocation."
                    )
            first_slot = (first.date, first.time, first.play_at)
            second_slot = (second.date, second.time, second.play_at)
            first.date, first.time, first.play_at = second_slot
            second.date, second.time, second.play_at = first_slot
            # Both matches leave their current slots; each is checked in the
            # slot it takes over, against the rest of the season and the
            # other match.
            validator = ScheduleValidator(
                ignore_clashes=ignore_clashes, moving={first.pk, second.pk}
            )
            for match in (first, second):
                errors = validator.errors(match)
                validator.claim(match, f"match {match.pk}")
                if errors:
                    problems = " ".join(errors).removeprefix("Validation failed: ")
                    raise ToolError(f"Match {match.pk}: {problems}")
                match.save()
        return {
            "saved": True,
            "matches": [self._admin_match(first), self._admin_match(second)],
        }

    # -- referees ------------------------------------------------------------

    def list_season_referees(self, season_id: int) -> dict[str, Any]:
        """
        The referees registered for a season, with the identifiers
        ``set_match_referees`` takes. Referees are registered from the admin
        site.
        """
        self._staff()
        season = self._season(season_id)
        return {
            "season": _ref(season),
            "referees": [
                _referee_summary(r)
                for r in season.referees.select_related("person", "club")
            ],
        }

    @tool_annotations(idempotent=True)
    def set_match_referees(
        self, match_id: int, referee_ids: list[int]
    ) -> dict[str, Any]:
        """
        Appoint referees to a match: ``referee_ids`` (from
        ``list_season_referees``) replaces the current appointments; an
        empty list removes them all.
        """
        match = self._match(match_id)
        self._require("change", Match, match)
        match = self._save(MatchRefereeForm, match, {"referees": list(referee_ids)})
        return {"saved": True, "match": self._admin_match(match)}

    # -- results -------------------------------------------------------------

    def list_matches_awaiting_results(
        self,
        season_id: int | None = None,
        division_id: int | None = None,
        date: datetime.date | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """
        Matches that have kicked off with no result recorded, and byes not
        yet processed whose day their season has played, in seasons not yet
        complete, exactly as the admin dashboard lists them, oldest first;
        narrow by season, division or date. Processed byes, washouts and
        matches left out of the ladder are not listed, nor are matches
        mirrored from an upstream provider (MySideline, revolutioniseSPORT):
        their results come from the provider and are never entered here.
        """
        self._staff()
        matches = matches_require_basic_results()
        if season_id is not None:
            matches = matches.filter(stage__division__season_id=season_id)
        if division_id is not None:
            matches = matches.filter(stage__division_id=division_id)
        if date is not None:
            matches = matches.filter(date=date)
        limit = _clamp(limit, 100, MAX_LIMIT)
        now, today = self._now()
        matches = matches.order_by("date", "time", "pk")
        return {
            "total": matches.count(),
            "matches": [
                _match_summary(match, now, today)
                for match in matches.select_related(
                    "stage__division__season__competition",
                    "stage_group",
                    "play_at",
                )[:limit]
            ],
        }

    @tool_annotations(idempotent=True)
    def record_match_result(
        self,
        match_id: int,
        home_team_score: int | None = None,
        away_team_score: int | None = None,
        is_forfeit: bool | None = None,
        forfeit_winner_id: int | None = None,
        bye_processed: bool | None = None,
        verbose: bool = True,
    ) -> dict[str, Any]:
        """
        Enter or revise the result of a match: both scores together (home
        then away); for a forfeit set ``is_forfeit`` with the
        ``forfeit_winner_id`` (leave it out for a double forfeit) and the
        scores to record; for a bye set ``bye_processed``. The ladders are
        updated when the result is saved. ``verbose=false`` returns just the
        identifiers, scheduling fields and scores.
        """
        match = self._match(match_id)
        self._require("change", Match, match)
        match = self._save(
            MatchResultForm,
            match,
            {
                "home_team_score": home_team_score,
                "away_team_score": away_team_score,
                "is_forfeit": is_forfeit,
                "forfeit_winner": forfeit_winner_id,
                "bye_processed": bye_processed,
            },
        )
        return {
            "saved": True,
            "match": self._match_result(
                match,
                verbose,
                home_team_score=match.home_team_score,
                away_team_score=match.away_team_score,
            ),
        }

    # ======================================================================
    # Draw formats
    # ======================================================================

    def _draw_format(self, pk):
        return self._get(DrawFormat.objects.all(), pk, "draw format")

    @staticmethod
    def _parse_draw_format(text):
        """
        Validate draw format text as ``DrawFormatForm`` does and parse it,
        raising ``ToolError`` with the form's line-numbered message.
        """
        text = (text or "").strip()
        if not text:
            raise ToolError("Validation failed: text: This field is required.")
        try:
            DrawGenerator.validate(text)
        except ValueError as exc:
            raise ToolError(f"Validation failed: text: {exc}")
        return draw_generator(None, text)

    def list_draw_formats(
        self,
        teams: int | None = None,
        is_final: bool | None = None,
        include_text: bool = False,
    ) -> dict[str, Any]:
        """
        The saved draw formats (fixture templates; see
        ``create_draw_format``), shared by every competition. ``teams``
        lists the formats the Draw Generation wizard offers for that many
        teams: an odd number is rounded up (the extra team is a bye) and
        formats for that number or one fewer are suitable, so 7 teams match
        formats for 7 and 8 teams. ``is_final`` narrows to finals formats
        (or excludes them with false). ``include_text`` adds each format's
        text.
        """
        self._staff()
        formats = DrawFormat.objects.all()
        if teams is not None:
            formats = suitable_draw_formats(teams, formats)
        if is_final is not None:
            formats = formats.filter(is_final=is_final)
        return {
            "teams": teams,
            "draw_formats": [
                _draw_format_summary(draw_format, text=include_text)
                for draw_format in formats.order_by("teams", "name", "pk")
            ],
        }

    def get_draw_format(self, draw_format_id: int) -> dict[str, Any]:
        """
        One draw format with its text and its rounds and matches as
        structured data (see ``preview_draw_format``).
        """
        self._staff()
        draw_format = self._draw_format(draw_format_id)
        res = _draw_format_summary(draw_format)
        res["structure"] = _format_structure(
            draw_generator(None, draw_format), draw_format.teams
        )
        return {"draw_format": res}

    def preview_draw_format(
        self, text: str, teams: int | None = None
    ) -> dict[str, Any]:
        """
        Check draw format text without saving it: the same validation as
        ``create_draw_format`` (an invalid line is reported by its 0-based
        line number), then its rounds and matches as structured data (match
        id, home and away references, label). With ``teams`` it also reports
        the numbers that would be byes and how many of the possible pairings
        of that many teams the format covers. Warnings flag a team playing
        twice in a round and a W/L reference to a match that is not in an
        earlier round.
        """
        self._staff()
        return {"structure": _format_structure(self._parse_draw_format(text), teams)}

    @tool_annotations()
    def create_draw_format(
        self,
        name: str,
        text: str,
        teams: int | None = None,
        is_final: bool = False,
    ) -> dict[str, Any]:
        """
        Save a draw format: a fixture template ``build_draw`` (and the admin
        site's Draw Generation wizard) turns into matches. Formats are shared
        by every competition; ``teams`` is how many teams it is for and
        ``is_final`` marks a finals format. Check text first with
        ``preview_draw_format``.

        Syntax, one statement per line:

        - ``ROUND [label]`` starts a round, for example ``ROUND`` or
          ``ROUND Semi Finals``; every round of a draw is played on its own
          date (weekly seasons) or slot of the day (tournaments).
        - ``id: home vs away [label]`` is a match. ``id`` is a number unique
          in the format, used by W/L references; the label is optional and
          defaults to the round's label.

        Team references:

        - ``1`` .. ``n``: the n-th team of the stage or pool (in a first
          stage, the teams in their division or pool order). A number with
          no team (7 teams in an 8-team format) is a bye.
        - ``P1``: 1st on the ladder of the stage this one follows.
        - ``G1P1``: 1st of pool (group) 1 of that stage.
        - ``S1G1P2``: 2nd of pool 1 of stage 1.
        - ``W1`` / ``L1``: winner / loser of match 1 of this format, which
          must be in an earlier round.

        A round robin for 4 teams::

            ROUND
            1: 1 vs 2
            2: 3 vs 4
            ROUND
            3: 1 vs 3
            4: 2 vs 4
            ROUND
            5: 1 vs 4
            6: 2 vs 3

        Finals (top 4 of the regular season)::

            ROUND Semi Finals
            1: P1 vs P4 Semi 1
            2: P2 vs P3 Semi 2
            ROUND Grand Final
            3: W1 vs W2 Final

        Invalid text is refused with the admin form's message, naming the
        0-based numbers of the offending lines.
        """
        self._require("add", DrawFormat)
        self._parse_draw_format(text)
        draw_format = self._save(
            DrawFormatForm,
            DrawFormat(),
            {"name": name, "text": text, "teams": teams, "is_final": is_final},
        )
        return {"saved": True, "draw_format": _draw_format_summary(draw_format)}

    @tool_annotations(idempotent=True)
    def update_draw_format(
        self,
        draw_format_id: int,
        name: str | None = None,
        text: str | None = None,
        teams: int | None = None,
        is_final: bool | None = None,
    ) -> dict[str, Any]:
        """
        Change a draw format (syntax as for ``create_draw_format``). Only the
        arguments given are changed. Matches already built from it are not
        affected.
        """
        draw_format = self._draw_format(draw_format_id)
        self._require("change", DrawFormat, draw_format)
        if text is not None:
            self._parse_draw_format(text)
        draw_format = self._save(
            DrawFormatForm,
            draw_format,
            {"name": name, "text": text, "teams": teams, "is_final": is_final},
        )
        return {"saved": True, "draw_format": _draw_format_summary(draw_format)}

    @tool_annotations(destructive=True)
    def delete_draw_format(self, draw_format_id: int) -> dict[str, Any]:
        """
        Delete a draw format. Formats are shared by every competition, so
        this needs the delete permission on draw formats. Matches already
        built from the format are not affected: a draw keeps no link to the
        format it was built from.
        """
        draw_format = self._draw_format(draw_format_id)
        self._require("delete", DrawFormat, draw_format)
        return self._delete(f"draw format {draw_format.name}", draw_format)

    # ======================================================================
    # Exclusion dates
    # ======================================================================

    def _matches_on(self, matches, dates):
        now, today = self._now()
        return [
            dict(_compact_match(match, now, today), division_id=match.stage.division_id)
            for match in matches.filter(date__in=dates)
            .select_related("stage")
            .order_by("date", "time", "pk")
        ]

    def _add_exclusions(self, manager, model, owner, dates, matches):
        dates = sorted(set(dates or []))
        if not dates:
            raise ToolError("Give one or more dates to exclude.")
        self._require("add", model)
        with transaction.atomic():
            # Locking the season makes "already excluded" exact (a concurrent
            # call adding the same date waits, then sees it) and keeps a
            # scheduler from putting a match on a date being excluded.
            self._lock_seasons([self._owner_season_id(owner)])
            existing = set(
                manager.filter(date__in=dates).values_list("date", flat=True)
            )
            added = [date for date in dates if date not in existing]
            for date in added:
                manager.create(date=date)
        return {
            "saved": True,
            "added": [d.isoformat() for d in added],
            "already_excluded": [d.isoformat() for d in sorted(existing)],
            "exclusion_dates": [_exclusion_summary(e) for e in manager.all()],
            "matches_on_excluded_dates": self._matches_on(matches, dates),
        }

    def _delete_exclusions(self, manager, model, owner, dates):
        dates = sorted(set(dates or []))
        if not dates:
            raise ToolError("Give one or more dates to stop excluding.")
        self._require("delete", model)
        with transaction.atomic():
            # As when adding: under the season lock the report matches what
            # this call actually deleted.
            self._lock_seasons([self._owner_season_id(owner)])
            doomed = manager.filter(date__in=dates)
            removed = sorted(doomed.values_list("date", flat=True))
            doomed.delete()
        return {
            "deleted": [d.isoformat() for d in removed],
            "not_excluded": [d.isoformat() for d in dates if d not in removed],
            "exclusion_dates": [_exclusion_summary(e) for e in manager.all()],
        }

    def list_season_exclusion_dates(self, season_id: int) -> dict[str, Any]:
        """
        The dates excluded for a season (no matches are scheduled on them;
        ``build_draw`` skips them).
        """
        self._staff()
        season = self._season(season_id)
        return {
            "season": _ref(season),
            "exclusion_dates": [_exclusion_summary(e) for e in season.exclusions.all()],
        }

    @tool_annotations(idempotent=True)
    def add_season_exclusion_dates(
        self, season_id: int, dates: list[datetime.date]
    ) -> dict[str, Any]:
        """
        Exclude dates for every division of a season, for example a
        Christmas break: ``dates=["2026-12-23", "2026-12-30", "2027-01-06"]``.
        A date already excluded is left as it is. ``build_draw`` skips
        excluded dates and no tool will schedule a match on one. Matches
        already on an excluded date are not moved: they are listed in
        ``matches_on_excluded_dates`` for you to reschedule.
        """
        season = self._season(season_id)
        return self._add_exclusions(
            season.exclusions,
            SeasonExclusionDate,
            season,
            dates,
            Match.objects.filter(stage__division__season=season),
        )

    @tool_annotations(destructive=True)
    def delete_season_exclusion_dates(
        self, season_id: int, dates: list[datetime.date]
    ) -> dict[str, Any]:
        """
        Stop excluding dates for a season. Dates that are not excluded are
        reported in ``not_excluded``.
        """
        season = self._season(season_id)
        return self._delete_exclusions(
            season.exclusions, SeasonExclusionDate, season, dates
        )

    def list_division_exclusion_dates(self, division_id: int) -> dict[str, Any]:
        """
        The dates excluded for one division, and those excluded for its whole
        season.
        """
        self._staff()
        division = self._division(division_id)
        return {
            "division": _ref(division),
            "exclusion_dates": [
                _exclusion_summary(e) for e in division.exclusions.all()
            ],
            "season_exclusion_dates": [
                e.date.isoformat() for e in division.season.exclusions.all()
            ],
        }

    @tool_annotations(idempotent=True)
    def add_division_exclusion_dates(
        self, division_id: int, dates: list[datetime.date]
    ) -> dict[str, Any]:
        """
        Exclude dates for one division only (as ``add_season_exclusion_dates``
        does for a season). Matches of the division already on those dates
        are listed in ``matches_on_excluded_dates``, not moved.
        """
        division = self._division(division_id)
        return self._add_exclusions(
            division.exclusions,
            DivisionExclusionDate,
            division,
            dates,
            Match.objects.filter(stage__division=division),
        )

    @tool_annotations(destructive=True)
    def delete_division_exclusion_dates(
        self, division_id: int, dates: list[datetime.date]
    ) -> dict[str, Any]:
        """Stop excluding dates for a division."""
        division = self._division(division_id)
        return self._delete_exclusions(
            division.exclusions, DivisionExclusionDate, division, dates
        )

    # ======================================================================
    # Time slots
    # ======================================================================

    def _timeslot(self, pk):
        return self._get(
            SeasonMatchTime.objects.select_related("season__competition"),
            pk,
            "time slot",
        )

    def list_timeslots(self, season_id: int) -> dict[str, Any]:
        """
        The time slot rules of a season (see ``create_timeslot``); use
        ``get_timeslots`` for the kick-off times they produce.
        """
        self._staff()
        season = self._season(season_id)
        return {
            "season": _ref(season),
            "timeslots": [
                _timeslot_summary(t) for t in season.timeslots.order_by("start", "pk")
            ],
        }

    def get_timeslots(
        self, season_id: int, date: datetime.date | None = None
    ) -> dict[str, Any]:
        """
        The kick-off times a season's time slot rules produce, on ``date``
        (rules with a ``start_date`` after it or an ``end_date`` before it do
        not apply) or, without a date, from every rule. An empty list with no
        rules means any time is allowed.
        """
        self._staff()
        season = self._season(season_id)
        validator = ScheduleValidator()
        return {
            "season": _ref(season),
            "date": _iso(date),
            "rules": season.timeslots.count(),
            "times": [_hhmm(t) for t in validator.timeslots(season, date)],
        }

    @tool_annotations()
    def create_timeslot(
        self,
        season_id: int,
        start: datetime.time,
        interval: int,
        count: int,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
    ) -> dict[str, Any]:
        """
        Add a time slot rule to a season: ``count`` kick-off times starting
        at ``start``, ``interval`` minutes apart. For example
        ``start="18:40", interval=50, count=3`` gives 18:40, 19:30 and 20:20.
        ``start_date`` / ``end_date`` limit the dates the rule applies to.

        Once a season has any rule, every match time must be one of the
        slots for its date (several rules add up); a season without rules
        accepts any time.
        """
        season = self._season(season_id)
        self._require("add", SeasonMatchTime)
        with transaction.atomic():
            # A time slot rule decides which times are valid: change it only
            # while no scheduling call is validating against it.
            self._lock_seasons([season.pk])
            timeslot = self._save(
                SeasonMatchTimeForm,
                SeasonMatchTime(season=season),
                {
                    "start": start,
                    "interval": interval,
                    "count": count,
                    "start_date": start_date,
                    "end_date": end_date,
                },
            )
        return {
            "saved": True,
            "timeslot": _timeslot_summary(timeslot),
            "times": [
                _hhmm(t) for t in ScheduleValidator().timeslots(season, start_date)
            ],
        }

    @tool_annotations(idempotent=True)
    def update_timeslot(
        self,
        timeslot_id: int,
        start: datetime.time | None = None,
        interval: int | None = None,
        count: int | None = None,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
    ) -> dict[str, Any]:
        """
        Change a time slot rule (see ``create_timeslot``). Only the arguments
        given are changed. Matches already scheduled are not moved.
        """
        timeslot = self._timeslot(timeslot_id)
        self._require("change", SeasonMatchTime, timeslot)
        with transaction.atomic():
            self._lock_seasons([timeslot.season_id])
            # Another call may have changed the rule while this one waited.
            timeslot = self._save(
                SeasonMatchTimeForm,
                self._timeslot(timeslot.pk),
                {
                    "start": start,
                    "interval": interval,
                    "count": count,
                    "start_date": start_date,
                    "end_date": end_date,
                },
            )
        return {"saved": True, "timeslot": _timeslot_summary(timeslot)}

    @tool_annotations(destructive=True)
    def delete_timeslot(self, timeslot_id: int) -> dict[str, Any]:
        """
        Delete a time slot rule. When a season has no rules left any time is
        allowed again.
        """
        timeslot = self._timeslot(timeslot_id)
        self._require("delete", SeasonMatchTime, timeslot)
        with transaction.atomic():
            self._lock_seasons([timeslot.season_id])
            return self._delete(f"time slot {timeslot.pk}", timeslot)

    # ======================================================================
    # Building draws
    # ======================================================================

    def _build_plan(self, index, spec):
        """Resolve and check one ``BuildSpec`` before anything is built."""

        def fail(message):
            raise ToolError(f"build {index}: {message}")

        if (spec.stage_id is None) == (spec.pool_id is None):
            fail("give exactly one of stage_id or pool_id.")
        if (spec.draw_format_id is None) == (spec.draw_format_text is None):
            fail("give exactly one of draw_format_id or draw_format_text.")
        try:
            if spec.pool_id is not None:
                target = self._pool(spec.pool_id)
                stage, pool = target.stage, target
            else:
                target = stage = self._stage(spec.stage_id)
                pool = None
                if stage.pools.exists():
                    fail(
                        f"stage {stage.title} has pools; build each of its pools "
                        "(pool_id) instead."
                    )
            if spec.draw_format_id is not None:
                draw_format = self._draw_format(spec.draw_format_id)
                text = draw_format.text
            else:
                draw_format, text = None, spec.draw_format_text
            generator = self._parse_draw_format(text)
        except ToolError as exc:
            if str(exc).startswith(f"build {index}: "):
                raise
            fail(str(exc))

        structure = _format_structure(generator)
        for warning in structure["warnings"]:
            if "is not in an earlier round" in warning:
                fail(warning)
        season = stage.division.season
        start_date = spec.start_date or season.start_date
        if start_date is None:
            fail("give a start_date; the season has no start date.")
        teams = draw_target_team_count(target)
        if teams == 0 and structure["highest_team_number"]:
            fail(
                f"{target.title} has no teams for the format's numbered "
                "references (add teams, or place them in the pool with "
                "update_pool)."
            )
        warnings = []
        if (
            draw_format is not None
            and draw_format.teams
            and not suitable_draw_formats(teams).filter(pk=draw_format.pk).exists()
        ):
            warnings.append(
                f"Draw format {draw_format.name} is for {draw_format.teams} teams; "
                f"{target.title} has {teams}."
            )
        return {
            "index": index,
            "target": target,
            "stage": stage,
            "pool": pool,
            "draw_format": draw_format,
            "text": text,
            "spec": spec,
            "start_date": start_date,
            "warnings": warnings,
        }

    def _clear_draw(self, index, matches):
        """
        Delete the matches of a stage or pool that have no result, keeping
        those that do.
        """
        resulted = matches.filter(
            Q(home_team_score__isnull=False)
            | Q(away_team_score__isnull=False)
            | Q(is_forfeit=True)
            | Q(bye_processed=True)
        )
        kept = sorted(resulted.values_list("pk", flat=True))
        doomed = Match.objects.filter(
            pk__in=matches.exclude(pk__in=kept).values_list("pk", flat=True)
        )
        streamed = sorted(doomed.filter(live_stream=True).values_list("pk", flat=True))
        if streamed:
            plural, verb = ("", "is") if len(streamed) == 1 else ("es", "are")
            raise ToolError(
                f"build {index}: match{plural} "
                f"{', '.join(str(pk) for pk in streamed)} {verb} live streamed; "
                "disable the live stream before replacing the draw."
            )
        deleted = doomed.count()
        # The matches being replaced may refer to each other (W/L evals).
        doomed.update(home_team_eval_related=None, away_team_eval_related=None)
        try:
            doomed.delete()
        except ProtectedError as exc:
            referrers = ", ".join(
                sorted(
                    f"match {o.pk}"
                    for o in exc.protected_objects
                    if isinstance(o, Match)
                )
            )
            raise ToolError(
                f"build {index}: the draw cannot be replaced while other matches "
                f"refer to it (W/L evals): {referrers}."
            )
        return {"deleted": deleted, "kept_with_results": kept}

    @staticmethod
    def _draw_side(match, side, refs, with_ids):
        team = getattr(match, f"{side}_team")
        if team is not None:
            return {"team_id": team.pk, "title": team.title}
        undecided = getattr(match, f"{side}_team_undecided")
        if undecided is not None:
            return {"undecided_team_id": undecided.pk, "title": undecided.title}
        team_eval = getattr(match, f"{side}_team_eval")
        if team_eval:
            res = {
                "eval": team_eval,
                "title": getattr(match, f"get_{side}_team_plain")(),
            }
            related = getattr(match, f"{side}_team_eval_related")
            if related is not None:
                res["eval_ref"] = refs.get(id(related))
                if with_ids:
                    res["eval_related_id"] = related.pk
            return res
        if match.is_bye:
            return {"bye": True}
        return {"title": "TBA"}

    def _draw_rows(self, matches, refs, with_ids):
        rows = []
        for match in matches:
            row = {
                "ref": refs[id(match)],
                "round": match.round,
                "date": _iso(match.date),
                "pool_id": match.stage_group_id,
                "label": match.label or None,
                "is_bye": match.is_bye,
                "home": self._draw_side(match, "home", refs, with_ids),
                "away": self._draw_side(match, "away", refs, with_ids),
            }
            if with_ids:
                row = {"id": match.pk, **row}
            rows.append(row)
        return rows

    def _build(self, plan, *, replace_existing, dry_run, verbose):
        index, target, spec = plan["index"], plan["target"], plan["spec"]
        existing = target.matches.all()
        replaced = None
        if existing.exists():
            if not replace_existing:
                raise ToolError(
                    f"build {index}: {target.title} already has "
                    f"{existing.count()} matches; pass replace_existing=true to "
                    "replace those without results."
                )
            self._require("delete", Match)
            replaced = self._clear_draw(index, existing)

        matches = generate_stage_draw(
            target,
            plan["draw_format"] or plan["text"],
            plan["start_date"],
            spec.rounds,
            spec.offset,
            alternate_home_away_on_repeat=spec.alternate_home_away_on_repeat,
        )
        validator = ScheduleValidator()
        errors = []
        # Ladder and pool positions must resolve as Match.eval will resolve
        # them, before anything is saved or described.
        checked = {}
        for match in matches:
            for side in ("home", "away"):
                team_eval = getattr(match, f"{side}_team_eval")
                if not team_eval or team_eval in ("W", "L"):
                    continue
                if team_eval not in checked:
                    checked[team_eval] = position_eval_error(plan["stage"], team_eval)
                if checked[team_eval]:
                    errors.append(f"round {match.round}: {checked[team_eval]}")
        if errors:
            raise ToolError(f"build {index}: " + " ".join(dict.fromkeys(errors)))
        for match in matches:
            # Weekly dates come from the recurrence rule as midnight in the
            # current time zone; the match is played on that day.
            if isinstance(match.date, datetime.datetime):
                match.date = match.date.date()
            for error in validator.errors(match, time=False, clashes=False):
                errors.append(f"round {match.round} on {_iso(match.date)}: {error}")
        if errors:
            raise ToolError(f"build {index}: " + " ".join(dict.fromkeys(errors)))
        matches.save()

        refs = {id(m): f"{m.round}.{m.descriptor.match_id}" for m in matches}
        dates = [m.date for m in matches if m.date is not None]
        rounds = [m.round for m in matches]
        res = {
            "index": index,
            "stage": _ref(plan["stage"]),
            "pool": _ref(plan["pool"]),
            "draw_format": (
                _draw_format_summary(plan["draw_format"], text=False)
                if plan["draw_format"] is not None
                else None
            ),
            "start_date": _iso(plan["start_date"]),
            "matches": len(matches),
            "byes": sum(1 for m in matches if m.is_bye),
            "first_round": min(rounds, default=None),
            "last_round": max(rounds, default=None),
            "first_date": _iso(min(dates, default=None)),
            "last_date": _iso(max(dates, default=None)),
        }
        if not dry_run:
            res["match_ids"] = [m.pk for m in matches]
        if dry_run or verbose:
            res["rows"] = self._draw_rows(matches, refs, with_ids=not dry_run)
        if replaced is not None:
            res["replaced"] = replaced
        if plan["warnings"]:
            res["warnings"] = plan["warnings"]
        return res

    @tool_annotations(destructive=True)
    def build_draw(
        self,
        builds: list[BuildSpec],
        dry_run: bool = False,
        replace_existing: bool = False,
        verbose: bool = False,
    ) -> dict[str, Any]:
        """
        Build the matches of one or more stages or pools from draw formats,
        as the admin site's Draw Generation wizard does, in one atomic call
        (up to 50 builds; all are saved or none).

        Each build gives the stage (``stage_id``, a stage without pools) or
        pool (``pool_id``) to build, a format (``draw_format_id`` from
        ``list_draw_formats``, or ``draw_format_text``; see
        ``create_draw_format`` for the syntax), the ``start_date`` of the
        first round (default: the season's start date), ``rounds`` (default:
        one pass of the format; more rounds repeat it, so a 7-round format
        for 8 teams gives a 14-round double round robin with ``rounds=14``),
        an ``offset`` added to the round numbers, and
        ``alternate_home_away_on_repeat`` to swap home and away on every
        second pass through the format.

        Dates follow the season's mode: one round a week in a weekly season,
        rounds packed ``games_per_day`` to a day in a tournament, always
        skipping the season's and the division's excluded dates. Times and
        grounds are not set: use ``schedule_matches`` or ``auto_schedule``.
        Numbered references are the teams of the stage or pool; finals
        stages use P/G..P/W/L references (no teams needed), which build with
        their evals wired: a ``W1`` side refers to the match built from
        line 1, and round numbers carry on from the stage before (builds of
        earlier stages in the same call are made first, whatever their order
        in ``builds``).

        The same inputs always build the same matches. ``dry_run`` builds
        and reports the plan without saving it: for each build, ``rows``
        with each match's ``ref`` ("round.format match id"), round, date,
        pool, label and sides (a team, an undecided team, an eval with the
        ``eval_ref`` of the match it refers to, or a bye) — exactly what a
        real run saves. A real run reports per build how many matches were
        created, their ``match_ids``, rounds and date range; ``verbose``
        adds the rows, with match ids.

        A stage or pool that already has matches is refused unless
        ``replace_existing``, which deletes its matches that have no result
        (never one with a result, which is kept and reported) before
        building.

        Example: ``builds=[{"stage_id": 12, "draw_format_id": 3,
        "start_date": "2026-10-07", "rounds": 12}, {"stage_id": 13,
        "draw_format_id": 9, "start_date": "2027-01-13"}]``.
        """
        self._staff()
        if not builds:
            raise ToolError("Give one or more builds.")
        if len(builds) > MAX_BUILDS:
            raise ToolError(f"Give at most {MAX_BUILDS} builds at once.")
        specs = [
            _coerce(BuildSpec, build, f"build {index}")
            for index, build in enumerate(builds)
        ]
        self._require("add", Match)
        plans = [self._build_plan(index, spec) for index, spec in enumerate(specs)]
        seen = {}
        for plan in plans:
            # A stage with pools is built pool by pool, so a stage and one of
            # its pools are never both targets.
            key = (type(plan["target"]), plan["target"].pk)
            if key in seen:
                raise ToolError(
                    f"builds {seen[key]} and {plan['index']} build the same "
                    f"{_label(plan['target'])}."
                )
            seen[key] = plan["index"]
        with transaction.atomic():
            # Without the lock two concurrent calls could both find a target
            # empty and build it twice (nothing in the database prevents it).
            self._lock_seasons(plan["stage"].division.season_id for plan in plans)
            # A later stage numbers its rounds on from the stage before it,
            # so build earlier stages first; report in the order given.
            built = {
                plan["index"]: self._build(
                    plan,
                    replace_existing=replace_existing,
                    dry_run=dry_run,
                    verbose=verbose,
                )
                for plan in sorted(
                    plans, key=lambda plan: (plan["stage"].order, plan["index"])
                )
            }
            results = [built[plan["index"]] for plan in plans]
            if dry_run:
                transaction.set_rollback(True)
        return {
            "dry_run": dry_run,
            "saved": not dry_run,
            "matches": sum(r["matches"] for r in results),
            "builds": results,
        }

    # ======================================================================
    # Batch scheduling
    # ======================================================================

    def _schedule_batch(self, entries, *, ignore_clashes, atomic, refused=False):
        """
        Validate (and, unless refused, save) a batch of ``(index, match_id,
        changes)`` entries against each other and the database. Returns the
        saved matches by index and the failures by index.

        When not ``atomic``, an entry that fails stays where it is, so the
        others are checked again against its current place until no new
        failure appears. ``refused`` validates (to report every failure)
        without saving anything.
        """
        failed = {}
        moving = {}
        seasons = set()
        for index, match_id, __ in entries:
            if match_id in moving.values():
                failed[index] = f"match {match_id} is given more than once."
                continue
            try:
                match = self._match(match_id)
                self._require("change", Match, match)
            except ToolError as exc:
                failed[index] = str(exc)
                continue
            moving[index] = match.pk
            seasons.add(match.stage.division.season_id)
        with transaction.atomic():
            self._lock_seasons(seasons)
            saved = self._schedule_locked(
                entries, failed, moving, ignore_clashes, atomic, refused
            )
        for match in saved.values():
            if match.live_stream:
                self._sync_match_live_stream(match)
        return saved, failed

    def _schedule_locked(
        self, entries, failed, moving, ignore_clashes, atomic, refused
    ):
        """The body of ``_schedule_batch``, run under the season locks."""
        places = {}
        while True:
            validator = ScheduleValidator(
                ignore_clashes=ignore_clashes,
                moving={pk for index, pk in moving.items() if index not in failed},
            )
            validator.prefetch_clashes(
                team_id
                for pair in Match.objects.filter(pk__in=moving.values()).values_list(
                    "home_team_id", "away_team_id"
                )
                for team_id in pair
            )
            forms, new_failures = {}, {}
            for index, match_id, changes in entries:
                if index in failed:
                    continue
                match = self._match(match_id)
                season_id = match.stage.division.season_id
                try:
                    form = self._reschedule(
                        match,
                        ignore_clashes=ignore_clashes,
                        validator=validator,
                        places=places.get(season_id),
                        save=False,
                        description=f"item {index} (match {match.pk})",
                        **changes,
                    )
                except ToolError as exc:
                    new_failures[index] = str(exc)
                    continue
                places.setdefault(season_id, form.fields["play_at"].queryset)
                forms[index] = form
            failed.update(new_failures)
            if atomic or not new_failures:
                break
        if refused or (atomic and failed):
            return {}
        return {index: form.save() for index, form in sorted(forms.items())}

    @staticmethod
    def _failures(failed, entries):
        match_ids = {index: match_id for index, match_id, __ in entries}
        return [
            {"index": index, "match_id": match_ids.get(index), "error": failed[index]}
            for index in sorted(failed)
        ]

    def _refuse_batch(self, failed, entries, total):
        lines = [
            f"item {f['index']} (match {f['match_id']}): {f['error']}"
            for f in self._failures(failed, entries)
        ]
        plural = "" if total == 1 else "s"
        details = "\n".join(lines)
        raise ToolError(
            f"Nothing was scheduled: {len(failed)} of {total} item{plural} "
            f"failed.\n{details}"
        )

    @tool_annotations(idempotent=True, open_world=True)
    def schedule_matches(
        self,
        items: list[ScheduleItem],
        ignore_clashes: bool = False,
        atomic: bool = True,
        verbose: bool = False,
    ) -> dict[str, Any]:
        """
        Set the date, time and/or place of many matches in one call (up to
        500 items), for example a whole night or a whole season after
        ``build_draw``: ``items=[{"match_id": 451, "time": "18:40",
        "place_id": 22}, {"match_id": 452, "time": "18:40", "place_id":
        23}, ...]``. Each item takes the arguments of ``reschedule_match``
        and the same rules apply to every item: excluded dates, the season's
        time slots, the teams' time preferences, and (unless
        ``ignore_clashes``) clashes, checked against the database and
        against the other items, so two items on the same ground at the
        same time are refused.

        With ``atomic`` (the default) nothing is saved unless every item is
        valid, and the error lists every failing item by its 0-based index.
        Without it the valid items are saved and the failures reported.
        The response is compact unless ``verbose``.
        """
        self._staff()
        if not items:
            raise ToolError("Give one or more items.")
        if len(items) > MAX_SCHEDULE_ITEMS:
            raise ToolError(
                f"Give at most {MAX_SCHEDULE_ITEMS} items at once; split the batch."
            )
        entries = []
        failed = {}
        for index, item in enumerate(items):
            try:
                item = _coerce(ScheduleItem, item, f"item {index}")
            except ToolError as exc:
                failed[index] = str(exc)
                continue
            changes = {"date": item.date, "time": item.time, "place_id": item.place_id}
            if all(value is None for value in changes.values()):
                failed[index] = "give a date, time or place_id to change."
            entries.append((index, item.match_id, changes))
        saved, batch_failed = self._schedule_batch(
            [e for e in entries if e[0] not in failed],
            ignore_clashes=ignore_clashes,
            atomic=atomic,
            refused=atomic and bool(failed),
        )
        failed.update(batch_failed)
        if atomic and failed:
            self._refuse_batch(failed, entries, len(items))
        return {
            "saved": len(saved),
            "failed": self._failures(failed, entries),
            "matches": [self._match_result(match, verbose) for match in saved.values()],
        }

    @tool_annotations(idempotent=True, open_world=True)
    def auto_schedule(
        self,
        season_id: int,
        date: datetime.date,
        place_ids: list[int],
        stage_ids: list[int] | None = None,
        ignore_clashes: bool = False,
        dry_run: bool = False,
        verbose: bool = False,
    ) -> dict[str, Any]:
        """
        Give the unscheduled matches of a season on ``date`` (those without
        a time or a place; byes are skipped) a time slot and a ground from
        ``place_ids``, optionally only those of ``stage_ids``. The season
        must have time slots (``create_timeslot``).

        The rule is deterministic: matches are taken in division, stage,
        pool, round and id order, and each takes the first free cell of the
        grid scanning the date's time slots earliest first and, within a
        slot, the places in the order of ``place_ids``. A cell that would
        break a scheduling rule for that match (a team's time preference, a
        clash) is skipped for it. Cells already used by scheduled matches
        are left alone. Matches that fit nowhere are listed in
        ``unscheduled`` with the reason. ``dry_run`` reports the assignment
        without saving it.
        """
        self._staff()
        season = self._season(season_id)
        if not place_ids:
            raise ToolError("Give the place_ids (grounds) to schedule on.")
        if len(set(place_ids)) != len(place_ids):
            raise ToolError("Each place may be given only once.")
        places = [self._place_obj(season, place_id) for place_id in place_ids]
        # Hold the season lock from reading the time slots and free cells
        # until they are saved, so a concurrent scheduler (or a change to the
        # time slots) cannot invalidate them.
        with transaction.atomic():
            self._lock_seasons([season.pk])
            validator = ScheduleValidator(ignore_clashes=ignore_clashes)
            if not validator.has_timeslot_rules(season):
                raise ToolError(
                    "auto_schedule fills the season's time slots and this season "
                    "has none; add them with create_timeslot, or give the times "
                    "with schedule_matches."
                )
            slots = validator.timeslots(season, date)
            if not slots:
                raise ToolError(f"The season has no time slots on {date.isoformat()}.")
            matches = Match.objects.filter(
                stage__division__season=season, date=date, is_bye=False
            ).filter(Q(time__isnull=True) | Q(play_at__isnull=True))
            if stage_ids:
                matches = matches.filter(stage_id__in=stage_ids)
            matches = list(
                matches.order_by(
                    "stage__division__order",
                    "stage__order",
                    F("stage_group__order").asc(nulls_first=True),
                    "round",
                    "pk",
                )
            )
            validator.moving = {match.pk for match in matches}
            validator.prefetch_clashes(
                team_id
                for match in matches
                for team_id in (match.home_team_id, match.away_team_id)
            )
            occupied = set(
                Match.objects.filter(date=date, play_at__in=places, time__in=slots)
                .exclude(pk__in=validator.moving)
                .values_list("time", "play_at_id")
            )
            cells = [
                (time, place)
                for time in slots
                for place in places
                if (time, place.pk) not in occupied
            ]
            forms = []
            unscheduled = []
            choices = None
            for candidate in matches:
                self._require("change", Match, candidate)
                reason = "every time slot and place is taken."
                for cell in list(cells):
                    time, place = cell
                    try:
                        form = self._reschedule(
                            self._match(candidate.pk),
                            time=time,
                            place_id=place.pk,
                            ignore_clashes=ignore_clashes,
                            validator=validator,
                            places=choices,
                            save=False,
                        )
                    except ToolError as exc:
                        reason = str(exc)
                        continue
                    choices = form.fields["play_at"].queryset
                    cells.remove(cell)
                    forms.append(form)
                    break
                else:
                    unscheduled.append({"match_id": candidate.pk, "reason": reason})
            with transaction.atomic():
                saved = [form.save() for form in forms]
                if dry_run:
                    transaction.set_rollback(True)
        if not dry_run:
            for match in saved:
                if match.live_stream:
                    self._sync_match_live_stream(match)
        now, today = self._now()
        return {
            "dry_run": dry_run,
            "date": date.isoformat(),
            "time_slots": [_hhmm(t) for t in slots],
            "scheduled": len(saved),
            "matches": [
                (
                    _compact_match(match, now, today)
                    if dry_run or not verbose
                    else self._admin_match(match)
                )
                for match in saved
            ],
            "unscheduled": unscheduled,
        }

    # ======================================================================
    # Live streaming
    # ======================================================================

    def list_season_stream_keys(self, season_id: int) -> dict[str, Any]:
        """
        The stream keys of a season that are not tied to a ground: the pool
        used by ad-hoc live stream events, each with its YouTube stream id,
        the key itself and how many events use it. Requires change
        permission on the season.
        """
        season = self._season(season_id)
        self._require_season_access(season)
        return {
            "season": _ref(season),
            "stream_keys": [
                _stream_key_summary(key) for key in season.live_stream_keys.all()
            ],
        }

    def list_season_stream_events(self, season_id: int) -> dict[str, Any]:
        """
        The ad-hoc live stream events of a season (broadcasts that are not
        a match, such as an opening ceremony), with their times in the
        season's time zone, the stream key each uses and the video link.
        """
        self._staff()
        season = self._season(season_id)
        return {
            "season": _ref(season),
            "events": [
                _stream_event_summary(event)
                for event in season.live_stream_events.select_related(
                    "season", "stream_key"
                ).order_by("start", "pk")
            ],
        }

    def list_streamed_grounds(self, season_id: int) -> dict[str, Any]:
        """
        The grounds of a season that are live streamed (camera positions),
        each with its YouTube stream id and stream key and how many upcoming
        matches on it are being streamed. Requires change permission on the
        season.
        """
        season = self._season(season_id)
        self._require_season_access(season)
        now, __ = self._now()
        grounds = []
        for ground in (
            Ground.objects.filter(venue__season=season, live_stream=True)
            .select_related("venue")
            .order_by("venue__order", "order")
        ):
            res = _ground_summary(ground, keys=True)
            res["upcoming_streamed_matches"] = self._streamed_usages(
                ground, now
            ).count()
            grounds.append(res)
        return {"season": _ref(season), "grounds": grounds}

    @staticmethod
    def _streamed_usages(ground, now):
        return Match.objects.filter(play_at=ground, live_stream=True).filter(
            Q(datetime__gte=now) | Q(datetime__isnull=True)
        )

    @tool_annotations(open_world=True)
    def create_season_stream_key(self, season_id: int, title: str) -> dict[str, Any]:
        """
        Create a stream key for ad-hoc events in a live streamed season,
        titled for the camera or production position that will use it. The
        stream is created on YouTube, so the season needs credentials and
        authorisation.
        """
        season = self._season(season_id)
        self._require("add", LiveStreamKey)
        if not season.live_stream:
            raise ToolError("Live streaming is not enabled for this season.")
        youtube = self._youtube(season)

        def pre_save(obj):
            stream = self._youtube_call(
                youtube.liveStreams().insert(
                    part="snippet,cdn", body=_stream_body(season, obj.title)
                )
            )
            obj.external_identifier = stream["id"]
            obj.stream_key = stream["cdn"]["ingestionInfo"]["streamName"]
            logger.info("YouTube stream %(id)r inserted", stream)

        key = self._save(
            LiveStreamKeyForm,
            LiveStreamKey(season=season),
            {"title": title},
            pre_save=pre_save,
        )
        return {"saved": True, "stream_key": _stream_key_summary(key)}

    @tool_annotations(destructive=True, open_world=True)
    def delete_season_stream_key(
        self, season_id: int, stream_key_id: str
    ) -> dict[str, Any]:
        """
        Delete an ad-hoc stream key of a season (``stream_key_id`` is the
        ``id`` from ``list_season_stream_keys``). Refused while any live
        stream event still uses it. The stream is removed from YouTube
        first; one already gone counts as removed.
        """
        season = self._season(season_id)
        key = self._get(season.live_stream_keys.all(), stream_key_id, "stream key")
        self._require("delete", LiveStreamKey, key)
        used_by = key.live_stream_events.count()
        if used_by:
            raise ToolError(
                f"This stream key is used by {used_by} live stream "
                f"event{'' if used_by == 1 else 's'}; reassign or delete them first."
            )
        youtube = self._youtube(season)
        self._youtube_delete(youtube, "liveStreams", key.external_identifier)
        return self._delete(f"stream key {key.title}", key)

    @tool_annotations(open_world=True)
    def enable_ground_live_stream(self, ground_id: int) -> dict[str, Any]:
        """
        Make a ground a live streamed camera position: a YouTube stream is
        created for it and its stream key returned for the camera operator.
        The season must have live streaming enabled with YouTube credentials.
        """
        ground = self._ground_obj(ground_id)
        self._require("change", Ground, ground)
        season = ground.venue.season
        if not season.live_stream:
            raise ToolError("Live streaming is not enabled for this season.")
        if ground.live_stream:
            raise ToolError("This ground is already live streamed.")
        self._youtube(season)
        ground = self._save_ground(ground, {"live_stream": True})
        return {"saved": True, "ground": _ground_summary(ground, keys=True)}

    @tool_annotations(destructive=True, open_world=True)
    def disable_ground_live_stream(self, ground_id: int) -> dict[str, Any]:
        """
        Stop live streaming from a ground and remove its YouTube stream and
        key. Refused while any upcoming match on the ground is set to be
        live streamed; disable those first.
        """
        ground = self._ground_obj(ground_id)
        self._require("change", Ground, ground)
        if not ground.live_stream:
            raise ToolError("This ground is not live streamed.")
        now, __ = self._now()
        usages = self._streamed_usages(ground, now).count()
        if usages:
            plural, verb = ("", "is") if usages == 1 else ("es", "are")
            raise ToolError(
                f"{usages} upcoming match{plural} on this ground {verb} set to be "
                "live streamed; disable their live streams first."
            )
        if ground.external_identifier:
            self._youtube(ground.venue.season)
        ground = self._save_ground(ground, {"live_stream": False})
        return {"saved": True, "ground": _ground_summary(ground, keys=True)}

    @tool_annotations(open_world=True)
    def enable_match_live_stream(self, match_id: int) -> dict[str, Any]:
        """
        Schedule the live stream of a match. The match must be played on a
        ground that is live streamed (has a stream key) in a season with live
        streaming enabled; its YouTube broadcast is created and bound to the
        ground's stream when the season has credentials.
        """
        match = self._match(match_id)
        self._require("change", Match, match)
        season = match.stage.division.season
        if not season.live_stream:
            raise ToolError("Live streaming is not enabled for this season.")
        if match.live_stream:
            raise ToolError("This match is already set to be live streamed.")
        ground = _ground(match.play_at)
        if ground is None or not ground.live_stream or not ground.external_identifier:
            raise ToolError(
                "This match is not scheduled on a live streamed ground. Move it "
                "to a ground with a stream key (see list_streamed_grounds) or "
                "enable live streaming on its ground first."
            )
        match = self._save(MatchStreamForm, match, {"live_stream": True})
        synced = self._sync_match_live_stream(match)
        return {
            "saved": True,
            "live_stream_sync_queued": synced,
            "match": self._admin_match(match),
        }

    @tool_annotations(destructive=True, open_world=True)
    def disable_match_live_stream(self, match_id: int) -> dict[str, Any]:
        """
        Withdraw the live stream of a match that is set to be streamed; its
        YouTube broadcast is removed when the season has credentials.
        """
        match = self._match(match_id)
        self._require("change", Match, match)
        if not match.live_stream:
            raise ToolError("This match is not set to be live streamed.")
        match = self._save(MatchStreamForm, match, {"live_stream": False})
        synced = self._sync_match_live_stream(match)
        return {
            "saved": True,
            "live_stream_sync_queued": synced,
            "match": self._admin_match(match),
        }

    @tool_annotations(idempotent=True, open_world=True)
    def resync_match_live_stream(self, match_id: int) -> dict[str, Any]:
        """
        Bring the YouTube broadcast of a live streamed match into line with
        the match, now rather than queued: the broadcast is created when the
        match has none yet, otherwise its title, description, schedule and
        stream binding are updated (the synchronisation the admin's resync
        action runs; a title YouTube rejects as too long is retried with
        short titles and then, for a match that has a label, without its
        teams). A match whose live stream was withdrawn but still has a
        broadcast has it removed. Safe to repeat: an unchanged match is
        simply updated again. Reports the broadcast id and link and whether
        it was created, updated or removed; a rejection by YouTube is
        reported as the error.
        """
        match = self._match(match_id)
        self._require("change", Match, match)
        season = match.stage.division.season
        if not match.live_stream and not match.external_identifier:
            raise ToolError("This match is not set to be live streamed.")
        self._youtube(season)
        if match.live_stream and match.get_datetime(datetime.timezone.utc) is None:
            raise ToolError("Cannot resync a match without a scheduled date and time.")
        action = self._run_sync(sync_live_stream, match.pk, base_url=self._base_url())
        match = self._match(match.pk)
        return {
            "saved": True,
            "action": action,
            "youtube_broadcast_id": match.external_identifier or None,
            "video_url": (
                f"https://youtu.be/{match.external_identifier}"
                if match.external_identifier
                else None
            ),
            "bound_stream_id": match.live_stream_bind or None,
            "match": self._admin_match(match),
        }

    # -- ad-hoc live stream events ------------------------------------------

    @staticmethod
    def _event_time(season, value):
        """
        A scheduled time of an event. A time given without an offset is in
        the season's time zone, which is how the admin form reads it.
        """
        if value is not None and timezone.is_naive(value):
            tzinfo = season.timezone or timezone.get_current_timezone()
            value = timezone.make_aware(value, tzinfo)
        return value

    def _event_result(self, event, synced):
        return {
            "saved": True,
            "live_stream_sync_queued": synced,
            "event": _stream_event_summary(self._stream_event(event.season, event.pk)),
        }

    @tool_annotations(open_world=True)
    def create_season_stream_event(
        self,
        season_id: int,
        title: str,
        start: datetime.datetime,
        stop: datetime.datetime,
        description: str | None = None,
        stream_key_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Schedule an ad-hoc live stream event of a season (a broadcast that is
        not a match, such as an opening ceremony) from ``start`` to ``stop``
        (to the minute; a time without an offset is in the season's time
        zone), delivered on one of the season's stream keys (``stream_key_id``
        is an ``id`` from ``list_season_stream_keys``). The broadcast is
        created on YouTube straight away (its id becomes the event's id) with
        the season's privacy setting, so the season needs live streaming
        enabled with credentials and authorisation; binding it to the stream
        key and the thumbnail are queued, as in the admin site.
        """
        season = self._season(season_id)
        self._require("add", LiveStreamEvent)
        if not season.live_stream:
            raise ToolError("Live streaming is not enabled for this season.")
        youtube = self._youtube(season)

        def pre_save(obj):
            broadcast = self._youtube_call(
                youtube.liveBroadcasts().insert(
                    part="id,snippet,status,contentDetails",
                    body=build_live_stream_event_body(obj),
                )
            )
            obj.external_identifier = broadcast["id"]
            logger.info("YouTube video %(id)r inserted", broadcast)

        event = self._save(
            LiveStreamEventForm,
            LiveStreamEvent(season=season),
            {
                "title": title,
                "description": description,
                "start": self._event_time(season, start),
                "stop": self._event_time(season, stop),
                "stream_key": stream_key_id,
            },
            pre_save=pre_save,
        )
        return self._event_result(event, self._sync_stream_event(event))

    @tool_annotations(idempotent=True, open_world=True)
    def update_season_stream_event(
        self,
        season_id: int,
        event_id: str,
        title: str | None = None,
        description: str | None = None,
        start: datetime.datetime | None = None,
        stop: datetime.datetime | None = None,
        stream_key_id: str | None = None,
        live_stream: bool | None = None,
    ) -> dict[str, Any]:
        """
        Change an ad-hoc live stream event (``event_id`` is the ``id`` from
        ``list_season_stream_events``). Only the arguments given are changed;
        an empty ``stream_key_id`` detaches the stream key. Setting
        ``live_stream`` to false removes the broadcast from YouTube while
        keeping the event for the records (it cannot be reinstated). The
        broadcast is brought into line by the queued synchronisation when
        the season has credentials; ``resync_season_stream_event`` does it
        right away.
        """
        season = self._season(season_id)
        event = self._stream_event(season, event_id)
        self._require("change", LiveStreamEvent, event)
        with transaction.atomic():
            # Hold the event's row and re-read it, so the save cannot race a
            # concurrent delete (which would resurrect the record under the
            # same primary key) or a synchronisation of the event.
            self._lock_event(event)
            event = self._stream_event(season, event.pk)
            event = self._save(
                LiveStreamEventForm,
                event,
                {
                    "title": title,
                    "description": description,
                    "start": self._event_time(season, start),
                    "stop": self._event_time(season, stop),
                    "stream_key": stream_key_id,
                    "live_stream": live_stream,
                },
            )
        return self._event_result(event, self._sync_stream_event(event))

    @tool_annotations(destructive=True, open_world=True)
    def delete_season_stream_event(
        self, season_id: int, event_id: str
    ) -> dict[str, Any]:
        """
        Delete an ad-hoc live stream event of a season (``event_id`` is the
        ``id`` from ``list_season_stream_events``). The broadcast is removed
        from YouTube first; one already gone counts as removed.
        """
        season = self._season(season_id)
        event = self._stream_event(season, event_id)
        self._require("delete", LiveStreamEvent, event)
        youtube = self._youtube(season)
        with transaction.atomic():
            # Hold the event's row so a queued synchronisation of it either
            # finishes first or finds the record gone, rather than touching
            # the broadcast between its removal and the record's deletion.
            self._lock_event(event)
            self._youtube_delete(youtube, "liveBroadcasts", event.external_identifier)
            return self._delete(f"live stream event {event.title}", event)

    @staticmethod
    def _lock_event(event):
        """
        Take the row lock on ``event`` (inside the caller's transaction) that
        ``sync_live_stream_event`` takes, serialising the caller with any
        synchronisation, update or deletion of the same event.
        """
        list(
            LiveStreamEvent.objects.select_for_update()
            .filter(pk=event.pk)
            .order_by()
            .values_list("pk", flat=True)
        )

    @tool_annotations(idempotent=True, open_world=True)
    def resync_season_stream_event(
        self, season_id: int, event_id: str
    ) -> dict[str, Any]:
        """
        Bring the YouTube broadcast of an ad-hoc live stream event into line
        with the event, now rather than queued: its title, description,
        schedule and stream key binding are updated (the synchronisation the
        admin site queues after saving); an event whose live stream was
        withdrawn has its broadcast removed. Safe to repeat: an unchanged
        event is simply updated again. Reports the broadcast id and link and
        whether it was updated or removed; a rejection by YouTube is
        reported as the error. The broadcast id is the event's id, so a
        broadcast that no longer exists on YouTube cannot be recreated: the
        event must be deleted and created again.
        """
        season = self._season(season_id)
        event = self._stream_event(season, event_id)
        self._require("change", LiveStreamEvent, event)
        self._youtube(season)
        action = self._run_sync(sync_live_stream_event, event.pk)
        if action == "missing":
            raise ToolError(
                "The YouTube broadcast of this live stream event no longer exists "
                "and cannot be reinstated; delete the event and create it again."
            )
        event = self._stream_event(season, event.pk)
        return {
            "saved": True,
            "action": action,
            "youtube_broadcast_id": event.external_identifier,
            "video_url": event.video_url,
            "bound_stream_id": event.live_stream_bind or None,
            "event": _stream_event_summary(event),
        }


def build_admin_server(name=None, instructions=None):
    """
    Build the administration ``MCPServer``: the project's own instructions,
    then the administration instructions, then the schedule and results
    instructions the read tools are described by.
    """
    combined = ADMIN_INSTRUCTIONS
    if instructions:
        combined = instructions.strip() + "\n\n" + combined
    server = build_server(
        name=name or "tournamentcontrol-admin",
        instructions=combined,
        toolset_class=AdminToolset,
    )
    return server


_server = None


def get_admin_server():
    """
    The process-wide administration server configured from
    ``TOURNAMENTCONTROL_MCP_ADMIN_NAME`` and
    ``TOURNAMENTCONTROL_MCP_ADMIN_INSTRUCTIONS`` (falling back to the
    ``TOURNAMENTCONTROL_MCP_INSTRUCTIONS`` of the public server).
    """
    global _server
    if _server is None:
        _server = build_admin_server(
            name=getattr(settings, "TOURNAMENTCONTROL_MCP_ADMIN_NAME", None),
            instructions=getattr(
                settings,
                "TOURNAMENTCONTROL_MCP_ADMIN_INSTRUCTIONS",
                getattr(settings, "TOURNAMENTCONTROL_MCP_INSTRUCTIONS", None),
            ),
        )
    return _server
