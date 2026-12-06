"""
The animated background, drawn by a browser the way a page uses it: as a CSS
background behind the fallback colour (see docs/backgrounds.md).
"""

import time

import pytest
from playwright.sync_api import Page

from touchtechnology.common.backgrounds import background_colour, background_url

NAVY_GREEN = {
    "background_dark": "#001a33",
    "background_mid": "#002b55",
    "background_light": "#0b4f8a",
    "bubble_primary": "#1f9e5a",
    "bubble_secondary": "#5fd38d",
    "bubble_accent": "#e8f1f8",
    "bubble_highlight": "#ffffff",
}

RATIOS = {
    "16x9": {"width": 1600, "height": 900},
    "9x16": {"width": 540, "height": 960},
    "21x9": {"width": 1680, "height": 720},
}


@pytest.fixture
def themes(settings):
    settings.TOUCHTECHNOLOGY_BACKGROUND_THEMES = {"navy-green": NAVY_GREEN}


def show_background(page: Page, live_server, theme):
    """Fill the page with the theme's background, as the docs' example CSS does."""
    url = live_server.url + background_url(theme)
    page.set_content(
        "<!doctype html><html><body style='margin: 0; height: 100vh; "
        f'background: {background_colour(theme)} url("{url}") '
        "center / cover no-repeat'></body></html>"
    )
    # The CSS background loads on its own; wait until the image has decoded.
    page.evaluate(
        "url => new Promise((resolve, reject) => {"
        " const img = new Image(); img.onload = resolve; img.onerror = reject;"
        " img.src = url; })",
        url,
    )
    # Let the first frames paint.
    time.sleep(1)


@pytest.mark.parametrize("theme", ["green-gold", "navy-green"])
@pytest.mark.parametrize("ratio", list(RATIOS))
def test_background_covers_every_screen_shape(
    page: Page, live_server, transactional_db, themes, screenshot_dir, theme, ratio
):
    page.set_viewport_size(RATIOS[ratio])
    show_background(page, live_server, theme)
    page.screenshot(path=str(screenshot_dir / f"background_{theme}_{ratio}.png"))


def test_background_moves(page: Page, live_server, transactional_db, themes):
    page.set_viewport_size(RATIOS["16x9"])
    show_background(page, live_server, "green-gold")
    first = page.screenshot()
    time.sleep(1.5)
    second = page.screenshot()
    assert first != second


def test_reduced_motion_holds_a_still_picture(
    browser_type,
    browser_type_launch_args,
    live_server,
    transactional_db,
    themes,
    screenshot_dir,
):
    # Chromium does not pass emulated media (``emulate_media``) on to an SVG
    # drawn as an image, but it does pass on the browser's own preference,
    # which is what a viewer's system setting sets. So this test launches a
    # browser that prefers reduced motion.
    args = [*browser_type_launch_args.get("args", []), "--force-prefers-reduced-motion"]
    browser = browser_type.launch(**{**browser_type_launch_args, "args": args})
    try:
        page = browser.new_page(viewport=RATIOS["16x9"])
        show_background(page, live_server, "green-gold")
        first = page.screenshot(
            path=str(screenshot_dir / "background_green-gold_reduced_motion.png")
        )
        time.sleep(1.5)
        second = page.screenshot()
    finally:
        browser.close()
    assert first == second
