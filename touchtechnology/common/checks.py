from collections.abc import Mapping

from django.conf import settings
from django.core.checks import Error, register

from touchtechnology.common.backgrounds import palette_errors
from touchtechnology.common.default_settings import BACKGROUND_THEMES


@register()
def check_use_tz_enabled(app_configs, **kwargs):
    """
    Ensure that USE_TZ is turned on.
    """
    errors = []

    if not settings.USE_TZ:
        errors.append(
            Error(
                "USE_TZ must be set to True",
                hint="Set USE_TZ = True in your settings file.",
                id="touchtechnology.common.E001",
            )
        )

    return errors


@register()
def check_background_themes(app_configs, **kwargs):
    """
    Ensure every theme in TOUCHTECHNOLOGY_BACKGROUND_THEMES is valid.

    It says nothing at all when the setting is unset or valid.
    """
    themes = BACKGROUND_THEMES or {}
    if not isinstance(themes, Mapping):
        return [
            Error(
                "TOUCHTECHNOLOGY_BACKGROUND_THEMES must be a mapping of theme ids "
                "to palettes.",
                id="touchtechnology.common.E002",
            )
        ]
    return [
        Error(
            message,
            hint="See the Backgrounds documentation for the palette keys.",
            obj="TOUCHTECHNOLOGY_BACKGROUND_THEMES",
            id=error_id,
        )
        for theme, palette in themes.items()
        for message, error_id in palette_errors(theme, palette)
    ]
