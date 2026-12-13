# SPDX-License-Identifier: Apache-2.0
import ast,copy,gzip,hashlib,json,os,re,sys,tempfile,types,unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit,parse_qs
from unittest.mock import patch
root=Path(__file__).resolve().parent
source=root.parent;sys.path.insert(0,str(source))
import rayneo_lifelog as life

def row(n=0,**kw):
 d={'taskId':'task','roundId':str(n),'taskRoundKey':'task/'+str(n),'role':'host','text':'合成测试文本'+str(n),'finished':False,'firstSeenAtMs':1797004800000+n,'updatedAtMs':1797004800000+n};d.update(kw);return d

class Tests(unittest.TestCase):
 def p(self,rows,**kw):return life.page(rows,account='123',source_modified_ms=1,now_ms=2,**kw)
 def test_pagination_snapshot(self):
  rows=[row(i) for i in range(7)];out=self.p(rows,limit=3);ids=[]
  while True:
   ids.extend(x['segment_id'] for x in out['segments'])
   if not out['has_more']:break
   out=self.p(rows,limit=3,offset=out['next_offset'],snapshot_id=out['snapshot_id'])
  self.assertEqual(len(ids),7);self.assertEqual(len(set(ids)),7)
  self.assertFalse(out['coverage']['complete_day']);self.assertFalse(out['coverage']['retention_verified'])
 def test_no_offset_without_snapshot(self):
  with self.assertRaises(life.LifelogUnavailable) as e:self.p([row()],offset=1)
  self.assertEqual(e.exception.status,400)
 def test_revision_changes_snapshot(self):
  r=row();a=self.p([r]);r['text']='合成修订'
  with self.assertRaises(life.LifelogUnavailable) as e:self.p([r],snapshot_id=a['snapshot_id'])
  self.assertEqual(e.exception.status,409)
  b=self.p([r]);self.assertEqual(a['segments'][0]['segment_id'],b['segments'][0]['segment_id']);self.assertNotEqual(a['segments'][0]['revision'],b['segments'][0]['revision'])
 def test_account_and_clear_change_snapshot(self):
  a=self.p([row()]);self.assertNotEqual(a['snapshot_id'],life.page([row()],account='124',source_modified_ms=1)['snapshot_id'])
  self.assertEqual(a['source_identity'],self.p([])['source_identity'])
  self.assertNotEqual(a['source_identity'],life.page([],account='124',source_modified_ms=1)['source_identity'])
  with self.assertRaises(life.LifelogUnavailable):self.p([],snapshot_id=a['snapshot_id'])
 def test_incremental_includes_equal_timestamp(self):
  rows=[row(i,updatedAtMs=1797004800010) for i in range(2)]
  self.assertEqual(self.p(rows,after_updated_ms=1797004800010)['total'],2)
  self.assertEqual(self.p(rows,after_updated_ms=1797004800011)['total'],0)
 def test_date_is_received_shanghai_date(self):
  rows=[row(0,firstSeenAtMs=1797004799999,updatedAtMs=1797004800000),row(1)]
  self.assertEqual(self.p(rows,date='2026-12-12')['total'],1)
  self.assertEqual(self.p(rows,date='2026-12-11')['total'],1)
 def test_empty_never_claims_idle(self):
  d=self.p([]);self.assertEqual(d['state'],'empty');self.assertIn('not_no_recording',d['coverage']['empty_means']);self.assertNotIn('recording',d)
 def test_invalid_arguments(self):
  for kw in ({'date':'2026-02-31'},{'date':'../../a'},{'limit':101},{'limit':True},{'offset':-1},{'after_updated_ms':-1},{'snapshot_id':'x'}):
   with self.subTest(kw=kw),self.assertRaises(life.LifelogUnavailable):self.p([],**kw)
 def test_decoder_rejects_truncated_or_wrong_static(self):
  for data in (b'',b'\x00'*43,b'\x28\x00\x00'+b'\x00'*40):
   with self.assertRaises(life.LifelogUnavailable):life.decode_value(data)
 def test_http_handler_contract(self):
  tree=ast.parse((source/'records.py').read_text());node=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='Handler')
  scope=dict(BaseHTTPRequestHandler=BaseHTTPRequestHandler,urlsplit=urlsplit,parse_qs=parse_qs,re=re,json=json,gzip=gzip,OfficialAppError=type('OfficialAppError',(Exception,),{}))
  exec(compile(ast.Module(body=[node],type_ignores=[]),'records.Handler','exec'),scope)
  handler=object.__new__(scope['Handler']);handler.authorized=lambda:True
  calls=[];responses=[];handler.respond=lambda code,data:responses.append((code,data))
  import offline_lifelog
  from offline_lifelog_store import _query
  def fake(**kw):calls.append(kw);_query(**kw);return self.p([],**kw)
  with patch.object(offline_lifelog,'read_preserved_lifelog',fake):
   handler.path='/v1/lifelog?date=2026-12-12&limit=100&after_updated_ms=0';handler.do_GET()
   self.assertEqual(responses[-1][0],200);self.assertEqual(calls[-1]['limit'],100)
   for query in ('limit=101','limit=one','limit=1&limit=2','endpoint=http://x','date='):
    handler.path='/v1/lifelog?'+query;handler.do_GET();self.assertEqual(responses[-1][0],400)
  self.assertNotIn('accountId',json.dumps(responses));self.assertNotIn('taskRoundKey',json.dumps(responses))
  handler.authorized=lambda:False;before=len(responses);handler.do_GET();self.assertEqual(len(responses),before)

if __name__=='__main__':unittest.main(verbosity=2)
