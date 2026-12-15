"""RC3 离线验证。全部协作、会话和启动回执都来自测试目录。"""
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.pair_core import Store, Daemon, PairError, FileLock
from tests import test_core, test_rc_offline, test_auxiliary_v14, test_recovery_v14, test_aborted_turn_receipts
from tests import test_control_events_v14
from tests.recovery_fixture import resume_for_test
from tests.test_handoff_balance import quota
from scripts.pair_control_events import _MemberObserver
from scripts.pair_runtime_apply import application_gate, launch_guard, SELECTION
from scripts.pair_diagnostics import diagnose, render_overview
from scripts import pair_review_runtime
from scripts.pair_runtime_apply import record_loaded_runtime


class PriorityTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    tearDown = test_core.CoreTests.tearDown

    def prepare(self, seconds):
        self.store.control('paused')
        self.store.assign('early', '先登记', 'B', ['early/'], priority=0)
        self.store.assign('urgent', '高优先级', 'B', ['urgent/'], priority=100)
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET created=? WHERE id='early'", (time.time()-seconds,))

    def test_S17_waiting_work_catches_up_without_changing_priority(self):
        self.prepare(6100)
        self.store = Store('test', home=self.home)
        resume_for_test(self.store)
        self.store.schedule()
        self.assertEqual(self.store.task('early')['status'],'active')
        self.assertEqual(self.store.task('early')['priority'],0)
        self.assertEqual(self.store.task('urgent')['status'],'pending')

    def test_S27_short_wait_preserves_priority(self):
        self.prepare(120)
        resume_for_test(self.store)
        self.store.schedule()
        self.assertEqual(self.store.task('urgent')['status'],'active')
        self.assertEqual(self.store.task('early')['status'],'pending')

    def test_S05_prerequisite_breaks_tie(self):
        self.store.control('paused')
        self.store.assign('other','另一任务','A',['other/'])
        self.store.assign('api','解除阻塞','A',['api/'])
        self.store.assign('consumer','下游','B',['consumer/'],dependencies=['api'])
        resume_for_test(self.store)
        self.store.schedule()
        self.assertEqual(self.store.task('api')['status'],'active')
        self.assertEqual(self.store.task('consumer')['status'],'pending')

    def test_S17_aged_task_cannot_displace_existing_owner(self):
        self.store.assign('owner','进行中','B',['active/'])
        self.store.assign('old','仍需等待','B',['old/'])
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET created=1 WHERE id='old'")
        self.store.schedule()
        self.assertEqual(self.store.task('owner')['status'],'active')
        self.assertEqual(self.store.task('old')['status'],'pending')

    def test_S20_shared_pool_requires_fresh_readings_after_backoff(self):
        now=time.time()
        for m in 'AB':
            self.store.save_quota(m,quota(70,pool='shared',now=now))
        self.store.quota_error('A','模拟共享池限流',seconds=30)
        for m in 'AB':
            self.store.assign('job'+m,'等待',m,[m+'.txt'])
            self.assertEqual(self.store.task('job'+m)['status'],'pending')
        with patch('time.time',return_value=now+40):
            self.store.schedule()
            for m in 'AB':
                self.assertEqual(self.store.task('job'+m)['status'],'pending')
            self.store.save_quota('A',quota(80,pool='shared',now=now+40))
            self.store.schedule()
            self.assertEqual(self.store.task('jobA')['status'],'active')
            self.assertEqual(self.store.task('jobB')['status'],'pending')
            self.store.save_quota('B',quota(75,pool='shared',now=now+40))
            self.store.schedule()
            self.assertEqual(self.store.task('jobB')['status'],'active')

    def test_S01_auto_assignment_tracks_new_quota_only_for_pending_work(self):
        other=self.root/'other'
        other.mkdir()
        with self.store.transaction() as db:
            db.execute("UPDATE members SET codex_home=? WHERE id='B'",(str(other),))
        for member,amount in [('A',85),('B',40)]:
            self.store.save_quota(member,quota(amount,pool=member))
        self.store.assign('large','工作','auto',['one'],effort=8)
        self.assertEqual(self.store.task('large')['assignee'],'A')
        for member,amount in [('A',0),('B',85)]:
            self.store.save_quota(member,quota(amount,pool=member))
        self.store.assign('next','另一个','auto',['two'],effort=5)
        self.assertEqual(self.store.task('next')['assignee'],'B')
        self.assertEqual(self.store.task('large')['assignee'],'A')

    def test_S09_slow_task_does_not_trigger_replay(self):
        self.store.assign('slow','慢任务','B',['slow'])
        transport=test_core.FakeTransport(self.store)
        self.assertTrue(Daemon(self.store,transport).dispatch_one())
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET updated=1")
            db.execute("UPDATE tasks SET updated=1,created=1")
        self.store=Store('test',home=self.home)
        self.store.schedule()
        self.assertFalse(Daemon(self.store,transport).dispatch_one())
        self.assertEqual(len(transport.calls),1)
        self.assertEqual(len(self.store.status()['tasks']),1)

    def test_S12_independent_contract_work_can_run_before_implementation_finishes(self):
        self.store.assign('api','固定接口约定','A',['server/'],acceptance=['schema-v1'])
        self.store.assign('client','按接口约定实现','B',['client/'],acceptance=['schema-v1'])
        self.store.assign('integrate','联合验证','B',['tests/'],dependencies=['api','client'])
        self.assertEqual([self.store.task(k)['status'] for k in ('api','client','integrate')],
                         ['active','active','pending'])


class PoolTests(unittest.TestCase):
    setUp = test_auxiliary_v14.AuxiliaryTests.setUp
    tearDown = test_core.CoreTests.tearDown
    actor = test_auxiliary_v14.AuxiliaryTests.actor
    candidate = test_auxiliary_v14.AuxiliaryTests.candidate
    queue = test_auxiliary_v14.AuxiliaryTests.queue
    reserve = test_auxiliary_v14.AuxiliaryTests.reserve
    start_fixture = test_auxiliary_v14.AuxiliaryTests.start_fixture
    end_fixture = test_auxiliary_v14.AuxiliaryTests.end_fixture

    def test_POOL03_downshift_then_racing_start_admits_only_one(self):
        tickets=self.reduced()
        def start(n):
            return self.start_fixture(tickets[n],context='00000000-0000-0000-0000-'+str(91+n).zfill(12))
        results=test_rc_offline.race(start)
        self.assertEqual(sum('capacity reduced' in value for value in results),1)
        audit=self.store.auxiliary_status(*self.actor())['audits'][0]
        self.assertEqual((audit['charged'],audit['reserved']),(1,2))

    def test_POOL03_task_and_stage_limits_during_child_wait(self):
        candidate=self.queue('parent')
        self.queue('child',candidate=candidate,parent_task='parent',role='validation')
        for limit in (4,2,3):
            self.store.auxiliary_policy(*self.actor(),task_capacity=limit,stage_capacity=limit,reason='上下调测试')
            state=diagnose(self.store.state_root,'test')
            self.assertEqual({r['limit'] for r in state['limits']},{limit})
            self.assertEqual(len(state['stages']),1)
        results=test_rc_offline.race(lambda n:self.store.auxiliary_policy(
            *self.actor(),task_capacity=n+2,stage_capacity=n+2,reason='并发升降'))
        self.assertTrue(all(isinstance(result,dict) for result in results))
        state=diagnose(self.store.state_root,'test')
        self.assertEqual(len({r['limit'] for r in state['limits']}),1)
        self.assertEqual(len(state['stages']),1)

    def test_APPLY03_reserved_starting_unknown_slots_hold_runtime(self):
        first,second,_=self.reduced()
        with self.store.transaction() as db:
            self.assertTrue(self.store._runtime_unresolved(db))
            db.execute("UPDATE auxiliary_sessions SET state='starting' WHERE id=?",(first['reviewer_id'],))
            self.assertFalse(self.store._auxiliary_start_available(db,second['execution_id']))
            self.assertTrue(self.store._auxiliary_start_available(db,first['execution_id']))
        self.store.auxiliary_unknown(*self.actor(),first['execution_id'],first['lease'],'回执未知')
        self.store=Store('test',home=self.home)
        with self.store.transaction() as db:
            self.assertTrue(self.store._runtime_unresolved(db))

    def test_MPOOL02_paused_between_reservation_and_start_keeps_lease(self):
        self.queue()
        ticket=self.reserve()
        self.store.request_pause(*self.actor(),reason='禁止新增',idempotency_key='pause')
        with self.assertRaisesRegex(PairError,'not running'):
            self.start_fixture(ticket)
        with self.store.transaction() as db:
            row=self.store._auxiliary_execution(db,ticket['execution_id'],ticket['lease'])
            self.assertEqual((row['state'],row['charged']),('reserved',0))

    def test_CTX01_candidate_change_invalidates_reserved_work(self):
        candidate=self.queue()
        ticket=self.reserve()
        with self.store.transaction() as db:
            db.execute("UPDATE review_stages SET digest=? WHERE id=?",
                       ('d'*64,db.execute('SELECT stage_id FROM auxiliary_candidates WHERE id=?',(candidate['id'],)).fetchone()[0]))
        with self.assertRaisesRegex(PairError,'Stale audit candidate'):
            self.start_fixture(ticket)
        self.assertEqual(self.store.auxiliary_status(*self.actor())['audits'][0]['charged'],0)

    def test_S25_completion_reserve_does_not_admit_another_search(self):
        candidate=self.queue('discover',role='discovery')
        with self.store.transaction() as db:
            db.execute('UPDATE auxiliary_audits SET budget=1,completion_reserve=1')
        with self.assertRaisesRegex(PairError,'budget reserved'):
            self.reserve('discover')
        self.queue('verify',candidate=candidate,role='final_verification')
        self.assertTrue(self.reserve('verify')['execution_id'])

    def reduced(self):
        self.store.auxiliary_policy(*self.actor(),concurrency=3,reason='准备三个预留')
        candidate=self.candidate()
        tickets=[]
        for key in ('first','second','third'):
            self.queue(key,candidate=candidate)
            tickets.append(self.reserve(key))
        self.store.auxiliary_policy(*self.actor(),concurrency=1,reason='资源收紧')
        return tickets

    def test_POOL03_reserved_work_can_drain_after_downshift(self):
        first,second,third=self.reduced()
        self.start_fixture(first)
        with self.assertRaisesRegex(PairError,'capacity'):
            self.start_fixture(second)
        self.end_fixture(first)
        self.start_fixture(second)
        self.end_fixture(second)
        self.start_fixture(third)
        self.end_fixture(third)
        state=self.store.auxiliary_status(*self.actor())
        self.assertEqual(state['active_slots'],0)
        self.assertEqual(state['audits'][0]['charged'],3)

    def test_MPOOL02_unknown_is_not_a_free_slot(self):
        first,second,_=self.reduced()
        self.store.auxiliary_unknown(*self.actor(),first['execution_id'],first['lease'],'未知')
        with self.assertRaisesRegex(PairError,'capacity'):
            self.start_fixture(second)
        self.assertEqual(self.store.auxiliary_status(*self.actor())['active_slots'],3)


class RecoveryTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    tearDown = test_core.CoreTests.tearDown
    actor = test_recovery_v14.RecoveryV14Tests.actor
    enable = test_recovery_v14.RecoveryV14Tests.enable
    fixture = test_recovery_v14.RecoveryV14Tests.fixture
    queued = test_recovery_v14.RecoveryV14Tests.queued
    running = test_recovery_v14.RecoveryV14Tests.running
    remaining_fixture = test_recovery_v14.RecoveryV14Tests.remaining_fixture

    def test_FLOW06_reopen_after_handoff_no_duplicate_effect(self):
        source,kw,mid=self.remaining_fixture(provider='openai')
        self.store=Store('test',home=self.home)
        def finish():
            return self.store.continue_remaining_work(*self.actor(),'saved','remaining',source['source_digest'],**kw)
        self.assertEqual(finish()['state'],'registered')
        self.store=Store('test',home=self.home)
        self.assertTrue(finish()['duplicate'])
        self.store.schedule()
        self.assertEqual(self.store.task('saved')['status'],'handed_back')
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM task_continuations').fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE task_id='remaining' AND kind='task'").fetchone()[0],1)
            self.assertEqual(self.store._continuation_required_deliveries(db,'remaining'),['delivery:saved'])
        self.assertNotEqual(self.store.message(mid)['process_status'],'unclaimed')

    def test_REC06_pinned_assignee_survives_reopen(self):
        source,kw,_=self.remaining_fixture(provider='openai',pinned=True)
        self.store=Store('test',home=self.home)
        self.store.continue_remaining_work(*self.actor(),'saved','remaining',source['source_digest'],**kw)
        self.assertEqual(self.store.task('remaining')['assignee'],'B')

    def test_PAUSE19_user_change_during_pause_stops_continuation(self):
        source,kw,_=self.remaining_fixture(provider='openai')
        self.store.control('paused')
        path=Path(self.directories['B'])/'patch.py'
        path.write_text('user changed',encoding='utf8')
        with self.assertRaises(PairError):
            self.store.continue_remaining_work(*self.actor(),'saved','remaining',source['source_digest'],**kw)
        self.assertEqual(path.read_text(encoding='utf8'),'user changed')
        self.assertEqual(self.store.task('saved')['status'],'handed_back')

    def test_FLOW08_no_capability_keeps_original_evidence(self):
        self.store.assign('work','工作','B',['src/'])
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET status='handed_back', result='saved'")
        original=self.store.task('work')
        self.store.schedule()
        self.assertEqual(original,self.store.task('work'))
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM task_continuations').fetchone()[0],0)

    def pending_switch(self,req):
        policy=self.enable('patch_application')
        with self.store.transaction() as db:
            db.execute("""INSERT INTO recovery_applications VALUES(
                'switch',?,'stage-old-one',?,'{}','digest','attempt',?,?,'waiting_terminal',1,NULL,1,1)""",
                (req['id'],'1'*64,policy['version'],self.store._authorization_version(db)))

    def test_APPLY03_unknown_reviewer_preserves_wait(self):
        req,_=self.queued()
        self.pending_switch(req)
        with self.store.transaction() as db:
            db.execute("""INSERT INTO reviewer_runtime(
                id,epoch,state,attempt,codex_home,cwd,model,parent_session,last_progress,created,updated)
                VALUES(1,1,'unknown','old',?,?,'model',?,1,1,1)""",
                (str(self.home),self.directories['A'],self.sessions['A']))
        result=self.store.begin_recovery_application(*self.actor(),'switch')
        self.assertFalse(result['execution_started'])
        self.assertEqual(result['state'],'waiting_terminal')

    def test_APPLY07_other_recovery_still_running(self):
        req,_,_,_=self.running()
        self.pending_switch(req)
        result=self.store.begin_recovery_application(*self.actor(),'switch')
        self.assertTrue(result['dispatch_blocked'])
        self.assertFalse(result['execution_started'])

    def test_APPLY02_revocation_between_selection_and_launch_keeps_gate(self):
        req,_=self.queued()
        self.pending_switch(req)
        self.store.setting(SELECTION,{'application':'switch','state':'selected'})
        with self.store.transaction() as db:
            version=db.execute("SELECT version FROM recovery_policies WHERE domain='patch_application'").fetchone()[0]
            generation=self.store._control_generation(db)
        self.store.recovery_policy(*self.actor(),'patch_application',enabled=False,basis='撤销测试',
                                   expected_version=version)
        with self.assertRaisesRegex(PairError,'authorization missing'):
            with launch_guard(self.store,'switch',generation):
                self.fail('撤销后仍启动')
        self.assertEqual(self.store.setting(SELECTION)['state'],'selected')
        with self.store.transaction() as db:
            self.assertIn('RUNTIME_SWITCH_PENDING',{r['code'] for r in self.store._recovery_gate(db)})

    def test_APPLY03_pause_and_approval_stop_switch(self):
        req,_=self.queued()
        self.pending_switch(req)
        with self.store.transaction() as db:
            db.execute("""INSERT INTO approval_requests(id,member,task_id,review_message,event,digest,status,expires,created,updated)
                SELECT 'approval','B','old-one',id,'{}','digest','pending',9999999999,1,1 FROM messages LIMIT 1""")
            self.assertEqual(db.execute('SELECT count(*) FROM approval_requests').fetchone()[0],1)
            with self.assertRaisesRegex(PairError,'Original execution unresolved'):
                application_gate(self.store,db,'switch')
        for state in ('pending','allowed','granted','unknown'):
            with self.store.transaction() as db:
                db.execute('UPDATE approval_requests SET status=?',(state,))
            self.assertFalse(self.store.begin_recovery_application(*self.actor(),'switch')['execution_started'])
        for state in ('paused','stopped'):
            self.store.control(state)
            with self.store.transaction() as db:
                with self.assertRaisesRegex(PairError,'authorization|paused'):
                    application_gate(self.store,db,'switch')
            self.assertIsNone(self.store.setting(SELECTION))

    def test_APPLY07_switch_intent_blocks_business_after_restart(self):
        req,_=self.queued()
        self.pending_switch(req)
        self.store=Store('test',home=self.home)
        self.store.assign('new','等待切换','A',['later/'])
        self.assertEqual(self.store.task('new')['status'],'pending')
        overview=diagnose(self.store.state_root,'test',overview=True)
        self.assertIn('RUNTIME_SWITCH_PENDING',overview['blockers'])
        self.assertIn('切换',render_overview(overview))
        with self.store.transaction() as db:
            self.assertTrue(self.store._recovery_gate(db,member='B',task_id='repair'))
            self.assertFalse(db.execute("SELECT 1 FROM messages WHERE task_id='new'").fetchone())

    def test_APPLY08_new_pause_invalidates_old_generation(self):
        req,_=self.queued()
        self.pending_switch(req)
        with self.store.transaction() as db:
            generation=self.store._control_generation(db)
        self.store.request_pause(*self.actor(),reason='新暂停',idempotency_key='stop-switch')
        with self.store.transaction() as db:
            with self.assertRaisesRegex(PairError,'paused'):
                application_gate(self.store,db,'switch',generation)
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0],'paused')
            self.assertEqual(db.execute('SELECT state FROM recovery_applications').fetchone()[0],'waiting_terminal')

    def prepared(self):
        req,_=self.queued()
        test_recovery_v14.RecoveryV14Tests.supersession_fixture(self)
        self.pending_switch(req)
        with self.store.transaction() as db:
            db.execute("UPDATE recovery_applications SET stage_id='new-stage',candidate_digest=?,state='unknown'",
                       ('b'*64,))
        self.store=Store('test',home=self.home)
        self.store._recovery_evidence_adapter=test_recovery_v14.EvidenceFixture(
            actual_loaded_digest_matches=True,schema_matches=True,verification_checks_passed=True,
            original_execution_terminal=True)

    def test_APPLY08_verified_switch_preserves_later_pause(self):
        self.prepared()
        self.store.request_pause(*self.actor(),reason='切换尚未核对',idempotency_key='later')
        result=self.store.reconcile_recovery_application(*self.actor(),'switch')
        self.assertEqual(result['state'],'applied_and_verified')
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0],'paused')
            gates={r['code'] for r in self.store._recovery_gate(db)}
        self.assertIn('PAUSE_NOT_CONFIRMED',gates)
        self.assertNotIn('RUNTIME_SWITCH_PENDING',gates)

    def test_APPLY05_reopened_unknown_reconciles_once_without_reapplying(self):
        self.prepared()
        with self.assertRaisesRegex(PairError,'preparation unavailable'):
            self.store.begin_recovery_application(*self.actor(),'switch')
        self.assertEqual(self.store.reconcile_recovery_application(*self.actor(),'switch')['state'],'applied_and_verified')
        with self.assertRaisesRegex(PairError,'Application unavailable'):
            self.store.reconcile_recovery_application(*self.actor(),'switch')
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='recovery_application_verified'").fetchone()[0],1)

    def test_APPLY04_missing_evidence_keeps_gate(self):
        self.prepared()
        for field in self.store._recovery_evidence_adapter.facts:
            self.store._recovery_evidence_adapter.facts[field]=False
            with self.assertRaisesRegex(PairError,'still unverified'):
                self.store.reconcile_recovery_application(*self.actor(),'switch')
            with self.store.transaction() as db:
                self.assertIn('RUNTIME_SWITCH_PENDING',{r['code'] for r in self.store._recovery_gate(db)})
            self.store._recovery_evidence_adapter.facts[field]=True

    def test_APPLY08_revoked_authority_preserves_gate(self):
        self.prepared()
        self.store.setting('authorization_version',99)
        with self.assertRaisesRegex(PairError,'Recovery authorization missing'):
            self.store.reconcile_recovery_application(*self.actor(),'switch')
        with self.store.transaction() as db:
            self.assertIn('RUNTIME_SWITCH_PENDING',{r['code'] for r in self.store._recovery_gate(db)})

    def test_REC11_unknown_reconciliation_twice_never_restarts(self):
        req,_,_,execution=self.running()
        self.store._recovery_evidence_adapter=test_recovery_v14.EvidenceFixture(execution_terminal=False)
        self.store.reconcile_review_recovery(*self.actor(),req['id'])
        self.store=Store('test',home=self.home)
        self.store._recovery_evidence_adapter=test_recovery_v14.EvidenceFixture(execution_terminal=True)
        status=self.store.reconcile_review_recovery(*self.actor(),req['id'])
        self.assertEqual(status['status'],'needs_validation')
        self.assertFalse(self.store.reconcile_review_recovery(*self.actor(),req['id'])['changed'])
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM recovery_attempts').fetchone()[0],1)
            self.assertEqual(self.store._recovery_request(db,req['id'])['execution_id'],execution['execution_id'])

    def test_REC05_claim_rechecks_changed_candidate_before_any_execution(self):
        req,proposal=self.queued()
        claim=self.store.claim_review_recovery(*self.actor(),req['id'])
        (Path(proposal['candidate_root'])/'patch.py').write_text('answer = 43',encoding='utf8')
        with self.assertRaisesRegex(PairError,'Candidate changed'):
            self.store.begin_review_recovery(*self.actor(),req['id'],claim['token'])
        with self.store.transaction() as db:
            self.assertFalse(db.execute('SELECT 1 FROM recovery_execution_attempts').fetchone())


class ObserverTests(unittest.TestCase):
    setUp=test_core.CoreTests.setUp
    tearDown=test_core.CoreTests.tearDown
    source=test_control_events_v14.ControlEventsV14Tests.source
    line=staticmethod(test_control_events_v14.ControlEventsV14Tests.line)
    append=test_control_events_v14.ControlEventsV14Tests.append
    aborted=staticmethod(test_control_events_v14.ControlEventsV14Tests.aborted)

    def test_PAUSE02_api_status_alone_cannot_confirm_keypress(self):
        member,path,observer=self.source()
        observer._read_member(member,path)
        self.append(path,{'type':'event_msg','payload':{'type':'turn_status','status':'interrupted'}})
        self.assertFalse(observer._read_member(member,path)['interruptions'])
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0],'running')
        self.append(path,self.aborted(reason=None))
        result=observer._read_member(member,path)
        self.assertEqual(len(result['interruptions']),1)
        self.assertFalse(result['user_key_proven'])
        self.assertFalse(result['all_executors_stopped'])
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0],'paused')

    def test_PAUSE22_late_interruption_invalidates_worker_resume(self):
        member,path,observer=self.source()
        observer._read_member(member,path)
        resume=self.store.request_resume('B',self.sessions['B'],self.directories['B'],
                                        instruction='继续本协作',idempotency_key='worker')
        self.append(path,self.aborted())
        first=observer._read_member(member,path)
        self.assertEqual(len(first['interruptions']),1)
        self.assertGreater(first['interruptions'][0]['generation'],resume['generation'])
        self.assertEqual(observer._read_member(member,path)['records'],0)
        with self.assertRaisesRegex(PairError,'A required'):
            self.store.reconcile_resume('B',self.sessions['B'],self.directories['B'],resume['id'],tasks=[])
        with self.assertRaisesRegex(PairError,'New control event'):
            self.store.reconcile_resume('A',self.sessions['A'],self.directories['A'],resume['id'],tasks=[])

    def test_PAUSE11_clock_reversal_does_not_erase_new_event(self):
        member,path,observer=self.source()
        observer._read_member(member,path)
        self.append(path,self.aborted())
        first=observer._read_member(member,path)['interruptions'][0]
        earlier=self.aborted(turn='different')
        earlier['timestamp']='2026-10-01T12:00:00Z'
        self.append(path,earlier)
        second=observer._read_member(member,path)['interruptions'][0]
        self.assertGreater(second['generation'],first['generation'])
        self.append(path,self.aborted())
        self.assertFalse(observer._read_member(member,path)['interruptions'])

    def test_PAUSE13_missing_log_persists_gate_once(self):
        observer=_MemberObserver(self.store,member_id='A')
        with patch('scripts.pair_control_events.AppServer',side_effect=FileNotFoundError('missing')):
            result=observer.poll()
        self.assertTrue(result['new_work_gated'])
        self.store=Store('test',home=self.home)
        again=_MemberObserver(self.store,member_id='A')
        self.assertEqual(again.poll()['reason'],'transport_recovery_disabled')
        with self.store.transaction() as db:
            self.assertTrue(self.store._recovery_gate(db,member='B'))
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='control_observation_gap'").fetchone()[0],1)

    def test_STATE04_observer_failure_is_atomic(self):
        observer=_MemberObserver(self.store,member_id='A')
        with self.store.transaction() as db:
            db.execute("""CREATE TRIGGER reject_gap BEFORE INSERT ON events
                WHEN NEW.kind='control_observation_gap' BEGIN SELECT RAISE(ABORT,'out of space'); END""")
        with patch('scripts.pair_control_events.AppServer',side_effect=OSError('missing source')):
            with self.assertRaisesRegex(sqlite3.IntegrityError,'out of space'):
                observer.poll()
        self.assertFalse(self.store.setting(observer.state_key))
        self.assertFalse(self.store.setting(observer.retry_key))

    def test_WATCH03_old_partial_retry_record_cannot_authorize_dispatch(self):
        self.store.assign('queued','待发','B',['file'])
        member=self.store.member('A')
        self.store.setting('control_observer_retry:A',dict(attempts=1,next_attempt=time.time()+15,
            session=member['session_uuid'],binding_version=member['binding_version']))
        reopened=Store('test',home=self.home)
        transport=test_core.FakeTransport(reopened)
        self.assertFalse(Daemon(reopened,transport).dispatch_one())
        self.assertFalse(transport.calls)
        with reopened.transaction() as db:
            self.assertIn('observer_retry_pending',{x.get('reason') for x in reopened._recovery_gate(db,member='B')})

    def test_PAUSE22_late_failure_cannot_poison_replacement(self):
        observer=_MemberObserver(self.store,member_id='A')
        old=self.store.member('A')
        with self.store.transaction() as db:
            db.execute("UPDATE members SET binding_version=binding_version+1 WHERE id='A'")
        result=observer._gap(old,'failure','late',retry=True)
        self.assertEqual(result['reason'],'binding_changed_during_observation')
        self.assertFalse(self.store.setting(observer.retry_key))
        self.assertFalse(self.store.setting(observer.state_key))

    def test_PAUSE14_overview_explains_unconfirmed_source(self):
        self.store.control('paused')
        self.store.assign('queued','待发','B',['file'])
        observer=_MemberObserver(self.store,member_id='A')
        observer._gap(self.store.member('A'),'missing','unknown',retry=True)
        state=diagnose(self.store.state_root,'test',overview=True)
        self.assertIn('CONTROL_EVENT_GAP',state['blockers'])
        self.assertIn('控制日志未核实',render_overview(state))

    def test_PAUSE23_other_dispatcher_waits_for_resume_transaction(self):
        self.store.assign('job','锁内验证','B',['work/'])
        ready=self.root/'ready'
        code="""import sys
from pathlib import Path
from scripts.pair_core import Store,Daemon
from tests.test_core import FakeTransport
store=Store('test',home=sys.argv[1])
transport=FakeTransport(store)
Path(sys.argv[2]).touch()
started=Daemon(store,transport).dispatch_one()
print(int(started),len(transport.calls))
"""
        original=self.store.event
        children=[]
        def event(db,kind,**kwargs):
            if kind=='resume_requested':
                child=subprocess.Popen([sys.executable,'-B','-c',code,str(self.home),str(ready)],
                    cwd=Path(__file__).resolve().parents[1],stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                    encoding='utf8',creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                children.append(child)
                deadline=time.monotonic()+20
                while not ready.exists() and child.poll() is None and time.monotonic()<deadline:
                    time.sleep(.025)
                self.assertTrue(ready.exists())
                self.assertIsNone(child.poll())
            return original(db,kind,**kwargs)
        try:
            with patch.object(self.store,'event',side_effect=event):
                self.store.request_resume('A',self.sessions['A'],self.directories['A'],
                                          instruction='继续本协作',idempotency_key='race')
        finally:
            for child in children:
                stdout,stderr=child.communicate(timeout=45)
        self.assertEqual(len(children),1)
        self.assertEqual(children[0].returncode,0,stderr)
        self.assertEqual(stdout.strip(),'0 0')
        with self.store.transaction() as db:
            self.assertFalse(db.execute('SELECT 1 FROM attempts').fetchone())
            self.assertTrue(self.store._recovery_gate(db,member='B',task_id='job'))

    def test_PAUSE05_paused_control_window_cannot_start_business(self):
        self.store.request_pause('A',self.sessions['A'],self.directories['A'],reason='用户暂停',idempotency_key='stop')
        self.store.assign('new','暂停期间登记','A',['a/'])
        self.assertEqual(self.store.task('new')['status'],'pending')
        with self.store.transaction() as db:
            for action in ('read','reconcile','save','record'):
                self.assertFalse(self.store._recovery_gate(db,member='A',action=action))
            for action in ('business','auxiliary','patch_application','review_recovery'):
                self.assertTrue(self.store._recovery_gate(db,member='A',action=action))
        self.assertEqual(diagnose(self.store.state_root,'test')['pair']['status'],'paused')

    def test_PAUSE13_disabled_transport_does_not_forget_missing_source(self):
        member=self.store.member('B')
        observer=_MemberObserver(self.store,member_id='B')
        folder=self.home/'sessions'
        folder.mkdir(exist_ok=True)
        missing=folder/'missing.jsonl'
        with patch('scripts.pair_control_events.AppServer') as client:
            client.return_value.validate.return_value={'id':member['session_uuid'],'cwd':member['cwd'],'path':str(missing)}
            self.assertFalse(observer.poll()['observed'])
            self.assertTrue(observer.poll()['new_work_gated'])
            self.assertEqual(client.call_count,1)
        self.assertFalse(missing.exists())
        with self.store.transaction() as db:
            self.assertTrue(self.store._recovery_gate(db,member='B'))

    def test_STATE04_rollback_between_retry_and_control_gate(self):
        observer=_MemberObserver(self.store,member_id='A')
        member=self.store.member('A')
        with self.store.transaction() as db:
            db.execute("""CREATE TRIGGER fail_gap BEFORE INSERT ON pair_settings
                        WHEN NEW.key='control_observer:A' BEGIN SELECT RAISE(ABORT,'fault'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError,'fault'):
            observer._gap(member,'test','failed',retry=True)
        reopened=Store('test',home=self.home)
        self.assertFalse(reopened.setting(observer.retry_key))
        self.assertFalse(reopened.setting(observer.state_key))

    def test_WATCH03_stale_retry_not_inherited_by_new_binding(self):
        observer=_MemberObserver(self.store,member_id='B')
        member=self.store.member('B')
        self.store.setting(observer.retry_key,dict(session=member['session_uuid'],binding_version=member['binding_version']-1,
                                                   attempts=3,next_attempt=time.time()+3600))
        with patch('scripts.pair_control_events.AppServer',side_effect=OSError('current binding failed')) as cli:
            self.assertTrue(observer.poll()['new_work_gated'])
            cli.assert_called_once()
        retry=self.store.setting(observer.retry_key)
        self.assertEqual(retry['binding_version'],member['binding_version'])
        self.assertEqual(retry['attempts'],0)


class LoadedTests(unittest.TestCase):
    setUp=test_core.CoreTests.setUp
    tearDown=test_core.CoreTests.tearDown

    def test_APPLY04_verified_modules_and_invalid_selection(self):
        record_loaded_runtime(self.store)
        loaded=self.store.setting('runtime_loaded_v14')
        self.assertEqual((loaded['schema'],loaded['integrity'],loaded['process']['state']),(14,'ok','alive'))
        self.assertIn('scripts/pair_runtime_apply.py',loaded['modules'])
        self.store.setting(SELECTION,dict(root=loaded['root'],manifest_digest='0'*64,application='wrong'))
        with self.assertRaisesRegex(PairError,'differs'):
            record_loaded_runtime(self.store)
        self.assertEqual(self.store.setting('runtime_loaded_v14'),loaded)

    def test_MIG03_busy_legacy_state_rejects_old_schema_writer_lock(self):
        from tests.test_rc_boundaries import RecoveryTests
        legacy=RecoveryTests.legacy(self)
        before=legacy.path.read_bytes()
        with FileLock(legacy.daemon_lock):
            with self.assertRaisesRegex(PairError,'Lock held'):
                Store('old',home=self.home)
        self.assertEqual(before,legacy.path.read_bytes())


class InterruptedTests(unittest.TestCase):
    setUp=test_aborted_turn_receipts.AbortedReconcileTests.setUp
    reconcile=test_aborted_turn_receipts.AbortedReconcileTests.reconcile

    def test_TURN01_identity_change_just_before_write(self):
        original=pair_review_runtime.settle_permissions
        def switch(*args,**kwargs):
            with self.f.store.transaction() as db:
                db.execute("UPDATE review_stages SET execution_id='other' WHERE id=?",(self.f.stage['id'],))
            return original(*args,**kwargs)
        with patch.object(pair_review_runtime,'settle_permissions',side_effect=switch):
            with self.assertRaisesRegex(PairError,'Stale'):
                self.reconcile()
        self.assertEqual(self.f.permission_status(),'granted')
        self.assertFalse(self.f.events('managed_permission_execution_result'))
