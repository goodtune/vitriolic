from django.urls import path
from django.views.i18n import set_language

from touchtechnology.common.views import background, set_timezone

urlpatterns = [
    path("i18n/set-language/", set_language, name="set-language"),
    path("i18n/set-timezone/", set_timezone, name="set-timezone"),
    # The underscore keeps a slugified content page from shadowing these.
    path(
        "_backgrounds/<slug:theme>.<str:revision>.svg",
        background,
        name="background",
    ),
    path("_backgrounds/<slug:theme>.svg", background, name="background-current"),
]
