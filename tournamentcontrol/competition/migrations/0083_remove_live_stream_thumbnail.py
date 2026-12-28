from django.db import migrations


class Migration(migrations.Migration):
    """
    Stop using the address of a season's or match's live stream thumbnail.

    ``live_stream_thumbnail_image`` stores the picture itself. The models no
    longer have the address, but its columns and stored values stay until a
    later release drops them (see ``docs/migrations.md``). Both columns are
    already nullable, so the current code inserts rows without them, while a
    process on the release before this one goes on reading and writing them.
    """

    dependencies = [("competition", "0082_person_remove_personal_details")]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(
                    model_name="season", name="live_stream_thumbnail"
                ),
                migrations.RemoveField(
                    model_name="match", name="live_stream_thumbnail"
                ),
            ],
        ),
    ]
