from django.db import migrations, models

#: Each scope's overlay template, and the scope whose it falls back to.
SCOPES = (
    ("competition", "site's"),
    ("season", "competition's"),
    ("division", "season's"),
    ("stage", "division's"),
)


class Migration(migrations.Migration):
    """
    Give each overlay template the database default that ``0080`` left out, so
    that a process still on the release before ``0080`` can create these models.
    """

    dependencies = [("competition", "0080_overlay_template")]

    operations = [
        migrations.AlterField(
            model_name=scope,
            name="overlay_template",
            field=models.TextField(
                blank=True,
                default="",
                db_default="",
                help_text=(
                    f"A whole 1920x1080 frame to lay over the live streams of this "
                    f"{scope}, in place of the usual one. Leave it empty to use the "
                    f"{parent}."
                ),
                verbose_name="Overlay template",
            ),
        )
        for scope, parent in SCOPES
    ]
