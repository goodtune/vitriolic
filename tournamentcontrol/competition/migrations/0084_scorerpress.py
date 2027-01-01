import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

import touchtechnology.common.db.models


class Migration(migrations.Migration):
    dependencies = [
        ("competition", "0083_remove_live_stream_thumbnail"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ScorerPress",
            fields=[
                (
                    "id",
                    models.UUIDField(editable=False, primary_key=True, serialize=False),
                ),
                ("device", models.CharField(max_length=64)),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("score", "Score"),
                            ("undo", "Score taken off"),
                            ("start", "Clock start"),
                            ("player", "Player named"),
                        ],
                        max_length=10,
                    ),
                ),
                ("made_at", models.DateTimeField()),
                ("received_at", models.DateTimeField()),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("recorded", "Recorded"),
                            ("unchanged", "Nothing to change"),
                            ("refused", "Refused"),
                        ],
                        max_length=10,
                    ),
                ),
                (
                    "refusal",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("invalid", "This press could not be read."),
                            (
                                "id-used",
                                "This press was sent by someone else or elsewhere.",
                            ),
                            ("unknown-score", "There is no such score in this match."),
                            ("unnamed-score", "This press does not say which score."),
                            (
                                "not-latest",
                                "This is no longer the team's latest score.",
                            ),
                            (
                                "not-a-player",
                                "This person does not play for that team.",
                            ),
                        ],
                        max_length=20,
                    ),
                ),
                (
                    "event",
                    touchtechnology.common.db.models.ForeignKey(
                        db_constraint=False,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="competition.matchevent",
                    ),
                ),
                (
                    "match",
                    touchtechnology.common.db.models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="competition.match",
                    ),
                ),
                (
                    "user",
                    touchtechnology.common.db.models.ForeignKey(
                        db_constraint=False,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "verbose_name": "scorer press",
                "verbose_name_plural": "scorer presses",
                "ordering": ("received_at", "made_at", "pk"),
            },
        ),
    ]
