import os

from django.conf import settings
from django.conf.urls.static import static
from django.contrib.sitemaps.views import sitemap
from django.urls import include, path
from oauth2_provider.urls import metadata_urlpatterns

from touchtechnology.admin.shells import DEFAULT_SHELL
from touchtechnology.admin.sites import site
from touchtechnology.common.sitemaps import NodeSitemap
from touchtechnology.common.sites import AccountsSite
from touchtechnology.news.sites import NewsSite
from tournamentcontrol.competition.compops.sites import CompOpsSite

# The shell the admin wears: the demo project reads it from the environment so
# the harness can serve either one.
site.shell = os.environ.get("ADMIN_SHELL", DEFAULT_SHELL)

accounts = AccountsSite()
news = NewsSite()
compops = CompOpsSite()

urlpatterns = [
    path("admin/mcp/", include("tournamentcontrol.competition.mcp.admin.urls")),
    path("admin/", site.urls),
    path("accounts/", accounts.urls),
    path("news/", news.urls),
    path("mcp/", include("tournamentcontrol.competition.mcp.urls")),
    path("compops/", compops.urls),
    # The OAuth 2.0 authorization server; the RFC 8414 and RFC 9728
    # discovery documents are served from the site root.
    path("o/", include("oauth2_provider.urls", namespace="oauth2_provider")),
    path(
        "",
        include(
            (metadata_urlpatterns, "oauth2_provider"), namespace="oauth2_discovery"
        ),
    ),
    path("api/", include("touchtechnology.common.rest.urls")),
    path("", include("touchtechnology.common.urls")),
    path("sitemap.xml", sitemap, {"sitemaps": {"nodes": NodeSitemap}}, name="sitemap"),
]

# Serve uploaded media when DEBUG is on; a no-op otherwise.
urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
