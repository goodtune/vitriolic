import collections
import datetime
import json
import logging

import magic
from dateutil.parser import parse
from dateutil.rrule import DAILY, WEEKLY
from django import forms
from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.forms import array as PGA
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Q
from django.forms.formsets import (
    DELETION_FIELD_NAME,
    INITIAL_FORM_COUNT,
    MAX_NUM_FORM_COUNT,
    TOTAL_FORM_COUNT,
    ManagementForm,
    formset_factory,
)
from django.forms.models import (
    BaseInlineFormSet,
    BaseModelFormSet,
    _get_foreign_key,
    inlineformset_factory,
    modelformset_factory,
)
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _, ngettext
from modelforms.forms import ModelForm
from pyparsing import ParseException

from touchtechnology.admin.sites import site as admin_site
from touchtechnology.common.forms.fields import (
    ModelChoiceField,
    ModelMultipleChoiceField,
)
from touchtechnology.common.forms.mixins import (
    BootstrapFormControlMixin,
    SuperUserSlugMixin,
    UserMixin,
)
from touchtechnology.common.forms.widgets import (
    SelectDateTimeWidget as SelectDateTimeWidgetBase,
)
from touchtechnology.content.forms import PlaceholderConfigurationBase
from tournamentcontrol.competition.calc import BonusPointCalculator, Calculator
from tournamentcontrol.competition.compops.scoreboard import (
    check_template as check_scoreboard_template,
)
from tournamentcontrol.competition.draw.algorithms import seeded_tournament
from tournamentcontrol.competition.draw.builders import build
from tournamentcontrol.competition.draw.generators import DrawGenerator
from tournamentcontrol.competition.draw.schemas import DivisionStructure
from tournamentcontrol.competition.draw.services import (
    draw_generator,
    draw_target_team_count,
    generate_stage_draw,
    suitable_draw_formats,
)
from tournamentcontrol.competition.fields import URLField
from tournamentcontrol.competition.models import (
    ByeTeam,
    Club,
    ClubAssociation,
    ClubRole,
    Competition,
    Division,
    DivisionExclusionDate,
    DrawFormat,
    Ground,
    LadderEntry,
    LiveStreamEvent,
    LiveStreamKey,
    Match,
    MatchEvent,
    Person,
    Place,
    Season,
    SeasonAssociation,
    SeasonExclusionDate,
    SimpleScoreMatchStatistic,
    Stage,
    StageGroup,
    Team,
    TeamAssociation,
    TeamRole,
    UndecidedTeam,
    Venue,
    stage_group_position_re,
)
from tournamentcontrol.competition.signals.custom import (
    score_updated,
    statistics_updated,
)
from tournamentcontrol.competition.upstream import (
    UpstreamURLError,
    get_backend_for_url,
)
from tournamentcontrol.competition.utils import (
    FauxQueryset,
    create_thumbnail_preview,
    first_stage_position_error,
    first_stage_position_message,
    fit_youtube_thumbnail,
    legitimate_bye_match,
    match_unplayed,
    time_choice,
    zero_position_error,
)

logger = logging.getLogger(__name__)

EMPTY = [("", "---")]
SCORE_FIELDS = set(["home_team_score", "away_team_score"])

valid_ladder_identifiers = collections.OrderedDict(
    (
        ("win", "Win"),
        ("draw", "Draw"),
        ("loss", "Loss"),
        ("bye", "Bye"),
        ("forfeit_for", "Win by forfeit"),
        ("forfeit_against", "Loss by forfeit"),
        # Other potential identifiers, but they don't really make sense as
        # variables for use in generating a ladder formula.
        #
        # 'score_for', 'score_against', 'played'
    )
)

# Every identifier that a bonus points formula may refer to. These are the
# LadderEntry fields set by the match signal handler, plus the ``diff`` and
# ``margin`` values which are populated there to mirror the annotations in
# ``LadderEntryQuerySet._all``. The points formula is restricted to
# ``valid_ladder_identifiers``: its form field is a set of coefficients, one
# per identifier, and anything else would be dropped when the division is next
# edited.
bonus_points_formula_identifiers = frozenset(
    (
        "played",
        "win",
        "draw",
        "loss",
        "bye",
        "forfeit_for",
        "forfeit_against",
        "score_for",
        "score_against",
        "diff",
        "margin",
    )
)


def ladder_points_widget(name, **attrs):
    defaults = {"placeholder": valid_ladder_identifiers[name].lower()}
    defaults.update(attrs)
    return forms.TextInput(attrs=defaults)


class LadderPointsWidget(forms.MultiWidget):
    def __init__(self, attrs=None):
        self.attrs = attrs or {}

        widgets = tuple(
            [ladder_points_widget(n, **self.attrs) for n in valid_ladder_identifiers]
        )
        super().__init__(widgets, attrs)

    def decompress(self, value):
        if not value:
            return ""
        values = []
        for i in valid_ladder_identifiers:
            ladder_entry = LadderEntry(**{i: 1})
            calc = Calculator(ladder_entry)
            calc.parse(value)
            values.append(calc.evaluate() or None)
        return values

    def format_output(self, rendered_widgets):
        output = ""
        for label, widget in zip(valid_ladder_identifiers.values(), rendered_widgets):
            output += f"""
                <div class="field_wrapper">
                    <label class="field_name">{label}</label>
                    <div class="field text_input short">
                        {widget}
                    </div>
                </div>
            """
        return output


class MatchPlayedWidget(forms.widgets.Select):
    """
    Custom widget to show a Yes/No choice field for whether a player
    took part in a match or not.

    Based on django.forms.widget.NullBooleanSelect
    """

    def __init__(self, attrs=None):
        choices = (("1", _("Yes")), ("0", _("No")))
        super().__init__(attrs, choices)

    def value_from_datadict(self, data, files, name):
        value = data.get(name, None)
        return {"1": 1, "0": 0, True: 1, False: 0, "True": 1, "False": 0}.get(
            value, None
        )


class LadderPointsField(forms.MultiValueField):
    def __init__(self, max_length=None, *args, **kwargs):
        fields = tuple(
            map(
                lambda field: forms.IntegerField(required=False, initial=0),
                valid_ladder_identifiers,
            )
        )
        kwargs["widget"] = LadderPointsWidget()
        super().__init__(fields, *args, **kwargs)

    def compress(self, data_list):
        parts = [
            f"{points}*{identifier}"
            for points, identifier in zip(data_list, valid_ladder_identifiers)
            if points
        ]
        return " + ".join(parts)


class SelectDateTimeWidget(SelectDateTimeWidgetBase):
    def decompress(self, value):
        """
        Value is serialized as string, so we use the dateutil.parser
        functionality to restore it to primitive datetime instance before then
        calling the parent class decompress function.
        """
        if value:
            value = parse(value)
        return super().decompress(value)


class ThumbnailImageWidget(forms.ClearableFileInput):
    """
    Widget for handling binary image data uploads with integrated preview support.
    """

    @property
    def template_name(self):
        return (
            f"tournamentcontrol/competition/widgets/{admin_site.shell.name}/"
            "thumbnail_image_widget.html"
        )

    def format_value(self, value):
        # For binary data, we need to indicate that there's an existing image
        # but we can't display the raw bytes
        if value:
            return "Current thumbnail"
        return None

    def get_context(self, name, value, attrs):
        """Add thumbnail-specific context to the template."""
        context = super().get_context(name, value, attrs)

        # Add clear checkbox information for ClearableFileInput functionality
        if value:
            context["widget"]["clear_checkbox_name"] = self.clear_checkbox_name(name)
            context["widget"]["clear_checkbox_id"] = self.clear_checkbox_id(name)

            try:
                # Detect MIME type and size
                mime_type = magic.from_buffer(value, mime=True)

                context["mime_type"] = mime_type
                context["file_size_bytes"] = len(value)

                # Create downscaled preview using PIL - works for any size image
                preview_result = create_thumbnail_preview(value)
                if preview_result.image_data:
                    context["preview_data_url"] = preview_result.to_data_url()
                    # Use detected MIME type from magic if PIL couldn't determine it
                    if (
                        preview_result.original_mime_type
                        and preview_result.original_mime_type != "image/jpeg"
                    ):
                        context["mime_type"] = preview_result.original_mime_type
                else:
                    context["preview_failed"] = True

            except Exception:
                # Fallback if magic detection fails
                context["file_size_bytes"] = len(value)

                # Try to create preview anyway with PIL
                preview_result = create_thumbnail_preview(value)
                if preview_result.image_data:
                    context["preview_data_url"] = preview_result.to_data_url()
                else:
                    context["preview_failed"] = True

        return context

    def value_from_datadict(self, data, files, name):
        # Get the uploaded file (if any)
        upload = super().value_from_datadict(data, files, name)

        # Check if user clicked "Clear" checkbox
        if self.clear_checkbox_name(name) in data:
            return False  # Signal to clear the field

        return upload

    def use_required_attribute(self, initial):
        return False  # Never make this required in HTML since we handle binary data


class ThumbnailImageField(forms.FileField):
    """
    Custom field for handling thumbnail image uploads that works directly with BinaryField.

    This field accepts image file uploads and converts them to binary data.
    It also properly handles clearing existing binary data.
    """

    widget = ThumbnailImageWidget

    def __init__(self, *args, **kwargs):
        kwargs.setdefault(
            "help_text",
            "Upload an image to use as the thumbnail on YouTube. Supported formats: "
            "JPEG, PNG, GIF. An image over 2 MB is resized to fit 1280×720 and "
            "saved as a JPEG.",
        )
        kwargs.setdefault("required", False)
        super().__init__(*args, **kwargs)

    def to_python(self, data):
        if not data:
            return None

        # Handle file upload data
        if hasattr(data, "read"):
            # Check if it's an image
            if hasattr(data, "content_type") and data.content_type:
                if not data.content_type.startswith("image/"):
                    raise forms.ValidationError("Please upload an image file.")

            data.seek(0)  # Ensure we're at the start of the file
            binary_data = data.read()

            # Validate file size (5MB limit for thumbnails)
            max_size = 5 * 1024 * 1024  # 5MB
            if len(binary_data) > max_size:
                raise forms.ValidationError(
                    f"Image file too large. Maximum size is {max_size // (1024 * 1024)}MB."
                )

            # YouTube takes at most 2 MB, so a larger image is stored already
            # scaled down and encoded again as JPEG.
            fitted = fit_youtube_thumbnail(binary_data)
            if fitted is None:
                raise forms.ValidationError(
                    "This file is over the 2 MB that YouTube accepts and could "
                    "not be resized. Upload a JPEG, PNG or GIF image."
                )
            return fitted

        return super().to_python(data)

    def has_changed(self, initial, data):
        """
        Return True if data differs from initial.
        For binary fields, we consider it changed if a new file is uploaded or cleared.
        """
        if data is False:  # Clear was requested
            return bool(initial)
        if hasattr(data, "read"):  # New file uploaded
            return True
        return False


class SeasonTimezoneDateTimeWidget(forms.MultiWidget):
    """
    Date and time entry using individual component selects.

    The date components render on one line and the time components on the
    next. There is deliberately no timezone component — values are
    interpreted in the timezone assigned to the widget (the season's
    timezone).
    """

    @property
    def template_name(self):
        return (
            f"tournamentcontrol/competition/widgets/{admin_site.shell.name}/"
            "season_timezone_datetime_widget.html"
        )

    def __init__(self, attrs=None):
        this_year = datetime.date.today().year
        widgets = (
            forms.SelectDateWidget(
                attrs=attrs, years=range(this_year - 5, this_year + 5)
            ),
            forms.Select(attrs=attrs, choices=[(h, f"{h:02d}") for h in range(24)]),
            forms.Select(attrs=attrs, choices=[(m, f"{m:02d}") for m in range(60)]),
        )
        super().__init__(widgets, attrs)
        self.timezone = None

    def decompress(self, value):
        if value:
            if self.timezone is not None:
                value = value.astimezone(self.timezone)
            return [value.date(), value.hour, value.minute]
        return [None, None, None]


class SeasonTimezoneDateTimeField(forms.MultiValueField):
    """
    Date and time entry in the timezone of the season.

    The timezone select is deliberately omitted — for practical purposes an
    adhoc live stream event is always expressed in the timezone of the
    season it belongs to, so it is implied rather than asked for.
    """

    widget = SeasonTimezoneDateTimeWidget

    def __init__(self, **kwargs):
        fields = (
            forms.DateField(),
            forms.TypedChoiceField(
                coerce=int, choices=[(h, f"{h:02d}") for h in range(24)]
            ),
            forms.TypedChoiceField(
                coerce=int, choices=[(m, f"{m:02d}") for m in range(60)]
            ),
        )
        super().__init__(fields, **kwargs)
        self._timezone = None

    @property
    def timezone(self):
        return self._timezone

    @timezone.setter
    def timezone(self, value):
        self._timezone = value
        self.widget.timezone = value

    def compress(self, data_list):
        if data_list:
            value = datetime.datetime.combine(
                data_list[0], datetime.time(data_list[1], data_list[2])
            )
            return timezone.make_aware(value, self.timezone)
        return None


class ConstructFormMixin:
    """
    When a custom FormSet requires the ability to pass keyword arguments to a
    child form, we can simply define the ``get_defaults`` method to return a
    dictionary to be passed through to the form constructor.
    """

    def get_defaults(self):
        return {}

    def _construct_form(self, i, **kwargs):
        defaults = self.get_defaults()
        defaults.update(kwargs)
        return super()._construct_form(i, **defaults)

    @property
    def empty_form(self):
        defaults = self.get_defaults()
        form = self.form(
            auto_id=self.auto_id,
            prefix=self.add_prefix("__prefix__"),
            empty_permitted=True,
            use_required_attribute=False,
            **defaults,
        )
        self.add_fields(form, None)
        return form


class ConfigurationForm(PlaceholderConfigurationBase):
    """
    Configuration of the specific division is performed by slug rather than
    primary key so that we can simply pass through fake url components to our
    underlying views.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        competitions = Competition.objects.values_list("slug", "title")
        self.fields["competition"] = forms.ChoiceField(
            choices=EMPTY + list(competitions), required=False, label=_("Competition")
        )
        self.fields["competition"].widget.attrs.update({"class": "form-control"})

        seasons = Season.objects.values_list("slug", "title").distinct()
        self.fields["season"] = forms.ChoiceField(
            choices=EMPTY + list(seasons), required=False, label=_("Season")
        )
        self.fields["season"].widget.attrs.update({"class": "form-control"})

    def clean_season(self):
        competition_slug = self.cleaned_data.get("competition")
        season_slug = self.cleaned_data.get("season")
        if season_slug and not competition_slug:
            raise forms.ValidationError(
                _("You can't select a season without a competition.")
            )
        elif (
            season_slug
            and not Season.objects.filter(
                competition__slug=competition_slug, slug=season_slug
            ).exists()
        ):
            raise forms.ValidationError(_("Invalid season for this competition."))
        return season_slug


class MultiConfigurationForm(PlaceholderConfigurationBase):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        competitions = Competition.objects.values_list("slug", "title")
        self.fields["competition"] = forms.MultipleChoiceField(
            choices=list(competitions),
            required=True,
            label=_("Competition"),
            widget=forms.CheckboxSelectMultiple,
        )


class ClubEditForm(BootstrapFormControlMixin, ModelForm):
    class Meta:
        model = Club
        fields = (
            "title",
            "short_title",
            "abbreviation",
            "email",
            "website",
            "twitter",
            "facebook",
            "youtube",
            "primary",
            "primary_position",
            "status",
            "slug",
            "slug_locked",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The primary contact is one of the club's own people. Left alone the
        # field offers every person on the site, which is thousands of options
        # to query, label and render on each visit to a club. The current
        # primary stays on offer so that the form never rejects a club as it
        # already stands.
        queryset = Person.objects.none()
        if self.instance.pk:
            queryset = Person.objects.filter(
                Q(club=self.instance) | Q(pk=self.instance.primary_id)
            )
        self.fields["primary"].queryset = queryset


class PersonEditForm(BootstrapFormControlMixin, ModelForm):
    uuid = forms.UUIDField(
        label=_("UUID"),
        disabled=True,
        required=False,
        help_text=_(
            "Identifies this person to other systems, which link their own "
            "records of them to it."
        ),
    )

    class Meta:
        model = Person
        fields = (
            "first_name",
            "last_name",
            "email",
            "user",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A person has no identifier to show until they are saved: an unsaved
        # instance's default is not the one the saved record will have.
        if self.instance._state.adding:
            del self.fields["uuid"]
        else:
            self.fields["uuid"].initial = self.instance.pk


class PersonMergeForm(PersonEditForm):
    merge = ModelMultipleChoiceField(
        label=_("Duplicates"),
        queryset=Person.objects.all(),
        label_from_instance="get_full_name",
        widget=forms.SelectMultiple,
        help_text=_(
            "Select the duplicate members that are to be merged "
            "into this retained record."
        ),
    )
    keep_old = forms.TypedChoiceField(
        choices=(("true", "Yes"), ("false", "No")), coerce=json.loads, initial="false"
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["merge"].queryset = self.instance.club.members.exclude(
            pk=self.instance.pk
        )

    def save(self, *args, **kwargs):
        from tournamentcontrol.competition.merge import merge_model_objects

        keep = super().save(*args, **kwargs)
        return merge_model_objects(
            keep, list(self.cleaned_data["merge"]), self.cleaned_data["keep_old"]
        )


class UpstreamTitleMixin:
    """
    Surface the upstream name of a record which mirrors one on a provider,
    and let an administrator choose between it and a local name.

    The provider is authoritative for the draw and results but its naming is
    often unwieldy, so the ``title`` of a linked division or team may be
    changed here; the synchronisation will then leave it alone. See
    :class:`~tournamentcontrol.competition.models.UpstreamMixin`.

    Saving the form reconciles the record with the name the provider
    currently publishes, which is shown on the form: an upstream rename is
    reported by each synchronisation until then, and is not reported again
    afterwards. Ticking *Use the <provider> name* discards the local name,
    after which upstream renames are applied automatically again.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Whether the provider has renamed the record since it was last
        # reconciled, noted before ``_post_clean`` acknowledges it.
        self.upstream_unacknowledged = self.instance.upstream_title_changed
        if not self.instance.upstream_reconciled:
            return
        backend = self.instance.upstream_backend
        provider_name = backend.name if backend else _("The upstream provider")
        remote = self.instance.upstream_title
        if self.instance.upstream_title_changed:
            self.fields["title"].help_text = _(
                "%(provider)s has renamed this from “%(was)s” to “%(now)s”."
            ) % {
                "provider": provider_name,
                "was": self.instance.upstream_title_synced,
                "now": remote,
            }
        else:
            self.fields["title"].help_text = _("%(provider)s calls this “%(now)s”.") % {
                "provider": provider_name,
                "now": remote,
            }
        if self.instance.title != remote:
            self.fields["upstream_title_reset"] = forms.BooleanField(
                required=False,
                label=_("Use the %(provider)s name") % {"provider": provider_name},
                help_text=_(
                    "Replace the name above with “%(now)s” and follow any "
                    "future %(provider)s renames."
                )
                % {"now": remote, "provider": provider_name},
            )
            # Beside the name it replaces, rather than at the end of a long
            # form where it reads as unrelated.
            order = list(self.fields)
            order.remove("upstream_title_reset")
            order.insert(order.index("title") + 1, "upstream_title_reset")
            self.order_fields(order)

    def has_changed(self):
        # Acknowledging an upstream rename is itself a change worth saving,
        # even when no field on the form was edited -- the admin skips the
        # save entirely for a form which reports no change.
        return super().has_changed() or self.upstream_unacknowledged

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("upstream_title_reset"):
            cleaned_data["title"] = self.instance.upstream_title
        return cleaned_data

    def _post_clean(self):
        super()._post_clean()
        # Whatever name was chosen, it was chosen against the remote name
        # the form displayed; record that so the synchronisation does not
        # keep reporting a rename which has been seen and dealt with.
        if self.instance.upstream_id:
            self.instance.upstream_title_synced = self.instance.upstream_title


class ScoreboardTemplateMixin:
    """
    A form with ``scoreboard_template`` and ``overlay_template``: a whole
    page, written here, to draw the scoreboards of a competition, season,
    division or stage with, and a whole frame to lay over their live streams.
    Each is tried out before it is saved (see ``scoreboard.check_template``),
    so a template that cannot draw a board never reaches a screen.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("scoreboard_template", "overlay_template"):
            field = self.fields.get(name)
            if field is not None:
                field.widget.attrs.update(
                    {"rows": 12, "spellcheck": "false", "class": "scoreboard-template"}
                )

    def clean_scoreboard_template(self):
        source = self.cleaned_data.get("scoreboard_template") or ""
        problem = check_scoreboard_template(source)
        if problem:
            raise forms.ValidationError(problem)
        return source

    def clean_overlay_template(self):
        source = self.cleaned_data.get("overlay_template") or ""
        problem = check_scoreboard_template(source, "overlay")
        if problem:
            raise forms.ValidationError(problem)
        return source


class CompetitionForm(ScoreboardTemplateMixin, SuperUserSlugMixin, ModelForm):
    class Meta:
        model = Competition
        fields = (
            "title",
            "short_title",
            "enabled",
            "copy",
            "scoreboard_template",
            "overlay_template",
            "slug",
            "slug_locked",
            "clubs",
            "upstream_url",
        )
        labels = {
            "copy": _("Description"),
        }

    def clean_upstream_url(self):
        url = self.cleaned_data.get("upstream_url")
        if not url:
            return url
        try:
            return get_backend_for_url(url).parse_competition_url(url)
        except UpstreamURLError as exc:
            raise forms.ValidationError(str(exc))


class SeasonForm(
    ScoreboardTemplateMixin, SuperUserSlugMixin, BootstrapFormControlMixin, ModelForm
):
    class Meta:
        model = Season
        fields = (
            "title",
            "short_title",
            "copy",
            "hashtag",
            "enabled",
            "live_stream",
            "live_stream_privacy",
            "live_stream_project_id",
            "live_stream_client_id",
            "live_stream_client_secret",
            "live_stream_thumbnail_image",
            "timezone",
            "start_date",
            "mode",
            "complete",
            "statistics",
            "mvp_results_public",
            "enable_experimental_views",
            "upstream_url",
            "scoreboard_template",
            "overlay_template",
            "slug",
            "slug_locked",
        )
        labels = {
            "copy": _("Notes (Public)"),
            "live_stream_project_id": _("Project ID"),
            "live_stream_client_id": _("Client ID"),
            "live_stream_thumbnail_image": _("Video Thumbnail"),
        }
        help_texts = {
            "copy": _("Optional. Will be displayed in the front end if provided."),
        }
        field_classes = {
            "live_stream_thumbnail_image": ThumbnailImageField,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["live_stream_client_secret"] = forms.CharField(
            label=_("Client Secret"),
            widget=forms.PasswordInput,
            help_text=_("Leave this blank to retain the previously set value."),
            required=False,
        )
        self.fields["live_stream_client_secret"].widget.attrs["class"] = "form-control"
        self.fields["live_stream_client_secret"].widget.attrs["placeholder"] = "*" * 10

    def clean_upstream_url(self):
        url = self.cleaned_data.get("upstream_url")
        if not url:
            return url
        competition_url = self.instance.competition.upstream_url
        if not competition_url:
            raise forms.ValidationError(
                _("Set the upstream URL on the competition first.")
            )
        try:
            backend = get_backend_for_url(competition_url)
            if not backend.matches(url):
                raise UpstreamURLError(
                    _("Enter a URL on %(provider)s, the competition's provider.")
                    % {"provider": backend.name}
                )
            return backend.parse_season_url(url, competition_url)
        except UpstreamURLError as exc:
            raise forms.ValidationError(str(exc))

    def clean_live_stream_client_secret(self):
        project_id = self.cleaned_data.get("live_stream_project_id")
        client_id = self.cleaned_data.get("live_stream_client_id")
        data = self.cleaned_data.get("live_stream_client_secret")
        original = self.instance.live_stream_client_secret
        if not data and original and (project_id or client_id):
            return original
        return data


class VenueForm(SuperUserSlugMixin, ModelForm):
    class Meta:
        model = Venue
        fields = (
            "title",
            "short_title",
            "abbreviation",
            "timezone",
            "latlng",
            "scoreboard_auto_start",
            "slug",
            "slug_locked",
        )
        labels = {
            "latlng": _("Map"),
        }


class GroundForm(SuperUserSlugMixin, ModelForm):
    class Meta:
        model = Ground
        fields = (
            "title",
            "short_title",
            "abbreviation",
            "timezone",
            "latlng",
            "slug",
            "slug_locked",
            "live_stream",
        )
        labels = {
            "latlng": _("Map"),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.venue.season.live_stream:
            self.fields.pop("live_stream")


BaseGroundFormSet = inlineformset_factory(
    Venue, Ground, fk_name="venue", fields=("title", "abbreviation"), extra=0
)


class GroundFormSet(BaseGroundFormSet):
    def _construct_form(self, i, **kwargs):
        if i >= self.initial_form_count():
            kwargs["instance"] = self.model(order=i + 1)
        return super()._construct_form(i, **kwargs)


class DivisionForm(
    ScoreboardTemplateMixin, UpstreamTitleMixin, SuperUserSlugMixin, ModelForm
):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.season.mode != DAILY:
            self.fields.pop("games_per_day", None)
        elif self.instance.upstream_id:
            # The draw of a synchronised division comes from its provider,
            # and the synchronisation never sets this draw-only setting, so
            # it is not required to edit the division (#701).
            self.fields["games_per_day"].required = False

    # Left empty on a synchronised division (where it is optional), the
    # draw-only setting stays as the division has it.
    def clean_games_per_day(self):
        value = self.cleaned_data.get("games_per_day")
        return self.instance.games_per_day if value is None else value

    # The timing of a match is optional to send. Left out or left empty, it
    # stays as the division has it, which for a new division is the default.
    def clean_periods(self):
        value = self.cleaned_data.get("periods")
        return self.instance.periods if value is None else value

    def clean_break_minutes(self):
        value = self.cleaned_data.get("break_minutes")
        return self.instance.break_minutes if value is None else value

    class Meta:
        model = Division
        fields = (
            "title",
            "short_title",
            "copy",
            "draft",
            "color",
            "points_formula",
            "bonus_points_formula",
            "games_per_day",
            "forfeit_for_score",
            "forfeit_against_score",
            "include_forfeits_in_played",
            "periods",
            "period_minutes",
            "break_minutes",
            "half_time_minutes",
            "period_name",
            "scoreboard_template",
            "overlay_template",
            "slug",
            "slug_locked",
        )
        labels = {
            "copy": _("Notes (Public)"),
            "forfeit_for_score": _("Forfeit win score"),
            "forfeit_against_score": _("Forfeit loss score"),
            "include_forfeits_in_played": _("Add forfeits to played"),
        }
        help_texts = {
            "copy": _("Optional. Will be displayed in the front end if provided."),
        }
        widgets = {
            "bonus_points_formula": forms.TextInput,
            "color": forms.TextInput(attrs={"type": "color"}),
        }

    def _clean_formula(self, field_name, calculator_class, allowed):
        """
        Generic clean function for both the formula fields.

        As well as checking the syntax, make sure the formula only refers to
        the ``allowed`` identifiers, which will be available on a LadderEntry
        when the formula is evaluated; unknown identifiers would otherwise
        silently evaluate to 0.
        """
        fake = LadderEntry()
        formula = self.cleaned_data.get(field_name)
        parser = calculator_class(fake)
        try:
            parser.parse(formula)
        except ParseException:
            raise forms.ValidationError(_("Syntax of this points formula is invalid."))
        unknown = parser.identifiers() - allowed
        if unknown:
            raise forms.ValidationError(
                _("Unknown identifier(s) in this points formula: %(identifiers)s."),
                params={"identifiers": ", ".join(sorted(unknown))},
            )
        return formula

    def clean_points_formula(self):
        return self._clean_formula(
            "points_formula", Calculator, frozenset(valid_ladder_identifiers)
        )

    def clean_bonus_points_formula(self):
        return self._clean_formula(
            "bonus_points_formula",
            BonusPointCalculator,
            bonus_points_formula_identifiers,
        )


#: The most records a bulk create formset accepts at once.
BULK_CREATE_MAX = 50


class BulkCreateFormSet(BaseModelFormSet):
    """
    Create several new records under one ``parent`` at once, such as the
    divisions of a season or the teams of a division.

    None of the parent's existing records are shown. Each row is a new
    record of the parent, ordered after the existing ones in the order the
    rows are filled in; rows left blank are ignored. Titles must be unique
    among the rows, as they must be among the parent's records.
    """

    def __init__(self, *args, parent, **kwargs):
        self.parent = parent
        self.fk = _get_foreign_key(type(parent), self.model)
        kwargs.setdefault("queryset", self.model._default_manager.none())
        super().__init__(*args, **kwargs)
        last = self.model._default_manager.filter(**{self.fk.name: parent}).aggregate(
            order=Max("order")
        )["order"]
        self.first_order = (last or 0) + 1

    def get_form_kwargs(self, index):
        kwargs = super().get_form_kwargs(index)
        kwargs["instance"] = self.model(
            order=self.first_order + (index or 0), **{self.fk.name: self.parent}
        )
        return kwargs

    def clean(self):
        super().clean()
        filled = [form for form in self.forms if form.has_changed()]
        if not filled:
            raise ValidationError(_("Fill in at least one row."), code="empty")
        rows = {}
        for form in filled:
            title = getattr(form, "cleaned_data", {}).get("title")
            if not title:
                continue
            if title in rows:
                form.add_error(
                    "title",
                    _("This title is already used in row %(row)d.")
                    % {"row": rows[title]},
                )
            else:
                rows[title] = self.forms.index(form) + 1

    def save_new_objects(self, commit=True):
        # Number the new records consecutively, whichever rows were filled.
        for order, form in enumerate(
            (form for form in self.extra_forms if form.has_changed()),
            self.first_order,
        ):
            form.instance.order = order
        return super().save_new_objects(commit)


def bulk_create_formset_factory(form, extra):
    """
    A ``BulkCreateFormSet`` of ``form`` showing ``extra`` blank rows (at
    most ``BULK_CREATE_MAX``).
    """
    return modelformset_factory(
        form._meta.model,
        form=form,
        formset=BulkCreateFormSet,
        extra=max(1, min(extra, BULK_CREATE_MAX)),
        max_num=BULK_CREATE_MAX,
        validate_max=True,
        can_delete=False,
    )


class DivisionBulkCreateForm(DivisionForm):
    """
    The fields of ``DivisionForm`` an administrator needs to fill in for each
    of several new divisions; the rest can be set on each division later.
    """

    class Meta(DivisionForm.Meta):
        fields = (
            "title",
            "short_title",
            "games_per_day",
            "forfeit_for_score",
            "forfeit_against_score",
            "draft",
        )


class StageForm(ScoreboardTemplateMixin, SuperUserSlugMixin, ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.order <= 1:
            self.fields.pop("follows")
        else:
            self_or_higher_order = Q(pk=self.instance.pk) | Q(
                order__gt=self.instance.order
            )
            self.fields["follows"].queryset = self.instance.division.stages.exclude(
                self_or_higher_order
            )
            self.fields["follows"].empty_label = _("Default")

    class Meta:
        model = Stage
        fields = (
            "title",
            "short_title",
            "follows",
            "keep_ladder",
            "scale_group_points",
            "carry_ladder",
            "keep_mvp",
            "periods",
            "period_minutes",
            "break_minutes",
            "half_time_minutes",
            "period_name",
            "color",
            "scoreboard_template",
            "overlay_template",
            "slug",
            "slug_locked",
        )
        widgets = {
            "color": forms.TextInput(attrs={"type": "color"}),
        }


class StageGroupForm(SuperUserSlugMixin, ModelForm):
    teams = ModelMultipleChoiceField(queryset=None)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # build a queryset of teams in the division that are either assigned
        # to this pool or not assigned to any other pools in this stage
        other_pools = self.instance.stage.pools.exclude(pk=self.instance.pk)

        if not self.instance.pk:
            initial = queryset = Team.objects.none()
        elif self.instance.stage.order > 1 and not self.instance.teams.exists():
            self._undecided = True
            queryset = self.instance.stage.undecided_teams.of_our_own().exclude(
                stage_group__in=other_pools
            )
            initial = self.instance.undecided_teams.all()
        else:
            self._undecided = False
            queryset = self.instance.stage.division.teams.exclude(
                stage_group__in=other_pools
            )
            initial = self.instance.teams.all()

        if self.instance.pk and not self.instance.matches.exists():
            self.fields["teams"] = ModelMultipleChoiceField(
                queryset=queryset.order_by(*queryset.model._meta.ordering),
                initial=initial,
                required=False,
                label_from_instance="title",
                help_text=_(
                    "Teams can only belong to one pool per stage. Once "
                    "selected in any pool a team will no longer appear "
                    "for selection here."
                ),
            )
        else:
            self.fields.pop("teams", None)

    def save(self, *args, **kwargs):
        if self.instance.pk and "teams" in self.fields:
            if self._undecided:
                self.instance.undecided_teams.set(self.cleaned_data.get("teams"))
            else:
                self.instance.teams.set(self.cleaned_data.get("teams"))
        return super().save(*args, **kwargs)

    class Meta:
        model = StageGroup
        fields = (
            "title",
            "short_title",
            "carry_ladder",
            "teams",
            "slug",
            "slug_locked",
        )


class StageGroupFormSetForm(ModelForm):
    def __init__(self, stage, *args, **kwargs):
        super().__init__(*args, **kwargs)

    class Meta:
        model = StageGroup
        fields = ("title",)


BaseStageGroupFormSet = inlineformset_factory(
    Stage, StageGroup, form=StageGroupFormSetForm, extra=0
)


class StageGroupFormSet(ConstructFormMixin, BaseStageGroupFormSet):
    def __init__(self, stage, *args, **kwargs):
        self.stage = stage
        super().__init__(*args, **kwargs)

    def get_defaults(self):
        return {"stage": self.stage}

    def _construct_form(self, i, **kwargs):
        if i >= self.initial_form_count():
            kwargs["instance"] = self.model(stage=self.stage, order=i + 1)
        return super()._construct_form(i, **kwargs)


class UndecidedTeamForm(UserMixin, ModelForm):
    class Meta:
        model = UndecidedTeam
        fields = (
            "formula",
            "label",
        )
        help_texts = {
            "formula": _(
                "If left blank you will need to manually progress a team and "
                "the <em>label</em> below will be required for display in "
                "the draw."
            ),
            "label": _(
                "Required if formula is left blank. If formula is set this "
                "value will be ignored and not saved."
            ),
        }

    def clean_formula(self):
        formula = self.cleaned_data.get("formula").upper()
        if formula and not stage_group_position_re.fullmatch(formula):
            raise forms.ValidationError(_("This is not a valid team formula."))
        error = zero_position_error(formula) or first_stage_position_error(
            self.instance.stage, formula
        )
        if error:
            raise forms.ValidationError(error)
        return formula

    def clean(self):
        data = super().clean()
        if data.get("formula"):
            # The formula names the team, so the label is not saved.
            data["label"] = ""
        elif not self.has_error("formula") and not data.get("label"):
            # Only a formula that is blank, not one that was refused, needs a
            # label in its place.
            self.add_error(
                "label", _("You must specify a label when formula is blank.")
            )
        return data


class TeamForm(UpstreamTitleMixin, SuperUserSlugMixin, ModelForm):
    def __init__(self, division, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not division.season.competition.clubs.exists():
            self.fields.pop("club")
        else:
            self.fields["club"].queryset = division.season.competition.clubs
            self.fields["title"].required = False

        timeslot_fields = ("timeslots_after", "timeslots_before")

        # If the season has timeslot rules, substitute the default SelectTime
        # field for a drop-down list of timeslots.
        if self.instance.division.season.mode != WEEKLY:
            for field in timeslot_fields:
                self.fields.pop(field, None)
                setattr(self.instance, field, None)
        elif self.instance.division.season.timeslots.exists():
            timeslots = self.instance.division.season.get_timeslots()
            choices = [("", "")] + [time_choice(t) for t in timeslots]

            for field in timeslot_fields:
                self.fields[field] = forms.TimeField(
                    required=False,
                    widget=forms.Select,
                    label=self.fields[field].label,
                    help_text=self.fields[field].help_text,
                )
                self.fields[field].widget.attrs = {"class": "form-control"}
                self.fields[field].widget.choices = choices

                # Ensure that the currently set time is in the list if not in
                # the rruleset defined for the season.
                value = getattr(self.instance, field)
                if value:
                    initial = time_choice(value)
                    if initial not in choices:
                        self.fields[field].widget.choices.append(initial)
                        self.fields[field].widget.choices.sort()

        # Update the set of teams which we don't want this team to clash with
        # when allocating matches. Exclude self, and order by team name.
        queryset = self.fields["team_clashes"].queryset.filter(
            division__season=self.instance.division.season
        )
        # Also exclude teams in the same division, you have to play them so
        # this will result in a clash that time.
        queryset = queryset.exclude(division=self.instance.division)
        if self.instance.pk:
            queryset = queryset.exclude(pk=self.instance.pk)
        self.fields["team_clashes"].queryset = queryset.select_related(
            "division"
        ).order_by("title", "division")
        if not queryset.exists():
            self.fields.pop("team_clashes", None)

    class Meta:
        model = Team
        fields = (
            "club",
            "title",
            "short_title",
            "abbreviation",
            "copy",
            "names_locked",
            "slug",
            "slug_locked",
            "timeslots_after",
            "timeslots_before",
            "team_clashes",
        )
        labels = {
            "title": _("Name"),
            "short_title": _("Abbreviation"),
            "abbreviation": _("Scoreboard abbreviation"),
            "names_locked": _("Name is locked"),
            "copy": _("Notes (Public)"),
        }
        help_texts = {
            "copy": _("Optional. Will be displayed in the front end if provided."),
            "short_title": _(
                "The abbreviated version will be used in draws to save space."
            ),
        }

    class Media:
        js = ("tournamentcontrol/competition/js/team.js",)

    def clean_title(self):
        club = self.cleaned_data.get("club")
        title = self.cleaned_data.get("title")
        if not title:
            if club:
                return club.title
            raise forms.ValidationError(_("You must specify a name for this team."))
        return title


class TeamBulkCreateForm(BootstrapFormControlMixin, ModelForm):
    """
    The name of each of several new teams and, in a competition with clubs,
    its club (the name then defaults to the club's); the rest can be set on
    each team later.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        clubs = self.instance.division.season.competition.clubs.all()
        if clubs.exists():
            self.fields["club"].queryset = clubs
            self.fields["title"].required = False
        else:
            self.fields.pop("club")

    class Meta:
        model = Team
        # The club is cleaned first: an empty name defaults to the club's.
        fields = ("club", "title")
        labels = {"title": _("Name")}

    clean_title = TeamForm.clean_title


class DrawFormatForm(BootstrapFormControlMixin, ModelForm):
    def clean_text(self):
        text = self.cleaned_data.get("text").strip()
        try:
            DrawGenerator.validate(text)
        except ValueError as e:
            raise forms.ValidationError(str(e))
        return text

    class Meta:
        model = DrawFormat
        fields = ("name", "text", "teams", "is_final")


class BaseMatchFormMixin(BootstrapFormControlMixin):
    def __init__(self, timeslots=None, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Skip field customization if instance doesn't have a stage
        # (e.g., for empty forms)
        if not self.instance or self.instance.stage is None:
            return

        # set the queryset of the `home_team` and `away_team` fields
        team_ids = self.instance.stage.division.teams.values_list("id", flat=True)
        undecided_team_ids = (
            self.instance.stage.undecided_teams.of_our_own().values_list(
                "id", flat=True
            )
        )

        for prefix in ("home", "away"):
            for suffix, ids in (("", team_ids), ("_undecided", undecided_team_ids)):
                field = f"{prefix}_team{suffix}"
                if field in self.fields:
                    self.fields[field].queryset = self.fields[field].queryset.filter(
                        id__in=ids
                    )

        # If the season has timeslot rules, substitute the default SelectTime
        # field for a drop-down list of timeslots.
        if timeslots:
            if self.instance.home_team and self.instance.home_team.timeslots_after:
                timeslots = [
                    timeslot
                    for timeslot in timeslots
                    if timeslot >= self.instance.home_team.timeslots_after
                ]

            if self.instance.away_team and self.instance.away_team.timeslots_after:
                timeslots = [
                    timeslot
                    for timeslot in timeslots
                    if timeslot >= self.instance.away_team.timeslots_after
                ]

            if self.instance.home_team and self.instance.home_team.timeslots_before:
                timeslots = [
                    timeslot
                    for timeslot in timeslots
                    if timeslot <= self.instance.home_team.timeslots_before
                ]

            if self.instance.away_team and self.instance.away_team.timeslots_before:
                timeslots = [
                    timeslot
                    for timeslot in timeslots
                    if timeslot <= self.instance.away_team.timeslots_before
                ]

            choices = [("", "")] + [time_choice(timeslot) for timeslot in timeslots]

            # Ensure that the currently set time is in the list if not in the
            # rruleset defined for the season.
            if self.instance.time:
                initial = time_choice(self.instance.time)
                if initial not in choices:
                    choices.append(initial)
                choices.sort()

            # Only replace the widget if we were able to resolve at least 1
            # timeslot from the season -- otherwise it will be impossible for
            # the user to set a value at all.
            if timeslots and "time" in self.fields:  # Check if in higher up?
                self.fields["time"] = forms.TimeField(
                    required=False, widget=forms.Select
                )
                self.fields["time"].widget.choices = choices
                self.fields["time"].widget.attrs.setdefault("class", "form-control")


def _match_edit_form_formfield_callback(field, **kwargs):
    """
    Customise fields in the :class:`MatchEditForm`

    Set the size of the videos array with
    `settings.TOURNAMENTCONTROL_COMPETITION_VIDEOS_ARRAY_SIZE` (default is 5)
    """
    if isinstance(field, ArrayField):
        size = getattr(settings, "TOURNAMENTCONTROL_COMPETITION_VIDEOS_ARRAY_SIZE", 5)
        formfield = PGA.SplitArrayField(
            URLField(required=False),
            size,
            remove_trailing_nulls=True,
            required=False,
            label=_("Video URLs"),
            help_text=_(
                "You can provide up to %(size)d videos per match. "
                "YouTube and Vimeo links are supported."
            )
            % {
                "size": size,
            },
        )
        return formfield
    return field.formfield(**kwargs)


class MatchEditForm(BaseMatchFormMixin, ModelForm):
    """
    Use this form to make sure that the data validates:

     * that if the `stage_group` is set, it is a group of the `division`
     * that both the `home_team` and `away_team` are in the `division`
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Skip field customization if instance doesn't have a stage
        # (e.g., for empty forms)
        if not self.instance or not self.instance.stage:
            return

        # remove `live_stream_thumbnail_image` field if the season is not live streamed
        if not self.instance.stage.division.season.live_stream:
            self.fields.pop("live_stream_thumbnail_image", None)

        # restrict the list of referees to those registered this season
        if "referees" in self.fields:
            self.fields[
                "referees"
            ].queryset = self.instance.stage.division.season.referees.all()

        # remove `stage_group` field if the `division` has no children
        if not self.instance.stage.pools.exists():
            self.fields.pop("stage_group", None)
        elif "stage_group" in self.fields:
            self.fields["stage_group"].queryset = self.instance.stage.pools.all()

        # restrict the team choices if we have pools set
        if self.instance.stage_group:
            self.fields["home_team"].queryset = self.instance.stage_group.teams.all()
            self.fields["home_team"].empty_label = ""
            if self.instance.home_team:
                self.fields["home_team"].queryset |= Team.objects.filter(
                    pk=self.instance.home_team.pk
                )
            self.fields["away_team"].queryset = self.instance.stage_group.teams.all()
            self.fields["away_team"].empty_label = ""
            if self.instance.away_team:
                self.fields["away_team"].queryset |= Team.objects.filter(
                    pk=self.instance.away_team.pk
                )

        # remove team fields depending on if we are editing a match with known
        # teams, undecided teams, or teams that still need to be evaluated.
        undecided = self.instance.stage.undecided_teams.of_our_own().exists()

        if not self.instance.home_team and undecided:
            self.fields.pop("home_team", None)

        if not self.instance.home_team_undecided and not undecided:
            self.fields.pop("home_team_undecided", None)
            try:
                empty_label = self.instance.get_home_team()["title"]
            except TypeError:
                empty_label = "---"
            self.fields["home_team"].empty_label = empty_label

        if not self.instance.away_team and undecided:
            self.fields.pop("away_team", None)

        if not self.instance.away_team_undecided and not undecided:
            self.fields.pop("away_team_undecided", None)
            try:
                empty_label = self.instance.get_away_team()["title"]
            except TypeError:
                empty_label = "---"
            self.fields["away_team"].empty_label = empty_label

    def clean_home_team(self):
        pool = self.cleaned_data.get("stage_group")
        team = self.cleaned_data.get("home_team")
        if (
            pool
            and team
            and team not in pool.teams.all()
            and team != self.instance.home_team
        ):
            raise forms.ValidationError(
                _('Team "%(team)s" is not in pool "%(pool)s".')
                % {"team": team.title, "pool": pool.title}
            )
        if (
            team
            and team not in self.instance.stage.division.teams.all()
            and team != self.instance.home_team
        ):
            raise forms.ValidationError(_("This team is not in this division."))
        return team

    def clean_away_team(self):
        pool = self.cleaned_data.get("stage_group")
        team = self.cleaned_data.get("away_team")
        if (
            pool
            and team
            and team not in pool.teams.all()
            and team != self.instance.away_team
        ):
            raise forms.ValidationError(
                _('Team "%(team)s" is not in pool "%(pool)s".')
                % {"team": team.title, "pool": pool.title}
            )
        if (
            team
            and team not in self.instance.stage.division.teams.all()
            and team != self.instance.away_team
        ):
            raise forms.ValidationError(_("This team is not in this division."))
        if team and team == self.cleaned_data.get("home_team"):
            raise forms.ValidationError(
                _("Teams cannot be scheduled to play against itself.")
            )
        return team

    def clean_home_team_undecided(self):
        pool = self.cleaned_data.get("stage_group")
        team = self.cleaned_data.get("home_team_undecided")
        if pool and team and team not in pool.undecided_teams.all():
            raise forms.ValidationError(
                _('Team "%(team)s" is not in pool "%(pool)s".')
                % {"team": team.title, "pool": pool.title}
            )
        if team and team not in self.instance.stage.undecided_teams.all():
            raise forms.ValidationError(_("This team is not in this division."))
        return team

    def clean_away_team_undecided(self):
        pool = self.cleaned_data.get("stage_group")
        team = self.cleaned_data.get("away_team_undecided")
        if pool and team and team not in pool.undecided_teams.all():
            raise forms.ValidationError(
                _('Team "%(team)s" is not in pool "%(pool)s".')
                % {"team": team.title, "pool": pool.title}
            )
        if team and team not in self.instance.stage.undecided_teams.all():
            raise forms.ValidationError(_("This team is not in this division."))
        if team and team == self.cleaned_data.get("home_team_undecided"):
            raise forms.ValidationError(
                _("Teams cannot be scheduled to play against itself.")
            )
        return team

    def clean_videos(self):
        videos = self.cleaned_data.get("videos")
        if any(videos):
            return videos

    class Meta:
        model = Match
        fields = (
            "stage_group",
            "home_team",
            "away_team",
            "home_team_undecided",
            "away_team_undecided",
            "label",
            "round",
            "date",
            "include_in_ladder",
            "periods",
            "period_minutes",
            "break_minutes",
            "half_time_minutes",
            "period_name",
            "videos",
            "live_stream_thumbnail_image",
        )
        field_classes = {
            "live_stream_thumbnail_image": ThumbnailImageField,
        }
        labels = {
            "home_team_undecided": _("Home team"),
            "away_team_undecided": _("Away team"),
            "live_stream_thumbnail_image": _("Video Thumbnail"),
        }
        formfield_callback = _match_edit_form_formfield_callback


class MatchStreamForm(MatchEditForm):
    """
    The match of a live streamed season: the fields of ``MatchEditForm``, with
    whether the match is broadcast in place of its video links.
    """

    class Meta(MatchEditForm.Meta):
        fields = tuple(
            "live_stream" if name == "videos" else name
            for name in MatchEditForm.Meta.fields
        )
        help_texts = {
            "live_stream_thumbnail_image": _(
                "Upload a custom thumbnail for this match. "
                "If not set, the season's default thumbnail will be used."
            ),
        }


class MatchRefereeForm(MatchEditForm):
    class Meta:
        model = Match
        fields = (
            "home_team",
            "away_team",
            "home_team_undecided",
            "away_team_undecided",
            "referees",
        )


class DrawGenerationMatchForm(MatchEditForm):
    def has_changed(self):
        # This seems like a hack to make DrawGenerationMatchFormSet work on
        # Django 1.7, see django/forms/models.py:758 and save_new_objects
        # implementation.
        return True

    class Meta(MatchEditForm.Meta):
        fields = (
            "round",
            "home_team",
            "away_team",
            "home_team_undecided",
            "away_team_undecided",
            "date",
        )


BaseDrawGenerationMatchFormSet = modelformset_factory(
    Match, form=DrawGenerationMatchForm, extra=0, can_delete=True
)


class DrawGenerationMatchFormSet(BaseDrawGenerationMatchFormSet):
    def _construct_form(self, i, **kwargs):
        if i < self.initial_form_count() and not kwargs.get("instance"):
            kwargs["instance"] = self.get_queryset()[i]
        # Skip BaseModelFormSet._construct_form: it rebinds instances by the
        # posted pk and requires that pk; ours are taken by position instead.
        return super(BaseModelFormSet, self)._construct_form(i, **kwargs)

    def add_fields(self, form, index):
        """A hook for adding extra fields on to each form instance."""
        super().add_fields(form, index)
        if self.can_delete:
            form.fields[DELETION_FIELD_NAME] = forms.BooleanField(
                label=_("Skip"), required=False
            )

    def clean(self):
        """Refuse to skip a match that a match not skipped depends on."""
        super().clean()
        skipped = {form.instance.uuid: form.instance for form in self.deleted_forms}
        for form in self.forms:
            if form in self.deleted_forms:
                continue
            for related in (
                form.instance.home_team_eval_related,
                form.instance.away_team_eval_related,
            ):
                if related is not None and related.uuid in skipped:
                    raise forms.ValidationError(
                        _("%(match)s depends on %(skipped)s, which is skipped.")
                        % {
                            "match": form.instance.label or form.instance,
                            "skipped": skipped[related.uuid].label or related,
                        }
                    )

    def save(self, *args, **kwargs):
        matches = []
        for form in self.forms:
            if form in self.deleted_forms:
                continue
            if form.instance.home_team_eval_related is not None:
                form.instance.home_team_eval_related = Match.objects.get(
                    uuid=form.instance.home_team_eval_related.uuid
                )
            if form.instance.away_team_eval_related is not None:
                form.instance.away_team_eval_related = Match.objects.get(
                    uuid=form.instance.away_team_eval_related.uuid
                )
            matches.append(form.save())
        return matches


class MatchResultForm(BootstrapFormControlMixin, ModelForm):
    """
    This form is used to make it easy to enter results for a match.

    With ``prefill_live_score`` the form offers the live score (see
    ``offer_live_score``). Only a page whose Save is for this one match may
    ask: a formset saves every row that changed, offers included.
    """

    def __init__(self, *args, prefill_live_score=False, **kwargs):
        super().__init__(*args, **kwargs)
        home_team = self.instance.home_team
        away_team = self.instance.away_team
        if self.instance.is_bye:
            self.fields.pop("home_team_score")
            self.fields.pop("away_team_score")
            self.fields.pop("is_forfeit")
            self.fields.pop("forfeit_winner")
            self.fields["bye_processed"].label = str(home_team or away_team)
        else:
            if home_team and away_team:
                self.fields["home_team_score"].label = str(home_team)
                self.fields["home_team_score"].widget.attrs["placeholder"] = home_team
                self.fields["away_team_score"].label = str(away_team)
                self.fields["away_team_score"].widget.attrs["placeholder"] = away_team
                # The choices are the two teams already loaded with the match,
                # instead of a query for each match on the page.
                teams = {str(team.pk): team for team in (home_team, away_team)}
                self.fields["forfeit_winner"] = forms.TypedChoiceField(
                    choices=[("", _("Double forfeit"))]
                    + [(pk, team.title) for pk, team in teams.items()],
                    coerce=lambda pk: teams.get(str(pk)),
                    empty_value=None,
                    error_messages={
                        "invalid_choice": ModelChoiceField.default_error_messages[
                            "invalid_choice"
                        ]
                    },
                    label=_("Forfeit winner"),
                    help_text=_("Select the winning team."),
                    required=False,
                )
                # We have to manually set the class to form-control as this
                # isn't a model field.
                self.fields["forfeit_winner"].widget.attrs.setdefault(
                    "class", "form-control"
                )
            else:
                self.fields.pop("is_forfeit")
                self.fields.pop("forfeit_winner")
            self.fields.pop("bye_processed")
        self.from_scoreboard = prefill_live_score and self.offer_live_score()

    def offer_live_score(self):
        """
        Offer the live score (the progress scores) as the result of a match
        that has none, marked on each input with ``data-from-scoreboard``. It
        is only the form's initial value: nothing is saved until the form is.
        """
        match = self.instance
        progress = (match.home_team_progress_score, match.away_team_progress_score)
        if (
            self.is_bound
            or "home_team_score" not in self.fields
            or progress == (None, None)
            or match.home_team_score is not None
            or match.away_team_score is not None
            or match.is_forfeit
            or match.is_washout
        ):
            return False
        for name, score in zip(("home_team_score", "away_team_score"), progress):
            self.initial[name] = score or 0
            self.fields[name].widget.attrs["data-from-scoreboard"] = True
        return True

    def clean_forfeit_winner(self):
        if not self.cleaned_data.get("is_forfeit"):
            return None
        return self.cleaned_data.get("forfeit_winner")

    def clean(self):
        home_team_score = self.cleaned_data.get("home_team_score")
        away_team_score = self.cleaned_data.get("away_team_score")
        if home_team_score is not None and away_team_score is None:
            self.add_error("away_team_score", _("Both scores are required."))
        if away_team_score is not None and home_team_score is None:
            self.add_error("home_team_score", _("Both scores are required."))
        return self.cleaned_data

    def save(self, *args, **kwargs):
        changed = SCORE_FIELDS.union(
            {"is_forfeit", "forfeit_winner", "bye_processed"}
        ).intersection(self.changed_data)
        logger.debug(
            'MatchResultForm.save: updated fields "%s"', '", "'.join(sorted(changed))
        )

        saved = super().save(*args, **kwargs)

        # Announce the result only once it is written, so receivers (and
        # anything they notify) see the saved state.
        if changed:
            for rec, res in score_updated.send_robust(sender=self, match=self.instance):
                receiver = f"{rec.__module__}.{rec.__name__}"
                try:
                    if isinstance(res, Exception):
                        raise res
                    logger.debug("%s: %r", receiver, res)
                except:  # noqa
                    logger.exception('Receiver "%s" did not complete.', receiver)

        return saved

    class Meta:
        model = Match
        fields = (
            "home_team_score",
            "away_team_score",
            "bye_processed",
            "is_forfeit",
            "forfeit_winner",
        )


MatchResultFormSet = modelformset_factory(Match, extra=0, form=MatchResultForm)


class MatchEventForm(BootstrapFormControlMixin, ModelForm):
    """
    Add an event to a match's log, or say who scored one already there. A
    score is counted in the match's progress score as it is added, as the
    scorer's page counts it (see ``Match.record_event``); a mistake is put
    right with a correction, not here.
    """

    def __init__(self, *args, recorded_by=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.recorded_by = recorded_by
        match = self.instance.match
        if self.instance.pk is None:
            self.fields["kind"].choices = [
                choice
                for choice in self.fields["kind"].choices
                if choice[0] != MatchEvent.Kind.CORRECTION
            ]
            teams = (match.home_team, match.away_team)
        else:
            del self.fields["kind"]
            del self.fields["side"]
            teams = (self.instance_team(self.instance.side),)
        self.fields["player"].queryset = Person.objects.playing_for(*teams)

    def instance_team(self, side):
        return getattr(self.instance.match, f"{side}_team", None) if side else None

    def clean(self):
        data = super().clean()
        side = data.get("side", self.instance.side)
        kind = data.get("kind", self.instance.kind)
        player = data.get("player")
        if kind in (MatchEvent.Kind.SCORE, MatchEvent.Kind.DISMISSAL) and not side:
            self.add_error("side", _("Say which team this is for."))
        elif player is not None:
            team = self.instance_team(side)
            if (
                team is None
                or not Person.objects.playing_for(team).filter(pk=player.pk).exists()
            ):
                self.add_error("player", _("This person does not play for that team."))
        return data

    def save(self, commit=True):
        if self.instance.pk is not None:
            self.instance.save(update_fields=["player"])
            return self.instance
        data = self.cleaned_data
        self.instance = self.instance.match.record_event(
            data["kind"],
            data["side"],
            recorded_by=self.recorded_by,
            player=data["player"],
        )
        return self.instance

    class Meta:
        model = MatchEvent
        fields = ("kind", "side", "player")


class MatchWashoutForm(BootstrapFormControlMixin, ModelForm):
    class Meta:
        model = Match
        fields = ("is_washout",)


MatchWashoutFormSet = modelformset_factory(Match, extra=0, form=MatchWashoutForm)


class MatchLiveStreamForm(BootstrapFormControlMixin, ModelForm):
    class Meta:
        model = Match
        fields = ("live_stream",)


MatchLiveStreamFormSet = modelformset_factory(Match, extra=0, form=MatchLiveStreamForm)


class LiveStreamKeyForm(BootstrapFormControlMixin, ModelForm):
    class Meta:
        model = LiveStreamKey
        fields = ("title",)


class LiveStreamEventForm(BootstrapFormControlMixin, ModelForm):
    class Meta:
        model = LiveStreamEvent
        fields = (
            "title",
            "description",
            "start",
            "stop",
            "stream_key",
            "live_stream",
            "live_stream_thumbnail_image",
        )
        labels = {
            "live_stream_thumbnail_image": _("Video Thumbnail"),
        }
        help_texts = {
            "live_stream_thumbnail_image": _(
                "Upload a custom thumbnail for this event. "
                "If not set, the season's default thumbnail will be used."
            ),
        }
        field_classes = {
            "start": SeasonTimezoneDateTimeField,
            "stop": SeasonTimezoneDateTimeField,
            "live_stream_thumbnail_image": ThumbnailImageField,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Stream keys are a unique domain associated to the season — only
        # offer the season's own managed pool, never the ground keys used
        # for match streaming.
        self.fields["stream_key"].queryset = self.instance.season.live_stream_keys
        # A new event always creates its broadcast — the platform identifier
        # is the primary key — so the removal toggle only applies once the
        # event exists.
        if not self.instance.pk:
            self.fields.pop("live_stream")
        # Times are always expressed in the season's timezone; it is implied
        # rather than asked for.
        tz = self.instance.season.timezone or timezone.get_current_timezone()
        local_time = _("Local time in %s.") % tz
        for name in ("start", "stop"):
            self.fields[name].timezone = tz
            self.fields[name].help_text = f"{self.fields[name].help_text} {local_time}"


class MatchScheduleForm(BaseMatchFormMixin, ModelForm):
    def __init__(self, ignore_clashes=False, places=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ignore_clashes = ignore_clashes

        def label_from_instance(obj):
            if isinstance(obj, Venue):
                label = obj.title
            elif isinstance(obj, Ground):
                label = f"{'-' * 3} {obj.title}"
            else:
                label = f"{obj}"

            if obj.timezone != self.instance.stage.division.season.timezone:
                label += f" ({str(obj.timezone)})"
            return label

        if places is None:
            venues = collections.OrderedDict()
            for venue in self.instance.stage.division.season.venues.all():
                venues.setdefault(venue, [])

            for ground in Ground.objects.select_related("venue").filter(
                venue__in=venues
            ):
                venues[ground.venue].append(ground)

            places = FauxQueryset(Place)
            for venue, grounds in venues.items():
                places.append(venue)
                for ground in grounds:
                    places.append(ground)

        self.fields["play_at"].queryset = places
        self.fields["play_at"].label_from_instance = label_from_instance

    class Meta:
        model = Match
        fields = (
            "time",
            "play_at",
        )

    def clean_time(self):
        time = self.cleaned_data.get("time")
        if not self.ignore_clashes:
            for field in ("home", "away"):
                team = getattr(self.instance, f"{field}_team")
                after = getattr(team, "timeslots_after", None)
                before = getattr(team, "timeslots_before", None)
                # Check for team time preferences, does not rely on other
                # forms so can be checked at the form level rather than
                # formset level.
                if time and after and time < after:
                    raise forms.ValidationError(
                        _("%(team)s must play after %(time)s."),
                        code="invalid",
                        params={
                            "team": team.title,
                            "time": after.strftime("%H:%M"),
                        },
                    )
                elif time and before and time > before:
                    raise forms.ValidationError(
                        _("%(team)s must play before %(time)s."),
                        code="invalid",
                        params={
                            "team": team.title,
                            "time": before.strftime("%H:%M"),
                        },
                    )
        return time


class MatchScheduleManagementForm(ManagementForm):
    """
    Custom ``ManagementForm`` which adds a field that can control the clean
    method of the bound formset.

    When we want to skip the clash validation checking we can allow this - for
    example when it will be impossible to save the form otherwise.
    """

    ignore_clashes = forms.BooleanField(initial=0)


BaseMatchScheduleFormSet = modelformset_factory(Match, extra=0, form=MatchScheduleForm)


class MatchScheduleFormSet(BaseMatchScheduleFormSet):
    def __init__(self, places, timeslots, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.places = places
        self.timeslots = timeslots

    def _management_form(self):
        """
        Taken directly from ``django.forms.formsets.BaseFormSet`` and adjusted
        to make use of our custom ``ManagementForm`` subclass.

        TODO: provide a patch to upstream Django which allows a formset to
              configure, by way of class attribute, the ManagementForm class
              to instantiate.
        """
        if self.is_bound:
            form = MatchScheduleManagementForm(
                data=self.data, auto_id=self.auto_id, prefix=self.prefix
            )
            if not form.is_valid():
                raise forms.ValidationError(
                    "MatchScheduleManagementForm data "
                    "is missing or has been tampered "
                    "with"
                )
        else:
            form = MatchScheduleManagementForm(
                auto_id=self.auto_id,
                prefix=self.prefix,
                initial={
                    TOTAL_FORM_COUNT: self.total_form_count(),
                    INITIAL_FORM_COUNT: self.initial_form_count(),
                    MAX_NUM_FORM_COUNT: self.max_num,
                },
            )
        return form

    management_form = property(_management_form)

    def _construct_form(self, i, **kwargs):
        # obtain the ManagementForm.cleaned_data or fake empty
        mfcd = getattr(self.management_form, "cleaned_data", {})
        # determine form properties
        ignore_clashes = bool(mfcd.get("ignore_clashes", False))
        # construct the form with our additional keyword arguments
        return super()._construct_form(
            i,
            ignore_clashes=ignore_clashes,
            places=self.places,
            timeslots=self.timeslots,
            **kwargs,
        )

    def clean(self):
        if self.management_form.cleaned_data.get("ignore_clashes"):
            return

        if any(self.errors):
            return

        teams = {}
        scheduled = {}

        # Build up a table of all possible conflicts
        dates = self.queryset.dates("date", "day")
        for m in self.queryset.model._default_manager.exclude(
            pk__in=self.queryset
        ).exclude(play_at=None, time=None):
            if m.date in dates:
                teams.setdefault(m.home_team, []).append(m.time)
                teams.setdefault(m.away_team, []).append(m.time)
                scheduled.setdefault((m.play_at, m.time), []).append(m)

        for i in range(0, self.total_form_count()):
            match = self.forms[i].cleaned_data.get("id")
            play_at = self.forms[i].cleaned_data.get("play_at")
            time = self.forms[i].cleaned_data.get("time")

            if play_at and time:
                key = (play_at, time)
                if scheduled.get(key):
                    err = _("Another match is already scheduled for this time & place.")
                    self.forms[i].add_error("play_at", err)
                scheduled.setdefault(key, []).append(match)

            if match.home_team and time:
                for t in match.home_team.team_clashes.all():
                    if time in teams.get(t, []):
                        self.forms[i].add_error("time", t)
                teams.setdefault(match.home_team, []).append(time)

            if match.away_team and time:
                for t in match.away_team.team_clashes.all():
                    if time in teams.get(t, []):
                        self.forms[i].add_error("time", t)
                teams.setdefault(match.away_team, []).append(time)


class RescheduleDateForm(forms.Form):
    def __init__(self, matches, date, *args, **kwargs):
        self.original = date
        self.matches = matches.filter(date=date)
        super().__init__(*args, **kwargs)
        self.fields["date"] = forms.DateField(initial=date)

    def clean(self):
        errors = {}

        try:
            super().clean()
        except ValidationError as e:
            e.update_error_dict(errors)

        value = self.cleaned_data.get("date")
        representative_match = self.matches.earliest("date")

        if value < representative_match.stage.division.season.start_date:
            errors.setdefault("date", []).append(
                "This date is before the start of the season"
            )

        if errors:
            raise forms.ValidationError(errors)

    def save(self, *args, **kwargs):
        date = self.cleaned_data.get("date", self.original)
        if self.original is not date:
            return (date, self.matches.values_list("pk", flat=True))


RescheduleDateFormSetBase = formset_factory(RescheduleDateForm)


class RescheduleDateFormSet(ConstructFormMixin, RescheduleDateFormSetBase):
    def __init__(self, matches, dates, *args, **kwargs):
        self.matches = matches
        self.dates = dates
        super().__init__(*args, **kwargs)

    def total_form_count(self):
        return len(self.dates)

    def get_defaults(self):
        return {"matches": self.matches}

    def _construct_form(self, i, **kwargs):
        return super()._construct_form(i, date=self.dates[i], **kwargs)

    def save(self, *args, **kwargs):
        update = {}
        for form in self.forms:
            try:
                date, pks = form.save()
                update.setdefault(date, set()).update(pks)
            except TypeError:
                pass
        count = 0
        for date, pks in update.items():
            for match in self.matches.filter(match_unplayed, pk__in=pks):
                match.date = date
                match.clean()
                match.save()
                count += 1
        return count


class ProgressMatchesForm(BaseMatchFormMixin, ModelForm):
    def __init__(self, instance, *args, **kwargs):
        super().__init__(instance=instance, *args, **kwargs)
        instance.evaluated = True
        home_team, away_team = instance.eval()

        # lazily move this into the init so we can remove RedefineModelForm
        self.fields["home_team"].empty_label = ""
        self.fields["away_team"].empty_label = ""

        # set initial form values when available, prevents need for client
        # side javascript hack used previously.
        self.initial["home_team"] = home_team
        self.initial["away_team"] = away_team

        # An undecided team which could not be resolved must be progressed
        # via the ProgressTeamsFormSet so that every match it appears in is
        # updated consistently; don't offer it for selection here.
        if self.instance.home_team_undecided and not isinstance(home_team, Team):
            home_team = None
        if self.instance.away_team_undecided and not isinstance(away_team, Team):
            away_team = None

        if (
            isinstance(home_team, ByeTeam)
            or self.instance.home_team
            or home_team is None
        ):
            self.fields.pop("home_team", None)
        elif self.instance.home_team_eval_related:
            self.fields["home_team"].queryset = self.fields[
                "home_team"
            ].queryset.filter(
                pk__in=(
                    self.instance.home_team_eval_related.home_team_id,
                    self.instance.home_team_eval_related.away_team_id,
                )
            )

        if (
            isinstance(away_team, ByeTeam)
            or self.instance.away_team
            or away_team is None
        ):
            self.fields.pop("away_team", None)
        elif self.instance.away_team_eval_related:
            self.fields["away_team"].queryset = self.fields[
                "away_team"
            ].queryset.filter(
                pk__in=(
                    self.instance.away_team_eval_related.home_team_id,
                    self.instance.away_team_eval_related.away_team_id,
                )
            )

    def has_changed(self):
        # Because we're setting the initial directly in the __init__ above we
        # need to always mark the data as changed.
        return True

    def save(self, *args, **kwargs):
        self.instance.stage.matches_needing_printing.add(self.instance)
        return super().save(*args, **kwargs)

    class Meta:
        model = Match
        fields = (
            "home_team",
            "away_team",
        )


ProgressMatchesFormSet = modelformset_factory(Match, form=ProgressMatchesForm, extra=0)


class ProgressTeamsForm(ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        teams = self.instance.choices.order_by("title")
        self.fields["team"] = ModelChoiceField(
            queryset=teams, label_from_instance="title"
        )

    def save(self, *args, **kwargs):
        team = self.cleaned_data.get("team")
        self.instance.home_games.update(home_team=team)
        self.instance.away_games.update(away_team=team)
        return self.instance

    class Meta:
        model = UndecidedTeam
        fields = ("id",)


BaseProgressTeamsFormSet = modelformset_factory(
    UndecidedTeam, form=ProgressTeamsForm, extra=0
)


class ProgressTeamsFormSet(BaseProgressTeamsFormSet):
    def __init__(self, stage, *args, **kwargs):
        self.stage = stage
        super().__init__(*args, **kwargs)

    def clean(self):
        teams = {}

        for i, form in enumerate(self.forms):
            if not hasattr(form, "cleaned_data"):
                continue
            teams.setdefault(form.cleaned_data.get("team"), []).append(i)

        for team, rows in teams.items():
            if len(rows) > 1:
                for i in rows:
                    self.forms[i].add_error(
                        "team", _("You can only progress a team into one position.")
                    )

    def save(self, *args, **kwargs):
        res = super().save(*args, **kwargs)
        self.stage.matches_needing_printing.set(
            self.stage.matches.exclude(legitimate_bye_match)
        )
        return res


class DrawGenerationForm(BootstrapFormControlMixin, forms.Form):
    start_date = forms.DateField()
    format = ModelChoiceField(queryset=DrawFormat.objects.all())
    rounds = forms.IntegerField(required=False, min_value=1)
    offset = forms.IntegerField(required=False)

    def __init__(self, initial=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance = initial

        # produce a list of appropriate `DrawFormat` options
        self.fields["format"].queryset = suitable_draw_formats(
            draw_target_team_count(self.instance)
        )

        if self.instance:
            self.fields["format"].help_text = _(
                "Choose the competition format for this %s"
            ) % (self.instance._meta.verbose_name.lower(),)
            # determine the best logical start date
            start_date = (
                self.instance.division.season.start_date or datetime.date.today()
            )
            self.fields["start_date"].initial = start_date
        else:
            # Default help text when no instance is provided (e.g., for empty forms)
            self.fields["format"].help_text = _("Choose the competition format")
            # Use today's date as default when no instance is available
            self.fields["start_date"].initial = datetime.date.today()

    @property
    def generator(self):
        format = self.cleaned_data.get("format")
        start_date = self.cleaned_data.get("start_date")
        return draw_generator(self.instance, format, start_date)

    def clean_rounds(self):
        format = self.cleaned_data.get("format")
        rounds = self.cleaned_data.get("rounds")
        if not rounds and format:
            rounds = len(self.generator.rounds)
        return rounds

    def clean(self):
        data = super().clean()
        try:
            matches = self.get_matches()
        except AttributeError:
            logger.exception("Can't build draw without a format selection.")
        else:
            data.setdefault("matches", matches)
            self._clean_positions(matches)
        return data

    def _clean_positions(self, matches):
        """Refuse a format whose positions name no team on this stage."""
        stage = (
            self.instance.stage
            if isinstance(self.instance, StageGroup)
            else self.instance
        )
        team_evals = dict.fromkeys(
            team_eval
            for match in matches
            for team_eval in (match.home_team_eval, match.away_team_eval)
            if team_eval
        )
        for team_eval in team_evals:
            error = zero_position_error(team_eval) or first_stage_position_error(
                stage, team_eval
            )
            if error:
                self.add_error("format", error)

    def get_matches(self):
        format = self.cleaned_data.get("format")
        if format is None:
            # Preserve the historical failure mode ``clean`` relies on.
            raise AttributeError("A draw format must be chosen.")
        return generate_stage_draw(
            self.instance,
            format,
            self.cleaned_data.get("start_date"),
            self.cleaned_data.get("rounds"),
            self.cleaned_data.get("offset") or 0,
        )


DrawGenerationFormSetBase = formset_factory(
    form=DrawGenerationForm, extra=0, can_delete=True
)


class DrawGenerationFormSet(BootstrapFormControlMixin, DrawGenerationFormSetBase):
    def add_fields(self, form, index):
        """A hook for adding extra fields on to each form instance."""
        super().add_fields(form, index)
        if self.can_delete:
            form.fields[DELETION_FIELD_NAME] = forms.BooleanField(
                label=_("Skip"), required=False
            )

    def clean(self):
        super().clean()
        if self.forms and len(self.deleted_forms) == len(self.forms):
            raise ValidationError(_("Choose at least one stage or pool to build."))


class ImportCsvForm(forms.Form):
    csv = forms.FileField(
        label=_("File"),
        help_text=_(
            "Any columns in your data file that are unknown will be discarded."
        ),
    )

    def clean_csv(self):
        """
        The error handling could be better if we make use of `libmagic` but
        hopefully this will prevent the vast majority of failures.
        """
        csv = self.cleaned_data.get("csv")
        main, subtype = csv.content_type.split("/", 1)
        if main != "text":
            raise forms.ValidationError(_("You must submit a comma separated file."))
        return csv


class BaseClubAssociationFormSet(UserMixin, ConstructFormMixin, BaseInlineFormSet):
    def get_defaults(self):
        return {"user": self.user, "club": self.instance}


def number_worn_error(number, person):
    """A team's number can be worn by one of its people at a time."""
    return forms.ValidationError(
        _("Number %(number)s is already worn by %(person)s."),
        params={"number": number, "person": person},
    )


def has_statistics_error(association):
    """A person with statistics for a team stays in it (see ``removable``)."""
    return forms.ValidationError(
        _(
            "%(person)s has statistics for %(team)s and cannot be removed "
            "from the team."
        ),
        params={"person": association.person, "team": association.team},
    )


class BaseTeamAssociationFormSet(UserMixin, ConstructFormMixin, BaseInlineFormSet):
    def get_defaults(self):
        return {
            "user": self.user,
            "team": self.instance,
            # The forms are compared with each other in ``clean``, so that
            # two people can exchange numbers in one submission.
            "saved_together": self.get_queryset(),
        }

    def clean(self):
        super().clean()
        kept, removed = [], []
        for form in self.forms:
            if self.can_delete and self._should_delete_form(form):
                removed.append(form)
            elif hasattr(form, "cleaned_data"):
                kept.append(form)
        self._clean_numbers(kept)
        staying = (
            self.instance.people.exclude(pk__in=self.instance.people.removable())
            .filter(pk__in=[form.instance.pk for form in removed if form.instance.pk])
            .select_related("person", "team")
        )
        errors = [has_statistics_error(association) for association in staying]
        if errors:
            raise forms.ValidationError(errors)

    @staticmethod
    def _clean_numbers(kept):
        """
        Refuse a number given to more than one of the forms being ``kept``.
        Only a form whose number was changed is refused, so a team that
        already has a number twice can still be saved as it stands.
        """
        wearers = collections.defaultdict(list)
        for form in kept:
            number = form.cleaned_data.get("number")
            if number is not None:
                wearers[number].append(form)
        for number, wearing in wearers.items():
            for form in wearing:
                others = [other for other in wearing if other is not form]
                if others and "number" in form.changed_data:
                    form.add_error(
                        "number",
                        number_worn_error(number, others[0].cleaned_data.get("person")),
                    )


class BaseSeasonAssociationFormSet(UserMixin, ConstructFormMixin, BaseModelFormSet):
    def __init__(self, club, season, *args, **kwargs):
        self.club = club
        self.season = season
        super().__init__(*args, **kwargs)

    def get_defaults(self):
        return {"user": self.user, "club": self.club, "season": self.season}


class ClubAssociationForm(UserMixin, ModelForm):
    def __init__(self, club, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["person"].queryset = club.members.all()
        if self.instance.person_id is None:
            self.fields["person"].required = False

    class Meta:
        model = ClubAssociation
        fields = (
            "person",
            "roles",
        )


class TeamAssociationForm(UserMixin, ModelForm):
    def __init__(self, team, *args, saved_together=None, **kwargs):
        super().__init__(*args, **kwargs)
        # A team's people come from its club; a team without one has nobody
        # to choose from until it is given a club (``Team.ensure_club``).
        people = Person.objects.none() if team.club is None else team.club.members.all()
        self.fields["person"].queryset = people
        self.fields[
            "roles"
        ].queryset = team.division.season.competition.team_roles.all()
        # The rest of the team, whose numbers this one must not take. A
        # formset compares the people it saves together itself.
        if saved_together is None:
            saved_together = team.people.filter(pk=self.instance.pk)
        self.others = team.people.exclude(pk__in=saved_together)

    def clean_number(self):
        number = self.cleaned_data.get("number")
        # Only a number that was changed is checked, so a person who already
        # shares a number can still be saved as they stand.
        if number is not None and "number" in self.changed_data:
            other = self.others.filter(number=number).select_related("person").first()
            if other is not None:
                raise number_worn_error(number, other.person)
        return number

    class Meta:
        model = TeamAssociation
        fields = (
            "number",
            "person",
            "is_player",
            "roles",
        )


class SeasonAssociationForm(UserMixin, ModelForm):
    def __init__(self, club, season, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["person"].queryset = club.members.all()
        self.fields["roles"].queryset = season.competition.club_roles.all()

        self.instance.club = club
        self.instance.season = season

    class Meta:
        model = SeasonAssociation
        fields = ("person", "roles")


ClubAssociationFormSet = inlineformset_factory(
    Club,
    ClubAssociation,
    form=ClubAssociationForm,
    formset=BaseClubAssociationFormSet,
    extra=0,
)

TeamAssociationFormSet = inlineformset_factory(
    Team,
    TeamAssociation,
    form=TeamAssociationForm,
    formset=BaseTeamAssociationFormSet,
    extra=0,
)

SeasonAssociationFormSet = modelformset_factory(
    SeasonAssociation,
    form=SeasonAssociationForm,
    formset=BaseSeasonAssociationFormSet,
    extra=0,
    can_delete=True,
)


class BaseSeasonExclusionFormSet(UserMixin, BaseInlineFormSet):
    pass


SeasonExclusionFormSet = inlineformset_factory(
    Season,
    SeasonExclusionDate,
    fields=("date",),
    formset=BaseSeasonExclusionFormSet,
    extra=0,
)


class BaseDivisionExclusionFormSet(UserMixin, BaseInlineFormSet):
    pass


DivisionExclusionFormSet = inlineformset_factory(
    Division,
    DivisionExclusionDate,
    fields=("date",),
    formset=BaseDivisionExclusionFormSet,
    extra=0,
)


class ClubRoleForm(BootstrapFormControlMixin, ModelForm):
    class Meta:
        model = ClubRole
        fields = ("name",)


class TeamRoleForm(BootstrapFormControlMixin, ModelForm):
    class Meta:
        model = TeamRole
        fields = ("name",)


class SimpleScoreMatchStatisticForm(ModelForm):
    class Meta:
        model = SimpleScoreMatchStatistic
        fields = ("played", "number", "points", "mvp")
        widgets = {
            "played": MatchPlayedWidget,
        }

    def has_changed(self):
        """
        Ensure that the entry is always updated, otherwise the default of
        played won't result in a cap being awarded *unless* one of the other
        fields is populated.
        """
        return True

    def clean_points(self):
        points = self.cleaned_data["points"]
        if points is None:
            return 0
        return points


BaseMatchStatisticFormset = modelformset_factory(
    SimpleScoreMatchStatistic,
    form=SimpleScoreMatchStatisticForm,
    extra=0,
)


class MatchStatisticFormset(BaseMatchStatisticFormset):
    def __init__(self, score, *args, live_points=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.score = score
        self.from_scoreboard = False
        if live_points and not self.is_bound:
            # The points of the live score's named scorers (see
            # ``Match.scoreboard_points``), offered on the unsaved rows. They
            # are saved with the formset, when the operator saves it.
            for statistic in self.get_queryset():
                if statistic.pk is None and statistic.player_id in live_points:
                    statistic.points = live_points[statistic.player_id]
                    self.from_scoreboard = True

    def _construct_form(self, i, **kwargs):
        if i < self.initial_form_count() and not kwargs.get("instance"):
            kwargs["instance"] = self.get_queryset()[i]
        # Skip BaseModelFormSet._construct_form: it rebinds instances by the
        # posted pk and requires that pk; ours are taken by position instead.
        return super(BaseModelFormSet, self)._construct_form(i, **kwargs)

    def clean(self):
        if any(self.errors):
            raise forms.ValidationError(
                _("There are errors you must fix before we can verify the scores.")
            )

        if self.score is None:
            raise forms.ValidationError(
                _(
                    "You must set the simple match score prior to entering "
                    "detailed match statistics."
                )
            )

        score = sum([f.cleaned_data["points"] for f in self.forms])
        if score != self.score:
            raise forms.ValidationError(
                _(
                    "Total number of points (%(points)d) does not equal total "
                    "number of scores (%(scores)d) for this team."
                )
                % {"points": score, "scores": self.score}
            )

        players = len([f for f in self.forms if f.cleaned_data["played"]])
        maximum = 14  # FIXME this maximum should not be hard-coded
        if players > maximum:
            message = ngettext(
                "A maximum of %(max)d players may participate in a match, "
                "there is %(count)d selected.",
                "A maximum of %(max)d players may participate in a match, "
                "there are %(count)d selected.",
                players,
            ) % {"max": maximum, "count": players}
            raise forms.ValidationError(message)

    def save(self, *args, **kwargs):
        # Should look into the correct solution. I think it should be to overload save_new
        # on the base Form to attach it to the team... that seems to be the only reason we
        # need to pre-populate with a "faux queryset" in the FormSet?
        stats = []
        for form in self.forms:
            stats.append(form.save())
        if self.forms:
            match = self.forms[0].instance.match
            statistics_updated.send_robust(sender=self, match=match)
        return stats


class TournamentScheduleForm(BootstrapFormControlMixin, forms.Form):
    team_hook = forms.CharField(
        widget=forms.Textarea,
        label="Teams",
        help_text="Enter team names, one per line, in seeding order.",
    )
    days_available = forms.IntegerField(
        min_value=1,
        label="How many days of competition are there?",
        help_text="Including the final series.",
    )
    max_per_day = forms.IntegerField(
        initial=3,
        min_value=0,
        label="What is the daily maximum number of games a team may play?",
    )
    min_per_day = forms.IntegerField(
        initial=1,
        min_value=0,
        label="What is the daily minimum number of games a team must play?",
        help_text="Only applies to preliminary stages.",
    )

    def get_teams(self):
        return [line for line in self.cleaned_data["team_hook"].splitlines() if line]

    def get_context(self):
        assert self.is_valid()

        seeded_teams = self.get_teams()
        days_available = self.cleaned_data["days_available"]
        max_per_day = self.cleaned_data["max_per_day"]
        min_per_day = self.cleaned_data["min_per_day"]

        context = seeded_tournament(
            seeded_teams, days_available, max_per_day, min_per_day
        )
        return context


class DivisionTournamentScheduleForm(TournamentScheduleForm):
    team_hook = ModelChoiceField(
        queryset=(
            Division.objects.filter(teams__isnull=False)
            .order_by("season__competition", "season")
            .distinct()
            .select_related()
        ),
        label_from_instance=lambda o: (
            f"{o.season.competition.title} - {o.season.title} - {o.title}"
        ),
        label="Division",
    )

    def get_absolute_url(self):
        division = self.cleaned_data["team_hook"]
        if division.matches.exists():
            return reverse_lazy(
                "competition:division",
                kwargs=dict(
                    competition=division.season.competition.slug,
                    season=division.season.slug,
                    division=division.slug,
                ),
            )

    def get_teams(self):
        return self.cleaned_data["team_hook"].teams.order_by("order")


class DivisionStructureJSONForm(forms.Form):
    """Form for inputting DivisionStructure JSON."""

    json_data = forms.CharField(
        required=True,
        widget=forms.Textarea(
            attrs={
                "rows": 5,
                "class": "form-control",
                "placeholder": "Enter DivisionStructure JSON here...",
                "style": "font-family: monospace; resize: vertical;",
            }
        ),
        label="",  # No label
        help_text=mark_safe(
            "Paste the <code>DivisionStructure</code> JSON to build the division."
        ),
    )

    def __init__(self, season, *args, **kwargs):
        # Store required season
        self.season = season
        # Extract instance (not used but expected by ModelForm duck-typing)
        self.instance = kwargs.pop("instance", None)
        super().__init__(*args, **kwargs)

    def has_changed(self):
        """Override to ensure forms with empty data are still validated."""
        # Check if form has been submitted (has data)
        if not self.data:
            return False

        # If form data exists, always validate it (even if empty)
        # This ensures required field validation works
        return True

    def clean_json_data(self):
        """Validate that the JSON is valid and parses to a DivisionStructure."""
        json_data = self.cleaned_data["json_data"]

        if not json_data.strip():
            raise forms.ValidationError("JSON data is required.")

        try:
            # Parse JSON
            parsed_json = json.loads(json_data)
        except json.JSONDecodeError as e:
            raise forms.ValidationError(f"Invalid JSON: {e}")

        try:
            # Validate against DivisionStructure schema

            structure = DivisionStructure(**parsed_json)

            # Store the validated structure for later use
            self.cleaned_data["_division_structure"] = structure
        except ValidationError as e:
            raise forms.ValidationError(f"Invalid DivisionStructure: {e}")

        # Check if a division with this name already exists in the season
        if self.season.divisions.filter(title=structure.title).exists():
            raise forms.ValidationError(
                "A division of that name already exists in this season."
            )

        # The formats must parse before their positions can be read.
        errors = self._draw_format_errors(structure) or self._position_errors(structure)
        if errors:
            raise forms.ValidationError(errors)

        return json_data

    def _draw_format_errors(self, structure):
        """
        One error per draw format a stage or pool refers to that
        ``DrawGenerator`` refuses, naming the format, as ``DrawFormatForm``
        reports the same message on a saved format.
        """
        errors = []
        for key, text in structure.referenced_draw_formats().items():
            try:
                DrawGenerator.validate(text)
            except ValueError as e:
                errors.append(f"Draw format '{key}': {e}")
        return errors

    def _position_errors(self, structure):
        """
        The positions in the stages' draw formats that name no team, once
        each, as the undecided-team form and the draw wizard refuse them: a
        zero in any stage (``zero_position_error``), and in the first stage a
        position that names the stage before it, which the division will not
        have (``first_stage_position_message``).
        """
        errors = []
        for index, stage in enumerate(structure.stages):
            references = dict.fromkeys(
                reference
                for text in structure.stage_draw_formats(stage)
                for round in draw_generator(None, text).rounds
                for descriptor in round.matches
                for reference in (descriptor.home_team, descriptor.away_team)
            )
            for reference in references:
                error = zero_position_error(reference)
                if error is None and index == 0:
                    error = first_stage_position_message(stage.title, reference)
                if error:
                    errors.append(error)
        return list(dict.fromkeys(errors))

    def get_division_structure(self):
        """Get the validated DivisionStructure instance."""
        return self.cleaned_data.get("_division_structure")

    def save(self, commit=True):
        """Build the division using the validated DivisionStructure."""
        if not self.is_valid():
            raise ValueError("Form is not valid")

        structure = self.get_division_structure()
        if not structure:
            raise ValueError("No valid DivisionStructure found")

        # Use transaction to ensure atomicity

        if commit:
            with transaction.atomic():
                return build(self.season, structure)
        else:
            # Return a placeholder for non-commit saves
            return Division(season=self.season, title="JSON Division (not saved)")


class DivisionStructureJSONFormSet(forms.BaseFormSet):
    """Custom formset that duck-types as a ModelFormSet."""

    def __init__(self, *args, **kwargs):
        # Extract queryset and instance (for duck-typing compatibility)
        self.queryset = kwargs.pop("queryset", None)
        self.instance = kwargs.pop("instance", None)
        self._season = self.instance  # Season is passed as instance
        super().__init__(*args, **kwargs)

    def _construct_form(self, i, **kwargs):
        # Pass season as first argument to each form
        kwargs["season"] = self._season
        return super()._construct_form(i, **kwargs)

    @property
    def empty_form(self):
        """Return an empty form instance for use in templates."""
        form_kwargs = self.get_form_kwargs(None)
        form_kwargs["season"] = self._season
        form_kwargs["prefix"] = self.add_prefix("__prefix__")
        return self.form(**form_kwargs)

    def clean(self):
        """Validate cross-form constraints."""
        super().clean()

        # Collect division titles from valid forms
        division_titles = []
        valid_forms = []

        for form in self.forms:
            if (
                form.is_valid()
                and form.cleaned_data
                and not form.cleaned_data.get("DELETE", False)
            ):
                structure = form.get_division_structure()
                if structure:
                    division_titles.append(structure.title)
                    valid_forms.append((form, structure))

        # Check for duplicates within the formset
        seen_titles = set()
        duplicate_titles = set()

        for title in division_titles:
            if title in seen_titles:
                duplicate_titles.add(title)
            else:
                seen_titles.add(title)

        # Add errors to forms with duplicate titles
        if duplicate_titles:
            for form, structure in valid_forms:
                if structure.title in duplicate_titles:
                    form.add_error("json_data", "Division names must be unique.")

    def save(self, commit=True):
        """Save all valid forms."""
        divisions = []
        for form in self.forms:
            if (
                form.is_valid()
                and form.cleaned_data
                and not form.cleaned_data.get("DELETE", False)
            ):
                division = form.save(commit=commit)
                divisions.append(division)
        return divisions


# Create the formset with proper configuration
DivisionStructureJSONFormSet = formset_factory(
    DivisionStructureJSONForm,
    formset=DivisionStructureJSONFormSet,
    extra=1,
    can_delete=False,
    max_num=10,  # Reasonable limit for number of divisions
    validate_max=True,
)
