import logging
import operator
import os
import platform
import re
import socket
from contextlib import contextmanager
from decimal import Decimal
from importlib import metadata
from itertools import islice, zip_longest

try:
    import sentry_sdk
except ImportError:
    sentry_sdk = None

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.contrib.staticfiles import finders
from django.db.models import Exists, Model, OuterRef, Q
from django.db.models.query import QuerySet
from django.forms.boundfield import BoundField
from django.forms.widgets import (
    CheckboxInput,
    CheckboxSelectMultiple,
    Input,
    MultiWidget,
    RadioSelect,
    Select,
    Textarea,
)
from django.template.base import Node
from django.template.library import Library
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import Resolver404, resolve, reverse
from django.utils import timezone
from django.utils.encoding import smart_str
from django.utils.html import escape
from django.utils.safestring import mark_safe
from django.utils.text import slugify
from guardian.core import ObjectPermissionChecker
from namedentities import named_entities

from touchtechnology.common.default_settings import CURRENCY_SYMBOL, SITEMAP_ROOT
from touchtechnology.common.exceptions import NotModelManager
from touchtechnology.common.models import SitemapNode
from touchtechnology.common.utils import (
    get_all_perms_for_model_cached,
    model_and_manager,
    month_slug,
    tree_for_node,
)
from tournamentcontrol.competition.utils import FauxQueryset

logger = logging.getLogger(__name__)

camel_case_re = re.compile(r"(?P<new_word>((?<![A-Z])[A-Z]|[A-Z](?![A-Z0-9])))")

version_re = re.compile(
    r"""^
    (?P<version>\d+\.\d+)         # minimum 'N.N'
    (?P<extraversion>(?:\.\d+)*)  # any number of extra '.N' segments
    (?:
        (?P<prerel>[abc]|rc)         # 'a' = alpha, 'b' = beta
                                     # 'c' or 'rc' = release candidate
        (?P<prerelversion>\d+(?:\.\d+)*)
    )?
    (?P<postdev>(\.post(?P<post>\d+))?(\.dev(?P<dev>\d+))?)?
    $""",
    re.VERBOSE,
)


register = Library()

# Where the ``navigation`` tags of one template render keep the site-wide lists
# of menu items they have loaded, by the deepest level each one holds.
NAVIGATION_TREES_KEY = "touchtechnology.common.navigation_trees"


@register.filter
def at_a_time(i, n):
    """
    Turn a list into smaller lists of n items. For example, if we have:

        object_list = [1, 2, 3, 4, 5, 6, 7, 8]

    The {% object_list|at_a_time:2 %} will result in:

        [[1, 2], [3, 4], [5, 6], [7, 8]

    Or {% object_list|at_a_time:3 %} will result in:

        [[1, 2, 3], [4, 5, 6], [7, 8, None]]

    We don't filter out None items, so check when iterating in your template.
    """
    return zip_longest(*[islice(i, x, None, n) for x in range(n)])


@register.filter
def camel_case_to_underscores(s):
    """Converts a CamelCase name to use lowercase_and_underscores.

    e.g. "ConvertHTMLToText" -> "convert_html_to_text"
    """

    def convert(match):
        content = match.group().lower()
        if match.start() == 0:
            return content
        else:
            return f"_{content}"

    return camel_case_re.sub(convert, s).lower()


@register.filter
def camel_case_split(s):
    """Converts a CamelCase name to be split by spaces.

    e.g. "CovertHTMLToText" -> "Convert HTML To Text"
    """

    def convert(match):
        content = match.group()
        if match.start() == 0:
            return content
        else:
            return f" {content}"

    return camel_case_re.sub(convert, s)


@register.filter
def cssify(s):
    return slugify(s or "").replace("-", "_")


@register.filter
def future(d):
    if d > timezone.now():
        return True
    return False


@register.filter
def split(st, on):
    return st.split(on)


@register.filter
def twittify(s):
    twitter_re = re.compile(r"(@(?P<username>[a-z0-9_]+)?)", re.I)
    return mark_safe(
        twitter_re.sub(
            r'@<a class="twitter user" '
            'target="_blank" '
            'href="http://twitter.com/\\2">\\2</a>',
            s,
        )
    )


@register.filter(name="month_slug", expects_localtime=True)
def month_slug_filter(value):
    """
    The month of a date or datetime as a date URL spells it, such as "jun".

    Use this rather than ``date:"b"`` when building a URL: that follows the
    active language, so a visitor reading in Czech would be given "čec".
    """
    if not value:
        return ""
    return month_slug(value)


@register.filter
def count(queryset):
    return queryset.count()


@register.filter
def disabled(queryset):
    return queryset.exclude(enabled=True)


@register.filter
def enabled(queryset):
    return queryset.filter(enabled=True)


@register.filter
def invisible(queryset):
    return queryset.exclude(hidden_from_navigation=False)


@register.filter
def visible(queryset):
    return queryset.filter(hidden_from_navigation=False)


@register.tag
def navigation(parser, token):
    """
    Build a navigational structure.

        Examples:

        {% navigation %}
        {% navigation current_node=node %}
        {% navigation start_at=1 stop_at=3 %}
        {% navigation root='page_3' %}
    """
    args = token.split_contents()[1:]
    kwargs = {k: parser.compile_filter(v) for k, v in [a.split("=", 1) for a in args]}
    return NavigationNode(kwargs)


class NavigationNode(Node):
    def __init__(self, kwargs):
        self.kwargs = kwargs

    def render(self, context):
        r_kwargs = dict(
            [
                (str(k), v.resolve(context, ignore_failures=True))
                for k, v in self.kwargs.items()
            ]
        )
        trees = context.render_context.setdefault(NAVIGATION_TREES_KEY, {})
        return do_navigation(trees=trees, **r_kwargs)


def do_navigation(
    root=None,
    start_at=None,
    stop_at=None,
    current_node=None,
    expand_all_nodes=None,
    template_name=None,
    trees=None,
    **kwargs,
):
    if sentry_sdk is not None:
        if int(sentry_sdk.VERSION.partition(".")[0]) >= 3:
            span_ctx = sentry_sdk.start_span(
                name="do_navigation", attributes={"sentry.op": "template.tag"}
            )
        else:
            span_ctx = sentry_sdk.start_span(op="template.tag", name="do_navigation")
    else:
        span_ctx = contextmanager(lambda: (yield))()

    with span_ctx:
        return _do_navigation(
            root=root,
            start_at=start_at,
            stop_at=stop_at,
            current_node=current_node,
            expand_all_nodes=expand_all_nodes,
            template_name=template_name,
            trees=trees,
            **kwargs,
        )


def _navigation_tree(nodes):
    """
    The list of menu items in ``nodes``, in tree order, each with its address.
    """
    # flatten the list of nodes to a list, sorted so that parents
    # always appear before their children in the URL precompute loop.
    tree = sorted(nodes, key=operator.attrgetter("tree_id", "lft"))

    # Precompute URLs using the in-memory tree to avoid per-node
    # get_ancestors() queries.
    _url_cache = {}
    for node in tree:
        if node.parent_id is None:
            if node.is_root_node() and node.slug == SITEMAP_ROOT:
                url = "/"
            else:
                url = "/" + os.path.join(node.slug, "")
        elif node.parent_id in _url_cache:
            parent_url = _url_cache[node.parent_id]
            url = "/" + os.path.join(parent_url.strip("/"), node.slug, "")
        else:
            url = node.get_absolute_url()
        if settings.APPEND_SLASH and not url.endswith("/"):
            url += "/"
        _url_cache[node.pk] = url
        node._cached_absolute_url = url

    return tree


def _do_navigation(
    root=None,
    start_at=None,
    stop_at=None,
    current_node=None,
    expand_all_nodes=None,
    template_name=None,
    trees=None,
    **kwargs,
):
    nodes = SitemapNode._tree_manager.select_related("content_type", "parent")
    site_wide = True

    if template_name is None:
        template_name = "touchtechnology/common/templatetags/navigation.html"

    if expand_all_nodes is None:
        expand_all_nodes = False

    logger.debug("======== do_navigation ========")
    logger.debug("template_name: %r", template_name)
    logger.debug("expand_all_nodes: %r", expand_all_nodes)
    logger.debug("current_node: %r", current_node)

    if current_node is None and not expand_all_nodes:
        stop_at = max(start_at or 0, stop_at or 0, 0)

    if root is not None:
        site_wide = False

        if isinstance(root, str):
            try:
                root = resolve(root).kwargs.get("node")
            except Resolver404:
                root = resolve(reverse(root)).kwargs.get("node")

        logger.debug("root: %r", root)

        try:
            nodes = root.get_descendants(include_self=True)
        except AttributeError:
            nodes = SitemapNode.objects.none()

        if (
            current_node is not None
            and current_node.tree_id == root.tree_id
            and root.lft < current_node.lft
            and not expand_all_nodes
        ):
            nodes = tree_for_node(current_node)

    elif current_node is not None and not expand_all_nodes:
        site_wide = False
        nodes = tree_for_node(current_node)

    logger.debug("nodes: %r", nodes)

    # make sure we hide any nodes that are in a hidden part of the tree: those
    # which lie within the subtree of a hidden (or disabled) node of ``nodes``.
    # The database is asked whether each node lies within a hidden one, rather
    # than being asked for the hidden nodes first, because every page renders
    # several of these tags and each extra query is paid on every request.
    nodes_hidden_from_navigation = nodes.filter(
        Q(hidden_from_navigation=True) | Q(enabled=False)
    )

    within_hidden_node = nodes_hidden_from_navigation.filter(
        tree_id=OuterRef("tree_id"),
        lft__lte=OuterRef("lft"),
        rght__gte=OuterRef("lft"),
    ).order_by()

    nodes = nodes.exclude(Exists(within_hidden_node))

    logger.debug("nodes[cleaned]: %r", nodes)

    # An item's ancestors are all above it, so leaving out the levels below
    # ``stop_at`` keeps every item needed to work out a URL. ``start_at``
    # is applied to the list instead: the levels above it are those ancestors.
    if stop_at is not None:
        nodes = nodes.filter(level__lte=stop_at)

    # The lists in ``trees`` are shared with the other tags of this render, so
    # build new lists from them rather than changing them in place.
    if site_wide and trees is not None:
        if stop_at not in trees:
            trees[stop_at] = _navigation_tree(nodes)
        tree = trees[stop_at]
    else:
        tree = _navigation_tree(nodes)

    if start_at is not None:
        tree = [n for n in tree if n.level >= start_at]

    if not expand_all_nodes and current_node is not None:

        def func(node):
            """
            Filter function to determine if a node should appear in the
            navigation tree or not.
            """
            rel = current_node.rel(node)
            logger.debug("[%s] %s %s", rel, node.get_absolute_url(), node)
            return rel in {
                "ROOT",
                "ANCESTOR",
                "PARENT",
                "UNCLE",
                "ME",
                "SIBLING",
                "DESCENDANT",
            }

        logger.debug("[NODE] %s %r", current_node.get_absolute_url(), current_node)
        tree = [t for t in tree if func(t)]

    # re-sort the queryset to get our correct tree structure back
    tree = sorted(tree, key=operator.attrgetter("tree_id", "lft"))

    context = {
        "nodes": tree,
        "current_node": current_node,
        "hidden_nodes": nodes_hidden_from_navigation,
        "start_at": start_at,
        "stop_at": stop_at,
    }

    return render_to_string(template_name, context)


@register.simple_tag(takes_context=True)
def field(context, bf, label=None):
    if not isinstance(bf, BoundField):
        raise TypeError(f"{{% field %}} tag can only be used with BoundFields ({bf})")

    if bf.is_hidden:
        return smart_str(bf)

    widget = bf.field.widget
    widget_class_name = camel_case_to_underscores(widget.__class__.__name__)

    if label is None:
        label = bf.label

    if isinstance(widget, (CheckboxInput,)):
        radio_checkbox_input = True
    else:
        radio_checkbox_input = False

    if label:
        if isinstance(
            widget,
            (Input, Select, Textarea),
        ) and not isinstance(
            widget, (CheckboxInput, RadioSelect, CheckboxSelectMultiple, MultiWidget)
        ):
            # Use a <label> tag
            caption = bf.label_tag(label, attrs={"class": "field_name"})
        else:
            # Don't use a <label> tag
            label_suffix = bf.form.label_suffix or ""
            caption = f'<span class="field_name">{label}{label_suffix}</span>'
    else:
        caption = ""

    template_name = context.get(
        "field_template", "touchtechnology/common/templatetags/field.html"
    )

    field_context = {
        "f": bf,
        "caption": caption,
        "widget_class_name": widget_class_name,
        "radio_checkbox_input": radio_checkbox_input,
        "no_label": not bool(label),
    }

    return render_to_string(template_name, field_context)


@register.inclusion_tag("touchtechnology/common/templatetags/analytics.html")
def analytics(code=None):
    if code is None:
        code = getattr(settings, "GOOGLE_ANALYTICS", code)
    context = {
        "code": code,
        "debug": not os.environ.get("SITE_ENV", "dev") == "live",
    }
    return context


@register.inclusion_tag(
    "touchtechnology/common/templatetags/pagination.html", takes_context=True
)
def pagination(context):
    """
    The links to the other pages of a list. The template builds each with
    ``{% querystring %}``, which keeps the request's other parameters.
    """
    return context


@register.filter("type")
def get_type(obj):
    if isinstance(obj, QuerySet):
        return obj.model._meta.verbose_name
    elif isinstance(obj, Model):
        return obj._meta.verbose_name
    else:
        return obj.__class__.__name__


@register.filter("node_type")
def get_node_type(node):
    """
    The ``type`` of a sitemap node's object, read from the node's content
    type rather than the object itself.

    ``{{ node.object|type }}`` loads every node's object, one query each, only
    to name its model; a menu runs it for every item it shows. The content type
    comes from Django's per-process cache, so this makes no query. A node
    without an object gives "NoneType", as ``type`` does for ``None``.
    """
    if node.content_type_id is None or node.object_id is None:
        return get_type(None)
    model = ContentType.objects.get_for_id(node.content_type_id).model_class()
    if model is None:
        return get_type(None)
    return model._meta.verbose_name


@register.filter("types")
def get_type_plural(obj):
    if isinstance(obj, (QuerySet, FauxQueryset)):
        return obj.model._meta.verbose_name_plural
    elif isinstance(obj, Model):
        return obj._meta.verbose_name_plural
    else:
        # extremely naive
        return f"{obj.__class__.__name__}s"


@register.filter
def htmlentities(s):
    replaced_entities = named_entities(
        escape(s).encode("ascii", "xmlcharrefreplace").decode("utf8")
    )
    return mark_safe(replaced_entities)


@register.filter("abs")
def absolute_value(value):
    return abs(value)


@register.inclusion_tag("touchtechnology/common/templatetags/price.html")
def price(value, extra=""):
    context = {
        "SYMBOL": CURRENCY_SYMBOL,
        "AMOUNT": value or Decimal("0.00"),
        "EXTRA": extra,
    }
    return context


@register.filter("islice", is_safe=True)
def islice_(value, arg):
    """
    Returns an iterator slice of the list.
    """
    try:
        bits = []
        for x in arg.split(":"):
            if len(x) == 0:
                bits.append(None)
            else:
                bits.append(int(x))
        return islice(value, *bits)

    except (ValueError, TypeError):
        return value  # Fail silently.


@register.inclusion_tag("touchtechnology/common/templatetags/version.html")
def version(package, url=None):
    context = {}
    try:
        if package == "python":
            context = {
                "name": "Python",
                "project": "Python",
                "version": platform.python_version(),
                "release": None,
            }
        else:
            distribution = metadata.distribution(package)
            release = version_re.match(distribution.version).groupdict()
            context = {
                "name": distribution.metadata["Name"].lower(),
                "project": distribution.metadata["Name"],
                "version": distribution.version,
                "release": release.get("prerel"),
            }
    except metadata.PackageNotFoundError:
        logger.exception(
            'Attempting to lookup version for package "%s" not found',
            package,
        )
    if url:
        context["url"] = url
    return context


@register.filter("permchecker")
def create_permission_checker(objects, user):
    """
    Create an :class:`ObjectPermissionChecker` with ``user``'s permissions on
    ``objects`` prefetched.

    ``objects`` are the rows the template is about to show. Iterating them here
    fills a queryset's result cache, which the template's own loop then reuses,
    and guardian takes the primary keys from the rows rather than asking the
    database for them again. Rows that are not model instances (the Files list
    shows files and folders of the storage) have no permissions to prefetch.

    http://django-guardian.readthedocs.io/en/stable/userguide/performance.html

    A superuser's checker is not prefetched: guardian answers ``has_perm`` for
    an active superuser without its cache, and filling it would cost two
    queries per list (the primary keys and the model's permission codenames).
    """
    checker = ObjectPermissionChecker(user)
    if user.is_superuser:
        return checker
    objects = [obj for obj in objects if isinstance(obj, Model)]
    if not objects:
        return checker
    try:
        checker.prefetch_perms(objects)
    except UnboundLocalError:
        logger.exception(
            "https://github.com/django-guardian/django-guardian/issues/519"
        )
    return checker


@register.filter("checkperm")
def check_permission(obj, checker):
    """
    For a given model instance and a :class:`ObjectPermissionChecker` return
    which permissions the associated user has: on the instance, or on every
    instance of its model (a global permission), as the views accept with
    ``get_40x_or_None(..., accept_global_perms=True)``.

    The checker knows object permissions only, so the global ones are asked of
    the user through Django's own backend, which caches them on the user for
    the rest of the request.
    """
    user = checker.user
    return [
        model_perm
        for model_perm in get_all_perms_for_model_cached(obj._meta.model)
        if checker.has_perm(model_perm, obj)
        or (user is not None and user.has_perm(model_perm))
    ]


@register.filter("hasperm")
def has_permission(obj, user):
    try:
        model, manager = model_and_manager(obj)
    except NotModelManager:
        logger.exception('error="model cannot be determined"')
        return set()

    logger.debug(
        'model="%s.%s", object_id="%s", user="%s"',
        model._meta.app_label,
        model._meta.model_name,
        getattr(obj, "pk", ""),
        user.get_username(),
    )

    # Calculate the permissions this user has for the given object, both
    # directly and inferred by group memberships.
    perms = user.get_all_permissions(obj)
    perms |= user.get_group_permissions(obj)

    # What are the permissions that this model accepts?
    model_perms = get_all_perms_for_model_cached(model, ttl=300)

    # Superusers have all permissions, so add each permission that the model
    # accepts for this user to the set that has been explicitly cast.
    if user.is_superuser:
        perms.update(model_perms)

    # Otherwise we need to iterate the groups that the user belongs to and see
    # if they transfer permission to the user.
    else:
        for group in user.groups.all():
            group_perms = group.permissions.all()
            group_model_perms = [p.codename for p in model_perms if p in group_perms]
            logger.debug(
                'user="%s", group="%s", permissions="%s"',
                user.get_username(),
                group,
                ", ".join(group_model_perms),
            )
            perms.update(group_model_perms)

    # Log the resulting set of permissions for this user for this object.
    logger.debug('user="%s", permissions=%r', user.get_username(), perms)

    return perms


@register.simple_tag
def host():
    return socket.gethostname()


@register.inclusion_tag("touchtechnology/common/templatetags/hostname.html")
def hostname():
    hostname = socket.gethostname()
    host, domain = hostname.split(".", 1)
    return dict(hostname=hostname, host=host, domain=domain)


@register.simple_tag
def htmx_script():
    """
    The URL of the htmx library that ``django-htmx`` ships. Releases up to
    1.27 bundle it as ``htmx.min.js``; from 1.28 each file carries the major
    version of htmx it bundles, so the unversioned name is a 404.
    """
    for name in ("django_htmx/htmx.min.js", "django_htmx/htmx-2.min.js"):
        if finders.find(name):
            return static(name)
    return static("django_htmx/htmx.min.js")
