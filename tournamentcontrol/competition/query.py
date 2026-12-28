from django.apps import apps
from django.db.models import (
    BooleanField,
    Case,
    Count,
    Exists,
    F,
    FloatField,
    Func,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.query import QuerySet
from django.utils import timezone

from tournamentcontrol.competition.utils import (
    team_needs_progressing,
    team_title_case_clause,
    undecided_team_awaits_own_ladder,
    undecided_team_awaits_upstream,
)


def may_preview(user):
    """
    Whether ``user`` could preview anything at all: an active superuser, or
    an active staff user. Asks nothing of the database, so a public page can
    use it to decide, for an anonymous visitor, to filter in its own query.
    ``can_preview`` says whether the user may preview a particular object.
    """
    return bool(user.is_active and (user.is_superuser or user.is_staff))


def can_preview(user, obj_or_model):
    """
    Whether ``user`` may see a season or division the public may not (a
    disabled season, a draft division) on the public site.

    A superuser may. So may a signed-in staff user who may change that kind
    of object (``competition.change_season``, ``competition.change_division``),
    whether by the model permission or by an object permission on the object
    given. Given a model, only the model permission counts.
    """
    if not may_preview(user):
        return False
    if user.is_superuser:
        return True
    if isinstance(obj_or_model, type):
        model, obj = obj_or_model, None
    else:
        model, obj = type(obj_or_model), obj_or_model
    perm = f"{model._meta.app_label}.change_{model._meta.model_name}"
    if user.has_perm(perm):
        return True
    return obj is not None and user.has_perm(perm, obj)


def season_visible_q(user, path=""):
    """
    A ``Q`` for the rows whose season, reached through ``path`` (``""`` for
    a query of seasons), ``user`` may see on the public site: of an enabled
    competition, and enabled or one the user may preview (``visible_to``).
    For a user who cannot preview, plain lookups through the query's joins.
    """
    to = f"{path}__" if path else ""
    q = Q(**{f"{to}competition__enabled": True})
    if not may_preview(user):
        return q & Q(**{f"{to}enabled": True})
    Season = apps.get_model("competition", "Season")
    if can_preview(user, Season):
        return q
    return q & Q(**{f"{path or 'pk'}__in": Season.objects.visible_to(user)})


def division_visible_q(user, path=""):
    """
    A ``Q`` for the rows whose division, reached through ``path`` (``""``
    for a query of divisions), ``user`` may see on the public site: of a
    season the user may see (``season_visible_q``), and out of draft or one
    the user may preview (``visible_to``).
    """
    to = f"{path}__" if path else ""
    q = season_visible_q(user, f"{to}season")
    if not may_preview(user):
        return q & Q(**{f"{to}draft": False})
    Division = apps.get_model("competition", "Division")
    if can_preview(user, Division):
        return q
    return q & Q(**{f"{path or 'pk'}__in": Division.objects.visible_to(user)})


class PreviewQuerySet(QuerySet):
    """
    A queryset whose ``public()`` leaves out what the public may not see,
    and whose ``visible_to(user)`` adds back what ``user`` may preview.
    """

    def visible_to(self, user):
        """
        What ``user`` may see on the public site: ``public()``, and each
        object left out of it that the user may preview (``can_preview``).
        Asks nothing of the database for a user who cannot preview.
        """
        if not may_preview(user):
            return self.public()
        if can_preview(user, self.model):
            return self
        public = self.public()
        previewed = [
            obj.pk
            for obj in self.exclude(pk__in=public.values("pk"))
            if can_preview(user, obj)
        ]
        return self.filter(Q(pk__in=public.values("pk")) | Q(pk__in=previewed))


class CompetitionQuerySet(QuerySet):
    def public(self):
        """The competitions the public site shows: those enabled."""
        return self.filter(enabled=True)


class SeasonQuerySet(PreviewQuerySet):
    def public(self):
        """The seasons the public may see: those enabled."""
        return self.filter(enabled=True)

    def navigation(self):
        """
        Only what a list of seasons needs to link to, order and filter each
        one: where it lives (``competition`` and ``slug``), what to call it
        (``title`` and ``short_title``), whether to offer it (``enabled``),
        when it runs (``start_date``), where it sits (``order``) and whether
        it is over (``complete``). Every public page lists every season of
        every competition, so nothing else is read, including any field added
        to the model later. A template that asks for anything else costs a
        query for each season.

        This chooses columns and leaves no season out: ask for ``public()``
        as well. A list to navigate by holds what the public may see, and is
        the same for everybody, editors included, because a site may cache
        the whole page.
        """
        return self.only(
            "competition",
            "title",
            "short_title",
            "slug",
            "enabled",
            "start_date",
            "order",
            "complete",
        )


class DivisionQuerySet(PreviewQuerySet):
    """
    QuerySet to allow divisions to be easily filtered by their draft status.
    """

    def public(self):
        return self.filter(draft=False)


class StageQuerySet(QuerySet):
    def with_ladder(self):
        return self.filter(keep_ladder=True, ladder_summary__isnull=False).distinct()

    def with_ladder_data(self):
        """
        Annotate ``pool_count`` and prefetch everything required to
        render the ladder structure used by ``Division.ladders`` — each
        stage's ``ladder_summary`` and each of its pools' ``ladder_summary``
        — with ``team__club`` joined in a single SQL statement per
        relation.

        Keeps the N+1-safe prefetch construction co-located with the
        ``StageQuerySet`` so any view that needs the same shape can reuse
        it without duplicating ``Prefetch`` boilerplate.
        """
        LadderSummary = apps.get_model("competition", "LadderSummary")
        StageGroup = apps.get_model("competition", "StageGroup")
        ladder_summary_qs = LadderSummary.objects.select_related("team__club")
        return self.annotate(pool_count=Count("pools")).prefetch_related(
            Prefetch("ladder_summary", queryset=ladder_summary_qs),
            Prefetch(
                "pools",
                queryset=StageGroup.objects.prefetch_related(
                    Prefetch("ladder_summary", queryset=ladder_summary_qs),
                ),
            ),
        )


class UndecidedTeamQuerySet(QuerySet):
    def of_our_own(self):
        """
        The undecided teams a person can act on here: all but the upstream
        sync's placeholder (``undecided_team_awaits_upstream`` in ``utils``),
        which only the provider can name. The progression page, the home
        page, the match and pool forms and the draw all read
        ``stage.undecided_teams.of_our_own()``, so the placeholder is left out
        in one place.
        """
        return self.exclude(undecided_team_awaits_upstream())

    def fillable(self):
        """
        The places a person can fill now: those of our own, less any whose
        formula names a place on the ladder of its own stage while that ladder
        is open (``undecided_team_awaits_own_ladder`` in ``utils``). The
        progression page leaves a match out while a side of it waits on that
        ladder (``team_awaits_own_ladder``); the places formset, and the home
        page's count of places, apply the same rule.
        """
        return self.of_our_own().exclude(undecided_team_awaits_own_ladder())


class MatchQuerySet(QuerySet):
    def future(self, date=None):
        if date is None:
            date = timezone.now().date()
        return self.filter(date__gte=date)

    def playable(self):
        return self.exclude(is_bye=True)

    def videos(self):
        return self.filter(videos__isnull=False).order_by("datetime").distinct()

    def _team_titles(self):
        """
        Calculate a placeholder title for teams that will require progression.
        """
        return self.annotate(
            home_team_title=team_title_case_clause("home_team"),
            away_team_title=team_title_case_clause("away_team"),
        )

    def with_result_state(self):
        """
        Annotate the state of each match's result, in the database:

        ``has_result``
            a bye has been processed, or both scores are in, or the match was
            forfeited or washed out;

        ``needs_progressing``
            a team is still to be decided by progression;

        ``result_editable``
            the result may be entered by hand: never for a match mirrored from
            an upstream provider, always for a bye, otherwise once both teams
            are known.
        """
        has_result = Case(
            When(is_bye=True, then=F("bye_processed")),
            When(
                Q(home_team_score__isnull=False, away_team_score__isnull=False)
                | Q(is_forfeit=True)
                | Q(is_washout=True),
                then=Value(True),
            ),
            default=Value(False),
            output_field=BooleanField(),
        )
        needs_progressing = Exists(
            self.model.objects.filter(team_needs_progressing, pk=OuterRef("pk"))
        )
        result_editable = Case(
            When(upstream_id__isnull=False, then=Value(False)),
            When(is_bye=True, then=Value(True)),
            When(needs_progressing=True, then=Value(False)),
            default=Value(True),
            output_field=BooleanField(),
        )
        return self.annotate(
            has_result=has_result, needs_progressing=needs_progressing
        ).annotate(result_editable=result_editable)

    def history(self):
        """
        The matches that hold a record of play: a result (``has_result`` of
        :meth:`with_result_state`, which counts a processed bye, a forfeit and
        a washout), or any event, statistic or score sheet recorded against
        them. Deleting one of these would lose what happened.
        """
        records = (
            apps.get_model("competition", model)
            for model in ("MatchEvent", "SimpleScoreMatchStatistic", "MatchScoreSheet")
        )
        recorded = Q()
        for model in records:
            recorded |= Exists(model.objects.filter(match=OuterRef("pk")))
        return self.with_result_state().filter(Q(has_result=True) | recorded)

    def public(self):
        """
        The matches the public may follow live: of a public competition and
        season (``CompetitionQuerySet.public``, ``SeasonQuerySet.public``),
        of a division out of draft (``DivisionQuerySet.public``), not a bye,
        and with both teams known, as a match page needs. A site that shows
        only some competitions narrows the competitions further; that is the
        site's, and is not known here.
        """
        Competition = apps.get_model("competition", "Competition")
        Season = apps.get_model("competition", "Season")
        Division = apps.get_model("competition", "Division")
        return self.filter(
            stage__division__season__competition__in=Competition.objects.public(),
            stage__division__season__in=Season.objects.public(),
            stage__division__in=Division.objects.public(),
            is_bye=False,
            home_team__isnull=False,
            away_team__isnull=False,
        )

    def in_progress(self):
        """
        The matches being played: not a bye, no result yet, and started. A
        match has started once it has a start event or a live score event
        (see ``MatchEvent``), or its scoreboard clock was started by hand.

        A venue whose clocks start by themselves on schedule records no start
        event, so a match there is in progress from its first score.
        """
        MatchEvent = apps.get_model("competition", "MatchEvent")
        started = MatchEvent.objects.live().filter(
            match=OuterRef("pk"),
            kind__in=(MatchEvent.Kind.START, MatchEvent.Kind.SCORE),
        )
        return (
            self.filter(is_bye=False, is_forfeit=False, is_washout=False)
            .exclude(home_team_score__isnull=False, away_team_score__isnull=False)
            .filter(Q(clock_started_at__isnull=False) | Exists(started))
        )


class MatchEventQuerySet(QuerySet):
    def live(self):
        """
        The events that stand: neither a correction nor reversed by one. A
        mistake is put right by a correction that reverses it, never by
        editing or deleting it, so these are what the log now says.
        """
        return self.exclude(kind=self.model.Kind.CORRECTION).filter(
            ~self.model.reversed_expression()
        )

    def totals(self):
        """The points of each side's live score events."""
        scores = self.live().filter(kind=self.model.Kind.SCORE)
        return scores.aggregate(
            home=Sum("points", filter=Q(side="home"), default=0),
            away=Sum("points", filter=Q(side="away"), default=0),
        )

    def points_by_player(self):
        """The points of the live score events that name a player, by person."""
        scores = self.live().filter(kind=self.model.Kind.SCORE, player__isnull=False)
        return {
            row["player"]: row["total"]
            for row in scores.order_by().values("player").annotate(total=Sum("points"))
        }


class LadderEntryQuerySet(QuerySet):
    def _all(self):
        qs = self.annotate(
            diff=F("score_for") - F("score_against"),
            margin=Func(
                F("score_for") - F("score_against"),
                function="ABS",
                output_field=FloatField(),
            ),
        )

        qs = qs.select_related("team__club")

        return qs


class StatisticQuerySet(QuerySet):
    def played(self):
        return self.exclude(played=0)

    def for_division(self, division):
        return self.filter(match__stage__division=division)

    def totals(self, *group_fields):
        """
        Sum ``played``, ``points`` and ``mvp`` for each distinct combination
        of ``group_fields``, as dictionaries.
        """
        return self.values(*group_fields).annotate(
            played=Sum("played"), points=Sum("points"), mvp=Sum("mvp")
        )


class PersonQuerySet(QuerySet):
    def playing_for(self, *teams):
        """The people linked as players to any of ``teams``."""
        return self.filter(
            teamassociation__team__in=[team for team in teams if team is not None],
            teamassociation__is_player=True,
        ).distinct()

    def deletable(self):
        """
        The people who can be deleted: those with no statistics recorded, who
        are not in a team of a season that has started.
        """
        return self.exclude(statistics__isnull=False).exclude(
            teamassociation__team__division__season__start_date__lt=timezone.now()
        )


class TeamAssociationQuerySet(QuerySet):
    def removable(self):
        """
        The people who can be taken out of their team: those with no
        statistics recorded in one of the team's matches.
        """
        SimpleScoreMatchStatistic = apps.get_model(
            "competition", "SimpleScoreMatchStatistic"
        )
        statistics = SimpleScoreMatchStatistic.objects.filter(
            Q(match__home_team=OuterRef("team")) | Q(match__away_team=OuterRef("team")),
            player=OuterRef("person"),
        )
        return self.filter(~Exists(statistics))

    def with_statistics(self, team):
        """
        Total each person's played, points and MVP counts for ``team``.

        ``TeamAssociation.statistics()`` makes a query of its own for every
        person, so a team page with a roster of twenty made twenty more. This
        does the same sums, over the same matches, as one subquery for each
        in the query which fetches the roster; ``statistics()`` returns them
        without asking the database again.
        """
        SimpleScoreMatchStatistic = apps.get_model(
            "competition", "SimpleScoreMatchStatistic"
        )
        stats = SimpleScoreMatchStatistic.objects.filter(
            Q(match__home_team=team) | Q(match__away_team=team),
            player=OuterRef("person"),
        ).order_by()

        def total(field):
            return Subquery(
                stats.values("player").annotate(total=Sum(field)).values("total")
            )

        return self.annotate(
            stat_played=total("played"),
            stat_points=total("points"),
            stat_mvp=total("mvp"),
        )
