import os
import secrets

os.environ.setdefault('BENFUWAN_PRODUCTION', '1')

# These run before app.py is imported by Gunicorn.
# A random fallback secret is safer than a known hard-coded development secret;
# set FLASK_SECRET_KEY in Railway for stable sessions across redeploys.
if not (os.environ.get('FLASK_SECRET_KEY') or '').strip():
    os.environ['FLASK_SECRET_KEY'] = secrets.token_urlsafe(48)
    os.environ['BENFUWAN_GENERATED_SECRET'] = '1'
else:
    os.environ['BENFUWAN_GENERATED_SECRET'] = '0'
if not (os.environ.get('SESSION_COOKIE_SECURE') or '').strip():
    os.environ['SESSION_COOKIE_SECURE'] = 'true'

# One process with multiple threads keeps memory modest while preventing a long
# AI request or several preview images from freezing the whole admin panel.
worker_class = 'gthread'
workers = 1
threads = 4
bind = '0.0.0.0:' + os.environ.get('PORT', '8080')
timeout = 330
graceful_timeout = 30
keepalive = 5

# Artwork URLs contain a short-lived job token. If access logging is enabled by
# the hosting command, never include the request target/path in Gunicorn logs.
access_log_format = '%(h)s %(t)s "%(m)s" %(s)s %(b)s "%(a)s"'


def post_worker_init(worker):
    try:
        import app as app_module
        from passkey_auth import install as install_passkey_auth
        from security_perf import install as install_security
        from admin_perf_patch import install as install_admin_perf
        from order_color_patch import install as install_order_colors
        from asset_category_patch import install as install_asset_categories
        from template_editor_patch import install as install_template_editor
        from order_management_patch import install as install_order_management
        from quality_perf_patch import install as install_quality_perf
        from ai_runtime_patch import install as install_ai_runtime
        from commerce_patch import install as install_commerce
        from print_center import install as install_print_center, start_auto_dispatcher
        install_passkey_auth(app_module)
        install_security(app_module)
        if not app_module.POSTGRES_MODE:
            from supabase_resilience import install as install_supabase_resilience
            install_supabase_resilience(app_module)
        install_quality_perf(app_module)
        install_ai_runtime(app_module)
        install_admin_perf(app_module)
        install_order_colors(app_module)
        install_asset_categories(app_module)
        install_template_editor(app_module)
        install_order_management(app_module)
        # Commerce installs after order-color/order-management so it can wrap the
        # final create_order + order_action endpoints and keep finance/stock aligned.
        install_commerce(app_module)
        # Print Center depends on the final commerce order/finance transaction layer.
        install_print_center(app_module)
        # This recovers only durable Phase 3.3 markers and calls receiveTask;
        # startPrint/pushPrint remain outside the website workflow.
        from cutover_guard import install as install_cutover_guard
        if not install_cutover_guard(app_module):
            start_auto_dispatcher(app_module)
        worker.log.info('Benfuwan security/performance/quality/AI/commerce/print middleware installed')
    except Exception:
        worker.log.exception('Failed to install Benfuwan security/performance middleware')
        raise
