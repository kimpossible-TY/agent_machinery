import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from model_selector.core import route, InvalidInput
from model_selector.cli import recommend
from model_selector.decision import request_body, evaluate
ROOT=Path(__file__).resolve().parents[1]
class Tests(unittest.TestCase):
 def setUp(self):
  self.t=json.loads((ROOT/'examples/task.json').read_text()); self.c=json.loads((ROOT/'examples/catalog.json').read_text()); self.d=json.loads((ROOT/'examples/decision.json').read_text())
 def run_route(self): return route(self.t,self.c,self.d)
 def test_balanced(self):
  res=self.run_route(); self.assertEqual(res['selection']['id'],'standard'); self.assertEqual(res['policy_version'],'3')
 def test_quality(self):
  self.t['preference']='quality'; self.assertEqual(self.run_route()['selection']['id'],'deep')
 def test_explicit(self):
  self.t['requested_profile']='fast'; self.assertEqual(route(self.t,self.c)['selection']['id'],'fast')
 def test_explicit_missing_tool(self):
  self.t.update(requested_profile='fast',required_tools=['gui']); self.assertEqual(self.run_route()['status'],'unavailable')
 def test_unknown(self):
  for p in self.c['profiles']: p['availability']='unknown'
  self.assertEqual(self.run_route()['status'],'unavailable')
 def test_quota(self):
  self.t['blocked_quota_groups']=['chatgpt-primary']; self.assertEqual(self.run_route()['status'],'unavailable')
 def test_acceptance(self):
  self.t['acceptance']=[]; self.assertEqual(self.run_route()['status'],'needs_clarification')
 def test_uncertainty(self):
  self.d['answers']['complexity']['confidence']=0.5; self.assertEqual(self.run_route()['status'],'assigned')
  self.d['answers']['complexity']['confidence']=0.39; self.assertEqual(self.run_route()['status'],'needs_review')
 def test_tail(self):
  self.d['answers']['impact'].update(score=0.75,probabilities={'0':0.75,'1':0,'2':0,'3':0.25},confidence=0.75)
  self.assertEqual(self.run_route()['selection']['id'],'deep')
 def test_gui(self):
  self.d['answers']['needs_visual']['noul']=0.95; self.assertEqual(self.run_route()['status'],'unavailable')
 def test_invalid_distribution(self):
  self.d['answers']['impact']['probabilities']['1']=float('nan')
  with self.assertRaises(InvalidInput): self.run_route()
 def test_duplicate(self):
  self.c['profiles'].append(self.c['profiles'][0])
  with self.assertRaises(InvalidInput): self.run_route()
 def test_allowlist(self):
  self.t['token']='secret'; self.t['source_code']='private code'; body=json.dumps(request_body(self.t)); self.assertNotIn('secret',body); self.assertNotIn('private code',body)
 def test_no_key(self):
  with patch('urllib.request.build_opener') as op:
   with self.assertRaises(ValueError): evaluate(self.t,None)
   op.assert_not_called()
 def test_resume(self):
  with tempfile.TemporaryDirectory() as d:
   state=Path(d)/'db'; first=recommend(self.t,self.c,self.d,state)
   with patch('model_selector.cli.evaluate') as api:
    second=recommend(self.t,self.c,None,state,True); api.assert_not_called()
   self.assertTrue(second['simulation']); self.assertTrue(second['reused']); self.assertEqual(first['selection'],second['selection']); self.assertEqual(state.stat().st_mode & 0o777,0o600)
 def test_changed_input(self):
  with tempfile.TemporaryDirectory() as d:
   state=Path(d)/'db'; recommend(self.t,self.c,self.d,state); self.t['goal']='different'
   with self.assertRaises(InvalidInput): recommend(self.t,self.c,self.d,state)
 def test_unavailable_resume(self):
  with tempfile.TemporaryDirectory() as d:
   state=Path(d)/'db'; recommend(self.t,self.c,self.d,state); self.c['profiles'][1]['availability']='unavailable'
   self.assertEqual(recommend(self.t,self.c,None,state)['status'],'needs_review')
if __name__=='__main__': unittest.main()
