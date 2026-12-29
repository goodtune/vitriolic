"""
What to say, and what to log, when YouTube cannot be reached because of a
season's authorisation.

Google's client raises ``RefreshError`` when the authorisation has expired or
been revoked, and when it was never given, either from ``Season.youtube`` or
from the first request. Only an administrator can put that right. The admin
has messages of its own, for a reader who is already there; these are for
everybody else.
"""

from contextlib import contextmanager

from django.utils.translation import gettext_lazy as _
from google.auth.exceptions import RefreshError

from touchtechnology.common.utils import get_schema_name

# Neither message has a link: whoever runs a commentary booth, say, may have no
# access to the admin.
AUTHORISATION_EXPIRED_MESSAGE = _(
    "The YouTube authorisation for this season has expired or been revoked. "
    "An administrator must authorise it again from the YouTube button on the "
    "admin's seasons list."
)
NOT_AUTHORISED_MESSAGE = _(
    "YouTube access has not been authorised for this season. An administrator "
    "must authorise it from the YouTube button on the admin's seasons list."
)

# Added when the action that failed was to end a broadcast.
USE_STUDIO_MESSAGE = _(
    "To end the broadcast now, someone with access to the YouTube channel can "
    "use YouTube Studio."
)

# A fault that passes, where authorising again would change nothing.
TRY_AGAIN_MESSAGE = _("YouTube could not be reached. Try again.")


def must_be_authorised(exc):
    """
    Whether ``exc`` means that an administrator must authorise the season. A
    ``RefreshError`` that Google marks ``retryable`` is a temporary fault of
    its own; old releases of ``google-auth`` do not mark any.
    """
    return isinstance(exc, RefreshError) and not getattr(exc, "retryable", False)


def authorisation_message(season):
    """The message for a ``season`` that must be authorised."""
    if season.youtube_ready:
        return AUTHORISATION_EXPIRED_MESSAGE
    return NOT_AUTHORISED_MESSAGE


def authorisation_code(season):
    """The same for a program to read; see ``authorisation_message``."""
    if season.youtube_ready:
        return "youtube_authorisation_expired"
    return "youtube_not_authorised"


def describe_season(season):
    """
    ``season`` as a log line names it. Two tenants can each have a season with
    the same primary key, so the line also has the schema when there is one.
    """
    schema_name = get_schema_name()
    schema = f", schema {schema_name}" if schema_name else ""
    return f"{season.competition.title} {season.title} (season {season.pk}{schema})"


def warn_unauthorised(logger, action, season):
    """Log that ``action`` failed until ``season`` is authorised."""
    logger.warning(
        "%s failed for %s: %s",
        action,
        describe_season(season),
        authorisation_message(season),
    )


def warn_refresh_error(logger, action, season, exc):
    """Log the ``RefreshError`` that made ``action`` fail for ``season``."""
    if must_be_authorised(exc):
        warn_unauthorised(logger, action, season)
    else:
        logger.warning(
            "%s failed for %s: YouTube could not be reached: %s",
            action,
            describe_season(season),
            exc,
        )


@contextmanager
def refresh_error_logged(logger, action, season):
    """
    Log a ``RefreshError`` raised in the block as a warning that names
    ``season``, and raise it again. It is a warning because the caller still
    fails, and an error report of that failure is enough.
    """
    try:
        yield
    except RefreshError as exc:
        warn_refresh_error(logger, action, season, exc)
        raise
