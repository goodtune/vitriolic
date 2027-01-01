"""
What happens to a scorer's presses when the connection beside the field drops.

Each test asserts the behaviour we want: every press is counted exactly once,
in the score and in the event log. The big screen's board still has faults of
its own (#794): its tests are marked ``xfail(strict=True)``, so the change that
fixes one has to remove its mark. Only an ``AssertionError`` counts as that failure: a step that merely sets the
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
import uuid
from contextlib import aclosing, suppress
from unittest import mock

import pytest
from django.contrib.sessions.models import Session
from django.urls import reverse
from django.utils import timezone
from guardian.shortcuts import assign_perm, remove_perm
from playwright.sync_api import Error as PlaywrightError, expect

from tests.e2e.test_compops import (  # noqa: F401
    SCORER_NAMES,
    SQUAD,
    tournament,
)
from tests.e2e.test_scoreboard_soak import JitterProxy
from tournamentcontrol.competition.compops import events, scoreboard, sse
from tournamentcontrol.competition.models import (
    Division,
    Match,
    MatchEvent,
    ScorerPress,
    TeamAssociation,
)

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


def presses_kept(page):
    """What the phone has stored of each press, the oldest first."""
    return page.evaluate(
        """() => Object.keys(localStorage)
            .filter((key) => key.startsWith("compops:scorer:press:"))
            .map((key) => JSON.parse(localStorage.getItem(key)))
            .sort((one, other) => one.n - other.n)"""
    )


def keep_press(page, match, user, made):
    """
    Load the page with a score of ``user``'s for ``match`` on the phone, made
    at ``made``. Return it, and the address it is sent to.
    """
    url = reverse(
        "compops:scorer-presses",
        kwargs={
            "competition": SCORER_NAMES["competition"],
            "season": SCORER_NAMES["season"],
            "match_pk": match.pk,
        },
    )
    press = {
        "id": str(uuid.uuid4()),
        "n": 1,
        "match": str(match.pk),
        "url": url,
        "label": "Field 1, earlier",
        "user": str(user.pk),
        "device": "phone-1",
        "kind": "score",
        "side": "home",
        "at": int(made.timestamp() * 1000),
        "known": None,
    }
    page.evaluate(
        "(press) => localStorage.setItem("
        "'compops:scorer:press:' + press.id, JSON.stringify(press))",
        press,
    )
    reload_connected(page)
    return press, url


def sign_in_as_another(page, network, login, season, users):
    """Another scorer signs in on the phone, in another tab."""
    other = users.objects.create_user(username="other", password="password")
    assign_perm("competition.score_season", other, season)
    Session.objects.all().delete()
    tab = page.context.new_page()
    login(tab, network.url, "other")
    tab.close()


def assert_says(page, text):
    """The page has ``text`` in what it says about the scores on this phone."""
    expect(page.locator("#sc-waiting")).to_contain_text(text)


def press_plus_offline(page, network, times=1):
    network.cut()
    for _ in range(times):
        press_plus(page)
    expect(page.locator("#sc-home-score")).to_have_text(str(times))


def score_elsewhere(match, side="away"):
    """Another phone's score, sent to the boards as its press would be."""
    event = match.record_event(MatchEvent.Kind.SCORE, side)
    events.publish(
        match.stage.division.season_id,
        "scoreboard-changed",
        scope=scoreboard.SCOPE,
        ground=match.play_at_id,
        match=match.pk,
    )
    return event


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


def test_a_press_is_counted_after_a_drop_longer_than_the_retries(phone, network, match):
    network.cut()
    press_plus(phone)
    pass_time(phone, PAST_THE_RETRIES)
    network.restore()
    pass_time(phone, NEXT_TRY)
    assert_counted(phone, match, 1)


def test_every_press_made_offline_is_counted(phone, network, match):
    network.cut()
    for _ in range(3):
        press_plus(phone)
        pass_time(phone, 1)
    network.restore()
    pass_time(phone, NEXT_TRY)
    assert_counted(phone, match, 3)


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


def test_a_press_whose_reply_is_lost_is_counted_once(phone, match):
    lose_next_reply(phone)
    press_plus(phone)
    # It is sent again, whether or not the server knows it for the same one.
    with phone.expect_response(lambda response: is_press(response.request)):
        pass_time(phone, NEXT_TRY)
    assert_counted(phone, match, 1)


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


def test_the_refresh_leaves_the_scorers_page_when_the_sign_in_has_expired(phone):
    Session.objects.all().delete()
    with phone.expect_response(answers_refresh):
        pass_time(phone, 25)
    # A moment for the page to do what it does with the answer.
    phone.wait_for_timeout(500)
    expect(phone.locator("#scorer")).to_be_visible()
    expect(phone.locator('input[name="password"]')).to_have_count(0)


# --- what is waiting ---------------------------------------------------


def test_the_page_says_what_is_waiting(phone, network, match, screenshot_dir):
    assert_says(phone, "All scores sent")
    press_plus_offline(phone, network, times=3)
    pass_time(phone, 5)
    assert_says(phone, "3 scores waiting to be sent. Keep scoring.")
    phone.screenshot(path=str(screenshot_dir / "compops_scorer_waiting.png"))
    (first, *_rest) = presses_kept(phone)
    assert sorted(first) == sorted(
        "id n match url label user device kind side at known".split()
    )
    # Long enough to suggest paper, which stops nothing.
    pass_time(phone, 300)
    assert_says(phone, "keep the paper scorecard as well")
    network.restore()
    pass_time(phone, 5)
    assert_counted(phone, match, 3)
    assert_says(phone, "All scores sent")
    assert presses_kept(phone) == []


def test_scores_stay_on_the_page_through_a_live_update(phone, match):
    """Presses cannot be sent, while the event stream goes on."""
    phone.route("**/presses/", lambda route: route.fulfill(status=503))
    press_plus(phone)
    press_plus(phone)
    score_elsewhere(match)
    expect(phone.locator("#sc-away-score")).to_have_text("1")
    expect(phone.locator("#sc-home-score")).to_have_text("2")
    phone.unroute("**/presses/")
    pass_time(phone, NEXT_TRY)
    wait_for(phone, lambda: match.events.count() == 3)
    expect(phone.locator("#sc-home-score")).to_have_text("2")
    assert presses_kept(phone) == []


def test_a_press_is_sent_again_when_its_request_stalls(phone, match):
    stalled = []
    phone.route("**/presses/", stalled.append, times=1)
    press_plus(phone)
    wait_for(phone, lambda: stalled)
    pass_time(phone, NEXT_TRY)
    assert_counted(phone, match, 1)


def test_minus_takes_off_the_score_it_was_pressed_for(phone, network, match):
    """One that waits, then one the server has, and never another phone's."""
    press_plus(phone)
    assert_counted(phone, match, 1)
    expect(phone.locator("#sc-waiting")).to_have_text("All scores sent")
    network.cut()
    press_plus(phone)
    minus = phone.get_by_role("button", name="Take one off Australia")
    minus.click()
    minus.click()
    expect(phone.locator("#sc-home-score")).to_have_text("0")
    expect(minus).to_be_disabled()
    other = match.record_event(MatchEvent.Kind.SCORE, "home")
    network.restore()
    pass_time(phone, 5)
    wait_for(phone, lambda: presses_kept(phone) == [])
    expect(phone.locator("#sc-home-score")).to_have_text("1")
    live = match.events.live().filter(kind=MatchEvent.Kind.SCORE)
    assert list(live) == [other]


def test_a_clock_started_offline_runs_from_the_press(phone, network, match):
    Division.objects.filter(pk=match.stage.division_id).update(
        periods=2, period_minutes=40, break_minutes=5
    )
    type(match.play_at.venue).objects.update(scoreboard_auto_start=False)
    reload_connected(phone)
    network.cut()
    phone.get_by_role("button", name="Start the clock").click()
    (press,) = presses_kept(phone)
    expect(phone.get_by_role("button", name="Start the clock")).to_be_hidden()
    pass_time(phone, 60)
    assert seconds_left(phone) == pytest.approx(39 * 60, abs=3)
    network.restore()
    pass_time(phone, 5)
    wait_for(phone, lambda: presses_kept(phone) == [])
    match.refresh_from_db()
    assert match.clock_started_at.timestamp() == pytest.approx(
        min(press["at"] / 1000, time.time()), abs=65
    )


def test_a_refused_press_is_listed_until_it_is_dismissed(phone, network, match):
    press_plus(phone)
    assert_counted(phone, match, 1)
    expect(phone.locator("#sc-waiting")).to_have_text("All scores sent")
    # The reply comes before the live update with the score's event, which the
    # "−" has to name for the server to refuse it once the event is gone.
    row = phone.locator(".sc-row", has=phone.locator("#sc-home-score"))
    expect(row).to_have_attribute("data-score", "1")
    network.cut()
    phone.get_by_role("button", name="Take one off Australia").click()
    match.events.all().delete()
    network.restore()
    pass_time(phone, 5)
    assert_says(phone, "Taking one off Australia")
    assert_says(phone, "There is no such score in this match.")
    reload_connected(phone)
    assert_says(phone, "There is no such score in this match.")
    phone.get_by_role("button", name="Dismiss").click()
    expect(phone.locator("#sc-waiting")).to_have_text("All scores sent")


def test_scores_of_an_earlier_match_are_sent_and_named(phone, network, tournament):  # noqa: F811
    match, upcoming = tournament["match"], tournament["upcoming"]
    press_plus_offline(phone, network, times=2)
    # The next match takes the board while the phone has no connection.
    Match.objects.filter(pk=match.pk).update(home_team_score=2, away_team_score=0)
    Match.objects.filter(pk=upcoming.pk).update(
        datetime=timezone.now() - datetime.timedelta(minutes=1)
    )
    phone.route("**/presses/", lambda route: route.fulfill(status=503))
    network.restore()
    pass_time(phone, 5)
    expect(phone.locator("#scorer")).to_have_attribute("data-match", str(upcoming.pk))
    assert_says(phone, "2 scores for Field 1, ")
    phone.unroute("**/presses/")
    pass_time(phone, NEXT_TRY)
    wait_for(phone, lambda: presses_kept(phone) == [])
    assert (match.events.count(), upcoming.events.count()) == (2, 0)


# --- who scored, before the score is sent -------------------------------


def player(match, number):
    return TeamAssociation.objects.get(team=match.home_team, number=number)


def question(page):
    return page.locator("#sc-pick-home")


def name(page, who):
    """Answer the question, which has to be there, with ``who``."""
    question(page).get_by_role("button", name=who, exact=True).click()
    expect(question(page)).to_be_hidden()


def assert_named(page, who):
    expect(page.locator(".sc-who").first.locator("span")).to_have_text(who)


def reconnect_and_send(page, network):
    network.restore()
    pass_time(page, 5)
    wait_for(page, lambda: presses_kept(page) == [])
    expect(page.locator("#sc-waiting")).to_have_text("All scores sent")


def players_named(match):
    """Who is named for each of the match's events, the oldest first."""
    return list(match.events.order_by("pk").values_list("player", flat=True))


def test_a_score_is_named_before_it_is_sent(phone, network, match, screenshot_dir):
    last = player(match, SQUAD)
    press_plus_offline(phone, network)
    expect(question(phone).get_by_role("button")).to_have_count(SQUAD + 2)
    pass_time(phone, 5)
    assert_says(phone, "1 score waiting to be sent. Keep scoring.")
    # A full squad does not squeeze what is waiting out of sight.
    hidden = phone.locator("#sc-waiting").evaluate(
        "(strip) => strip.scrollHeight - strip.clientHeight"
    )
    assert hidden == 0
    phone.screenshot(path=str(screenshot_dir / "compops_scorer_waiting_who_scored.png"))
    # The last of a full squad can be reached above what is waiting.
    name(phone, last.numbered_name)
    assert_named(phone, last.numbered_name)
    phone.screenshot(path=str(screenshot_dir / "compops_scorer_waiting_named.png"))
    assert_says(phone, "1 score waiting to be sent. Keep scoring.")
    score, named = presses_kept(phone)
    assert (named["press"], named["player"]) == (score["id"], str(last.person_id))
    stored = phone.evaluate("JSON.stringify(localStorage)")
    assert (last.person.first_name in stored, last.person.last_name in stored) == (
        False,
        False,
    )
    reconnect_and_send(phone, network)
    assert_counted(phone, match, 1)
    assert players_named(match) == [last.person_id]
    assert_named(phone, last.numbered_name)


def test_a_waiting_name_can_be_changed_and_cleared(phone, network, match):
    seven, nine = player(match, 7), player(match, 9)
    press_plus_offline(phone, network, times=2)
    name(phone, seven.numbered_name)
    phone.get_by_role("button", name="Change").click()
    expect(question(phone).locator(".sc-player.on")).to_have_text(seven.numbered_name)
    name(phone, nine.numbered_name)
    assert_named(phone, nine.numbered_name)
    # Only the last answer is sent.
    assert [press["kind"] for press in presses_kept(phone)] == [
        "score",
        "score",
        "player",
    ]
    phone.get_by_role("button", name="Change").click()
    question(phone).get_by_role("button", name="Skip").click()
    expect(question(phone)).to_be_hidden()
    assert_named(phone, nine.numbered_name)
    phone.get_by_role("button", name="Change").click()
    name(phone, "Nobody named")
    assert_named(phone, "Scorer not named")
    phone.get_by_role("button", name="Who scored?").click()
    name(phone, seven.numbered_name)
    reconnect_and_send(phone, network)
    assert_counted(phone, match, 2)
    assert players_named(match) == [None, seven.person_id]


def test_a_name_the_server_has_can_be_cleared_offline(phone, network, match):
    seven = player(match, 7)
    press_plus(phone)
    name(phone, seven.numbered_name)
    wait_for(phone, lambda: players_named(match) == [seven.person_id])
    expect(phone.locator("#sc-waiting")).to_have_text("All scores sent")
    network.cut()
    phone.get_by_role("button", name="Change").click()
    name(phone, "Nobody named")
    assert_named(phone, "Scorer not named")
    pass_time(phone, 5)
    assert_says(phone, "1 name waiting to be sent. Keep scoring.")
    reconnect_and_send(phone, network)
    assert players_named(match) == [None]


def test_a_score_taken_off_before_it_is_sent_takes_its_name(phone, network, match):
    seven, nine = player(match, 7), player(match, 9)
    press_plus_offline(phone, network)
    name(phone, seven.numbered_name)
    press_plus(phone)
    name(phone, nine.numbered_name)
    phone.get_by_role("button", name="Take one off Australia").click()
    expect(phone.locator("#sc-home-score")).to_have_text("1")
    # The one before is the latest again, with its own name.
    assert_named(phone, seven.numbered_name)
    reconnect_and_send(phone, network)
    expect(phone.locator("#sc-home-score")).to_have_text("1")
    first, second, taken_off = match.events.order_by("pk")
    assert (first.player_id, second.player_id) == (seven.person_id, None)
    assert taken_off.reverses == second


def test_taking_a_score_off_closes_its_question(phone, network):
    press_plus_offline(phone, network)
    expect(question(phone)).to_be_visible()
    phone.get_by_role("button", name="Take one off Australia").click()
    expect(question(phone)).to_be_hidden()
    expect(phone.locator(".sc-who").first).to_be_hidden()


def test_a_name_for_a_player_who_has_left_the_team_is_refused(phone, network, match):
    seven = player(match, 7)
    press_plus_offline(phone, network)
    name(phone, seven.numbered_name)
    seven.delete()
    network.restore()
    pass_time(phone, 5)
    assert_says(
        phone,
        "Who scored for Australia was not saved: "
        "This person does not play for that team. The score still counts",
    )
    assert_counted(phone, match, 1)
    assert players_named(match) == [None]
    assert_named(phone, "Scorer not named")


def test_a_team_with_no_players_is_not_asked_about_offline(phone, network, match):
    match.away_team.people.update(is_player=False)
    reload_connected(phone)
    network.cut()
    phone.get_by_role("button", name="Add one to New Zealand").click()
    expect(phone.locator("#sc-away-score")).to_have_text("1")
    expect(phone.get_by_role("button", name="Who scored?")).to_have_count(0)
    expect(phone.get_by_role("button", name="Skip")).to_have_count(0)


def test_a_scorer_who_turned_the_question_off_is_not_asked_offline(phone, network):
    phone.locator(".sc-ask").click()
    press_plus_offline(phone, network)
    expect(question(phone)).to_be_hidden()
    phone.get_by_role("button", name="Who scored?").click()
    expect(question(phone)).to_be_visible()


def test_the_question_stays_while_its_score_is_sent(phone, network, match):
    """It is about the same score after as before, and then goes with it."""
    seven = player(match, 7)
    press_plus_offline(phone, network)
    expect(question(phone)).to_be_visible()
    reconnect_and_send(phone, network)
    row = phone.locator(".sc-row", has=phone.locator("#sc-home-score"))
    expect(row).to_have_attribute("data-score", "1")
    expect(question(phone)).to_be_visible()
    # Another team's score changes nothing for this one.
    score_elsewhere(match)
    expect(phone.locator("#sc-away-score")).to_have_text("1")
    expect(question(phone)).to_be_visible()
    # A later score does: an answer must not land on it.
    score_elsewhere(match, "home")
    expect(phone.locator("#sc-home-score")).to_have_text("2")
    expect(question(phone)).to_be_hidden()
    phone.get_by_role("button", name="Who scored?").first.click()
    name(phone, seven.numbered_name)
    wait_for(phone, lambda: seven.person_id in players_named(match))
    assert players_named(match) == [None, None, seven.person_id]


def test_the_overlay_does_not_announce_a_name_that_arrives_late(
    phone, page, network, match, asgi_live_server
):
    page.goto(
        asgi_live_server.url
        + reverse("compops:scoreboard-overlay", kwargs=SCORER_NAMES)
    )
    seven, nine = player(match, 7), player(match, 9)
    press_plus(phone)
    assert_counted(phone, match, 1)
    expect(phone.locator("#sc-waiting")).to_have_text("All scores sent")
    network.cut()
    name(phone, seven.numbered_name)
    make_late(phone)
    reconnect_and_send(phone, network)
    assert players_named(match) == [seven.person_id]
    expect(page.locator("#sb-home-score")).to_have_text("1")
    expect(page.locator("#sb-scored")).to_have_count(0)
    # The next, named in time, is announced, so the overlay was following.
    press_plus(phone)
    name(phone, nine.numbered_name)
    expect(page.locator("#sb-scored")).to_have_count(1)
    expect(page.locator("#sb-scored")).to_contain_text(nine.person.last_name)


# --- when the scorer has to choose -------------------------------------


def make_late(page):
    """Make what waits on the phone a minute older, by the server's clock too."""
    for press in presses_kept(page):
        press["at"] -= 60_000
        page.evaluate(
            "(press) => localStorage.setItem("
            "'compops:scorer:press:' + press.id, JSON.stringify(press))",
            press,
        )


@pytest.fixture
def changed(phone, network, match):
    """Two scores waited on this phone while another phone scored one."""
    press_plus_offline(phone, network, times=2)
    make_late(phone)
    score_elsewhere(match, "home")
    network.restore()
    pass_time(phone, 5)
    assert_says(phone, "was changed elsewhere")
    assert match.events.count() == 1
    return phone


def test_scores_can_be_added_to_a_score_changed_elsewhere(
    changed, match, screenshot_dir
):
    assert_says(changed, "Without yours it is Australia 1,")
    assert_says(changed, "2 scores of yours are waiting.")
    changed.screenshot(path=str(screenshot_dir / "compops_scorer_changed.png"))
    changed.get_by_role("button", name="Add mine").click()
    assert_counted(changed, match, 3)
    expect(changed.locator("#sc-waiting")).to_have_text("All scores sent")


def test_scores_can_be_discarded_for_a_score_changed_elsewhere(changed, match):
    changed.get_by_role("button", name="Discard mine").click()
    assert_counted(changed, match, 1)
    assert presses_kept(changed) == []


@pytest.fixture
def handed_over(phone, network, match, login, tournament, django_user_model):  # noqa: F811
    """One scorer's score waits on a phone where another has signed in."""
    other = django_user_model.objects.create_user(username="other", password="password")
    assign_perm("competition.score_season", other, tournament["season"])
    press_plus_offline(phone, network)
    Session.objects.all().delete()
    network.restore()
    pass_time(phone, 2)
    assert_says(phone, "Sign in again to send 1 score")
    tab = phone.context.new_page()
    login(tab, network.url, "other")
    tab.close()
    pass_time(phone, NEXT_TRY)
    assert_says(phone, "1 score by another scorer is on this phone, not sent.")
    assert match.events.count() == 0
    return phone


def test_another_scorers_scores_are_sent_only_when_taken_over(handed_over, match):
    handed_over.get_by_role("button", name="Send as mine").click()
    assert_counted(handed_over, match, 1)
    assert ScorerPress.objects.get().user.username == "other"


def test_another_scorers_scores_can_be_left_for_them(handed_over, match):
    handed_over.get_by_role("button", name="Leave them").click()
    assert_says(handed_over, "1 score is left for the scorer who made them.")
    # The new scorer's own are sent.
    press_plus(handed_over)
    assert_counted(handed_over, match, 1)
    (press,) = presses_kept(handed_over)
    scorer = ScorerPress.objects.get().user
    assert (scorer.username, press["user"] == str(scorer.pk)) == ("other", False)


def test_presses_more_than_twelve_hours_old_are_not_sent_unasked(phone, network, match):
    press_plus_offline(phone, network)
    (press,) = presses_kept(phone)
    press["at"] -= 13 * 3600 * 1000
    phone.evaluate(
        "(press) => localStorage.setItem("
        "'compops:scorer:press:' + press.id, JSON.stringify(press))",
        press,
    )
    network.restore()
    pass_time(phone, NEXT_TRY)
    assert_says(phone, "1 score is more than 12 hours old, and not sent.")
    assert match.events.count() == 0
    phone.get_by_role("button", name="Send", exact=True).click()
    assert_counted(phone, match, 1)


def test_a_score_the_server_has_is_not_offered_to_another_scorer(
    phone,
    network,
    match,
    login,
    tournament,  # noqa: F811
    django_user_model,
):
    """The server took it and the reply was lost: to send it again is wrong."""
    # Whatever is sent after it gets no further until the scorer has changed.
    phone.route("**/presses/", lambda route: route.fulfill(status=503))
    lose_next_reply(phone)
    press_plus(phone)
    wait_for(phone, lambda: match.events.count() == 1)
    sign_in_as_another(phone, network, login, tournament["season"], django_user_model)
    phone.unroute("**/presses/")
    # The page is brought up to date, and then says who is signed in.
    reload_connected(phone)
    pass_time(phone, 5)
    expect(phone.locator("#sc-waiting")).to_have_text("All scores sent")
    assert_counted(phone, match, 1)
    # It is kept for the scorer who made it, to be told what became of it.
    assert len(presses_kept(phone)) == 1


def test_a_taken_over_score_the_server_has_is_not_called_uncounted(
    phone,
    network,
    login,
    tournament,  # noqa: F811
    django_user_model,
):
    """For a match not on the page, which cannot tell that it was counted."""
    upcoming = tournament["upcoming"]
    scorer = django_user_model.objects.get(username="scorer")
    press, _url = keep_press(phone, upcoming, scorer, timezone.now())
    wait_for(phone, lambda: upcoming.events.count() == 1)
    sign_in_as_another(phone, network, login, tournament["season"], django_user_model)
    # As it would be had the reply been lost.
    phone.evaluate(
        "(press) => localStorage.setItem("
        "'compops:scorer:press:' + press.id, JSON.stringify(press))",
        press,
    )
    reload_connected(phone)
    # Only what needs asking is on the phone: nothing is said to be all sent.
    expect(phone.locator("#sc-waiting")).not_to_contain_text("All scores sent")
    phone.get_by_role("button", name="Send as mine").click()
    assert_says(phone, "had already reached the server")
    assert_says(phone, "Check the score before adding it again.")
    expect(phone.locator("#sc-waiting")).not_to_contain_text("not counted")
    assert upcoming.events.count() == 1


# --- two matches at once -----------------------------------------------


@pytest.mark.parametrize("status", [403, 404])
def test_a_press_is_sent_at_once_while_another_matchs_is_held(
    phone,
    match,
    tournament,  # noqa: F811
    django_user_model,
    status,
):
    url = reverse(
        "compops:scorer-presses",
        kwargs={
            "competition": SCORER_NAMES["competition"],
            "season": SCORER_NAMES["season"],
            "match_pk": tournament["upcoming"].pk,
        },
    )
    body = '{"error": "not-allowed", "reason": "No."}'
    phone.route(f"**{url}", lambda route: route.fulfill(status=status, body=body))
    scorer = django_user_model.objects.get(username="scorer")
    keep_press(phone, tournament["upcoming"], scorer, timezone.now())
    assert_says(phone, "held on this phone" if status == 404 else "could not be sent")
    # What the page sends as it connects is over.
    expect(phone.locator(".sse")).to_have_text("live updates")
    phone.wait_for_timeout(1000)
    # No time is passed on the page's clock: a few seconds of its own do.
    press_plus(phone)
    assert_counted(phone, match, 1)
    assert len(presses_kept(phone)) == 1


def test_an_answer_given_while_a_press_is_being_sent_is_acted_on(
    phone,
    match,
    tournament,  # noqa: F811
    django_user_model,
):
    upcoming = tournament["upcoming"]
    scorer = django_user_model.objects.get(username="scorer")
    made = timezone.now() - datetime.timedelta(hours=13)
    keep_press(phone, upcoming, scorer, made)
    assert_says(phone, "more than 12 hours old")
    being_sent = []
    phone.route("**/presses/", being_sent.append, times=1)
    press_plus(phone)
    wait_for(phone, lambda: being_sent)
    phone.get_by_role("button", name="Send", exact=True).click()
    being_sent[0].continue_()
    wait_for(phone, lambda: upcoming.events.count() == 1)
    assert upcoming.events.count() == 1
    assert_counted(phone, match, 1)
    expect(phone.locator("#sc-waiting")).to_have_text("All scores sent")


# --- when they cannot be sent ------------------------------------------


def test_signed_out_the_page_links_to_sign_in(phone, network, screenshot_dir):
    Session.objects.all().delete()
    press_plus(phone)
    link = phone.get_by_role("link", name="Sign in again to send 1 score")
    expect(link).to_be_visible()
    phone.screenshot(path=str(screenshot_dir / "compops_scorer_signed_out.png"))
    with phone.context.expect_page() as opened:
        link.click()
    expect(opened.value.locator('input[name="password"]')).to_be_visible()
    expect(phone.locator("#sc-home-score")).to_have_text("1")


def test_scores_are_held_when_the_scorer_may_no_longer_score(
    phone,
    match,
    tournament,  # noqa: F811
    django_user_model,
):
    scorer = django_user_model.objects.get(username="scorer")
    remove_perm("competition.score_season", scorer, tournament["season"])
    press_plus(phone)
    assert_says(phone, "1 score could not be sent. You may not keep the score")
    assign_perm("competition.score_season", scorer, tournament["season"])
    pass_time(phone, NEXT_TRY)
    assert_counted(phone, match, 1)


def test_scores_are_held_while_the_server_has_no_address_for_them(phone, match):
    """As after a rollback: nothing is sent to the buttons' old addresses."""
    posted = []
    phone.on(
        "request", lambda request: is_press(request) and posted.append(request.url)
    )
    phone.route("**/presses/", lambda route: route.fulfill(status=404))
    press_plus(phone)
    assert_says(phone, "1 score is held on this phone")
    pass_time(phone, NEXT_TRY)
    assert {url.rsplit("/", 2)[1] for url in posted} == {"presses"}
    assert match.events.count() == 0
    phone.unroute("**/presses/")
    pass_time(phone, NEXT_TRY)
    assert_counted(phone, match, 1)


@pytest.mark.parametrize("old", ["script", "markup"])
def test_an_old_page_goes_on_using_the_buttons_addresses(scorer_page, match, old):
    """New markup with the script before this one, or the other way round."""
    if old == "script":
        scorer_page.route("**/scorer.js*", lambda route: route.fulfill(body=""))
        reload_connected(scorer_page)
    else:
        # Once the event stream has drawn the page, which would put it back.
        expect(scorer_page.locator(".sse")).to_have_text("live updates")
        scorer_page.evaluate(
            "document.getElementById('scorer').removeAttribute('data-presses-url')"
        )
    with scorer_page.expect_request(lambda request: "/home/up/" in request.url):
        press_plus(scorer_page)
    assert_counted(scorer_page, match, 1)
    assert ScorerPress.objects.count() == 0


def test_presses_are_kept_in_memory_when_the_browser_stores_nothing(
    scorer_page, network, match
):
    scorer_page.add_init_script(
        "Storage.prototype.setItem = () => { throw new Error('full'); }"
    )
    scorer_page.clock.install()
    reload_connected(scorer_page)
    press_plus_offline(scorer_page, network, times=2)
    assert_says(scorer_page, "If you close this page, those not sent are lost.")
    assert presses_kept(scorer_page) == []
    network.restore()
    pass_time(scorer_page, 5)
    assert_counted(scorer_page, match, 2)


# --- what the page says ----------------------------------------------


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
    ``reason``, it fails today on the big screen's board, which does not ask
    Datastar to try again as the scorer's page does. The overlay opens its
    stream in ``data-effect``, which runs again when the "connected" signal
    changes, and so opens it again.
    """
    marks = [fails_today(reason)] if reason else []
    return pytest.mark.parametrize(
        "board",
        [
            "scorer",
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


@each_board("#794: only a network failure is retried, and a clean end is not one")
def test_the_event_stream_reconnects_after_a_clean_end(end_streams, board, opened):
    reload_connected(board)
    opened.clear()
    with board.expect_event("requestfinished", is_event_stream):
        end_streams()
    pass_time(board, NEXT_TRY)
    wait_for(board, lambda: opened)
    assert len(opened) == 1


@each_board("#794: only a network failure is retried: an error ends the stream")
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


def test_the_clock_is_right_after_the_device_slept_offline(slept, started):
    assert_clock_is_right(slept, started)


def test_a_press_made_after_the_device_slept_offline_has_the_right_time(slept):
    press_plus(slept)
    (press,) = presses_kept(slept)
    assert press["at"] / 1000 == pytest.approx(time.time(), abs=2)


def test_the_clock_is_put_right_when_the_connection_returns(slept, started, network):
    with slept.expect_response(lambda response: is_event_stream(response.request)):
        network.restore()
    slept.wait_for_timeout(1500)
    assert_clock_is_right(slept, started)
