"""[User Facing] Utility views for preferences."""

from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from touchtechnology.common.backgrounds import (
    background_revision,
    get_background_palette,
)
from touchtechnology.common.forms.tz import SelectTimezoneForm


@require_POST
def set_timezone(request):
    """Persist the selected timezone on the user session or cookie."""
    url = request.META.get("HTTP_REFERER", "/")
    response = HttpResponseRedirect(url)

    form = SelectTimezoneForm(data=request.POST)
    if form.is_valid():
        tz = form.cleaned_data["tz"]
        if hasattr(request, "session"):
            request.session["django_timezone"] = str(tz)
        else:
            response.set_cookie("django_timezone", str(tz))

    if not url_has_allowed_host_and_scheme(url, request.get_host()):
        raise Http404

    return response


def background(request, theme, revision=None):
    """
    Serve the animated background for ``theme`` as an SVG image.

    The current revision is cached for a year; any other revision redirects
    to it. Nothing here reads the session, sets a cookie, or touches the
    database or ``request.site``, so any host may serve and cache it.
    """
    palette = get_background_palette(theme)
    current = background_revision(palette)
    if revision != current:
        response = HttpResponseRedirect(
            reverse("background", kwargs={"theme": theme, "revision": current})
        )
        response["Cache-Control"] = "public, max-age=60"
        return response
    content = render_to_string(
        "touchtechnology/common/backgrounds/bubbles.svg", {"palette": palette}
    )
    response = HttpResponse(content, content_type="image/svg+xml")
    response["Cache-Control"] = "public, max-age=31536000, immutable"
    return response
