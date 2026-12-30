"""
The two pages that authorise a season with YouTube answer as the season's edit
page does, and complete Google's web server flow: one sends the user to Google,
the other takes the reply. Google's token endpoint is mocked throughout.
"""

import base64
import hashlib
from unittest import mock
from urllib.parse import parse_qs, parse_qsl, urlsplit

import responses
from django.contrib import messages
from django.contrib.messages import Message
from django.contrib.messages.test import MessagesTestMixin
from django.test import override_settings
from guardian.shortcuts import assign_perm, remove_perm
from test_plus import TestCase

from touchtechnology.admin.sites import site
from touchtechnology.admin.tests.shells import per_shell
from touchtechnology.admin.tests.tenancy import as_tenant
from touchtechnology.common.tests.factories import UserFactory
from tournamentcontrol.competition.models import Season
from tournamentcontrol.competition.tests import factories
from tournamentcontrol.competition.tests.test_live_stream_transition import (
    YOUTUBE_SEASON,
)

TOKEN_URL = "https://oauth2.googleapis.com/token"
CHANGE_SEASON = "competition.change_season"
SECURE = {"secure": True}

SCOPES = [
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtubepartner",
]

NEVER_AUTHORISED = {
    **YOUTUBE_SEASON,
    "live_stream_token": None,
    "live_stream_refresh_token": None,
    "live_stream_token_uri": None,
    "live_stream_scopes": None,
}

NOT_COMPLETED = Message(
    messages.ERROR,
    "The YouTube authorisation could not be completed, so nothing was saved. "
    "Start again from the YouTube button on the seasons list.",
)
HIDDEN = Message(
    messages.ERROR,
    'Attempt to access component "Tournament Control" is not allowed for this tenant.',
)


class AuthoriseMixin(MessagesTestMixin):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.season = factories.SeasonFactory.create(**NEVER_AUTHORISED)
        cls.other = factories.SeasonFactory.create(
            competition=cls.season.competition, **NEVER_AUTHORISED
        )
        cls.staff = UserFactory.create(is_staff=True)
        cls.editor = UserFactory.create(is_staff=True, email="editor@example.com")
        assign_perm(CHANGE_SEASON, cls.editor, cls.season)
        cls.seasons_list = f"{cls.season.competition.urls['edit']}#seasons-tab"

    def setUp(self):
        super().setUp()
        self.google = responses.RequestsMock(assert_all_requests_are_fired=False)
        self.google.start()
        self.addCleanup(self.google.stop, allow_assert=False)
        self.token = self.google.post(
            TOKEN_URL,
            json={
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "token_type": "Bearer",
                "expires_in": 3599,
                "scope": " ".join(SCOPES),
            },
        )

    def authorise(self, season=None, **extra):
        """Open the page for ``season``; the parameters Google is sent."""
        season = season or self.season
        self.get(
            "admin:fixja:competition:season:authorize",
            season.competition_id,
            season.pk,
            extra={**SECURE, **extra},
        )
        self.assert_http_302_found()
        url = urlsplit(self.last_response["Location"])
        self.assertEqual(url.netloc, "accounts.google.com")
        return dict(parse_qsl(url.query))

    def come_back(self, extra=None, **data):
        self.get(
            "admin:fixja:youtube-callback",
            data=data,
            extra={**SECURE, **(extra or {})},
        )

    def saved(self, season):
        return Season.objects.values_list(
            "live_stream_refresh_token",
            "live_stream_token_uri",
            "live_stream_client_id",
            "live_stream_client_secret",
            "live_stream_scopes",
        ).get(pk=season.pk)

    def assertAuthorised(self, season):
        self.assertEqual(
            self.saved(season),
            ("new-refresh", TOKEN_URL, "c.apps.googleusercontent.com", "s", SCOPES),
        )

    def assertNeverAuthorised(self, season):
        self.assertEqual(
            self.saved(season),
            (None, None, "c.apps.googleusercontent.com", "s", None),
        )

    def assertNotCompleted(self, url=None, exchanges=0):
        self.assert_http_302_found(url=url or self.seasons_list)
        self.assertMessages(self.last_response, [NOT_COMPLETED])
        self.assertEqual(self.token.call_count, exchanges)
        self.assertNeverAuthorised(self.season)
        self.assertNeverAuthorised(self.other)


class SamePagesTests(AuthoriseMixin, TestCase):
    """Who may open the pages, with the season's edit page as the reference."""

    def statuses(self, season, competition=None):
        args = ((competition or season.competition).pk, season.pk)
        res = []
        for name in ("edit", "authorize"):
            self.get(f"admin:fixja:competition:season:{name}", *args, extra=SECURE)
            res.append(self.last_response.status_code)
        return res

    def test_anonymous_visitor_signs_in(self):
        self.assertLoginRequired(
            "admin:fixja:competition:season:authorize",
            self.season.competition_id,
            self.season.pk,
        )
        self.assertLoginRequired("admin:fixja:youtube-callback")

    def test_same_answer_as_the_edit_page(self):
        elsewhere = UserFactory.create(is_staff=True)
        assign_perm(CHANGE_SEASON, elsewhere, self.other)
        sitewide = UserFactory.create(is_staff=True)
        assign_perm(CHANGE_SEASON, sitewide)
        not_staff = UserFactory.create()
        assign_perm(CHANGE_SEASON, not_staff)
        cases = {
            "not staff": (not_staff, [302, 302]),
            "staff": (self.staff, [403, 403]),
            "another season": (elsewhere, [403, 403]),
            "this season": (self.editor, [200, 302]),
            "site-wide": (sitewide, [200, 302]),
            "superuser": (
                UserFactory.create(is_staff=True, is_superuser=True),
                [200, 302],
            ),
        }
        for name, (user, expected) in cases.items():
            with self.subTest(name):
                self.client.force_login(user)
                self.assertEqual(self.statuses(self.season), expected)

    def test_season_of_another_competition(self):
        competition = factories.CompetitionFactory.create()
        self.client.force_login(self.editor)
        self.assertEqual(self.statuses(self.season, competition), [404, 404])

    def test_callback_asks_for_the_same_permission(self):
        self.client.force_login(self.editor)
        sent = self.authorise()
        remove_perm(CHANGE_SEASON, self.editor, self.season)

        self.come_back(code="c0de", state=sent["state"])

        self.assert_http_403_forbidden()
        self.assertEqual(self.token.call_count, 0)
        self.assertNeverAuthorised(self.season)

    def test_callback_for_a_season_that_is_gone(self):
        self.client.force_login(self.editor)
        sent = self.authorise()
        Season.objects.filter(pk=self.season.pk).delete()

        self.come_back(code="c0de", state=sent["state"])

        self.assert_http_404_not_found()

    @mock.patch("touchtechnology.admin.base.SITEMAP_HTTPS_OPTION", True)
    def test_site_served_over_https_only(self):
        self.client.force_login(self.editor)
        for name in ("edit", "authorize"):
            with self.subTest(name):
                url = self.reverse(
                    f"admin:fixja:competition:season:{name}",
                    self.season.competition_id,
                    self.season.pk,
                )
                self.get(url, extra={"HTTP_HOST": "testserver"})
                self.assert_http_302_found(url=f"https://testserver{url}")

    def test_client_details_missing(self):
        Season.objects.filter(pk=self.season.pk).update(live_stream_client_id="")
        self.client.force_login(self.editor)
        self.get(
            "admin:fixja:competition:season:authorize",
            self.season.competition_id,
            self.season.pk,
            extra=SECURE,
        )
        self.assert_http_302_found(url=self.season.urls["edit"])
        self.assertMessages(
            self.last_response,
            [Message(messages.ERROR, "OAuth2 application is not configured.")],
        )


@as_tenant
class HiddenComponentTests(AuthoriseMixin, TestCase):
    def test_component_hidden_for_the_tenant(self):
        self.client.force_login(self.editor)
        sent = self.authorise()
        with mock.patch.object(site, "_hidden_component", return_value=True):
            for name in ("edit", "authorize"):
                with self.subTest(name):
                    self.get(
                        f"admin:fixja:competition:season:{name}",
                        self.season.competition_id,
                        self.season.pk,
                        extra=SECURE,
                    )
                    self.assert_http_302_found(url=self.reverse("admin:index"))
            self.come_back(code="c0de", state=sent["state"])

        self.assert_http_302_found(url=self.reverse("admin:index"))
        self.assertMessages(self.last_response, [HIDDEN] * 3)
        self.assertEqual(self.token.call_count, 0)
        self.assertNeverAuthorised(self.season)


@per_shell
class AuthoriseFromTheListTests(AuthoriseMixin, TestCase):
    def test_from_the_seasons_list_to_a_saved_authorisation(self):
        sitewide = UserFactory.create(is_staff=True, email="editor@example.com")
        for perm in ("change_competition", "view_competition", "change_season"):
            assign_perm(f"competition.{perm}", sitewide)
        self.client.force_login(sitewide)
        link = self.reverse(
            "admin:fixja:competition:season:authorize",
            self.season.competition_id,
            self.season.pk,
        )
        self.get(self.season.competition.urls["edit"], extra=SECURE)
        self.assertResponseContains(f'href="{link}"', html=False)

        sent = self.authorise()
        self.assertEqual(
            {
                name: sent[name]
                for name in ("redirect_uri", "access_type", "prompt", "login_hint")
            },
            {
                "redirect_uri": (
                    f"https://testserver{self.reverse('admin:fixja:youtube-callback')}"
                ),
                "access_type": "offline",
                "prompt": "consent",
                "login_hint": "editor@example.com",
            },
        )

        self.come_back(code="c0de", state=sent["state"])

        self.assert_http_302_found(url=self.season.urls["edit"])
        self.assertMessages(self.last_response, [])
        self.assertAuthorised(self.season)
        self.assertNeverAuthorised(self.other)

        # Google checks that the reply is redeemed by whoever asked for it.
        [call] = self.google.calls
        redeemed = parse_qs(call.request.body)
        self.assertEqual(redeemed["code"], ["c0de"])
        self.assertEqual(redeemed["redirect_uri"], [sent["redirect_uri"]])
        digest = hashlib.sha256(redeemed["code_verifier"][0].encode()).digest()
        self.assertEqual(
            base64.urlsafe_b64encode(digest).decode().rstrip("="),
            sent["code_challenge"],
        )


class ComeBackTests(AuthoriseMixin, TestCase):
    """What the callback does with each reply."""

    def setUp(self):
        super().setUp()
        self.competitions = self.reverse("admin:fixja:competition:list")
        self.client.force_login(self.editor)

    def test_consent_refused(self):
        sent = self.authorise()
        self.come_back(error="access_denied", state=sent["state"])
        self.assertNotCompleted()

    def test_reply_without_a_state(self):
        self.authorise()
        self.come_back(code="c0de")
        self.assertNotCompleted()

    def test_reply_with_another_state(self):
        self.authorise()
        self.come_back(code="c0de", state="another")
        self.assertNotCompleted()

    def test_reply_without_a_code(self):
        sent = self.authorise()
        self.come_back(state=sent["state"])
        self.assertNotCompleted()

    def test_reply_nobody_asked_for(self):
        self.come_back(code="c0de", state="another")
        self.assertNotCompleted(url=self.competitions)

    def test_reply_completes_the_request_once(self):
        sent = self.authorise()
        self.come_back(code="c0de", state=sent["state"])
        self.assertAuthorised(self.season)
        self.come_back(code="c0de", state=sent["state"])
        self.assert_http_302_found(url=self.competitions)
        self.assertEqual(self.token.call_count, 1)

    def test_reply_to_an_earlier_request(self):
        first = self.authorise()
        assign_perm(CHANGE_SEASON, self.editor, self.other)
        self.authorise(self.other)
        self.come_back(code="c0de", state=first["state"])
        self.assertNotCompleted()

    @override_settings(ALLOWED_HOSTS=["testserver", "other.example"])
    def test_reply_on_another_host(self):
        sent = self.authorise()
        self.come_back(
            extra={"HTTP_HOST": "other.example"}, code="c0de", state=sent["state"]
        )
        self.assertNotCompleted(url=self.competitions)

    def test_reply_to_another_user(self):
        sent = self.authorise()
        started = dict(self.client.session)["youtube_authorisation"]
        colleague = UserFactory.create(is_staff=True)
        assign_perm(CHANGE_SEASON, colleague, self.season)
        self.client.force_login(colleague)
        session = self.client.session
        session["youtube_authorisation"] = started
        session.save()

        self.come_back(code="c0de", state=sent["state"])

        self.assertNotCompleted(url=self.competitions)

    def test_session_holds_no_secret(self):
        sent = self.authorise()
        self.assertEqual(
            self.client.session["youtube_authorisation"],
            {
                "state": sent["state"],
                "season": self.season.pk,
                "user": str(self.editor.pk),
                "host": "testserver",
            },
        )

    def test_google_refuses_the_code(self):
        self.google.replace(
            responses.POST, TOKEN_URL, status=400, json={"error": "invalid_grant"}
        )
        sent = self.authorise()
        self.come_back(code="c0de", state=sent["state"])
        self.assertNotCompleted()

    def test_google_cannot_be_reached(self):
        self.google.remove(responses.POST, TOKEN_URL)
        sent = self.authorise()
        self.come_back(code="c0de", state=sent["state"])
        self.assertNotCompleted()

    def test_consent_to_some_of_the_scopes(self):
        self.google.replace(
            responses.POST,
            TOKEN_URL,
            json={
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "token_type": "Bearer",
                "scope": SCOPES[0],
            },
        )
        sent = self.authorise()
        self.come_back(code="c0de", state=sent["state"])
        self.assertNotCompleted()

    def test_failed_attempt_keeps_an_earlier_authorisation(self):
        Season.objects.filter(pk=self.season.pk).update(**YOUTUBE_SEASON)
        before = self.saved(self.season)
        for name, reply in {
            "refused": {"error": "access_denied"},
            "another state": {"code": "c0de", "state": "another"},
        }.items():
            with self.subTest(name):
                sent = self.authorise()
                self.come_back(**{"state": sent["state"], **reply})
                self.assert_http_302_found(url=self.seasons_list)
                self.assertEqual(self.saved(self.season), before)
