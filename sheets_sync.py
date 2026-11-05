"""Manual, field-level Google Sheets synchronization; never deletes rows."""
import copy
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

SPREADSHEET_ID = '1lb9JuJpCAOm65zzNn-7UlczLLzaADVg6vDo9IWU1AWw'
SHEET_ID = 0
SCOPE = 'https://www.googleapis.com/auth/spreadsheets'

class SyncError(Exception):
    pass

class GoogleSheet:
    def __init__(self):
        try:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession
            path = os.environ.get('INQUIRY_GOOGLE_CREDENTIALS')
            if path:
                credentials, _ = google.auth.load_credentials_from_file(path, scopes=[SCOPE])
            else:
                credentials, _ = google.auth.default(scopes=[SCOPE])
            self.session = AuthorizedSession(credentials)
        except Exception:
            raise SyncError('Google認証を準備できません。連携手順に沿って認証情報を設定してください。') from None

    def request(self, method, suffix, **kwargs):
        try:
            response = self.session.request(method, f'https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}{suffix}', timeout=30, **kwargs)
        except Exception:
            raise SyncError('Google APIに接続できません。許可ドメインとGoogle認証を確認してください。') from None
        if response.status_code in (401, 403):
            raise SyncError('Google APIの認証・権限エラーです。Sheets APIの有効化と、認証アカウントへのシート編集権限を確認してください。')
        if not response.ok:
            raise SyncError(f'Google APIエラー（HTTP {response.status_code}）。同期を完了していません。')
        return response.json()

    def read(self):
        # Grid data supplies physical row indexes, independent of sheet title/order.
        result = self.request('GET', '', params={'includeGridData': 'true', 'fields': 'sheets(properties(sheetId),data(startRow,startColumn,rowData(values(formattedValue,userEnteredValue))))'})
        for sheet in result.get('sheets', []):
            if sheet['properties']['sheetId'] == SHEET_ID:
                grid = []
                self.formula_cells = set()
                for block in sheet.get('data', []):
                    start = block.get('startRow', 0)
                    column = block.get('startColumn', 0)
                    for offset, row in enumerate(block.get('rowData', [])):
                        while len(grid) <= start + offset:
                            grid.append([])
                        for ci, cell in enumerate(row.get('values', [])):
                            if 'formulaValue' in cell.get('userEnteredValue', {}):
                                self.formula_cells.add((start + offset, column + ci))
                        grid[start + offset] = [''] * column + [c.get('formattedValue', '') for c in row.get('values', [])]
                return grid
        raise SyncError('対象タブ（gid=0）が見つかりません。')

    def write(self, cells):
        if any((row, col) in getattr(self, 'formula_cells', set()) for row, col, _ in cells):
            raise SyncError('更新対象のセルに数式があります。数式を保持するため同期を中止しました。')
        requests = [{'updateCells': {
            'range': {'sheetId': SHEET_ID, 'startRowIndex': row, 'endRowIndex': row + 1, 'startColumnIndex': col, 'endColumnIndex': col + 1},
            'rows': [{'values': [{'userEnteredValue': {'stringValue': value}}]}],
            'fields': 'userEnteredValue'
        }} for row, col, value in cells]
        if requests:
            self.request('POST', ':batchUpdate', json={'requests': requests})


def parse_grid(grid, fields):
    if not grid or len(set(grid[0])) != len(grid[0]) or not set(fields).issubset(grid[0]):
        raise SyncError('シートの1行目に、重複のない元データ14項目のヘッダーが必要です。')
    headers = grid[0]
    rows = {}
    for index, values in enumerate(grid[1:], start=1):
        if not any(values):
            continue
        row = {k: str(values[i]) if i < len(values) else '' for i, k in enumerate(headers) if k}
        ident = row['問い合わせID'].strip()
        if not ident or ident in rows:
            raise SyncError('シートに空の問い合わせID、または重複IDがあります。シートを修正してください。')
        rows[ident] = (index, row)
    return headers, rows


def synchronize(db, remote, fields, editable):
    grid = remote.read()
    headers, sheet_rows = parse_grid(grid, fields)
    db.execute('CREATE TABLE IF NOT EXISTS sheet_baselines (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')
    local = {ident: json.loads(payload) for ident, payload in db.execute('SELECT id,payload FROM inquiries')}
    baselines = {ident: json.loads(payload) for ident, payload in db.execute('SELECT id,payload FROM sheet_baselines')}
    updates, bases, cells, conflicts = {}, {}, [], []
    summary = {'imported': 0, 'updated': 0, 'pushed': 0, 'conflicts': conflicts, 'local_only': sorted(set(local) - set(sheet_rows))}
    for ident, (index, source) in sheet_rows.items():
        base = baselines.get(ident)
        current = local.get(ident)
        if current is None:
            updates[ident] = {k: source.get(k, '') for k in fields + ['対応メモ']}
            bases[ident] = source
            summary['imported'] += 1
            continue
        merged = copy.deepcopy(current)
        target = copy.deepcopy(source)
        changed = []
        problems = []
        for key in headers:
            if key not in fields + ['対応メモ'] or key == '最終更新日時':
                continue
            lv, rv = current.get(key, ''), source.get(key, '')
            if key not in editable:
                merged[key] = rv
            elif lv == rv:
                pass
            elif base is None or key not in base:
                problems.append(key)
            elif lv == base[key]:
                merged[key] = rv
            elif rv == base[key]:
                target[key] = lv
                changed.append(key)
            else:
                problems.append(key)
        if problems:
            conflicts.append({'id': ident, 'fields': problems, 'local': {k: current.get(k, '') for k in problems}, 'sheet': {k: source.get(k, '') for k in problems}})
            continue  # Keep the entire row and baseline intact until resolved.
        merged['最終更新日時'] = source['最終更新日時']
        if changed:
            timestamp = datetime.now(ZoneInfo('Asia/Tokyo')).strftime('%Y/%m/%d %H:%M:%S')
            merged['最終更新日時'] = target['最終更新日時'] = timestamp
            for key in changed + ['最終更新日時']:
                cells.append((index, headers.index(key), target[key]))
            summary['pushed'] += 1
        if merged != current:
            summary['updated'] += 1
        updates[ident] = merged
        bases[ident] = target
    # Recheck physical row positions and values before sending cell updates.
    if cells:
        if remote.read() != grid:
            raise SyncError('同期中にシートが変更されました。上書きせず中止しました。再同期してください。')
        remote.write(cells)
    for ident, row in updates.items():
        db.execute('INSERT OR REPLACE INTO inquiries VALUES (?,?)', (ident, json.dumps(row, ensure_ascii=False)))
    for ident, row in bases.items():
        db.execute('INSERT OR REPLACE INTO sheet_baselines VALUES (?,?)', (ident, json.dumps(row, ensure_ascii=False)))
    db.execute('CREATE TABLE IF NOT EXISTS sync_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    db.execute('INSERT OR REPLACE INTO sync_metadata VALUES (?,?)', ('last_sync', datetime.now(ZoneInfo('Asia/Tokyo')).isoformat(timespec='seconds')))
    return summary
