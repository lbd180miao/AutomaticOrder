from django.db import models

from apps.core.constants import DeviceStatus, DeviceType, SignalDirection
from apps.core.models import TimeStampedModel


class Device(TimeStampedModel):
    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=128)
    device_type = models.CharField(max_length=64, choices=DeviceType.choices)
    protocol = models.CharField(max_length=64, blank=True)
    address = models.CharField(max_length=255, blank=True)
    configuration = models.JSONField(default=dict, blank=True)
    enabled = models.BooleanField(default=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=32, choices=DeviceStatus.choices, default=DeviceStatus.UNKNOWN)

    def __str__(self):
        return self.code


class DeviceSignalRecord(TimeStampedModel):
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name='signals')
    signal_name = models.CharField(max_length=128)
    signal_value = models.CharField(max_length=255)
    direction = models.CharField(max_length=16, choices=SignalDirection.choices, default=SignalDirection.IN)
    raw_payload = models.JSONField(default=dict, blank=True)
    recorded_at = models.DateTimeField(null=True, blank=True)


class PLCListenerLog(models.Model):
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    category = models.CharField(max_length=16, db_index=True)
    message = models.TextField()
    level = models.CharField(max_length=8, default='INFO', db_index=True)
    event_code = models.CharField(max_length=80, default='legacy', db_index=True)
    trace_id = models.CharField(max_length=64, blank=True, db_index=True)
    cause = models.TextField(blank=True)
    action = models.TextField(blank=True)
    outcome = models.TextField(blank=True)
    context = models.JSONField(default=dict, blank=True)


class PLCLogWindow(models.Model):
    started_at = models.DateTimeField()


class RobotTrajectory(models.Model):
    rack_type = models.CharField(max_length=32, unique=True)
    values = models.JSONField(default=dict)
