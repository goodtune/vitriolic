"""
The presses a scorer's page sends in a batch, each counted once by its id.

The page keeps every press until the server confirms the id the browser gave
it, so a press can arrive late, or twice. A batch is a JSON object::

    {
        "device": "<a random id the browser keeps>",
        "last_event": 41,       # the last event the page knew of, or null
        "confirmed": false,     # true once the scorer has said "add mine"
        "presses": [            # oldest first; "at" is milliseconds since 1970
            {"id": "<uuid>", "kind": "score", "at": ..., "side": "home"},
            {"id": "<uuid>", "kind": "undo", "at": ..., "press": "<uuid>"},
            {"id": "<uuid>", "kind": "undo", "at": ..., "event": 40},
            {"id": "<uuid>", "kind": "undo", "at": ..., "side": "away"},
            {"id": "<uuid>", "kind": "start", "at": ...},
            {"id": "<uuid>", "kind": "player", "at": ..., "press": "<uuid>",
             "player": "<a person's key, or null for nobody>"}
        ]
    }

"undo" and "player" name their score by the press that made it or by its
event. An "undo" that names neither is for a score kept before the event log.
"""

import dataclasses
import datetime
import json
import re
import uuid

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from tournamentcontrol.competition.compops import queries, scoreboard
from tournamentcontrol.competition.models import MatchEvent, ScorerPress

Kind = ScorerPress.Kind
Outcome = ScorerPress.Outcome
Refusal = ScorerPress.Refusal

DEVICE = re.compile(r"[A-Za-z0-9_-]{1,64}")


class Refused(Exception):
    """A press that cannot be recorded, with the ``Refusal`` that says why."""

    def __init__(self, refusal):
        super().__init__(refusal)
        self.refusal = refusal


@dataclasses.dataclass(frozen=True)
class Press:
    """One press, as the page sent it."""

    id: uuid.UUID
    kind: str
    at: datetime.datetime
    side: str = ""
    #: The score it is about: the press that made it, or its event.
    press: uuid.UUID | None = None
    event: int | None = None
    player: str | None = None


@dataclasses.dataclass(frozen=True)
class Batch:
    device: str
    last_event: int | None
    confirmed: bool
    #: Each press's id as it was sent, with the press, or ``None`` for one
    #: that could not be read.
    presses: list


def _is_integer(value):
    # JSON's true and false are Python's, which are integers too.
    return isinstance(value, int) and not isinstance(value, bool)


def _uuid(value):
    if not isinstance(value, str):
        raise ValueError("Not an id.")
    return uuid.UUID(value)


def _read_press(data):
    """The ``Press`` that ``data`` describes; ``ValueError`` if it is not one."""
    kind = Kind(data.get("kind"))
    at = data.get("at")
    if not _is_integer(at):
        raise ValueError("Not a time.")
    side = data.get("side") or ""
    if side not in ("", *MatchEvent.Side.values):
        raise ValueError("Not a side.")
    if kind == Kind.SCORE and not side:
        raise ValueError("A score is one side's.")
    event = data.get("event")
    if event is not None and not _is_integer(event):
        raise ValueError("Not an event.")
    press = data.get("press")
    player = data.get("player")
    if player is not None and not isinstance(player, str):
        raise ValueError("Not a person.")
    if kind == Kind.PLAYER and "player" not in data:
        raise ValueError("No person, nor nobody.")
    return Press(
        id=_uuid(data.get("id")),
        kind=kind,
        at=datetime.datetime.fromtimestamp(at / 1000, tz=datetime.UTC),
        side=side,
        press=None if press is None else _uuid(press),
        event=event,
        player=player or None,
    )


def read(body):
    """
    Read a request's ``body`` as a ``Batch``. ``ValidationError`` when it is
    not one. A press that cannot be read does not spoil the others: it is
    kept as ``None``, to be refused by its id.
    """
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        # Not JSON, or nested more deeply than it can be read.
        data = None
    if not isinstance(data, dict):
        raise ValidationError(_("This is not a batch of presses."))
    device = data.get("device")
    last_event = data.get("last_event")
    sent = data.get("presses")
    if (
        not isinstance(device, str)
        or not DEVICE.fullmatch(device)
        or not (last_event is None or _is_integer(last_event))
        or not isinstance(sent, list)
        or not all(isinstance(item, dict) for item in sent)
    ):
        raise ValidationError(_("This is not a batch of presses."))
    presses = []
    for item in sent:
        try:
            press = _read_press(item)
        except (ValueError, OverflowError, OSError):
            press = None
        presses.append((item.get("id"), press))
    return Batch(
        device=device,
        last_event=last_event,
        confirmed=data.get("confirmed") is True,
        presses=presses,
    )


def current_score(match):
    """
    The score as the boards show it, and the key of the match's last event,
    which the page sends back as ``last_event``.
    """
    match.refresh_from_db(
        fields=[
            "home_team_progress_score",
            "away_team_progress_score",
            "home_team_score",
            "away_team_score",
        ]
    )
    last = match.events.order_by("-pk").values_list("pk", flat=True).first()
    return {
        "home": scoreboard.score(match, "home"),
        "away": scoreboard.score(match, "away"),
        "event": last,
    }


def known(match):
    """
    What a scorer's page is told of ``match``, so that its script can tell a
    press of its own that the score already counts from one still to be
    counted, and who is named for a score: the last ``event``; each side's
    live ``scores``, oldest first, as ``[event, press or None, player or None,
    the player's name or None]``; and the ids of the ``presses`` answered.
    """
    answered = list(
        ScorerPress.objects.filter(match=match).values_list("pk", "kind", "event")
    )
    made_by = {event: str(pk) for pk, kind, event in answered if kind == Kind.SCORE}
    scores = {side: [] for side in MatchEvent.Side.values}
    live = match.events.live().filter(kind=MatchEvent.Kind.SCORE)
    for pk, side, player, first_name, last_name in live.order_by(
        "recorded_at", "pk"
    ).values_list("pk", "side", "player", "player__first_name", "player__last_name"):
        named = (str(player), f"{first_name} {last_name}") if player else (None, None)
        scores[side].append([pk, made_by.get(pk), *named])
    return {
        "event": match.events.order_by("-pk").values_list("pk", flat=True).first(),
        "scores": scores,
        "presses": [str(pk) for pk, _kind, _event in answered],
    }


def _counted_at(press, match, ground, now):
    """
    The time ``press`` counts from: when it was made, but not before the
    match's day, nor after ``now``. A match may have been put off to a later
    day since, so how late a press is is not measured from this.
    """
    made = press.at
    if match.date is not None:
        place = ground or match.stage.division.season
        midnight = datetime.datetime.combine(match.date, datetime.time())
        made = max(made, timezone.make_aware(midnight, place.get_tzinfo()))
    return min(made, now)


def _changed_elsewhere(match, batch):
    """
    Whether the score has been changed since the last event the page knew of,
    other than by the same device.
    """
    own = ScorerPress.objects.filter(match=match, device=batch.device).exclude(
        kind=Kind.PLAYER
    )
    return (
        match.events.filter(
            pk__gt=batch.last_event or 0,
            kind__in=(
                MatchEvent.Kind.SCORE,
                MatchEvent.Kind.CORRECTION,
                MatchEvent.Kind.DISMISSAL,
            ),
        )
        .exclude(pk__in=own.filter(event__isnull=False).values("event"))
        .exists()
    )


def _target(match, press):
    """
    The score event ``press`` is about, or ``None`` when the press it names
    made none, because it was refused. ``Refused`` if there is no such score.
    """
    pk = press.event
    if press.press is not None:
        maker = ScorerPress.objects.filter(
            pk=press.press, match=match, kind=Kind.SCORE
        ).first()
        if maker is None:
            raise Refused(Refusal.UNKNOWN_SCORE)
        if maker.event_id is None:
            return None
        pk = maker.event_id
    event = match.events.filter(pk=pk, kind=MatchEvent.Kind.SCORE).first()
    if event is None or press.side not in ("", event.side):
        raise Refused(Refusal.UNKNOWN_SCORE)
    return event


def _undo_unlogged(match, side):
    """
    Take one off a score of ``side`` that was kept before the event log, and
    so has no event to name. One with an event has to be named: the page may
    not know of it.
    """
    if not side:
        raise Refused(Refusal.UNNAMED_SCORE)
    field = f"{side}_team_progress_score"
    match.refresh_from_db(fields=[field])
    kept = getattr(match, field) or 0
    if kept <= match.events.totals()[side]:
        if match.latest_score(side) is not None:
            raise Refused(Refusal.UNNAMED_SCORE)
        return Outcome.UNCHANGED, None
    match._add_progress(side, -1)
    return Outcome.RECORDED, None


def _apply(match, ground, user, press, made):
    """Do what ``press`` asks; return its outcome and its event, if any."""
    clock = scoreboard.clock_for(match, ground) if ground is not None else None
    if press.kind == Kind.START:
        if not scoreboard.start_clocks([(match, clock)], user, made):
            return Outcome.UNCHANGED, None
        # The presses after it in the batch run from this start.
        match.clock_started_at = made
        started = match.events.filter(kind=MatchEvent.Kind.START)
        return Outcome.RECORDED, started.order_by("-pk").first()

    how = {
        "recorded_by": user,
        "recorded_at": made,
        "moment": clock.at(made) if clock is not None else None,
    }
    if press.kind == Kind.SCORE:
        event = match.record_event(MatchEvent.Kind.SCORE, press.side, **how)
        return Outcome.RECORDED, event

    if press.kind == Kind.UNDO:
        if press.press is None and press.event is None:
            return _undo_unlogged(match, press.side)
        event = _target(match, press)
        if event is None or event.is_reversed:
            return Outcome.UNCHANGED, None
        return Outcome.RECORDED, match.reverse_event(event, **how)

    if press.press is None and press.event is None:
        raise Refused(Refusal.UNNAMED_SCORE)
    event = _target(match, press)
    if event is None:
        raise Refused(Refusal.UNKNOWN_SCORE)
    if match.latest_score(event.side) != event:
        raise Refused(Refusal.NOT_LATEST)
    try:
        match.name_player(event, press.player)
    except ValidationError:
        raise Refused(Refusal.NOT_A_PLAYER)
    return Outcome.RECORDED, event


def _record_one(match, ground, user, batch, press, now):
    """Act on one press not seen before and keep its answer."""
    counted = _counted_at(press, match, ground, now)
    row = ScorerPress(
        id=press.id,
        match=match,
        user=user,
        device=batch.device,
        kind=press.kind,
        made_at=min(press.at, now),
        received_at=now,
    )
    try:
        with transaction.atomic():
            try:
                row.outcome, row.event = _apply(match, ground, user, press, counted)
            except Refused as exc:
                row.outcome, row.refusal = Outcome.REFUSED, exc.refusal
            row.save(force_insert=True)
    except IntegrityError:
        # The match's lock keeps two copies of a batch apart, but not the same
        # id sent for another match at the same moment.
        if not ScorerPress.objects.filter(pk=press.id).exists():
            raise
        match.refresh_from_db(fields=["clock_started_at"])
        row.outcome, row.refusal = Outcome.REFUSED, Refusal.ID_USED
    return row


def record(match, ground, user, batch):
    """
    Record ``batch`` for ``match``, played on ``ground`` (or ``None``), in one
    transaction under the match's lock. Return what to answer, and whether
    anything changed that the boards should be told of.

    The answer has the ids ``recorded``, which the page can forget (one that
    asked for what was so already is among them), those ``refused`` with why,
    and the ``score``. ``changed`` is true when the presses are late and the
    score was changed elsewhere meanwhile: then none that is new is recorded,
    and the page may ask its scorer and send them again, ``confirmed``.
    """
    with transaction.atomic():
        match._lock()
        now = timezone.now()
        # As they are under the lock: another press may have come first.
        match.refresh_from_db(fields=["clock_started_at", "date", "datetime"])
        ids = [press.id for _sent, press in batch.presses if press is not None]
        seen = ScorerPress.objects.in_bulk(ids)
        made = [
            press.at
            for _sent, press in batch.presses
            if press is not None and press.id not in seen
        ]
        changed = (
            not batch.confirmed
            and bool(made)
            and now - min(made) > queries.LATE
            and _changed_elsewhere(match, batch)
        )
        recorded, refused, announce = {}, {}, False
        for sent, press in batch.presses:
            if press is None:
                key = sent if isinstance(sent, str) else None
                refused[key] = Refusal.INVALID
                continue
            row = seen.get(press.id)
            if row is None:
                if changed:
                    continue
                row = _record_one(match, ground, user, batch, press, now)
                seen[press.id] = row
                announce = announce or row.outcome == Outcome.RECORDED
            if row.match_id != match.pk or row.user_id != user.pk:
                refused[sent] = Refusal.ID_USED
            elif row.outcome == Outcome.REFUSED:
                refused[sent] = Refusal(row.refusal)
            else:
                recorded[sent] = True
        answer = {
            "recorded": list(recorded),
            "refused": [
                {"id": sent, "code": refusal.value, "reason": str(refusal.label)}
                for sent, refusal in refused.items()
            ],
            "changed": changed,
            "score": current_score(match),
        }
    return answer, announce
