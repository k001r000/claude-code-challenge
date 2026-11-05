import csv
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.request import Request, urlopen
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app

class WorkflowTest(unittest.TestCase):
    def test_import_update_restart_export(self):
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, INQUIRY_DATA_DIR=directory)
            process = None
            def start():
                proc = subprocess.Popen([sys.executable, str(app.ROOT/'app.py'), '--port', '18081'], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for _ in range(100):
                    try:
                        urlopen('http://127.0.0.1:18081/api/inquiries', timeout=.2).close()
                        return proc
                    except OSError:
                        time.sleep(.05)
                proc.terminate();proc.wait();self.fail('server did not start')
            def request(path, value=None):
                req=Request('http://127.0.0.1:18081'+path, data=json.dumps(value).encode() if value is not None else None, headers={'Content-Type':'application/json'})
                with urlopen(req) as response:return response.read()
            try:
                process=start()
                row={k:'' for k in app.FIELDS};row.update({'問い合わせID':'TEST-001','件名':'検索テスト <script>','初回問い合わせ本文':'複数行\n本文,タブ\tあり','ステータス':'未対応'})
                out=io.StringIO();writer=csv.DictWriter(out,fieldnames=app.FIELDS,delimiter='\t');writer.writeheader();writer.writerow(row)
                self.assertEqual(json.loads(request('/api/import',{'text':out.getvalue()})),{'added':1,'skipped':0})
                self.assertEqual(json.loads(request('/api/import',{'text':out.getvalue()})),{'added':0,'skipped':1})
                self.assertEqual(json.loads(request('/api/inquiries'))[0]['初回問い合わせ本文'], row['初回問い合わせ本文'])
                updated=json.loads(request('/api/update',{'id':'TEST-001','changes':{'ステータス':'完了','担当者':'担当A','対応メモ':'=1+1'}}))
                self.assertEqual(updated['ステータス'],'完了')
                with self.assertRaises(HTTPError) as caught:request('/api/update',{'id':'TEST-001','changes':{'件名':'forbidden'}})
                self.assertEqual(caught.exception.code,400)
                with self.assertRaises(HTTPError):request('/api/import',{'text':'invalid'})
                self.assertEqual(len(json.loads(request('/api/inquiries'))),1)
                process.terminate();process.wait();process=start()
                self.assertEqual(json.loads(request('/api/inquiries'))[0]['担当者'],'担当A')
                export=list(csv.DictReader(io.StringIO(request('/api/export').decode('utf-8-sig'))))
                self.assertEqual(export[0]['対応メモ'],"'=1+1")
                self.assertIn('問い合わせ管理',request('/').decode())
            finally:
                if process is not None:process.terminate();process.wait()

if __name__=='__main__':unittest.main()
