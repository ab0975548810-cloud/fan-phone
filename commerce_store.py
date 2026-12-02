"""Atomic commerce commits. Supabase RPC in production; SQLite for local use.

The revision belongs to the database, never a process lock or a cached read.
An order write and its entire finance/inventory change commit together.
"""
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone


class CommerceError(ValueError):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code, self.status = code, status


class Store:
    def __init__(self, app):
        self.app = app
        self.path = os.environ.get('COMMERCE_DB_PATH', 'commerce.sqlite3')

    @contextmanager
    def connection(self):
        # Local files require an explicitly acknowledged durable volume in prod.
        if os.environ.get('BENFUWAN_PRODUCTION') == '1' and not os.environ.get('COMMERCE_DURABLE_LOCAL') == '1':
            raise RuntimeError('Production commerce requires Supabase or an acknowledged durable local volume')
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, value TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, value TEXT NOT NULL)')
            db.execute('''CREATE TABLE IF NOT EXISTS print_handoffs (
                id TEXT PRIMARY KEY, order_id TEXT NOT NULL UNIQUE,
                request_key TEXT NOT NULL UNIQUE, marker_version TEXT NOT NULL,
                state TEXT NOT NULL, attempt_count INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT, lease_token TEXT, lease_expires_at TEXT,
                prepared_job_id TEXT, last_error_code TEXT, last_error_at TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )''')
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM state WHERE id=1').fetchone():
                raw = {}
                if os.path.exists('commerce_data.json'):
                    with open('commerce_data.json', encoding='utf-8') as f:
                        raw = json.load(f)
                # One-time import; original files remain as a backup, never read again.
                for name in os.listdir(self.app.SAVE_DIR):
                    if name.endswith('_info.json'):
                        with open(os.path.join(self.app.SAVE_DIR, name), encoding='utf-8') as f:
                            row = json.load(f)
                        row.update(id=row['order_id'], model_name=row.get('model'), style_name=row.get('style'),
                                   unit_price=row.get('price'), created_at_unix=row.get('time'))
                        for field, url in [('print_path', 'print_url'), ('mockup_path', 'mockup_url')]:
                            row[field] = str(row.get(url) or '').removeprefix('/orders/')
                        db.execute('INSERT INTO orders VALUES (?,?)', (row['id'], json.dumps(row)))
                db.execute('INSERT INTO state VALUES (1,?)', (json.dumps(raw),))
            db.commit()
            yield db
        finally:
            db.close()

    def read(self):
        if self.app.USE_SUPABASE:
            rows = self.app.SUPABASE.table('app_store').select('value').eq('key', 'commerce_data').limit(1).execute().data
            return rows[0]['value'] if rows else {}
        with self.connection() as db:
            return json.loads(db.execute('SELECT value FROM state WHERE id=1').fetchone()[0])

    def order(self, order_id):
        if self.app.USE_SUPABASE:
            rows = self.app.SUPABASE.table('orders').select('*').eq('id', order_id).limit(1).execute().data
            return rows[0] if rows else None
        with self.connection() as db:
            row = db.execute('SELECT value FROM orders WHERE id=?', (order_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def local_orders(self):
        with self.connection() as db:
            return [json.loads(row[0]) for row in db.execute('SELECT value FROM orders')]

    def has_remakes(self, order_id):
        if self.app.USE_SUPABASE:
            return bool(self.app.SUPABASE.table('orders').select('id').eq('remake_source_id',order_id).limit(1).execute().data)
        return any(row.get('remake_source_id') == order_id for row in self.local_orders())

    def orders_between(self, start, end):
        if not self.app.USE_SUPABASE:
            return [r for r in self.local_orders() if not r.get('remake_source_id') and start <= int(r.get('created_at_unix') or 0) < end]
        rows, offset = [], 0
        while True:
            batch = (self.app.SUPABASE.table('orders')
                     .select('id,style_id,style_name,total,quantity,status,created_at_unix')
                     .is_('remake_source_id', 'null')
                     .gte('created_at_unix', start).lt('created_at_unix', end)
                     .order('id').range(offset, offset + 499).execute().data or [])
            rows.extend(batch)
            if len(batch) < 500:
                return rows
            offset += 500

    def commit(self, revision, data, order=None, action=''):
        data['revision'] = revision + 1
        if self.app.USE_SUPABASE:
            return self.app.SUPABASE.rpc('commerce_commit', {
                'p_revision': revision, 'p_data': data, 'p_order': order, 'p_action': action,
            }).execute().data is True
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            current = json.loads(db.execute('SELECT value FROM state WHERE id=1').fetchone()[0])
            if int(current.get('revision', 0)) != revision:
                return False
            if action == 'create':
                stored_order = {key: value for key, value in order.items()
                                if key != '_print_handoff'}
                db.execute('INSERT INTO orders VALUES (?,?)',
                           (stored_order['id'], json.dumps(stored_order)))
                handoff = order.get('_print_handoff') or {}
                request_key = str(handoff.get('request_key') or '')
                request_row = (data.get('requests') or {}).get(request_key) or {}
                marker = request_row.get('auto_print_handoff_v1') or {}
                response = request_row.get('response') or {}
                if handoff:
                    if not (
                        handoff.get('version') == 'auto-print-handoff-v1'
                        and marker.get('version') == 'auto-print-handoff-v1'
                        and request_row.get('auto_print_v1') is True
                        and str(handoff.get('order_id') or '') == stored_order['id']
                        and str(marker.get('order_id') or '') == stored_order['id']
                        and str(response.get('order_id') or '') == stored_order['id']
                    ):
                        raise CommerceError('INVALID_PRINT_HANDOFF',
                                            '自動列印交接標記不一致', 500)
                    now = datetime.now(timezone.utc).isoformat()
                    db.execute('''INSERT INTO print_handoffs
                        (id,order_id,request_key,marker_version,state,next_attempt_at,
                         created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)''',
                        (str(uuid.uuid4()), stored_order['id'], request_key,
                         'auto-print-handoff-v1', 'PENDING', now, now, now))
            elif action in ('status', 'delete'):
                old = db.execute('SELECT value FROM orders WHERE id=?', (order['id'],)).fetchone()
                if not old:
                    raise CommerceError('ORDER_NOT_FOUND', '找不到這筆訂單', 404)
                if action == 'delete':
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='print_jobs'").fetchone():
                        active = db.execute("""SELECT 1 FROM print_jobs WHERE order_id=? AND state IN
                            ('PREPARED','SENDING','QUEUED','STARTING','PRINTING','CANCELING','UNKNOWN') LIMIT 1""",
                            (order['id'],)).fetchone()
                        if active:
                            raise CommerceError('ACTIVE_PRINT_JOB', '此訂單仍有進行中的列印任務，完成或取消後才能永久刪除')
                    db.execute('DELETE FROM orders WHERE id=?', (order['id'],))
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='print_handoffs'").fetchone():
                        db.execute('DELETE FROM print_handoffs WHERE order_id=?', (order['id'],))
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='print_order_bindings'").fetchone():
                        db.execute('DELETE FROM print_order_bindings WHERE order_id=?', (order['id'],))
                else:
                    row = json.loads(old[0])
                    row['status'] = order['status']
                    db.execute('UPDATE orders SET value=? WHERE id=?', (json.dumps(row), order['id']))
            db.execute('UPDATE state SET value=? WHERE id=1', (json.dumps(data),))
            db.commit()
            return True
