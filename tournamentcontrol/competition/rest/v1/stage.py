from rest_framework import serializers

from tournamentcontrol.competition import models
from tournamentcontrol.competition.query import division_visible_q

from .division import ListMatchSerializer, ListTeamSerializer
from .viewsets import VisibleViewSet


class StageSerializer(serializers.ModelSerializer):
    matches = ListMatchSerializer(many=True, read_only=True)
    teams = ListTeamSerializer(many=True, read_only=True)
    pools = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = models.Stage
        fields = ("title", "slug", "teams", "matches", "pools")

    def get_pools(self, obj):
        return [{"id": pool.pk, "title": pool.title} for pool in obj.pools.all()]


class StageViewSet(VisibleViewSet):
    serializer_class = StageSerializer

    def get_queryset(self):
        return models.Stage.objects.filter(
            division_visible_q(self.request.user, "division"),
            division__slug=self.kwargs["division_slug"],
            division__season__slug=self.kwargs["season_slug"],
            division__season__competition__slug=self.kwargs["competition_slug"],
        )
