import copy
import json
import sqlite3
import unittest
from unittest.mock import Mock

import app
from sheets_sync import synchronize, SyncError, GoogleSheet, parse_grid

class FakeSheet:
    def __init__(self, rows, headers=None):
        self.grid=[headers or app.FIELDS]+rows
        self.writes=[]
    def read(self):return copy.deepcopy(self.grid)
    def write(self,cells):
        self.writes.extend(cells)
        for row,col,value in cells:
            while len(self.grid[row])<=col:self.grid[row].append('')
            self.grid[row][col]=value

class SyncTest(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.db.execute('CREATE TABLE inquiries (id TEXT PRIMARY KEY,payload TEXT NOT NULL)')
        self.row={k:'' for k in app.FIELDS}
        self.row.update({'問い合わせID':'A-001','ステータス':'未対応','担当者':'未割当','最終更新日時':'2026/09/01 12:00:00'})
        self.remote=FakeSheet([[self.row[k] for k in app.FIELDS]])
    def tearDown(self):self.db.close()
    def sync(self):
        with self.db:return synchronize(self.db,self.remote,app.FIELDS,app.EDITABLE)
    def local(self):return json.loads(self.db.execute('SELECT payload FROM inquiries').fetchone()[0])
    def edit(self,**changes):
        row=self.local();row.update(changes)
        self.db.execute('UPDATE inquiries SET payload=?',(json.dumps(row),));self.db.commit()
    def remote_edit(self,key,value):self.remote.grid[1][app.FIELDS.index(key)]=value
    def test_first_pull_and_repeated_sync(self):
        self.assertEqual(self.sync()['imported'],1)
        self.assertEqual(self.sync()['updated'],0)
        self.assertFalse(self.remote.writes)
    def test_push_only_changed_cells_and_timestamp(self):
        self.sync();self.edit(ステータス='完了');result=self.sync()
        self.assertEqual(result['pushed'],1)
        self.assertEqual({c for _,c,_ in self.remote.writes},{app.FIELDS.index('ステータス'),app.FIELDS.index('最終更新日時')})
        self.assertEqual(self.local()['ステータス'],'完了')
    def test_remote_pull_merges_disjoint_local_change(self):
        self.sync();self.edit(担当者='担当A');self.remote_edit('ステータス','対応中');self.sync()
        self.assertEqual(self.local()['ステータス'],'対応中')
        self.assertEqual(self.remote.grid[1][app.FIELDS.index('担当者')],'担当A')
    def test_conflict_keeps_local_sheet_and_baseline(self):
        self.sync();self.edit(担当者='担当A');self.remote_edit('担当者','担当B')
        baseline=self.db.execute('SELECT payload FROM sheet_baselines').fetchone()[0]
        result=self.sync();self.assertEqual(result['conflicts'][0]['fields'],['担当者'])
        self.assertEqual(self.local()['担当者'],'担当A');self.assertFalse(self.remote.writes)
        self.assertEqual(self.db.execute('SELECT payload FROM sheet_baselines').fetchone()[0],baseline)
        self.edit(担当者='担当B');self.assertFalse(self.sync()['conflicts'])
    def test_initial_difference_is_conflict(self):
        self.db.execute('INSERT INTO inquiries VALUES (?,?)',('A-001',json.dumps(dict(self.row,担当者='変更済み'))));self.db.commit()
        self.assertEqual(len(self.sync()['conflicts']),1);self.assertFalse(self.remote.writes)
    def test_missing_remote_row_is_retained_and_not_recreated(self):
        self.sync();self.remote.grid=self.remote.grid[:1]
        self.assertEqual(self.sync()['local_only'],['A-001'])
        self.assertEqual(self.local()['問い合わせID'],'A-001');self.assertFalse(self.remote.writes)
    def test_sheet_changes_before_write_abort(self):
        self.sync();self.edit(担当者='担当A')
        original=self.remote.read;calls=0
        def changing():
            nonlocal calls
            calls+=1
            result=original()
            if calls==2:result[1][0]='moved'
            return result
        self.remote.read=changing
        with self.assertRaises(SyncError):self.sync()
        self.assertFalse(self.remote.writes)
    def test_failed_write_does_not_advance_baseline(self):
        self.sync();self.edit(担当者='担当A')
        baseline=self.db.execute('SELECT payload FROM sheet_baselines').fetchone()[0]
        self.remote.write=Mock(side_effect=SyncError('network failure'))
        with self.assertRaises(SyncError):self.sync()
        self.assertEqual(self.db.execute('SELECT payload FROM sheet_baselines').fetchone()[0],baseline)
    def test_reordered_columns_and_extra_columns_are_preserved(self):
        headers=['追加列']+list(reversed(app.FIELDS));self.remote=FakeSheet([['式や値']+[self.row[k] for k in reversed(app.FIELDS)]],headers)
        self.sync();self.edit(担当者='担当A');self.sync()
        self.assertEqual(self.remote.grid[1][0],'式や値')
        self.assertEqual(self.remote.grid[1][headers.index('担当者')],'担当A')
    def test_duplicate_ids_and_missing_headers_rejected(self):
        self.remote.grid.append(self.remote.grid[1][:])
        with self.assertRaises(SyncError):self.sync()
        self.remote.grid=[['問い合わせID']]
        with self.assertRaises(SyncError):self.sync()
    def test_missing_memo_column_stays_local(self):
        self.sync();self.edit(対応メモ='メモ');self.sync()
        self.assertEqual(self.local()['対応メモ'],'メモ');self.assertFalse(self.remote.writes)
    def test_google_writes_literal_strings_not_formulas(self):
        client=GoogleSheet.__new__(GoogleSheet);client.request=Mock()
        client.write([(1,8,'=1+1')])
        body=client.request.call_args.kwargs['json']
        self.assertEqual(body['requests'][0]['updateCells']['rows'][0]['values'][0]['userEnteredValue'],{'stringValue':'=1+1'})

if __name__=='__main__':unittest.main()
