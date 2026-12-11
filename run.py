"""Source and frozen executable entry point."""
import argparse
import os
import sys

# Numerical libraries otherwise create a pool per CPU for every web/camera
# process. Apply before any NumPy/SciPy/SDK import, including worker dispatch.
# Preserve an explicit site tuning value.
for _thread_setting in ('OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS',
                        'NUMEXPR_NUM_THREADS', 'BLIS_NUM_THREADS'):
    os.environ.setdefault(_thread_setting, '1')
# One ordered 3D job uses bounded OpenMP parallelism; BLAS stays single-threaded.
os.environ.setdefault('OMP_NUM_THREADS', str(min(4, max(1, (os.cpu_count() or 2) // 2))))


def positive_threads(value):
    value = int(value)
    if not 1 <= value <= 64:
        raise argparse.ArgumentTypeError('threads must be between 1 and 64')
    return value


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    from machine_license import enforce_startup
    build_role = enforce_startup()
    if argv == ['--check-license']:
        print('License OK: ' + (build_role or 'source'), flush=True)
        return 0
    if argv[:1] == ['--hik-capture']:
        from apps.devices.adapters.hik_capture_worker import main as hik_main
        return hik_main(argv[1:])
    # Frozen executables cannot interpret Python's -m option.
    if argv[:1] == ['--rvc-service']:
        from rvc_service.__main__ import main as camera_main
        return camera_main(argv[1:])
    parser = argparse.ArgumentParser(description='AutomaticOrder server')
    parser.add_argument('--threads', type=positive_threads,
                        default=os.environ.get('WAITRESS_THREADS', '8'))
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--data-dir', help='Persistent directory containing db.sqlite3 and media')
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args(argv)
    from pathlib import Path
    from instance_lock import acquire
    import param_storage
    executable = Path(sys.executable).resolve() if getattr(sys, 'frozen', False) else None
    directory = param_storage.resolve_data_dir(
        data_dir=args.data_dir,
        base_dir=Path(__file__).parent,
        executable=executable,
    )
    from deployment import configure, start_gateway
    deployment = configure(directory, executable=executable)
    directory.mkdir(parents=True, exist_ok=True)
    runtime_directory = param_storage.runtime_data_dir(directory)
    runtime_directory.mkdir(parents=True, exist_ok=True)
    instance_handle = acquire(runtime_directory)
    if executable:
        from startup_registration import register
        register(executable, directory)
    os.environ['AUTOMATIC_ORDER_DATA_DIR'] = str(directory)
    if args.data_dir or os.environ.get('AUTOMATIC_ORDER_RUNTIME_DIR'):
        os.environ['AUTOMATIC_ORDER_RUNTIME_DIR'] = str(runtime_directory)
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'AutomaticOrder.settings')
    import whitenoise.middleware  # Ensure PyInstaller includes this module.
    import django
    django.setup()
    # Existing field databases must match the new code before any query runs.
    from startup_migrations import apply_pending_migrations
    apply_pending_migrations()
    import logging
    logging.getLogger('apps.rvc_camera').setLevel(logging.INFO)
    from waitress import create_server
    from django.core.wsgi import get_wsgi_application
    from django.conf import settings
    print(f'AutomaticOrder: threads={args.threads}, media={settings.MEDIA_ROOT}', flush=True)
    application = get_wsgi_application()
    from apps.vision.history_retention import run_startup_cleanup
    run_startup_cleanup()
    from apps.workflow.listener import start_listener, stop_listener
    # Bind before starting the PLC worker. If the port is already in use,
    # this instance must not send a scan or acknowledge a hardware trigger.
    server = create_server(application, host=args.host, port=args.port, threads=args.threads)
    from apps.vision.history_cycle import start_history_timer
    start_history_timer()
    from apps.vision.archive_queue import start_worker
    start_worker()
    gateway_server = None
    try:
        if deployment.get('role') == 'external':
            gateway_server = start_gateway(directory)
        if settings.MES_GATEWAY_ENABLED:
            from apps.mes.remote_client import start_worker
            start_worker()
        from apps.devices.plc_io import clear_stale_heartbeat_pause
        clear_stale_heartbeat_pause()
        from apps.devices.health import start_monitor
        start_monitor()
        start_listener()
        from apps.vision.foam_live import start_automatic
        start_automatic()
        if not args.no_browser:
            import threading
            import webbrowser
            start_path = '/mes/records/?ui=external-mes-only-v2' if settings.MES_ONLY_UI else '/'
            threading.Timer(2, lambda: webbrowser.open(f'http://127.0.0.1:{server.effective_port}{start_path}')).start()
        print(f'Serving on http://{server.effective_host}:{server.effective_port}', flush=True)
        server.run()
    finally:
        from apps.vision.archive_queue import stop_worker as stop_archive_worker
        stop_archive_worker()
        from apps.vision.history_cycle import stop_history_timer
        stop_history_timer()
        from apps.devices.health import stop_monitor
        stop_monitor()
        stop_listener()
        from apps.vision.foam_live import runtime as foam_runtime
        foam_runtime.stop()
        if gateway_server is not None:
            gateway_server.close()
        server.close()
    return 0


if __name__ == '__main__':
    argv = sys.argv[1:]
    if argv[:1] == ['--hik-capture']:
        # Hardware subprocesses must never recursively start the web launcher.
        raise SystemExit(main(argv))
    from runtime_guard import run_logged, supervise, watch_guardian
    if argv[:1] == ['--rvc-service']:
        raise SystemExit(run_logged(main, argv))
    if argv[:1] == ['--web-server']:
        watch_guardian()
        raise SystemExit(run_logged(main, argv[1:]))
    if getattr(sys, 'frozen', False) and not any(a in argv for a in ('--help', '-h')):
        raise SystemExit(supervise(argv))
    raise SystemExit(run_logged(main, argv))
