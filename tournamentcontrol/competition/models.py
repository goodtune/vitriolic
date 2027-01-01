import collections
import html
import logging
import random
import uuid
import warnings
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from cloudinary.models import CloudinaryField
from dateutil.rrule import MINUTELY, WEEKLY, rrule, rruleset
from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.postgres import fields as PG
from django.core import validators
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import (
    CheckConstraint,
    Count,
    DateField,
    DateTimeField,
    Exists,
    F,
    Max,
    OneToOneField,
    OuterRef,
    Q,
    Sum,
    TimeField,
    UniqueConstraint,
)
from django.db.models.deletion import CASCADE, PROTECT, SET_NULL
from django.db.models.functions import Coalesce, Greatest
from django.http import HttpResponse
from django.template import Template
from django.template.loader import get_template
from django.utils import timezone
from django.utils.formats import date_format, time_format
from django.utils.functional import cached_property, lazy
from django.utils.safestring import mark_safe
from django.utils.text import format_lazy, slugify
from django.utils.translation import gettext, gettext_lazy as _, pgettext
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.http import MediaUpload
from timezone_field.fields import TimeZoneField

from touchtechnology.admin.mixins import AdminUrlMixin as BaseAdminUrlMixin
from touchtechnology.common.db.models import (
    BooleanField,
    DateTimeField as SelectDateTimeField,
    ForeignKey,
    HTMLField,
    LocationField,
    ManyToManyField,
)
from touchtechnology.common.models import SitemapNodeBase
from tournamentcontrol.competition._mediaupload import MediaMemoryUpload
from tournamentcontrol.competition.constants import (
    SEASON_MODE_CHOICES,
    WIN_LOSE,
    ClubStatus,
    LiveStreamPrivacy,
)
from tournamentcontrol.competition.draw.schemas import (
    DivisionStructure,
    PoolFixture,
    StageFixture,
)
from tournamentcontrol.competition.exceptions import (
    InvalidLiveStreamTransition,
    LiveStreamIdentifierMissing,
    LiveStreamTransitionWarning,
)
from tournamentcontrol.competition.managers import (
    LadderEntryManager,
    MatchManager,
)
from tournamentcontrol.competition.mixins import ModelDiffMixin
from tournamentcontrol.competition.query import (
    CompetitionQuerySet,
    DivisionQuerySet,
    MatchEventQuerySet,
    PersonQuerySet,
    SeasonQuerySet,
    StageQuerySet,
    StatisticQuerySet,
    TeamAssociationQuerySet,
    UndecidedTeamQuerySet,
)
from tournamentcontrol.competition.signals import match_forfeit
from tournamentcontrol.competition.upstream import (
    UpstreamURLError,
    get_backend_for_identifier,
    get_backend_for_url,
)
from tournamentcontrol.competition.upstream.backends.mysideline import (
    MySidelineBackend,
)
from tournamentcontrol.competition.upstream.backends.revolutionise import (
    RevolutioniseBackend,
)
from tournamentcontrol.competition.utils import (
    FauxQueryset,
    combine_and_localize,
    create_thumbnail_response,
    fit_youtube_thumbnail,
    stage_group_position,
    stage_group_position_re,
    team_and_division,
)
from tournamentcontrol.competition.validators import validate_hashtag

logger = logging.getLogger(__name__)
lazy_get_template = lazy(get_template, Template)

match_title_tpl = lazy_get_template("tournamentcontrol/competition/_match_title.txt")

stage_group_position_tpl = lazy_get_template(
    "tournamentcontrol/competition/_stage_group_position.txt"
)

win_lose_team_tpl = lazy_get_template(
    "tournamentcontrol/competition/_win_lose_team.txt"
)


def thumbnail_media_upload(*images):
    """
    A ``MediaMemoryUpload`` of the first of ``images`` that YouTube will take,
    fitted to its limits (see ``fit_youtube_thumbnail``); ``None`` when there
    is none. An image that is not set, or cannot be made to fit, is passed
    over for the next.
    """
    for image in images:
        if not image:
            continue
        fitted = fit_youtube_thumbnail(image)
        if fitted is not None:
            return MediaMemoryUpload(fitted, resumable=True)
    return None


def generate_random_color():
    """
    Generate a random hex color code.

    Returns a string in the format #RRGGBB with bright, vibrant colors
    suitable for visual differentiation.
    """
    # Generate bright colors by ensuring each component is at least 128 (50% brightness)
    r = random.randint(128, 255)
    g = random.randint(128, 255)
    b = random.randint(128, 255)
    return f"#{r:02x}{g:02x}{b:02x}"


class AdminUrlMixin(BaseAdminUrlMixin):
    def _get_url_args(self):
        return (self.pk,)


class LadderPointsField(models.TextField):
    def formfield(self, form_class=None, **kwargs):
        from tournamentcontrol.competition.forms import (
            LadderPointsField as LadderPointsFormField,
        )

        if form_class is None:
            form_class = LadderPointsFormField
        return super().formfield(form_class=form_class, **kwargs)


class TwitterField(models.CharField):
    def formfield(self, form_class=None, **kwargs):
        if form_class is None:
            form_class = forms.RegexField
            kwargs.setdefault("regex", r"^@[\w_]+$")
        return super().formfield(form_class=form_class, **kwargs)


class OrderedSitemapNode(SitemapNodeBase):
    copy = HTMLField(blank=True)
    order = models.PositiveIntegerField(default=1)

    #: The foreign key whose rows are kept in ``order`` together (a division's
    #: stages, a stage's pools), or ``None`` where every row of the model is
    #: in the one list.
    ordered_within = None

    def __repr__(self):
        return f"<{self.__class__.__name__}: {self.title}>"

    def __str__(self):
        return self.title

    class Meta:
        abstract = True
        ordering = ("order",)

    @property
    def siblings(self):
        """
        The rows this one is listed with, itself included, in the order they
        are listed: by ``order``, and by key where two share a value.
        """
        queryset = self.__class__._default_manager.order_by("order", "pk")
        if self.ordered_within is not None:
            field = self._meta.get_field(self.ordered_within)
            queryset = queryset.filter(**{field.attname: getattr(self, field.attname)})
        return queryset

    def _move(self, step):
        """
        Swap places with the sibling ``step`` rows along, whatever the two
        ``order`` values are: they need not be dense, since a deleted pool or
        division leaves a gap. Rows that share a value are first numbered 1, 2, 3, ... so that
        the swap changes something. The first row has nothing above it and the
        last nothing below; a move past either end changes nothing.
        """
        siblings = list(self.siblings)
        index = siblings.index(self)
        if not 0 <= index + step < len(siblings):
            return False
        siblings[index] = self
        target = siblings[index + step]
        with transaction.atomic():
            if len({node.order for node in siblings}) < len(siblings):
                # Two passes keep every value distinct along the way, where
                # the model has a constraint saying so.
                offset = siblings[-1].order
                for n, node in enumerate(siblings, 1):
                    node.order = offset + n
                    node.save(update_fields=["order"])
                for n, node in enumerate(siblings, 1):
                    node.order = n
                    node.save(update_fields=["order"])
            # Swap through a value no row has, for the same reason.
            mine, theirs = self.order, target.order
            self.order = 0
            self.save(update_fields=["order"])
            target.order = mine
            target.save(update_fields=["order"])
            self.order = theirs
            self.save(update_fields=["order"])
        return True

    def close_gap(self):
        """
        Move every sibling below this row up one, once this row has left the
        list (deleted, or moved to another), so the list stays numbered
        1, 2, 3, ...

        One ``UPDATE ... order - 1`` would collide with itself where the model
        has a ``(parent, order)`` constraint, since PostgreSQL checks it row
        by row. Two passes keep every value distinct along the way: the rows
        below are lifted past the largest value in the list, then dropped
        back one short of where they were.
        """
        if self.ordered_within is not None and (
            getattr(self, self._meta.get_field(self.ordered_within).attname) is None
        ):
            # A team not yet placed in a division is in no list.
            return
        below = self.siblings.filter(order__gt=self.order)
        offset = below.aggregate(offset=Max("order"))["offset"]
        if offset is None:
            return
        with transaction.atomic():
            below.update(order=F("order") + offset)
            self.siblings.filter(order__gt=offset).update(order=F("order") - offset - 1)

    close_gap.alters_data = True

    def move_to(self, parent):
        """
        Move this row to the end of ``parent``'s list (a team to another
        division), then close the gap it leaves in the list it came from.

        The row takes its new place before the old list closes up, so no two
        rows share a value at any point, where the model has a
        ``(parent, order)`` constraint.
        """
        field = self._meta.get_field(self.ordered_within)
        manager = self.__class__._default_manager
        siblings = manager.filter(**{field.attname: parent.pk})
        order = (siblings.aggregate(order=Max("order"))["order"] or 0) + 1
        with transaction.atomic():
            manager.filter(pk=self.pk).update(
                **{field.attname: parent.pk, "order": order}
            )
            self.close_gap()
        setattr(self, field.name, parent)
        self.order = order

    move_to.alters_data = True

    def move_up(self):
        """Swap places with the row above; ``True`` if there was one."""
        return self._move(-1)

    move_up.alters_data = True

    def move_down(self):
        """Swap places with the row below; ``True`` if there was one."""
        return self._move(1)

    move_down.alters_data = True


class Competition(AdminUrlMixin, OrderedSitemapNode):
    enabled = BooleanField(default=True)
    clubs = ManyToManyField("Club", blank=True, related_name="competitions")

    scoreboard_template = models.TextField(
        blank=True,
        verbose_name=_("Scoreboard template"),
        help_text=_(
            "A whole page to draw the scoreboards of this competition with, in place of "
            "the usual one. Leave it empty to use the site's."
        ),
    )

    overlay_template = models.TextField(
        blank=True,
        default="",
        db_default="",
        verbose_name=_("Overlay template"),
        help_text=_(
            "A whole 1920x1080 frame to lay over the live streams of this competition, in "
            "place of the usual one. Leave it empty to use the site's."
        ),
    )

    # Synchronisation from an upstream competition management provider
    # (MySideline, revolutioniseSPORT, ...). The organisation's page on the
    # provider identifies the provider and lives on the Competition; each
    # Season names the page listing its own draws (see ``Season.upstream_url``).
    # See ``tournamentcontrol.competition.upstream``.
    upstream_url = models.URLField(
        max_length=1024,
        blank=True,
        null=True,
        verbose_name=_("Upstream URL"),
        help_text=format_lazy(
            _(
                "The organisation's page on the competition management provider "
                "that publishes its draws, for example {mysideline} (MySideline) "
                "or {revolutionise} (revolutioniseSPORT). Seasons that name an "
                "upstream URL are then synchronised from the provider, which is "
                "authoritative for their divisions, teams, fixtures and results."
            ),
            mysideline=MySidelineBackend.competition_url_example,
            revolutionise=RevolutioniseBackend.competition_url_example,
        ),
    )

    objects = CompetitionQuerySet.as_manager()

    def _get_admin_namespace(self):
        return "admin:fixja:competition"

    @property
    def upstream_backend(self):
        """
        The upstream backend :attr:`upstream_url` belongs to, or ``None``
        when the competition is not linked to a provider.
        """
        if not self.upstream_url:
            return None
        try:
            return get_backend_for_url(self.upstream_url)
        except UpstreamURLError:
            return None

    class Meta(OrderedSitemapNode.Meta):
        pass


class Club(AdminUrlMixin, SitemapNodeBase):
    email = models.EmailField(max_length=255, blank=True)
    website = models.URLField(max_length=255, blank=True)
    twitter = TwitterField(
        max_length=50,
        blank=True,
        help_text=_('Official Twitter name for use in social "mentions"'),
    )
    facebook = models.URLField(max_length=255, blank=True)
    youtube = models.URLField(max_length=255, blank=True)
    primary = ForeignKey(
        "Person",
        blank=True,
        null=True,
        related_name="+",
        verbose_name=_("Primary contact"),
        label_from_instance="get_full_name",
        help_text=_("Appears on the front-end with other club information."),
        on_delete=PROTECT,
    )
    primary_position = models.CharField(
        max_length=200,
        blank=True,
        verbose_name=_("Position"),
        help_text=_("Position of the primary contact"),
    )
    abbreviation = models.CharField(
        max_length=3,
        blank=True,
        help_text=_("Optional 3-letter abbreviation to be used on scoreboards."),
    )
    status = models.CharField(
        max_length=20,
        choices=ClubStatus.choices,
        default=ClubStatus.ACTIVE,
        db_index=True,
        help_text=_("Current status of the club."),
    )

    class Meta:
        ordering = ("title",)

    def clean(self):
        super().clean()
        # The public site finds a club by its slug alone, so a club cannot
        # take the slug of another. A club that already shares one is left to
        # be saved as it stands.
        other = Club.objects.exclude(pk=self.pk).filter(slug=self.slug).first()
        if other is None or Club.objects.filter(pk=self.pk, slug=self.slug).exists():
            return
        raise ValidationError(
            {
                "title": ValidationError(
                    _(
                        'The club "%(club)s" already has the address "%(slug)s". '
                        "Give this club another name, or an address (slug) of "
                        "its own."
                    ),
                    params={"club": other.title, "slug": self.slug},
                )
            }
        )

    @cached_property
    def _list_related(self):
        """
        Supercedes _list_annotate due to GROUP BY exceptions. Take full control
        of the query. See the history for the earlier implementation.
        """
        query = """
            SELECT
                "competition_person"."uuid",
                "competition_person"."first_name",
                "competition_person"."last_name",
                "competition_person"."club_id",
                "competition_person"."user_id",
                SUM("competition_simplescorematchstatistic"."played") AS "stats_played",
                MIN("competition_match"."date") AS "debut",
                SUM("competition_simplescorematchstatistic"."points") AS "stats_points",
                COUNT("competition_teamassociation"."id") AS "teams_count",
                "%(user)s"."id"
            FROM
                "competition_person"
            LEFT OUTER JOIN
                "competition_simplescorematchstatistic" ON
                ("competition_person"."uuid" = "competition_simplescorematchstatistic"."player_id")
            LEFT OUTER JOIN
                "competition_match" ON
                ("competition_simplescorematchstatistic"."match_id" = "competition_match"."id")
            LEFT OUTER JOIN
                "competition_teamassociation" ON (
                    "competition_person"."uuid" = "competition_teamassociation"."person_id"
                    AND (
                        "competition_match"."home_team_id" = "competition_teamassociation"."team_id"
                        OR "competition_match"."away_team_id" = "competition_teamassociation"."team_id"
                    )
                )
            LEFT OUTER JOIN
                "%(user)s" ON ("competition_person"."user_id" = "%(user)s"."id")
            WHERE
                "competition_person"."club_id" = %%(club)s
            GROUP BY
                "competition_person"."uuid",
                "competition_person"."first_name",
                "competition_person"."last_name",
                "competition_person"."club_id",
                "competition_person"."user_id",
                "%(user)s"."id"
            ORDER BY
                "competition_person"."last_name" ASC,
                "competition_person"."first_name" ASC
        """ % {"user": get_user_model()._meta.db_table}  # noqa: E501
        params = {
            "club": self.pk,
        }
        members = FauxQueryset(Person)
        for member in Person.objects.raw(query, params):
            members.append(member)
        res = {
            "members": members,
        }
        return res

    @cached_property
    def _list_select_related(self):
        res = {
            "teams": [
                "division__season__competition",
            ],
        }
        return res

    @cached_property
    def _list_only(self):
        res = {
            "teams": [
                "club",
                "title",
                "division__title",
                "division__short_title",
                "division__season__title",
                "division__season__short_title",
                "division__season__start_date",
                "division__season__competition__title",
                "division__season__competition__short_title",
                "division__season__competition__order",
            ],
        }
        return res

    def _get_admin_namespace(self):
        return "admin:fixja:club"

    def __str__(self):
        return self.title

    @property
    def matches(self):
        home = Match.objects.filter(home_team__club=self).select_related(
            "home_team", "away_team"
        )
        away = Match.objects.filter(away_team__club=self).select_related(
            "home_team", "away_team"
        )
        return home | away


class Person(AdminUrlMixin, models.Model):
    """
    This is not tied to the `django.contrib.auth.models.User` model because
    I don't want to clutter the user-space with hundreds of accounts that may
    never be used for authentication.

    We should however make it easy to clone a `Person` into a `User` at some
    point - not just now though.
    """

    uuid = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    club = ForeignKey(
        "competition.Club",
        related_name="members",
        label_from_instance="title",
        on_delete=PROTECT,
    )

    first_name = models.CharField(max_length=50)
    last_name = models.CharField(max_length=50)

    email = models.EmailField(blank=True)

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, blank=True, null=True, on_delete=SET_NULL
    )

    objects = PersonQuerySet.as_manager()

    def _get_admin_namespace(self):
        return "admin:fixja:club:person"

    def _get_url_args(self):
        return (self.club_id, self.pk)

    @cached_property
    def _list_select_related(self):
        res = {
            "statistics": [
                "match__stage__division__season__competition",
                "match__home_team",
                "match__away_team",
            ],
        }
        return res

    class Meta:
        ordering = ("last_name", "first_name")
        verbose_name_plural = "people"

    def __str__(self):
        return self.get_full_name

    @property
    def get_full_name(self):
        return f"{self.last_name}, {self.first_name}"

    @cached_property
    def teams(self):
        return Team.objects.filter(
            pk__in=self.teamassociation_set.values_list("team_id", flat=True)
        )

    @cached_property
    def can_delete(self):
        return Person.objects.deletable().filter(pk=self.pk).exists()

    @cached_property
    def stats(self):
        return self.statistics.aggregate(
            played=Sum("played"),
            points=Sum("points"),
        )


class Season(AdminUrlMixin, OrderedSitemapNode):
    ordered_within = "competition"

    scoreboard_template = models.TextField(
        blank=True,
        verbose_name=_("Scoreboard template"),
        help_text=_(
            "A whole page to draw the scoreboards of this season with, in place of "
            "the usual one. Leave it empty to use the competition's."
        ),
    )

    overlay_template = models.TextField(
        blank=True,
        default="",
        db_default="",
        verbose_name=_("Overlay template"),
        help_text=_(
            "A whole 1920x1080 frame to lay over the live streams of this season, in "
            "place of the usual one. Leave it empty to use the competition's."
        ),
    )

    competition = ForeignKey(Competition, related_name="seasons", on_delete=PROTECT)
    hashtag = models.CharField(
        max_length=30,
        blank=True,
        null=True,
        validators=[validate_hashtag],
        verbose_name="Hash Tag",
        help_text=mark_safe(
            _("Your official <em>hash tag</em> for social media promotions.")
        ),
    )
    enabled = BooleanField(default=True)
    start_date = DateField(blank=True, null=True)
    mode = models.IntegerField(
        choices=SEASON_MODE_CHOICES,
        default=WEEKLY,
        help_text=_(
            "Used by the draw wizard to help "
            "you set your match dates & times "
            "automatically."
        ),
    )
    statistics = BooleanField(
        default=True,
        help_text=_(
            "Set to No if you do not wish to "
            "keep scoring or most valuable "
            "player statistics."
        ),
    )
    mvp_results_public = DateTimeField(
        blank=True,
        null=True,
        verbose_name=_("MVP public at"),
        help_text=_(
            "The time when the results "
            "of the MVP voting will be "
            "made public on the "
            "website. Leave blank to "
            "show at all times."
        ),
    )

    live_stream = BooleanField(default=False)
    live_stream_privacy = models.CharField(
        max_length=20,
        choices=LiveStreamPrivacy.choices,
        default=LiveStreamPrivacy.PRIVATE,
    )

    live_stream_project_id = models.CharField(max_length=100, blank=True, null=True)
    live_stream_client_id = models.CharField(max_length=200, blank=True, null=True)
    live_stream_client_secret = models.CharField(max_length=100, blank=True, null=True)
    live_stream_token = models.CharField(max_length=1000, null=True)
    live_stream_refresh_token = models.CharField(max_length=200, null=True)
    live_stream_token_uri = models.URLField(null=True)
    live_stream_scopes = PG.ArrayField(models.CharField(max_length=200), null=True)
    live_stream_thumbnail_image = models.BinaryField(
        blank=True,
        null=True,
        editable=True,
        help_text="Image to be used as thumbnail image on the YouTube platform",
    )

    complete = BooleanField(
        default=False,
        help_text=_(
            "Set to indicate this season is in "
            "the past. Optimises progression "
            "calculations."
        ),
    )
    disable_calendar = BooleanField(
        default=False,
        help_text=_(
            "Set to prevent the iCalendar feature "
            "for this season. Will hide icon in "
            "front-end and disable functionality. "
            "Batch process may disable after last "
            "match of tournament has taken place."
        ),
    )
    enable_experimental_views = BooleanField(
        default=False,
        verbose_name=_("Enable experimental views"),
        help_text=_(
            "Set to expose experimental spectator views "
            "(fixtures navigator, team timeline) for this "
            "season. When unset those views return Not Found, "
            "so existing seasons are unaffected."
        ),
    )
    timezone = TimeZoneField(max_length=50, blank=True, null=True, use_pytz=False)

    # Upstream synchronisation. The organisation's page lives on the
    # Competition; a season names the page on the same provider that lists
    # the draws it mirrors. See ``tournamentcontrol.competition.upstream``.
    upstream_url = models.URLField(
        max_length=1024,
        blank=True,
        null=True,
        verbose_name=_("Upstream URL"),
        help_text=format_lazy(
            _(
                "The page on the provider that lists this season's draws: the "
                "association page filtered to a year on MySideline (for example "
                "{mysideline}) or a competition's draws page on revolutioniseSPORT "
                "({revolutionise}). Required for synchronisation when the "
                "competition has an upstream URL."
            ),
            mysideline=MySidelineBackend.season_url_example,
            revolutionise=RevolutioniseBackend.season_url_example,
        ),
    )

    forfeit_notifications = ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name=None,
        help_text=_(
            "When a team advises they are forfeiting, notify the "
            "opposition team plus these people."
        ),
    )

    objects = SeasonQuerySet.as_manager()

    class Meta(OrderedSitemapNode.Meta):
        constraints = [
            UniqueConstraint(
                fields=["title", "competition"],
                name="competition_season_unique_title_competition",
            ),
            UniqueConstraint(
                fields=["slug", "competition"],
                name="competition_season_unique_slug_competition",
            ),
        ]
        permissions = [
            ("stream_season", "Can start and stop live streams for the season"),
            ("commentate_season", "Can watch the commentary booths of the season"),
            ("score_season", "Can keep the scoreboards of the season"),
        ]

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season"

    def _get_url_args(self):
        return (self.competition_id, self.pk)

    @cached_property
    def _list_related(self):
        return {
            # live-stream thumbnail blobs are only needed by the thumbnail
            # views, never drag them out of the database for list views.
            "live_stream_events": self.live_stream_events.select_related(
                "stream_key"
            ).defer("live_stream_thumbnail_image"),
        }

    def __repr__(self):
        return f"<Season: {self.competition} - {self}>"

    @property
    def upstream_backend(self):
        """
        The upstream backend this season is synchronised through, or
        ``None`` when the competition is not linked to a provider.
        """
        return self.competition.upstream_backend

    @property
    def upstream_enabled(self):
        return bool(self.competition.upstream_url and self.upstream_url)

    def flow(self, **kwargs):
        "Generate an authorization Flow"
        return Flow.from_client_config(
            {
                "web": {
                    "client_id": self.live_stream_client_id,
                    "project_id": self.live_stream_project_id,
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",  # noqa: E501
                    "client_secret": self.live_stream_client_secret,
                    "redirect_uris": [],
                }
            },
            scopes=[
                "https://www.googleapis.com/auth/youtube",
                "https://www.googleapis.com/auth/youtube.force-ssl",
                "https://www.googleapis.com/auth/youtube.readonly",
                "https://www.googleapis.com/auth/youtube.upload",
                "https://www.googleapis.com/auth/youtubepartner",
            ],
            **kwargs,
        )

    @property
    def youtube_ready(self):
        """
        Whether YouTube can be reached for the season: the client details are
        saved and someone has completed the authorisation, which grants the
        refresh token. Without the token every request raises ``RefreshError``.
        """
        return bool(
            self.live_stream_client_id
            and self.live_stream_client_secret
            and self.live_stream_refresh_token
        )

    @property
    def youtube(self):
        credentials = Credentials(
            client_id=self.live_stream_client_id,
            client_secret=self.live_stream_client_secret,
            token=self.live_stream_token,
            refresh_token=self.live_stream_refresh_token,
            token_uri=self.live_stream_token_uri,
            scopes=self.live_stream_scopes,
        )

        # Enable automatic refresh for expired tokens
        if credentials.expired and credentials.refresh_token:
            try:
                credentials.refresh(Request())
                # Update stored tokens after successful refresh with transaction safety
                with transaction.atomic():
                    self.live_stream_token = credentials.token
                    self.save(update_fields=["live_stream_token"])
                logger.info(
                    "Successfully refreshed YouTube OAuth token for season %s", self.pk
                )
            except RefreshError as e:
                # Log error and re-raise for proper error handling
                logger.error(
                    "Failed to refresh YouTube credentials for season %s: %s",
                    self.pk,
                    e,
                )
                raise
            except Exception as e:
                # Log unexpected errors and re-raise
                logger.error(
                    "Unexpected error refreshing YouTube credentials for season %s: %s",
                    self.pk,
                    e,
                )
                raise

        return build("youtube", "v3", credentials=credentials)

    @property
    def datetimes(self):
        if not hasattr(self, "_dates"):
            queryset = self.matches.exclude(
                Q(date__isnull=True)
                | Q(time__isnull=True)
                | Q(play_at__timezone__isnull=True)
            )
            values_list = queryset.values_list(
                "date", "time", "play_at__timezone"
            ).distinct()
            self._dates = sorted([combine_and_localize(*v) for v in values_list])
        return self._dates

    @property
    def dates(self):
        return [dt.date() for dt in self.datetimes]

    def get_tzinfo(self):
        """The season's time zone, else the current time zone."""
        return self.timezone or timezone.get_current_timezone()

    def local_date(self, now=None):
        """The date at ``now`` (default: the present) in the season's time zone."""
        return timezone.localtime(now or timezone.now(), self.get_tzinfo()).date()

    @property
    def matches(self):
        return Match.objects.filter(stage__division__season=self).select_related(
            "home_team", "away_team"
        )

    @property
    def clubs(self):
        ids = (
            Team.objects.filter(division__season=self)
            .values_list("club", flat=True)
            .distinct()
        )
        return self.competition.clubs.filter(pk__in=ids)

    def get_places(self):
        venues = self.venues.values_list("pk", flat=True)
        grounds = Ground.objects.filter(venue__in=venues)
        pks = (
            set(venues)
            .difference(grounds.values_list("venue", flat=True))
            .union(grounds.values_list("pk", flat=True))
        )
        return Place.objects.filter(pk__in=pks).select_related("venue", "ground__venue")

    def get_timeslots(self, date=None):
        # work out the timeslot rules to exclude
        exc = Q()
        if date is not None:
            # exclude rules that expired on a day earlier than the
            # specified date
            exc |= Q(end_date__isnull=False, end_date__lt=date)
            # exclude rules that start after the date specified
            exc |= Q(start_date__isnull=False, start_date__gt=date)
        # build our ruleset and consume it as a list
        rset = rruleset()
        for timeslot in self.timeslots.exclude(exc):
            rset.rrule(timeslot.rrule())
        return [dt.time() for dt in rset]

    def get_thumbnail_media_upload(self) -> MediaUpload | None:
        """
        Get a MediaMemoryUpload instance for this season's thumbnail.

        Returns:
            MediaMemoryUpload or None if no thumbnail is set
        """
        return thumbnail_media_upload(self.live_stream_thumbnail_image)

    def live_stream_thumbnail_response(self, width=None, height=None) -> HttpResponse:
        """
        Get HttpResponse for this season's thumbnail image.

        Args:
            width (int, optional): Maximum width for resizing
            height (int, optional): Maximum height for resizing

        Returns:
            HttpResponse: Image response with appropriate headers

        Raises:
            Http404: If no thumbnail is available or processing fails
        """
        return create_thumbnail_response(
            self.live_stream_thumbnail_image, width, height
        )


class Place(AdminUrlMixin, OrderedSitemapNode):
    abbreviation = models.CharField(max_length=20, blank=True, null=True)
    latlng = LocationField(max_length=100)
    timezone = TimeZoneField(max_length=50, blank=True, null=True, use_pytz=False)

    class Meta(OrderedSitemapNode.Meta):
        pass

    @property
    def location(self):
        if not hasattr(self, "_latlng_pieces"):
            try:
                self._latlng_pieces = [Decimal(p) for p in self.latlng.split(",")]
            except InvalidOperation:
                self._latlng_pieces = None
        return self._latlng_pieces

    @property
    def latitude(self):
        return self.location and self.location[0]

    @property
    def longitude(self):
        return self.location and self.location[1]

    @property
    def zoom(self):
        return self.location and self.location[2]

    def get_tzinfo(self):
        """The place's time zone, else the current time zone."""
        return self.timezone or timezone.get_current_timezone()

    def local_date(self, now=None):
        """The date at ``now`` (default: the present) in the place's time zone."""
        return timezone.localtime(now or timezone.now(), self.get_tzinfo()).date()


class Venue(Place):
    """
    A venue where a season will be played. May have a number of grounds; see
    below. A match will be scheduled to take place on either at a venue or
    on a particular ground.
    """

    ordered_within = "season"

    season = ForeignKey(Season, related_name="venues", on_delete=PROTECT)
    scoreboard_auto_start = BooleanField(
        default=True,
        verbose_name=_("Start scoreboard clocks on time"),
        help_text=_(
            "The clock of each scoreboard at this venue starts at the "
            "match's scheduled time. Turn it off to have the scorer start "
            "each clock by hand."
        ),
    )

    def get_tzinfo(self):
        """The venue's time zone, else the season's, else the current one."""
        return self.timezone or self.season.get_tzinfo()

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:venue"

    def _get_url_args(self):
        return (self.season.competition_id, self.season_id, self.pk)


class Ground(Place):
    """
    A ground (in some sports it may be a court or field) is an individual
    playing surface at a given venue.
    """

    ordered_within = "venue"

    venue = ForeignKey(Venue, related_name="grounds", on_delete=PROTECT)
    live_stream = BooleanField(default=False)
    external_identifier = models.CharField(
        max_length=50, blank=True, null=True, unique=True, db_index=True
    )
    stream_key = models.CharField(
        max_length=50, blank=True, null=True, unique=True, db_index=True
    )

    def get_tzinfo(self):
        """The ground's time zone, else the venue's, season's or current one."""
        return self.timezone or self.venue.get_tzinfo()

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:venue:ground"

    def _get_url_args(self):
        return (
            self.venue.season.competition_id,
            self.venue.season_id,
            self.venue_id,
            self.pk,
        )


class UpstreamIdentifierMixin(models.Model):
    """
    Link a record to the entity it mirrors on an upstream competition
    management provider.

    ``upstream_id`` is set by the synchronisation, never by hand; a record
    which has one is managed by the provider and is updated on every sync.
    The value is the provider's own identifier qualified by the provider's
    key -- ``mysideline:69295321``, ``revolutionise:2433163`` -- so that it
    is unique across providers and says where the record comes from without
    a foreign key to anything. See :mod:`tournamentcontrol.competition.upstream`.

    A provider may use one identifier in more than one season, so it is unique
    only within the record's parent: each model says so with a constraint, and
    the synchronisation looks a record up within the season it reconciles.
    """

    upstream_id = models.CharField(
        max_length=255, blank=True, null=True, editable=False, db_index=True
    )

    class Meta:
        abstract = True

    @property
    def upstream_backend(self):
        """The upstream backend :attr:`upstream_id` belongs to, or ``None``."""
        if not self.upstream_id:
            return None
        return get_backend_for_identifier(self.upstream_id)


class UpstreamMixin(UpstreamIdentifierMixin):
    """
    Link a named record (a division or a team) to the upstream entity it
    mirrors, keeping the upstream name beside our own.

    The name is the exception to "upstream is authoritative". Upstream
    naming is frequently unwieldy -- "Born 2014 & 2013 u14 Boys" for what we
    would rather publish as "14 Boys" -- so the local ``title`` may be
    changed and the synchronisation will then leave it alone. To tell our
    variation from theirs, two copies of the remote name are kept beside our
    own:

    ``upstream_title``
        what the provider calls the record right now, refreshed on every
        sync whether or not we use it;

    ``upstream_title_synced``
        what the provider called it when our ``title`` was last reconciled
        with it: when the record was linked, when a remote rename was last
        applied, or when an administrator last saved the record.

    ``title != upstream_title_synced`` is therefore our variation and
    ``upstream_title != upstream_title_synced`` is theirs, so an upstream
    rename of a record we have renamed ourselves can be reported instead of
    being silently discarded or silently applied.

    Classes using this mixin must provide a ``title``; in practice they are
    all :class:`~touchtechnology.common.models.SitemapNodeBase` subclasses.
    """

    upstream_title = models.CharField(
        max_length=255, blank=True, null=True, editable=False
    )

    upstream_title_synced = models.CharField(
        max_length=255, blank=True, null=True, editable=False
    )

    class Meta:
        abstract = True

    @property
    def upstream_reconciled(self):
        """The record has been reconciled with the provider at least once."""
        return bool(self.upstream_id) and self.upstream_title_synced is not None

    @property
    def upstream_title_overridden(self):
        """Our ``title`` differs from the remote name it was reconciled with."""
        return self.upstream_reconciled and self.title != self.upstream_title_synced

    @property
    def upstream_title_changed(self):
        """The provider has renamed the record since we last reconciled it."""
        return (
            self.upstream_reconciled
            and self.upstream_title != self.upstream_title_synced
        )


def upstream_renamed(queryset):
    """
    Filter ``queryset`` to the records the provider has renamed since they
    were last reconciled -- the local name of each is one an administrator
    chose and the synchronisation will keep, so the change needs a human
    decision.
    """
    return queryset.filter(
        upstream_id__isnull=False,
        upstream_title__isnull=False,
        upstream_title_synced__isnull=False,
    ).exclude(upstream_title=F("upstream_title_synced"))


class Division(
    AdminUrlMixin,
    ModelDiffMixin,
    UpstreamMixin,
    OrderedSitemapNode,
):
    """
    A model that represents a division within a competition.
    """

    ordered_within = "season"

    season = ForeignKey(Season, related_name="divisions", on_delete=PROTECT)

    points_formula = LadderPointsField(
        blank=True, null=True, verbose_name=_("Points system")
    )
    bonus_points_formula = models.TextField(blank=True, null=True)

    forfeit_for_score = models.SmallIntegerField(null=True)
    forfeit_against_score = models.SmallIntegerField(null=True)
    include_forfeits_in_played = BooleanField(default=True)

    scoreboard_template = models.TextField(
        blank=True,
        verbose_name=_("Scoreboard template"),
        help_text=_(
            "A whole page to draw the scoreboards of this division with, in place of "
            "the usual one. Leave it empty to use the season's."
        ),
    )

    overlay_template = models.TextField(
        blank=True,
        default="",
        db_default="",
        verbose_name=_("Overlay template"),
        help_text=_(
            "A whole 1920x1080 frame to lay over the live streams of this division, in "
            "place of the usual one. Leave it empty to use the season's."
        ),
    )

    # The timing of a match of the division, for its scoreboard clock. With
    # no period length the scoreboard shows the score and no clock.
    periods = models.PositiveSmallIntegerField(
        default=2,
        blank=True,
        validators=[validators.MinValueValidator(1)],
        verbose_name=_("Periods"),
        help_text=_("How many periods a match is played in: 2 for halves."),
    )
    period_minutes = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        validators=[validators.MinValueValidator(1)],
        verbose_name=_("Period length"),
        help_text=_(
            "Minutes in each period. Leave it empty for a scoreboard with no clock."
        ),
    )
    break_minutes = models.PositiveSmallIntegerField(
        default=0,
        blank=True,
        verbose_name=_("Break length"),
        help_text=_("Minutes between one period and the next."),
    )
    half_time_minutes = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        verbose_name=_("Half time length"),
        help_text=_(
            "Minutes of the break in the middle of a match with an even number "
            "of periods. Leave it empty where it is as long as the other breaks."
        ),
    )
    period_name = models.CharField(
        max_length=30,
        blank=True,
        verbose_name=_("Period name"),
        help_text=_(
            "What a period is called on the scoreboard, such as Chukka. Leave "
            "it empty to name it from the number of periods: Half for 2, "
            "Quarter for 4, otherwise Period."
        ),
    )

    games_per_day = models.SmallIntegerField(
        null=True,
        help_text=_(
            "In Tournament mode, specify how many matches "
            "per day should be scheduled by the automatic "
            "draw generator."
        ),
    )

    draft = BooleanField(
        default=False,
        help_text=_(
            "Marking a division as draft will "
            "prevent matches from being visible "
            "in the front-end."
        ),
    )

    color = models.CharField(
        max_length=7,
        default=generate_random_color,
        verbose_name=_("Color"),
        help_text=_(
            "Color for division in the visual scheduler. "
            "Affects the left border of match cards and division headers."
        ),
        validators=[
            validators.RegexValidator(
                regex=r"^#[0-9a-fA-F]{6}$",
                message=_("Enter a valid hex color code (e.g., #ff5733)"),
            )
        ],
    )

    objects = DivisionQuerySet.as_manager()

    class Meta(OrderedSitemapNode.Meta):
        constraints = [
            UniqueConstraint(
                fields=["title", "season"],
                name="competition_division_unique_title_season",
            ),
            UniqueConstraint(
                fields=["slug", "season"],
                name="competition_division_unique_slug_season",
            ),
            UniqueConstraint(
                fields=["season", "upstream_id"],
                name="competition_division_unique_season_upstream_id",
            ),
            CheckConstraint(
                condition=Q(color__regex=r"^#[0-9a-fA-F]{6}$"),
                name="division_color_valid_hex",
            ),
        ]

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:division"

    def _get_url_args(self):
        return (self.season.competition_id, self.season_id, self.pk)

    def get_color(self):
        """
        Get the division color.

        Since color is now a required field, this simply returns the stored color.
        """
        return self.color

    @property
    def matches(self):
        return Match.objects.filter(stage__division=self).select_related(
            "home_team", "away_team"
        )

    def ladders(self):
        """
        Build the ladder structure used by ``division.html``.

        The prefetch configuration lives on ``StageQuerySet.with_ladder_data``
        so it can be reused by anything else that needs the same shape;
        this method just walks the prefetched data and assembles the
        nested ``{stage: {pool: [summary...]}}`` dict the template
        expects.
        """
        stages = (
            self.stages.exclude(keep_ladder=False).with_ladder_data().order_by("order")
        )
        res = collections.OrderedDict()
        for stage in stages:
            if stage.pool_count:
                pools = collections.OrderedDict()
                for pool in stage.pools.all():
                    pools[pool] = list(pool.ladder_summary.all())
                res[stage] = pools
            else:
                res[stage] = list(stage.ladder_summary.all())
        return res

    def matches_by_date(self):
        """
        Build the match-by-date structure used by ``division.html``.

        Fetches every match for the division in a single query (with the
        same ``select_related`` set as ``Stage.matches_by_date``), and
        groups the results by stage and date in Python. This keeps the
        query count bounded regardless of the number of stages or
        matches in the division.
        """
        tzinfo = timezone.get_current_timezone()
        matches = (
            Match.objects.filter(stage__division=self)
            .select_related(
                "play_at",
                "stage__division",
                "stage_group",
                "home_team__club",
                "home_team__division",
                "away_team__club",
                "away_team__division",
                # named in place of a team until it is decided
                "home_team_undecided",
                "away_team_undecided",
                "home_team_eval_related",
                "away_team_eval_related",
            )
            # live-stream thumbnail blobs are only needed by the thumbnail
            # endpoints and YouTube sync — never in a match listing
            .defer(
                "live_stream_thumbnail_image",
                "home_team_eval_related__live_stream_thumbnail_image",
                "away_team_eval_related__live_stream_thumbnail_image",
            )
            .annotate(
                statistics_count=Count("statistics"),
                videos_count=Count("videos"),
                referee_count=Count("referees"),
            )
            .order_by("stage__order", "datetime", "date", "time", "round")
        )
        res = collections.OrderedDict()
        stages = {}
        matches = list(matches)
        Match.prime_round_datetimes(matches)
        for match in matches:
            # One ``Stage`` for every match of a stage, so naming undecided
            # teams looks each stage's neighbours up once.
            match.stage = stages.setdefault(match.stage_id, match.stage)
            res.setdefault(match.stage, collections.OrderedDict()).setdefault(
                match.get_date(tzinfo), []
            ).append(match)
        return res

    def to_division_structure(self):
        """
        Export this Division to a DivisionStructure.

        Returns:
            DivisionStructure representation of this division

        Raises:
            ValueError: If division contains unsupported features (UndecidedTeam entries)
        """

        # Check for UndecidedTeam entries
        for stage in self.stages.all():
            if stage.undecided_teams.exists():
                raise ValueError(
                    f"Stage '{stage.title}' contains UndecidedTeam entries. "
                    "Cannot export divisions with undecided teams."
                )
            for pool in stage.pools.all():
                if pool.undecided_teams.exists():
                    raise ValueError(
                        f"Pool '{pool.title}' in stage '{stage.title}' contains UndecidedTeam entries. "
                        "Cannot export divisions with undecided teams."
                    )

        # Get all teams
        teams = list(self.teams.values_list("title", flat=True))

        # Collect all unique draw formats and build dictionary
        draw_formats = {}
        draw_format_refs = {}  # Maps draw_format_string -> ref_name

        # Process stages and collect draw formats
        stages = []
        for stage in self.stages.order_by("order"):
            stage_fixture = self._process_stage_for_export(
                stage, teams, draw_formats, draw_format_refs
            )
            stages.append(stage_fixture)

        return DivisionStructure(
            title=self.title, teams=teams, draw_formats=draw_formats, stages=stages
        )

    def _process_stage_for_export(self, stage, teams, draw_formats, draw_format_refs):
        """Process a stage and return a StageFixture."""

        pools = stage.pools.order_by("order")

        if pools.exists():
            # Stage has pools
            pool_fixtures = []
            for pool in pools:
                pool_fixture = self._process_pool_for_export(
                    pool, teams, draw_formats, draw_format_refs
                )
                pool_fixtures.append(pool_fixture)

            return StageFixture(
                title=stage.title,
                draw_format_ref=None,  # Pool stages don't have stage-level draw_format
                pools=pool_fixtures,
            )
        else:
            # Stage without pools - knockout stage
            matches = stage.matches.order_by("round", "pk")
            draw_format_string = self._generate_draw_format_for_export(matches, teams)
            draw_format_ref = self._get_or_create_draw_format_ref_for_export(
                draw_format_string,
                f"{stage.title} Format",
                draw_formats,
                draw_format_refs,
            )

            return StageFixture(
                title=stage.title, draw_format_ref=draw_format_ref, pools=None
            )

    def _process_pool_for_export(self, pool, teams, draw_formats, draw_format_refs):
        """Process a pool and return a PoolFixture."""

        # Get teams in this pool
        pool_teams = []
        pool_matches = pool.matches.all()

        # Extract unique teams from matches
        team_ids = set()
        for match in pool_matches:
            if match.home_team:
                team_ids.add(match.home_team.pk)
            if match.away_team:
                team_ids.add(match.away_team.pk)

        # Get team titles and convert to indices
        pool_team_objects = list(Team.objects.filter(pk__in=team_ids).order_by("title"))
        for team in pool_team_objects:
            try:
                pool_teams.append(teams.index(team.title))
            except ValueError:
                raise ValueError(
                    f"Team '{team.title}' not found in division teams list"
                )

        # Generate draw format
        matches = pool.matches.order_by("round", "pk")
        draw_format_string = self._generate_draw_format_for_export(
            matches, teams, pool_team_objects
        )
        draw_format_ref = self._get_or_create_draw_format_ref_for_export(
            draw_format_string, f"{pool.title} Format", draw_formats, draw_format_refs
        )

        return PoolFixture(
            title=pool.title, draw_format_ref=draw_format_ref, teams=pool_teams
        )

    def _generate_draw_format_for_export(self, matches, all_teams, pool_teams=None):
        """Generate a draw_format string from matches."""
        if not matches.exists():
            return ""

        # Sort by database ID for deterministic ordering (reflects creation order)
        match_list = list(matches.order_by("id"))

        # Create mapping from database ID to sequential match ID
        db_id_to_match_id = {match.id: idx + 1 for idx, match in enumerate(match_list)}

        # Group matches by round
        rounds = collections.OrderedDict()
        for match in match_list:
            round_num = match.round or 1
            if round_num not in rounds:
                rounds[round_num] = []
            rounds[round_num].append(match)

        draw_lines = []

        for round_num in sorted(rounds.keys()):
            if len(rounds) > 1:  # Only add ROUND headers if multiple rounds
                draw_lines.append("ROUND")

            for match in rounds[round_num]:
                match_id = db_id_to_match_id[match.id]
                line_parts = [str(match_id) + ":"]

                # Get home team
                home_team = self._get_team_identifier_for_export(
                    match, "home", all_teams, pool_teams, db_id_to_match_id
                )

                # Get away team
                away_team = self._get_team_identifier_for_export(
                    match, "away", all_teams, pool_teams, db_id_to_match_id
                )

                line_parts.append(f"{home_team} vs {away_team}")

                # Add label if present
                if match.label:
                    line_parts.append(match.label)

                draw_lines.append(" ".join(line_parts))

        return "\n".join(draw_lines)

    def _get_team_identifier_for_export(
        self, match, side, all_teams, pool_teams=None, db_id_to_match_id=None
    ):
        """Get the team identifier for a match side (home/away)."""
        team = getattr(match, f"{side}_team")
        team_undecided = getattr(match, f"{side}_team_undecided")
        team_eval = getattr(match, f"{side}_team_eval")
        team_eval_related = getattr(match, f"{side}_team_eval_related")

        if team_undecided:
            # UndecidedTeam - use formula
            return team_undecided.formula

        elif team_eval:
            # Handle W/L references that need match IDs
            if team_eval in ["W", "L"] and team_eval_related and db_id_to_match_id:
                # Look up the match ID using the database ID mapping
                related_match_id = db_id_to_match_id.get(team_eval_related.id)
                if related_match_id:
                    return f"{team_eval}{related_match_id}"
            # Direct eval string (W1, L1, G1P1, etc.) - already complete
            return team_eval

        elif match.is_bye:
            # Bye match - whichever side is unset should be 0
            return "0"

        elif team:
            # Regular team
            if pool_teams:
                # For pool matches, use 1-based index within the pool
                try:
                    return str(pool_teams.index(team) + 1)
                except ValueError:
                    # Fallback to global team index
                    return str(all_teams.index(team.title) + 1)
            else:
                # For knockout matches, use global team index
                return str(all_teams.index(team.title) + 1)

        else:
            # Unknown - shouldn't happen but handle gracefully
            return "?"

    def _get_or_create_draw_format_ref_for_export(
        self, draw_format_string, format_name, draw_formats, draw_format_refs
    ):
        """Get or create a reference for a draw format string."""
        if not draw_format_string:
            return None

        # Check if we already have this format
        if draw_format_string in draw_format_refs:
            return draw_format_refs[draw_format_string]

        # Use the format name as the key (make it unique if needed)
        ref_name = format_name
        counter = 1
        while ref_name in draw_formats:
            counter += 1
            ref_name = f"{format_name} {counter}"

        draw_format_refs[draw_format_string] = ref_name
        draw_formats[ref_name] = draw_format_string

        return ref_name


class Stage(AdminUrlMixin, OrderedSitemapNode):
    ordered_within = "division"

    division = ForeignKey(
        Division, related_name="stages", label_from_instance="title", on_delete=PROTECT
    )
    follows = ForeignKey(
        "self",
        blank=True,
        null=True,
        on_delete=SET_NULL,
        related_name="preceeds",
        label_from_instance="title",
        help_text=mark_safe(
            _(
                "When progressing teams into this stage, which earlier stage "
                "should be used for determining positions.<br>"
                "Default is the immediately preceeding stage."
            )
        ),
    )

    keep_ladder = BooleanField(
        default=True,
        verbose_name="Keep a ladder",
        help_text=mark_safe(
            _(
                "Set this to <b>No</b> if this stage does not need to keep a "
                "competition ladder.<br>Usually set to No for a Final "
                "Series or a Knockout stage."
            )
        ),
    )

    scale_group_points = BooleanField(
        default=False,
        help_text=mark_safe(
            _(
                "In stages with multiple pools, adjust points in "
                "the smaller groups to compensate for the reduced "
                "opportunity to score points.<br>You "
                "<strong>should</strong> also set 0 points for Bye "
                "matches."
            )
        ),
    )

    carry_ladder = BooleanField(
        default=False,
        verbose_name="Carry over points",
        help_text=mark_safe(
            _(
                "Set this to <b>Yes</b> if this stage should carry over values "
                "from the previous stage."
            )
        ),
    )

    scoreboard_template = models.TextField(
        blank=True,
        verbose_name=_("Scoreboard template"),
        help_text=_(
            "A whole page to draw the scoreboards of this stage with, in place of "
            "the usual one. Leave it empty to use the division's."
        ),
    )

    overlay_template = models.TextField(
        blank=True,
        default="",
        db_default="",
        verbose_name=_("Overlay template"),
        help_text=_(
            "A whole 1920x1080 frame to lay over the live streams of this stage, in "
            "place of the usual one. Leave it empty to use the division's."
        ),
    )

    # The timing of the stage's matches, for its scoreboard clock, where it is not
    # its division's: each number left empty is its division's.
    periods = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        validators=[validators.MinValueValidator(1)],
        verbose_name=_("Periods"),
        help_text=_("Leave it empty to use the division's number of periods."),
    )
    period_minutes = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        validators=[validators.MinValueValidator(1)],
        verbose_name=_("Period length"),
        help_text=_("Minutes in each period. Leave it empty to use the division's."),
    )
    break_minutes = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        verbose_name=_("Break length"),
        help_text=_(
            "Minutes between one period and the next. Leave it empty to use the division's."
        ),
    )
    half_time_minutes = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        verbose_name=_("Half time length"),
        help_text=_(
            "Minutes of the break at half time. Leave it empty to use the division's."
        ),
    )
    period_name = models.CharField(
        max_length=30,
        blank=True,
        verbose_name=_("Period name"),
        help_text=_("What a period is called. Leave it empty to use the division's."),
    )

    keep_mvp = BooleanField(
        default=True,
        verbose_name="Keep MVP stats",
        help_text=mark_safe(
            _(
                "Set this to <b>No</b> if this stage does not need to keep "
                "track of MVP points.<br>Usually set to No for a Final Series."
            )
        ),
    )

    color = models.CharField(
        max_length=7,
        default="#e8f5e8",
        verbose_name=_("Background Color"),
        help_text=_(
            "Background color for matches in the visual scheduler. "
            "Used to highlight matches of increased importance."
        ),
        validators=[
            validators.RegexValidator(
                regex=r"^#[0-9a-fA-F]{6}$",
                message=_("Enter a valid hex color code (e.g., #ff5733)"),
            )
        ],
    )

    matches_needing_printing = ManyToManyField(
        "Match", blank=True, related_name="to_be_printed"
    )

    objects = StageQuerySet.as_manager()

    class Meta(OrderedSitemapNode.Meta):
        constraints = [
            UniqueConstraint(
                fields=["title", "division"],
                name="competition_stage_unique_title_division",
            ),
            UniqueConstraint(
                fields=["slug", "division"],
                name="competition_stage_unique_slug_division",
            ),
            # A formula names a stage by its number in the division's list,
            # so two stages may not share a value.
            UniqueConstraint(
                fields=["division", "order"],
                name="competition_stage_unique_division_order",
            ),
            CheckConstraint(
                condition=Q(color__regex=r"^#[0-9a-fA-F]{6}$"),
                name="stage_color_valid_hex",
            ),
        ]

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:division:stage"

    def _get_url_args(self):
        return (
            self.division.season.competition_id,
            self.division.season_id,
            self.division_id,
            self.pk,
        )

    def _get_url_names(self):
        return super()._get_url_names() + ["build", "undo", "progress"]

    @cached_property
    def _list_select_related(self):
        # Everything a row of the Matches tab draws: its teams, decided or
        # not, and where it is played. Not the stage: ``self.matches`` hands
        # every match this instance, with its division and season, so naming
        # undecided teams reads the division's stages once for the page (see
        # ``Stage._title_comes_after``) rather than once per match.
        return {
            "matches": [
                "home_team",
                "away_team",
                "home_team_undecided",
                "away_team_undecided",
                "play_at",
            ],
        }

    def get_color(self):
        """
        Get the stage background color.

        Since color has a database default, this simply returns the stored color.
        """
        return self.color

    def __str__(self):
        return self.title

    @property
    def teams(self):
        if self.order > 1:
            team_ids = set()
            for home_team, away_team in self.matches.values_list(
                "home_team", "away_team"
            ):
                if home_team is not None:
                    team_ids.add(home_team)
                if away_team is not None:
                    team_ids.add(away_team)
            return self.division.teams.filter(pk__in=team_ids)
        else:
            return self.division.teams

    @property
    def comes_after(self):
        if self.follows:
            return self.follows
        after = (
            self.division.stages.filter(order__lt=self.order).order_by("-order").first()
        )
        if after is not None:
            return after
        raise Stage.DoesNotExist

    # A page listing matches names every team still to be decided, and each
    # name needs the stage it is a place in (the stage before this one, or the
    # stage its formula names), that stage's pools and how many stages follow
    # it. These remember the answers for this instance, so a list whose
    # matches share one ``Stage`` asks once per stage rather than once per
    # team. Only for naming teams: anything that changes stages uses the
    # attributes above.

    @cached_property
    def _title_comes_after(self):
        # ``comes_after``, read from the division's stages (which naming needs
        # anyway) rather than a query of its own. ``None`` for the first stage
        # of a division: ``cached_property`` does not keep an exception, so
        # raising would query again for each team.
        if self.follows_id is not None:
            return self.follows
        earlier = [stage for stage in self._title_stages if stage.order < self.order]
        return earlier[-1] if earlier else None

    @cached_property
    def _title_stages(self):
        # The stages of the division, in order: ``S1`` in a formula is the
        # first of them, as ``Match.eval`` reads it.
        return list(self.division.stages.all())

    @cached_property
    def _title_pools(self):
        return list(self.pools.all())

    @cached_property
    def _title_preceeds_count(self):
        return self.preceeds.count()

    def ladders(self):
        res = collections.OrderedDict()
        if self.pools.exists():
            for pool in self.pools.all():
                res.setdefault(self, collections.OrderedDict()).update(pool.ladders())
        else:
            summary = self.ladder_summary.select_related("team__club")
            res.setdefault(self, summary)
        return res

    def matches_by_date(self):
        tzinfo = timezone.get_current_timezone()
        res = collections.OrderedDict()
        matches = list(
            self.matches.select_related(
                "play_at",
                "stage__division",
                "stage_group",
                "home_team__club",
                "home_team__division",
                "away_team__club",
                "away_team__division",
                # named in place of a team until it is decided
                "home_team_undecided",
                "away_team_undecided",
                "home_team_eval_related",
                "away_team_eval_related",
            )
            # live-stream thumbnail blobs are only needed by the thumbnail
            # endpoints and YouTube sync — never in a match listing
            .defer(
                "live_stream_thumbnail_image",
                "home_team_eval_related__live_stream_thumbnail_image",
                "away_team_eval_related__live_stream_thumbnail_image",
            )
            .annotate(
                statistics_count=Count("statistics"),
                videos_count=Count("videos"),
                referee_count=Count("referees"),
            )
            .order_by("datetime", "date", "time", "round")
        )
        Match.prime_round_datetimes(matches)
        for match in matches:
            # One ``Stage`` for every match, so naming undecided teams looks
            # the stage's neighbours up once (see ``Stage._title_comes_after``).
            match.stage = self
            res.setdefault(self, collections.OrderedDict()).setdefault(
                match.get_date(tzinfo), []
            ).append(match)
        return res


class StageGroup(AdminUrlMixin, OrderedSitemapNode):
    """
    A model which represents a sub-grouping of a division; often called a
    'pool', but could also be used to represent a combined division.
    """

    ordered_within = "stage"

    stage = ForeignKey(Stage, related_name="pools", on_delete=PROTECT)
    carry_ladder = BooleanField(
        default=False,
        verbose_name="Carry over points",
        help_text=mark_safe(
            _(
                "Set this to <b>Yes</b> if the ladder for this pool should "
                "carry over values from the previous stage.<br>"
                "Will only apply for matches played against teams that are "
                "now in this group."
            )
        ),
    )

    class Meta(OrderedSitemapNode.Meta):
        verbose_name = "pool"
        constraints = [
            UniqueConstraint(
                fields=["stage", "order"],
                name="competition_stagegroup_unique_stage_order",
            ),
        ]

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:division:stage:stagegroup"

    def _get_url_args(self):
        return (
            self.stage.division.season.competition_id,
            self.stage.division.season_id,
            self.stage.division_id,
            self.stage_id,
            self.pk,
        )

    @property
    def division(self):
        return self.stage.division

    @property
    def ladder(self):
        return LadderSummary.objects.filter(
            stage=self.stage, team__in=self.teams.values_list("pk", flat=True)
        )

    def ladders(self):
        return {self: self.ladder_summary.select_related("team__club")}

    def matches_by_date(self):
        tzinfo = timezone.get_current_timezone()
        res = collections.OrderedDict()
        matches = (
            self.matches.select_related(
                "play_at",
                "stage__division",
                "stage_group",
                "home_team__club",
                "home_team__division",
                "away_team__club",
                "away_team__division",
                # named in place of a team until it is decided
                "home_team_undecided",
                "away_team_undecided",
                "home_team_eval_related",
                "away_team_eval_related",
            )
            # live-stream thumbnail blobs are only needed by the thumbnail
            # endpoints and YouTube sync — never in a match listing
            .defer(
                "live_stream_thumbnail_image",
                "home_team_eval_related__live_stream_thumbnail_image",
                "away_team_eval_related__live_stream_thumbnail_image",
            )
            .order_by(
                "date",
                "stage",
                "round",
                "is_bye",
                "time",
                "play_at__ground__order",
                "pk",
            )
        )
        matches = list(
            matches.annotate(
                statistics_count=Count("statistics"),
                video_count=Count("videos"),
                referee_count=Count("referees"),
            )
        )
        Match.prime_round_datetimes(matches)
        for match in matches:
            res.setdefault(self, collections.OrderedDict()).setdefault(
                match.get_date(tzinfo), []
            ).append(match)
        return res


class Team(AdminUrlMixin, UpstreamMixin, OrderedSitemapNode):
    """
    A model which represents a team in a competition. A team may not yet be
    placed into a division, as it might only be at the nomination stage.

    A team has a name which will usually be set by the team manager, but may
    over-ruled and locked by an administrator (for example, to remove a name
    which contains profanity) on a per-team basis.
    """

    names_locked = BooleanField(
        default=False,
        help_text=mark_safe(
            _(
                "When the team name is locked, the team manager will not be "
                "able to change their team name.<br>"
                "As a tournament manager you can always change the names."
            )
        ),
    )

    club = ForeignKey(
        Club,
        blank=True,
        null=True,
        on_delete=SET_NULL,
        related_name="teams",
        label_from_instance="title",
    )
    # The column keeps its default so that a process still on the previous
    # release, which does not know the field, can go on inserting teams.
    abbreviation = models.CharField(
        max_length=3,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "Optional 3-letter abbreviation to be used on scoreboards; "
            "overrides the club's."
        ),
    )
    ordered_within = "division"
    division = ForeignKey(
        Division,
        blank=True,
        null=True,
        related_name="teams",
        label_from_instance="title",
        on_delete=PROTECT,
    )
    stage_group = ForeignKey(
        StageGroup,
        verbose_name=_("Pool"),
        blank=True,
        null=True,
        on_delete=SET_NULL,
        related_name="teams",
        label_from_instance="title",
    )

    timeslots_after = TimeField(
        blank=True,
        null=True,
        verbose_name=_("Start after"),
        help_text=_(
            "Specify the earliest time that "
            "this team can play. Leave blank "
            "for no preference."
        ),
    )
    timeslots_before = TimeField(
        blank=True,
        null=True,
        verbose_name=_("Start before"),
        help_text=_(
            "Specify the latest time that "
            "this team can play. Leave blank "
            "for no preference."
        ),
    )
    team_clashes = ManyToManyField(
        "self",
        blank=True,
        verbose_name=_("Don't clash"),
        label_from_instance=team_and_division,
        symmetrical=True,
        help_text=_("Select any teams that must not play at the same time."),
    )

    class Meta:
        ordering = (
            "-division__season__start_date",
            "division__order",
            "stage_group__order",
            "order",
        )
        constraints = [
            UniqueConstraint(
                fields=["title", "division"],
                name="competition_team_unique_title_division",
            ),
            UniqueConstraint(
                fields=["division", "order"],
                name="competition_team_unique_division_order",
            ),
            UniqueConstraint(
                fields=["division", "upstream_id"],
                name="competition_team_unique_division_upstream_id",
            ),
        ]

    def clean(self):
        errors = {}

        # The DB UniqueConstraint is case-sensitive; enforce case-insensitive
        # uniqueness at the application level.
        other_teams = self.division.teams.exclude(pk=self.pk)
        if other_teams.filter(title__iexact=self.title):
            errors.setdefault("title", []).append(
                _("Team name must be unique in this division.")
            )

        if errors:
            raise ValidationError(errors)

        return super().clean()

    def save(self, *args, **kwargs):
        # Stored the same whichever way it arrives (admin form, MCP tools,
        # code); a value of spaces only is "not set".
        self.abbreviation = (self.abbreviation or "").strip().upper()
        super().save(*args, **kwargs)

    def matching_club(self):
        """
        The club of the team's competition that carries the team's name (or
        the address a club of that name would have), or ``None``: the club
        ``ensure_club`` gives a team that has none.
        """
        return self.division.season.competition.clubs.filter(
            Q(title__iexact=self.title) | Q(slug=slugify(self.title))
        ).first()

    def ensure_club_permissions(self):
        """
        What ``ensure_club`` takes, as ``(action, model, object)``: what
        doing the same by hand takes. The team is changed; unless its
        competition has a club for it to take, a club is added and the
        competition's clubs are changed.
        """
        if self.club is not None:
            return []
        required = [("change", Team, self)]
        if self.matching_club() is None:
            required += [
                ("add", Club, None),
                ("change", Competition, self.division.season.competition),
            ]
        return required

    def ensure_club(self):
        """
        The team's club, first giving a team that has none a club of its own.

        A person belongs to a club and a team's people come from its club, so
        a team entered without one (a social competition, where the team is
        all there is) cannot have a squad. Such a team takes the club of its
        competition that carries its name; when there is none, a club named
        after the team is created and added to the competition's clubs.

        Raises ``ValidationError`` when the club cannot be created: its name
        belongs to a club outside the competition (the same people may have
        entered another competition, but that is not ours to assume), or
        would not make an address for a club.
        """
        if self.club is not None:
            return self.club
        competition = self.division.season.competition
        with transaction.atomic():
            club = self.matching_club()
            if club is None:
                slug = slugify(self.title)
                if not slug:
                    raise ValidationError(
                        _(
                            'A club cannot be named after "%(team)s". Create a '
                            "club for the team and give it to the team."
                        ),
                        params={"team": self.title},
                    )
                elsewhere = Club.objects.filter(slug=slug).first()
                if elsewhere is not None:
                    raise ValidationError(
                        _(
                            'The club "%(club)s" already has the name of this '
                            "team, and is not one of the clubs of "
                            "%(competition)s. Add it to the competition's clubs "
                            "and give it to the team, or create a club of "
                            "another name for the team."
                        ),
                        params={"club": elsewhere.title, "competition": competition},
                    )
                club = Club(title=self.title, slug=slug)
                club.full_clean()
                club.save()
                competition.clubs.add(club)
            self.club = club
            self.save(update_fields=["club"])
        return club

    @cached_property
    def _list_select_related(self):
        return {"people": ["person"]}

    @cached_property
    def _list_prefetch_related(self):
        return {"people": ["roles"]}

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:division:team"

    def _get_url_args(self):
        return (
            self.division.season.competition_id,
            self.division.season_id,
            self.division_id,
            self.pk,
        )

    def _get_url_names(self):
        return super()._get_url_names() + ["club"]

    def __repr__(self):
        return f"<Team: {self.title}>"

    def __str__(self):
        return self.title

    @property
    def matches(self):
        related = (
            "stage__division",
            "stage_group",
            "home_team__club",
            "away_team__club",
            "home_team__division",
            "away_team__division",
        )
        home = self.home_games.select_related(*related)
        away = self.away_games.select_related(*related)
        return home | away

    # Kick-off order. A match's date and time are local to its venue, so
    # within one team's matches they sort the same as ``datetime``; the
    # default ordering puts stage and round ahead of time instead.
    _kick_off = ("date", "time", "pk")

    @staticmethod
    def _future_and_past(offset=None):
        """
        A match is still to come until ``offset`` minutes after it kicks off.

        Kick-off is compared as an instant: ``Match.datetime`` is aware, in
        the venue's (or season's) time zone. The local ``date`` and ``time``
        must not be compared with the clock in UTC, which put every match
        later in the day than the current UTC time still to come at a venue
        ahead of UTC. A match without a time falls back to its date.
        """
        if offset is None:
            offset = 15  # FIXME add a value on a season
        now = timezone.now()
        cutoff = now - timedelta(minutes=offset)
        today = timezone.localdate(now)
        future = Q(datetime__gte=cutoff) | Q(datetime__isnull=True, date__gte=today)
        past = Q(datetime__lt=cutoff) | Q(datetime__isnull=True, date__lt=today)
        return future, past

    def future(self, offset=None):
        future, _ = self._future_and_past(offset)
        return self.matches.filter(future).order_by(*self._kick_off)

    def past(self, offset=None):
        _, past = self._future_and_past(offset)
        return self.matches.filter(past).order_by(*self._kick_off)

    @classmethod
    def prefetch_next_and_last_match(cls, teams):
        """
        Find the next and last match of every team in two queries, for pages
        that list many teams (such as a club's), instead of up to four
        queries per team in ``next_match`` and ``last_match``.
        """
        teams = list(teams)
        by_pk = {team.pk: team for team in teams}
        for team in teams:
            team._next_match = team._last_match = None
        if not teams:
            return teams

        future, past = cls._future_and_past()
        pks = list(by_pk)
        matches = (
            Match.objects.filter(Q(home_team__in=pks) | Q(away_team__in=pks))
            .select_related(
                "stage__division__season__competition",
                "stage_group",
                "home_team__club",
                "home_team__division",
                "away_team__club",
                "away_team__division",
                # named in place of a team until it is decided
                "home_team_undecided",
                "away_team_undecided",
                "home_team_eval_related",
                "away_team_eval_related",
            )
            .defer(
                "live_stream_thumbnail_image",
                "stage__division__season__live_stream_thumbnail_image",
                "home_team_eval_related__live_stream_thumbnail_image",
                "away_team_eval_related__live_stream_thumbnail_image",
            )
            .order_by(*cls._kick_off)
        )
        for match in matches.filter(future):
            for pk in (match.home_team_id, match.away_team_id):
                if pk in by_pk and by_pk[pk]._next_match is None:
                    by_pk[pk]._next_match = match
        for match in matches.filter(past):
            for pk in (match.home_team_id, match.away_team_id):
                if pk in by_pk:
                    by_pk[pk]._last_match = match
        return teams

    def next_match(self):
        try:
            match = self._next_match
        except AttributeError:
            match = self.future().first()
        if match is not None:
            match.next = True
        return match

    def last_match(self):
        try:
            match = self._last_match
        except AttributeError:
            match = self.past().last()
        if match is not None:
            match.last = True
        return match

    def ladders(self):
        res = collections.OrderedDict()
        for stage in self.division.stages.filter(
            keep_ladder=True, ladder_summary__team=self
        ).annotate(pool_count=Count("pools")):
            if stage.pool_count:
                for pool in stage.pools.filter(ladder_summary__team=self):
                    summary = pool.ladder_summary.select_related(
                        "team__club", "team__division"
                    )
                    res.setdefault(stage, collections.OrderedDict()).setdefault(
                        pool, summary
                    )
            else:
                summary = stage.ladder_summary.select_related(
                    "team__club", "team__division"
                )
                res.setdefault(stage, summary)
        return res

    def matches_by_date(self):
        tzinfo = timezone.get_current_timezone()
        res = collections.OrderedDict()
        matches = (
            self.matches.select_related(
                "play_at",
                "stage__division",
                "stage_group",
                "home_team__club",
                "home_team__division",
                "away_team__club",
                "away_team__division",
                # named in place of a team until it is decided
                "home_team_undecided",
                "away_team_undecided",
                "home_team_eval_related",
                "away_team_eval_related",
            )
            # live-stream thumbnail blobs are only needed by the thumbnail
            # endpoints and YouTube sync — never in a match listing
            .defer(
                "live_stream_thumbnail_image",
                "home_team_eval_related__live_stream_thumbnail_image",
                "away_team_eval_related__live_stream_thumbnail_image",
            )
            .order_by(
                "date",
                "stage",
                "round",
                "is_bye",
                "time",
                "play_at__ground__order",
                "pk",
            )
        )
        matches = list(
            matches.annotate(
                statistics_count=Count("statistics"), videos_count=Count("videos")
            )
        )
        Match.prime_round_datetimes(matches)
        for m in matches:
            res.setdefault(m.get_date(tzinfo), []).append(m)
        return res


class ByeTeam:
    """
    The side of a bye match that has no team. Its title is plain text: it
    names the match (``Match.title``) wherever text goes, attributes and
    page titles too, and the templates escape it like any other title. It is
    false, so ``away or home`` (and the ``default`` filter) gives the team.
    """

    def __init__(self, title="Bye"):
        self.pk = None
        self.title = title

    def __bool__(self):
        return False

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        raise NotImplementedError


class UndecidedTeam(AdminUrlMixin, models.Model):
    """
    A model which represents a team in a competition that is dependant on the
    results of an earlier `Stage`. This type of entry fills a void in a draw by
    being assigned as a reference in a match. Upon "progressing" teams at the
    conclusion of a stage, these links will be updated by listeners to signals.
    """

    formula = models.CharField(max_length=20, blank=True)
    label = models.CharField(max_length=30, blank=True)
    stage = ForeignKey(
        Stage,
        related_name="undecided_teams",
        label_from_instance="title",
        on_delete=PROTECT,
    )
    stage_group = ForeignKey(
        StageGroup,
        blank=True,
        null=True,
        on_delete=SET_NULL,
        related_name="undecided_teams",
        verbose_name=_("Pool"),
        label_from_instance="title",
    )

    objects = UndecidedTeamQuerySet.as_manager()

    class Meta:
        ordering = ("stage_group", "formula")
        # verbose_name = 'team'

    def __str__(self):
        # Error reporters, debuggers, admin widgets and log formatters call
        # this, often while another error is being handled: it never logs and
        # never raises, whatever the data (#739). ``__repr__`` is Django's,
        # built on this.
        try:
            return str(self.title)
        except Exception:
            return self.fallback_title

    @property
    def fallback_title(self):
        """
        The text of a team whose formula names nothing that can be shown:
        its label, or a neutral name for an undecided team.
        """
        return self.label or gettext("To be decided")

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:division:stage:undecidedteam"

    def _get_url_args(self):
        return (
            self.stage.division.season.competition_id,
            self.stage.division.season_id,
            self.stage.division_id,
            self.stage_id,
            self.pk,
        )

    @cached_property
    def choices(self):
        if self.formula:
            try:
                __, group, __ = stage_group_position(self.stage, self.formula)
                if group is not None:
                    return group.teams
            except IndexError:
                # The formula names a stage or pool that does not exist (such
                # as the stage before the first), fall back to division teams
                pass
        return self.stage.division.teams

    @property
    def title(self):
        if not self.formula and self.label:
            return self.label

        try:
            stage, group, position = stage_group_position(
                self.stage, self.formula, naming=True
            )

            c = {
                "stage": stage,
                "group": group,
                "position": position,
                "preceeds_count": stage.preceeds.count() if stage else 0,
            }

            return stage_group_position_tpl.render(c).strip()
        except ValueError:
            # No formula, or one that cannot be read: nothing to name the
            # team by but its label. Formulas are checked where they do real
            # work (the forms, draw generation, progression), not here.
            return self.fallback_title
        except IndexError:
            # The formula names a stage or pool that does not exist (such as
            # the stage before the first), return the formula itself
            return self.formula

    @property
    def matches(self):
        home = self.home_games.select_related("home_team", "away_team")
        away = self.away_games.select_related("home_team", "away_team")
        return home | away


class ClubRole(AdminUrlMixin, models.Model):
    competition = ForeignKey(
        Competition,
        related_name="club_roles",
        label_from_instance="title",
        on_delete=PROTECT,
    )
    name = models.CharField(max_length=50)

    class Meta:
        ordering = ("name",)

    def __str__(self):
        return self.name

    def _get_admin_namespace(self):
        return "admin:fixja:competition:clubrole"

    def _get_url_args(self):
        return (self.competition_id, self.pk)


class ClubAssociation(AdminUrlMixin, models.Model):
    club = ForeignKey(
        Club, related_name="staff", label_from_instance="title", on_delete=PROTECT
    )
    person = ForeignKey(Person, label_from_instance="get_full_name", on_delete=PROTECT)
    roles = ManyToManyField(ClubRole, label_from_instance="name")

    class Meta:
        ordering = ("person__last_name", "person__first_name")
        constraints = [
            UniqueConstraint(
                fields=["club", "person"],
                name="competition_clubassociation_unique_club_person",
            ),
        ]
        verbose_name = _("Official")
        verbose_name_plural = _("Officials")

    def _get_admin_namespace(self):
        return "admin:fixja:club:clubassociation"

    def _get_url_args(self):
        return (self.club_id, self.pk)


class TeamRole(AdminUrlMixin, models.Model):
    competition = ForeignKey(
        Competition,
        related_name="team_roles",
        label_from_instance="title",
        on_delete=PROTECT,
    )
    name = models.CharField(max_length=50)

    class Meta:
        ordering = ("name",)

    def __str__(self):
        return self.name

    def _get_admin_namespace(self):
        return "admin:fixja:competition:teamrole"

    def _get_url_args(self):
        return (self.competition_id, self.pk)


class TeamAssociation(AdminUrlMixin, models.Model):
    team = ForeignKey(Team, related_name="people", on_delete=PROTECT)
    person = ForeignKey(
        Person, null=True, label_from_instance="get_full_name", on_delete=PROTECT
    )
    roles = ManyToManyField(TeamRole, blank=True, label_from_instance="name")
    # Zero is a shirt number in some sports; only a negative one is refused.
    number = models.IntegerField(
        blank=True, null=True, validators=[validators.MinValueValidator(0)]
    )
    is_player = BooleanField(default=True)

    objects = TeamAssociationQuerySet.as_manager()

    def __str__(self):
        return self.person.get_full_name

    @property
    def numbered_name(self):
        """The shirt number and name, as a scorer reads them: ``9 Sam Smith``."""
        name = f"{self.person.first_name} {self.person.last_name}"
        return name if self.number is None else f"{self.number} {name}"

    class Meta:
        ordering = (
            "-is_player",
            "number",
            "person__last_name",
            "person__first_name",
        )
        constraints = [
            UniqueConstraint(
                fields=["team", "person"],
                name="competition_teamassociation_unique_team_person",
            ),
        ]
        verbose_name = "linked person"
        verbose_name_plural = "linked people"

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:division:team:teamassociation"

    def _get_url_args(self):
        return (
            self.team.division.season.competition_id,
            self.team.division.season_id,
            self.team.division_id,
            self.team_id,
            self.pk,
        )

    def statistics(self):
        if hasattr(self, "stat_played"):
            # Annotated by TeamAssociationQuerySet.with_statistics(), so a
            # roster is totalled in the query which fetches it rather than
            # with one more query for each player.
            return {
                "played": self.stat_played,
                "points": self.stat_points,
                "mvp": self.stat_mvp,
            }

        stats = SimpleScoreMatchStatistic.objects.filter(
            player=self.person, player__teamassociation__team=self.team
        )
        stats = stats.filter(
            Q(match__home_team=self.team) | Q(match__away_team=self.team)
        )
        return stats.aggregate(
            played=Sum("played"),
            points=Sum("points"),
            mvp=Sum("mvp"),
        )


class SeasonReferee(AdminUrlMixin, models.Model):
    season = models.ForeignKey(Season, related_name="referees", on_delete=PROTECT)
    club = models.ForeignKey(Club, related_name="referees", on_delete=PROTECT)
    person = ForeignKey(Person, label_from_instance="get_full_name", on_delete=PROTECT)

    def __str__(self):
        return self.person.get_full_name

    class Meta:
        ordering = (
            "season",
            "person__last_name",
            "person__first_name",
        )
        constraints = [
            UniqueConstraint(
                fields=["season", "person"],
                name="competition_seasonreferee_unique_season_person",
            ),
        ]
        verbose_name = _("referee")

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:seasonreferee"

    def _get_url_args(self):
        return (self.season.competition_id, self.season_id, self.pk)


class SeasonAssociation(AdminUrlMixin, models.Model):
    club = models.ForeignKey(Club, related_name="officials", on_delete=PROTECT)
    season = models.ForeignKey(Season, related_name="officials", on_delete=PROTECT)
    person = ForeignKey(Person, label_from_instance="get_full_name", on_delete=PROTECT)
    roles = ManyToManyField(ClubRole, label_from_instance="name")

    class Meta:
        ordering = (
            "club",
            "season",
            "person__last_name",
            "person__first_name",
        )
        constraints = [
            UniqueConstraint(
                fields=["season", "person"],
                name="competition_seasonassociation_unique_season_person",
            ),
        ]


class LiveStreamTransitionMixin:
    """
    Shared YouTube broadcast transition for matches and season events.

    Subclasses provide ``external_identifier`` and ``_live_stream_season()``.
    """

    VALID_TRANSITIONS = {"testing": ["live"], "live": ["complete"], "complete": []}

    def _live_stream_season(self):
        raise NotImplementedError

    def transition_live_stream(self, status, youtube_service=None):
        """
        Transition the live stream status of this object.

        Args:
            status (str): The target broadcast status ('testing', 'live', 'complete')
            youtube_service: Optional YouTube API service instance. If None, will use
                           season's YouTube service.

        Returns:
            dict: Response from YouTube API

        Raises:
            LiveStreamIdentifierMissing: If there is no external_identifier
            InvalidLiveStreamTransition: If the transition is invalid
            LiveStreamTransitionWarning: Warning for potentially invalid transitions
        """
        if not self.external_identifier:
            raise LiveStreamIdentifierMissing(
                f"{self} does not have a live stream identifier"
            )

        current_status = None
        if youtube_service:
            try:
                response = (
                    youtube_service.liveBroadcasts()
                    .list(part="status", id=self.external_identifier)
                    .execute()
                )
                if response.get("items"):
                    current_status = response["items"][0]["status"]["lifeCycleStatus"]
            except Exception:
                # If we can't get current status, proceed anyway
                pass

        if current_status:
            valid_next_states = self.VALID_TRANSITIONS.get(current_status, [])
            if status not in valid_next_states and status != current_status:
                if current_status == "complete":
                    raise InvalidLiveStreamTransition(
                        f"Cannot transition from '{current_status}' to '{status}' "
                        f"for {self}"
                    )
                warnings.warn(
                    f"Potentially invalid transition from '{current_status}' to "
                    f"'{status}' for {self}",
                    LiveStreamTransitionWarning,
                )

        service = youtube_service or self._live_stream_season().youtube
        response = (
            service.liveBroadcasts()
            .transition(
                broadcastStatus=status,
                id=self.external_identifier,
                part="snippet,status",
            )
            .execute()
        )

        self._store_live_stream_status(status, timezone.now())
        return response

    def _store_live_stream_status(self, status, at):
        """
        Record the broadcast status without sending model signals.

        A plain ``save()`` would fire ``post_save`` for a match, which rebuilds
        its ladder entries; broadcast state has no bearing on standings.
        """
        type(self)._default_manager.filter(pk=self.pk).update(
            live_stream_status=status, live_stream_status_at=at
        )
        self.live_stream_status = status
        self.live_stream_status_at = at


class Match(
    LiveStreamTransitionMixin, AdminUrlMixin, UpstreamIdentifierMixin, models.Model
):
    """
    A fixture. ``upstream_id`` (from :class:`UpstreamIdentifierMixin`) names
    the match this fixture mirrors on an upstream provider; a match has no
    name of its own, so it does not keep an upstream title.
    """

    uuid = models.UUIDField(
        primary_key=False,
        default=uuid.uuid4,
        editable=False,
        unique=True,
        db_index=True,
    )

    stage = ForeignKey(
        Stage,
        label_from_instance="title",
        null=True,
        related_name="matches",
        on_delete=PROTECT,
    )
    stage_group = ForeignKey(
        StageGroup,
        blank=True,
        null=True,
        verbose_name=_("Pool"),
        label_from_instance="title",
        related_name="matches",
        on_delete=PROTECT,
    )

    label = models.CharField(max_length=100, blank=True, null=True)

    home_team = ForeignKey(
        Team,
        blank=True,
        null=True,
        related_name="home_games",
        label_from_instance="title",
        on_delete=PROTECT,
    )
    away_team = ForeignKey(
        Team,
        blank=True,
        null=True,
        related_name="away_games",
        label_from_instance="title",
        on_delete=PROTECT,
    )

    referees = ManyToManyField(SeasonReferee, blank=True, related_name="matches")

    # these fields are used when the home/away teams are to be determined by
    # some form of calculation - usually by a position within the ladder or
    # group/pool
    home_team_undecided = ForeignKey(
        UndecidedTeam,
        blank=True,
        null=True,
        related_name="home_games",
        label_from_instance="title",
        on_delete=PROTECT,
    )
    home_team_eval = models.CharField(max_length=10, blank=True, null=True)
    home_team_eval_related = ForeignKey(
        "self",
        blank=True,
        null=True,
        related_name="+",
        label_from_instance="pk",
        on_delete=PROTECT,
    )
    away_team_undecided = ForeignKey(
        UndecidedTeam,
        blank=True,
        null=True,
        related_name="away_games",
        label_from_instance="title",
        on_delete=PROTECT,
    )
    away_team_eval = models.CharField(max_length=10, blank=True, null=True)
    away_team_eval_related = ForeignKey(
        "self",
        blank=True,
        null=True,
        related_name="+",
        label_from_instance="pk",
        on_delete=PROTECT,
    )

    evaluated = models.BooleanField(null=True)

    is_washout = BooleanField(default=False)

    date = DateField(blank=True, null=True)
    time = TimeField(blank=True, null=True)
    datetime = DateTimeField(blank=True, null=True)

    play_at = ForeignKey(
        Place, label_from_instance="title", blank=True, null=True, on_delete=SET_NULL
    )

    home_team_score = models.IntegerField(blank=True, null=True)
    away_team_score = models.IntegerField(blank=True, null=True)

    is_bye = BooleanField(default=False)
    bye_processed = BooleanField(default=False)

    is_forfeit = BooleanField(default=False)
    forfeit_winner = ForeignKey(
        Team,
        blank=True,
        null=True,
        related_name="+",
        label_from_instance="title",
        on_delete=PROTECT,
    )

    round = models.IntegerField(blank=True, null=True)

    include_in_ladder = BooleanField(default=True)

    external_identifier = models.CharField(
        max_length=20, blank=True, null=True, unique=True, db_index=True
    )

    videos = PG.ArrayField(
        models.URLField(),
        null=True,
    )
    live_stream = BooleanField(default=False)
    live_stream_bind = models.CharField(
        max_length=50, blank=True, null=True, db_index=True
    )
    live_stream_status = models.CharField(
        max_length=20, blank=True, null=True, db_index=True
    )
    live_stream_status_at = DateTimeField(blank=True, null=True)
    # The score while the match is being played, kept by the scoreboard. It
    # is not the result: ``home_team_score`` and ``away_team_score`` are, and
    # only they move a ladder.
    home_team_progress_score = models.PositiveSmallIntegerField(blank=True, null=True)
    away_team_progress_score = models.PositiveSmallIntegerField(blank=True, null=True)
    # When the scorer started the scoreboard clock by hand, at a venue whose
    # clocks do not start on time.
    clock_started_at = DateTimeField(blank=True, null=True)
    # The timing of this match, for its scoreboard clock, where it is not
    # its stage's: each number left empty is its stage's.
    periods = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        validators=[validators.MinValueValidator(1)],
        verbose_name=_("Periods"),
        help_text=_("Leave it empty to use the stage's number of periods."),
    )
    period_minutes = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        validators=[validators.MinValueValidator(1)],
        verbose_name=_("Period length"),
        help_text=_("Minutes in each period. Leave it empty to use the stage's."),
    )
    break_minutes = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        verbose_name=_("Break length"),
        help_text=_(
            "Minutes between one period and the next. Leave it empty to use the stage's."
        ),
    )
    half_time_minutes = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        verbose_name=_("Half time length"),
        help_text=_(
            "Minutes of the break at half time. Leave it empty to use the stage's."
        ),
    )
    period_name = models.CharField(
        max_length=30,
        blank=True,
        verbose_name=_("Period name"),
        help_text=_("What a period is called. Leave it empty to use the stage's."),
    )
    live_stream_thumbnail_image = models.BinaryField(
        blank=True,
        null=True,
        editable=True,
        help_text="Image to be used as thumbnail image on the YouTube platform",
    )

    objects = MatchManager()

    class Meta:
        get_latest_by = "datetime"
        ordering = (
            "date",
            "stage",
            "round",
            "is_bye",
            "time",
            "play_at__ground__order",
            "pk",
        )
        verbose_name_plural = "matches"
        constraints = [
            UniqueConstraint(
                fields=["stage", "upstream_id"],
                name="competition_match_unique_stage_upstream_id",
            ),
        ]

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:division:stage:match"

    def _get_url_args(self):
        return (
            self.stage.division.season.competition_id,
            self.stage.division.season_id,
            self.stage.division_id,
            self.stage_id,
            self.pk,
        )

    def _get_url_names(self):
        return super()._get_url_names() + ["detail", "referees", "resync-live-stream"]

    def get_date(self, tzinfo):
        dt = self.get_datetime(tzinfo)
        if dt is not None:
            return dt.date()
        return self.date

    def get_datetime(self, tzinfo=None):
        """
        When this match kicks off.

        A match with no time of its own takes the latest kick-off of the
        scheduled matches in its round, and in its pool when it has one.
        """
        res = self.datetime
        if res is None:
            if "_round_datetime" in self.__dict__:
                res = self._round_datetime
            else:
                (res,) = self._latest_round_kickoffs([self])
        if res is not None and tzinfo is not None:
            return timezone.localtime(res, tzinfo)
        return res

    @classmethod
    def prime_round_datetimes(cls, matches):
        """
        Look up, in one query, the round kick-off that ``get_datetime`` gives
        each match in ``matches`` that has no time of its own.

        A draw that is not scheduled yet would otherwise cost a query for
        every match on the page.
        """
        undated = [match for match in matches if match.datetime is None]
        if undated:
            for match, kickoff in zip(undated, cls._latest_round_kickoffs(undated)):
                match._round_datetime = kickoff

    @staticmethod
    def _latest_round_kickoffs(matches):
        """
        The latest kick-off among the scheduled matches in the round of each
        of ``matches``, in the same order; ``None`` where there is none.

        A match in a pool looks only at its pool; a match in no pool looks at
        its whole round.
        """
        scheduled = (
            Match.objects.filter(
                stage_id__in={match.stage_id for match in matches},
                date__isnull=False,
                time__isnull=False,
                play_at__isnull=False,
                datetime__isnull=False,
            )
            .order_by()
            .values_list("stage_id", "round", "stage_group_id", "datetime")
        )
        latest = {}
        for stage_id, round_, stage_group_id, kickoff in scheduled:
            for key in {(stage_id, round_, None), (stage_id, round_, stage_group_id)}:
                if key not in latest or kickoff > latest[key]:
                    latest[key] = kickoff
        return [
            latest.get((match.stage_id, match.round, match.stage_group_id))
            for match in matches
        ]

    def forfeit(self, team, actor=None):
        """
        Update the Match to be recorded as a forfeit.

        Optionally provide detail of who notified the forfeit.

        :param team: the home_team or away_team, or None for double forfeit
        :param actor: the person who notified us of the forfeit
        :return: success of the operation
        """
        assert team in (self.home_team, self.away_team, None)

        if actor is not None:
            # If it is a double forfeit, ensure the actor is a member of
            # either the home or away team, or an admin.
            if team is None:
                team_association = self.home_team.people.filter(
                    person=actor
                ) | self.away_team.people.filter(person=actor)
            # Ensure the actor a member of the forfeiting team, or an admin.
            else:
                team_association = team.people.filter(person=actor)

            assert team_association.exists() or actor.is_staff

        # Matches that have already been forfeit can not be forfeit again.
        if self.is_forfeit:
            return False

        # Matches that already have a result can not be forfeit. We should not
        # have partial scores, but check for either to be not None.
        if self.home_team_score is not None or self.away_team_score is not None:
            return False

        self.is_forfeit = True

        # Set the match result based on who has forfeit.
        if self.home_team == team:
            self.forfeit_winner = self.away_team
            self.home_team_score = self.stage.division.forfeit_against_score
            self.away_team_score = self.stage.division.forfeit_for_score
        elif self.away_team == team:
            self.forfeit_winner = self.home_team
            self.home_team_score = self.stage.division.forfeit_for_score
            self.away_team_score = self.stage.division.forfeit_against_score
        else:
            self.home_team_score = self.stage.division.forfeit_against_score
            self.away_team_score = self.stage.division.forfeit_against_score

        self.save()

        # Send the match_forfeit signal so we can handle notifications
        match_forfeit.send(sender=self.__class__, match=self, team=team)

        return True

    def clean(self):
        # Remember, this will only fire if the `Match.save` method is invoked;
        # the `update` queryset method will cause this to be bypassed
        # altogether, so any `update` that changes the `date` or `time` fields
        # (such as rescheduling due to wet weather) should take this into
        # account.
        errors = {}

        if self.date is not None:
            if self.stage.division.season.start_date:
                if self.stage.division.season.start_date > self.date:
                    errors.setdefault("date", []).append(
                        _("This date is before the start of the season.")
                    )
            if self.stage.division.season.exclusions.filter(date=self.date):
                errors.setdefault("date", []).append(
                    _("This date has been excluded for this season.")
                )
            if self.stage.division.exclusions.filter(date=self.date):
                errors.setdefault("date", []).append(
                    _("This date has been excluded for this division.")
                )

        if self.stage_group and self.stage_group not in self.stage.pools.all():
            errors.setdefault("stage_group", []).append(
                _("This pool is not in the selected division")
            )

        if errors:
            raise ValidationError(errors)

        try:
            self.datetime = datetime.combine(self.date, self.time)
        except TypeError:
            self.datetime = None

        if self.datetime is not None:
            tzinfo = (
                self.play_at.timezone
                if self.play_at is not None
                else self.stage.division.season.timezone
            )
            self.datetime = timezone.make_aware(self.datetime, tzinfo)

    @cached_property
    def title(self):
        context = {
            "home": self.get_home_team(),
            "away": self.get_away_team(),
        }
        return match_title_tpl.render(context)

    def _get_team(self, field, plain=False):
        team = getattr(self, field)
        if team:
            return team

        team_undecided = getattr(self, f"{field}_undecided")
        if team_undecided:
            team_eval = team_undecided.formula
            team_eval_related = None
        else:
            team_eval = getattr(self, f"{field}_eval")
            team_eval_related = getattr(self, f"{field}_eval_related")

        try:
            match = stage_group_position_re.match(team_eval)
            if not match:
                raise AttributeError("Invalid stage_group_position pattern")
            selected, group, position = match.groups()
        except (AttributeError, TypeError):
            if not team_undecided and self.is_bye:
                return ByeTeam()
            if not team_undecided and team_eval not in WIN_LOSE:
                # No reference at all is "to be advised"; a reference that
                # cannot be understood is shown as written.
                title = (team_eval or "").strip() or pgettext(
                    "abbreviation: to be advised", "TBA"
                )
                if plain:
                    return title
                return {"title": title}
            stage = group = position = None
        else:
            if selected is None:
                # A place on the ladder of the stage before.
                stage = self.stage._title_comes_after
            else:
                # A place on the ladder of the stage the formula names, as
                # ``eval`` reads it. Stages are numbered from one.
                stages = self.stage._title_stages
                number = int(selected)
                stage = stages[number - 1] if 0 < number <= len(stages) else None
            if stage is None:
                # The stage before the first stage of a division, or a stage
                # the division does not have: it names nothing, so show it as
                # written.
                if plain:
                    return team_eval
                return {"title": team_eval}

        if team_undecided and stage is None:
            if plain:
                return str(team_undecided)
            return {"title": str(team_undecided)}
        elif team_eval in WIN_LOSE:
            context = {
                "position": WIN_LOSE[team_eval],
                "match": team_eval_related,
            }
            template = win_lose_team_tpl
        else:
            context = {
                "position": position,
                "stage": stage,
                "preceeds_count": stage._title_preceeds_count,
            }
            template = stage_group_position_tpl
            if group is not None:
                pools = stage._title_pools
                if pools:
                    try:
                        index = int(group) - 1
                        if index < 0:
                            # G0 has no pool (a list would give the last)
                            raise IndexError(group)
                        context["group"] = pools[index]
                    except (IndexError, ValueError):
                        # If there are ANY issues in evaluating a formula
                        # (a group beyond the stage's pools, or G0 which
                        # would index from the end), return the formula itself
                        if plain:
                            return team_eval
                        return {"title": team_eval}
                else:
                    context["group"] = {
                        "title": "ERROR",
                    }
                    context.setdefault("errors", []).append("Invalid group.")

        try:
            if plain:
                # The templates render HTML (titles escaped); plain is text.
                return html.unescape(template.render(context).strip())
            return {"title": template.render(context).strip()}
        except Exception:
            # If there are ANY issues in evaluating a formula, return the formula itself
            if plain:
                return team_eval
            return {"title": team_eval}

    def get_home_team(self):
        return self._get_team("home_team")

    def get_away_team(self):
        return self._get_team("away_team")

    def get_home_team_plain(self):
        return self._get_team("home_team", True)

    def get_away_team_plain(self):
        return self._get_team("away_team", True)

    def _winner_loser(self, win_lose):
        winner = loser = None

        if self.home_team_score is not None and self.away_team_score is not None:
            if self.is_forfeit:
                winner = self.forfeit_winner
            elif self.home_team_score > self.away_team_score:
                winner, loser = self.home_team, self.away_team
            elif self.home_team_score < self.away_team_score:
                winner, loser = self.away_team, self.home_team

        if win_lose == "W":
            return winner
        elif win_lose == "L":
            return loser
        else:
            return None

    winner = property(lambda self: self._winner_loser("W"))
    loser = property(lambda self: self._winner_loser("L"))

    def statistics_roster(self, team):
        """
        The team's players and their statistics for the match, in two queries
        rather than one for every player. A player with none entered yet has
        a new, unsaved statistic.
        """
        stats = FauxQueryset(SimpleScoreMatchStatistic, team=team)
        players = list(team.people.filter(is_player=True).select_related("person"))
        entered = {
            statistic.player_id: statistic
            for statistic in self.statistics.filter(
                player__in=[player.person_id for player in players]
            )
        }
        for player in players:
            statistic = entered.get(player.person_id)
            if statistic is None:
                statistic = SimpleScoreMatchStatistic(
                    match=self,
                    player=player.person,
                    number=player.number,
                    played=1,
                )
            else:
                statistic.player = player.person
            stats.append(statistic)
        return stats

    @property
    def statistics_ready(self):
        """
        Whether the players' statistics can be entered: both teams are known
        and both scores are in. A bye has no opponent, so it never is.
        """
        return None not in (
            self.home_team_id,
            self.away_team_id,
            self.home_team_score,
            self.away_team_score,
        )

    # --- the event log ---------------------------------------------------
    #
    # The events are the record of what happened; the progress scores are a
    # running total of them for the scoreboards to read. Each change takes
    # the match's row lock first, so two scorers pressing at once are written
    # one after the other, and the total is changed with the event in one
    # transaction. None of it saves the match, so none of it moves a ladder.

    @cached_property
    def _list_select_related(self):
        # What a row of the match events tab draws, in the query of the list.
        return {"events": ["player", "reverses"]}

    @cached_property
    def _list_annotate(self):
        return {"events": {"reversed": MatchEvent.reversed_expression()}}

    @property
    def in_progress(self):
        """Whether the match is being played (see ``MatchQuerySet.in_progress``)."""
        return Match.objects.filter(pk=self.pk).in_progress().exists()

    def _lock(self):
        Match._base_manager.select_for_update().only("pk").get(pk=self.pk)

    def _add_progress(self, side, points):
        field = f"{side}_team_progress_score"
        Match._base_manager.filter(pk=self.pk).update(
            **{field: Greatest(Coalesce(F(field), 0) + points, 0)}
        )

    def record_event(
        self,
        kind,
        side="",
        recorded_by=None,
        moment=None,
        player=None,
        points=None,
        recorded_at=None,
    ):
        """
        Record ``kind`` of event for ``side``: a score adds its ``points`` (one
        unless given) to that side's progress score. ``moment`` is where the
        scoreboard clock was (``Clock.at``), if the match has a clock.
        ``recorded_at`` is when it happened, for a press that arrives late;
        now, unless given.
        """
        if points is None:
            points = 1 if kind == MatchEvent.Kind.SCORE else 0
        with transaction.atomic():
            self._lock()
            event = MatchEvent.objects.create(
                match=self,
                kind=kind,
                side=side,
                points=points,
                player=player,
                recorded_by=recorded_by,
                recorded_at=recorded_at or timezone.now(),
                **MatchEvent.clock_fields(moment),
            )
            if points:
                self._add_progress(side, points)
        return event

    def reverse_event(self, event, recorded_by=None, moment=None, recorded_at=None):
        """
        Record a correction that reverses ``event``, and take its points off
        the progress score. ``event`` is left as it was. An event that is not
        live (a correction, or corrected already) raises ``ValidationError``.
        """
        with transaction.atomic():
            self._lock()
            return self._reverse(event, recorded_by, moment, recorded_at)

    def _reverse(self, event, recorded_by, moment, recorded_at=None):
        # Asked under the match's lock, so of two corrections at once the
        # second is told, and does not reach the constraint on ``reverses``.
        if not self.events.live().filter(pk=event.pk).exists():
            raise ValidationError(_("This event has been corrected already."))
        correction = MatchEvent.objects.create(
            match=self,
            kind=MatchEvent.Kind.CORRECTION,
            side=event.side,
            reverses=event,
            recorded_by=recorded_by,
            recorded_at=recorded_at or timezone.now(),
            **MatchEvent.clock_fields(moment),
        )
        if event.points:
            self._add_progress(event.side, -event.points)
        return correction

    def live_events(self):
        """The live events in the order they happened, for a chronology."""
        return self.events.live().select_related("player")

    def scoreboard_points(self):
        """
        The points of each person named as the scorer of a live score event,
        by the person's key: what the players' statistics are offered while
        the match has none. Empty once any statistic has been entered.
        """
        if self.statistics.exists():
            return {}
        return self.events.points_by_player()

    def latest_score(self, side):
        """``side``'s latest live score event, or ``None``."""
        scores = self.events.live().filter(kind=MatchEvent.Kind.SCORE, side=side)
        return scores.select_related("player").order_by("-recorded_at", "-pk").first()

    def name_player(self, event, player_pk):
        """
        Say who scored ``event``: the person ``player_pk`` of the side's team,
        or nobody when it is empty. Only the side's latest live score may be
        named by the scorer, so a slow pick never lands on a later score;
        anything older is put right in the admin.
        """
        with transaction.atomic():
            self._lock()
            if self.latest_score(event.side) != event:
                raise ValidationError(_("This is no longer the team's latest score."))
            player = None
            if player_pk:
                team = getattr(self, f"{event.side}_team")
                try:
                    player = Person.objects.playing_for(team).get(pk=player_pk)
                except (Person.DoesNotExist, ValidationError):
                    # Not the team's, or not a person's key at all.
                    raise ValidationError(_("This person does not play for that team."))
            MatchEvent.objects.filter(pk=event.pk).update(player=player)
        event.player = player
        return event

    def take_back_score(self, side, recorded_by=None, moment=None):
        """
        Reverse ``side``'s latest live score event, and return the correction.
        A side with a progress score kept before the log, and so no live score
        event, has one taken off with no event; ``None`` is returned then.
        """
        with transaction.atomic():
            self._lock()
            event = self.latest_score(side)
            if event is not None:
                return self._reverse(event, recorded_by, moment)
            self._add_progress(side, -1)
        return None

    def recount_progress_scores(self):
        """Set the progress scores to what the live score events add up to."""
        with transaction.atomic():
            self._lock()
            totals = self.events.totals()
            Match._base_manager.filter(pk=self.pk).update(
                home_team_progress_score=totals["home"],
                away_team_progress_score=totals["away"],
            )

    def eval(self, lazy=False):
        """
        Attempt to populate the `home_team` and `away_team` fields as
        appropriate.

        Teams which have already been assigned are returned as-is. Otherwise
        the positional (P1, G1P2) or winner/loser reference is resolved against
        the ladder of the preceding stage or the result of the related match.
        When a reference cannot be resolved the descriptive result of
        ``_get_team`` is returned instead of a ``Team``.

        The ``lazy`` argument is retained for backwards compatibility; teams
        which are already assigned are never re-evaluated.
        """
        try:
            stage = self.stage.comes_after
        except Stage.DoesNotExist:
            if self.home_team_eval_related or self.away_team_eval_related:
                # This match depends on the result of matches in the same
                # stage; there is no stage before it to take a position from.
                stage = None
            else:
                logger.warning(
                    "Stage is first, %r should not be attempting to be evaluated.", self
                )
                return (self.home_team, self.away_team)

        ladders = {}

        def lookup(source):
            """
            Positions (and pool positions) on the ladder of ``source``, read
            once per stage referenced by this match's formulas.
            """
            if source.pk not in ladders:
                ladders[source.pk] = (
                    {
                        index + 1: each.team
                        for index, each in enumerate(
                            source.ladder_summary.select_related("team")
                        )
                    },
                    {
                        index + 1: [each.team for each in group.ladder]
                        for index, group in enumerate(source.pools.all())
                    },
                )
            return ladders[source.pk]

        res = [None, None]
        for index, field in enumerate(("home_team", "away_team")):
            team = self._get_team(field)
            is_team_model = isinstance(team, Team)
            if not is_team_model:
                logger.warning("%r is not a Team instance.", team)
            if not is_team_model:
                team_undecided = getattr(self, f"{field}_undecided")
                if team_undecided:
                    team_eval = team_undecided.formula
                    team_eval_related = None
                else:
                    team_eval = getattr(self, f"{field}_eval")
                    team_eval_related = getattr(self, f"{field}_eval_related")
                if team_eval in WIN_LOSE:
                    # A winner/loser reference without its related match
                    # cannot be resolved; keep the descriptive fallback.
                    if team_eval_related is not None:
                        team = team_eval_related._winner_loser(team_eval)
                else:
                    try:
                        match = stage_group_position_re.match(team_eval)
                        if not match:
                            raise AttributeError("Invalid stage_group_position pattern")
                        selected, group, position = match.groups()
                    except (AttributeError, TypeError):
                        logger.debug(
                            "Failed evaluating `stage_group_position` %s for %s",
                            team_eval,
                            self,
                        )
                    else:
                        try:
                            # Stages, groups and positions are numbered from
                            # one; anything else is treated as unresolved
                            # rather than indexing from the end.
                            numbers = [int(n) for n in (selected, group, position) if n]
                            if min(numbers) < 1:
                                raise IndexError("Numbering starts at 1")
                            # An explicit stage (S1P1, S1G2P1) is resolved
                            # against that stage of the division, otherwise
                            # the stage this one follows.
                            source = stage
                            if selected is not None:
                                source = self.stage.division.stages.all()[
                                    int(selected) - 1
                                ]
                            if source is None:
                                raise IndexError("No stage before the first")
                            positions, group_positions = lookup(source)
                            try:
                                g = int(group)
                                p = int(position)
                                team = group_positions[g][p - 1]
                            except TypeError:
                                team = positions[int(position)]
                        except (IndexError, KeyError):
                            # Unable to resolve the reference (yet), fall back
                            # to the descriptive result from _get_team().
                            pass
            res[index] = team
        return tuple(res)

    def _live_stream_season(self):
        return self.stage.division.season

    def __str__(self):
        return self.title

    def __repr__(self):
        return f"<Match: {self.round!s}: {self!s}>"

    def get_thumbnail_media_upload(self) -> MediaUpload | None:
        """
        Get a MediaMemoryUpload instance for this match's thumbnail.
        Falls back to season thumbnail if match has no specific thumbnail.

        Returns:
            MediaMemoryUpload or None if no thumbnail is available
        """
        # The match's own thumbnail first, then the season's.
        return thumbnail_media_upload(
            self.live_stream_thumbnail_image,
            self.stage.division.season.live_stream_thumbnail_image,
        )

    def live_stream_thumbnail_response(self, width=None, height=None) -> HttpResponse:
        """
        Get HttpResponse for this match's thumbnail image.
        Falls back to season thumbnail if match has no specific thumbnail.

        Args:
            width (int, optional): Maximum width for resizing
            height (int, optional): Maximum height for resizing

        Returns:
            HttpResponse: Image response with appropriate headers

        Raises:
            Http404: If no thumbnail is available or processing fails
        """
        return create_thumbnail_response(
            self.live_stream_thumbnail_image
            or self.stage.division.season.live_stream_thumbnail_image,
            width,
            height,
        )


class LadderBase(models.Model):
    played = models.SmallIntegerField(default=0)
    win = models.SmallIntegerField(default=0)
    loss = models.SmallIntegerField(default=0)
    draw = models.SmallIntegerField(default=0)
    bye = models.SmallIntegerField(default=0)
    forfeit_for = models.SmallIntegerField(default=0)
    forfeit_against = models.SmallIntegerField(default=0)
    score_for = models.SmallIntegerField(default=0)
    score_against = models.SmallIntegerField(default=0)
    bonus_points = models.SmallIntegerField(default=0)
    points = models.DecimalField(default=0, max_digits=6, decimal_places=3)

    class Meta:
        abstract = True

    def __repr__(self):
        return f"<{self.__class__.__name__}: #{self.pk}>"


class LadderEntry(LadderBase):
    match = ForeignKey(Match, related_name="ladder_entries", on_delete=CASCADE)
    team = ForeignKey(
        Team,
        related_name="ladder_entries",
        label_from_instance="title",
        on_delete=CASCADE,
    )
    opponent = ForeignKey(Team, null=True, on_delete=PROTECT)

    objects = LadderEntryManager()

    class Meta:
        # A match's entries are made home team first.
        ordering = ("pk",)

    def __repr__(self):
        return f"<LadderEntry: #{self.pk}>"


class LadderSummary(LadderBase):
    stage = ForeignKey(Stage, related_name="ladder_summary", on_delete=CASCADE)
    stage_group = ForeignKey(
        StageGroup, null=True, related_name="ladder_summary", on_delete=CASCADE
    )
    team = ForeignKey(Team, related_name="ladder_summary", on_delete=PROTECT)
    difference = models.DecimalField(max_digits=6, decimal_places=3, default=0)
    percentage = models.DecimalField(max_digits=10, decimal_places=2, null=True)

    class Meta:
        ordering = (
            "stage",
            "-points",
            "-difference",
            "-percentage",
            "team__title",
        )
        constraints = [
            UniqueConstraint(
                fields=["stage", "team"],
                name="competition_laddersummary_unique_stage_team",
            ),
        ]

    def __repr__(self):
        return f"<LadderSummary: {self.stage!s} - {self.stage_group!s} - {self.team!s}>"


class DrawFormat(AdminUrlMixin, models.Model):
    name = models.CharField(max_length=50)
    text = models.TextField(verbose_name="Formula")
    teams = models.PositiveIntegerField(blank=True, null=True)
    is_final = BooleanField(default=False)

    class Meta:
        ordering = ("teams", "name")

    def _get_admin_namespace(self):
        return "admin:fixja:format"

    def _get_url_args(self):
        return (self.pk,)

    def __str__(self):
        return self.name


class ExclusionDateBase(AdminUrlMixin, models.Model):
    """
    Abstract base class that stores a date to exclude when generating a draw
    automatically from a DrawGenerator.
    """

    date = DateField()

    class Meta:
        abstract = True
        ordering = ("date",)

    def __str__(self):
        # The date as the lists of exclusion dates show it.
        return date_format(self.date, "l j F Y") if self.date else ""


class SeasonExclusionDate(ExclusionDateBase):
    season = ForeignKey("Season", related_name="exclusions", on_delete=CASCADE)

    class Meta(ExclusionDateBase.Meta):
        constraints = [
            UniqueConstraint(
                fields=["season", "date"],
                name="competition_seasonexclusiondate_unique_season_date",
            ),
        ]
        verbose_name = "exclusion date"

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:seasonexclusiondate"

    def _get_url_args(self):
        return (self.season.competition_id, self.season_id, self.pk)


class DivisionExclusionDate(ExclusionDateBase):
    division = ForeignKey("Division", related_name="exclusions", on_delete=CASCADE)

    class Meta(ExclusionDateBase.Meta):
        constraints = [
            UniqueConstraint(
                fields=["division", "date"],
                name="competition_divisionexclusiondate_unique_division_date",
            ),
        ]
        verbose_name = "exclusion date"

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:division:divisionexclusiondate"

    def _get_url_args(self):
        return (
            self.division.season.competition_id,
            self.division.season_id,
            self.division_id,
            self.pk,
        )


class MatchTimeBase(models.Model):
    """
    Abstract base class that stores enough information to create a recurring
    rule set.
    """

    start = TimeField()
    interval = models.IntegerField()
    count = models.IntegerField()

    class Meta:
        abstract = True

    def rrule_dtstart(self):
        return timezone.now().replace(
            hour=self.start.hour, minute=self.start.minute, second=0
        )

    def rrule_kwargs(self):
        return {
            "dtstart": self.rrule_dtstart(),  # timestamp to start from
            "interval": self.interval,  # every N minutes
            "count": self.count,  # maximum number of timeslots
        }

    def rrule(self):
        return rrule(MINUTELY, **self.rrule_kwargs())


class SeasonMatchTime(AdminUrlMixin, MatchTimeBase):
    season = ForeignKey("Season", related_name="timeslots", on_delete=CASCADE)
    start_date = DateField(verbose_name="From", blank=True, null=True)
    end_date = DateField(verbose_name="Until", blank=True, null=True)

    class Meta:
        ordering = ("start",)
        verbose_name = "time slot"

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:seasonmatchtime"

    def _get_url_args(self):
        return (self.season.competition_id, self.season_id, self.pk)

    def __str__(self):
        # The first kick-off, as the list of time slots shows it.
        return time_format(self.start, "H:i") if self.start else ""


class LiveStreamKey(AdminUrlMixin, models.Model):
    """
    A managed stream key associated with a Season, for use by adhoc live
    stream events.

    Each record is backed by a liveStream resource on the YouTube platform —
    the generated stream key is what the camera or encoder operator uses to
    deliver video. This pool is a unique domain associated to the season and
    is entirely separate from the stream keys managed against grounds for
    match streaming.
    """

    season = ForeignKey(Season, related_name="live_stream_keys", on_delete=CASCADE)

    title = models.CharField(
        max_length=100,
        help_text=_(
            "Identify this stream key — for example the camera or "
            "production position that will use it."
        ),
    )
    # The liveStream identifier issued by the YouTube platform is globally
    # unique and never reused, so it serves as the primary key.
    external_identifier = models.CharField(max_length=50, primary_key=True)
    stream_key = models.CharField(max_length=50, unique=True, db_index=True)

    class Meta:
        ordering = ("title", "pk")
        verbose_name = "stream key"

    def __str__(self):
        return self.label

    @property
    def label(self):
        if self.stream_key:
            return f"{self.title} ({self.stream_key})"
        return self.title

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:livestreamkey"

    def _get_url_args(self):
        return (self.season.competition_id, self.season_id, self.pk)

    def _get_url_names(self):
        # No per-object permissions view is routed for this model.
        return ["add", "edit", "delete"]


class LiveStreamEvent(LiveStreamTransitionMixin, AdminUrlMixin, models.Model):
    """
    An adhoc live stream event associated with a Season.

    This is a standalone feature — it has no crossover with match streaming.
    Unlike a Match, which derives its broadcast window from the fixture, an
    adhoc event captures an explicit scheduled start and stop time — for
    example an opening ceremony, an awards presentation, or a commentary
    desk between fixtures.
    """

    season = ForeignKey(Season, related_name="live_stream_events", on_delete=CASCADE)

    title = models.CharField(
        max_length=100,
        help_text=_("Title of the broadcast on the YouTube platform."),
    )
    description = models.TextField(
        blank=True,
        help_text=_("Description of the broadcast on the YouTube platform."),
    )

    start = SelectDateTimeField(
        verbose_name=_("Scheduled start"),
        help_text=_("When the live stream is scheduled to commence."),
    )
    stop = SelectDateTimeField(
        verbose_name=_("Scheduled finish"),
        help_text=_("When the live stream is scheduled to conclude."),
    )

    live_stream = BooleanField(
        default=True,
        help_text=_(
            "Set to No to remove the scheduled broadcast from the YouTube "
            "platform while keeping this event for your records. The "
            "broadcast cannot be reinstated once removed."
        ),
    )
    stream_key = ForeignKey(
        LiveStreamKey,
        blank=True,
        null=True,
        related_name="live_stream_events",
        label_from_instance="label",
        on_delete=PROTECT,
        help_text=_(
            "The stream key the camera or encoder operator should use to "
            "deliver video for this event."
        ),
    )
    # The broadcast identifier issued by the YouTube platform is globally
    # unique and never reused, so it serves as the primary key. The
    # broadcast is created when the event is, and the record retains its
    # identifier even after the broadcast is removed from the platform.
    external_identifier = models.CharField(max_length=20, primary_key=True)
    live_stream_bind = models.CharField(
        max_length=50, blank=True, null=True, db_index=True
    )
    live_stream_status = models.CharField(
        max_length=20, blank=True, null=True, db_index=True
    )
    live_stream_status_at = DateTimeField(blank=True, null=True)
    live_stream_thumbnail_image = models.BinaryField(
        blank=True,
        null=True,
        editable=True,
        help_text="Image to be used as thumbnail image on the YouTube platform",
    )

    class Meta:
        ordering = ("start", "title")
        verbose_name = "live stream event"

    def __str__(self):
        return self.title

    def _live_stream_season(self):
        return self.season

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:livestreamevent"

    def _get_url_args(self):
        return (self.season.competition_id, self.season_id, self.pk)

    def _get_url_names(self):
        # No per-object permissions view is routed for this model.
        return ["add", "edit", "delete"]

    @property
    def video_url(self):
        """Shareable link to the broadcast on the YouTube platform."""
        return f"https://youtu.be/{self.external_identifier}"

    def clean(self):
        errors = {}
        if self.start and self.stop and self.stop <= self.start:
            errors.setdefault("stop", []).append(
                _("The scheduled finish must be after the scheduled start.")
            )
        if self.stream_key_id and self.season_id:
            if self.stream_key.season_id != self.season_id:
                errors.setdefault("stream_key", []).append(
                    _("This stream key does not belong to this season.")
                )
        if errors:
            raise ValidationError(errors)

    def get_thumbnail_media_upload(self) -> MediaUpload | None:
        """
        Get a MediaMemoryUpload instance for this event's thumbnail.
        Falls back to season thumbnail if the event has no specific thumbnail.

        Returns:
            MediaMemoryUpload or None if no thumbnail is available
        """
        return thumbnail_media_upload(
            self.live_stream_thumbnail_image,
            self.season.live_stream_thumbnail_image,
        )

    def live_stream_thumbnail_response(self, width=None, height=None) -> HttpResponse:
        """
        Get HttpResponse for this event's thumbnail image.
        Falls back to season thumbnail if the event has no specific thumbnail.

        Args:
            width (int, optional): Maximum width for resizing
            height (int, optional): Maximum height for resizing

        Returns:
            HttpResponse: Image response with appropriate headers

        Raises:
            Http404: If no thumbnail is available or processing fails
        """
        return create_thumbnail_response(
            self.live_stream_thumbnail_image or self.season.live_stream_thumbnail_image,
            width,
            height,
        )


class MatchScoreSheet(AdminUrlMixin, models.Model):
    uuid = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    match = models.ForeignKey(Match, related_name="scoresheets", on_delete=CASCADE)
    image = CloudinaryField(verbose_name=_("Image"))

    class Meta:
        # Nothing records when a score sheet was uploaded; the key settles the
        # order all the same.
        ordering = ("pk",)

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:division:stage:match:matchscoresheet"

    def _get_url_args(self):
        return (
            self.match.stage.division.season.competition_id,
            self.match.stage.division.season_id,
            self.match.stage.division_id,
            self.match.stage_id,
            self.match_id,
            self.pk,
        )

    def __str__(self):
        return gettext("Score sheet for %(match)s") % {"match": self.match}


class MatchEvent(AdminUrlMixin, models.Model):
    """
    Something that happened in a match, as it was recorded: the start, a
    score, a dismissal. Nothing is edited or deleted to put a mistake right:
    a correction is a new event that reverses it (``reverses``), and the live
    events (``MatchEventQuerySet.live``) are those that stand.

    The match's progress scores are a running total of its live score events
    (see ``Match.record_event``), so the scoreboards need not add them up.
    """

    class Kind(models.TextChoices):
        START = "start", _("Start")
        SCORE = "score", _("Score")
        DISMISSAL = "dismissal", _("Dismissal")
        CORRECTION = "correction", _("Correction")

    class Side(models.TextChoices):
        HOME = "home", _("Home")
        AWAY = "away", _("Away")

    match = ForeignKey(Match, related_name="events", on_delete=CASCADE)
    kind = models.CharField(_("Kind"), max_length=10, choices=Kind.choices)
    side = models.CharField(_("Team"), max_length=4, choices=Side.choices, blank=True)
    points = models.PositiveSmallIntegerField(_("Points"), default=0)
    # Not in the admin's hierarchy of a person or a user: a relation the admin
    # would follow needs related_name="+".
    player = ForeignKey(
        Person,
        blank=True,
        null=True,
        related_name="+",
        label_from_instance="get_full_name",
        on_delete=SET_NULL,
        verbose_name=_("Player"),
    )
    recorded_by = ForeignKey(
        settings.AUTH_USER_MODEL,
        blank=True,
        null=True,
        editable=False,
        related_name="+",
        on_delete=SET_NULL,
    )
    recorded_at = DateTimeField(default=timezone.now, editable=False)
    # Where the scoreboard clock was: the period being played and the seconds
    # left of it. Empty for a match with no clock, or out of a period.
    period = models.PositiveSmallIntegerField(blank=True, null=True, editable=False)
    remaining = models.PositiveIntegerField(blank=True, null=True, editable=False)
    reverses = OneToOneField(
        "self",
        blank=True,
        null=True,
        editable=False,
        related_name="+",
        on_delete=CASCADE,
    )

    objects = MatchEventQuerySet.as_manager()

    class Meta:
        ordering = ("recorded_at", "pk")
        verbose_name = _("match event")
        verbose_name_plural = _("match events")
        constraints = [
            CheckConstraint(
                condition=Q(kind="correction", reverses__isnull=False)
                | (~Q(kind="correction") & Q(reverses__isnull=True)),
                name="competition_matchevent_correction_reverses",
            ),
        ]

    def _get_admin_namespace(self):
        return "admin:fixja:competition:season:division:stage:match:matchevent"

    def _get_url_args(self):
        return (
            self.match.stage.division.season.competition_id,
            self.match.stage.division.season_id,
            self.match.stage.division_id,
            self.match.stage_id,
            self.match_id,
            self.pk,
        )

    def _get_url_names(self):
        # The log is the record: an event is corrected, never deleted.
        return ["add", "edit", "reverse"]

    def __str__(self):
        team = self.team
        if team is None:
            return str(self.get_kind_display())
        return f"{self.get_kind_display()} · {team}"

    @property
    def team(self):
        """The side's team, or ``None`` for an event of neither side."""
        if not self.side:
            return None
        return getattr(self.match, f"get_{self.side}_team_plain")()

    @staticmethod
    def reversed_expression():
        """Whether an event has been reversed, as an annotation (``reversed``)."""
        return Exists(MatchEvent.objects.filter(reverses=OuterRef("pk")))

    @property
    def is_reversed(self):
        if hasattr(self, "reversed"):
            return self.reversed
        return MatchEvent.objects.filter(reverses=self).exists()

    @property
    def clock(self):
        """Where the clock was, as a countdown reads: ``12:34``."""
        if self.remaining is None:
            return ""
        minutes, seconds = divmod(self.remaining, 60)
        return f"{minutes:02d}:{seconds:02d}"

    @staticmethod
    def clock_fields(moment):
        """The period and seconds left of ``moment``, when it is in a period."""
        if moment is None or moment.kind != "period":
            return {"period": None, "remaining": None}
        return {"period": moment.period, "remaining": moment.remaining}


class ScorerPress(models.Model):
    """
    A press of a button on a scorer's page, by the id the browser gave it.
    The page keeps each press until the server confirms its id, and may send
    it again, so a press is acted on once and its answer kept here (see
    ``compops.presses``).

    No link has a database constraint. A process on the release before this
    table does not know of it, and could otherwise not delete a match, its
    events or a user that a press names while a deploy or a rollback has the
    two running together. Such a delete leaves a link to nothing behind.
    """

    class Kind(models.TextChoices):
        SCORE = "score", _("Score")
        UNDO = "undo", _("Score taken off")
        START = "start", _("Clock start")
        PLAYER = "player", _("Player named")

    class Outcome(models.TextChoices):
        RECORDED = "recorded", _("Recorded")
        #: What it asks for was so already: a clock running, a score taken off.
        UNCHANGED = "unchanged", _("Nothing to change")
        REFUSED = "refused", _("Refused")

    class Refusal(models.TextChoices):
        """Why a press was refused, in the words the scorer reads."""

        INVALID = "invalid", _("This press could not be read.")
        ID_USED = "id-used", _("This press was sent by someone else or elsewhere.")
        UNKNOWN_SCORE = "unknown-score", _("There is no such score in this match.")
        UNNAMED_SCORE = "unnamed-score", _("This press does not say which score.")
        NOT_LATEST = "not-latest", _("This is no longer the team's latest score.")
        NOT_A_PLAYER = "not-a-player", _("This person does not play for that team.")

    id = models.UUIDField(primary_key=True, editable=False)
    match = ForeignKey(Match, related_name="+", on_delete=CASCADE, db_constraint=False)
    user = ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        related_name="+",
        on_delete=SET_NULL,
        db_constraint=False,
    )
    #: The browser it was made in: a random id that the browser keeps.
    device = models.CharField(max_length=64)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    made_at = DateTimeField()
    received_at = DateTimeField()
    outcome = models.CharField(max_length=10, choices=Outcome.choices)
    refusal = models.CharField(max_length=20, choices=Refusal.choices, blank=True)
    #: The event it made; for a player named, the score that was named.
    event = ForeignKey(
        MatchEvent,
        null=True,
        related_name="+",
        on_delete=SET_NULL,
        db_constraint=False,
    )

    class Meta:
        ordering = ("received_at", "made_at", "pk")
        verbose_name = _("scorer press")
        verbose_name_plural = _("scorer presses")

    def __str__(self):
        return f"{self.get_kind_display()} · {self.get_outcome_display()}"


class MatchStatisticBase(models.Model):
    match = ForeignKey("Match", related_name="statistics", on_delete=PROTECT)
    player = ForeignKey("Person", related_name="statistics", on_delete=PROTECT)
    # Zero is a shirt number in some sports; only a negative one is refused.
    number = models.IntegerField(
        blank=True, null=True, validators=[validators.MinValueValidator(0)]
    )

    def team(self):
        if self.match.home_team.people.filter(person=self.player):
            team = self.match.home_team
        elif self.match.away_team.people.filter(person=self.player):
            team = self.match.away_team
        else:
            team = None
        return team

    class Meta:
        abstract = True
        ordering = ("match", "number")
        get_latest_by = "match"


class SimpleScoreMatchStatistic(MatchStatisticBase):
    played = models.SmallIntegerField(
        default=0,
        blank=True,
        validators=[
            validators.MinValueValidator(0),
            validators.MaxValueValidator(1),
        ],
    )
    points = models.SmallIntegerField(_("Points"), blank=True, null=True)
    mvp = models.SmallIntegerField(_("MVP"), blank=True, null=True)

    objects = StatisticQuerySet.as_manager()

    def clean(self):
        errors = {}

        if not self.played and self.points:
            errors["points"] = _("A person who did not play cannot score points.")

        if not self.played and self.mvp:
            errors["mvp"] = _("A person who did not play cannot earn MVP points.")

        # Zero is a shirt number; only none at all is missing.
        if self.played and self.number is None:
            errors["number"] = _("A person who played must have a shirt number.")

        if errors:
            raise ValidationError(errors)

    def __repr__(self):
        return (
            f"<Stat #{self.pk}: {self.match}, {self.player}, "
            f"number={self.number}, played={self.played}>"
        )
