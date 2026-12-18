import logging
import os.path
from importlib.machinery import ModuleSpec
from importlib.util import module_from_spec
from urllib.parse import urlunparse

from django.conf import settings
from django.conf.urls.i18n import is_language_prefix_patterns_used
from django.contrib.auth.views import redirect_to_login
from django.contrib.sitemaps.views import sitemap
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.template import TemplateDoesNotExist
from django.urls import clear_url_caches, include, path
from django.utils.deprecation import MiddlewareMixin
from guardian.conf import settings as guardian_settings
from mptt.utils import tree_item_iterator

from touchtechnology.common.default_settings import (
    SITEMAP_HTTPS_OPTION,
    SITEMAP_ROOT,
)
from touchtechnology.common.models import SitemapNode
from touchtechnology.common.sitemaps import NodeSitemap
from touchtechnology.common.sites import AccountsSite
from touchtechnology.content.models import Redirect
from touchtechnology.content.utils import (
    DEHYDRATED_URLPATTERNS_TIMEOUT,
    _is_cache_outage,
    urlpatterns_cache_key,
    urlpatterns_cache_version,
)
from touchtechnology.content.views import dispatch

logger = logging.getLogger(__name__)
protect = AccountsSite(name="protect")


class SitemapNodeMiddleware(MiddlewareMixin):
    @staticmethod
    def dehydrated_urlpatterns():
        """
        Return the URL tree of the sitemap, as the cache keeps it. Build it
        from the sitemap nodes and cache it if the cache does not have it.
        """
        # Each tenant's tree is cached under its own version, the one that
        # saving or deleting a node in that tenant throws away.
        key = urlpatterns_cache_key()
        version = urlpatterns_cache_version()
        try:
            dehydrated = cache.get(key, [], version=version)
        except Exception as exc:
            # The cache server could not be reached: building the tree would
            # not help, as it could not be stored, and each further call would
            # wait for its own timeout.
            if _is_cache_outage(exc):
                raise
            # The entry could not be read, for example a tree pickled by code
            # that has since changed. Throw it away and build it again.
            logger.warning(
                "Cached URL tree %r (version %r) could not be read; rebuilding it.",
                key,
                version,
                exc_info=True,
            )
            try:
                cache.delete(key, version=version)
            except Exception:
                pass
            dehydrated = []

        if not dehydrated:
            logging.getLogger("newrelic.cache").debug("RECALCULATE URLCONF")

            # We need a secret set of account urls so we can bounce the user
            # here if the page is protected. As we haven't yet embedded our
            # url conf (we're in the middle of building it!) the sign in url is
            # found by name in process_view, once the request has it.
            try:
                root = SitemapNode._tree_manager.root_nodes().first()
            except ObjectDoesNotExist:
                root = None
            dehydrated.append(
                {"route": "p/", "site": protect, "kwargs": {"node": root}}
            )

            enabled_nodes = SitemapNode._tree_manager.all()
            related_nodes = enabled_nodes.select_related("content_type")

            def has_disabled_ancestors(st):
                for ancestor in st["ancestors"]:
                    if not ancestor.enabled:
                        return True
                return False

            def get_absolute_url(n, st):
                assert not n.is_root_node()
                offset = 1 if st["ancestors"][0].slug == SITEMAP_ROOT else 0
                paths = [ancestor.slug for ancestor in st["ancestors"][offset:]]
                if paths:
                    return os.path.join(os.path.join(*paths), n.slug)
                return n.slug

            for node, struct in tree_item_iterator(related_nodes, True, lambda x: x):
                # Skip over nodes that they themselves or have disabled ancestors.
                if not node.enabled:
                    logger.debug("%r is disabled, omit from urlconf", node)
                    continue
                if has_disabled_ancestors(struct):
                    logger.debug("%r has disabled ancestor, omit from urlconf", node)
                    continue

                if node.is_root_node() and node.slug == SITEMAP_ROOT:
                    part = ""
                elif node.is_root_node():
                    part = node.slug
                else:
                    part = get_absolute_url(node, struct)

                if part and settings.APPEND_SLASH:
                    part += "/"

                if (
                    node.content_type is not None
                    and node.content_type.model == "placeholder"
                ):
                    try:
                        app = node.object.site(node)
                    except (AttributeError, ImportError, ValueError):
                        logger.exception(
                            "Application is unavailable, disabling this node."
                        )
                        node.disable()
                    else:
                        pattern = {
                            "route": part,
                            "site": app,
                            "kwargs": dict(node=node, **node.kwargs),
                            "name": app.name,
                        }
                        # When nesting applications we need to ensure that any
                        # root url is not clobbered by the patterns of the
                        # parent application. In these cases, force them to the
                        # top of the map.
                        if (
                            node.parent
                            and node.parent.content_type
                            and node.parent.content_type.model == "placeholder"
                        ):
                            dehydrated.insert(0, pattern)
                        else:
                            dehydrated.append(pattern)

                elif node.object_id is None:
                    dehydrated.append(
                        {
                            "route": part,
                            "view": dispatch,
                            "kwargs": dict(node=node, url=part),
                            "name": f"folder_{node.pk}",
                        }
                    )

                else:
                    dehydrated.append(
                        {
                            "route": part,
                            "view": dispatch,
                            "kwargs": dict(page_id=node.object_id, node=node, url=part),
                            "name": f"page_{node.object_id if node.object_id else None}",
                        }
                    )

            cache.set(
                key,
                dehydrated,
                timeout=DEHYDRATED_URLPATTERNS_TIMEOUT,
                version=version,
            )

        return dehydrated

    def process_request(self, request):
        dehydrated = self.dehydrated_urlpatterns()

        # Always start with the project wide ROOT_URLCONF and add our sitemap.xml view
        urlpatterns = [
            path(
                "sitemap.xml",
                sitemap,
                {"sitemaps": {"nodes": NodeSitemap}},
                name="sitemap",
            ),
            path("", include(settings.ROOT_URLCONF)),
        ]

        # Construct the cache of url pattern definitions. We are not keeping
        # the actual patterns, because pickling is problematic for the .url
        # instancemethod - instead we keep the skeleton and build it on the
        # fly from cache... rehydrating it ;)
        for node in dehydrated:
            try:
                pattern = path(
                    node["route"],
                    node["view"],
                    node["kwargs"],
                    name=node.get("name"),
                )
            except KeyError:
                pattern = path(
                    node["route"],
                    node["site"].urls,
                    node["kwargs"],
                    name=node["site"].name,
                )
            urlpatterns.append(pattern)

        # Create a new module on the fly and attach the rehydrated urlpatterns
        dynamic_urls = module_from_spec(ModuleSpec("dynamic_urls", None))
        dynamic_urls.urlpatterns = urlpatterns

        # Attach the module to the request
        request.urlconf = dynamic_urls

    def process_view(self, request, view_func, view_args, view_kwargs):
        node = view_kwargs.get("node")

        if node:
            required = node.restrict_to_groups.all()

            if required:
                # An anonymous user will never be a member of a group, so make
                # them go off and be authenticated.
                if request.user.is_anonymous:
                    return redirect_to_login(node.get_absolute_url(), "accounts:login")

                # A user who is not a member of a suitable group should get a
                # 403 page.
                groups = request.user.groups.all()
                if set(required).difference(groups):
                    if guardian_settings.RENDER_403:
                        try:
                            return render(
                                request,
                                guardian_settings.TEMPLATE_403,
                                {},
                                status=403,
                            )
                        except TemplateDoesNotExist as e:
                            if settings.DEBUG:
                                raise e
                    elif guardian_settings.RAISE_403:
                        raise PermissionDenied
                    return HttpResponseForbidden()

        if (
            SITEMAP_HTTPS_OPTION
            and node
            and node.require_https
            and not request.is_secure()
        ):
            host = request.META.get("HTTP_HOST")
            path = request.META.get("PATH_INFO")
            redirect_to = urlunparse(("https", host, path, "", "", ""))
            return redirect(redirect_to)

    def process_response(self, request, response):
        # Each request creates a unique dynamic module for request.urlconf.
        # Django has several @functools.cache caches keyed by the urlconf
        # module or its resolvers, and they never evict an entry. Since our
        # module is unique per request, each one would keep every request's
        # module and its whole tree of URL patterns, without limit.
        #
        # clear_url_caches() clears the resolver caches (_get_cached_resolver,
        # get_ns_resolver and get_callable). It does not clear the cache that
        # LocaleMiddleware fills when it asks whether the urlconf uses
        # i18n_patterns, and Django has no function that does, so clear it
        # too. A LocaleMiddleware above this one asks again after this runs,
        # so it keeps the module of the latest request until the next one.
        #
        # Django turns an exception in the view into a response before it
        # comes back through here, so this runs for those requests as well.
        clear_url_caches()
        is_language_prefix_patterns_used.cache_clear()
        return response


def redirect_middleware(get_response):
    def middleware(request):
        objects = Redirect.objects.filter(source_url__exact=request.path)
        if objects.exists():
            instance = objects.first()
            return redirect(instance.destination_url, instance.permanent)
        return get_response(request)

    return middleware
