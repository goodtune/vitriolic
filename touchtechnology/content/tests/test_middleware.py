import sys
from contextlib import nullcontext
from types import ModuleType
from unittest import mock

from django.conf.urls.i18n import is_language_prefix_patterns_used
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.test import modify_settings, override_settings
from django.urls.resolvers import _get_cached_resolver, get_ns_resolver
from guardian.conf import settings as guardian_settings
from test_plus.test import TestCase

from touchtechnology.admin.tests.tenancy import as_tenant, schema_context
from touchtechnology.common.models import SitemapNode
from touchtechnology.common.tests.factories import UserFactory
from touchtechnology.content.middleware import SitemapNodeMiddleware
from touchtechnology.content.models import Page, PageContent
from touchtechnology.content.utils import (
    DEHYDRATED_URLPATTERNS_KEY,
    urlpatterns_cache_key,
)

# The project's own cache could be a dummy that keeps nothing, which hides a
# cached URL tree that is never thrown away, so these tests use a real one.
URLPATTERNS_CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "touchtechnology.content.tests.urlpatterns",
    },
}


class SitemapNodeMiddlewareMemoryLeakTest(TestCase):
    def test_resolver_cache_does_not_grow_per_request(self):
        sitemap_url = self.reverse("sitemap")
        self.client.get(sitemap_url)
        cache_size_before = _get_cached_resolver.cache_info().currsize

        for _ in range(10):
            self.client.get(sitemap_url)

        cache_size_after = _get_cached_resolver.cache_info().currsize
        growth = cache_size_after - cache_size_before
        self.assertEqual(
            growth,
            0,
            f"`_get_cached_resolver` cache grew by {growth} entries over 10 requests",
        )

    def test_ns_resolver_cache_does_not_grow_per_request(self):
        sitemap_url = self.reverse("sitemap")
        self.client.get(sitemap_url)
        cache_size_before = get_ns_resolver.cache_info().currsize

        for _ in range(10):
            self.client.get(sitemap_url)

        cache_size_after = get_ns_resolver.cache_info().currsize
        growth = cache_size_after - cache_size_before
        self.assertEqual(
            growth,
            0,
            f"`get_ns_resolver` cache grew by {growth} entries over 10 requests",
        )


# Django's documentation puts LocaleMiddleware above this middleware, so it
# reads request.urlconf again after this middleware has handed back its response.
@modify_settings(MIDDLEWARE={"prepend": "django.middleware.locale.LocaleMiddleware"})
class SitemapNodeMiddlewareLocaleMemoryLeakTest(TestCase):
    """
    ``LocaleMiddleware`` asks whether each request's URL configuration uses
    ``i18n_patterns``, and Django caches the answer for every configuration it
    is asked about, for good. This middleware builds a new configuration for
    each request, so that cache must not keep one, and its whole tree of URL
    patterns, for each request.
    """

    @classmethod
    def setUpTestData(cls):
        # The URL patterns for the sitemap are cached between requests, and
        # the database is rolled back when the class finishes, so do not leave
        # nodes behind for the next test class to find.
        cls.addClassCleanup(cache.delete, urlpatterns_cache_key())

        home = SitemapNode.objects.create(title="Home", slug="home")
        page = Page.objects.create()
        PageContent.objects.create(page=page, sequence=1, copy="<p>About copy</p>")
        about = SitemapNode.objects.create(
            title="About", slug="about", parent=home, object=page
        )

        # A node's URL has a name only in the URL configuration the
        # middleware builds for each request, so it is requested by its own
        # absolute URL.
        cls.home_url = home.get_absolute_url()
        cls.about_url = about.get_absolute_url()

    def get_pages(self):
        # Each page must be served by the URL tree built from these nodes, or
        # the requests would measure some other tree.
        self.get(self.home_url)
        self.assert_http_200_ok()
        self.get(self.about_url)
        self.assertResponseContains("<p>About copy</p>")
        self.get("sitemap")
        self.assert_http_200_ok()

    def test_language_prefix_cache_does_not_grow_per_request(self):
        self.get_pages()
        before = is_language_prefix_patterns_used.cache_info().currsize

        for _ in range(5):
            self.get_pages()

        self.assertEqual(is_language_prefix_patterns_used.cache_info().currsize, before)

    def test_language_prefix_cache_does_not_grow_when_the_view_raises(self):
        self.get_pages()
        before = is_language_prefix_patterns_used.cache_info().currsize

        # Django turns the error into a 500 response before the response goes
        # back through the middleware, and the test client raises the error
        # once the response is complete.
        error = RuntimeError("The page could not be loaded.")
        with mock.patch(
            "touchtechnology.content.views.get_object_or_404", side_effect=error
        ):
            for _ in range(5):
                with self.assertRaisesMessage(RuntimeError, str(error)):
                    self.get(self.about_url)

        self.assertEqual(is_language_prefix_patterns_used.cache_info().currsize, before)


@override_settings(LOGIN_URL="accounts:login")
class SitemapNodeRestrictToGroupsTests(TestCase):
    """
    A node restricted to one or more groups is only served to a signed in
    visitor who belongs to every one of them. An anonymous visitor is sent to
    sign in, and then comes back to the page they asked for.
    """

    user_factory = UserFactory

    @classmethod
    def setUpTestData(cls):
        # The URL patterns for the sitemap are cached between requests, and
        # the database is rolled back when the class finishes, so do not leave
        # nodes behind for the next test class to find.
        cls.addClassCleanup(cache.delete, urlpatterns_cache_key())

        cls.group = Group.objects.create(name="Members")

        home = SitemapNode.objects.create(title="Home", slug="home")

        restricted = Page.objects.create()
        PageContent.objects.create(
            page=restricted, sequence=1, copy="<p>Members only copy</p>"
        )
        cls.restricted = SitemapNode.objects.create(
            title="Members Area", slug="members", parent=home, object=restricted
        )
        cls.restricted.restrict_to_groups.add(cls.group)

        public = Page.objects.create()
        PageContent.objects.create(page=public, sequence=1, copy="<p>Anyone copy</p>")
        cls.public = SitemapNode.objects.create(
            title="Everyone Area", slug="everyone", parent=home, object=public
        )

        # The names of the URLs for nodes only exist in the URL configuration
        # the middleware builds for each request, so a node is requested by
        # its own absolute URL.
        cls.restricted_url = cls.restricted.get_absolute_url()
        cls.public_url = cls.public.get_absolute_url()

    def test_anonymous_is_redirected_to_sign_in(self):
        # ``assertLoginRequired`` expects the redirect to ``LOGIN_URL``, which
        # is overridden for this class to be where the middleware sends
        # visitors, and it fetches that sign in page to be sure it is served.
        self.assertLoginRequired(self.restricted_url)

    @override_settings(
        ROOT_URLCONF="touchtechnology.content.tests.urls", LOGIN_URL="/p/login/"
    )
    def test_anonymous_is_redirected_to_protected_sign_in_without_accounts_site(self):
        # A project that does not mount an ``AccountsSite`` of its own still
        # has the one the middleware adds to the sitemap under ``p/``, and that
        # prefix is the middleware's own, so there is no name to reverse.
        self.assertLoginRequired(self.restricted_url)

    def test_sign_in_page_returns_the_visitor_to_the_page(self):
        self.get(self.restricted_url, follow=True)

        self.assertResponseContains(
            f'<input type="hidden" name="next" value="{self.restricted_url}">'
        )

    def test_member_signs_in_and_lands_on_the_page(self):
        member = self.make_user("member")
        member.groups.add(self.group)

        self.post(
            "accounts:login",
            data={
                "username": member.username,
                "password": "password",
                "next": self.restricted_url,
            },
            follow=True,
        )

        self.assertResponseContains("<p>Members only copy</p>")

    def test_signed_in_non_member_is_forbidden(self):
        with self.login(self.make_user("outsider")):
            self.get(self.restricted_url)

        self.assert_http_403_forbidden()

    @mock.patch.object(guardian_settings, "RENDER_403", True)
    def test_signed_in_non_member_is_shown_the_403_template(self):
        with self.login(self.make_user("outsider")):
            self.get(self.restricted_url)

        self.assert_http_403_forbidden()
        self.assertResponseTemplateUsed("403.html")
        self.assertResponseHeaders({"Content-Type": "text/html; charset=utf-8"})

    @mock.patch.object(guardian_settings, "TEMPLATE_403", "missing/403.html")
    @mock.patch.object(guardian_settings, "RENDER_403", True)
    def test_signed_in_non_member_is_forbidden_when_403_template_is_missing(self):
        with self.login(self.make_user("outsider")):
            self.get(self.restricted_url)

        self.assert_http_403_forbidden()

    @mock.patch.object(guardian_settings, "RAISE_403", True)
    def test_signed_in_non_member_is_denied_permission(self):
        with self.login(self.make_user("outsider")):
            self.get(self.restricted_url)

        self.assert_http_403_forbidden()

    def test_member_is_served_the_page(self):
        member = self.make_user("member")
        member.groups.add(self.group)

        with self.login(member):
            self.get(self.restricted_url)

        self.assert_http_200_ok()
        self.assertResponseContains("<p>Members only copy</p>")

    def test_unrestricted_page_is_served_to_anonymous(self):
        self.get(self.public_url)

        self.assert_http_200_ok()
        self.assertResponseContains("<p>Anyone copy</p>")


class UrlpatternsCacheTestMixin:
    """
    The middleware caches the URL tree it builds from the sitemap. Saving or
    deleting a node throws that tree away, so the next request is served the
    change rather than the tree from before it.

    A node's URL has a name only in the tree the middleware builds, so a node
    is requested by its own absolute URL.
    """

    @classmethod
    def setUpTestData(cls):
        cls.home = SitemapNode.objects.create(title="Home", slug="home")
        cls.home_url = cls.home.get_absolute_url()

    def setUp(self):
        super().setUp()
        self.addCleanup(cache.clear)

    def add_page(self, slug, copy):
        page = Page.objects.create()
        PageContent.objects.create(page=page, sequence=1, copy=copy)
        return SitemapNode.objects.create(
            title=slug.title(), slug=slug, parent=self.home, object=page
        )

    def add_folder(self, slug):
        return SitemapNode.objects.create(
            title=slug.title(), slug=slug, parent=self.home
        )


@override_settings(CACHES=URLPATTERNS_CACHES)
class UrlpatternsCacheTests(UrlpatternsCacheTestMixin, TestCase):
    def test_saved_page_is_served_straight_away(self):
        # A visit before the page exists caches the tree without it.
        self.get(self.home_url)
        node = self.add_page("fresh", "<p>Fresh copy</p>")

        self.get(node.get_absolute_url())

        self.assert_http_200_ok()
        self.assertResponseContains("<p>Fresh copy</p>")

    def test_deleted_folder_is_gone_straight_away(self):
        folder = self.add_folder("archive")
        url = folder.get_absolute_url()
        # A visit to the folder caches the tree with it.
        self.get(url)
        folder.delete()

        self.get(url)

        self.assert_http_404_not_found()


@as_tenant
@override_settings(CACHES=URLPATTERNS_CACHES)
class TenantUrlpatternsCacheTests(UrlpatternsCacheTestMixin, TestCase):
    """
    Each tenant's tree is cached apart from the others. Saving or deleting a
    node throws away the tree of the tenant whose schema it is saved in, and
    leaves the other tenants' trees alone.

    The tenants share the one schema of the test database, so a node saved
    for one tenant is in every tenant's tree when that tree is built again.
    """

    def test_saved_page_is_served_to_its_tenant_straight_away(self):
        with schema_context("alpha"):
            self.get(self.home_url)
            node = self.add_page("fresh", "<p>Fresh copy</p>")

            self.get(node.get_absolute_url())

        self.assert_http_200_ok()
        self.assertResponseContains("<p>Fresh copy</p>")

    def test_saved_page_leaves_the_other_tenants_tree_alone(self):
        with schema_context("bravo"):
            self.get(self.home_url)
        with schema_context("alpha"):
            node = self.add_page("fresh", "<p>Fresh copy</p>")

        # The page could only be found for bravo if its tree were built again.
        with schema_context("bravo"):
            self.get(node.get_absolute_url())

        self.assert_http_404_not_found()

    def test_deleted_folder_is_gone_for_its_tenant_straight_away(self):
        with schema_context("alpha"):
            folder = self.add_folder("archive")
            url = folder.get_absolute_url()
            self.get(url)
            folder.delete()

            self.get(url)

        self.assert_http_404_not_found()


def plant_unreadable_tree(version=None):
    """
    Cache a value under the URL tree's key that cannot be unpickled, as a tree
    pickled by code that has since changed: its class's module is gone.
    """
    module = ModuleType("touchtechnology_removed_site")
    sys.modules[module.__name__] = module

    class RemovedSite:
        pass

    RemovedSite.__module__ = module.__name__
    RemovedSite.__qualname__ = "RemovedSite"
    module.RemovedSite = RemovedSite
    try:
        cache.set(urlpatterns_cache_key(), [RemovedSite()], version=version)
    finally:
        del sys.modules[module.__name__]


@override_settings(CACHES=URLPATTERNS_CACHES)
class UnreadableUrlpatternsCacheTests(UrlpatternsCacheTestMixin, TestCase):
    """
    A cached URL tree that cannot be read is thrown away and built again, so
    the request is served.
    """

    def assertTreeRebuilt(self):
        tree = cache.get(urlpatterns_cache_key())
        nodes = [pattern["kwargs"].get("node") for pattern in tree]
        self.assertIn(self.home, nodes)

    def test_unreadable_tree_is_rebuilt(self):
        plant_unreadable_tree()
        with self.assertRaises(ModuleNotFoundError):
            cache.get(urlpatterns_cache_key())

        with self.assertLogs("touchtechnology.content.middleware", "WARNING") as logs:
            self.get(self.home_url)

        self.assert_http_200_ok()
        self.assertEqual(len(logs.records), 1)
        self.assertIn(urlpatterns_cache_key(), logs.output[0])
        self.assertTreeRebuilt()

    def test_unreadable_tree_is_deleted(self):
        real_delete = cache.delete
        with (
            mock.patch.object(
                cache, "get", side_effect=AttributeError("Can't get attribute")
            ),
            mock.patch.object(cache, "delete", wraps=real_delete) as delete,
            self.assertLogs("touchtechnology.content.middleware", "WARNING"),
        ):
            self.get(self.home_url)

        self.assert_http_200_ok()
        delete.assert_called_once_with(urlpatterns_cache_key(), version=None)

    def test_error_from_delete_is_ignored(self):
        plant_unreadable_tree()

        with (
            mock.patch.object(cache, "delete", side_effect=ValueError("bad")),
            self.assertLogs("touchtechnology.content.middleware", "WARNING"),
        ):
            self.get(self.home_url)

        self.assert_http_200_ok()
        self.assertTreeRebuilt()


# Stand-ins for cache clients' outage errors, so the tests do not need them.
class ConnectionInterrupted(Exception):
    """As django-redis raises, with the client's error as its cause."""


class RedisError(Exception):
    pass


class RedisConnectionError(RedisError):
    """As redis-py's ConnectionError, which is not the builtin one."""


RedisConnectionError.__name__ = "ConnectionError"


class RedisTimeoutError(RedisError):
    """As redis-py's TimeoutError, which is not the builtin one."""


RedisTimeoutError.__name__ = "TimeoutError"


def caused_by(cause):
    try:
        raise ConnectionInterrupted("Redis error") from cause
    except ConnectionInterrupted as exc:
        return exc


def wrapped_cause(cause):
    # A wrapper whose own name says nothing, so only its cause marks it.
    try:
        raise RuntimeError("cache failed") from cause
    except RuntimeError as exc:
        return exc


class CacheOutageTests(TestCase):
    """
    When the cache server cannot be reached, the error is raised straight
    away: the tree could not be stored, and each further call to the cache
    would wait for its own timeout.
    """

    def assertOutageRaised(self, error):
        with (
            mock.patch("touchtechnology.content.middleware.cache") as fake,
            self.assertNoLogs("touchtechnology.content.middleware", "WARNING"),
        ):
            fake.get.side_effect = error
            with self.assertRaises(type(error)) as raised:
                SitemapNodeMiddleware.dehydrated_urlpatterns()

        self.assertIs(raised.exception, error)
        fake.get.assert_called_once()
        fake.delete.assert_not_called()
        fake.set.assert_not_called()

    def test_outage_errors_are_raised(self):
        errors = {
            "builtin ConnectionError": ConnectionError("refused"),
            "builtin TimeoutError": TimeoutError("timed out"),
            "socket error": ConnectionRefusedError("refused"),
            "ConnectionInterrupted": ConnectionInterrupted("Redis error"),
            "client ConnectionError": RedisConnectionError("refused"),
            "client TimeoutError": RedisTimeoutError("timed out"),
            "subclass of client ConnectionError": type(
                "AuthenticationError", (RedisConnectionError,), {}
            )("denied"),
            "caused by builtin ConnectionError": wrapped_cause(ConnectionError()),
            "caused by builtin TimeoutError": wrapped_cause(TimeoutError()),
            "caused by client ConnectionError": wrapped_cause(RedisConnectionError()),
            "caused by client TimeoutError": wrapped_cause(RedisTimeoutError()),
            "ConnectionInterrupted caused by client error": caused_by(
                RedisTimeoutError()
            ),
        }
        for name, error in errors.items():
            with self.subTest(name):
                self.assertOutageRaised(error)


@override_settings(CACHES=URLPATTERNS_CACHES)
class UrlpatternsCacheKeyTests(UrlpatternsCacheTestMixin, TestCase):
    """
    The tree is cached under a key that carries the installed version of the
    library, and saving, moving or deleting a node deletes that entry.
    """

    version = None

    def tenant(self):
        return nullcontext()

    def assertTreeDeleted(self, change):
        with self.tenant():
            cache.set(urlpatterns_cache_key(), ["tree"], version=self.version)
            change()
            self.assertIsNone(cache.get(urlpatterns_cache_key(), version=self.version))

    def test_key_carries_the_library_version(self):
        with mock.patch("touchtechnology.content.utils.VITRIOLIC_VERSION", "9.8.7b6"):
            self.assertEqual(
                urlpatterns_cache_key(), f"{DEHYDRATED_URLPATTERNS_KEY}:9.8.7b6"
            )

    def test_request_caches_tree_under_the_key(self):
        with self.tenant():
            self.get(self.home_url)
            self.assertIsNotNone(
                cache.get(urlpatterns_cache_key(), version=self.version)
            )
            self.assertIsNone(
                cache.get(DEHYDRATED_URLPATTERNS_KEY, version=self.version)
            )

    def test_save_deletes_the_tree(self):
        self.assertTreeDeleted(lambda: self.add_folder("archive"))

    def test_move_deletes_the_tree(self):
        with self.tenant():
            self.add_folder("first")
            second = self.add_folder("second")
        self.assertTreeDeleted(second.move_up)

    def test_delete_deletes_the_tree(self):
        with self.tenant():
            folder = self.add_folder("archive")
        self.assertTreeDeleted(folder.delete)


@as_tenant
class TenantUrlpatternsCacheKeyTests(UrlpatternsCacheKeyTests):
    version = "alpha"

    def tenant(self):
        return schema_context(self.version)
