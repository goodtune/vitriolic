import re
import xml.etree.ElementTree as ET
from unittest import mock

from django.core import checks
from django.core.cache import cache
from django.http import Http404
from django.test import RequestFactory, override_settings
from test_plus.test import TestCase

from touchtechnology.common.backgrounds import (
    DEFAULT_PALETTE,
    background_colour,
    background_revision,
    background_url,
    get_background_palette,
)
from touchtechnology.common.checks import check_background_themes
from touchtechnology.common.models import SitemapNode
from touchtechnology.common.views import background
from touchtechnology.content.models import Page
from touchtechnology.content.utils import DEHYDRATED_URLPATTERNS_KEY

SVG = "{http://www.w3.org/2000/svg}"

NAVY_GREEN = {
    "background_dark": "#001a33",
    "background_mid": "#002b55",
    "background_light": "#0b4f8a",
    "bubble_primary": "#1f9e5a",
    "bubble_secondary": "#5fd38d",
    "bubble_accent": "#e8f1f8",
    "bubble_highlight": "#ffffff",
}

BAD_COLOURS = ("#12345", "#1234567", "red", "#12345g", "#123456;}")


@override_settings(TOUCHTECHNOLOGY_BACKGROUND_THEMES={"navy-green": NAVY_GREEN})
class BackgroundViewTests(TestCase):
    def get_svg(self, theme):
        return self.get("background", theme=theme, revision=self.revision(theme))

    def revision(self, theme):
        return background_revision(get_background_palette(theme))

    def test_current_revision(self):
        self.get_svg("green-gold")
        self.assert_http_200_ok()
        self.assertEqual(self.last_response["Content-Type"], "image/svg+xml")
        self.assertEqual(
            self.last_response["Cache-Control"], "public, max-age=31536000, immutable"
        )
        self.assertEqual(self.last_response.streaming, False)
        self.assertEqual(self.last_response.get("Vary"), None)
        self.assertEqual(self.last_response.cookies, {})

    def test_document_is_self_contained_svg(self):
        self.get_svg("green-gold")
        content = self.last_response.content.decode()
        root = ET.fromstring(content)
        self.assertEqual(root.tag, f"{SVG}svg")
        self.assertEqual(root.get("viewBox"), "0 0 1920 1080")
        self.assertEqual(root.get("preserveAspectRatio"), "xMidYMid slice")
        tags = {element.tag for element in root.iter()}
        self.assertEqual({f"{SVG}script", f"{SVG}foreignObject"} & tags, set())
        external_hrefs = [
            value
            for element in root.iter()
            for name, value in element.attrib.items()
            if name.endswith("href") and not value.startswith("#")
        ]
        self.assertEqual(external_hrefs, [])
        external_urls = [
            target
            for target in re.findall(r"url\(\s*([^)]*)\)", content)
            if not target.startswith("#")
        ]
        self.assertEqual(external_urls, [])
        # Motion is CSS, never SMIL, so reduced motion can stop it.
        smil = {f"{SVG}{tag}" for tag in ("animate", "animateMotion", "set")}
        self.assertEqual(smil & tags, set())
        self.assertIn("@media (prefers-reduced-motion: reduce)", content)

    def test_palettes_differ_only_in_their_colours(self):
        self.get_svg("green-gold")
        default = self.last_response.content.decode()
        self.get_svg("navy-green")
        alternative = self.last_response.content.decode()
        for key, colour in NAVY_GREEN.items():
            self.assertEqual(alternative.count(colour), 1)
            alternative = alternative.replace(colour, DEFAULT_PALETTE[key])
        self.assertIn("--bubble-accent: #e8f1f8;", self.last_response.content.decode())
        self.assertEqual(alternative, default)

    def test_stale_revision_redirects_to_current(self):
        current = self.reverse(
            "background", theme="navy-green", revision=self.revision("navy-green")
        )
        self.get("background", theme="navy-green", revision="00000000")
        self.assert_http_302_found(url=current)
        self.assertEqual(self.last_response["Cache-Control"], "public, max-age=60")

    def test_missing_revision_redirects_to_current(self):
        current = self.reverse(
            "background", theme="green-gold", revision=self.revision("green-gold")
        )
        self.get("background-current", theme="green-gold")
        self.assert_http_302_found(url=current)
        self.assertEqual(self.last_response["Cache-Control"], "public, max-age=60")

    def test_unknown_theme(self):
        self.get("background", theme="purple-haze", revision="00000000")
        self.assert_http_404_not_found()
        self.get("background-current", theme="purple-haze")
        self.assert_http_404_not_found()

    def test_view_touches_no_session_site_or_database(self):
        # A bare request has no session, user or site: touching any of them
        # would raise AttributeError.
        request = RequestFactory().get("/")
        with self.assertNumQueries(0):
            response = background(
                request, theme="green-gold", revision=self.revision("green-gold")
            )
        self.assertEqual(response.status_code, 200)

    def test_route_wins_over_a_sitemap_node_with_a_similar_slug(self):
        self.addCleanup(cache.delete, DEHYDRATED_URLPATTERNS_KEY)
        cache.delete(DEHYDRATED_URLPATTERNS_KEY)
        page = Page.objects.create()
        SitemapNode.objects.create(
            title="Backgrounds", slug="_backgrounds", slug_locked=True, object=page
        )
        self.get_svg("green-gold")
        self.assert_http_200_ok()
        self.assertEqual(self.last_response["Content-Type"], "image/svg+xml")


class BackgroundPaletteTests(TestCase):
    def test_default_theme(self):
        self.assertEqual(get_background_palette("green-gold"), DEFAULT_PALETTE)
        self.assertEqual(background_colour("green-gold"), "#0a3920")

    @override_settings(
        TOUCHTECHNOLOGY_BACKGROUND_THEMES={"accent": {"bubble_accent": "#AABBCC"}}
    )
    def test_missing_key_takes_the_default(self):
        self.assertEqual(
            get_background_palette("accent"),
            {**DEFAULT_PALETTE, "bubble_accent": "#AABBCC"},
        )

    @override_settings(
        TOUCHTECHNOLOGY_BACKGROUND_THEMES={"green-gold": {"background_mid": "#123456"}}
    )
    def test_green_gold_may_be_overridden(self):
        self.assertEqual(background_colour("green-gold"), "#123456")

    def test_unknown_theme(self):
        with self.assertRaises(Http404):
            get_background_palette("purple-haze")

    @override_settings(TOUCHTECHNOLOGY_BACKGROUND_THEMES={"navy-green": NAVY_GREEN})
    def test_revision_changes_with_the_palette(self):
        default = background_revision(get_background_palette("green-gold"))
        navy = background_revision(get_background_palette("navy-green"))
        self.assertEqual(len({default, navy}), 2)
        self.assertEqual(re.fullmatch(r"[0-9a-f]{8}", navy).group(), navy)

    def test_revision_changes_with_the_version(self):
        palette = get_background_palette("green-gold")
        with mock.patch(
            "touchtechnology.common.backgrounds.library_version", return_value="1.0"
        ):
            first = background_revision(palette)
        with mock.patch(
            "touchtechnology.common.backgrounds.library_version", return_value="1.1"
        ):
            second = background_revision(palette)
        self.assertEqual(len({first, second}), 2)

    @override_settings(TOUCHTECHNOLOGY_BACKGROUND_THEMES={"twin": DEFAULT_PALETTE})
    def test_two_themes_never_share_an_address(self):
        # The same palette gives the same revision, but the theme names differ.
        self.assertEqual(len({background_url("green-gold"), background_url("twin")}), 2)
        self.assertEqual(
            background_url("twin"),
            f"/_backgrounds/twin.{background_revision(DEFAULT_PALETTE)}.svg",
        )


class BackgroundCheckTests(TestCase):
    def error_ids(self):
        return [message.id for message in check_background_themes(None)]

    def assertThemeRejected(self, theme, palette, error_id):
        with self.settings(TOUCHTECHNOLOGY_BACKGROUND_THEMES={theme: palette}):
            self.assertEqual(self.error_ids(), [error_id])
            self.assertIn(error_id, [m.id for m in checks.run_checks()])
            self.get("background-current", theme=theme)
            self.assert_http_404_not_found()

    def test_silent_when_unset(self):
        self.assertEqual(check_background_themes(None), [])

    @override_settings(TOUCHTECHNOLOGY_BACKGROUND_THEMES={"navy-green": NAVY_GREEN})
    def test_silent_when_valid(self):
        self.assertEqual(check_background_themes(None), [])

    def test_bad_colours(self):
        for colour in BAD_COLOURS:
            with self.subTest(colour=colour):
                self.assertThemeRejected(
                    "bad", {"bubble_accent": colour}, "touchtechnology.common.E005"
                )

    def test_unknown_key(self):
        self.assertThemeRejected(
            "bad", {"bubble_glitter": "#123456"}, "touchtechnology.common.E004"
        )

    def test_bad_theme_id(self):
        self.assertThemeRejected("Bad_Id", {}, "touchtechnology.common.E003")

    @override_settings(TOUCHTECHNOLOGY_BACKGROUND_THEMES=["green-gold"])
    def test_setting_not_a_mapping(self):
        self.assertEqual(self.error_ids(), ["touchtechnology.common.E002"])
