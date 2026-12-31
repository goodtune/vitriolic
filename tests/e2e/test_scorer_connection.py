"""
What happens to a scorer's presses when the connection beside the field drops.

Each test asserts the behaviour we want: every press is counted exactly once,
in the score and in the event log. The ones that fail today are marked
``xfail(strict=True)``, so the change that fixes one has to remove its mark.
Only an ``AssertionError`` counts as that failure: a step that merely sets the
scene waits in a way that raises something else, so a test that is itself
broken fails, and is not taken for the fault it describes.

The phone's network is controlled in three ways:

- ``Network.cut`` and ``Network.restore`` stand for the signal: open connections
  break, the event stream's too, and new ones fail until it is back.
- ``answer_next_press`` stands in for a proxy whose server is away.
- ``lose_next_reply`` lets the server handle a press, and drops its answer.

The page's timers run on Playwright's clock, so that three minutes of retries
take seconds (``pass_time``).
"""

import asyncio
import datetime
import re
import time
from contextlib import aclosing, suppress
from unittest import mock

import pytest
from django.contrib.sessions.models import Session
from django.urls import reverse
from django.utils import timezone
from guardian.shortcuts import assign_perm
from playwright.sync_api import Error as PlaywrightError, expect

from tests.e2e.test_compops import (  # noqa: F401
    SCORER_NAMES,
    tournament,
)
from tests.e2e.test_scoreboard_soak import JitterProxy
from tournamentcontrol.competition.compops import sse
from tournamentcontrol.competition.models import Division, Match

# Longer than Datastar's ten retries, which are spent in 181 seconds.
PAST_THE_RETRIES = 240
# Long enough for a page that tries again at least every 30 seconds.
NEXT_TRY = 40

EVENTS_PATH = reverse("compops:scoreboard-events", kwargs=SCORER_NAMES)
FONTS = re.compile(r"^https://fonts\.")
REFRESH_PATH = reverse("compops:scoreboard-board", kwargs=SCORER_NAMES)


def fails_today(reason):
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason)


class Network(JitterProxy):
    """
    The network between the phone and the server. The browser's own offline
    mode refuses new requests, but leaves the open event stream running.
    """

    def __init__(self, host, port):
        super().__init__(host, port, jitter_ms=0)
        self.down = False
        self.open = set()
        # The phone it belongs to, to tell the page as the browser would.
        self.context = None

    async def handle(self, reader, writer):
        if self.down:
            writer.transport.abort()
            return
        self.open.add(writer)
        try:
            await super().handle(reader, writer)
        finally:
            self.open.discard(writer)

    def _break(self):
        for writer in list(self.open):
            writer.transport.abort()

    def cut(self):
        self.down = True
        self.context.set_offline(True)
        self.loop.call_soon_threadsafe(self._break)

    def restore(self):
        self.down = False
        self.context.set_offline(False)

    async def _finish(self):
        self._break()
        tasks = asyncio.all_tasks() - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def stop(self):
        """
        Close every connection before the thread ends, so that the server is
        told the browser has gone, and nothing is left for a closed loop.
        """
        asyncio.run_coroutine_threadsafe(self._finish(), self.loop).result(5)
        super().stop()
        self.thread.join(5)
        self.loop.close()


def is_press(request):
    return request.method == "POST"


def is_event_stream(request):
    return EVENTS_PATH in request.url


def answers_refresh(response):
    """The answer to the 20-second refresh, at the end of any redirects."""
    request = response.request
    while request.redirected_from:
        request = request.redirected_from
    return REFRESH_PATH in request.url and not 300 <= response.status < 400


def pass_time(page, seconds):
    """
    Let ``seconds`` go by on the page. A second at a time, with a moment for
    the network in between: a retry is timed from when the one before it
    failed, and that happens outside the page's clock.
    """
    for _ in range(seconds):
        page.clock.run_for(1000)
        page.wait_for_timeout(20)


def press_plus(page):
    page.get_by_role("button", name="Add one to Australia").click()


def route_next_press(page, answer):
    """Give the next press, and no other request, to ``answer``."""
    pressed = []

    def handler(route):
        if is_press(route.request) and not pressed:
            pressed.append(route)
            answer(route)
        else:
            route.fallback()

    page.route("**/*", handler)


def answer_next_press(page, status):
    """Answer the next press with ``status``; the server never hears of it."""
    route_next_press(page, lambda route: route.fulfill(status=status))


def lose_next_reply(page):
    """Let the server handle the next press, and lose what it answers."""

    def answer(route):
        route.fetch()
        route.abort("connectionreset")

    route_next_press(page, answer)


def wait_for(page, ready):
    """Give ``ready`` a few seconds to be true. The caller asserts what is."""
    deadline = time.monotonic() + 5
    while not ready() and time.monotonic() < deadline:
        page.wait_for_timeout(100)


def assert_counted(page, match, presses):
    """
    The home side has ``presses`` scores, in the match's score, in its event
    log and on the phone.
    """

    def score():
        match.refresh_from_db()
        return match.home_team_progress_score or 0

    wait_for(page, lambda: score() >= presses)
    log = [(event.kind, event.side, event.points) for event in match.events.all()]
    assert (score(), log) == (
        presses,
        [("score", "home", 1)] * presses,
    )
    expect(page.locator("#sc-home-score")).to_have_text(str(presses))


@pytest.fixture
def match(tournament):  # noqa: F811
    return tournament["match"]


@pytest.fixture
def network(asgi_live_server):
    network = Network(asgi_live_server.host, asgi_live_server.port)
    network.url = network.start()
    yield network
    network.stop()


def reload_connected(page):
    """Load the page again, and wait until its event stream is open."""
    with page.expect_response(lambda response: is_event_stream(response.request)):
        page.reload()


@pytest.fixture
def scorer_page(browser, login, network, tournament, django_user_model):  # noqa: F811
    """The scorer's page of Field 1, connected."""
    scorer = django_user_model.objects.create_user(
        username="scorer", password="password"
    )
    assign_perm("competition.score_season", scorer, tournament["season"])
    context = browser.new_context(viewport={"width": 390, "height": 844})
    network.context = context
    # The page's web fonts come from the internet, and it waits for them. The
    # only network that these tests depend on is the one they control.
    context.route(FONTS, lambda route: route.abort())
    page = context.new_page()
    # A page may ask before it is left with scores unsent: leave it.
    page.on("dialog", lambda dialog: dialog.accept())
    try:
        login(page, network.url, "scorer")
        with page.expect_response(lambda response: is_event_stream(response.request)):
            page.goto(network.url + reverse("compops:scorer", kwargs=SCORER_NAMES))
        page.wait_for_selector("#sc-home-score")
        yield page
    finally:
        context.close()


@pytest.fixture
def phone(scorer_page):
    """The scorer's page, with its timers on the test's clock."""
    scorer_page.clock.install()
    reload_connected(scorer_page)
    scorer_page.wait_for_selector("#sc-home-score")
    return scorer_page


@pytest.fixture
def end_streams():
    """
    Return a function that ends every open event stream cleanly, as a server
    process does when it is replaced. A stream opened after that stays open.
    """
    subscribe = sse.subscribe
    ended = []

    async def ending(*args, **kwargs):
        feed = await subscribe(*args, **kwargs)
        before = len(ended)

        async def until_ended():
            async with aclosing(feed):
                # The tick that says it is ready, which sends the snapshot.
                yield await anext(feed)
                while len(ended) == before:
                    await asyncio.sleep(0.05)

        return until_ended()

    with mock.patch.object(sse, "subscribe", ending):
        yield lambda: ended.append(True)


# --- the network goes ------------------------------------------------


def test_a_press_is_counted_after_a_drop_of_a_few_seconds(phone, network, match):
    network.cut()
    press_plus(phone)
    pass_time(phone, 5)
    network.restore()
    pass_time(phone, NEXT_TRY)
    assert_counted(phone, match, 1)


@fails_today("Datastar gives up after ten retries and drops the press")
def test_a_press_is_counted_after_a_drop_longer_than_the_retries(phone, network, match):
    network.cut()
    press_plus(phone)
    pass_time(phone, PAST_THE_RETRIES)
    network.restore()
    pass_time(phone, NEXT_TRY)
    assert_counted(phone, match, 1)


@fails_today("a press cancels the one before it that is still being retried")
def test_every_press_made_offline_is_counted(phone, network, match):
    network.cut()
    for _ in range(3):
        press_plus(phone)
        pass_time(phone, 1)
    network.restore()
    pass_time(phone, NEXT_TRY)
    assert_counted(phone, match, 3)


@fails_today("a press waiting to be sent is only in the page's memory")
def test_a_press_made_offline_survives_a_reload(phone, network, match):
    address = phone.url
    network.cut()
    press_plus(phone)
    pass_time(phone, 1)
    # There is no page to be had without a connection.
    with suppress(PlaywrightError):
        phone.reload()
    network.restore()
    phone.goto(address)
    phone.wait_for_selector("#sc-home-score")
    pass_time(phone, NEXT_TRY)
    assert_counted(phone, match, 1)


# --- the server's answer goes ----------------------------------------


@fails_today("the retry is a new press to the server, which counts it again")
def test_a_press_whose_reply_is_lost_is_counted_once(phone, match):
    lose_next_reply(phone)
    press_plus(phone)
    # It is sent again, whether or not the server knows it for the same one.
    with phone.expect_response(lambda response: is_press(response.request)):
        pass_time(phone, NEXT_TRY)
    assert_counted(phone, match, 1)


@fails_today("only a network failure is retried: an error reply drops the press")
@pytest.mark.parametrize("status", [502, 503])
def test_a_press_answered_with_an_error_is_counted(phone, match, status):
    answer_next_press(phone, status)
    with phone.expect_response(
        lambda response: is_press(response.request) and response.status == status
    ):
        press_plus(phone)
    pass_time(phone, NEXT_TRY)
    assert_counted(phone, match, 1)


# --- the sign-in expires ---------------------------------------------


@fails_today("the press is sent to the sign-in page, which replaces the scorer's")
def test_a_press_made_after_the_sign_in_expired_is_counted_once_signed_in(
    phone, network, match, login
):
    Session.objects.all().delete()
    press_plus(phone)
    pass_time(phone, 2)
    # In another tab, so that the scorer's page keeps what it is holding.
    tab = phone.context.new_page()
    login(tab, network.url, "scorer")
    tab.close()
    pass_time(phone, NEXT_TRY)
    assert_counted(phone, match, 1)


@fails_today("the refresh follows the redirect and shows the sign-in page")
def test_the_refresh_leaves_the_scorers_page_when_the_sign_in_has_expired(phone):
    Session.objects.all().delete()
    with phone.expect_response(answers_refresh) as refresh:
        pass_time(phone, 25)
    refresh.value.finished()
    # A moment for the page to do what it does with the answer.
    phone.wait_for_timeout(500)
    expect(phone.locator("#scorer")).to_be_visible()
    expect(phone.locator('input[name="password"]')).to_have_count(0)


# --- what the page says ----------------------------------------------


@fails_today("the stream counts as connected for as long as it is retried")
def test_the_header_says_when_the_connection_is_down(phone, network):
    phone.wait_for_function(
        "document.querySelector('.sse').innerText.trim() === 'live updates'"
    )
    network.cut()
    pass_time(phone, 30)
    expect(phone.locator(".sse")).to_have_text("reconnecting")


def each_board(reason=None):
    """
    Run a test on each page of the ground that follows its event stream. With
    ``reason``, it fails today on the pages that open the stream in
    ``data-init``. The overlay opens it in ``data-effect``, which runs again
    when the "connected" signal changes, and so opens it again.
    """
    marks = [fails_today(reason)] if reason else []
    return pytest.mark.parametrize(
        "board",
        [
            pytest.param("scorer", marks=marks),
            pytest.param("scoreboard", marks=marks),
            "scoreboard-overlay",
        ],
        indirect=True,
    )


@pytest.fixture
def board(request, phone, network):
    """A page of the ground that follows its event stream (``each_board``)."""
    if request.param != "scorer":
        path = reverse(f"compops:{request.param}", kwargs=SCORER_NAMES)
        with phone.expect_response(lambda response: is_event_stream(response.request)):
            phone.goto(network.url + path)
    return phone


@pytest.fixture
def opened(board):
    """The event streams that the page has opened since the test began."""
    streams = []
    board.on(
        "response",
        lambda response: (
            is_event_stream(response.request)
            and response.status == 200
            and streams.append(response.url)
        ),
    )
    return streams


@each_board()
def test_the_event_stream_reconnects_after_a_drop(board, network, opened):
    network.cut()
    pass_time(board, 5)
    assert opened == []
    network.restore()
    pass_time(board, NEXT_TRY)
    wait_for(board, lambda: opened)
    assert len(opened) == 1


@each_board("only a network failure is retried, and a clean end is not one")
def test_the_event_stream_reconnects_after_a_clean_end(end_streams, board, opened):
    reload_connected(board)
    opened.clear()
    with board.expect_event("requestfinished", is_event_stream):
        end_streams()
    pass_time(board, NEXT_TRY)
    wait_for(board, lambda: opened)
    assert len(opened) == 1


@each_board("only a network failure is retried: an error reply ends the stream")
def test_the_event_stream_reconnects_after_a_502(board, network, opened):
    # The server goes, and its proxy answers the page's first try after that.
    board.route(f"**{EVENTS_PATH}*", lambda route: route.fulfill(status=502), times=1)
    with board.expect_response(
        lambda response: is_event_stream(response.request) and response.status == 502
    ):
        network.cut()
        pass_time(board, 5)
    network.restore()
    pass_time(board, NEXT_TRY)
    wait_for(board, lambda: opened)
    assert len(opened) == 1


# --- the clock -------------------------------------------------------


@pytest.fixture
def started(match):
    """The match's clock, ten minutes into a period of forty."""
    Division.objects.filter(pk=match.stage.division_id).update(
        periods=2, period_minutes=40, break_minutes=5
    )
    started = timezone.now() - datetime.timedelta(minutes=10)
    Match.objects.filter(pk=match.pk).update(clock_started_at=started)
    return started


def seconds_left(page):
    """The time left that the page's clock shows, in seconds."""
    minutes, seconds = page.locator("#sb-time").inner_text().split(":")
    return int(minutes) * 60 + int(seconds)


def assert_clock_is_right(page, started):
    left = 40 * 60 - (timezone.now() - started).total_seconds()
    assert seconds_left(page) == pytest.approx(left, abs=2)


def test_the_clock_is_right_after_the_page_was_suspended_offline(
    started, phone, network
):
    """The browser stops the page's timers, and time goes on without them."""
    phone.wait_for_selector("#sb-time")
    network.cut()
    before = seconds_left(phone)
    phone.clock.fast_forward(120_000)
    phone.wait_for_timeout(1500)
    assert before - seconds_left(phone) == pytest.approx(120, abs=3)


# While a device sleeps, some browsers stop performance.now() as well, though
# the time of day goes on. A test cannot put the device to sleep, so it holds
# performance.now() back by as long.
SLEEP = """
(() => {
  const now = performance.now.bind(performance);
  let slept = 0;
  performance.now = () => now() - slept;
  window.sleepFor = (seconds) => { slept += seconds * 1000; };
})();
"""


@pytest.fixture
def slept(started, scorer_page, network):
    """The scorer's page, just woken from two minutes' sleep with no network."""
    scorer_page.add_init_script(SLEEP)
    reload_connected(scorer_page)
    scorer_page.wait_for_selector("#sb-time")
    assert_clock_is_right(scorer_page, started)
    network.cut()
    scorer_page.evaluate("sleepFor(120)")
    scorer_page.wait_for_timeout(1500)
    return scorer_page


@fails_today("the clock counts on performance.now(), which a sleep can stop")
def test_the_clock_is_right_after_the_device_slept_offline(slept, started):
    assert_clock_is_right(slept, started)


def test_the_clock_is_put_right_when_the_connection_returns(slept, started, network):
    with slept.expect_response(lambda response: is_event_stream(response.request)):
        network.restore()
    slept.wait_for_timeout(1500)
    assert_clock_is_right(slept, started)
