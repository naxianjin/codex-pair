"""暂停、核查和检查点恢复的离线回归。"""
from contextlib import closing
import sqlite3
import subprocess
import sys
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts.pair_core import Daemon, PairError, Store
from scripts.pair_control_events import _MemberObserver
from tests import test_assistance, test_control_events_v14, test_core, test_recovery_v14
from tests import test_auxiliary_v14, test_team


class BudgetTests(unittest.TestCase):
    setUp=test_auxiliary_v14.AuxiliaryTests.setUp
    tearDown=test_core.CoreTests.tearDown
    actor=test_auxiliary_v14.AuxiliaryTests.actor
    candidate=test_auxiliary_v14.AuxiliaryTests.candidate
    queue=test_auxiliary_v14.AuxiliaryTests.queue
    reserve=test_auxiliary_v14.AuxiliaryTests.reserve
    start_fixture=test_auxiliary_v14.AuxiliaryTests.start_fixture
    end_fixture=test_auxiliary_v14.AuxiliaryTests.end_fixture
    window=test_team.TeamTests.window
    join=test_team.TeamTests.join

    def test_POOL01_four_members_and_four_slots_are_separate(self):
        self.join(3,'C')
        self.join(4,'D')
        self.store.auxiliary_policy(*self.actor(),concurrency=4,reason='隔离四席')
        candidate=self.candidate()
        for n in range(4):
            name='review'+str(n)
            self.queue(name,candidate=candidate)
            ticket=self.reserve(name)
            self.store.auxiliary_unknown(*self.actor(),ticket['execution_id'],ticket['lease'],'未知回执')
        self.store=Store('test',home=self.home)
        self.assertEqual(len(self.store.visible_members()),4)
        self.assertEqual(self.store.auxiliary_status(*self.actor())['active_slots'],4)
        self.queue('overflow',candidate=candidate)
        with self.assertRaisesRegex(PairError,'pool full'):
            self.reserve('overflow')

    def test_BUDGET02_full_64_and_completion_reserve_across_restart(self):
        candidate=self.candidate()
        for i in range(64):
            if i in (32,56):
                self.store=Store('test',home=self.home)
            if i==56:
                self.queue('discovery-extra',candidate=candidate,role='discovery')
                with self.assertRaisesRegex(PairError,'budget reserved'):
                    self.reserve('discovery-extra')
            name='step-'+str(i)
            role='analysis' if i<56 else 'final_verification'
            self.queue(name,candidate=candidate,role=role)
            ticket=self.reserve(name)
            self.start_fixture(ticket)
            self.end_fixture(ticket)
        self.store=Store('test',home=self.home)
        self.queue('over',candidate=candidate,role='final_verification')
        with self.assertRaisesRegex(PairError,'budget reserved'):
            self.reserve('over')
        audit=self.store.auxiliary_status(*self.actor())['audits'][0]
        self.assertEqual((audit['charged'],audit['reserved']),(64,0))
        self.assertEqual(self.store.settle_audit(*self.actor(),candidate['id'])['verdict'],'needs_validation')


class CheckpointTests(unittest.TestCase):
    setUp=test_core.CoreTests.setUp
    tearDown=test_core.CoreTests.tearDown
    binding=test_assistance.AssistanceTests.binding
    prepare_checkpoints=test_assistance.AssistanceTests.prepare_checkpoints
    read_all=test_assistance.AssistanceTests.read_all

    def test_SAVE01_no_registration_no_file_with_failure_then_save(self):
        self.prepare_checkpoints()
        self.store.setting('quota_state:B','saving')
        actor=self.binding('B')
        self.assertFalse(self.store.check_checkpoint(*actor)['exists'])
        with patch('scripts.pair_assistance.os.replace',side_effect=OSError('disk unavailable')):
            with self.assertRaisesRegex(OSError,'disk unavailable'):
                self.store.save_checkpoint(*actor,'保存前原任务仍由本人持有')
        self.assertEqual(self.store.setting('quota_state:B'),'saving')
        self.assertFalse(self.store.check_checkpoint(*actor)['exists'])
        with self.assertRaises(PairError):
            self.store.resume_checkpoint(*actor,'没有保存不能恢复')
        self.store.save_checkpoint(*actor,'保存已核对的状态')
        self.assertTrue(self.store.check_checkpoint(*actor)['exists'])
        self.assertNotEqual(self.store.setting('quota_state:B'),'ready')

    def test_SAVE03_skip_and_missing_plan_never_consume(self):
        self.prepare_checkpoints()
        actor=self.binding('B')
        self.store.control('paused')
        self.store.save_checkpoint(*actor,'检查点正文'*1100)
        self.store.resume_checkpoint(*actor,'恢复本人任务')
        with self.store.transaction() as db:
            path=self.store._checkpoint_path(db,'B')
        before=path.read_bytes()
        first=self.store.read_checkpoint(*actor,'B',limit=100)
        self.assertEqual(first['next_offset'],100)
        self.store.read_checkpoint(*actor,'B',offset=200)
        with self.assertRaises(PairError):
            self.store.consume_checkpoint(*actor,'B',first['digest'],'漏读不允许消费')
        with self.assertRaisesRegex(PairError,'access denied'):
            self.store.read_checkpoint(*self.binding('A'),'B')
        digest=self.read_all('B','B')
        with self.assertRaisesRegex(PairError,'plan required'):
            self.store.consume_checkpoint(*actor,'B',digest,' ')
        self.assertEqual(before,path.read_bytes())
        self.assertTrue(self.store.consume_checkpoint(*actor,'B',digest,'已经逐页核对并保留原操作')['consumed'])


class PauseTests(unittest.TestCase):
    setUp=test_core.CoreTests.setUp
    tearDown=test_core.CoreTests.tearDown
    source=test_control_events_v14.ControlEventsV14Tests.source
    line=staticmethod(test_control_events_v14.ControlEventsV14Tests.line)
    aborted=staticmethod(test_control_events_v14.ControlEventsV14Tests.aborted)
    append=test_control_events_v14.ControlEventsV14Tests.append
    actor=test_recovery_v14.RecoveryV14Tests.actor

    def test_FLOW01_process_exit_immediately_after_complete(self):
        self.store.setting('window_flow',{'goal':'交付后继续'})
        self.store.assign('original','原任务','B',['code/'])
        msg=self.store.status()['messages'][0]
        code="""import os,sys,json
from scripts.pair_core import Store
home,session,cwd,mid=json.load(sys.stdin)
store=Store('test',home=home)
claim=store.claim('B',session,cwd,message_id=mid)
store.complete('B',session,cwd,mid,claim['claim_token'],'verified')
os._exit(23)
"""
        run=subprocess.run([sys.executable,'-B','-X','utf8','-c',code],cwd=Path(__file__).resolve().parents[1],
                           input=json.dumps([str(self.home),self.sessions['B'],self.directories['B'],msg['id']]),
                           encoding='utf8',capture_output=True,timeout=30)
        self.assertEqual(run.returncode,23,run.stderr)
        self.store=Store('test',home=self.home)
        self.assertEqual(self.store.task('original')['result'],'verified')
        self.store.schedule()
        results=[m for m in self.store.status()['messages'] if m['kind']=='result']
        self.assertEqual(len(results),1)
        self.assertEqual(results[0]['recipient'],'A')
        self.assertFalse(self.store.claim(*self.actor('B'),message_id=msg['id'])['claimed'])

    def test_S22_shared_receipt_rejects_wrong_digest(self):
        self.store.assign('evidence','检查','B',['test/'])
        msg=self.store.status()['messages'][0]
        token=self.store.claim(*self.actor('B'),message_id=msg['id'])['claim_token']
        body=json.dumps({'checks':[{'name':'unit','result':'ok'}],'source':'offline-fixture'})
        self.store.complete(*self.actor('B'),msg['id'],token,body)
        did='delivery:evidence'
        first=self.store.read_delivery(*self.actor('A'),did)
        second=self.store.read_delivery(*self.actor('B'),did)
        self.assertEqual(first['text'],body)
        self.assertEqual(first['digest'],second['digest'])
        with self.assertRaises(PairError):
            self.store.ack_delivery(*self.actor('A'),did,'0'*64)
        self.store.ack_delivery(*self.actor('A'),did,first['digest'])

    def test_PAUSE23_two_windows_race_resume_against_claim(self):
        self.store.assign('work','工作','B',['src/'])
        msg=self.store.status()['messages'][0]
        resume=self.store.request_resume(*self.actor(),instruction='继续',idempotency_key='first')
        from tests.test_rc_offline import race
        def run(n):
            if n:
                return self.store.request_resume(*self.actor('B'),instruction='继续',idempotency_key='again')
            try:
                return self.store.claim(*self.actor('B'),message_id=msg['id'])['claimed']
            except PairError:
                return False
        claimed,second=race(run)
        self.assertFalse(claimed)
        self.assertEqual(resume['id'],second['id'])
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT process_status FROM messages WHERE id=?',(msg['id'],)).fetchone()[0],'unclaimed')

    def test_STATE01_stop_after_pause_never_reopens_outbox(self):
        self.store.assign('work','工作','B',['src/'])
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET remote_status='completed',delivery_status='accepted'")
        self.store.request_pause(*self.actor(),reason='停止前暂停',idempotency_key='pause')
        self.store.schedule()
        self.store.control('stopped')
        self.store=Store('test',home=self.home)
        transport=test_core.FakeTransport(self.store)
        for _ in range(3):
            self.store.schedule()
            self.assertFalse(Daemon(self.store,transport).dispatch_one())
        self.assertFalse(transport.calls)
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM recovery_outbox WHERE id LIKE 'missing-delivery:%'").fetchone()[0],1)
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0],'stopped')

    def test_PAUSE08_unrelated_messages_do_not_resume(self):
        member,path,observer=self.source()
        observer._read_member(member,path)
        self.store.control('paused')
        self.store.assign('pending','新要求','B',['src/'])
        for text in ('进度如何？','“继续”','改为只处理文档','继续协作 other','换个项目'):
            self.append(path,dict(type='event_msg',payload=dict(type='user_message',message=text)))
        observer._read_member(member,path)
        self.store.schedule()
        self.assertEqual(self.store.task('pending')['status'],'pending')
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0],'paused')
            self.assertEqual(db.execute("SELECT count(*) FROM control_requests WHERE kind='resume'").fetchone()[0],0)
        self.assertFalse(Daemon(self.store,test_core.FakeTransport()).dispatch_one())

    def test_PAUSE09_repeated_request_cannot_replace_missing_verification(self):
        self.store.assign('work','原任务','B',['src/'])
        ids=set()
        for i in range(3):
            resume=self.store.request_resume(*self.actor(),instruction='继续协作 test',idempotency_key='resume'+str(i))
            ids.add(resume['id'])
            with self.assertRaisesRegex(PairError,'trusted recovery adapter unavailable'):
                self.store.reconcile_resume(*self.actor(),resume['id'],tasks=['work'])
            self.store=Store('test',home=self.home)
        self.assertEqual(len(ids),1)
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT count(*) FROM approval_requests').fetchone()[0],0)
            self.assertTrue(self.store._recovery_gate(db,member='B',task_id='work'))

    def test_PAUSE03_worker_local_scope_has_no_global_side_effect(self):
        self.store.request_pause(*self.actor('B'),scope={'kind':'member','id':'B'},
                                 reason='只暂停本窗口',idempotency_key='local')
        with self.store.transaction() as db:
            self.assertTrue(self.store._recovery_gate(db,member='B'))
            self.assertFalse(self.store._recovery_gate(db,member='A'))
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0],'running')
        self.assertEqual(_MemberObserver._control_event(self.aborted(),'B')['kind'],'non_control')

    def test_PAUSE11_same_terminal_after_restart_does_not_duplicate_pause(self):
        member,path,observer=self.source()
        observer._read_member(member,path)
        self.append(path,self.aborted())
        observer._read_member(member,path)
        self.store=Store('test',home=self.home)
        observer=_MemberObserver(self.store,member_id='A')
        self.append(path,self.aborted())
        observer._read_member(member,path)
        self.append(path,self.aborted(turn='new-turn'))
        observer._read_member(member,path)
        with self.store.transaction() as db:
            generations=[r[0] for r in db.execute("SELECT generation FROM control_requests WHERE kind='pause' ORDER BY generation")]
            self.assertEqual(len(generations),2)
            self.assertGreater(generations[1],generations[0])

    def test_PAUSE13_replaced_log_does_not_replay_old_pause(self):
        member,path,observer=self.source()
        observer._read_member(member,path)
        previous=path.with_suffix('.previous')
        path.rename(previous)
        path.write_bytes(previous.read_bytes()+self.line(self.aborted()))
        result=observer._read_member(member,path)
        self.assertFalse(result['observed'])
        self.assertTrue(result['new_work_gated'])
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM control_requests").fetchone()[0],0)

    def test_FLOW07_pause_after_claim_prevents_recovery_start(self):
        case=test_recovery_v14.RecoveryV14Tests()
        case.setUp()
        self.addCleanup(case.tearDown)
        req,_=case.queued()
        claim=case.store.claim_review_recovery(*case.actor(),req['id'])
        case.store.request_pause(*case.actor(),reason='暂停后不得启动',idempotency_key='pause')
        with self.assertRaises(PairError):
            case.store.begin_review_recovery(*case.actor(),req['id'],claim['token'])
        with closing(sqlite3.connect(case.store.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM recovery_execution_attempts').fetchone()[0],0)
