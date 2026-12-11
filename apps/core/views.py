from django.shortcuts import redirect
from django.conf import settings


def dashboard(request):
    """根路径直接进入设备页面。"""
    return redirect('mes:record_list' if settings.MES_ONLY_UI else 'devices:status')
