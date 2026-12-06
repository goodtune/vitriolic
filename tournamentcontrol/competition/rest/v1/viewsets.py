from django.utils.cache import patch_cache_control, patch_vary_headers
from rest_framework import viewsets

from tournamentcontrol.competition.query import may_preview


class SlugViewSet(viewsets.ModelViewSet):
    lookup_field = "slug"

    def get_serializer_class(self):
        if self.action == "list" and hasattr(self, "list_serializer_class"):
            return self.list_serializer_class
        return super().get_serializer_class()


class VisibleViewSet(SlugViewSet):
    """
    A viewset of what the public site shows: its ``get_queryset`` leaves out
    disabled competitions, disabled seasons and draft divisions, except what
    the user may preview (``tournamentcontrol.competition.query``).

    A response to a user who may preview anything (a superuser or a staff
    user) is sent with ``Cache-Control: private`` and ``Vary: Cookie``, so
    that no shared cache keeps it for the public.
    """

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        if may_preview(request.user):
            patch_cache_control(response, private=True)
            patch_vary_headers(response, ["Cookie"])
        return response
