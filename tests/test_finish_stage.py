"""隔离真实 Git 与 SQLite，只替代原窗口的身份观察连接。"""
import hashlib
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import pair
from scripts.pair_core import PairError, Store
from tests import test_integration


class FinishStageTests(unittest.TestCase):
    setUpBase=test_integration.IntegrationTests.setUp
    tearDown=test_integration.IntegrationTests.tearDown
    arguments=test_integration.IntegrationTests.arguments
    commit=test_integration.IntegrationTests.commit

    def setUp(self):
        self.setUpBase()
        self.store.setting('review_required',True)
        self.task=self.store.assign('module','开发','B',['code.py'],
            required_checks=[{'name':'unit','command':'python -B -m unittest'}])
        self.b=self.store.member('B')
        self.actor=('B',self.b['session_uuid'],self.b['cwd'])
        self.message=self.store.status()['messages'][0]['id']
        self.token=self.store.claim(*self.actor,message_id=self.message)['claim_token']
        self.head=self.commit('B','code.py','ok=True\n')
        self.request={'message':self.message,'token':self.token,'result':'实现并验证','task':'module',
            'requirements_version':self.task['requirements_version'],
            'artifact':{'kind':'commit','head':self.head},
            'contributors':[{'member':'B','provider':'openai','model':'fixture'}],
            'checks':[],'payload':{'objective':'开发','acceptance':['可运行'],'environment':{},
                                   'lockfiles':[],'baseline':self.task['base_commit']}}

    def finish(self,**changes):
        args=self.arguments('finish-stage','--member','B','--session',self.actor[1],
                            '--worktree',self.actor[2],'--input-stdin')
        with patch.dict(os.environ,{'CODEX_THREAD_ID':self.actor[1]}),patch('scripts.pair.AppServer'),\
                patch('scripts.pair.Path.cwd',return_value=Path(self.actor[2])),\
                patch('sys.stdin',io.StringIO(json.dumps(dict(self.request,**changes)))):
            return pair.execute(args)

    def counts(self):
        with self.store.transaction() as db:
            return tuple(db.execute(sql).fetchone()[0] for sql in (
                "SELECT count(*) FROM messages WHERE kind='result'",
                "SELECT count(*) FROM review_stages",
                "SELECT count(*) FROM events WHERE kind='message_completed'"))

    def test_commit_receipt_survives_retry_and_changed_workspace(self):
        first=self.finish()
        self.assertTrue(first['submitted'])
        self.assertEqual(self.store.task('module')['status'],'review_wait')
        self.assertNotIn(self.token,json.dumps(first))
        (Path(self.actor[2])/'code.py').write_text('later')
        again=self.finish()
        self.assertTrue(again['duplicate'])
        self.assertEqual(first['stage'],again['stage'])
        with self.assertRaises(PairError):self.finish(result='改变交付')
        with self.assertRaises(PairError):self.finish(token='bad')
        self.assertEqual(self.counts(),(1,1,1))

    def test_stage_write_failure_rolls_back_result_and_claim(self):
        original=Store.event
        def interrupt(db,event_type,**data):
            if event_type=='stage_submitted':raise RuntimeError('cut')
            original(db,event_type,**data)
        with patch.object(Store,'event',staticmethod(interrupt)):
            with self.assertRaisesRegex(RuntimeError,'cut'):self.finish()
        self.assertEqual(self.counts(),(0,0,0))
        self.assertEqual(self.store.message(self.message)['process_status'],'claimed')
        self.assertTrue(self.finish()['submitted'])

    def test_recover_legacy_complete_without_repeating_handoff(self):
        self.store.complete(*self.actor,self.message,self.token,self.request['result'],commits=[self.head])
        with self.assertRaises(PairError):self.finish(result='不匹配')
        self.assertTrue(self.finish()['submitted'])
        self.assertEqual(self.counts(),(1,1,1))

    def defer_submission(self):
        # 用两个已经送审的固定阶段占满真实队列。
        for key in ('one','two'):
            self.store.assign(key,'旧阶段','B',[key+'.py'],required_checks=[{'name':'unit','command':'unit'}])
            with self.store.transaction() as db:
                db.execute("UPDATE tasks SET status='review_wait' WHERE id=?",(key,))
            self.store.submit_stage(*self.actor,key,self.request['artifact'],self.request['contributors'],[],self.request['payload'])
        receipt=self.finish()
        self.assertTrue(receipt['completed'])
        self.assertFalse(receipt['submitted'])
        self.assertEqual(self.counts(),(1,2,1))
        with self.assertRaises(PairError):self.finish(checks=[{'name':'替换'}])
        with self.store.transaction() as db:
            db.execute("UPDATE review_stages SET status='passed' WHERE task_id='one'")

    def test_capacity_preserves_delivery_and_pins_request(self):
        self.defer_submission()
        self.assertTrue(self.finish()['submitted'])
        self.assertEqual(self.counts(),(1,3,1))

    def test_reopened_queue_cannot_replace_deferred_material_via_submit(self):
        self.defer_submission()
        self.store=Store('integration',home=self.home,state_root=self.state_root)
        with self.assertRaisesRegex(PairError,'Deferred stage changed'):
            self.submit(checks=[{'name':'替换'}])
        self.assertEqual(self.counts(),(1,2,1))
        stage=self.submit()
        receipt=self.finish()
        self.assertTrue(receipt['duplicate'])
        self.assertEqual(receipt['stage'],stage['id'])
        self.assertEqual(self.counts(),(1,3,1))

    def test_paused_queue_cannot_submit_deferred_stage(self):
        self.defer_submission()
        self.store.control('paused')
        with self.assertRaisesRegex(PairError,'Recovery control gate'):self.submit()
        self.assertEqual(self.counts(),(1,2,1))

    def test_deferred_submit_rechecks_pause_after_artifact_validation(self):
        from scripts import pair_commands
        self.defer_submission()
        prepare=pair_commands.prepare_artifact
        def pause(*args):
            artifact=prepare(*args)
            self.store.control('paused')
            return artifact
        with patch.object(pair_commands,'prepare_artifact',side_effect=pause):
            with self.assertRaisesRegex(PairError,'Recovery control gate'):self.submit()
        self.assertEqual(self.counts(),(1,2,1))
        self.assertEqual(self.store.task('module')['status'],'review_wait')

    def test_envelope_exposes_finish_only_for_reviewed_business(self):
        msg=self.store.message(self.message)
        envelope=json.loads(self.store.envelope(self.b,msg))
        args=pair.build_parser().parse_args(envelope['finish_stage_argv'][2:])
        self.assertEqual((args.command,args.member,args.pair,args.input_stdin),('finish-stage','B','integration',True))
        self.assertEqual(envelope['reference'],'references/stage-workflow.md')
        self.assertNotIn(self.token,json.dumps(envelope))
        self.finish()
        result=next(m for m in self.store.status()['messages'] if m['kind']=='result')
        payload=json.loads(self.store.envelope(self.store.member('A'),self.store.message(result['id'])))
        self.assertNotIn('finish_stage_argv',payload)
        self.assertNotIn('reference',payload)
        self.assertEqual(payload['required_deliveries'],['delivery:module'])

    def test_unknown_and_partial_do_not_submit(self):
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET delivery_status='unknown' WHERE id=?",(self.message,))
        with self.assertRaisesRegex(PairError,'Delivery unresolved'):self.finish()
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET delivery_status='pending' WHERE id=?",(self.message,))
        self.store.complete(*self.actor,self.message,self.token,self.request['result'],commits=[self.head],partial=True)
        with self.assertRaises(PairError):self.finish()
        self.assertEqual(self.counts(),(1,0,1))

    def test_rejects_invalid_or_paused_request(self):
        for change in [{'token':''},{'task':'other'},{'requirements_version':99},{'partial':True},
                       {'contributors':[]},{'result':self.token},{'artifact':{'kind':'commit','head':'bad'}},
                       {'artifact':{'kind':'commit','head':'f'*40}}]:
            with self.subTest(change=change),self.assertRaises(PairError):self.finish(**change)
        self.store.control('paused')
        with self.assertRaises(PairError):self.finish()
        self.assertEqual(self.counts(),(0,0,0))

    def submit(self,**changes):
        fields=('task','artifact','contributors','checks','payload')
        data={k:self.request[k] for k in fields}
        data.update(changes)
        args=self.arguments('submit-stage','--member','B','--session',self.actor[1],
                            '--worktree',self.actor[2],'--input-stdin')
        with patch.dict(os.environ,{'CODEX_THREAD_ID':self.actor[1]}),patch('scripts.pair.AppServer'),\
                patch('scripts.pair.Path.cwd',return_value=Path(self.actor[2])),\
                patch('sys.stdin',io.StringIO(json.dumps(data))):
            return pair.execute(args)

    def test_legacy_submit_command_keeps_original_stage_contract(self):
        self.store.complete(*self.actor,self.message,self.token,self.request['result'],commits=[self.head])
        stage=self.submit()
        self.assertEqual(stage['status'],'pending')
        self.assertEqual(json.loads(stage['artifact'])['head'],self.head)
        self.assertEqual(self.counts(),(1,1,1))

    def test_pause_during_preparation_blocks_both_writes(self):
        from scripts import pair_commands
        prepare=pair_commands.prepare_artifact
        def pause(*args):
            artifact=prepare(*args)
            self.store.control('paused')
            return artifact
        with patch.object(pair_commands,'prepare_artifact',side_effect=pause):
            with self.assertRaisesRegex(PairError,'Recovery control gate'):self.finish()
        self.assertEqual(self.counts(),(0,0,0))
        self.assertEqual(self.store.message(self.message)['process_status'],'claimed')

    def test_snapshot_is_frozen_only_after_claim_validation(self):
        artifact={'kind':'snapshot','baseline':self.task['base_commit'],
                  'manifest':{'code.py':hashlib.sha256((Path(self.actor[2])/'code.py').read_bytes()).hexdigest()}}
        with patch('scripts.pair_workspace.freeze_snapshot',side_effect=AssertionError('提前冻结')):
            with self.assertRaises(PairError):self.finish(artifact=artifact,token='wrong')
        self.assertTrue(self.finish(artifact=artifact)['submitted'])
        self.assertEqual(json.loads(self.store.task('module')['commits_json']),[])
        self.assertEqual(self.counts(),(1,1,1))
