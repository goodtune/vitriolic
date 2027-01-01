"""
The scoreboard of a ground: which match it shows, and that match's clock.

A scoreboard is a screen at a ground (or laid over its live stream) that
shows the score of the match being played and counts its periods down. The
score is the match's progress score, kept by a scorer; it is not the result.

The clock is not stored or pushed. It runs from one moment, the match's
scheduled time or the moment the scorer started it, through the periods and
breaks of the match's division. The server works out where the clock is when
it renders (``Clock.at``), and the page's script counts on from the same
numbers (``scoreboard.js``), so the two agree without a push every second.
"""

import dataclasses
import datetime
import hashlib
import json
import logging
import re

from django.db import transaction
from django.db.models import BooleanField, Case, Exists, F, OuterRef, Subquery, When
from django.db.models.functions import Coalesce
from django.http import Http404
from django.template import Context, Engine, TemplateDoesNotExist, TemplateSyntaxError
from django.templatetags.static import static
from django.urls import NoReverseMatch
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext as _

from touchtechnology.common.backgrounds import background_colour, background_url
from tournamentcontrol.competition.compops import queries
from tournamentcontrol.competition.compops.board_tag import RENDERED
from tournamentcontrol.competition.compops.default_settings import (
    OVERLAY_SCORED_SECONDS,
    SCOREBOARD_BACKGROUND,
)
from tournamentcontrol.competition.models import Match, MatchEvent, ScorerPress

logger = logging.getLogger(__name__)

#: The channel of a season's bus that its scoreboards listen to. A tap of a
#: scorer's button is news to a board, and noise in the ops desk's activity.
SCOPE = "scoreboard"

#: The name of a board that ``{% board %}`` rendered: its element's id.
BOARD_ID = re.compile(r'^<div id="([^"]+)"')

#: How long a finished match stays on the board before the next one takes it.
HOLD = datetime.timedelta(minutes=2)

#: A press that takes longer than this to arrive is late: the overlay does not
#: announce it, and it is not counted unasked over a score kept elsewhere.
LATE = datetime.timedelta(seconds=30)


@dataclasses.dataclass(frozen=True)
class Moment:
    """Where a clock is: the phase it is in and the seconds left of it."""

    #: ``ready`` (not started), ``before`` (to the start), ``period``,
    #: ``break`` or ``over``.
    kind: str
    #: The phase's place among the periods and breaks, from 0; ``None``
    #: before the first and after the last.
    index: int | None
    #: The period being played, or about to be, from 1.
    period: int | None
    #: Whole seconds left of the phase, rounded up as a countdown reads.
    remaining: int
    #: The seconds left exactly, for the tenths of a period's last minute.
    exact: float | None = dataclasses.field(default=None, compare=False)
    #: What the phase is called: "1st Half", "Half time", "Full time". Empty
    #: for the one period of a match that has only one.
    label: str = dataclasses.field(default="", compare=False)

    @property
    def display(self):
        # The last minute of a period is shown to a tenth of a second, cut
        # short, not rounded: the clock reads 0.0 only when the period is over.
        exact = self.remaining if self.exact is None else self.exact
        if self.kind == "period" and exact < 60:
            return f"{int(exact * 10) / 10:.1f}"
        minutes, seconds = divmod(self.remaining, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes:02d}:{seconds:02d}"


def ordinal(number):
    """``number`` as a place: 1st, 2nd, 3rd, 4th, 11th, 21st."""
    if number % 100 in (11, 12, 13):
        return f"{number}th"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


#: What a period is called when nothing says, from how many a match has:
#: two are halves, four are quarters, and any other number are periods.
PERIOD_NAMES = {2: "Half", 4: "Quarter"}

#: What the break after so many periods is called, in a match of so many.
#: The break in the middle of any even number of periods is half time.
BREAK_NAMES = {
    (4, 1): "Quarter time",
    (4, 3): "Three-quarter time",
}
HALF_TIME = "Half time"

#: What the clock says when it is not in a period or a break.
LABELS = {"ready": "Ready", "before": "Starts in", "over": "Full time"}


@dataclasses.dataclass(frozen=True)
class Clock:
    """The timing of one match: when it starts, and its periods and breaks."""

    #: When the clock runs from; ``None`` while it waits to be started.
    start: datetime.datetime | None
    periods: int
    #: Seconds in a period, and in the break between two.
    period: int
    pause: int
    #: What a period is called ("Chukka"), where it is not to be named from
    #: how many there are.
    name: str = ""
    #: Seconds in the break at half time, where it is not as long as the
    #: others: the break in the middle of an even number of periods.
    half: int | None = None

    def is_half_time(self, played):
        """Whether the break after ``played`` periods is the one at half time."""
        return self.periods % 2 == 0 and played * 2 == self.periods

    @property
    def phases(self):
        """The periods and the breaks between them, as (kind, seconds)."""
        phases = []
        for number in range(self.periods):
            pause = self.pause
            if self.half is not None and self.is_half_time(number):
                pause = self.half
            if number and pause:
                phases.append(("break", pause))
            phases.append(("period", self.period))
        return phases

    @property
    def phases_json(self):
        return json.dumps(self.phases)

    @property
    def names(self):
        """
        What each phase is called, in order: "1st Half", "Half time", "2nd
        Half". The periods are named from how many there are (halves,
        quarters, else periods) unless the match gives a name, and then its
        breaks are only breaks, but for a half time that has a length of its
        own. The one period of a match that has only one has no name: there
        is nothing to tell it from.
        """
        word = self.name or PERIOD_NAMES.get(self.periods, "Period")
        names = []
        played = 0
        for kind, _seconds in self.phases:
            if kind == "break":
                named = None
                if self.is_half_time(played) and (
                    not self.name or self.half is not None
                ):
                    named = HALF_TIME
                elif not self.name:
                    named = BREAK_NAMES.get((self.periods, played))
                names.append(named or "Break")
            else:
                played += 1
                names.append("" if self.periods == 1 else f"{ordinal(played)} {word}")
        return names

    @property
    def names_json(self):
        return json.dumps(self.names)

    @property
    def length(self):
        return datetime.timedelta(seconds=sum(seconds for _, seconds in self.phases))

    @property
    def end(self):
        return None if self.start is None else self.start + self.length

    @property
    def start_ms(self):
        return None if self.start is None else int(self.start.timestamp() * 1000)

    def at(self, now):
        if self.start is None:
            return Moment(
                "ready", None, 1, self.period, float(self.period), LABELS["ready"]
            )
        elapsed = (now - self.start).total_seconds()
        if elapsed < 0:
            # Rounded up, as a countdown reads: 0.4 seconds to go shows 00:01.
            return Moment(
                "before",
                None,
                1,
                int(-elapsed) + (elapsed % 1 > 0),
                -elapsed,
                LABELS["before"],
            )
        period = 0
        for index, (kind, seconds) in enumerate(self.phases):
            period += kind == "period"
            if elapsed < seconds:
                left = seconds - elapsed
                # The period a break leads to is the next one.
                return Moment(
                    kind,
                    index,
                    period + (kind == "break"),
                    int(left) + (left % 1 > 0),
                    left,
                    self.names[index],
                )
            elapsed -= seconds
        return Moment("over", None, None, 0, 0.0, LABELS["over"])


def timing(match):
    """
    The periods, the minutes in one, the minutes of a break, what a period is
    called and the minutes of half time (``None`` where it is as long as any
    other break) for ``match``: each its own if it has one, else its stage's,
    else its division's.
    Round matches of rugby sevens have halves of 7 minutes and the final has
    halves of 10, so the finals stage, or the final alone, says 10.
    """
    stage = match.stage
    owners = (match, stage, stage.division)

    def first(name):
        return next(
            (
                getattr(owner, name)
                for owner in owners
                if getattr(owner, name) is not None
            ),
            None,
        )

    # A name is text, and empty where a number would be missing.
    name = next(
        (owner.period_name for owner in owners if owner.period_name.strip()), ""
    )
    return (
        first("periods"),
        first("period_minutes"),
        first("break_minutes"),
        name,
        first("half_time_minutes"),
    )


def period_names(match):
    """
    What the periods of ``match`` are called on its scoreboard, by number from
    1: "1st Half", "2nd Quarter" (see ``Clock.names``). Empty for a match that
    has no clock, as ``clock_for`` gives none.
    """
    periods, period_minutes, _break, name, _half = timing(match)
    if not periods or not period_minutes:
        return {}
    clock = Clock(start=None, periods=periods, period=1, pause=0, name=name.strip())
    named = (
        label
        for (kind, _seconds), label in zip(clock.phases, clock.names)
        if kind == "period"
    )
    return dict(enumerate(named, start=1))


def live_events(match):
    """
    The live events of ``match`` for its chronology, each with
    ``period_name``: its scoreboard's name for the period, or ``None``.
    """
    names = period_names(match)
    events = list(match.live_events())
    for event in events:
        event.period_name = names.get(event.period)
    return events


def scored(match, clock):
    """
    The latest live score of ``match`` whose scorer is named, for the
    overlay to show across its bar: ``pk``, ``side``, the player's shirt
    ``number`` (``None`` when the team gave none) and ``name``, and ``time``,
    how far into the match it was scored ("13:20"; empty without a clock).
    ``seconds`` is how long the overlay shows it. ``None`` when no score of
    the match names its scorer.

    The scorer is named after the score is recorded, so this changes when a
    name is given, which is when the overlay shows it. A score is passed over
    if it, or the name last given to it, arrived ``LATE``: it is old news.
    """
    late = Case(
        When(received_at__gt=F("made_at") + LATE, then=True),
        default=False,
        output_field=BooleanField(),
    )
    presses = ScorerPress.objects.filter(
        event=OuterRef("pk"), outcome=ScorerPress.Outcome.RECORDED
    )
    named = presses.filter(kind=ScorerPress.Kind.PLAYER)
    event = (
        match.events.live()
        .filter(kind=MatchEvent.Kind.SCORE, player__isnull=False)
        .exclude(
            Exists(
                presses.filter(
                    kind=ScorerPress.Kind.SCORE, received_at__gt=F("made_at") + LATE
                )
            )
        )
        .annotate(
            named_late=Coalesce(
                Subquery(
                    named.order_by("-received_at", "-made_at").values(late=late)[:1]
                ),
                False,
            )
        )
        .filter(named_late=False)
        .select_related("player")
        .order_by("-recorded_at", "-pk")
        .first()
    )
    if event is None:
        return None
    team = getattr(match, f"{event.side}_team")
    number = (
        team.people.filter(person=event.player).values_list("number", flat=True).first()
        if team is not None
        else None
    )
    time = ""
    if clock is not None and event.period and event.remaining is not None:
        played = (event.period - 1) * clock.period + clock.period - event.remaining
        minutes, seconds = divmod(max(played, 0), 60)
        time = f"{minutes:02d}:{seconds:02d}"
    return {
        "pk": event.pk,
        "side": event.side,
        "number": number,
        "name": f"{event.player.first_name} {event.player.last_name}",
        "time": time,
        "seconds": OVERLAY_SCORED_SECONDS,
    }


def clock_for(match, ground):
    """
    The clock of ``match`` on ``ground``, or ``None`` when nothing gives it a
    period length (see ``timing``). It runs from when the scorer started it;
    else, at a venue whose clocks start on time, from the match's scheduled
    time.
    """
    periods, period_minutes, break_minutes, name, half_time_minutes = timing(match)
    if not period_minutes:
        return None
    start = match.clock_started_at
    if start is None and ground.venue.scoreboard_auto_start:
        start = match.datetime
    return Clock(
        start=start,
        periods=periods,
        period=period_minutes * 60,
        pause=break_minutes * 60,
        name=name.strip(),
        half=None if half_time_minutes is None else half_time_minutes * 60,
    )


@dataclasses.dataclass
class Round:
    """The matches of a venue that kick off together, and so start together."""

    kick_off: datetime.datetime
    #: Each match with its clock (``None`` where it has none), by ground.
    matches: list

    @property
    def key(self):
        """The round in an address: its kick-off, in seconds."""
        return int(self.kick_off.timestamp())

    @property
    def waiting(self):
        """The matches whose clocks wait to be started, each with its clock."""
        return [
            (match, clock)
            for match, clock in self.matches
            if clock is not None and clock.start is None
        ]


def start_clocks(matches, user, now=None):
    """
    Start the clocks of ``matches`` (pairs of a match and its clock, which may
    be ``None``) that have not been started, all at ``now``, and record a
    start event for each. A clock started already keeps its start and records
    nothing. Return the keys of the matches it started.
    """
    now = now or timezone.now()
    clocks = {match.pk: clock for match, clock in matches}
    with transaction.atomic():
        # Locked in the order of their keys, as every writer locks them.
        started = list(
            Match._base_manager.select_for_update()
            .filter(pk__in=clocks, clock_started_at=None)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        Match._base_manager.filter(pk__in=started).update(clock_started_at=now)
        events = []
        for pk in started:
            clock = clocks[pk]
            moment = dataclasses.replace(clock, start=now).at(now) if clock else None
            events.append(
                MatchEvent(
                    match_id=pk,
                    kind=MatchEvent.Kind.START,
                    recorded_by=user,
                    recorded_at=now,
                    **MatchEvent.clock_fields(moment),
                )
            )
        MatchEvent.objects.bulk_create(events)
    return started


def venue_rounds(venue, now):
    """
    The rounds a venue's timekeeper has in hand at ``now``: the one being
    played (the latest to have kicked off today) and the next to come. One
    hooter starts every field of a venue, so its clocks start together.
    """
    grounds = {ground.pk: ground for ground in venue.grounds.all()}
    for ground in grounds.values():
        # Each match's clock asks its ground for its venue.
        ground.venue = venue
    matches = queries.venue_matches(venue, venue.local_date(now))
    rounds = {}
    for match in matches:
        ground = grounds[match.play_at_id]
        match.ground = ground
        rounds.setdefault(match.datetime, []).append((match, clock_for(match, ground)))
    kick_offs = sorted(rounds)
    current = [kick_off for kick_off in kick_offs if kick_off <= now][-1:]
    following = [kick_off for kick_off in kick_offs if kick_off > now][:1]
    return [Round(kick_off, rounds[kick_off]) for kick_off in current + following]


def board_match(ground, now):
    """
    The match the ground's scoreboard shows at ``now``: the one being played;
    before the first, and once a match has been over for ``HOLD``, the next
    to come, with a countdown to its start. A match with no clock, or whose
    clock was never started, keeps the board until the next one's time.
    """
    day = ground.local_date(now)
    matches = list(queries.ground_runsheet(ground, day))
    started = [m for m in matches if m.datetime <= now]
    upcoming = [m for m in matches if m.datetime > now]
    current = started[-1] if started else None
    following = upcoming[0] if upcoming else None
    if current is None or following is None:
        return current or following
    clock = clock_for(current, ground)
    if clock is not None and clock.end is not None and now >= clock.end + HOLD:
        return following
    return current


def team_code(match, side):
    """
    A few letters for a team, for where its logo would go: the team's own
    abbreviation, else its club's, else the start of its name. A side with
    no team yet is "TBA".

    The code is a label only. Anything keyed on the club (a flag, say) reads
    ``team.club.abbreviation`` itself, not this.
    """
    team = getattr(match, f"{side}_team")
    if team is not None and team.abbreviation:
        return team.abbreviation
    club = team.club if team is not None else None
    if club is not None and club.abbreviation:
        return club.abbreviation
    name = str(getattr(match, f"get_{side}_team_plain")())
    return "".join(character for character in name if character.isalnum())[:3].upper()


def score(match, side):
    """
    The score to show for one side: the progress score once one is kept,
    else the result if the match has one, else nothing scored.
    """
    progress = getattr(match, f"{side}_team_progress_score")
    if progress is not None:
        return progress
    return getattr(match, f"{side}_team_score") or 0


# --- templates written in the admin ---------------------------------------

#: The engine that renders a scoreboard template written in the admin. Such a
#: template is text that someone typed, so it is given very little: Django's
#: own tags and filters and ``{% board %}``, no other tag library, and no
#: loader, so it can neither include nor extend a template of the project.
ENGINE = Engine(
    dirs=[],
    app_dirs=False,
    loaders=[],
    libraries={},
    builtins=["tournamentcontrol.competition.compops.board_tag"],
    autoescape=True,
)

#: The scopes a template may be written at, nearest to the match first.
SCOPES = ("stage", "division", "season", "competition")


def background():
    """
    The background to put behind the boards, as ``{"url": ..., "colour": ...}``,
    or ``None`` when ``COMPOPS_SCOREBOARD_BACKGROUND`` is not set. A project
    whose URLconf cannot serve the background, or a theme that cannot be
    drawn, is logged and leaves the boards without one: a screen at a ground
    must show the score whatever is wrong with its decoration.
    """
    # The setting is a lazy proxy, never ``None`` itself: test its truth.
    if not SCOREBOARD_BACKGROUND:
        return None
    theme = str(SCOREBOARD_BACKGROUND)
    try:
        return {"url": background_url(theme), "colour": background_colour(theme)}
    except NoReverseMatch:
        logger.warning(
            "COMPOPS_SCOREBOARD_BACKGROUND is set, but the project's URLconf has "
            "no 'background' route (include touchtechnology.common.urls)."
        )
    except Http404 as exc:
        logger.warning(
            "COMPOPS_SCOREBOARD_BACKGROUND names a background theme that cannot "
            "be drawn: %s",
            exc,
        )
    return None


def template_for(season, match=None, variant="display"):
    """
    The template written in the admin that applies, as ``(key, source)``:
    for the big screen (``display``) a scope's scoreboard template, for the
    live stream's frame (``overlay``) its overlay template. The match's stage
    has it, else its division, else the season, else the competition.
    ``(None, None)`` when none of them has one, and the project's own
    template draws the board.

    The key names the scope and carries a digest of the source, so a page
    can tell that another template has taken over, or that its own was
    edited, and load itself again.
    """
    field = "overlay_template" if variant == "overlay" else "scoreboard_template"
    owners = []
    if match is not None:
        owners += [("stage", match.stage), ("division", match.stage.division)]
    owners += [("season", season), ("competition", season.competition)]
    for scope, owner in owners:
        source = getattr(owner, field)
        if source.strip():
            digest = hashlib.sha256(source.encode()).hexdigest()[:12]
            return f"{scope}:{owner.pk}:{digest}", source
    return None, None


def plain_context(context):
    """
    What a template written in the admin is given: names, numbers and times
    as plain values, and never a model instance. A template can follow an
    object to anything it holds (a season holds its YouTube secrets), and
    whoever may edit a stage would then read it off a scoreboard.
    """
    season, ground, match = context["season"], context["ground"], context["match"]
    clock, moment = context["clock"], context["moment"]
    plain = {
        "variant": context["variant"],
        "template_key": context["template_key"],
        "competition": {
            "title": season.competition.title,
            "slug": season.competition.slug,
        },
        "season": {"title": season.title, "slug": season.slug},
        "venue": {"title": ground.venue.title},
        "ground": {"title": ground.title, "slug": ground.slug},
        "match": None,
        "home": context["home"],
        "away": context["away"],
        "clock": None,
        "moment": None,
        "dots": context["dots"],
        "scored": context["scored"],
        "board_url": context["board_url"],
        "events_url": context["events_url"],
        "background": context["background"],
    }
    if match is not None:
        kick_off = timezone.localtime(match.datetime, context["tzinfo"])
        plain["match"] = {
            "pk": match.pk,
            "time": kick_off.strftime("%H:%M"),
            "label": match.label or "",
            "round": match.round,
            "division": match.stage.division.title,
            "stage": match.stage.title,
        }
    if clock is not None:
        plain["clock"] = {
            "periods": clock.periods,
            "period_minutes": clock.period // 60,
            "break_minutes": clock.pause // 60,
            "half_time_minutes": (clock.pause if clock.half is None else clock.half)
            // 60,
        }
        plain["moment"] = {
            "kind": moment.kind,
            "label": moment.label,
            "display": moment.display,
            "period": moment.period,
        }
        # What scoreboard.js counts the clock from; the element that carries
        # them also holds #sb-time and, if wanted, #sb-label.
        plain["clock_attrs"] = format_html(
            'id="sb-clock" data-match="{}" data-now="{}" data-start="{}" '
            'data-periods="{}" data-period="{}" data-pause="{}" data-names="{}" '
            'data-phases="{}"',
            match.pk,
            context["now_ms"],
            "" if clock.start_ms is None else clock.start_ms,
            clock.periods,
            clock.period,
            clock.pause,
            clock.names_json,
            clock.phases_json,
        )
    else:
        plain["clock_attrs"] = ""
    # What every scoreboard page needs, whatever it looks like.
    plain["attrs"] = format_html(
        'data-signals__ifmissing="{{board: \'{}\'}}" data-indicator="connected" '
        "data-init=\"@get('{}', {{retryMaxCount: 1000}})\"",
        context["variant"],
        context["events_url"],
    )
    plain["scripts"] = format_html(
        '<script type="module" src="{}"></script><script src="{}"></script>',
        static("tournamentcontrol/competition/compops/datastar-1.0.4.js"),
        static("tournamentcontrol/competition/compops/scoreboard.js"),
    )
    plain["styles"] = format_html(
        '<link rel="stylesheet" href="{}">',
        static("tournamentcontrol/competition/compops/scoreboard.css"),
    )
    return plain


def render_custom(source, context, board_only=False):
    """
    Render a template written in the admin with ``context`` (see
    ``plain_context``): the whole page, or only what its ``{% board %}`` tag
    drew (each of them, for a template with several), which is what a live
    update sends.
    """
    boards = []
    page = ENGINE.from_string(source).render(Context({**context, RENDERED: boards}))
    if board_only:
        return "".join(boards)
    return page


#: A context for trying a template out before it is saved.
SAMPLE = {
    "variant": "display",
    "template_key": "sample",
    "competition": {"title": "Competition", "slug": "competition"},
    "season": {"title": "Season", "slug": "season"},
    "venue": {"title": "Venue"},
    "ground": {"title": "Ground", "slug": "ground"},
    "match": {
        "pk": 1,
        "time": "19:00",
        "label": "",
        "round": 1,
        "division": "Division",
        "stage": "Stage",
    },
    "home": {"name": "Home", "code": "HOM", "score": 0},
    "away": {"name": "Away", "code": "AWA", "score": 0},
    "clock": {"periods": 2, "period_minutes": 20, "break_minutes": 5},
    "moment": {"kind": "period", "label": "1st Half", "display": "20:00", "period": 1},
    "dots": [{"kind": "period", "state": "on"}],
    "scored": {
        "pk": 1,
        "side": "home",
        "number": 7,
        "name": "Sam Smith",
        "time": "13:20",
        "seconds": 8,
    },
    "clock_attrs": "",
    "attrs": "",
    "scripts": "",
    "styles": "",
    "board_url": "",
    "events_url": "",
    "background": None,
}


def check_template(source, variant="display"):
    """
    Why ``source`` cannot be a scoreboard template (or, for ``overlay``, an
    overlay template), or ``None`` when it can: it must compile and render
    with what a board is given, and it must mark the part the live updates
    replace with ``{% board %}``, giving each of several a name of its own.
    """
    if not source.strip():
        return None
    boards = []
    try:
        ENGINE.from_string(source).render(
            Context({**SAMPLE, "variant": variant, RENDERED: boards})
        )
    except TemplateDoesNotExist as exc:
        return _(
            "A scoreboard template cannot include or extend another "
            "template (%(name)s)."
        ) % {"name": exc}
    except TemplateSyntaxError as exc:
        return _("This is not a template: %(error)s") % {"error": exc}
    if not boards:
        return _(
            "Put {% board %} and {% endboard %} around the part that changes "
            "while a match is played: the live updates replace what is "
            "between them."
        )
    names = [BOARD_ID.match(board).group(1) for board in boards]
    twice = sorted({name for name in names if names.count(name) > 1})
    if twice:
        return _(
            "Give each {%% board %%} a name of its own: the live updates find "
            "them by it (%(names)s)."
        ) % {"names": ", ".join(twice)}
    return None
