from django.db.models import Prefetch
from rest_framework import serializers
from rest_framework_nested.serializers import NestedHyperlinkedModelSerializer

from tournamentcontrol.competition import models
from tournamentcontrol.competition.query import season_visible_q

from .viewsets import VisibleViewSet


class ListSeasonSerializer(NestedHyperlinkedModelSerializer):
    parent_lookup_kwargs = {"competition_slug": "competition__slug"}

    class Meta:
        model = models.Season
        fields = ("title", "slug", "url")
        extra_kwargs = {
            "url": {"lookup_field": "slug", "view_name": "v1:competition:season-detail"}
        }


class ListCompetitionSerializer(serializers.HyperlinkedModelSerializer):
    class Meta:
        model = models.Competition
        fields = ("title", "slug", "url")
        extra_kwargs = {
            "url": {
                "lookup_field": "slug",
                "view_name": "v1:competition:competition-detail",
            }
        }


class CompetitionSerializer(ListCompetitionSerializer):
    seasons = ListSeasonSerializer(many=True, read_only=True)

    class Meta(ListCompetitionSerializer.Meta):
        fields = ("title", "slug", "url", "seasons")


class CompetitionViewSet(VisibleViewSet):
    queryset = models.Competition.objects.public()
    serializer_class = CompetitionSerializer
    list_serializer_class = ListCompetitionSerializer

    def get_queryset(self):
        seasons = models.Season.objects.filter(season_visible_q(self.request.user))
        return (
            super()
            .get_queryset()
            .prefetch_related(Prefetch("seasons", queryset=seasons))
        )
