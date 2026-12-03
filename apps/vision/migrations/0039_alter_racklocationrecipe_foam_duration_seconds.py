from django.db import migrations, models


def clamp_legacy_foam_durations(apps, schema_editor):
    RackLocationRecipe = apps.get_model('vision', 'RackLocationRecipe')
    RackLocationRecipe.objects.filter(foam_duration_seconds__gt=10).update(foam_duration_seconds=10)
    RackLocationRecipe.objects.filter(foam_duration_seconds__lt=1).update(foam_duration_seconds=5)


class Migration(migrations.Migration):

    dependencies = [
        ('vision', '0038_racklocationrecipe_capture_pose_slot'),
    ]

    operations = [
        migrations.RunPython(clamp_legacy_foam_durations, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='racklocationrecipe',
            name='foam_duration_seconds',
            field=models.PositiveSmallIntegerField(
                choices=(
                    (1, '1 秒'),
                    (2, '2 秒'),
                    (3, '3 秒'),
                    (4, '4 秒'),
                    (5, '5 秒'),
                    (6, '6 秒'),
                    (7, '7 秒'),
                    (8, '8 秒'),
                    (9, '9 秒'),
                    (10, '10 秒'),
                ),
                default=5,
                verbose_name='2D 泡棉检测时间（秒）',
            ),
        ),
    ]
