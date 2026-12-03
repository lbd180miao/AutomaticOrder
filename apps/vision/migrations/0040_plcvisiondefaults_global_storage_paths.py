from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('vision', '0039_alter_racklocationrecipe_foam_duration_seconds'),
    ]

    operations = [
        migrations.AddField(
            model_name='plcvisiondefaults',
            name='history_3d_dir',
            field=models.CharField(
                default='3d_SDK/pic1',
                help_text='全局 3D 定位历史数据包保存目录；修改后同步所有配方并全局生效。',
                max_length=512,
                verbose_name='全局 3D 历史记录路径',
            ),
        ),
        migrations.AddField(
            model_name='plcvisiondefaults',
            name='known_history_3d_dirs',
            field=models.JSONField(blank=True, default=list, verbose_name='曾用 3D 历史记录路径'),
        ),
        migrations.AddField(
            model_name='plcvisiondefaults',
            name='known_video_2d_dirs',
            field=models.JSONField(blank=True, default=list, verbose_name='曾用 2D 视频保存路径'),
        ),
        migrations.AddField(
            model_name='plcvisiondefaults',
            name='video_2d_dir',
            field=models.CharField(
                default='2d_SDK/pic',
                help_text='全局 2D 泡棉触发录像保存目录；修改后同步所有配方并全局生效。',
                max_length=512,
                verbose_name='全局 2D 视频保存路径',
            ),
        ),
    ]
