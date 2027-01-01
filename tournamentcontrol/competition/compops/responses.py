"""
Answer a request either as HTML (plain browser) or as a Datastar SSE
response that patches elements by id (the page's JavaScript).
"""

from datastar_py.django import (
    DatastarResponse,
    ServerSentEventGenerator as SSE,
)
from django.http import HttpResponse
from django.shortcuts import redirect


def fragment_response(request, html, mode=None):
    """``html`` as it is, or as a Datastar patch in ``mode`` (default a morph)."""
    if request.datastar:
        return DatastarResponse(SSE.patch_elements(html, mode=mode))
    return HttpResponse(html)


def signed_out():
    """
    Answer a scorer's page whose sign-in has expired. Datastar follows a
    redirect and would put the sign-in page in the place of the scorer's, with
    the presses it is waiting to send, so the page is only told.
    """
    return HttpResponse(status=401)


def patches(request, fragments, signals=None, redirect_to="", page=None, mode=None):
    """
    Answer a change either as Datastar patches or, for a plain browser, with
    a redirect to ``redirect_to``.

    A refusal the user must read cannot be redirected away from, so the view
    passes ``page``: a callable returning the full page (status 200) to send
    a plain browser instead. ``fragments`` may also be a callable, so a plain
    browser's request does not render what only Datastar would use. ``mode``
    is the Datastar patch mode of every fragment; the default morphs them.
    """
    if not request.datastar:
        if page is not None:
            return page()
        return redirect(redirect_to)
    if callable(fragments):
        fragments = fragments()
    events = [SSE.patch_elements(html, mode=mode) for html in fragments]
    if signals:
        events.append(SSE.patch_signals(signals))
    return DatastarResponse(events)
