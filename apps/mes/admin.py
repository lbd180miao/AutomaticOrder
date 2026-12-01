from django.contrib import admin

from .models import LocalBinding, MesRecord, PkgTypeMapping


admin.site.register(MesRecord)


@admin.register(LocalBinding)
class LocalBindingAdmin(admin.ModelAdmin):
    list_display = ('rack_code', 'seal_status', 'expected_quantity', 'mes_hu_qty', 'bin_code', 'updated_at')
    list_filter = ('seal_status',)
    search_fields = ('rack_code', 'bin_code')


@admin.register(PkgTypeMapping)
class PkgTypeMappingAdmin(admin.ModelAdmin):
    list_display = ('pkg_type_code', 'rack_type', 'plc_value', 'enabled', 'updated_at')
    list_filter = ('rack_type', 'plc_value', 'enabled')
    search_fields = ('pkg_type_code',)
    list_editable = ('rack_type', 'plc_value', 'enabled')
