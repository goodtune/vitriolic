from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("competition", "0078_matchevent"),
    ]

    operations = [
        migrations.AddField(
            model_name="team",
            name="abbreviation",
            field=models.CharField(
                blank=True,
                db_default="",
                default="",
                help_text=(
                    "Optional 3-letter abbreviation to be used on scoreboards; "
                    "overrides the club's."
                ),
                max_length=3,
            ),
        ),
    ]
