from django.db import migrations, models


def classify_legacy(apps, schema_editor):
    logs = apps.get_model('devices', 'PLCListenerLog').objects.using(schema_editor.connection.alias)
    from django.db.models import Q
    logs.filter(Q(message__startswith='[ERROR]') | Q(message__contains='[报警]') |
                Q(message__contains='断线')).update(level='ERROR')
    logs.filter(message__startswith='[WARN]').update(level='WARN')


class Migration(migrations.Migration):
    dependencies = [('devices', '0004_plclistenerlog_plclogwindow')]
    operations = [
        migrations.AddField('plclistenerlog', 'level', models.CharField(max_length=8, default='INFO', db_index=True)),
        migrations.AddField('plclistenerlog', 'event_code', models.CharField(max_length=80, default='legacy', db_index=True)),
        migrations.AddField('plclistenerlog', 'trace_id', models.CharField(max_length=64, blank=True, db_index=True)),
        migrations.AddField('plclistenerlog', 'cause', models.TextField(blank=True)),
        migrations.AddField('plclistenerlog', 'action', models.TextField(blank=True)),
        migrations.AddField('plclistenerlog', 'outcome', models.TextField(blank=True)),
        migrations.AddField('plclistenerlog', 'context', models.JSONField(default=dict, blank=True)),
        migrations.RunPython(classify_legacy, migrations.RunPython.noop),
    ]
