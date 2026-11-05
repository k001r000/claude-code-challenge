import csv
import io
import json
import os
import sqlite3
import threading
from sheets_sync import GoogleSheet, SyncError, SPREADSHEET_ID, synchronize
from datetime import datetime
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get('INQUIRY_DATA_DIR', ROOT / '.data'))
DATA.mkdir(parents=True, exist_ok=True)
FIELDS = ['問い合わせID', 'GmailスレッドID', '初回GmailメッセージID', '受付日時', '件名', '送信元メールアドレス', '初回問い合わせ本文', 'カテゴリ', '優先度', '対象', 'ステータス', '担当者', 'スコープ区分', '最終更新日時']
SYNC_LOCK = threading.Lock()
EDITABLE = {'カテゴリ', '優先度', '対象', 'ステータス', '担当者', 'スコープ区分', '対応メモ'}

def connect():
    db = sqlite3.connect(DATA / 'inquiries.db')
    db.execute('CREATE TABLE IF NOT EXISTS inquiries (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')
    return db

def records():
    with connect() as db:
        return [json.loads(r[0]) for r in db.execute('SELECT payload FROM inquiries ORDER BY id')]

def import_text(value):
    reader = csv.DictReader(io.StringIO(value.lstrip('\ufeff')), delimiter='\t' if '\t' in value.splitlines()[0] else ',')
    if not reader.fieldnames or not set(FIELDS).issubset(reader.fieldnames):
        raise ValueError('元データと同じ14項目のヘッダーが必要です。')
    incoming = list(reader)
    if not incoming or any(not r.get('問い合わせID', '').strip() or None in r or any(r.get(k) is None for k in FIELDS) for r in incoming):
        raise ValueError('空のID、列数の不一致、または空のファイルがあります。')
    if len({r['問い合わせID'] for r in incoming}) != len(incoming):
        raise ValueError('ファイル内に同じ問い合わせIDが複数あります。')
    count = 0
    with connect() as db:
        for row in incoming:
            memo = row.get('対応メモ', '')
            row = {k: row[k] for k in FIELDS}
            row['対応メモ'] = memo
            cur = db.execute('INSERT OR IGNORE INTO inquiries VALUES (?, ?)', (row['問い合わせID'], json.dumps(row, ensure_ascii=False)))
            count += cur.rowcount
    return {'added': count, 'skipped': len(incoming) - count}

class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body, kind='application/json; charset=utf-8'):
        raw = json.dumps(body, ensure_ascii=False).encode() if kind.startswith('application/json') else body
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == '/api/sync/status':
            with connect() as db:
                db.execute('CREATE TABLE IF NOT EXISTS sync_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
                found = db.execute('SELECT value FROM sync_metadata WHERE key=?', ('last_sync',)).fetchone()
            return self.reply(200, {'spreadsheet_id': SPREADSHEET_ID, 'sheet_id': 0, 'last_sync': found[0] if found else None})
        if self.path == '/api/inquiries':
            return self.reply(200, records())
        if self.path == '/api/export':
            out = io.StringIO(); writer = csv.DictWriter(out, fieldnames=FIELDS + ['対応メモ'])
            writer.writeheader()
            for row in records():
                # Prevent spreadsheet applications from evaluating exported text.
                writer.writerow({k: "'" + v if v.startswith(('=', '+', '-', '@', '\t', '\r')) else v for k, v in row.items()})
            return self.reply(200, ('\ufeff' + out.getvalue()).encode(), 'text/csv; charset=utf-8')
        paths = {'/': 'index.html', '/app.js': 'app.js', '/style.css': 'style.css'}
        if self.path not in paths:
            return self.reply(404, {'error': '見つかりません'})
        kind = {'/': 'text/html', '/app.js': 'text/javascript', '/style.css': 'text/css'}[self.path]
        self.reply(200, (ROOT / 'web' / paths[self.path]).read_bytes(), kind + '; charset=utf-8')

    def do_POST(self):
        with SYNC_LOCK:
            self.handle_post()

    def handle_post(self):
        try:
            # Reject cross-origin browser writes to the local management service.
            origin = self.headers.get('Origin')
            if origin and origin != 'http://' + self.headers.get('Host', ''):
                return self.reply(403, {'error': '別サイトからの更新は許可されません'})
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 5_000_000:
                raise ValueError('ファイルサイズは5MB以下にしてください。')
            payload = json.loads(self.rfile.read(length))
            if self.path == '/api/sync':
                with connect() as db:
                    result = synchronize(db, GoogleSheet(), FIELDS, EDITABLE)
                return self.reply(200, result)
            if self.path == '/api/import':
                return self.reply(200, import_text(payload['text']))
            if self.path != '/api/update':
                return self.reply(404, {'error': '見つかりません'})
            with connect() as db:
                found = db.execute('SELECT payload FROM inquiries WHERE id=?', (payload['id'],)).fetchone()
                if not found:
                    return self.reply(404, {'error': '問い合わせが見つかりません'})
                row = json.loads(found[0])
                changes = payload['changes']
                if not isinstance(changes, dict) or any(k not in EDITABLE or not isinstance(v, str) or len(v) > 10000 for k, v in changes.items()):
                    raise ValueError('更新項目が不正です。')
                row.update(changes)
                row['最終更新日時'] = datetime.now(ZoneInfo('Asia/Tokyo')).strftime('%Y/%m/%d %H:%M:%S')
                db.execute('UPDATE inquiries SET payload=? WHERE id=?', (json.dumps(row, ensure_ascii=False), payload['id']))
            self.reply(200, row)
        except SyncError as error:
            self.reply(502, {'error': str(error)})
        except (ValueError, KeyError, TypeError, IndexError) as error:
            self.reply(400, {'error': str(error)})

if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--import-file')
    parser.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    if args.import_file:
        print(import_text(Path(args.import_file).read_text(encoding='utf-8-sig')))
    else:
        connect().close()
        print(f'Inquiry Desk: http://127.0.0.1:{args.port}', flush=True)
        ThreadingHTTPServer(('127.0.0.1', args.port), Handler).serve_forever()
