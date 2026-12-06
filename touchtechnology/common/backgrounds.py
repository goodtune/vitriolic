"""
[Developer API] Themeable animated SVG backgrounds.

A theme is a named palette of seven ``#rrggbb`` colours. ``green-gold`` is
built in, and ``TOUCHTECHNOLOGY_BACKGROUND_THEMES`` adds or overrides themes.
Every lookup goes through :func:`get_background_palette`, which only ever
returns a palette that passed validation.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from importlib.metadata import PackageNotFoundError, version

from django.http import Http404
from django.urls import reverse

from touchtechnology.common.default_settings import BACKGROUND_THEMES

DEFAULT_THEME = "green-gold"

# The palette keys, in the order the template's custom properties use them.
PALETTE_KEYS = (
    "background_dark",
    "background_mid",
    "background_light",
    "bubble_primary",
    "bubble_secondary",
    "bubble_accent",
    "bubble_highlight",
)

DEFAULT_PALETTE = {
    "background_dark": "#061b13",
    "background_mid": "#0a3920",
    "background_light": "#087338",
    "bubble_primary": "#31de4b",
    "bubble_secondary": "#a8f23c",
    "bubble_accent": "#f1dd2b",
    "bubble_highlight": "#fff7a0",
}

THEME_ID_RE = re.compile(r"[a-z0-9-]+")
COLOUR_RE = re.compile(r"#[0-9a-fA-F]{6}")


def configured_themes():
    """
    Return the themes from the setting, or an empty mapping when it is unset
    or is not a mapping (the system check reports the latter).
    """
    themes = BACKGROUND_THEMES or {}
    if not isinstance(themes, Mapping):
        return {}
    return themes


def palette_errors(theme, palette):
    """
    Return a list of ``(message, id)`` pairs, one for each thing wrong with a
    configured theme. An empty list means the theme is valid.
    """
    errors = []
    if not isinstance(theme, str) or not THEME_ID_RE.fullmatch(theme):
        errors.append(
            (
                f"Background theme id {theme!r} must contain only lowercase "
                "letters, digits and hyphens.",
                "touchtechnology.common.E003",
            )
        )
    if not isinstance(palette, Mapping):
        errors.append(
            (
                f"Background theme {theme!r} must be a mapping of palette keys "
                "to colours.",
                "touchtechnology.common.E004",
            )
        )
        return errors
    for key, colour in palette.items():
        if key not in PALETTE_KEYS:
            errors.append(
                (
                    f"Background theme {theme!r} has an unknown palette key {key!r}.",
                    "touchtechnology.common.E004",
                )
            )
        elif not isinstance(colour, str) or not COLOUR_RE.fullmatch(colour):
            errors.append(
                (
                    f"Background theme {theme!r} has {key} {colour!r}, which is "
                    "not a colour of the form #rrggbb.",
                    "touchtechnology.common.E005",
                )
            )
    return errors


def get_background_palette(theme):
    """
    Return the validated palette for ``theme``, with any key the theme leaves
    out taken from ``green-gold``. Raise ``Http404`` for an unknown theme or
    one that failed validation.
    """
    themes = configured_themes()
    if theme in themes:
        palette = themes[theme]
        if palette_errors(theme, palette):
            raise Http404(f"Background theme {theme!r} is not valid.")
        return {**DEFAULT_PALETTE, **palette}
    if theme == DEFAULT_THEME:
        return dict(DEFAULT_PALETTE)
    raise Http404(f"No background theme {theme!r}.")


def library_version():
    """Return the installed library version, which the revision depends on."""
    try:
        return version("vitriolic")
    except PackageNotFoundError:  # pragma: no cover - always installed
        return "unknown"


def background_revision(palette):
    """
    Return the first 8 hex digits of a SHA-256 over the library version and
    the resolved palette, so a new template or palette gets a new address.
    """
    payload = json.dumps(
        {"version": library_version(), "palette": palette}, sort_keys=True
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:8]


def background_url(theme):
    """Return the current address of the background for ``theme``."""
    palette = get_background_palette(theme)
    return reverse(
        "background",
        kwargs={"theme": theme, "revision": background_revision(palette)},
    )


def background_colour(theme):
    """Return the fallback ``background-color`` for ``theme``."""
    return get_background_palette(theme)["background_mid"]
