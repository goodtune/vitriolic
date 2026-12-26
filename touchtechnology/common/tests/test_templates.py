import platform
import sys
from importlib import import_module, metadata
from unittest.mock import patch

import django
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.db.models.signals import post_init
from django.template import Context, Template, engines
from django.template.engine import Engine
from django.test.utils import override_settings
from test_plus import TestCase

from touchtechnology.common.models import SitemapNode

CSSIFY_TEMPLATE = Template("{% load common %}{{ value|cssify }}")
TWITTIFY_TEMPLATE = Template("{% load common %}{{ value|twittify }}")


class LibraryRegistrationTest(TestCase):
    """
    Regression test for goodtune/vitriolic#82.

    The ``common`` template tag library used to call ``get_template`` at
    import time. In a fresh process (such as a celery worker generating
    scorecards) that caused the template engine to be initialised while the
    ``common`` module was only partially imported, so Django's library
    discovery silently skipped it and every ``{% load common %}`` then failed
    with ``'common' is not a registered tag library``.
    """

    MODULE = "touchtechnology.common.templatetags.common"

    def setUp(self):
        super().setUp()
        original_module = sys.modules.pop(self.MODULE)
        original_engines = engines._engines
        engines._engines = {}
        Engine.get_default.cache_clear()

        def restore():
            sys.modules[self.MODULE] = original_module
            engines._engines = original_engines
            Engine.get_default.cache_clear()

        self.addCleanup(restore)

    def test_common_registered_when_imported_before_engine(self):
        # Simulate a process where the library module is imported before the
        # template engine has been constructed for the first time.
        import_module(self.MODULE)
        libraries = engines["django"].engine.template_libraries
        self.assertIn("common", libraries)
        self.assertIn("dashboard", libraries)

    def test_common_registered_when_discovered_by_engine(self):
        # Simulate a process where engine construction is what first imports
        # the library module.
        libraries = engines["django"].engine.template_libraries
        self.assertIn("common", libraries)
        self.assertIn("dashboard", libraries)

    def test_load_common_renders(self):
        import_module(self.MODULE)
        template = Template("{% load common %}{{ value|cssify }}")
        value = template.render(Context({"value": "some-normal-slug"}))
        self.assertEqual("some_normal_slug", value)


class CssifyTest(TestCase):
    def test_cssify_str(self):
        context = Context({"value": "some-normal-slug"})
        value = CSSIFY_TEMPLATE.render(context)
        self.assertEqual("some_normal_slug", value)

    def test_cssify_unicode(self):
        context = Context({"value": "some-normal-slug"})
        value = CSSIFY_TEMPLATE.render(context)
        self.assertEqual("some_normal_slug", value)

    def test_cssify_none(self):
        context = Context({"value": None})
        value = CSSIFY_TEMPLATE.render(context)
        self.assertEqual("", value)


class NavigationTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.home = SitemapNode.objects.create(title="Home Page", slug="home")
        cls.about = SitemapNode.objects.create(title="About Us", slug="about")
        cls.about_people = SitemapNode.objects.create(
            title="Our People", slug="people", parent=cls.about
        )
        cls.about_work = SitemapNode.objects.create(
            title="Our Work", slug="work", parent=cls.about
        )
        cls.contact = SitemapNode.objects.create(title="Contact Us", slug="contact")
        cls.about_people_gary = SitemapNode.objects.create(
            title="Gary Reynolds", slug="goodtune", parent=cls.about_people
        )
        cls.about_people_fred = SitemapNode.objects.create(
            title="Fred Nurks",
            slug="freddy",
            parent=cls.about_people,
            hidden_from_navigation=True,
        )

    def test_basic(self):
        template = Template("{% load common %}{% navigation %}")
        value = template.render(Context())
        self.assertHTMLEqual(
            value,
            f"""
            <ul class="navigation">
                <li class="root first NoneType" id="node{self.home.pk}">
                    <a href="/">Home Page</a>
                </li>
                <li class=" has_children NoneType" id="node{self.about.pk}">
                    <a href="/about/">About Us</a>
                </li>
                <li class=" last NoneType" id="node{self.contact.pk}">
                    <a href="/contact/">Contact Us</a>
                </li>
            </ul>
            """,
        )

    def test_a_tag_makes_a_single_query(self):
        # Every page of a site runs several of these, so each one counts.
        template = Template("{% load common %}{% navigation %}")
        with self.assertNumQueries(1):
            template.render(Context())

    def test_an_item_is_classed_by_its_object_type_without_loading_it(self):
        # A menu item with an object names that object's type in its class,
        # read from the content type and not by loading the object.
        group = Group.objects.create(name="Committee")
        self.contact.object = group
        self.contact.save()
        # Django keeps content types for the life of the process; warm it
        # as a running site would have.
        ContentType.objects.get_for_model(Group)
        template = Template("{% load common %}{% navigation %}")
        with self.assertNumQueries(1):
            value = template.render(Context())
        self.assertHTMLEqual(
            value,
            f"""
            <ul class="navigation">
                <li class="root first NoneType" id="node{self.home.pk}">
                    <a href="/">Home Page</a>
                </li>
                <li class=" has_children NoneType" id="node{self.about.pk}">
                    <a href="/about/">About Us</a>
                </li>
                <li class=" last group" id="node{self.contact.pk}">
                    <a href="/contact/">Contact Us</a>
                </li>
            </ul>
            """,
        )

    @patch("touchtechnology.common.templatetags.common.sentry_sdk")
    def test_sentry_sdk_2_span(self, sentry_sdk):
        sentry_sdk.VERSION = "2.57.0"
        template = Template("{% load common %}{% navigation %}")
        template.render(Context())
        sentry_sdk.start_span.assert_called_once_with(
            op="template.tag", name="do_navigation"
        )

    @patch("touchtechnology.common.templatetags.common.sentry_sdk")
    def test_sentry_sdk_3_span(self, sentry_sdk):
        sentry_sdk.VERSION = "3.0.0"
        template = Template("{% load common %}{% navigation %}")
        template.render(Context())
        sentry_sdk.start_span.assert_called_once_with(
            name="do_navigation", attributes={"sentry.op": "template.tag"}
        )

    def test_the_children_of_a_hidden_node_are_hidden_too(self):
        """
        The nodes created here are added to the ones in ``setUpTestData``::

            Home Page
            About Us
            ├── Our People
            │   ├── Gary Reynolds
            │   └── Fred Nurks (hidden)
            └── Our Work
            Contact Us
            Staff Only (hidden)
            └── Rosters
            Retired (disabled)
            └── Archive

        Rosters and Archive are not hidden or disabled themselves, but are
        within a node that is.
        """
        hidden = SitemapNode.objects.create(
            title="Staff Only", slug="staff", hidden_from_navigation=True
        )
        SitemapNode.objects.create(title="Rosters", slug="rosters", parent=hidden)
        disabled = SitemapNode.objects.create(
            title="Retired", slug="retired", enabled=False
        )
        SitemapNode.objects.create(title="Archive", slug="archive", parent=disabled)

        template = Template("{% load common %}{% navigation start_at=0 stop_at=3 %}")
        value = template.render(Context())
        self.assertHTMLEqual(
            value,
            f"""
            <ul class="navigation">
                <li class="root first NoneType" id="node{self.home.pk}">
                    <a href="/">Home Page</a>
                </li>
                <li class=" has_children NoneType" id="node{self.about.pk}">
                    <a href="/about/">About Us</a>
                    <ul class="navigation">
                        <li class=" first has_children NoneType"
                            id="node{self.about_people.pk}">
                            <a href="/about/people/">Our People</a>
                            <ul class="navigation">
                                <li class=" first last NoneType"
                                    id="node{self.about_people_gary.pk}">
                                    <a href="/about/people/goodtune/">
                                        Gary Reynolds
                                    </a>
                                </li>
                            </ul>
                        </li>
                        <li class=" last NoneType" id="node{self.about_work.pk}">
                            <a href="/about/work/">Our Work</a>
                        </li>
                    </ul>
                </li>
                <li class=" last NoneType" id="node{self.contact.pk}">
                    <a href="/contact/">Contact Us</a>
                </li>
            </ul>
            """,
        )

    def test_current_node(self):
        template = Template("{% load common %}{% navigation current_node=node %}")
        context = Context({"node": self.contact})
        value = template.render(context)
        self.assertHTMLEqual(
            value,
            f"""
            <ul class="navigation">
                <li class="root first NoneType" id="node{self.home.pk}">
                    <a href="/">Home Page</a>
                </li>
                <li class=" has_children NoneType" id="node{self.about.pk}">
                    <a href="/about/">About Us</a>
                </li>
                <li class=" current last NoneType" id="node{self.contact.pk}">
                    <a href="/contact/">Contact Us</a>
                </li>
            </ul>
            """,
        )

    def test_start_stop(self):
        template = Template("{% load common %}{% navigation start_at=0 stop_at=1 %}")
        value = template.render(Context())
        self.assertHTMLEqual(
            value,
            f"""
            <ul class="navigation">
                <li class="root first NoneType" id="node{self.home.pk}">
                    <a href="/">Home Page</a>
                </li>
                <li class=" has_children NoneType" id="node{self.about.pk}">
                    <a href="/about/">About Us</a>
                    <ul class="navigation">
                        <li class=" has_children first NoneType"
                            id="node{self.about_people.pk}">
                            <a href="/about/people/">Our People</a>
                        </li>
                        <li class=" last NoneType" id="node{self.about_work.pk}">
                            <a href="/about/work/">Our Work</a>
                        </li>
                    </ul>
                </li>
                <li class=" NoneType last" id="node{self.contact.pk}">
                    <a href="/contact/">Contact Us</a>
                </li>
            </ul>
            """,
        )

    def test_tags_without_a_current_node_share_the_tree(self):
        # A page with no node of its own, such as a 404, draws the same
        # menus as any other.
        template = Template(
            "{% load common %}"
            "{% navigation current_node=node stop_at=0 %}"
            "{% navigation root=node.get_root current_node=node"
            " expand_all_nodes=1 start_at=1 stop_at=5 %}"
            "{% navigation start_at=0 stop_at=0 %}"
        )
        with self.assertNumQueries(2):
            template.render(Context())

    def test_the_tree_is_shared_with_the_template_extended(self):
        base = Template(
            "{% load common %}{% navigation %}{% block sidebar %}{% endblock %}"
        )
        template = Template(
            "{% extends base %}{% load common %}"
            "{% block sidebar %}{% navigation %}{% endblock %}"
        )
        with self.assertNumQueries(1):
            value = template.render(Context({"base": base}))
        self.assertEqual(value.count("Contact Us"), 2)

    def test_a_second_render_loads_the_tree_again(self):
        template = Template("{% load common %}{% navigation %}{% navigation %}")
        with self.assertNumQueries(1):
            template.render(Context())
        self.contact.title = "Get in touch"
        self.contact.save()
        with self.assertNumQueries(1):
            value = template.render(Context())
        self.assertEqual(value.count("Get in touch"), 2)

    def test_only_the_levels_a_menu_shows_are_loaded(self):
        loaded = []

        def record(sender, instance, **kwargs):
            loaded.append(instance.title)

        template = Template("{% load common %}{% navigation start_at=0 stop_at=0 %}")
        post_init.connect(record, sender=SitemapNode)
        self.addCleanup(post_init.disconnect, record, sender=SitemapNode)
        template.render(Context())
        self.assertCountEqual(loaded, ["Home Page", "About Us", "Contact Us"])

    def test_an_item_keeps_its_address_when_its_ancestors_are_not_shown(self):
        template = Template("{% load common %}{% navigation start_at=2 stop_at=2 %}")
        value = template.render(Context())
        self.assertIn('href="/about/people/goodtune/"', value)
        self.assertNotIn('href="/about/people/"', value)

    def test_a_root_below_the_top_of_the_tree(self):
        people = SitemapNode.objects.get(pk=self.about_people.pk)
        template = Template(
            "{% load common %}"
            "{% navigation root=root current_node=node start_at=1 stop_at=2 %}"
        )
        value = template.render(Context({"root": people, "node": people}))
        self.assertIn('href="/about/people/"', value)
        self.assertIn('href="/about/people/goodtune/"', value)
        self.assertNotIn("Our Work", value)
        self.assertNotIn("Fred Nurks", value)

    def test_menus_drawn_together_match_menus_drawn_alone(self):
        tags = [
            "{% navigation %}",
            "{% navigation start_at=0 stop_at=0 %}",
            "{% navigation start_at=1 stop_at=1 %}",
            "{% navigation expand_all_nodes=1 %}",
            "{% navigation current_node=node stop_at=0 %}",
            "{% navigation current_node=node expand_all_nodes=1 %}",
            "{% navigation root=root current_node=node"
            " expand_all_nodes=1 start_at=1 stop_at=5 %}",
        ]

        def render(source):
            context = Context(
                {
                    "root": SitemapNode.objects.get(pk=self.about.pk),
                    "node": SitemapNode.objects.get(pk=self.about_people.pk),
                }
            )
            return Template("{% load common %}" + source).render(context)

        self.assertEqual(render("".join(tags)), "".join(render(t) for t in tags))


class NavigationQueryPerformanceTest(TestCase):
    """Test that navigation query count stays bounded regardless of tree depth."""

    @classmethod
    def setUpTestData(cls):
        # Build a tree with depth 5 and siblings at each level to exercise
        # the full navigation code path.
        #
        # Level 0 (roots)
        cls.home = SitemapNode.objects.create(title="Home", slug="home")
        cls.about = SitemapNode.objects.create(title="About", slug="about")
        cls.contact = SitemapNode.objects.create(title="Contact", slug="contact")
        cls.news = SitemapNode.objects.create(title="News", slug="news")
        # Level 1
        cls.team = SitemapNode.objects.create(
            title="Team", slug="team", parent=cls.about
        )
        cls.history = SitemapNode.objects.create(
            title="History", slug="history", parent=cls.about
        )
        cls.values = SitemapNode.objects.create(
            title="Values", slug="values", parent=cls.about
        )
        # Level 2
        cls.engineering = SitemapNode.objects.create(
            title="Engineering", slug="engineering", parent=cls.team
        )
        cls.design = SitemapNode.objects.create(
            title="Design", slug="design", parent=cls.team
        )
        # Level 3
        cls.frontend = SitemapNode.objects.create(
            title="Frontend", slug="frontend", parent=cls.engineering
        )
        cls.backend = SitemapNode.objects.create(
            title="Backend", slug="backend", parent=cls.engineering
        )
        # Level 4 (deepest)
        cls.react = SitemapNode.objects.create(
            title="React Team", slug="react", parent=cls.frontend
        )
        cls.vue = SitemapNode.objects.create(
            title="Vue Team", slug="vue", parent=cls.frontend
        )

    def test_deep_node_query_count(self):
        """Navigation for a deeply nested node should use a bounded number of queries."""
        template = Template("{% load common %}{% navigation current_node=node %}")
        context = Context({"node": self.react})
        with self.assertNumQueriesLessThan(15):
            template.render(context)

    def test_shallow_node_query_count(self):
        """Navigation for a shallow node should not use more queries than a deep node."""
        template = Template("{% load common %}{% navigation current_node=node %}")
        context = Context({"node": self.about})
        with self.assertNumQueriesLessThan(15):
            template.render(context)

    def test_deep_node_renders_expected_structure(self):
        """Navigation for a deep node should include ancestors, siblings, and children."""
        template = Template("{% load common %}{% navigation current_node=node %}")
        context = Context({"node": self.react})
        value = template.render(context)
        self.assertHTMLEqual(
            value,
            f"""
            <ul class="navigation">
                <li id="node{self.home.pk}" class="NoneType first root">
                    <a href="/">Home</a>
                </li>
                <li id="node{self.about.pk}" class="NoneType has_children parent ">
                    <a href="/about/">About</a>
                    <ul class="navigation">
                        <li id="node{self.team.pk}" class="NoneType first has_children parent ">
                            <a href="/about/team/">Team</a>
                            <ul class="navigation">
                                <li id="node{self.engineering.pk}" class="NoneType first has_children parent ">
                                    <a href="/about/team/engineering/">Engineering</a>
                                    <ul class="navigation">
                                        <li id="node{self.frontend.pk}" class="NoneType first has_children parent ">
                                            <a href="/about/team/engineering/frontend/">Frontend</a>
                                            <ul class="navigation">
                                                <li id="node{self.react.pk}" class="NoneType first current ">
                                                    <a href="/about/team/engineering/frontend/react/">React Team</a>
                                                </li>
                                                <li id="node{self.vue.pk}" class="NoneType last ">
                                                    <a href="/about/team/engineering/frontend/vue/">Vue Team</a>
                                                </li>
                                            </ul>
                                        </li>
                                        <li id="node{self.backend.pk}" class="NoneType last ">
                                            <a href="/about/team/engineering/backend/">Backend</a>
                                        </li>
                                    </ul>
                                </li>
                                <li id="node{self.design.pk}" class="NoneType last ">
                                    <a href="/about/team/design/">Design</a>
                                </li>
                            </ul>
                        </li>
                        <li id="node{self.history.pk}" class="NoneType ">
                            <a href="/about/history/">History</a>
                        </li>
                        <li id="node{self.values.pk}" class="NoneType last ">
                            <a href="/about/values/">Values</a>
                        </li>
                    </ul>
                </li>
                <li id="node{self.contact.pk}" class="NoneType ">
                    <a href="/contact/">Contact</a>
                </li>
                <li id="node{self.news.pk}" class="NoneType last ">
                    <a href="/news/">News</a>
                </li>
            </ul>
            """,
        )


class TwittifyTest(TestCase):
    def test_twittify(self):
        context = Context({"value": "@goodtune"})
        value = TWITTIFY_TEMPLATE.render(context)
        expected = """
        @<a class="twitter user" target="_blank"
            href="http://twitter.com/goodtune">goodtune</a>
        """
        self.assertHTMLEqual(expected, value)

    def test_twittify_invalid(self):
        context = Context({"value": "goodtune"})
        value = TWITTIFY_TEMPLATE.render(context)
        expected = "goodtune"
        self.assertHTMLEqual(expected, value)


@override_settings(ROOT_URLCONF="example_app.urls")
class QueryStringTest(TestCase):
    fixtures = ["query_string"]

    query = {"year": 2013}

    def test_no_filter_no_page(self):
        self.get("querystring:index")

        self.assertResponseContains('<a href="?page=3">3</a>')
        self.assertResponseNotContains('<a href="?page=4">4</a>')

        self.assertResponseContains('<span id="5">5</span>')
        self.assertResponseNotContains('<span id="9">9</span>')

    def test_no_filter_page(self):
        self.get("querystring:index", data={"page": 2})

        self.assertResponseContains('<a href="?page=3">3</a>')
        self.assertResponseNotContains('<a href="?page=4">4</a>')

        self.assertResponseNotContains('<span id="5">5</span>')
        self.assertResponseContains('<span id="9">9</span>')

    def test_filter_no_page(self):
        self.get("querystring:index", data=self.query)

        year = self.query["year"]
        self.assertResponseContains(f'<a href="?year={year}&amp;page=2">2</a>')
        self.assertResponseNotContains(f'<a href="?year={year}&amp;page=3">3</a>')

        self.assertResponseContains('<span id="5">5</span>')
        self.assertResponseNotContains('<span id="9">9</span>')

    def test_filter_page(self):
        self.get("querystring:index", data={"page": 2, **self.query})

        # The page keeps its place among the request's parameters.
        year = self.query["year"]
        self.assertResponseContains(f'<a href="?page=2&amp;year={year}">2</a>')
        self.assertResponseNotContains(f'<a href="?page=3&amp;year={year}">3</a>')

        self.assertResponseNotContains('<span id="5">5</span>')
        self.assertResponseContains('<span id="9">9</span>')


@override_settings(ROOT_URLCONF="example_app.urls")
class ContextTest(TestCase):
    # The templates render the bare value, with no element to assert on.
    def test_env(self):
        self.get_check_200("context:env")
        self.assertContext("SITE_ENV", "dev")

    def test_tz(self):
        self.get_check_200("context:tz")
        self.assertContext("TIME_ZONE", "UTC")


class VersionTest(TestCase):
    def test_version_python(self):
        """Test version tag for Python returns expected structure."""
        template = Template("{% load common %}{% version 'python' %}")
        output = template.render(Context())
        self.assertHTMLEqual(
            output,
            '<div class="version" id="pkg_Python">'
            f'<span class="release">Python {platform.python_version()}</span>'
            "</div>",
        )

    def test_version_django(self):
        """Test version tag for Django package."""
        template = Template("{% load common %}{% version 'django' %}")
        output = template.render(Context())
        # A final release has no pre-release part.
        state = "release" if django.VERSION[3] == "final" else "development"
        self.assertHTMLEqual(
            output,
            '<div class="version" id="pkg_django">'
            f'<span class="{state}">Django {metadata.version("django")}</span>'
            "</div>",
        )

    def test_version_nonexistent_package(self):
        """Test version tag for non-existent package."""
        template = Template("{% load common %}{% version 'nonexistentpackage123' %}")
        output = template.render(Context())
        self.assertHTMLEqual(
            output,
            '<div class="version" id="unknown">'
            '<span class="development">Unversioned</span>'
            "</div>",
        )
