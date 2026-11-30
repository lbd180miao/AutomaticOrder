from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('vision', '0031_dual_rack_vision_defaults'),
    ]

    operations = [
        migrations.AddField(
            model_name='racklocationrecipe',
            name='foam_duration_seconds',
            field=models.PositiveSmallIntegerField(
                choices=((5, '5 秒'), (10, '10 秒'), (15, '15 秒')),
                default=5,
                verbose_name='2D 泡棉检测时间（秒）',
            ),
        ),
    ]
