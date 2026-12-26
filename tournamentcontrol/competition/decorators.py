import datetime
import logging
import time
from functools import wraps
from urllib.parse import ParseResult

from dateutil.parser import parse
from django.db.models import Count, Prefetch, Q
from django.db.models.functions import Lower
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.utils.decorators import method_decorator

from tournamentcontrol.competition.models import (
    Club,
    Competition,
    Division,
    Match,
    Season,
    Stage,
    StageGroup,
    Team,
)
from tournamentcontrol.competition.query import can_preview, may_preview

logger = logging.getLogger(__name__)


@method_decorator
def registration(f, *a, **kw):
    @wraps(f)
    def _decorated(*args, **kwargs):
        club_id = kwargs.pop("club_id", None)
        person_id = kwargs.pop("person_id", None)
        season_id = kwargs.pop("season_id", None)
        team_id = kwargs.pop("team_id", None)

        if club_id:
            club = get_object_or_404(Club, pk=club_id)
            kwargs["club"] = club

            if person_id:
                person = get_object_or_404(club.members, pk=person_id)
                kwargs["person"] = person

            if season_id:
                season = get_object_or_404(
                    Season, pk=season_id, competition__clubs=club
                )
                kwargs["season"] = season

                # Knowing the season implies the competition
                kwargs["competition"] = season.competition

                # List of teams for the season.
                kwargs["teams"] = club.teams.filter(division__season=season)

            if team_id:
                team = get_object_or_404(club.teams, pk=team_id)
                kwargs["team"] = team

                # Knowing the team implies the division, season, competition.
                kwargs["division"] = team.division
                kwargs["season"] = team.division.season
                kwargs["competition"] = team.division.season.competition

        extra_context = kwargs.pop("extra_context", {})
        extra_context.update(kwargs)
        kwargs["extra_context"] = extra_context

        return f(*args, **kwargs)

    return _decorated


def competition_by_pk(f, *a, **kw):
    @wraps(f)
    def _decorated(request, *args, **kwargs):
        competition_id = kwargs.pop("competition_id", None)
        division_id = kwargs.pop("division_id", None)
        season_id = kwargs.pop("season_id", None)
        stage_id = kwargs.pop("stage_id", None)
        team_id = kwargs.pop("team_id", None)
        venue_id = kwargs.pop("venue_id", None)
        ground_id = kwargs.pop("ground_id", None)
        pool_id = kwargs.pop("pool_id", None)
        match_id = kwargs.pop("match_id", None)

        datestr = kwargs.pop("datestr", None)
        timestr = kwargs.pop("timestr", None)

        if competition_id:
            competition = get_object_or_404(Competition, pk=competition_id)
            kwargs["competition"] = competition
            if season_id:
                season = get_object_or_404(
                    competition.seasons.select_related(
                        "competition",
                    ).prefetch_related(
                        "referees__person__user",
                        "referees__club",
                        "timeslots",
                    ),
                    pk=season_id,
                )
                kwargs["season"] = season
                if division_id:
                    division = get_object_or_404(
                        season.divisions.select_related("season__competition"),
                        pk=division_id,
                    )
                    kwargs["division"] = division
                    if stage_id:
                        stage = get_object_or_404(
                            division.stages.select_related(
                                "division__season__competition"
                            ),
                            pk=stage_id,
                        )
                        kwargs["stage"] = stage
                        if team_id:
                            team = get_object_or_404(
                                stage.undecided_teams.select_related(
                                    "stage__division__season__competition"
                                ),
                                pk=team_id,
                            )
                            kwargs["team"] = team

                        if pool_id:
                            pool = get_object_or_404(
                                stage.pools.select_related(
                                    "stage__division__season__competition"
                                ),
                                pk=pool_id,
                            )
                            kwargs["pool"] = pool

                        if match_id:
                            match = get_object_or_404(
                                stage.matches.select_related(
                                    "stage__division__season__competition"
                                ),
                                pk=match_id,
                            )
                            kwargs["match"] = match

                    elif team_id:
                        team = get_object_or_404(
                            division.teams.select_related(
                                "division__season__competition"
                            ),
                            pk=team_id,
                        )
                        kwargs["team"] = team
                elif venue_id:
                    venue = get_object_or_404(
                        season.venues.select_related("season__competition"), pk=venue_id
                    )
                    kwargs["venue"] = venue
                    if ground_id:
                        ground = get_object_or_404(
                            venue.grounds.select_related("venue__season__competition"),
                            pk=ground_id,
                        )
                        kwargs["ground"] = ground

                        if match_id:
                            match = get_object_or_404(ground.matches, pk=match_id)
                            kwargs["match"] = match
                    elif match_id:
                        match = get_object_or_404(venue.matches, pk=match_id)
                        kwargs["match"] = match

        if datestr:
            kwargs["date"] = parse(datestr).date()
            if timestr:
                kwargs["time"] = datetime.time(*time.strptime(timestr, "%H%M")[3:5])

        kwargs["base_url"] = ParseResult(
            "https" if request.is_secure() else "http",
            request.get_host(),
            "/",
            "",
            "",
            "",
        ).geturl()

        extra_context = kwargs.pop("extra_context", {})
        extra_context.update(kwargs)
        kwargs["extra_context"] = extra_context

        return f(request, *args, **kwargs)

    return _decorated


competition_by_pk_m = method_decorator(competition_by_pk)


def mark_preview(request):
    """
    Note that the response to ``request`` shows something the public may
    not see, so that ``competition_by_slug`` keeps it out of shared caches.
    """
    request.competition_preview = True


def preview_filter(request, path):
    """
    The lookups that keep a disabled season and a draft division out of a
    query, through ``path`` to the division (``""`` when the query is of
    divisions). None for a user who may preview, whose objects are checked
    once found (``check_preview``); filtering in the query itself costs the
    public nothing.
    """
    if may_preview(request.user):
        return {}
    division = f"{path}__" if path else ""
    return {f"{division}draft": False, f"{division}season__enabled": True}


def check_preview(request, season, division=None):
    """
    Raise Http404 unless the user may see ``season`` and ``division``. One
    the public may not see, shown to a user who may preview it, marks the
    response a preview (``mark_preview``).
    """
    if not season.enabled:
        if not can_preview(request.user, season):
            raise Http404("No Season matches the given query.")
        mark_preview(request)
    if division is not None and division.draft:
        if not can_preview(request.user, division):
            raise Http404("No Division matches the given query.")
        mark_preview(request)


def visible_divisions(request, season):
    """
    The divisions of ``season`` the user may see (``visible_to``). For a
    user who may preview, one in draft among them marks the response a
    preview (``mark_preview``); the public asks nothing more of the database.
    """
    divisions = season.divisions.visible_to(request.user)
    if may_preview(request.user) and divisions.filter(draft=True).exists():
        mark_preview(request)
    return divisions


def competition_by_slug(f, *a, **kw):
    """
    Resolve the slugs of a public page into its objects. A disabled season
    or a draft division gives Http404, unless the user may preview it
    (``tournamentcontrol.competition.query.can_preview``), in which case the
    response is marked ``Cache-Control: private`` and ``Vary: Cookie``.
    """

    @wraps(f)
    def _decorated(*args, **kwargs):
        response = _resolve(*args, **kwargs)
        request = args[0]
        if getattr(request, "competition_preview", False):
            patch_cache_control(response, private=True)
            patch_vary_headers(response, ["Cookie"])
        return response

    def _resolve(*args, **kwargs):
        request = args[0]
        # The competitions the site shows: method_decorator hands us the view
        # bound to its Application instance. A view's own ``competition``
        # argument hides any global of that name, so the site is not looked
        # up among the globals the view refers to.
        site = getattr(getattr(f, "func", None), "__self__", None)
        manager = getattr(site, "_competitions", None)
        if manager is None:
            manager = Competition.objects

        club_slug = kwargs.pop("club", None)
        competition_slug = kwargs.pop("competition", None)
        division_slug = kwargs.pop("division", None)
        pool_slug = kwargs.pop("pool", None)
        season_slug = kwargs.pop("season", None)

        venue_slug = kwargs.pop("venue", None)
        ground_slug = kwargs.pop("ground", None)

        stage_slug = kwargs.pop("stage", None)
        team_slug = kwargs.pop("team", None)
        match_pk = kwargs.pop("match", None)

        datestr = kwargs.pop("datestr", None)

        # see if there is an original node, we might need it later
        o_node = kwargs.pop("node", None)

        # Resolve the deepest model in a single query using select_related,
        # then derive all parent objects from the result. This replaces the
        # previous approach of level-by-level resolution with prefetch_related.
        #
        # Live-stream thumbnail blobs are only needed by the thumbnail views,
        # never drag them out of the database for public pages.

        if competition_slug:
            allowed = manager.filter(slug=competition_slug)

            if season_slug and division_slug:
                # Division-level resolution — one query covers competition,
                # season, and division via select_related.
                if pool_slug and stage_slug:
                    pool = get_object_or_404(
                        StageGroup.objects.select_related(
                            "stage__division__season__competition"
                        ).defer(
                            "stage__division__season__live_stream_thumbnail_image",
                        ),
                        slug=pool_slug,
                        stage__slug=stage_slug,
                        stage__division__slug=division_slug,
                        stage__division__season__slug=season_slug,
                        stage__division__season__competition__in=allowed,
                        **preview_filter(request, "stage__division"),
                    )
                    stage = pool.stage
                    stage.pool_count = StageGroup.objects.filter(stage=stage).count()
                    division = stage.division
                    season = division.season
                    competition = season.competition
                    kwargs["pool"] = pool
                    kwargs["stage"] = stage

                elif stage_slug:
                    stage = get_object_or_404(
                        Stage.objects.select_related("division__season__competition")
                        .defer("division__season__live_stream_thumbnail_image")
                        .annotate(pool_count=Count("pools")),
                        slug=stage_slug,
                        division__slug=division_slug,
                        division__season__slug=season_slug,
                        division__season__competition__in=allowed,
                        **preview_filter(request, "division"),
                    )
                    division = stage.division
                    season = division.season
                    competition = season.competition
                    kwargs["stage"] = stage

                elif team_slug:
                    team = get_object_or_404(
                        Team.objects.select_related(
                            "club", "division__season__competition"
                        ).defer("division__season__live_stream_thumbnail_image"),
                        slug=team_slug,
                        division__slug=division_slug,
                        division__season__slug=season_slug,
                        division__season__competition__in=allowed,
                        **preview_filter(request, "division"),
                    )
                    division = team.division
                    season = division.season
                    competition = season.competition
                    kwargs["team"] = team

                    # List of players for this team.
                    players = (
                        team.people.select_related("person")
                        .prefetch_related("person__user")
                        .filter(is_player=True)
                        .with_statistics(team)
                    )
                    players = players.extra(
                        select={"has_number": "number IS NULL"},
                        order_by=(
                            "has_number",
                            "number",
                            "person__last_name",
                            "person__first_name",
                        ),
                    )
                    kwargs["players"] = players

                elif match_pk:
                    match = get_object_or_404(
                        Match.objects.select_related(
                            "stage__division__season__competition"
                        ).defer(
                            "live_stream_thumbnail_image",
                            "stage__division__season__live_stream_thumbnail_image",
                        ),
                        pk=match_pk,
                        stage__division__slug=division_slug,
                        stage__division__season__slug=season_slug,
                        stage__division__season__competition__in=allowed,
                        **preview_filter(request, "stage__division"),
                    )
                    division = match.stage.division
                    season = division.season
                    competition = season.competition
                    kwargs["match"] = match

                else:
                    division = get_object_or_404(
                        Division.objects.select_related("season__competition").defer(
                            "season__live_stream_thumbnail_image"
                        ),
                        slug=division_slug,
                        season__slug=season_slug,
                        season__competition__in=allowed,
                        **preview_filter(request, ""),
                    )
                    season = division.season
                    competition = season.competition

                check_preview(request, season, division)
                kwargs["division"] = division

                # Because Division and StageGroup use the same template
                # we will use special context value of parent as the base
                # for ladders and matches_by_date (both models have these
                # methods implemented.
                kwargs["parent"] = kwargs.get("pool", division)

                # So we can build a navigation hierarchy, select extra
                # column which tells us if the division in a list of
                # divisions is the current scope.
                kwargs["divisions"] = season.divisions.extra(
                    select={"current": "id = %s"},
                    select_params=(division.pk,),
                )

            elif season_slug:
                season = get_object_or_404(
                    Season.objects.select_related("competition").defer(
                        "live_stream_thumbnail_image"
                    ),
                    slug=season_slug,
                    competition__in=allowed,
                    **({} if may_preview(request.user) else {"enabled": True}),
                )
                check_preview(request, season)
                competition = season.competition

            else:
                competition = get_object_or_404(
                    manager.prefetch_related(
                        Prefetch("seasons", Season.objects.navigation())
                    ),
                    slug=competition_slug,
                )

            kwargs["competition"] = competition

            if season_slug:
                kwargs["season"] = season

                # List of clubs participating in this season, through a
                # division the user may see: a club whose only teams are
                # in a draft division would otherwise reveal the draw
                # being prepared. visible_divisions() marks the response
                # a preview when a draft division is among them, so a
                # previewer's club list is never stored by a shared
                # cache and served to the public. Each club carries its
                # team_count in those same divisions, and the list is
                # ordered by title (case-insensitively, slug breaking
                # ties), all in the one query that reads the list.
                divisions = visible_divisions(request, season)
                kwargs["clubs"] = (
                    competition.clubs.filter(teams__division__in=divisions)
                    .annotate(
                        team_count=Count(
                            "teams",
                            filter=Q(teams__division__in=divisions),
                            distinct=True,
                        )
                    )
                    .order_by(Lower("title"), "slug")
                )

                # We should deprecate this if it is unused in templates.
                kwargs["other_seasons"] = competition.seasons.navigation().exclude(
                    slug=season_slug
                )

                # So we can build a navigation hierarchy, select extra column
                # which tells us if the season in a list of seasons is the
                # current scope.
                kwargs["seasons"] = competition.seasons.navigation().extra(
                    select={"current": "id = %s"},
                    select_params=(season.pk,),
                )

                # List of venues setup for this season.
                kwargs["venues"] = season.venues.all()

                if venue_slug:
                    venue = get_object_or_404(season.venues, slug=venue_slug)
                    kwargs["venue"] = venue

                    # List of grounds for this venue.
                    kwargs["grounds"] = venue.grounds.all()

                    if ground_slug:
                        ground = get_object_or_404(venue.grounds, slug=ground_slug)
                        kwargs["ground"] = ground

        if club_slug:
            club = get_object_or_404(Club, slug=club_slug)
            kwargs["club"] = club
            season = kwargs.get("season")
            if season:
                kwargs["teams"] = club.teams.filter(
                    division__in=visible_divisions(request, season)
                ).prefetch_related("division", "stage_group")

        if datestr:
            # the url patterns only promise eight digits, not a real date
            try:
                kwargs["date"] = parse(datestr).date()
            except ValueError:
                raise Http404("Invalid date.")

        logger.debug("o_node = %s", o_node)

        logger.debug('kwargs["node"] = %s', o_node)

        extra_context = kwargs.pop("extra_context", {})
        extra_context.update(kwargs)
        kwargs["extra_context"] = extra_context

        return f(*args, **kwargs)

    return _decorated


competition_by_slug_m = method_decorator(competition_by_slug)
