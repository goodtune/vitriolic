"""
End-to-end check that a screenshot never carries the machine's own name.

The demo project shows a host name in the foot of the admin. The e2e
environment in ``tox.ini`` and ``harness/lib.sh`` set it to an invented one.
"""

import re

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.shells import SHELL


@pytest.mark.skipif(SHELL != "explorer", reason="only Explorer has a page footer")
def test_footer_shows_the_invented_host_name(authenticated_page: Page, screenshot_dir):
    """
    The footer of the admin home page ends in ``demo.example``.

    Needs ``VITRIOLIC_DEMO_HOSTNAME``, which the e2e environment sets; without
    it the demo project falls back to the name of the machine.
    """
    footer = authenticated_page.locator("footer.page-foot p")
    expect(footer).to_have_text(re.compile(r" / demo\.example$"))
    footer.scroll_into_view_if_needed()
    authenticated_page.screenshot(path=screenshot_dir / "admin_footer.png")
