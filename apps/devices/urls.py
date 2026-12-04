from django.urls import path

from . import views, mapping_views, trajectory_recipe

app_name = 'devices'

urlpatterns = [
    path('log-records/', views.log_records, name='log_records'),
    path('api/plc-monitor/', views.api_plc_monitor, name='api_plc_monitor'),
    path('robot-trajectory-recipe/', trajectory_recipe.page, name='robot_trajectory_recipe'),
    path('api/manual-debug/', views.api_manual_debug, name='api_manual_debug'),
    path('api/plc-listener-debug/', views.api_plc_listener_debug, name='api_plc_listener_debug'),
    path('api/plc-logs/', views.api_plc_logs, name='api_plc_logs'),
    path('api/plc-points/', views.api_plc_points, name='api_plc_points'),
    path('plc-points/', views.plc_points_page, name='plc_points'),
    path('plc-mappings/', mapping_views.plc_mapping_library, name='plc_mapping_library'),
    path('api/rack-type-mappings/', mapping_views.rack_type_mappings, name='rack_type_mappings'),
    path('api/health/', views.api_device_health, name='api_device_health'),
    path('api/plc-global/', views.api_plc_global, name='api_plc_global'),
    path('api/plc-foam-debug/', views.api_plc_foam_debug, name='api_plc_foam_debug'),
    path('api/plc-position-debug/', views.api_plc_position_debug, name='api_plc_position_debug'),
    path('alarm-records/', views.alarm_records, name='alarm_records'),
    path('settings/', views.settings_page, name='settings'),
    path('status/', views.status, name='status'),
    path('signals/', views.signals, name='signals'),
    path('plc-config/', views.plc_config, name='plc_config'),
    path('plc-debug/', views.plc_debug, name='plc_debug'),
    path('api/plc-status/', views.api_plc_status, name='api_plc_status'),
    path('api/plc-read/', views.api_plc_read, name='api_plc_read'),
    path('api/plc-write/', views.api_plc_write, name='api_plc_write'),
]
