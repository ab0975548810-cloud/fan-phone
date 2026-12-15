"""Inject small admin helpers into authenticated /admin HTML."""
from flask import request

_INSTALLED = False


def install(app_module):
    global _INSTALLED
    if _INSTALLED:
        return
    _INSTALLED = True
    app = app_module.app

    @app.after_request
    def _inject_admin_helpers(resp):
        if request.path == '/admin' and resp.status_code == 200 and resp.mimetype == 'text/html':
            try:
                if getattr(resp, 'direct_passthrough', False):
                    resp.direct_passthrough = False

                html = resp.get_data(as_text=True)
                # Keep the everyday admin light. The heavy Fabric/template stack is
                # loaded only when the template section/editor is opened.
                scripts = [
                    '/static/product-catalog-v1.js?v=20261025filmflow1',
                    '/static/admin-perf.js?v=20261003pager2',
                    '/static/admin-model-colors.js?v=20260926audit1',
                    '/static/admin-model-profiles.js?v=20261205physical-film',
                    '/static/admin-asset-categories.js?v=20261012lazyfix1',
                    '/static/admin-template-loader.js?v=20261026master1',
                    '/static/admin-orders-v3.js?v=20261215remakepreview',
                    '/static/admin-steward-v1.js?v=20261001a',
                    '/static/admin-shell-v1.js?v=20261001a',
                    '/static/admin-product-workspace-v1.js?v=20261119catalog',
                    '/static/admin-library-workspace-v1.js?v=20261012lazyfix1',
                    '/static/editable-sticker-core-v1.js?v=20261025lifecycle1',
                    '/static/admin-editable-stickers-v1.js?v=20261006a',
                    '/static/multilayer-template-core-v1.js?v=20261026master1',
                    '/static/admin-multilayer-template-v1.js?v=20261026master1',
                    '/static/admin-template-adaptation-v1.js?v=20261026master1',
                ]
                for src in scripts:
                    if src not in html and '</body>' in html:
                        html = html.replace('</body>', f'<script src="{src}"></script></body>')
                html = html.replace('</head>', '<link rel="stylesheet" href="/static/admin-template-adaptation-v1.css?v=20261026master1"></head>')
                steward_css = '/static/admin-steward-v1.css?v=20261001a'
                multilayer_css = '/static/multilayer-template-v1.css?v=20261006a'
                if multilayer_css not in html and '</head>' in html:
                    html = html.replace('</head>', f'<link rel="stylesheet" href="{multilayer_css}"></head>')
                if steward_css not in html and '</head>' in html:
                    html = html.replace('</head>', f'<link rel="stylesheet" href="{steward_css}"></head>')
                shell_css = '/static/admin-shell-v1.css?v=20261001a'
                if shell_css not in html and '</head>' in html:
                    html = html.replace('</head>', f'<link rel="stylesheet" href="{shell_css}"></head>')
                product_css = '/static/admin-product-workspace-v1.css?v=20261001b'
                if product_css not in html and '</head>' in html:
                    html = html.replace('</head>', f'<link rel="stylesheet" href="{product_css}"></head>')
                library_css = '/static/admin-library-workspace-v1.css?v=20261012lazyfix1'
                if library_css not in html and '</head>' in html:
                    html = html.replace('</head>', f'<link rel="stylesheet" href="{library_css}"></head>')
                resp.set_data(html)
                resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
                resp.headers.pop('Content-Length', None)
            except Exception as exc:
                print('[PERF] admin helper injection warning:', repr(exc), flush=True)
        return resp

    print('[PERF] lightweight admin + lazy template editor + order center v3 enabled', flush=True)
