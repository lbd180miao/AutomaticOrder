from django.urls import path

from . import views
from . import gateway_views, communication_views

app_name = 'mes'

urlpatterns = [
    path('communication/config/', communication_views.connection_config, name='communication_config'),
    path('communication/', communication_views.page, name='communication'),
    path('communication/records/<uuid:task_id>/', communication_views.detail, name='communication_detail'),
    path('communication/status/', communication_views.status, name='communication_status'),
    path('communication/control/', communication_views.control, name='communication_control'),
    path('api/local-binding/save/', views.local_binding_save, name='local_binding_save'),
    path('api/local-binding/<int:binding_id>/seal/', views.local_binding_seal, name='local_binding_seal'),
    path('gateway/', gateway_views.page, name='gateway'),
    path('gateway/status/', gateway_views.status, name='gateway_status'),
    path('gateway/test/', gateway_views.test, name='gateway_test'),
    # 主页面
    path('records/', views.record_list, name='record_list'),
    path('recipe-check/', views.recipe_check, name='recipe_check'),

    # API
    path('api/stats/', views.stats_api, name='stats_api'),
    path('api/racks/<int:rack_id>/refresh-recipe/', views.refresh_recipe_api, name='refresh_recipe_api'),
    path('api/recipe-verification/', views.recipe_verification_api, name='recipe_verification_api'),
    path('api/rack-measurement/debug/', views.rack_measurement_debug_api, name='rack_measurement_debug_api'),
    path('api/rack-measurement/profile/', views.rack_measurement_profile_api, name='rack_measurement_profile_api'),
    path('api/retry/<int:record_id>/', views.retry_api, name='retry_api'),
    path('api/test/', views.test_upload_api, name='test_upload_api'),
    path('api/binding/update/', views.binding_update_api, name='binding_update_api'),
    path('api/binding/add/', views.binding_add_api, name='binding_add_api'),
    path('api/rack-binding/save/', views.rack_binding_save_api, name='rack_binding_save_api'),
    path('api/manual-reupload/', views.manual_reupload_binding_api, name='manual_reupload_binding_api'),
    path('api/recipe-tolerance/save/', views.recipe_tolerance_save_api, name='recipe_tolerance_save_api'),
    path('api/rack-products/<str:rack_code>/', views.rack_products_api, name='rack_products_api'),
]
