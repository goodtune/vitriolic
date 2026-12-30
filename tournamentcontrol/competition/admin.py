import base64
import collections
import datetime
import functools
import logging
import operator
from zoneinfo import ZoneInfo

from celery import states
from django.apps import apps
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import models
from django.db.models import Case, Count, F, Prefetch, Q, Sum, When
from django.forms.models import _get_foreign_key
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseGone,
    HttpResponseRedirect,
)
from django.shortcuts import get_object_or_404
from django.template.loader import select_template
from django.template.response import TemplateResponse
from django.urls import include, path, re_path, reverse
from django.utils import formats, timezone
from django.utils.crypto import get_random_string, salted_hmac
from django.utils.formats import date_format
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _, ngettext
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
from guardian.utils import get_40x_or_None
from oauthlib.oauth2 import OAuth2Error
from requests.exceptions import RequestException

from touchtechnology.admin.base import AdminComponent
from touchtechnology.admin.explorer import Explorer, Folder, Node, Rel
from touchtechnology.admin.setup import Setup, Step
from touchtechnology.admin.trail import tab_of
from touchtechnology.common.decorators import (
    csrf_exempt_m,
    require_POST_m,
    staff_login_required_m,
)
from touchtechnology.common.prince import PrinceError, PrinceUnavailable, prince
from touchtechnology.common.utils import get_perms_for_model
from tournamentcontrol.competition.dashboard import (
    BasicResultWidget,
    DetailResultWidget,
    MostValuableWidget,
    ProgressStageWidget,
    ScoresheetWidget,
    matches_require_basic_results,
)
from tournamentcontrol.competition.decorators import (
    competition_by_pk_m,
    registration,
)
from tournamentcontrol.competition.forms import (
    ClubAssociationForm,
    ClubEditForm,
    ClubRoleForm,
    CompetitionForm,
    DivisionBulkCreateForm,
    DivisionForm,
    DivisionStructureJSONFormSet,
    DrawFormatForm,
    DrawGenerationFormSet,
    DrawGenerationMatchFormSet,
    GroundForm,
    LiveStreamEventForm,
    LiveStreamKeyForm,
    MatchEditForm,
    MatchEventForm,
    MatchLiveStreamFormSet,
    MatchRefereeForm,
    MatchResultFormSet,
    MatchScheduleFormSet,
    MatchStatisticFormset,
    MatchStreamForm,
    MatchWashoutFormSet,
    PersonEditForm,
    PersonMergeForm,
    ProgressMatchesFormSet,
    ProgressTeamsFormSet,
    RescheduleDateFormSet,
    SeasonAssociationFormSet,
    SeasonForm,
    StageForm,
    StageGroupForm,
    TeamAssociationForm,
    TeamAssociationFormSet,
    TeamBulkCreateForm,
    TeamForm,
    TeamRoleForm,
    UndecidedTeamForm,
    VenueForm,
    bulk_create_formset_factory,
)
from tournamentcontrol.competition.models import (
    Club,
    ClubAssociation,
    ClubRole,
    Competition,
    Division,
    DivisionExclusionDate,
    DrawFormat,
    Ground,
    LadderEntry,
    LadderSummary,
    LiveStreamEvent,
    LiveStreamKey,
    Match,
    MatchEvent,
    MatchScoreSheet,
    OrderedSitemapNode,
    Person,
    Place,
    Season,
    SeasonAssociation,
    SeasonExclusionDate,
    SeasonMatchTime,
    SeasonReferee,
    SimpleScoreMatchStatistic,
    Stage,
    StageGroup,
    Team,
    TeamAssociation,
    TeamRole,
    UndecidedTeam,
    Venue,
    upstream_renamed,
)
from tournamentcontrol.competition.tasks import (
    build_live_stream_event_body,
    generate_pdf_grid,
    generate_pdf_scorecards,
    sync_live_stream,
    sync_live_stream_event,
    synchronise_upstream_season,
)
from tournamentcontrol.competition.utils import (
    FauxQueryset,
    generate_fixture_grid,
    generate_scorecards,
    legitimate_bye_match,
    match_unplayed,
    team_awaits_own_ladder,
    team_awaits_upstream,
    team_needs_progressing,
)
from tournamentcontrol.competition.wizards import DrawGenerationWizard
from tournamentcontrol.competition.youtube_auth import describe_season

SCORECARD_PDF_WAIT = getattr(settings, "TOURNAMENTCONTROL_SCORECARD_PDF_WAIT", 5)

PDF_FAILED_MESSAGE = _(
    "The PDF service didn't respond, so your PDF could not be generated. "
    "Please try again."
)

# Shown when the PDF binary cannot be run, so trying again will not help.
PDF_UNAVAILABLE_MESSAGE = _(
    "PDF dependencies are unavailable, so your PDF could not be generated. "
    "Trying again will not help; ask an administrator to check the PDF setup."
)

# Shown when the season's stored OAuth2 refresh token is expired or revoked
# and the YouTube platform can no longer be reached on its behalf.
YOUTUBE_AUTH_EXPIRED_MESSAGE = _(
    "YouTube authorisation for this season has expired or been revoked. "
    "Re-authorise from the YouTube button on the seasons list and try again."
)

# Shown when the season cannot reach YouTube at all: its client details are
# missing, or nobody has completed the authorisation (``Season.youtube_ready``).
YOUTUBE_NOT_AUTHORISED_MESSAGE = _(
    "YouTube access has not been authorised for this season. "
    "Authorise from the YouTube button on the seasons list and try again."
)

# The same, where the change is saved because YouTube only mirrors it.
YOUTUBE_NOT_UPDATED_MESSAGE = _(
    "YouTube access has not been authorised for this season, so the change "
    "was saved here but not made on YouTube."
)

# Shown when Google sends the user back without an authorisation to save.
YOUTUBE_NOT_COMPLETED_MESSAGE = _(
    "The YouTube authorisation could not be completed, so nothing was saved. "
    "Start again from the YouTube button on the seasons list."
)

# The request to Google that the user has yet to come back from, in the session.
YOUTUBE_AUTHORISATION_KEY = "youtube_authorisation"

log = logging.getLogger(__name__)


def _step(key, title, done, note, url, optional=False):
    return Step(title, bool(done), note or "", url, optional, key=key)


def match_days(season):
    """Each day of ``season``'s matches, with how far its matches have come."""
    scheduled = Q(time__isnull=False, play_at__isnull=False) | Q(is_bye=True)
    played = Q(home_team_score__isnull=False, away_team_score__isnull=False) | Q(
        is_bye=True, bye_processed=True
    )
    rows = (
        Match.objects.filter(stage__division__season=season, date__isnull=False)
        .values("date")
        .annotate(
            total=Count("pk"),
            scheduled=Count("pk", filter=scheduled),
            played=Count("pk", filter=played | Q(is_washout=True)),
        )
        .order_by("date")
    )
    today = season.local_date()
    return [dict(row, past=row["date"] <= today) for row in rows]


def awaiting_results(matches):
    """
    Of ``matches``, those waiting for a result, exactly as the home page's
    widget counts them (see ``matches_require_basic_results``).
    """
    return matches_require_basic_results(matches=matches)


def season_checklist(season):
    """
    The jobs that set ``season`` up, in the order they are done. Entering
    results is not one of them: it is the work of every match day once the
    season is set up, offered by the home page's tasks and the Awaiting
    Scores widget.
    """
    edit = str(season.urls["edit"])
    timeslots = season.timeslots.count()
    venues = season.venues.count()
    grounds = Ground.objects.filter(venue__season=season).count()
    exclusions = season.exclusions.count()
    divisions = list(
        season.divisions.annotate(
            team_count=Count("teams", distinct=True),
            match_count=Count("stages__matches", distinct=True),
        ).order_by("order")
    )
    teams = sum(division.team_count for division in divisions)
    without_teams = [d for d in divisions if d.team_count < 2]
    without_draw = [d for d in divisions if not d.match_count]
    matches = Match.objects.filter(stage__division__season=season)
    total = matches.count()
    unscheduled = (
        matches.exclude(is_bye=True)
        .filter(Q(date__isnull=True) | Q(time__isnull=True) | Q(play_at__isnull=True))
        .count()
    )

    def division_link(division, tab):
        return f"{division.urls['edit']}#{tab}-tab"

    steps = [
        _step(
            "details",
            _("Name the season and when it starts"),
            bool(season.start_date),
            season.start_date
            and _("Starts %(date)s")
            % {"date": date_format(season.start_date, "j F Y")},
            f"{edit}#season-tab",
        ),
        _step(
            "timeslots",
            _("Add the kick-off times"),
            timeslots > 0,
            (
                ngettext("%(n)d time slot", "%(n)d time slots", timeslots)
                % {"n": timeslots}
                if timeslots
                else _("When matches can start each day")
            ),
            f"{edit}#timeslots-tab",
        ),
        _step(
            "venues",
            _("Add venues and their grounds"),
            grounds > 0,
            (
                _("%(venues)d venues, %(grounds)d grounds")
                % {"venues": venues, "grounds": grounds}
                if venues
                else _("Where the matches are played")
            ),
            f"{edit}#venues-tab",
        ),
        _step(
            "exclusions",
            _("Mark the dates with no matches"),
            exclusions > 0,
            (
                ngettext("%(n)d date set aside", "%(n)d dates set aside", exclusions)
                % {"n": exclusions}
                if exclusions
                else _("Public holidays and breaks")
            ),
            f"{edit}#exclusions-tab",
            optional=True,
        ),
        _step(
            "divisions",
            _("Add the divisions"),
            bool(divisions),
            (
                ngettext("%(n)d division", "%(n)d divisions", len(divisions))
                % {"n": len(divisions)}
                if divisions
                else _("Add several at once")
            ),
            f"{edit}#divisions-tab",
        ),
        _step(
            "teams",
            _("Enter the teams"),
            bool(divisions) and not without_teams,
            (
                _("%(division)s needs teams") % {"division": without_teams[0].title}
                if without_teams
                else ngettext("%(n)d team", "%(n)d teams", teams) % {"n": teams}
            ),
            (
                division_link(without_teams[0], "teams")
                if without_teams
                else f"{edit}#divisions-tab"
            ),
        ),
        _step(
            "draw",
            _("Build the draw"),
            bool(divisions) and not without_draw,
            (
                _("%(division)s has no draw yet") % {"division": without_draw[0].title}
                if without_draw
                else ngettext("%(n)d match", "%(n)d matches", total) % {"n": total}
            ),
            (
                division_link(without_draw[0], "stages")
                if without_draw
                else f"{edit}#schedule-tab"
            ),
        ),
        _step(
            "schedule",
            _("Give every match a time and a ground"),
            total > 0 and unscheduled == 0,
            (
                ngettext(
                    "%(n)d match to schedule", "%(n)d matches to schedule", unscheduled
                )
                % {"n": unscheduled}
                if unscheduled
                else (_("All scheduled") if total else _("Once the draw is built"))
            ),
            f"{edit}#schedule-tab",
        ),
    ]
    return Setup(_("Season set-up"), steps)


def division_ladders(division):
    """
    The ladder of each stage of ``division`` that has one, a table per pool:
    a list of ``(stage, [(pool or None, rows)])``.
    """
    ladders = []
    for stage in division.stages.all():
        rows = list(
            stage.ladder_summary.select_related("team", "stage_group").order_by(
                "stage_group__order",
                "-points",
                "-difference",
                "-percentage",
                "team__title",
            )
        )
        if not rows:
            continue
        pools = []
        for row in rows:
            if not pools or pools[-1][0] != row.stage_group:
                pools.append((row.stage_group, []))
            pools[-1][1].append(row)
        ladders.append((stage, pools))
    return ladders


def division_setup(division):
    """The jobs that make ``division`` ready to play, in order."""
    edit = str(division.urls["edit"])
    teams = division.teams.count()
    stages = list(division.stages.annotate(match_count=Count("matches")))
    undrawn = [stage for stage in stages if not stage.match_count]
    steps = [
        _step(
            "points",
            _("Say how many points a win, draw and loss earn"),
            bool(division.points_formula),
            (
                _("Needed before results can be saved")
                if not division.points_formula
                else _("Points are set")
            ),
            f"{edit}#division-tab",
        ),
        _step(
            "teams",
            _("Enter the teams"),
            teams >= 2,
            (
                ngettext("%(n)d team", "%(n)d teams", teams) % {"n": teams}
                if teams
                else _("Add several at once")
            ),
            f"{edit}#teams-tab",
        ),
        _step(
            "stages",
            _("Add the stages"),
            bool(stages),
            (
                ngettext("%(n)d stage", "%(n)d stages", len(stages))
                % {"n": len(stages)}
                if stages
                else _("The rounds, then the finals")
            ),
            f"{edit}#stages-tab",
        ),
        _step(
            "draw",
            _("Build the draw of each stage"),
            bool(stages) and not undrawn,
            (
                _("%(stage)s has no draw yet") % {"stage": undrawn[0].title}
                if undrawn
                else (
                    _("Every stage is drawn")
                    if stages
                    else _("Once the stages are added")
                )
            ),
            str(undrawn[0].urls["build"]) if undrawn else f"{edit}#stages-tab",
        ),
    ]
    return Setup(_("Division set-up"), steps)


def bulk_create_count(request, default=5):
    """
    The number of blank rows a bulk create view shows, from the ``count``
    query parameter.
    """
    try:
        return int(request.GET.get("count", default))
    except ValueError:
        return default


def next_related_factory(model, parent=None, fk_name=None):
    kw = {}
    if parent is not None:
        if fk_name is None:
            fk = _get_foreign_key(parent.__class__, model)
            kw = {fk.name: parent}
        else:
            kw = {fk_name: parent}
    last = (
        model.objects.filter(**kw).aggregate(order=models.Max("order")).get("order")
        or 0
    )
    return model(order=last + 1, **kw)


def _count(n, singular, plural):
    return ngettext(singular, plural, n) % {"n": n}


def season_setup(season, here=True):
    """What ``season`` still needs before its matches can be played."""
    edit = str(season.urls["edit"])
    timeslots = season.timeslots.count()
    venues = list(season.venues.annotate(ground_count=Count("grounds")))
    grounds = sum(v.ground_count for v in venues)
    bare_venue = next((v for v in venues if not v.ground_count), None)
    exclusions = season.exclusions.count()
    referees = season.referees.count()
    divisions = list(
        season.divisions.annotate(
            team_count=Count("teams", distinct=True),
            stage_count=Count("stages", distinct=True),
            match_count=Count("stages__matches", distinct=True),
        ).select_related("season")
    )
    short_of_teams = next((d for d in divisions if d.team_count < 2), None)
    without_stage = next((d for d in divisions if not d.stage_count), None)
    without_draw = next((d for d in divisions if not d.match_count), None)
    matches = sum(d.match_count for d in divisions)
    unscheduled = list(
        Match.objects.filter(stage__division__season=season, is_bye=False)
        .filter(Q(date__isnull=True) | Q(time__isnull=True) | Q(play_at__isnull=True))
        .values_list("date", flat=True)
        .order_by("date")
    )
    first_day = next((d for d in unscheduled if d is not None), None)

    def tab(obj, name):
        return f"{obj.urls['edit']}#{name}-tab"

    steps = [
        Step(
            _("Set the dates"),
            bool(season.start_date),
            (
                _("Starts %(date)s")
                % {"date": formats.date_format(season.start_date, "j F Y")}
                if season.start_date
                else _("The draw needs a first day")
            ),
            f"{edit}#{slugify(season._meta.verbose_name)}-tab",
        ),
        Step(
            _("Add the kick-off times"),
            timeslots > 0,
            (
                _count(timeslots, "%(n)d time slot", "%(n)d time slots")
                if timeslots
                else _("No time slots yet")
            ),
            f"{edit}#timeslots-tab",
        ),
        Step(
            _("Add venues and their grounds"),
            bool(venues) and bare_venue is None,
            (
                _("%(venue)s has no grounds") % {"venue": bare_venue.title}
                if bare_venue
                else (
                    _("%(venues)s, %(grounds)s")
                    % {
                        "venues": _count(len(venues), "%(n)d venue", "%(n)d venues"),
                        "grounds": _count(grounds, "%(n)d ground", "%(n)d grounds"),
                    }
                    if venues
                    else _("No venues yet")
                )
            ),
            tab(bare_venue, "grounds") if bare_venue else f"{edit}#venues-tab",
        ),
        Step(
            _("Set aside the days with no matches"),
            exclusions > 0,
            (
                _count(exclusions, "%(n)d day set aside", "%(n)d days set aside")
                if exclusions
                else _("Holidays and breaks, if there are any")
            ),
            f"{edit}#exclusions-tab",
            optional=True,
        ),
        Step(
            _("Add the divisions"),
            bool(divisions),
            (
                _count(len(divisions), "%(n)d division", "%(n)d divisions")
                if divisions
                else _("No divisions yet; add several at once")
            ),
            f"{edit}#divisions-tab",
        ),
        Step(
            _("Enter the teams"),
            bool(divisions) and short_of_teams is None,
            (
                _("%(division)s has fewer than two teams")
                % {"division": short_of_teams.title}
                if short_of_teams
                else (
                    _count(
                        sum(d.team_count for d in divisions),
                        "%(n)d team",
                        "%(n)d teams",
                    )
                    if divisions
                    else _("Once there are divisions")
                )
            ),
            tab(short_of_teams, "teams") if short_of_teams else f"{edit}#divisions-tab",
        ),
        Step(
            _("Add the stages"),
            bool(divisions) and without_stage is None,
            (
                _("%(division)s has no stage") % {"division": without_stage.title}
                if without_stage
                else (
                    _count(
                        sum(d.stage_count for d in divisions),
                        "%(n)d stage",
                        "%(n)d stages",
                    )
                    if divisions
                    else _("Once there are divisions")
                )
            ),
            tab(without_stage, "stages") if without_stage else f"{edit}#divisions-tab",
        ),
        Step(
            _("Build the draw"),
            bool(divisions) and without_draw is None,
            (
                _("%(division)s has no matches yet") % {"division": without_draw.title}
                if without_draw
                else (
                    _count(matches, "%(n)d match", "%(n)d matches")
                    if divisions
                    else _("Once there are stages")
                )
            ),
            tab(without_draw, "stages") if without_draw else f"{edit}#schedule-tab",
        ),
        Step(
            _("Give every match a time and a ground"),
            matches > 0 and not unscheduled,
            (
                _count(
                    len(unscheduled),
                    "%(n)d match to allocate",
                    "%(n)d matches to allocate",
                )
                if unscheduled
                else _("All allocated")
                if matches
                else _("Once the draw is built")
            ),
            (
                reverse(
                    "admin:fixja:match-schedule",
                    args=(
                        season.competition_id,
                        season.pk,
                        first_day.strftime("%Y%m%d"),
                    ),
                )
                if first_day
                else f"{edit}#schedule-tab"
            ),
        ),
        Step(
            _("Name the referees"),
            referees > 0,
            (
                _count(referees, "%(n)d referee", "%(n)d referees")
                if referees
                else _("The officials who can take a match")
            ),
            f"{edit}#referees-tab",
            optional=True,
        ),
    ]
    if here:
        return Setup(_("Season set-up"), steps)
    return Setup(_("Season set-up"), steps, url=f"{edit}#setup-tab", here=False)


def competition_setup(competition):
    """What ``competition`` needs before its seasons can be run."""
    edit = str(competition.urls["edit"])
    seasons = competition.seasons.count()
    clubs = competition.clubs.count()
    club_roles = competition.club_roles.count()
    team_roles = competition.team_roles.count()
    steps = [
        Step(
            _("Take in the clubs"),
            clubs > 0,
            (
                _count(clubs, "%(n)d club", "%(n)d clubs")
                if clubs
                else _("Choose them on the details")
            ),
            f"{edit}#{slugify(competition._meta.verbose_name)}-tab",
        ),
        Step(
            _("Add a season"),
            seasons > 0,
            (
                _count(seasons, "%(n)d season", "%(n)d seasons")
                if seasons
                else _("No seasons yet")
            ),
            f"{edit}#seasons-tab",
        ),
        Step(
            _("Name the club roles"),
            club_roles > 0,
            (
                _count(club_roles, "%(n)d role", "%(n)d roles")
                if club_roles
                else _("President, secretary and the like")
            ),
            f"{edit}#club_roles-tab",
            optional=True,
        ),
        Step(
            _("Name the team roles"),
            team_roles > 0,
            (
                _count(team_roles, "%(n)d role", "%(n)d roles")
                if team_roles
                else _("Captain, coach and the like")
            ),
            f"{edit}#team_roles-tab",
            optional=True,
        ),
    ]
    return Setup(_("Competition set-up"), steps)


def season_days(explorer, request, season):
    """The season's match days, each opening on its results."""
    return [
        Node(
            key=explorer.key(f"x:day:{season.pk}:{day:%Y%m%d}"),
            label=date_format(day, "D j M"),
            url=reverse(
                "admin:fixja:match-results",
                args=(season.competition_id, season.pk, day.strftime("%Y%m%d")),
            ),
            icon=explorer.shell.icon("day"),
        )
        for day in season.matches.dates("date", "day")
    ]


class CompetitionExplorer(Explorer):
    """
    Competition, season, division, stage and pool, as the URLs nest them,
    with a season's venues and match days and a division's teams in folders
    of their own. A club holds its people. (After the Explorer entry.)
    """

    branches = {
        Competition: (Rel("seasons", flat=True),),
        Season: (
            Rel("divisions", flat=True),
            Rel("venues", label=_("Venues"), icon="venues"),
            Folder("days", _("Match days"), children=season_days, icon="days"),
        ),
        Division: (
            Rel("stages", flat=True),
            Rel("teams", label=_("Teams"), icon="teams"),
        ),
        Stage: (Rel("pools", flat=True),),
        StageGroup: (),
        Venue: (Rel("grounds", flat=True),),
        Ground: (),
        Team: (),
        UndecidedTeam: (),
        Match: (),
        Club: (Rel("members", flat=True),),
        Person: (),
        DrawFormat: (),
    }

    def trail(self, request, context):
        keys = super().trail(request, context)
        season, day = context.get("season"), context.get("date")
        if isinstance(season, Season) and isinstance(day, datetime.date):
            keys += [
                self.key(f"g:competition.season:{season.pk}:days"),
                self.key(f"x:day:{season.pk}:{day:%Y%m%d}"),
            ]
        return keys

    def group_node(self, obj, rel, value=None, label=None):
        node = super().group_node(obj, rel, value, label)
        if isinstance(obj, Season) and rel.name == "days":
            node.url = f"{obj.urls['edit']}#schedule-tab"
        return node


def _is_json_value(value):
    if value is None or isinstance(value, (str, bool, int, float)):
        return True
    if isinstance(value, (list, tuple)):
        return all(_is_json_value(item) for item in value)
    if isinstance(value, dict):
        return all(
            isinstance(key, str) and _is_json_value(item) for key, item in value.items()
        )
    return False


def json_task_context(extra_context):
    """
    The part of a view's ``extra_context`` that can be sent to a task: the
    entries whose values are JSON types. Model instances, dates and the like
    are left out; the task loads or rebuilds what its template needs.
    """
    return {key: value for key, value in extra_context.items() if _is_json_value(value)}


class CompetitionAdminComponent(AdminComponent):
    verbose_name = _("Tournament Control")
    explorer_class = CompetitionExplorer
    unprotected = False

    def __init__(self, app, name="fixja", app_name="competition"):
        super().__init__(app, name, app_name)

    def season_progress(self, season, here=True):
        """
        How far ``season``'s set-up has got, as the shell guides it: Workbook
        lists the jobs of a season and its match days, Explorer the steps to
        the first match (see ``season_checklist`` and ``season_setup``).
        ``here`` is false on pages of something inside the season, which show
        only the progress bar (Explorer) or nothing (Workbook).
        """
        if self.shell.name == "workbook":
            return season_checklist(season) if here else None
        return season_setup(season, here)

    def generic_edit(self, request, *args, extra_context=None, **kwargs):
        # Every page inside a season shows how far the season's set-up has got.
        extra_context = {} if extra_context is None else extra_context
        season = extra_context.get("season")
        if (
            request.method == "GET"
            and "_htmx_tab" not in request.GET
            and "setup" not in extra_context
            and isinstance(season, Season)
            and season.pk
        ):
            setup = self.season_progress(season, here=False)
            if setup is not None:
                extra_context["setup"] = setup
        return super().generic_edit(
            request, *args, extra_context=extra_context, **kwargs
        )

    def dropdowns(self):
        dl = (
            (_("Competitions"), self.reverse("competition:list"), "trophy"),
            (_("Clubs"), self.reverse("club:list"), "shield"),
            (_("Draw Formats"), self.reverse("format:list"), "wrench"),
            (_("Reports"), self.reverse("scorecard-report"), "book"),
        )
        return dl

    @property
    def widgets(self):
        widget_classes = (
            BasicResultWidget,
            ProgressStageWidget,
            ScoresheetWidget,
            DetailResultWidget,
            MostValuableWidget,
        )
        return widget_classes

    def render(self, request, templates, context, *args, **kwargs):
        context.update(
            {
                "base": f"tournamentcontrol/rego/admin/{self.shell.name}/base.html",
            }
        )
        return super().render(request, templates, context, *args, **kwargs)

    def get_urls(self):
        stub_urls = (
            # Used to prevent template rendering failures; all uses *should* be marked
            # with a FIXME comment.
            [
                path("add/", self.index, name="add"),
            ],
            self.app_name,
        )

        matchscoresheet_urls = (
            [
                path("add/", self.edit_matchscoresheet, name="add"),
                path("<uuid:pk>/", self.edit_matchscoresheet, name="edit"),
                path("<uuid:pk>/delete/", self.delete_matchscoresheet, name="delete"),
            ],
            self.app_name,
        )

        matchevent_urls = (
            [
                path("add/", self.edit_matchevent, name="add"),
                path("<int:pk>/", self.edit_matchevent, name="edit"),
                path("<int:pk>/reverse/", self.reverse_matchevent, name="reverse"),
            ],
            self.app_name,
        )

        match_urls = (
            [
                path("add/", self.edit_match, name="add"),
                path("<int:match_id>/", self.edit_match, name="edit"),
                path("<int:match_id>/delete/", self.delete_match, name="delete"),
                path("<int:match_id>/detail/", self.edit_match_detail, name="detail"),
                path(
                    "<int:match_id>/resync-live-stream/",
                    self.resync_match_live_stream,
                    name="resync-live-stream",
                ),
                path(
                    "<int:match_id>/referee/",
                    self.referee_appointments,
                    name="referees",
                ),
                path(
                    "<int:match_id>/scoresheet/",
                    include(matchscoresheet_urls, namespace="matchscoresheet"),
                ),
                path(
                    "<int:match_id>/event/",
                    include(matchevent_urls, namespace="matchevent"),
                ),
                # FIXME - these just prevent template rendering failures
                path(
                    "<int:match_id>/ladder/",
                    include(stub_urls, namespace="ladderentry"),
                ),
                path(
                    "<int:match_id>/statistic/",
                    include(stub_urls, namespace="simplescorematchstatistic"),
                ),
            ],
            self.app_name,
        )

        role_patterns = (
            [
                path("add/", self.edit_role, name="add"),
                path("<int:pk>/", self.edit_role, name="edit"),
                path("<int:pk>/delete/", self.delete_role, name="delete"),
            ],
            self.app_name,
        )

        timeslot_urls = (
            [
                path("add/", self.edit_timeslot, name="add"),
                path("<int:pk>/", self.edit_timeslot, name="edit"),
                path("<int:pk>/delete/", self.delete_timeslot, name="delete"),
            ],
            self.app_name,
        )

        referees_urls = (
            [
                path("add/", self.edit_seasonreferee, name="add"),
                path("<int:pk>/", self.edit_seasonreferee, name="edit"),
                path("<int:pk>/delete/", self.delete_seasonreferee, name="delete"),
            ],
            self.app_name,
        )

        livestreamevent_urls = (
            [
                # The primary key is the YouTube broadcast identifier, so
                # these routes match strings rather than integers.
                path("add/", self.edit_livestreamevent, name="add"),
                path("<str:pk>/", self.edit_livestreamevent, name="edit"),
                path("<str:pk>/delete/", self.delete_livestreamevent, name="delete"),
            ],
            self.app_name,
        )

        livestreamkey_urls = (
            [
                # The primary key is the YouTube liveStream identifier, so
                # these routes match strings rather than integers.
                path("add/", self.edit_livestreamkey, name="add"),
                path("<str:pk>/", self.edit_livestreamkey, name="edit"),
                path("<str:pk>/delete/", self.delete_livestreamkey, name="delete"),
            ],
            self.app_name,
        )

        ground_urls = (
            [
                path(r"add/", self.edit_ground, name="add"),
                path("<int:ground_id>/", self.edit_ground, name="edit"),
                path("<int:ground_id>/delete/", self.delete_ground, name="delete"),
            ],
            self.app_name,
        )

        venue_urls = (
            [
                path("add/", self.edit_venue, name="add"),
                path("<int:venue_id>/", self.edit_venue, name="edit"),
                path("<int:venue_id>/delete/", self.delete_venue, name="delete"),
                path(
                    "<int:venue_id>/ground/", include(ground_urls, namespace="ground")
                ),
            ],
            self.app_name,
        )

        seasonexclusion_urls = (
            [
                path("add/", self.edit_seasonexclusiondate, name="add"),
                path("<int:pk>/", self.edit_seasonexclusiondate, name="edit"),
                path(
                    "<int:pk>/delete/", self.delete_seasonexclusiondate, name="delete"
                ),
            ],
            self.app_name,
        )

        divisionexclusion_urls = (
            [
                path("add/", self.edit_divisionexclusiondate, name="add"),
                path("<int:pk>/", self.edit_divisionexclusiondate, name="edit"),
                path(
                    "<int:pk>/delete/", self.delete_divisionexclusiondate, name="delete"
                ),
            ],
            self.app_name,
        )

        undecidedteam_urls = (
            [
                path(r"add/", self.edit_team, name="add"),
                path(r"<int:team_id>/", self.edit_team, name="edit"),
                path(r"<int:team_id>/delete/", self.delete_team, name="delete"),
                path(r"<int:team_id>/match/", include(match_urls, namespace="match")),
            ],
            self.app_name,
        )

        stagegroup_urls = (
            [
                # path("", self.list_pools, name="list"),
                path("add/", self.edit_pool, name="add"),
                path("<int:pool_id>/", self.edit_pool, name="edit"),
                path("<int:pool_id>/delete/", self.delete_pool, name="delete"),
                path("<int:pool_id>/match/", include(match_urls, namespace="match")),
            ],
            self.app_name,
        )

        stage_urls = (
            [
                path("add/", self.edit_stage, name="add"),
                path("<int:stage_id>/", self.edit_stage, name="edit"),
                path("<int:stage_id>/build/", self.generate_draw, name="build"),
                path("<int:stage_id>/undo/", self.undo_draw, name="undo"),
                path("<int:stage_id>/progress/", self.progress_teams, name="progress"),
                path("<int:stage_id>/delete/", self.delete_stage, name="delete"),
                path("<int:stage_id>/match/", include(match_urls, namespace="match")),
                path(
                    "<int:stage_id>/team/",
                    include(undecidedteam_urls, namespace="undecidedteam"),
                ),
                path(
                    "<int:stage_id>/scorecards.<mode>",
                    self.scorecards,
                    name="scorecards",
                ),
                path(
                    "<int:stage_id>/pool/",
                    include(stagegroup_urls, namespace="stagegroup"),
                ),
            ],
            self.app_name,
        )

        teamassociation_urls = (
            [
                path("add/", self.edit_teamassociation, name="add"),
                path("<int:pk>/", self.edit_teamassociation, name="edit"),
                path("<int:pk>/delete/", self.delete_teamassociation, name="delete"),
            ],
            self.app_name,
        )

        team_urls = (
            [
                path("add/", self.edit_team, name="add"),
                path("bulk/", self.bulk_create_team, name="bulk"),
                path("<int:team_id>/", self.edit_team, name="edit"),
                path("<int:team_id>/delete/", self.delete_team, name="delete"),
                path("<int:team_id>/permissions/", self.perms_team, name="perms"),
                path("<int:team_id>/club/", self.team_club, name="club"),
                path("<int:team_id>/match/", include(match_urls, namespace="match")),
                path(
                    "<int:team_id>/association/",
                    include(teamassociation_urls, namespace="teamassociation"),
                ),
            ],
            self.app_name,
        )

        division_urls = (
            [
                path(r"add/", self.edit_division, name="add"),
                path("bulk/", self.bulk_create_division, name="bulk"),
                path("<int:division_id>/", self.edit_division, name="edit"),
                path("<int:division_id>/delete/", self.delete_division, name="delete"),
                path(
                    "<int:division_id>/stage/", include(stage_urls, namespace="stage")
                ),
                path("<int:division_id>/teams/", include(team_urls, namespace="team")),
                path(
                    "<int:division_id>/scorers/",
                    self.highest_point_scorer,
                    name="scorers",
                ),
                path(
                    "<int:division_id>/exclusion/",
                    include(divisionexclusion_urls, namespace="divisionexclusiondate"),
                ),
                path(
                    "<int:division_id>/export.json",
                    self.division_export_json,
                    name="export-json",
                ),
            ],
            self.app_name,
        )

        season_urls = (
            [
                path("add/", self.edit_season, name="add"),
                path("<int:season_id>/", self.edit_season, name="edit"),
                path(
                    "<int:season_id>/authorize", self.oauth_authorize, name="authorize"
                ),
                path(
                    "<int:season_id>/upstream/",
                    self.upstream_sync,
                    name="upstream-sync",
                ),
                path("<int:season_id>/delete/", self.delete_season, name="delete"),
                path(
                    "<int:season_id>/json-builder/",
                    self.json_division_builder,
                    name="json-builder",
                ),
                path(
                    "<int:season_id>/reschedule/",
                    self.match_reschedule,
                    name="reschedule",
                ),
                path(
                    "<int:season_id>/timeslot/",
                    include(timeslot_urls, namespace="seasonmatchtime"),
                ),
                path(
                    "<int:season_id>/referees/",
                    include(referees_urls, namespace="seasonreferee"),
                ),
                path(
                    "<int:season_id>/live-stream-event/",
                    include(livestreamevent_urls, namespace="livestreamevent"),
                ),
                path(
                    "<int:season_id>/stream-key/",
                    include(livestreamkey_urls, namespace="livestreamkey"),
                ),
                path("<int:season_id>/permission/", self.perms_season, name="perms"),
                path("<int:season_id>/venue/", include(venue_urls, namespace="venue")),
                path(
                    "<int:season_id>/exclusion/",
                    include(seasonexclusion_urls, namespace="seasonexclusiondate"),
                ),
                path(
                    "<int:season_id>/division/",
                    include(division_urls, namespace="division"),
                ),
                path(
                    "<int:season_id>/scorecards/<result_id>.pdf",
                    self.scorecards_async,
                    name="scorecards-async",
                ),
                # previously was not in this namespace
                path("<int:season_id>/report.html", self.season_report, name="report"),
                path(
                    "<int:season_id>/summary.html", self.season_summary, name="summary"
                ),
                path(
                    "<int:season_id>/matches/grid.<mode>",
                    self.season_grid,
                    name="match-grid",
                ),
                path(
                    "<int:season_id>/matches/<result_id>.pdf",
                    self.grid_async,
                    name="grid-async",
                ),
                path(
                    "<int:season_id>/progress/",
                    self.progression_list,
                    name="progression-list",
                ),
            ],
            self.app_name,
        )

        competition_urls = (
            [
                path("", self.list_competitions, name="list"),  # KEEP
                path("add/", self.edit_competition, name="add"),
                path("<int:competition_id>/", self.edit_competition, name="edit"),
                path(
                    "<int:competition_id>/delete/",
                    self.delete_competition,
                    name="delete",
                ),
                path(
                    "<int:competition_id>/permission/",
                    self.perms_competition,
                    name="perms",
                ),
                path(
                    "<int:competition_id>/seasons/",
                    include(season_urls, namespace="season"),
                ),
                path(
                    "<int:competition_id>/role-club/",
                    include(role_patterns, namespace="clubrole"),
                    {"cls": "club"},
                ),
                path(
                    "<int:competition_id>/role-team/",
                    include(role_patterns, namespace="teamrole"),
                    {"cls": "team"},
                ),
            ],
            self.app_name,
        )

        person_urls = (
            [
                path("add/", self.edit_person, name="add"),
                path("<uuid:person_id>/", self.edit_person, name="edit"),
                path("<uuid:person_id>/delete/", self.delete_person, name="delete"),
                path("<uuid:person_id>/merge/", self.merge_person, name="merge"),
                path(
                    "<uuid:person_id>/transfer/", self.transfer_person, name="transfer"
                ),
            ],
            self.app_name,
        )

        clubassociation_urls = (
            [
                path("add/", self.edit_clubassociation, name="add"),
                path(
                    "<int:clubassociation_id>/", self.edit_clubassociation, name="edit"
                ),
            ],
            self.app_name,
        )

        club_urls = (
            [
                path("", self.list_clubs, name="list"),
                path("add/", self.edit_club, name="add"),
                path("<int:club_id>/", self.edit_club, name="edit"),
                path("<int:club_id>/delete/", self.delete_club, name="delete"),
                path("<int:club_id>/person/", include(person_urls, namespace="person")),
                # From RegistrationBase
                path(
                    "<int:club_id>/officials/<season_id>/",
                    self.officials,
                    name="officials",
                ),
                path(
                    "<int:club_id>/<season_id>/registration.<mode>",
                    self.registration_form,
                    name="registration-form",
                ),
                # FIXME should have a 'season' namespace
                path(
                    "<int:club_id>/<season_id>/team/",
                    include(
                        (
                            [
                                # path("add/", self.edit_team_members, name="add"),
                                path(
                                    "<int:team_id>/",
                                    self.edit_team_members,
                                    name="edit",
                                ),
                            ],
                            self.app_name,
                        ),
                        namespace="team",
                    ),
                ),
                path(
                    "<int:club_id>/clubassociation/",
                    include(clubassociation_urls, namespace="clubassociation"),
                ),
            ],
            self.app_name,
        )

        drawformat_urls = (
            [
                path("", self.list_drawformat, name="list"),
                path("add/", self.edit_drawformat, name="add"),
                path("<int:pk>/", self.edit_drawformat, name="edit"),
                path("<int:pk>/delete/", self.delete_drawformat, name="delete"),
            ],
            self.app_name,
        )

        matchdatetime_urls = [
            path("results/", self.match_results, name="match-results"),
            path(
                "results:<int:division_id>/", self.match_results, name="match-results"
            ),
            path("washout/", self.match_washout, name="match-washout"),
            path("live-stream/", self.match_live_stream, name="match-live-stream"),
            path(
                "live-stream/resync/",
                self.match_live_stream_resync,
                name="match-live-stream-resync",
            ),
            path("schedule/", self.match_schedule, name="match-schedule"),
            path(
                "schedule/<int:division_id>/",
                self.match_schedule,
                name="match-schedule",
            ),
            path(
                "schedule/<int:division_id>/<int:stage_id>/",
                self.match_schedule,
                name="match-schedule",
            ),
            path(
                "schedule/<int:division_id>/<int:stage_id>/<int:round>/",
                self.match_schedule,
                name="match-schedule",
            ),
            path(
                "visual-schedule/",
                self.match_visual_schedule,
                name="match-visual-schedule",
            ),
            path("scorecards.<mode>", self.scorecards, name="scorecards"),
            path("runsheet.html", self.day_runsheet, name="match-runsheet"),
            path("grid.<mode>", self.day_grid, name="match-grid"),
        ]

        urlpatterns = [
            path("", self.index, name="index"),
            path("competition/", include(competition_urls, namespace="competition")),
            path(
                "competition/<int:competition_id>/seasons/<int:season_id>/<datestr>/",
                include(matchdatetime_urls),
            ),
            path(
                "<int:competition_id>/seasons/<int:season_id>:<timestr>/<datestr>/",
                include(matchdatetime_urls),
            ),
            path("club/", include(club_urls, namespace="club")),
            path("scorecards/", self.scorecard_report, name="scorecard-report"),
            path(
                "youtube/callback",
                self.oauth_callback,
                name="youtube-callback",
            ),
            path("draw-format/", include(drawformat_urls, namespace="format")),
            re_path(
                r"^reorder/(?P<model>[^/:]+)(?::(?P<parent>[^/]+))?/(?P<pk>\d+)/(?P<direction>\w+)/$",  # noqa: E501
                self.reorder,
                name="reorder",
            ),
        ]

        return urlpatterns

    @staff_login_required_m
    @require_POST_m
    def reorder(self, request, model, pk, direction, parent=None, **kwargs):
        # Reconstruct the object from the keyword arguments: a model that is
        # kept in an order, the parent (a foreign key of it) whose rows are
        # listed together, and one of those rows. Any other address is stale
        # or hand-made, and is not found.
        try:
            cls = apps.get_model("competition", model)
            field = cls._meta.get_field(parent) if parent is not None else None
        except (LookupError, FieldDoesNotExist):
            raise Http404
        if not issubclass(cls, OrderedSitemapNode):
            raise Http404
        if field is not None and not isinstance(field, models.ForeignKey):
            raise Http404
        obj = get_object_or_404(cls, pk=pk)

        # Only a person who may change the object may move it, as with the
        # Edit item beside its arrows.
        has_permission = get_40x_or_None(
            request,
            get_perms_for_model(cls, change=True),
            obj=obj,
            return_403=True,
            accept_global_perms=True,
        )
        if has_permission is not None:
            return has_permission

        if direction not in ("up", "down"):
            raise Http404

        # The model knows which rows it is listed with and swaps places with
        # its real neighbour; a move off either end of the list changes
        # nothing and goes back to the list.
        if getattr(obj, f"move_{direction}")():
            fmt = _(
                'The %(model)s "%(title)s" has been reordered %(direction)s the list.'
            )
            messages.info(
                request,
                fmt
                % dict(
                    model=cls._meta.verbose_name, title=obj.title, direction=direction
                ),
            )

        # Return to the list the arrows are in: the tab of the parent's page
        # that lists the object, or the object's own page without a parent.
        if parent is None:
            return self.redirect(obj.urls["edit"])
        owner = getattr(obj, parent)
        return self.redirect(f"{owner.urls['edit']}{tab_of(type(owner), cls)}")

    @staff_login_required_m
    def index(self, request, **kwargs):
        """
        Tournament Control's own page (its jobs, and the seasons in progress
        with how far each has come) where the shell has landing pages; the
        list of competitions where it does not.
        """
        if not self.shell.index_landing:
            return self.redirect(self.reverse("competition:list"))
        context = dict(kwargs)
        context.update(
            {
                "tasks": self.tasks(request),
                "sections": self.sections(request),
                "seasons": self.seasons_in_progress(),
            }
        )
        return self.render(request, self.template_path("index.html"), context)

    def seasons_in_progress(self):
        """The seasons that are not complete, each with its set-up checklist."""
        seasons = (
            Season.objects.filter(complete=False, competition__enabled=True)
            .select_related("competition")
            .order_by("-start_date")
        )
        return [(season, season_checklist(season)) for season in seasons[:6]]

    def tasks(self, request):
        """
        The jobs of a match day and of a season, pointing at the day or the
        season they are about: results waiting, the next day to schedule, the
        season still being set up, and the clubs.
        """
        tasks = []
        # One query each: the latest day with a result to enter, and the next
        # day still to come, each with its season.
        awaiting = (
            awaiting_results(
                Match.objects.filter(stage__division__season__complete=False)
            )
            .select_related(None)
            .select_related("stage__division__season")
            .order_by("-date")
            .first()
        )
        if awaiting is not None:
            season = awaiting.stage.division.season
            tasks.append(
                {
                    "label": _("Enter results"),
                    "url": reverse(
                        "admin:fixja:match-results",
                        args=(
                            season.competition_id,
                            season.pk,
                            awaiting.date.strftime("%Y%m%d"),
                        ),
                    ),
                    "note": f"{date_format(awaiting.date, 'D j M')} · {season.title}",
                    "icon": "list-checks",
                    "priority": 10,
                }
            )
        upcoming = (
            Match.objects.filter(
                stage__division__season__complete=False,
                date__gte=timezone.localdate(),
            )
            .select_related("stage__division__season")
            .order_by("date")
            .first()
        )
        if upcoming is not None:
            season = upcoming.stage.division.season
            tasks.append(
                {
                    "label": _("Schedule the next match day"),
                    "url": reverse(
                        "admin:fixja:match-schedule",
                        args=(
                            season.competition_id,
                            season.pk,
                            upcoming.date.strftime("%Y%m%d"),
                        ),
                    ),
                    "note": f"{date_format(upcoming.date, 'D j M')} · {season.title}",
                    "icon": "clock",
                    "priority": 11,
                }
            )
        tasks.append(
            {
                "label": _("Set up a season"),
                "url": self.reverse("competition:list"),
                "note": _("Divisions, teams, venues and the draw"),
                "icon": "trophy",
                "priority": 12,
            }
        )
        tasks.append(
            {
                "label": _("Keep clubs and people current"),
                "url": self.reverse("club:list"),
                "note": _("Clubs, their people and officials"),
                "icon": "shield",
                "priority": 13,
            }
        )
        return tasks

    @competition_by_pk_m
    @staff_login_required_m
    def edit_role(self, request, cls, pk=None, **extra_context):
        if cls == "club":
            model, form_class = ClubRole, ClubRoleForm
        elif cls == "team":
            model, form_class = TeamRole, TeamRoleForm
        else:
            raise Http404  # noqa

        competition = extra_context.get("competition")

        if pk is None:
            instance = model(competition=competition)
        else:
            instance = get_object_or_404(model, pk=pk, competition=competition)

        return self.generic_edit(
            request,
            model,
            instance=instance,
            form_class=form_class,
            permission_required=True,
            post_save_redirect=self.redirect(competition.urls["edit"]),
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_role(self, request, cls, pk, extra_context, **kwargs):
        if cls == "club":
            model = ClubRole
        elif cls == "team":
            model = TeamRole
        else:
            raise Http404
        competition = extra_context.get("competition")
        queryset = model.objects.filter(competition=competition)
        post_delete_redirect = self.redirect(
            f"{competition.urls['edit']}#{cls}_roles-tab"
        )
        return self.generic_delete(
            request,
            queryset,
            pk=pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_matchscoresheet(self, request, pk=None, **extra_context):
        match = extra_context.get("match")

        if pk is None:
            instance = MatchScoreSheet(match=match)
        else:
            instance = get_object_or_404(MatchScoreSheet, pk=pk, match=match)

        return self.generic_edit(
            request,
            MatchScoreSheet,
            instance=instance,
            form_fields=("image",),
            permission_required=True,
            post_save_redirect=self.redirect(match.urls["edit"]),
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_matchscoresheet(self, request, pk, **extra_context):
        match = extra_context.get("match")
        return self.generic_delete(
            request,
            match.scoresheets.all(),
            pk=pk,
            permission_required=True,
            post_delete_redirect=self.redirect(f"{match.urls['edit']}#scoresheets-tab"),
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_matchevent(self, request, pk=None, **extra_context):
        match = extra_context.get("match")

        if pk is None:
            instance = MatchEvent(match=match)
        else:
            instance = get_object_or_404(match.events, pk=pk)

        return self.generic_edit(
            request,
            MatchEvent,
            instance=instance,
            form_class=MatchEventForm,
            form_kwargs={"recorded_by": request.user},
            permission_required=True,
            post_save_redirect=self.redirect(f"{match.urls['edit']}#events-tab"),
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    @require_POST_m
    def reverse_matchevent(self, request, pk, **extra_context):
        """Put a live event right with a correction that reverses it."""
        match = extra_context.get("match")
        event = get_object_or_404(match.events, pk=pk)
        has_permission = get_40x_or_None(
            request,
            get_perms_for_model(MatchEvent, add=True),
            return_403=True,
            accept_global_perms=True,
        )
        if has_permission is not None:
            return has_permission
        try:
            match.reverse_event(event, recorded_by=request.user)
        except ValidationError as error:
            return HttpResponseBadRequest(error.messages[0])
        messages.success(request, _("The event has been corrected."))
        return self.redirect(f"{match.urls['edit']}#events-tab")

    @staff_login_required_m
    def list_drawformat(self, request, **extra_context):
        return self.generic_list(
            request,
            DrawFormat,
            paginate_by=0,
            permission_required=True,
            extra_context=extra_context,
        )

    @staff_login_required_m
    def edit_drawformat(self, request, pk=None, **extra_context):
        post_save_redirect = self.redirect(self.reverse("format:list"))
        return self.generic_edit(
            request,
            DrawFormat,
            pk=pk,
            form_class=DrawFormatForm,
            permission_required=True,
            post_save_redirect=post_save_redirect,
            extra_context=extra_context,
        )

    @staff_login_required_m
    def delete_drawformat(self, request, pk, **kwargs):
        return self.generic_delete(request, DrawFormat, pk=pk, permission_required=True)

    @staff_login_required_m
    def list_competitions(self, request, **extra_context):
        return self.generic_list(
            request,
            Competition,
            paginate_by=0,
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def perms_competition(self, request, competition, **kwargs):
        return self.generic_permissions(
            request, Competition, instance=competition, **kwargs
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_competition(self, request, extra_context, competition=None, **kwargs):
        if competition is None:
            competition = next_related_factory(Competition)
        elif request.method == "GET" and "_htmx_tab" not in request.GET:
            extra_context["setup"] = competition_setup(competition)
        return self.generic_edit(
            request,
            Competition,
            instance=competition,
            form_class=CompetitionForm,
            form_kwargs={"user": request.user},
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_competition(self, request, competition, extra_context, **kwargs):
        return self.generic_delete(
            request,
            Competition,
            pk=competition.pk,
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_season(self, request, competition, extra_context, season=None, **kwargs):
        if season is None:
            season = next_related_factory(Season, competition)
            dates = []
        else:
            dates = season.matches.dates("date", "day")

        extra_context.setdefault("dates", dates)
        if season.pk:
            extra_context.setdefault("match_days", match_days(season))
            if request.method == "GET" and "_htmx_tab" not in request.GET:
                extra_context.setdefault("setup", self.season_progress(season))
                # The first day with a result to enter, for the page's button.
                extra_context.setdefault(
                    "results_day",
                    awaiting_results(season.matches)
                    .order_by("date")
                    .values_list("date", flat=True)
                    .first(),
                )

        # In the order a season is set up: divisions, then when and where.
        related = (
            "divisions",
            "timeslots",
            "venues",
            "exclusions",
            "referees",
        )
        # Adhoc live stream events and their managed stream keys are only
        # relevant when the season is being live streamed, keep the tabs
        # hidden otherwise.
        if season.live_stream:
            related += ("live_stream_events", "live_stream_keys")

        return self.generic_edit(
            request,
            Season,
            instance=season,
            related=related,
            form_class=SeasonForm,
            form_kwargs={"user": request.user},
            post_save_redirect=self.redirect(competition.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def upstream_sync(self, request, competition, season, extra_context, **kwargs):
        """
        Queue a synchronisation of the season with its upstream provider.

        The work happens in a background task so that a slow or unavailable
        remote does not tie up the request; the outcome is written to the
        task log.
        """
        backend = season.upstream_backend
        if not season.upstream_enabled or backend is None:
            raise Http404(
                "Competition.upstream_url and Season.upstream_url must be set."
            )

        redirect_url = request.GET.get("next") or season.urls["edit"]

        if request.method == "GET":
            # Divisions and teams whose names have been changed locally are
            # not overwritten, so an upstream rename of one needs a human to
            # decide between the two names; show them the outstanding ones.
            context = dict(
                extra_context or {},
                competition=competition,
                season=season,
                backend=backend,
                cancel_url=redirect_url,
                renamed_divisions=upstream_renamed(season.divisions),
                renamed_teams=upstream_renamed(
                    Team.objects.filter(division__season=season)
                ).select_related("division"),
            )
            return self.render(
                request,
                self.template_path("season/upstream_sync.html"),
                context,
            )

        synchronise_upstream_season.delay(season.pk)
        messages.info(
            request,
            _("Synchronisation with %(provider)s has been queued.")
            % {"provider": backend.name},
        )
        return self.redirect(redirect_url)

    def _youtube_season_response(self, request, season):
        """
        The answer ``generic_edit`` would give in place of the season's edit
        page, or ``None`` when the user may go on: the same permission, then
        the checks of the admin site.
        """
        has_permission = get_40x_or_None(
            request,
            get_perms_for_model(Season, change=True),
            obj=season,
            return_403=True,
            accept_global_perms=True,
        )
        if has_permission is not None:
            return has_permission
        return self.site_redirect(request)

    def _youtube_flow(self, request, season, state):
        """
        The ``Flow`` for ``season``, the same when the user leaves for Google
        and when they come back. The code verifier that Google asks for on the
        way back is derived from ``state``, so that it need not be kept in the
        session, which the user can read on a site with signed cookies.
        """
        flow = season.flow(state=state)
        flow.redirect_uri = request.build_absolute_uri(self.reverse("youtube-callback"))
        flow.code_verifier = salted_hmac(
            "tournamentcontrol.competition.youtube", state, algorithm="sha256"
        ).hexdigest()
        return flow

    @competition_by_pk_m
    @staff_login_required_m
    def oauth_authorize(self, request, competition, season, **kwargs):
        response = self._youtube_season_response(request, season)
        if response is not None:
            return response

        if not (
            season.live_stream_client_id
            and season.live_stream_client_secret
            and season.live_stream_project_id
        ):
            messages.error(request, "OAuth2 application is not configured.")
            return self.redirect(season.urls["edit"])
        state = get_random_string(32)
        flow = self._youtube_flow(request, season, state)
        authorization_url, state = flow.authorization_url(
            # Enable offline access so that you can refresh an access token without
            # re-prompting the user for permission.
            access_type="offline",
            # Provide a hint to the Google Authentication Server. This is an
            # authenticated page so provide the user email address.
            login_hint=request.user.email,
            # Prompt the user to select an account.
            prompt="consent",  # Needs to be consent to get refresh token?
        )
        # Primary keys repeat between tenants, so the host is noted as well.
        request.session[YOUTUBE_AUTHORISATION_KEY] = {
            "state": state,
            "season": season.pk,
            "user": str(request.user.pk),
            "host": request.get_host(),
        }
        return self.redirect(authorization_url)

    @staff_login_required_m
    def oauth_callback(self, request, **kwargs):
        started = request.session.pop(YOUTUBE_AUTHORISATION_KEY, None)
        if (
            started is None
            or started["user"] != str(request.user.pk)
            or started["host"] != request.get_host()
        ):
            # There is no telling which season the reply is for.
            messages.error(request, YOUTUBE_NOT_COMPLETED_MESSAGE)
            return self.redirect(self.reverse("competition:list"))

        season = get_object_or_404(
            Season.objects.select_related("competition"), pk=started["season"]
        )
        response = self._youtube_season_response(request, season)
        if response is not None:
            return response

        flow = self._youtube_flow(request, season, started["state"])
        try:
            # Raises for a refusal, and for a reply whose state is missing or
            # different, before anything is exchanged. ``Warning`` is what
            # oauthlib raises when the user grants only some of the scopes.
            flow.fetch_token(authorization_response=request.build_absolute_uri())
        except (OAuth2Error, RequestException, Warning) as exc:
            log.warning(
                "YouTube authorisation of %s was not completed: %r",
                describe_season(season),
                exc,
            )
            messages.error(request, YOUTUBE_NOT_COMPLETED_MESSAGE)
            return self.redirect(f"{season.competition.urls['edit']}#seasons-tab")

        season.live_stream_refresh_token = flow.credentials.refresh_token
        season.live_stream_token_uri = flow.credentials.token_uri
        season.live_stream_client_id = flow.credentials.client_id
        season.live_stream_client_secret = flow.credentials.client_secret
        season.live_stream_scopes = flow.credentials.scopes
        season.save(
            update_fields=[
                "live_stream_refresh_token",
                "live_stream_token_uri",
                "live_stream_client_id",
                "live_stream_client_secret",
                "live_stream_scopes",
            ]
        )
        return self.redirect(season.urls["edit"])

    @competition_by_pk_m
    @staff_login_required_m
    def delete_season(self, request, extra_context, season, **kwargs):
        post_delete_redirect = self.redirect(
            f"{season.competition.urls['edit']}#seasons-tab"
        )
        return self.generic_delete(
            request,
            Season,
            pk=season.pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def perms_season(self, request, season, **kwargs):
        post_save_redirect = self.redirect(season.competition.urls["edit"])
        return self.generic_permissions(
            request,
            Season,
            instance=season,
            post_save_redirect=post_save_redirect,
            **kwargs,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def season_report(self, request, season, extra_context, **kwargs):
        teams = (
            Team.objects.filter(division__season=season)
            .order_by("club", "division", "order")
            .select_related("club")
        )
        return self.generic_list(
            request,
            teams,
            templates=self.template_path("season_report.html"),
            paginate_by=0,
            permission_required=False,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def season_summary(self, request, competition, season, extra_context, **kwargs):
        teams = (
            Team.objects.select_related("club", "division")
            .filter(division__season=season)
            .order_by("club__title", "division__order")
            .annotate(
                player_count=Sum(
                    Case(
                        When(people__is_player=True, then=1),
                        output_field=models.IntegerField(),
                    )
                ),
                non_player_count=Sum(
                    Case(
                        When(people__is_player=False, then=1),
                        output_field=models.IntegerField(),
                    )
                ),
            )
        )

        context = {
            "teams": teams,
            "season": season,
            "competition": competition,
        }
        context.update(extra_context)

        templates = self.template_path("season_summary.html")
        return self.render(request, templates, context)

    @competition_by_pk_m
    @staff_login_required_m
    def edit_timeslot(self, request, extra_context, season, pk=None, **kwargs):
        instance = SeasonMatchTime(season=season) if pk is None else None
        return self.generic_edit(
            request,
            season.timeslots,
            pk=pk,
            instance=instance,
            form_fields=(
                "start_date",
                "end_date",
                "start",
                "interval",
                "count",
            ),
            post_save_redirect=self.redirect(season.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_timeslot(self, request, season, pk, **kwargs):
        post_delete_redirect = self.redirect(f"{season.urls['edit']}#timeslots-tab")
        return self.generic_delete(
            request,
            SeasonMatchTime,
            pk=pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_seasonexclusiondate(
        self, request, season, extra_context, pk=None, **kwargs
    ):
        instance = SeasonExclusionDate(season=season) if pk is None else None
        return self.generic_edit(
            request,
            SeasonExclusionDate,
            pk=pk,
            instance=instance,
            form_fields=("date",),
            post_save_redirect=self.redirect(season.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_seasonexclusiondate(self, request, season, pk, **kwargs):
        post_delete_redirect = self.redirect(f"{season.urls['edit']}#exclusions-tab")
        return self.generic_delete(
            request,
            season.exclusions,
            pk=pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_venue(self, request, season, extra_context, venue=None, **kwargs):
        if venue is None:
            venue = next_related_factory(Venue, season)
            # By default timezone should inherit from the season
            venue.timezone = season.timezone

        return self.generic_edit(
            request,
            Venue,
            instance=venue,
            related=("grounds",),
            form_class=VenueForm,
            form_kwargs={"user": request.user},
            # formset_class=GroundFormSet,
            post_save_redirect=self.redirect(season.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_venue(self, request, season, venue, extra_context=None, **kwargs):
        post_delete_redirect = self.redirect(f"{season.urls['edit']}#venues-tab")
        return self.generic_delete(
            request,
            Venue,
            pk=venue.pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_ground(self, request, season, venue, extra_context, ground=None, **kwargs):
        if ground is None:
            ground = next_related_factory(Ground, venue, "venue")
            # By default timezone and geo should inherit from the venue
            ground.timezone = venue.timezone
            ground.latlng = venue.latlng

        def pre_save_callback(obj: Ground):
            # A ground newly streamed needs its stream made on YouTube up
            # front, so it cannot be saved before the season can reach
            # YouTube. A stream that already exists is only brought up to
            # date, or removed, so the ground is saved with a warning and
            # keeps its identifier for when YouTube can be reached.
            if not (obj.external_identifier or obj.live_stream):
                return
            if not season.youtube_ready:
                if not obj.external_identifier:
                    messages.error(request, YOUTUBE_NOT_AUTHORISED_MESSAGE)
                    return self.redirect(".")
                messages.warning(request, YOUTUBE_NOT_UPDATED_MESSAGE)
                return

            body = {
                "snippet": {
                    "title": f"{venue.season.competition} {venue.season} ({obj.title})",
                },
                "cdn": {
                    "ingestionType": "rtmp",
                    "frameRate": "variable",
                    "resolution": "variable",
                },
            }

            try:
                stream = None
                if obj.external_identifier:
                    if not obj.live_stream:
                        stream_id = obj.external_identifier
                        season.youtube.liveStreams().delete(
                            id=obj.external_identifier
                        ).execute()
                        obj.external_identifier = None
                        log.info("YouTube stream %r deleted", stream_id)
                        return

                    else:
                        body["id"] = obj.external_identifier
                        stream = (
                            season.youtube.liveStreams()
                            .update(part="snippet,cdn", body=body)
                            .execute()
                        )
                        log.info("YouTube stream %(id)r updated", stream)

                elif obj.live_stream:
                    stream = (
                        season.youtube.liveStreams()
                        .insert(part="snippet,cdn", body=body)
                        .execute()
                    )
                    obj.external_identifier = stream["id"]
                    log.info("YouTube stream %(id)r inserted", stream)

                if stream is not None:
                    obj.stream_key = stream["cdn"]["ingestionInfo"]["streamName"]

            except RefreshError:
                messages.error(request, YOUTUBE_AUTH_EXPIRED_MESSAGE)
                return self.redirect(".")
            except HttpError as exc:
                messages.error(request, exc.reason)
                return self.redirect(".")

        return self.generic_edit(
            request,
            venue.grounds,
            instance=ground,
            related=(),
            form_class=GroundForm,
            form_kwargs={"user": request.user},
            always_save=season.live_stream,
            pre_save_callback=pre_save_callback if season.live_stream else lambda o: o,
            post_save_redirect=self.redirect(venue.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_ground(self, request, venue, ground, extra_context=None, **kwargs):
        post_delete_redirect = self.redirect(f"{venue.urls['edit']}#grounds-tab")
        return self.generic_delete(
            request,
            Ground,
            pk=ground.pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_division(self, request, season, extra_context, division=None, **kwargs):
        if division is None:
            division = next_related_factory(Division, season)
        else:
            extra_context.setdefault("division_setup", division_setup(division))
            extra_context.setdefault("ladders", division_ladders(division))

        return self.generic_edit(
            request,
            Division,
            instance=division,
            related=(
                "teams",
                "stages",
                "exclusions",
            ),
            form_class=DivisionForm,
            form_kwargs={"user": request.user},
            post_save_redirect=self.redirect(season.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def bulk_create_division(self, request, season, extra_context, **kwargs):
        return self.generic_bulk_create(
            request,
            Division,
            form_class=DivisionBulkCreateForm,
            formset_class=bulk_create_formset_factory(
                DivisionBulkCreateForm, bulk_create_count(request)
            ),
            formset_kwargs={"parent": season},
            post_save_redirect=self.redirect(f"{season.urls['edit']}#divisions-tab"),
            templates=self.template_path("bulk_create.html", "division"),
            permission_required=True,
            extra_context={
                "cancel_url": f"{season.urls['edit']}#divisions-tab",
                **extra_context,
            },
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_division(self, request, season, division, **kwargs):
        post_delete_redirect = self.redirect(f"{season.urls['edit']}#divisions-tab")
        return self.generic_delete(
            request,
            Division,
            pk=division.pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def division_export_json(self, request, competition, season, division, **kwargs):
        """Export division as JSON DivisionStructure."""
        try:
            division_structure = division.to_division_structure()
        except Exception as e:
            messages.error(request, f"Failed to export division: {e}")
            return self.redirect(division.urls["edit"])

        response = HttpResponse(
            division_structure.model_dump_json(),
            content_type="application/json",
        )
        response["Content-Disposition"] = (
            "attachment; "
            f'filename="{competition.slug}_{season.slug}_{division.slug}.json"'
        )

        return response

    @competition_by_pk_m
    @staff_login_required_m
    def edit_divisionexclusiondate(
        self, request, division, extra_context, pk=None, **kwargs
    ):
        if pk is None:
            instance = DivisionExclusionDate(division=division)
        else:
            instance = None
        return self.generic_edit(
            request,
            DivisionExclusionDate,
            pk=pk,
            instance=instance,
            form_fields=("date",),
            post_save_redirect=self.redirect(division.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_divisionexclusiondate(self, request, division, pk, **kwargs):
        post_delete_redirect = self.redirect(f"{division.urls['edit']}#exclusions-tab")
        return self.generic_delete(
            request,
            division.exclusions,
            pk=pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_stage(self, request, division, extra_context, stage=None, **kwargs):
        if stage is None:
            stage = next_related_factory(Stage, division)

        def post_save_callback(obj):
            return self.redirect(obj.urls["edit"])

        return self.generic_edit(
            request,
            division.stages,
            pk=stage.pk,
            instance=stage,
            related=(
                "pools",
                "undecided_teams",
                "matches",
            ),
            form_class=StageForm,
            form_kwargs={"user": request.user},
            post_save_callback=post_save_callback,
            post_save_redirect=self.redirect(division.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_stage(self, request, division, stage, **kwargs):
        post_delete_redirect = self.redirect(f"{division.urls['edit']}#stages-tab")
        return self.generic_delete(
            request,
            division.stages,
            pk=stage.pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_pool(self, request, stage, extra_context, pool=None, **kwargs):
        if pool is None:
            pool = next_related_factory(StageGroup, stage)

        def post_save_callback(obj):
            if pool:
                return self.redirect(obj.urls["edit"])

        return self.generic_edit(
            request,
            StageGroup,
            instance=pool,
            related=(),
            form_class=StageGroupForm,
            form_kwargs={"user": request.user},
            post_save_callback=post_save_callback,
            post_save_redirect=self.redirect(stage.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_pool(self, request, stage, pool, **kwargs):
        post_delete_redirect = self.redirect(f"{stage.urls['edit']}#pools-tab")
        return self.generic_delete(
            request,
            stage.pools,
            pk=pool.pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_team(
        self,
        request,
        competition,
        season,
        division,
        extra_context,
        stage=None,
        team=None,
        **kwargs,
    ):
        """
        This view gets mounted twice, first at the division level and secondly
        at the stage level. When at the competition level it will deal with
        `Team` instances and with `UndecidedTeam` instances at the stage level.

         * raise a `Http404` when `Stage.order` == 1
        """
        related = ()

        if stage:
            model = UndecidedTeam
            post_save_redirect = self.redirect(stage.urls["edit"])
            form_class, form_kwargs = UndecidedTeamForm, {}
            if team is None:
                team = UndecidedTeam(stage=stage)
        else:
            model = Team
            post_save_redirect = self.redirect(division.urls["edit"])
            form_class, form_kwargs = TeamForm, {"division": division}
            if team is None:
                team = next_related_factory(Team, division)
            # only "real" teams have people in them
            related = ("people",)

        return self.generic_edit(
            request,
            model,
            instance=team,
            related=related,
            form_class=form_class,
            form_kwargs=form_kwargs,
            post_save_redirect=post_save_redirect,
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def bulk_create_team(self, request, division, extra_context, **kwargs):
        division_url = f"{division.urls['edit']}#teams-tab"
        return self.generic_bulk_create(
            request,
            Team,
            form_class=TeamBulkCreateForm,
            formset_class=bulk_create_formset_factory(
                TeamBulkCreateForm, bulk_create_count(request)
            ),
            formset_kwargs={"parent": division},
            post_save_redirect=self.redirect(division_url),
            templates=self.template_path("bulk_create.html", "team"),
            permission_required=True,
            extra_context={"cancel_url": division_url, **extra_context},
        )

    @competition_by_pk_m
    @staff_login_required_m
    def perms_team(self, request, team, **kwargs):
        division = kwargs.get("division")
        return self.generic_permissions(
            request,
            Team,
            instance=team,
            post_save_redirect=self.redirect(f"{division.urls['edit']}#teams-tab"),
            permission_required=True,
            **kwargs,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_team(
        self,
        request,
        competition,
        season,
        division,
        team,
        extra_context,
        stage=None,
        **kwargs,
    ):
        if team.matches.exists():
            return HttpResponseGone("The team has matches associated with it.")

        if stage:
            manager = stage.undecided_teams
            post_delete_redirect_url = self.reverse(
                "competition:season:division:stage:edit",
                args=(competition.pk, season.pk, division.pk, stage.pk),
            )
        else:
            manager = division.teams
            post_delete_redirect_url = self.reverse(
                "competition:season:division:edit",
                args=(competition.pk, season.pk, division.pk),
            )

        return self.generic_delete(
            request,
            manager,
            pk=team.pk,
            post_delete_redirect=self.redirect(post_delete_redirect_url),
            permission_required=False,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def team_club(self, request, competition, team, extra_context, **kwargs):
        """
        Give a team that has no club one of its own (``Team.ensure_club``),
        so that it can have people.
        """
        if team.club is not None:
            return self.redirect(f"{team.urls['edit']}#people-tab")

        for action, model, obj in team.ensure_club_permissions():
            has_permission = get_40x_or_None(
                request,
                get_perms_for_model(model, **{action: True}),
                obj=obj,
                return_403=True,
                accept_global_perms=True,
            )
            if has_permission is not None:
                return has_permission

        club = team.matching_club()
        if request.method == "POST":
            try:
                club = team.ensure_club()
            except ValidationError as exc:
                messages.error(request, " ".join(exc.messages))
            else:
                messages.success(
                    request,
                    _(
                        "%(team)s is now in the club %(club)s. Add its people "
                        "to the club, then link them to the team."
                    )
                    % {"team": team.title, "club": club.title},
                )
                return self.redirect(club.urls["edit"])

        context = dict(
            extra_context,
            team=team,
            club=club,
            cancel_url=f"{team.urls['edit']}#people-tab",
        )
        return self.render(request, self.template_path("team/club.html"), context)

    @competition_by_pk_m
    @staff_login_required_m
    def edit_teamassociation(self, request, team, extra_context, pk=None, **kwargs):
        if team.club is None:
            # A team's people come from its club, so there is nobody to
            # choose until the team has one.
            return self.redirect(team.urls["club"])

        if pk is None:
            instance = TeamAssociation(team=team)
        else:
            instance = get_object_or_404(team.people, pk=pk)

        return self.generic_edit(
            request,
            team.people,
            instance=instance,
            form_class=TeamAssociationForm,
            form_kwargs={
                "team": team,
            },
            post_save_redirect=self.redirect(team.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_teamassociation(self, request, team, pk, **kwargs):
        post_delete_redirect = self.redirect(f"{team.urls['edit']}#people-tab")
        return self.generic_delete(
            request,
            # A person with statistics for the team stays in it.
            team.people.removable(),
            pk=pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_seasonreferee(self, request, season, extra_context, pk=None, **kwargs):
        # FIXME this dance to establish an instance on a related object
        #       feels like it's broken to me. If provided with a related
        #       manager it should create against that? I might be over
        #       simplifying that - django.contrib.admin probably doesn't
        #       do that since they use a very flat admin (no nesting).
        if pk is None:
            instance = SeasonReferee(season=season)
        else:
            instance = get_object_or_404(season.referees, pk=pk)
        return self.generic_edit(
            request,
            season.referees,
            instance=instance,
            form_fields=("person", "club"),
            post_save_redirect=self.redirect(season.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_seasonreferee(self, request, season, pk, **kwargs):
        post_delete_redirect = self.redirect(f"{season.urls['edit']}#officials-tab")
        return self.generic_delete(
            request,
            season.referees,
            pk=pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_livestreamevent(self, request, season, extra_context, pk=None, **kwargs):
        if pk is None:
            instance = LiveStreamEvent(season=season)
        else:
            instance = get_object_or_404(season.live_stream_events, pk=pk)

        def pre_save_callback(obj: LiveStreamEvent):
            # The broadcast identifier is the primary key, so a new event
            # must create its broadcast on the YouTube platform up front.
            if obj.pk:
                return

            if not season.youtube_ready:
                messages.error(request, YOUTUBE_NOT_AUTHORISED_MESSAGE)
                return self.redirect(".")

            try:
                broadcast = (
                    season.youtube.liveBroadcasts()
                    .insert(
                        part="id,snippet,status,contentDetails",
                        body=build_live_stream_event_body(obj),
                    )
                    .execute()
                )
            except RefreshError:
                messages.error(request, YOUTUBE_AUTH_EXPIRED_MESSAGE)
                return self.redirect(".")
            except HttpError as exc:
                messages.error(request, exc.reason)
                return self.redirect(".")

            obj.external_identifier = broadcast["id"]
            log.info("YouTube video %(id)r inserted", broadcast)

        def post_save_callback(obj: LiveStreamEvent):
            # Queue nothing unless the season can reach YouTube: the task
            # could do nothing for it.
            if not season.youtube_ready:
                return None
            sync_live_stream_event.s(obj.pk).apply_async()
            return None

        return self.generic_edit(
            request,
            season.live_stream_events,
            instance=instance,
            related=(),
            form_class=LiveStreamEventForm,
            always_save=season.live_stream,
            pre_save_callback=pre_save_callback,
            post_save_callback=post_save_callback,
            post_save_redirect=self.redirect(
                f"{season.urls['edit']}#live_stream_events-tab"
            ),
            permission_required=True,
            extra_context=extra_context,
        )

    def _confirm_youtube_destroyed(
        self, request, season, instance, collection_name, redirect_response
    ):
        """
        Guard local deletion of a record backed by a YouTube resource.

        The record must not be removed from the database while its resource
        may still exist on the platform — that would leave clutter we have
        no way of removing. Destroy the resource first; a 404 means it is
        already gone, which is equally confirmation.

        Returns None when destruction is confirmed, otherwise the
        HttpResponse to return instead of deleting.
        """
        # Mirror the permission check performed by generic_delete so the
        # platform is never touched on behalf of a user who is not entitled
        # to delete the record locally.
        has_permission = get_40x_or_None(
            request,
            get_perms_for_model(type(instance), delete=True),
            obj=instance,
            return_403=not request.user.is_anonymous,
            accept_global_perms=True,
        )
        if has_permission is not None:
            return has_permission

        verbose_name = instance._meta.verbose_name

        if not season.youtube_ready:
            messages.error(
                request,
                _(
                    "YouTube access has not been authorised for this season; "
                    "unable to confirm the %s has been removed from the "
                    "platform."
                )
                % verbose_name,
            )
            return redirect_response

        try:
            getattr(season.youtube, collection_name)().delete(id=instance.pk).execute()
            log.info("YouTube resource %r deleted", instance.pk)
        except RefreshError:
            # Destruction cannot be confirmed without authorisation, so the
            # record must be retained.
            messages.error(request, YOUTUBE_AUTH_EXPIRED_MESSAGE)
            return redirect_response
        except HttpError as exc:
            if getattr(exc.resp, "status", None) != 404:
                messages.error(request, exc.reason)
                return redirect_response
            # Already absent from the platform — confirmed destroyed.
            log.info("YouTube resource %r already deleted", instance.pk)

        return None

    @competition_by_pk_m
    @staff_login_required_m
    def delete_livestreamevent(self, request, season, pk, **kwargs):
        post_delete_redirect = self.redirect(
            f"{season.urls['edit']}#live_stream_events-tab"
        )
        if request.method == "POST":
            event = get_object_or_404(season.live_stream_events, pk=pk)
            blocked = self._confirm_youtube_destroyed(
                request, season, event, "liveBroadcasts", post_delete_redirect
            )
            if blocked is not None:
                return blocked
        return self.generic_delete(
            request,
            season.live_stream_events,
            pk=pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_livestreamkey(self, request, season, extra_context, pk=None, **kwargs):
        if pk is None:
            instance = LiveStreamKey(season=season)
        else:
            instance = get_object_or_404(season.live_stream_keys, pk=pk)

        def pre_save_callback(obj: LiveStreamKey):
            # The liveStream identifier is the primary key, so a new record
            # must generate its stream on the YouTube platform up front. For
            # an existing record the platform update is cosmetic, so missing
            # credentials only warrant a warning.
            if not season.youtube_ready:
                if not obj.pk:
                    messages.error(request, YOUTUBE_NOT_AUTHORISED_MESSAGE)
                    return self.redirect(".")
                messages.warning(request, YOUTUBE_NOT_UPDATED_MESSAGE)
                return

            body = {
                "snippet": {
                    "title": f"{season.competition} {season} ({obj.title})",
                },
                "cdn": {
                    "ingestionType": "rtmp",
                    "frameRate": "variable",
                    "resolution": "variable",
                },
            }

            try:
                if obj.external_identifier:
                    body["id"] = obj.external_identifier
                    stream = (
                        season.youtube.liveStreams()
                        .update(part="snippet,cdn", body=body)
                        .execute()
                    )
                    log.info("YouTube stream %(id)r updated", stream)
                else:
                    stream = (
                        season.youtube.liveStreams()
                        .insert(part="snippet,cdn", body=body)
                        .execute()
                    )
                    obj.external_identifier = stream["id"]
                    log.info("YouTube stream %(id)r inserted", stream)

                obj.stream_key = stream["cdn"]["ingestionInfo"]["streamName"]

            except RefreshError:
                messages.error(request, YOUTUBE_AUTH_EXPIRED_MESSAGE)
                return self.redirect(".")
            except HttpError as exc:
                messages.error(request, exc.reason)
                return self.redirect(".")

        return self.generic_edit(
            request,
            season.live_stream_keys,
            instance=instance,
            # The reverse relation to events must not be enumerated as
            # related tabs — there is no nested namespace routed for it.
            related=(),
            form_class=LiveStreamKeyForm,
            always_save=season.live_stream,
            pre_save_callback=pre_save_callback,
            post_save_redirect=self.redirect(
                f"{season.urls['edit']}#live_stream_keys-tab"
            ),
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_livestreamkey(self, request, season, pk, **kwargs):
        post_delete_redirect = self.redirect(
            f"{season.urls['edit']}#live_stream_keys-tab"
        )
        if request.method == "POST":
            stream_key = get_object_or_404(season.live_stream_keys, pk=pk)
            # A key still referenced by events is protected — let
            # generic_delete refuse it without touching the platform.
            if not stream_key.live_stream_events.exists():
                blocked = self._confirm_youtube_destroyed(
                    request, season, stream_key, "liveStreams", post_delete_redirect
                )
                if blocked is not None:
                    return blocked
        return self.generic_delete(
            request,
            season.live_stream_keys,
            pk=pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def generate_draw(
        self, request, competition, season, division, stage, extra_context, **kwargs
    ):
        form_list = [
            DrawGenerationFormSet,
            DrawGenerationMatchFormSet,
        ]

        redirect_to = self.reverse(
            "competition:season:division:edit",
            args=(competition.pk, season.pk, division.pk),
        )

        # The wizard renders itself, so it is given what the admin's own
        # pages are: where Cancel goes, and the admin's field template.
        extra_context = {
            "cancel_url": f"{redirect_to}#stages-tab",
            "field_template": self.shell.field_template,
            "shell": self.shell,
            "stage": stage,
            **extra_context,
        }
        view = DrawGenerationWizard.as_view(
            form_list, extra_context=extra_context, redirect_to=redirect_to, stage=stage
        )

        return view(request)

    @competition_by_pk_m
    @staff_login_required_m
    def undo_draw(self, request, division, stage, **kwargs):
        LadderSummary.objects.filter(stage=stage).delete()
        LadderEntry.objects.filter(match__stage=stage).delete()

        # Multi-stage deletion to handle complex eval_related dependencies
        # Keep deleting matches until all are gone, starting with the most dependent ones
        while stage.matches.exists():
            # Find matches that have eval_related fields (dependent matches)
            dependent_matches = stage.matches.filter(
                Q(home_team_eval_related__isnull=False)
                | Q(away_team_eval_related__isnull=False)
            )

            if dependent_matches.exists():
                # Find matches that are NOT referenced by other matches
                # These are the "leaf" matches in the dependency tree that can be safely deleted
                referenced_match_ids = set()
                for match in dependent_matches:
                    if match.home_team_eval_related_id:
                        referenced_match_ids.add(match.home_team_eval_related_id)
                    if match.away_team_eval_related_id:
                        referenced_match_ids.add(match.away_team_eval_related_id)

                # Delete dependent matches that are not referenced by others
                deletable_dependent = dependent_matches.exclude(
                    pk__in=referenced_match_ids
                )
                if deletable_dependent.exists():
                    deletable_dependent.delete()
                else:
                    # If no dependent matches can be deleted, try deleting non-dependent ones
                    non_dependent_matches = stage.matches.filter(
                        home_team_eval_related__isnull=True,
                        away_team_eval_related__isnull=True,
                    )
                    if non_dependent_matches.exists():
                        non_dependent_matches.delete()
                    else:
                        # This shouldn't happen, but break to avoid infinite loop
                        break
            else:
                # No dependent matches left, delete all remaining matches
                stage.matches.all().delete()

        messages.success(request, _("Your draw has been undone."))
        return self.redirect(f"{division.urls['edit']}#stages-tab")

    @competition_by_pk_m
    @staff_login_required_m
    def edit_match(
        self,
        request,
        competition,
        season,
        division,
        stage,
        extra_context,
        match=None,
        **kwargs,
    ):
        if match is None:
            match = Match(stage=stage, include_in_ladder=stage.keep_ladder)

        base_url = request.build_absolute_uri("/").rstrip("/")

        def post_save_callback(obj: Match):
            # Queue nothing unless the season can reach YouTube: the task
            # could do nothing for it.
            if not season.youtube_ready:
                return None
            # An existing broadcast always needs syncing (update or delete). For
            # insert/update we additionally need a scheduled datetime, otherwise
            # the task would just no-op after rendering templates.
            if not obj.external_identifier:
                if not obj.live_stream:
                    return None
                if obj.get_datetime(ZoneInfo("UTC")) is None:
                    return None
            sync_live_stream.s(obj.pk, base_url=base_url).apply_async()
            return None

        return self.generic_edit(
            request,
            Match,
            instance=match,
            form_class=MatchStreamForm if season.live_stream else MatchEditForm,
            always_save=season.live_stream,
            post_save_redirect=self.redirect(
                request.GET.get("next") or stage.urls["edit"]
            ),
            post_save_callback=(
                post_save_callback if season.live_stream else lambda o: None
            ),
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def resync_match_live_stream(
        self,
        request,
        competition,
        season,
        division,
        stage,
        match,
        extra_context,
        **kwargs,
    ):
        """Re-push the current match title/description/schedule to its existing YouTube broadcast.

        Useful when a match's title, teams, or timing have changed since the broadcast
        was created and the public YouTube URL must be kept stable.
        """
        # Only a person who may change the match may re-push its broadcast,
        # as the match's own page asks.
        has_permission = get_40x_or_None(
            request,
            get_perms_for_model(Match, change=True),
            obj=match,
            return_403=True,
            accept_global_perms=True,
        )
        if has_permission is not None:
            return has_permission

        redirect_url = request.GET.get("next") or stage.urls["edit"]

        if request.method == "GET":
            context = dict(
                extra_context or {},
                match=match,
                competition=competition,
                season=season,
                division=division,
                stage=stage,
                cancel_url=redirect_url,
            )
            return self.render(
                request,
                self.template_path("match/resync_live_stream.html"),
                context,
            )

        if not season.youtube_ready:
            messages.error(request, YOUTUBE_NOT_AUTHORISED_MESSAGE)
            return self.redirect(redirect_url)

        if not match.live_stream or not match.external_identifier:
            messages.error(
                request,
                _("This match is not currently streaming; nothing to resync."),
            )
            return self.redirect(redirect_url)

        if match.get_datetime(ZoneInfo("UTC")) is None:
            messages.error(
                request,
                _("Cannot resync a match without a scheduled date and time."),
            )
            return self.redirect(redirect_url)

        sync_live_stream.s(
            match.pk, base_url=request.build_absolute_uri("/").rstrip("/")
        ).apply_async()

        messages.success(
            request,
            _("YouTube live stream resync has been queued."),
        )
        return self.redirect(redirect_url)

    @competition_by_pk_m
    @staff_login_required_m
    def referee_appointments(
        self,
        request,
        competition,
        season,
        division,
        stage,
        extra_context,
        match,
        **kwargs,
    ):
        return self.generic_edit(
            request,
            Match,
            instance=match,
            form_class=MatchRefereeForm,
            always_save=season.live_stream,
            post_save_redirect=self.redirect(
                request.GET.get("next") or stage.urls["edit"]
            ),
            permission_required=True,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def delete_match(self, request, stage, match, **kwargs):
        post_delete_redirect = self.redirect(f"{stage.urls['edit']}#matches-tab")
        return self.generic_delete(
            request,
            stage.matches,
            pk=match.pk,
            permission_required=True,
            post_delete_redirect=post_delete_redirect,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def edit_match_detail(self, request, stage, match, extra_context, **kwargs):
        # The page is not a generic_edit, so make the check it would: the
        # person may change this match, or every match.
        has_permission = get_40x_or_None(
            request,
            get_perms_for_model(Match, change=True),
            obj=match,
            return_403=not request.user.is_anonymous,
            accept_global_perms=True,
        )
        if has_permission is not None:
            return has_permission

        if not match.statistics_ready:
            messages.warning(
                request,
                _(
                    "Player statistics can be entered once both teams are "
                    "known and the result is in."
                ),
            )
            return self.redirect(match.urls["edit"])

        redirect_to = reverse("admin:index")

        home_queryset = match.statistics_roster(match.home_team)
        away_queryset = match.statistics_roster(match.away_team)

        if request.method == "POST":
            home = MatchStatisticFormset(
                data=request.POST,
                score=match.home_team_score,
                prefix="home",
                queryset=home_queryset,
            )

            away = MatchStatisticFormset(
                data=request.POST,
                score=match.away_team_score,
                prefix="away",
                queryset=away_queryset,
            )

            if home.is_valid() and away.is_valid():
                home.save()
                away.save()
                messages.success(request, _("Your changes have been saved."))
                return self.redirect(redirect_to)

        else:
            home = MatchStatisticFormset(
                prefix="home", score=match.home_team_score, queryset=home_queryset
            )
            away = MatchStatisticFormset(
                prefix="away", score=match.away_team_score, queryset=away_queryset
            )

        context = {
            "object": match,
            "formsets": (home, away),
        }
        context.update(extra_context)

        templates = self.template_path("match_detail.html")
        return self.render(request, templates, context)

    @competition_by_pk_m
    @staff_login_required_m
    def progression_list(self, request, competition, season, extra_context, **kwargs):
        stages = (
            Stage.objects.filter(division__season=season, order__gt=1)
            .select_related("division")
            .order_by("division__order", "order")
            .annotate(
                awaiting_progression=Count(
                    Case(
                        When(
                            Q(matches__home_team__isnull=True)
                            | Q(matches__away_team__isnull=True),
                            then=1,
                        )
                    )
                ),
            )
        )
        context = {
            "competition": competition,
            "season": season,
            "stages": stages,
        }
        context.update(extra_context)
        templates = self.template_path("progression_list.html")
        return self.render(request, templates, context)

    @competition_by_pk_m
    @staff_login_required_m
    def progress_teams(
        self, request, competition, season, division, stage, extra_context, **kwargs
    ):
        matches = (
            stage.matches.filter(team_needs_progressing)
            .exclude(legitimate_bye_match)
            .exclude(team_awaits_upstream)
            .exclude(team_awaits_own_ladder())
        )
        teams = stage.undecided_teams.fillable()

        if not matches:
            return HttpResponseGone()

        undecided = matches.filter(
            Q(home_team_undecided__isnull=False, home_team__isnull=True)
            | Q(away_team_undecided__isnull=False, away_team__isnull=True)
        )

        # Positional (P1, G1P2) and winner/loser references can be resolved
        # mechanically from results, whereas an undecided team may depend on
        # the outcome of matches in this very stage (eg. "Lower placed
        # qualifier" of two qualifying finals). Always progress the matches
        # which can be resolved before asking for undecided teams.
        def resolvable(match):
            home_team, away_team = match.eval(lazy=True)
            return (match.home_team is None and isinstance(home_team, Team)) or (
                match.away_team is None and isinstance(away_team, Team)
            )

        if undecided.exists() and not any(resolvable(match) for match in matches):
            try:
                follows = stage.comes_after
            except Stage.DoesNotExist:
                # The first stage of its division has no ladder to choose from.
                follows = None

            ladders = collections.OrderedDict()
            if follows is not None:
                if follows.pools.exists():
                    for pool in follows.pools.all():
                        ladders.setdefault(
                            pool, pool.ladder_summary.select_related("team__club")
                        )
                else:
                    ladders.setdefault(
                        None, follows.ladder_summary.select_related("team__club")
                    )

            extra_context["ladders"] = ladders

            generic_edit_kwargs = {
                "formset_class": ProgressTeamsFormSet,
                "formset_kwargs": {
                    "queryset": teams,
                    "stage": stage,
                },
                "model_or_manager": teams.model,
                "templates": self.template_path("progress_teams.html"),
            }
        else:
            generic_edit_kwargs = {
                "formset_class": ProgressMatchesFormSet,
                "formset_kwargs": {
                    "queryset": matches,
                },
                "model_or_manager": matches.model,
                "templates": self.template_path("progress_matches.html"),
            }

        return self.generic_edit_multiple(
            request,
            post_save_redirect=self.redirect(season.urls["edit"]),
            permission_required=False,
            extra_context=extra_context,
            **generic_edit_kwargs,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def day_runsheet(self, request, season, date, extra_context, **kwargs):
        # A row of the sheet walks to its competition for its links' URLs,
        # names its place (and under Workbook asks whether that place is a
        # ground with a camera), and lists its referees by name: select and
        # prefetch them so the sheet costs the same however long it is.
        matches = (
            season.matches.filter(date=date)
            .select_related("stage__division__season__competition", "play_at__ground")
            .prefetch_related("referees__person")
            .order_by("is_bye", "datetime", "play_at")
        )
        templates = self.template_path(
            "runsheet.html", season.slug, season.competition.slug
        )
        return self.generic_list(
            request,
            matches,
            templates=templates,
            paginate_by=0,
            permission_required=False,
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @csrf_exempt_m
    @staff_login_required_m
    def season_grid(self, request, season, mode, extra_context, **kwargs):
        # pass query string parameters along to the context
        for key, val in request.GET.items():
            extra_context.setdefault(key, val)

        if (
            getattr(settings, "TOURNAMENTCONTROL_ASYNC_PDF_GRID", False)
            and mode == "pdf"
        ):
            result = generate_pdf_grid.delay(
                season.pk,
                json_task_context(extra_context),
                templates=self.template_path("grid.html"),
            )
            redirect_to = self.reverse(
                "competition:season:grid-async",
                kwargs={
                    "competition_id": season.competition_id,
                    "season_id": season.pk,
                    "result_id": result.id,
                },
            )
            return self.redirect(redirect_to)

        try:
            return generate_fixture_grid(
                season,
                templates=self.template_path("grid.html"),
                format=mode,
                extra_context=extra_context,
            )
        except PrinceError as exc:
            log.exception("PDF for %s was not generated.", request.path)
            return self.pdf_failed(request, season.urls["edit"], extra_context, exc)

    @competition_by_pk_m
    @csrf_exempt_m
    @staff_login_required_m
    def day_grid(self, request, season, date, mode, extra_context, **kwargs):
        if (
            getattr(settings, "TOURNAMENTCONTROL_ASYNC_PDF_GRID", False)
            and mode == "pdf"
        ):
            result = generate_pdf_grid.delay(
                season.pk,
                json_task_context(extra_context),
                date.isoformat(),
                templates=self.template_path("grid.html"),
            )
            redirect_to = self.reverse(
                "competition:season:grid-async",
                kwargs={
                    "competition_id": season.competition_id,
                    "season_id": season.pk,
                    "result_id": result.id,
                },
            )
            return self.redirect(redirect_to)

        try:
            return generate_fixture_grid(
                season,
                templates=self.template_path("grid.html"),
                format=mode,
                extra_context=extra_context,
                dates=[date],
            )
        except PrinceError as exc:
            log.exception("PDF for %s was not generated.", request.path)
            return self.pdf_failed(request, season.urls["edit"], extra_context, exc)

    def pdf_failed(self, request, start_again, extra_context, error):
        """
        The PDF render failed for good with ``error``, in the background task
        or in this request. The error has already been reported, by the task
        or by the view that caught the ``PrinceError``, so explain it plainly
        instead of re-raising. A ``PrinceUnavailable`` will fail again, so the
        message does not ask the person to try again.
        """
        if isinstance(error, PrinceUnavailable):
            messages.error(request, PDF_UNAVAILABLE_MESSAGE)
        else:
            messages.error(request, PDF_FAILED_MESSAGE)
        context = dict(extra_context, start_again=start_again)
        templates = self.template_path("pdf_failed.html")
        return self.render(request, templates, context)

    @competition_by_pk_m
    @staff_login_required_m
    def grid_async(self, request, result_id, extra_context, **kwargs):
        # Read the state straight from the result backend: an AsyncResult
        # unsubscribes from the Redis result channel when it is ready or
        # garbage collected, which can deadlock the request (PdfResultTask).
        meta = generate_pdf_grid.backend.get_task_meta(result_id)

        if meta["status"] == states.FAILURE:
            start_again = kwargs["season"].urls["edit"]
            return self.pdf_failed(request, start_again, extra_context, meta["result"])

        if meta["status"] in states.PROPAGATE_STATES:
            raise meta["result"]

        if meta["status"] == states.SUCCESS:
            data = meta["result"]
            return HttpResponse(base64.b64decode(data), content_type="application/pdf")

        templates = self.template_path("wait.html", "scorecards")
        response = self.render(request, templates, extra_context)
        response["Refresh"] = SCORECARD_PDF_WAIT
        return response

    @competition_by_pk_m
    @staff_login_required_m
    def match_reschedule(self, request, competition, season, extra_context, **kwargs):
        matches = Match.objects.filter(
            match_unplayed,
            stage__division__season=season,
            stage__division__season__competition=competition,
        )

        dates = matches.dates("date", "day")

        if not dates:
            messages.error(request, _("No matches are available for rescheduling."))
            return self.redirect(season.urls["edit"])

        redirect_to = season.urls["edit"]

        if request.method == "POST":
            formset = RescheduleDateFormSet(
                matches=matches, dates=dates, data=request.POST
            )
            if formset.is_valid():
                changes = formset.save()
                if changes:
                    message = ngettext(
                        "Your change to %(count)d match has been saved.",
                        "Your changes to %(count)d matches have been saved.",
                        changes,
                    ) % {"count": changes}
                    messages.success(request, message)
                else:
                    messages.info(request, _("No matches were rescheduled."))
                return self.redirect(redirect_to)
        else:
            formset = RescheduleDateFormSet(matches=matches, dates=dates)

        context = {
            "dates": dates,
            "formset": formset,
            "model": matches.none(),
            "cancel_url": redirect_to,
        }
        context.update(extra_context)

        templates = self.template_path("reschedule.html")
        return self.render(request, templates, context)

    def _build_match_queryset(
        self,
        season,
        date,
        time=None,
        division=None,
        stage=None,
        round=None,
        visual=False,
    ):
        """Build queryset for match scheduling."""
        where = Q(date=date, is_bye=False)

        if stage:
            manager = stage.matches
            if round:
                where &= Q(round=round)
        elif division:
            manager = division.matches
        elif season:
            manager = season.matches

        if time is not None:
            where &= Q(time=time)

        # Visual schedule uses different ordering and includes play_at
        if visual:
            queryset = (
                season.matches.select_related("stage__division__season", "play_at")
                .filter(where)
                .order_by("stage__division__order", "stage__order", "round")
            )
        else:
            queryset = (
                manager.select_related("stage__division__season")
                .filter(where)
                .order_by("stage__division__order", "round", "datetime", "play_at")
            )

        return queryset

    def _build_venues_and_places(self, season):
        """Build venues and places data structures."""
        venues = collections.OrderedDict()
        for venue in season.venues.all():
            venues.setdefault(venue, [])

        for ground in Ground.objects.select_related("venue").filter(venue__in=venues):
            venues[ground.venue].append(ground)

        places = FauxQueryset(Place)
        for venue, grounds in venues.items():
            places.append(venue)
            for ground in grounds:
                places.append(ground)

        return venues, places

    def _build_visual_context(self, queryset):
        """Build visual-specific context data."""
        matches_hierarchy = collections.OrderedDict()
        unscheduled_matches = []
        scheduled_matches = []

        for match in queryset:
            division = match.stage.division
            stage = match.stage

            if division not in matches_hierarchy:
                matches_hierarchy[division] = collections.OrderedDict()
            if stage not in matches_hierarchy[division]:
                matches_hierarchy[division][stage] = []

            matches_hierarchy[division][stage].append(match)

            if match.time is None or match.play_at is None:
                unscheduled_matches.append(match)
            else:
                scheduled_matches.append(match)

        return {
            "matches_hierarchy": matches_hierarchy,
            "unscheduled_matches": unscheduled_matches,
            "scheduled_matches": scheduled_matches,
        }

    def _handle_visual_schedule_form(
        self, request, queryset, places, timeslots, extra_context, templates, season
    ):
        """Handle form processing for visual schedule."""
        if request.method == "POST":
            formset = MatchScheduleFormSet(
                data=request.POST,
                queryset=queryset,
                places=places,
                timeslots=timeslots,
            )

            if formset.is_valid():
                changes = 0
                for form in formset:
                    if form.has_changed():
                        form.save()
                        changes += 1

                if changes:
                    message = ngettext(
                        "Your change to %(count)d match has been saved.",
                        "Your changes to %(count)d matches have been saved.",
                        changes,
                    ) % {"count": changes}
                    messages.success(request, message)
                else:
                    messages.info(request, _("No matches were updated."))

                # Check if we should redirect back to self (visual schedule)
                if request.POST.get("redirect_to_self"):
                    return self.redirect(request.path)
                else:
                    return self.redirect(season.urls["edit"])
        else:
            formset = MatchScheduleFormSet(
                queryset=queryset,
                places=places,
                timeslots=timeslots,
            )

        return formset

    @competition_by_pk_m
    @staff_login_required_m
    def match_schedule(
        self,
        request,
        competition,
        season,
        date,
        time=None,
        division=None,
        stage=None,
        round=None,
        visual=False,
        **kwargs,
    ):
        """Match scheduling interface - supports both standard and visual modes."""
        # Extract extra_context from kwargs (injected by decorator)
        extra_context = kwargs.pop("extra_context", {})

        queryset = self._build_match_queryset(
            season,
            date,
            time=time,
            division=division,
            stage=stage,
            round=round,
            visual=visual,
        )

        venues, places = self._build_venues_and_places(season)

        # Get timeslots for the day
        timeslots = season.get_timeslots(date)

        if visual:
            # Visual schedule specific validation
            if not timeslots:
                messages.error(
                    request,
                    _(
                        "The visual scheduler can only be used when timeslots are specified for this season."
                    ),
                )
                return self.redirect(season.urls["edit"])

            # Handle visual schedule form processing and build context
            formset = self._handle_visual_schedule_form(
                request,
                queryset,
                places,
                timeslots,
                extra_context,
                self.template_path("match/visual_schedule.html"),
                season,
            )

            # If POST resulted in redirect, return it
            if isinstance(formset, HttpResponseRedirect):
                return formset

            # Build visual-specific context
            visual_context = self._build_visual_context(queryset)

            context = {
                "formset": formset,
                "season": season,
                "date": date,
                "dates": season.matches.dates("date", "day"),
                "places": places,
                "timeslots": timeslots,
                "venues": venues,
                **visual_context,
            }
            context.update(extra_context)

            templates = self.template_path("match/visual_schedule.html")
            return self.render(request, templates, context)
        else:
            # Standard schedule using generic_edit_multiple
            return self.generic_edit_multiple(
                request,
                queryset,
                formset_class=MatchScheduleFormSet,
                formset_kwargs={
                    "places": places,
                    "timeslots": timeslots,
                },
                post_save_redirect=self.redirect(f"{season.urls['edit']}#schedule-tab"),
                templates=self.template_path("match/schedule.html"),
                extra_context=extra_context,
            )

    @competition_by_pk_m
    @staff_login_required_m
    def match_visual_schedule(
        self,
        request,
        competition,
        season,
        date,
        extra_context,
        **kwargs,
    ):
        """
        Visual drag-and-drop match scheduling interface.
        Delegates to match_schedule with visual=True.
        """
        return self.match_schedule(
            request,
            competition,
            season,
            date,
            visual=True,
            **kwargs,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def match_results(
        self,
        request,
        competition,
        season,
        date,
        extra_context,
        division=None,
        time=None,
        **kwargs,
    ):
        # Back to the season's match days, where this day now shows its results.
        redirect_to = f"{season.urls['edit']}#schedule-tab"

        matches = (
            Match.objects.filter(
                stage__division__season=season,
                stage__division__season__competition=competition,
                date=date,
            )
            # everything each match's form and row reads, in the one query
            .select_related(
                "home_team",
                "away_team",
                "home_team_undecided",
                "away_team_undecided",
                "home_team_eval_related",
                "away_team_eval_related",
                "play_at",
                "stage__division",
            )
            .defer(
                "live_stream_thumbnail_image",
                "home_team_eval_related__live_stream_thumbnail_image",
                "away_team_eval_related__live_stream_thumbnail_image",
            )
        )

        if division is not None:
            matches = matches.filter(stage__division=division)

        # ensure only matches with progressed teams are able to be updated
        matches = matches.exclude(team_needs_progressing, is_bye=False)
        matches = matches.exclude(home_team__isnull=True, away_team__isnull=True)

        # FIXME too complex, be verbose so we can all read and understand it
        if time is not None:
            base = Q(time=time)
            bye_kwargs = matches.filter(time=time).values("stage", "round")
            time_or_byes = functools.reduce(
                operator.or_, [Q(time__isnull=True, **kw) for kw in bye_kwargs], base
            )
            matches = matches.filter(time_or_byes)
        else:
            matches = matches.order_by("date", "time", "play_at")

        match_queryset = matches.filter(is_bye=False)
        bye_queryset = matches.filter(is_bye=True)

        if request.method == "POST":
            match_formset = MatchResultFormSet(
                data=request.POST, queryset=match_queryset, prefix="matches"
            )
            bye_formset = MatchResultFormSet(
                data=request.POST, queryset=bye_queryset, prefix="byes"
            )

            if match_formset.is_valid() and bye_formset.is_valid():
                match_formset.save()
                bye_formset.save()
                messages.success(request, _("Your changes have been saved."))
                return self.redirect(redirect_to)
        else:
            match_formset = MatchResultFormSet(
                queryset=match_queryset, prefix="matches"
            )
            bye_formset = MatchResultFormSet(queryset=bye_queryset, prefix="byes")

        context = {
            "competition": competition,
            "season": season,
            "date": date,
            "division": division,
            "match_formset": match_formset,
            "bye_formset": bye_formset,
            "matches": matches,
            "cancel_url": redirect_to,
        }
        context.update(extra_context)

        templates = self.template_path("match_results.html")
        return self.render(request, templates, context)

    # FIXME
    @competition_by_pk_m
    @staff_login_required_m
    def match_washout(
        self, request, competition, season, date, extra_context, time=None, **kwargs
    ):
        matches = Match.objects.filter(
            stage__division__season__id=season.pk,
            stage__division__season__competition__id=competition.pk,
            date=date,
        ).order_by("stage__division__order", "is_bye", "datetime", "play_at")

        # ensure only matches with progressed teams are able to be updated
        matches = matches.filter(match_unplayed)

        # FIXME too complex, be verbose so we can all read and understand it
        if time is not None:
            base = Q(time=time)
            bye_kwargs = matches.filter(time=time).values("stage", "round")
            time_or_byes = functools.reduce(
                operator.or_, [Q(time__isnull=True, **kw) for kw in bye_kwargs], base
            )
            matches = matches.filter(time_or_byes)

        return self.generic_edit_multiple(
            request,
            matches,
            formset_class=MatchWashoutFormSet,
            templates=self.template_path("match_washout.html"),
            post_save_redirect=self.redirect(season.urls["edit"]),
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def match_live_stream(
        self, request, competition, season, date, extra_context, **kwargs
    ):
        matches = Match.objects.filter(
            stage__division__season__id=season.pk,
            stage__division__season__competition__id=competition.pk,
            date=date,
            play_at__ground__live_stream=True,
        ).order_by("datetime", "play_at", "pk")

        base_url = request.build_absolute_uri("/").rstrip("/")

        def post_save_callback(obj: Match):
            # Queue nothing unless the season can reach YouTube: the task
            # could do nothing for it.
            if not season.youtube_ready:
                return None
            # An existing broadcast always needs syncing (update or delete). For
            # insert/update we additionally need a scheduled datetime, otherwise
            # the task would just no-op after rendering templates.
            if not obj.external_identifier:
                if not obj.live_stream:
                    return None
                if obj.get_datetime(ZoneInfo("UTC")) is None:
                    return None
            sync_live_stream.s(obj.pk, base_url=base_url).apply_async()
            return None

        return self.generic_edit_multiple(
            request,
            matches,
            formset_class=MatchLiveStreamFormSet,
            templates=self.template_path("match_live_stream.html"),
            post_save_callback=post_save_callback,
            post_save_redirect=self.redirect(season.urls["edit"]),
            extra_context=extra_context,
        )

    @competition_by_pk_m
    @staff_login_required_m
    def match_live_stream_resync(
        self, request, competition, season, date, extra_context, **kwargs
    ):
        """Re-push every match marked to stream on camera-equipped fields for the day.

        A quick bulk equivalent of the per-match "Resync live stream" action, but
        create-or-update rather than update-only: it also creates the broadcast for
        matches that were marked to stream but never got one synced (e.g. toggled
        via the bulk view before sync_live_stream was wired up to it), in addition
        to updating already-created broadcasts (e.g. after changing the season
        thumbnail). Relies on sync_live_stream/_apply_sync's existing
        create-or-update semantics, keyed on external_identifier.
        """
        redirect_url = season.urls["edit"]

        if request.method != "POST":
            return self.redirect(redirect_url)

        if not season.youtube_ready:
            messages.error(request, YOUTUBE_NOT_AUTHORISED_MESSAGE)
            return self.redirect(redirect_url)

        matches = Match.objects.filter(
            stage__division__season__id=season.pk,
            stage__division__season__competition__id=competition.pk,
            date=date,
            play_at__ground__live_stream=True,
            live_stream=True,
        )

        base_url = request.build_absolute_uri("/").rstrip("/")
        count = 0
        for match in matches:
            # A new broadcast needs a scheduled datetime to insert; an existing
            # one always needs syncing, to push updated title/thumbnail/schedule.
            if (
                not match.external_identifier
                and match.get_datetime(ZoneInfo("UTC")) is None
            ):
                continue
            sync_live_stream.s(match.pk, base_url=base_url).apply_async()
            count += 1

        if count:
            message = ngettext(
                "YouTube live stream resync has been queued for %(count)d match.",
                "YouTube live stream resync has been queued for %(count)d matches.",
                count,
            ) % {"count": count}
            messages.success(request, message)
        else:
            messages.info(
                request, _("No currently-streaming matches to resync for this day.")
            )
        return self.redirect(redirect_url)

    @staff_login_required_m
    def scorecard_report(self, request, **extra_context):
        from tournamentcontrol.competition.wizards import (
            FilterForm,
            SeasonForm,
            scorecardwizard_factory,
        )

        ScorecardWizard = scorecardwizard_factory(app=self, extra_context=extra_context)
        wizard = ScorecardWizard.as_view(form_list=[SeasonForm, FilterForm])
        return wizard(request)

    @staff_login_required_m
    @competition_by_pk_m
    def json_division_builder(self, request, competition, season, **extra_context):
        """JSON-based division structure builder for power users."""
        return self.generic_edit_multiple(
            request,
            season.divisions,  # Use season's divisions manager
            formset_class=DivisionStructureJSONFormSet,
            formset_kwargs={"instance": season},  # Pass season as instance
            post_save_redirect=self.redirect(season.urls["edit"]),
            templates=self.template_path("json_division_builder.html"),
            extra_context={
                **extra_context,
                "season": season,
                "competition": competition,
                "cancel_url": season.urls["edit"],
            },
        )

    @competition_by_pk_m
    @staff_login_required_m
    def scorecards(
        self,
        request,
        competition,
        season,
        mode,
        stage=None,
        date=None,
        time=None,
        **kwargs,
    ):
        if stage is not None:
            if stage.matches_needing_printing.exists():
                matches = stage.matches_needing_printing.all()
            else:
                matches = stage.matches.all()
        else:
            matches = season.matches.all()

        # legacy/undocumented, remove this?
        if "d" in request.GET:
            matches = matches.filter(stage__division__slug=request.GET["d"])

        if date is not None:
            matches = matches.filter(date=date)

        if time is not None:
            matches = matches.filter(time=time)

        matches = matches.exclude(legitimate_bye_match)

        extra_context = {
            "competition": competition,
            "season": season,
            "date": date,
            "time": time,
            "stage": stage,
        }

        templates = self.template_path("scorecards.html", competition.slug, season.slug)

        if mode == "pdf":
            # The task arguments must be JSON types, so model instances are
            # passed by primary key and reloaded by the task, and the date and
            # time as ISO strings.
            kw = {
                "match_pks": [pk for pk in matches.values_list("pk", flat=True)],
                "templates": templates,
                "extra_context": {
                    "date": date.isoformat() if date is not None else None,
                    "time": time.isoformat() if time is not None else None,
                },
                "season_pk": season.pk,
            }
            if stage is not None:
                kw["stage_pk"] = stage.pk
            if hasattr(request, "tenant"):
                kw["_schema_name"] = request.tenant.schema_name
                kw["base_url"] = request.build_absolute_uri("/")

            result = generate_pdf_scorecards.delay(**kw)

            reverse_kwargs = {
                "competition_id": competition.pk,
                "season_id": season.pk,
                "result_id": result.id,
            }

            redirect_to = self.reverse(
                "competition:season:scorecards-async", kwargs=reverse_kwargs
            )
            response = self.redirect(redirect_to)
        else:
            output = generate_scorecards(matches, templates, mode, extra_context, stage)
            response = HttpResponse(output)

        return response

    @competition_by_pk_m
    @staff_login_required_m
    def scorecards_async(self, request, result_id, extra_context, **kwargs):
        # Read the state straight from the result backend: an AsyncResult
        # unsubscribes from the Redis result channel when it is ready or
        # garbage collected, which can deadlock the request (PdfResultTask).
        meta = generate_pdf_scorecards.backend.get_task_meta(result_id)

        if meta["status"] == states.FAILURE:
            start_again = self.reverse("scorecard-report")
            return self.pdf_failed(request, start_again, extra_context, meta["result"])

        if meta["status"] in states.PROPAGATE_STATES:
            raise meta["result"]

        if meta["status"] == states.SUCCESS:
            data = meta["result"]
            return HttpResponse(base64.b64decode(data), content_type="application/pdf")

        templates = self.template_path("wait.html", "scorecards")
        response = self.render(request, templates, extra_context)
        response["Refresh"] = SCORECARD_PDF_WAIT
        return response

    @competition_by_pk_m
    @staff_login_required_m
    def highest_point_scorer(self, request, division, extra_context, **kwargs):
        # Get the statistics directly and group by person
        # This approach avoids GROUP BY issues by working with the statistics model directly
        statistics = (
            SimpleScoreMatchStatistic.objects.for_division(division)
            .totals(
                "player__uuid",
                "player__first_name",
                "player__last_name",
                "player__club__title",
            )
            .annotate(
                uuid=F("player__uuid"),
                first_name=F("player__first_name"),
                last_name=F("player__last_name"),
                club__title=F("player__club__title"),
            )
            .exclude(played__isnull=True)
            .exclude(played=0)
            .values(
                "uuid",
                "first_name",
                "last_name",
                "club__title",
                "played",
                "points",
                "mvp",
            )
            .order_by("-points", "played")
        )

        # Create separate querysets for different ordering
        scorers = statistics.order_by("-points", "played")
        mvp = statistics.order_by("-mvp", "played")

        context = {
            "scorers": scorers,
            "mvp": mvp,
        }
        context.update(extra_context)

        templates = self.template_path("scorers.html")
        return self.render(request, templates, context)

    # from RegistrationBase

    @staff_login_required_m
    def list_clubs(self, request, **extra_context):
        return self.generic_list(
            request,
            Club,
            paginate_by=0,
            permission_required=True,
            extra_context=extra_context,
        )

    @registration
    def edit_club(self, request, extra_context, club=None, **kwargs):
        templates = {
            Team: select_template(
                self.shell.names(
                    "tournamentcontrol/competition/admin/club/team.inc.html"
                )
            ).template.name,
        }
        extra_context.setdefault("templates", templates)
        return self.generic_edit(
            request,
            Club,
            instance=club,
            form_class=ClubEditForm,
            related=(
                "members",
                "staff",
                "teams",
            ),
            permission_required=True,
            extra_context=extra_context,
        )

    @staff_login_required_m
    def delete_club(self, request, club_id, **kwargs):
        return self.generic_delete(request, Club, pk=club_id, permission_required=True)

    @staff_login_required_m
    def edit_person(self, request, club_id, person_id=None, **kwargs):
        club = get_object_or_404(Club, pk=club_id)

        if person_id is None:
            person = Person(club=club)
        else:
            person = get_object_or_404(Person, pk=person_id)

        extra_context = kwargs.pop("extra_context", {})
        extra_context.update({"club": club, "person": person, "component": self})
        return self.generic_edit(
            request,
            Person,
            instance=person,
            form_class=PersonEditForm,
            related=("statistics",),
            post_save_redirect=self.redirect(person.club.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
        )

    @staff_login_required_m
    def transfer_person(self, request, club_id, person_id, **kwargs):
        club = get_object_or_404(Club, pk=club_id)
        person = get_object_or_404(Person, pk=person_id)

        extra_context = kwargs.pop("extra_context", {})
        extra_context.update({"club": club, "person": person, "component": self})

        return self.generic_edit(
            request,
            Person,
            instance=person,
            form_fields=("club",),
            related=(),
            post_save_redirect=self.redirect(club.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
            changed_messages=(
                (messages.SUCCESS, _("The {model} has been transferred successfully.")),
            ),
        )

    @registration
    @staff_login_required_m
    def merge_person(self, request, club, extra_context, person, **kwargs):
        return self.generic_edit(
            request,
            club.members,
            instance=person,
            form_class=PersonMergeForm,
            related=(),
            post_save_redirect=self.redirect(person.club.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
        )

    @registration
    @staff_login_required_m
    def delete_person(self, request, club, person, extra_context, **kwargs):
        return self.generic_delete(
            request,
            # Nobody with statistics recorded, or part way through a season.
            club.members.deletable(),
            pk=person.pk,
            post_delete_redirect=self.redirect(club.urls["edit"]),
            permission_required=True,
            extra_context=extra_context,
        )

    @registration
    def edit_clubassociation(
        self, request, club, extra_context, clubassociation_id=None, **kwargs
    ):
        # A new official belongs to the club whose page added it, and saving
        # returns to that club's officials.
        instance = ClubAssociation(club=club) if clubassociation_id is None else None
        return self.generic_edit(
            request,
            ClubAssociation,
            pk=clubassociation_id,
            instance=instance,
            post_save_redirect=self.redirect(f"{club.urls['edit']}#staff-tab"),
            form_class=ClubAssociationForm,
            form_kwargs={
                "user": request.user,
                "club": club,
            },
            permission_required=True,
            extra_context=extra_context,
        )

    @registration
    def officials(self, request, club, season, extra_context, **kwargs):
        # Read only is no longer a switch for the entire application, it is
        # decided by the season below.  FIXME
        read_only, scheduled_read_only = False, None
        if season.complete:
            if not request.user.is_superuser:
                read_only = True

        if read_only:
            messages.add_message(
                request,
                messages.INFO,
                _("This season is now read-only to club administrators."),
            )
        elif scheduled_read_only:
            sro = {
                "time": scheduled_read_only.strftime("%H:%M"),
                "date": scheduled_read_only.strftime("%d/%m/%Y"),
            }
            messages.add_message(
                request,
                messages.WARNING,
                _(
                    "This season will become read-only to club administrators "
                    "at %(time)s on %(date)s."
                )
                % sro,
            )

        if read_only:
            templates = self.template_path("officials_list.html")
            return self.render(request, templates, extra_context)

        templates = self.template_path("officials.html")
        return self.generic_edit_multiple(
            request,
            SeasonAssociation,
            queryset=season.officials.filter(club=club),
            formset_class=SeasonAssociationFormSet,
            formset_kwargs={
                "user": request.user,
                "club": club,
                "season": season,
            },
            post_save_redirect="club:edit",
            post_save_redirect_args=(club.pk,),
            templates=templates,
            extra_context=extra_context,
        )

    @registration
    def edit_team_members(self, request, club, team, extra_context, **kwargs):
        # FIXME this is a hangover from before we had permissions on generics
        read_only, scheduled_read_only = request.user.is_superuser, False

        # Read only is presently applied to the entire application, but we
        # really need to be able to provide granular control for specific
        # seasons.  FIXME
        if team.division.season.complete:
            if not request.user.is_superuser:
                read_only = True

        if read_only:
            messages.add_message(
                request,
                messages.INFO,
                _("This team is now read-only to club administrators."),
            )
        elif scheduled_read_only:
            sro = {
                "time": scheduled_read_only.strftime("%H:%M"),
                "date": scheduled_read_only.strftime("%d/%m/%Y"),
            }
            messages.add_message(
                request,
                messages.WARNING,
                _(
                    "This team will become read-only to club administrators at "
                    "%(time)s on %(date)s."
                )
                % sro,
            )

        if read_only and not request.user.is_superuser:
            templates = self.template_path("team_members.html")
            return self.render(request, templates, extra_context)

        return self.generic_edit_multiple(
            request,
            TeamAssociation,
            formset_class=TeamAssociationFormSet,
            formset_kwargs={"user": request.user, "instance": team},
            post_save_redirect="club:edit",
            post_save_redirect_args=(club.pk,),
            permission_required=True,
            extra_context=extra_context,
        )

    @registration
    @staff_login_required_m
    def registration_form(
        self, request, club, season, teams, competition, mode, extra_context, **kwargs
    ):
        data = collections.OrderedDict()

        # Each team's players and staff, loaded for all the teams at once:
        # the same filters and ordering as a query for each team (#470).
        teams = teams.select_related("division").prefetch_related(
            Prefetch(
                "people",
                queryset=TeamAssociation.objects.filter(
                    is_player=True, person__isnull=False
                ).select_related("person"),
                to_attr="players",
            ),
            Prefetch(
                "people",
                queryset=TeamAssociation.objects.filter(
                    roles__isnull=False, person__isnull=False
                )
                .order_by("roles__id", "person__last_name", "person__first_name")
                .select_related("person")
                .prefetch_related("roles"),
                to_attr="staff",
            ),
        )

        for team in teams:
            for pa in team.players:
                data.setdefault(team, collections.OrderedDict()).setdefault(
                    "players", []
                ).append(
                    (
                        # Zero is a shirt number; only none at all is blank.
                        "" if pa.number is None else pa.number,
                        pa.person.first_name.strip(),
                        pa.person.last_name.strip(),
                        pa.person.email,
                    )
                )

            for pa in team.staff:
                for role in pa.roles.all():
                    data.setdefault(team, collections.OrderedDict()).setdefault(
                        "staff", collections.OrderedDict()
                    ).setdefault(role.name, set()).add(
                        (
                            pa.person.first_name.strip(),
                            pa.person.last_name.strip(),
                            pa.person.email,
                        )
                    )

        extra_context["data"] = data

        templates = [
            f"tournamentcontrol/rego/{competition.slug}/{season.slug}/"
            "registration_form.html",
            f"tournamentcontrol/rego/{competition.slug}/registration_form.html",
            "tournamentcontrol/rego/registration_form.html",
            f"tournamentcontrol/rego/{self.shell.name}/registration_form.html",
        ]

        res = TemplateResponse(request, templates, extra_context)

        if mode == "pdf":
            try:
                pdf = prince(res.render().content)
            except PrinceError as exc:
                log.exception("PDF for %s was not generated.", request.path)
                return self.pdf_failed(request, club.urls["edit"], extra_context, exc)
            return HttpResponse(pdf, content_type="application/pdf")

        return res
