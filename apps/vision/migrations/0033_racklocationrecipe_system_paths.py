from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('vision', '0032_racklocationrecipe_foam_duration_seconds'),
    ]

    operations = [
        migrations.AddField(
            model_name='racklocationrecipe',
            name='history_3d_dir',
            field=models.CharField(
                default='3d_SDK/pic1',
                help_text='3D 定位历史数据包保存目录；支持绝对路径或相对数据目录的路径。',
                max_length=512,
                verbose_name='3D 历史记录路径',
            ),
        ),
        migrations.AddField(
            model_name='racklocationrecipe',
            name='video_2d_dir',
            field=models.CharField(
                default='2d_SDK/pic',
                help_text='2D 泡棉触发录像保存目录；支持绝对路径或相对数据目录的路径。',
                max_length=512,
                verbose_name='2D 视频保存路径',
            ),
        ),
    ]
