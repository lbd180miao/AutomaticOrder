from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('vision', '0029_visiontask_is_production')]
    operations = [migrations.AddField(
        model_name='racklocationrecipe', name='foam_color',
        field=models.CharField('泡棉颜色', max_length=8, default='gray',
                               choices=[('gray', '灰色'), ('white', '白色')]),
    )]
