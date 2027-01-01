from touchtechnology.common.default_settings import lazy_setting

__all__ = (
    "ACTIVITY_LENGTH",
    "EVENTS_BACKEND",
    "EVENTS_KEEPALIVE",
    "EVENTS_OPTIONS",
    "OVERLAY_SCORED_SECONDS",
    "SCOREBOARD_BACKGROUND",
    "SCOREBOARD_SYNC",
    "SCORER_PAPER_MINUTES",
)


def S(n, d):
    return lazy_setting("COMPOPS_" + n, d)


EVENTS_BACKEND = S(
    "EVENTS_BACKEND",
    "tournamentcontrol.competition.compops.events.memory.MemoryBackend",
)
EVENTS_OPTIONS = S("EVENTS_OPTIONS", {})
EVENTS_KEEPALIVE = S("EVENTS_KEEPALIVE", 20)
ACTIVITY_LENGTH = S("ACTIVITY_LENGTH", 50)
SCOREBOARD_SYNC = S("SCOREBOARD_SYNC", 10)
OVERLAY_SCORED_SECONDS = S("OVERLAY_SCORED_SECONDS", 8)
# How long a scorer's page is without a connection before it suggests keeping
# the paper scorecard as well, or None for never.
SCORER_PAPER_MINUTES = S("SCORER_PAPER_MINUTES", 5)
# A background theme id (see touchtechnology.common.backgrounds) to put behind
# every board, or None for none.
SCOREBOARD_BACKGROUND = S("SCOREBOARD_BACKGROUND", None)
