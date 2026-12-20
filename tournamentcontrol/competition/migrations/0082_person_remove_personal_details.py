from django.db import migrations, models

#: The columns that are NOT NULL until this migration; ``date_of_birth`` has
#: always been nullable.
NOT_NULL = (
    ("gender", 1),
    ("home_phone", 30),
    ("work_phone", 30),
    ("mobile_phone", 30),
)

REMOVED = ("gender", "date_of_birth", "home_phone", "work_phone", "mobile_phone")


class Migration(migrations.Migration):
    """
    Stop using a person's gender, date of birth and phone numbers.

    The model no longer has the fields, but their columns and stored values
    stay until a later release drops them (see ``docs/migrations.md``). The
    columns that were NOT NULL become nullable, as the current code inserts
    people without them, while a process on the release before this one goes
    on reading and writing them.

    Reversing it gives the people added since an empty value in place of NULL,
    which is what the release before this one stored for a value not given,
    and makes those columns NOT NULL again.
    """

    dependencies = [("competition", "0081_overlay_template_db_default")]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="person", name=name)
                for name in REMOVED
            ],
            database_operations=[
                *(
                    migrations.AlterField(
                        model_name="person",
                        name=name,
                        field=models.CharField(max_length=length, null=True),
                    )
                    for name, length in NOT_NULL
                ),
                # Nothing forwards. Backwards it runs ahead of the reverse of
                # the AlterField operations above, so that no NULL is left
                # when the columns become NOT NULL again. Its updates must not
                # leave deferred constraint checks pending, or PostgreSQL
                # refuses to alter the table in the same transaction.
                migrations.RunSQL(
                    migrations.RunSQL.noop,
                    reverse_sql=[
                        "SET CONSTRAINTS ALL IMMEDIATE",
                        *(
                            f"UPDATE competition_person SET {name} = '' "
                            f"WHERE {name} IS NULL"
                            for name, _ in NOT_NULL
                        ),
                        "SET CONSTRAINTS ALL DEFERRED",
                    ],
                ),
            ],
        ),
    ]
