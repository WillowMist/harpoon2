from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('entities', '0018_manager_bindery_fields'),
    ]

    operations = [
        migrations.AddField(
            model_name='seedbox',
            name='sftp_listing_mode',
            field=models.CharField(
                choices=[
                    ('auto', 'Auto-detect (probe once, then remember)'),
                    ('listdir_attr', 'listdir_attr - one round-trip per directory'),
                    ('listdir_stat', 'listdir + stat per file - works everywhere, slower'),
                ],
                default='auto',
                help_text=(
                    "How to list remote directories over SFTP. 'listdir_attr' asks the "
                    "server for each entry's size and mode in the directory read, so a "
                    "directory costs one round-trip instead of one per file - but not "
                    "every SFTP server supports it. 'auto' probes the seedbox the first "
                    "time it is used and remembers the method that worked."
                ),
                max_length=20,
            ),
        ),
    ]
