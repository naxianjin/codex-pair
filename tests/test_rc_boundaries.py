"""RC1 离线边界复核。只在临时协作中注入前置状态和故障。"""
import json
from contextlib import closing
import unittest
from unittest.mock import patch
from scripts.pair_core import Store, PairError, Daemon
from scripts.pair_diagnostics import diagnose
from tests import test_core, test_recovery_v14, test_rc_offline, test_auxiliary_v14, test_aborted_turn_receipts
from tests import test_control_events_v14, test_handoff_balance, test_watchdog_v14
from scripts import pair_watchdog, pair_control_events
import sqlite3
import threading
import hashlib
import os
import subprocess
from tests.compatibility_fixture import register_cli_fixture
from tests import test_managed_review, test_final_receipt_settlement
from scripts.pair_producer import strict_display
from scripts.pair_transport import command_matches, command_receipt
from scripts.pair_review_receipts import receipt_items
from scripts.pair_producer import VerifiedProducer


class RecoveryTests(unittest.TestCase):
    setUp=test_core.CoreTests.setUp
    tearDown=test_core.CoreTests.tearDown
    actor=test_recovery_v14.RecoveryV14Tests.actor
    fixture=test_recovery_v14.RecoveryV14Tests.fixture
    queued=test_recovery_v14.RecoveryV14Tests.queued
    running=test_recovery_v14.RecoveryV14Tests.running
    enable=test_recovery_v14.RecoveryV14Tests.enable
    supersession_fixture=test_recovery_v14.RecoveryV14Tests.supersession_fixture

    def view(self):
        return diagnose(self.store.state_root,'test')

    def test_HISTORY01_recovery_pass_does_not_rewrite_history(self):
        req,_,claim,execution=self.running()
        def stages():
            with self.store.transaction() as db:
                return [tuple(r) for r in db.execute('SELECT * FROM review_stages ORDER BY id')]
        before=stages()
        self.store._recovery_evidence_adapter=test_recovery_v14.EvidenceFixture(
            execution_terminal=True,official_dual_receipts=True,contract_satisfied=True,
            files_unchanged=True,independent_review=True)
        result=self.store.finish_review_recovery(*self.actor(),req['id'],claim['token'],
            epoch=execution['epoch'],report={'verdict':'passed'})
        self.assertEqual(result['verdict'],'passed')
        self.assertEqual(before,stages())
        self.assertEqual(self.store.task('old-one')['status'],'needs_validation')

    def test_STATE02_expired_unknown_keeps_original_owner_and_epoch(self):
        req,_,claim,execution=self.running()
        self.store._recovery_evidence_adapter=test_recovery_v14.EvidenceFixture(execution_terminal=False)
        self.store.reconcile_review_recovery(*self.actor(),req['id'])
        with self.store.transaction() as db:
            db.execute("UPDATE recovery_requests SET expires_at=1 WHERE id=?",(req['id'],))
        with self.assertRaisesRegex(PairError,'Stale recovery execution'):
            self.store.finish_review_recovery(*self.actor(),req['id'],claim['token'],
                epoch=execution['epoch']-1,report={'verdict':'passed'})
        self.assertFalse(self.store.claim_review_recovery(*self.actor(),req['id'])['claimed'])
        with self.store.transaction() as db:
            row=self.store._recovery_request(db,req['id'])
            self.assertEqual((row['status'],row['execution_id']),('unknown',execution['execution_id']))

    def test_REC07_revoked_claim_cannot_begin_or_be_recovered(self):
        req,_=self.queued()
        claim=self.store.claim_review_recovery(*self.actor(),req['id'])
        self.store.revoke_review_recovery(*self.actor(),req['id'],reason='撤销测试')
        with self.assertRaises(PairError):
            self.store.begin_review_recovery(*self.actor(),req['id'],claim['token'])
        with self.assertRaises(PairError):
            self.store.recover_review_claim(*self.actor(),req['id'])
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM recovery_execution_attempts').fetchone()[0],0)

    def test_CLI04_changed_executable_preserves_pinned_execution(self):
        exe,_=register_cli_fixture(self.store,members=('A',))
        pinned=self.store.bind_cli_execution(*self.actor(),'old','a'*64,operation='new_delivery',turn_id='t')
        exe.write_bytes(b'changed fixture')
        with patch('scripts.pair_compatibility.subprocess.run',side_effect=AssertionError('unexpected launch')):
            self.store.refresh_cli_compatibility(*self.actor(),str(exe))
            result=self.store.inspect_cli_execution(*self.actor(),'old')
            self.assertEqual(result['execution'],{k:v for k,v in pinned.items() if k!='duplicate'})
            self.assertFalse(result['original_executable_unchanged'])
            self.assertFalse(result['new_cli_substituted'])
            self.assertFalse(result['replayed'])
            self.assertEqual(result['result'],'unknown')
            with self.assertRaises(PairError):
                self.store.bind_cli_execution(*self.actor(),'next','a'*64,operation='new_delivery')

    def test_CLI02_missing_relative_or_changed_binary_never_grants_operations(self):
        exe,_=register_cli_fixture(self.store,members=('A',))
        exe.write_bytes(b'not the original')
        for path in (str(exe),'codex.exe',str(self.root/'missing.exe')):
            with self.subTest(path=path),patch('scripts.pair_compatibility.subprocess.run',
                                               side_effect=AssertionError('unexpected launch')):
                record=self.store.refresh_cli_compatibility(*self.actor(),path)
                with self.store.transaction() as db:
                    for operation,cap in record['operations'].items():
                        self.assertFalse(cap['execution_authorized'])
                        self.assertTrue(self.store._cli_compatibility_gate(db,'A',operation))

    @unittest.skipUnless(os.name=='nt','Windows junction')
    def test_DATA02_candidate_junction_cannot_reach_outside(self):
        from scripts.pair_recovery import candidate_manifest
        real=self.root/'outside'
        real.mkdir()
        original=real/'file'
        original.write_bytes(b'unchanged')
        link=self.project/'jump'
        env=dict(os.environ,PAIR_LINK=str(link),PAIR_REAL=str(real))
        subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',
                        'New-Item -ItemType Junction -Path $env:PAIR_LINK -Target $env:PAIR_REAL -ErrorAction Stop | Out-Null'],
                       env=env,check=True,timeout=20)
        self.assertTrue(link.is_junction())
        try:
            manifest=[dict(path='jump/file',sha256=hashlib.sha256(b'unchanged').hexdigest())]
            with self.assertRaisesRegex(PairError,'Redirected candidate file'):
                candidate_manifest(str(self.project),manifest,['jump/'])
            self.assertEqual(original.read_bytes(),b'unchanged')
        finally:
            if link.is_junction():
                link.rmdir()

    def test_SUPER05_stale_replacement_keeps_history_and_no_token_replay(self):
        expected,coverage=self.supersession_fixture(whole_task=True)
        self.store.supersede_obligations(*self.actor(),'old','new-stage',expected,
            coverage=coverage,idempotency_key='replaced')
        with self.store.transaction() as db:
            history=tuple(db.execute('SELECT * FROM obligation_supersessions').fetchone())
            db.execute("UPDATE review_stages SET execution_id='different' WHERE id='new-stage'")
            self.assertFalse(self.store._task_obligation_satisfied(db,'old'))
        self.store.assign('consumer','consumer','A',['other/'],dependencies=['old'])
        self.store.schedule()
        self.assertEqual(self.store.task('consumer')['status'],'pending')
        with self.store.transaction() as db:
            self.assertEqual(tuple(db.execute('SELECT * FROM obligation_supersessions').fetchone()),history)
            self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE task_id='old' AND process_status<>'completed'").fetchone()[0],0)

    def test_DIAG03_cycle_evidence_survives_reopen(self):
        self.fixture()
        graph=self.view()['recovery_graph']
        for edge in [['task:repair','capacity:stage:B'],['capacity:stage:B','stage:stage-old-one'],
                     ['stage:stage-old-one','task:repair']]:
            self.assertIn(edge,graph['edges'])
        self.assertTrue(any('task:repair' in c for c in graph['components']))
        self.store=Store('test',home=self.home)
        self.assertEqual(graph,self.view()['recovery_graph'])

    def test_DIAG04_no_links_no_recovery_even_with_matching_titles(self):
        self.fixture()
        with self.store.transaction() as db:
            db.execute('DELETE FROM repair_links')
            db.execute("UPDATE tasks SET title='identical issue-one repair'")
        graph=self.view()['recovery_graph']
        self.assertFalse(graph['relations'])
        self.assertFalse(graph['components'])

    def test_CLAIM01_distinct_bound_sessions_compete(self):
        req,_=self.queued()
        def claim(n):
            member=('A','B')[n]
            return Store('test',home=self.home).claim_review_recovery(*self.actor(member),req['id'])
        winner,other=test_rc_offline.race(claim)
        self.assertIn('binding changed',other)
        self.assertTrue(winner['claimed'])
        self.assertEqual(self.store.recover_review_claim(*self.actor(),req['id'])['token'],winner['token'])

    def test_DATA04_one_grant_then_revoke(self):
        proposal=self.fixture()
        with self.store.transaction() as db:
            for key in ('old-one','old-two'):
                db.execute("UPDATE tasks SET report_to='B' WHERE id=?",(key,))
                db.execute("INSERT INTO deliveries VALUES(?,?,?,'[]',?,1)",('delivery:'+key,key,key,key*8))
        proposal['required_deliveries']=['delivery:old-one']
        proposal['blocker_snapshot_digest']=self.view_for_repair()
        req=self.store.propose_review_recovery(*self.actor(),proposal,idempotency_key='read')
        self.store.authorize_review_recovery(*self.actor(),req['id'],req['digest'],basis='仅读第一份')
        for key in ('old-one','old-two'):
            with self.assertRaisesRegex(PairError,'access denied'):
                self.store.read_delivery(*self.actor(),'delivery:'+key)
        self.store.grant_recovery_delivery_access(*self.actor(),req['id'],'delivery:old-one','old-one'*8)
        self.assertEqual(self.store.read_delivery(*self.actor(),'delivery:old-one')['text'],'old-one')
        with self.assertRaisesRegex(PairError,'outside scope'):
            self.store.grant_recovery_delivery_access(*self.actor(),req['id'],'delivery:old-two','old-two'*8)
        with self.assertRaisesRegex(PairError,'access denied'):
            self.store.read_delivery(*self.actor(),'delivery:old-two')
        self.store.revoke_review_recovery(*self.actor(),req['id'],reason='结束阅读')
        with self.assertRaisesRegex(PairError,'access denied'):
            self.store.read_delivery(*self.actor(),'delivery:old-one')

    def view_for_repair(self):
        return diagnose(self.store.state_root,'test',task_id='repair')['state_digest']

    def test_EXEC01_running_channel_rejects_second(self):
        first,proposal,_,execution=self.running()
        proposal['blocker_snapshot_digest']=self.view_for_repair()
        proposal['purpose']='独立的第二次请求'
        try:
            second=self.store.propose_review_recovery(*self.actor(),proposal,idempotency_key='second')
        except PairError as err:
            self.assertRegex(str(err),'active|occupied|already|duplicate|queued')
        else:
            self.assertNotEqual(second['id'],first['id'])
            self.store.authorize_review_recovery(*self.actor(),second['id'],second['digest'],basis='排队')
            self.store.read_review_recovery(*self.actor(),second['id'])
            self.assertFalse(self.store.claim_review_recovery(*self.actor(),second['id'])['claimed'])
        with self.store.transaction() as db:
            row=self.store._recovery_request(db,first['id'])
            self.assertEqual(row['status'],'running')
            self.assertEqual(row['execution_id'],execution['execution_id'])

    def test_SUPER03_racing_settlements_release_once(self):
        expected,coverage=self.supersession_fixture(whole_task=True)
        def settle(n):
            return self.store.supersede_obligations(*self.actor(),'old','new-stage',expected,
                coverage=coverage,idempotency_key='same')
        results=test_rc_offline.race(settle)
        self.assertEqual(sorted(bool(r.get('duplicate')) for r in results),[False,True])
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM obligation_supersessions').fetchone()[0],1)
            self.assertEqual(self.store._task_backlog_ids(db,'B'),[])
            self.assertEqual(self.store._stage_backlog_ids(db,'B'),[])
            self.assertEqual(db.execute("SELECT evidence FROM review_stages WHERE id='old-stage'").fetchone()[0],'{}')

    def test_SUPER02_unknown_holds_both_counts(self):
        expected,coverage=self.supersession_fixture(whole_task=True)
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET delivery_status='unknown' WHERE task_id='old'")
        with self.assertRaises(PairError):
            self.store.supersede_obligations(*self.actor(),'old','new-stage',expected,
                coverage=coverage,idempotency_key='unknown')
        with self.store.transaction() as db:
            self.assertEqual(self.store._task_backlog_ids(db,'B'),['old'])
            self.assertEqual(self.store._stage_backlog_ids(db,'B'),['old-stage'])

    def test_ASSIGN01_abort_after_registration(self):
        self.store.setting('review_required',True)
        with patch.object(self.store,'_send',side_effect=RuntimeError('failure at enqueue')):
            with self.assertRaisesRegex(RuntimeError,'failure at enqueue'):
                self.store.assign('job','job','B',['file'],resources=['device'],acceptance=['ready'],
                    required_checks=[dict(name='unit',command='verify')])
        with self.store.transaction() as db:
            for table in ('tasks','messages','resource_locks','dependencies'):
                self.assertEqual(db.execute('SELECT count(*) FROM '+table).fetchone()[0],0)

    def test_TREE01_shared_workspace_lists_owner(self):
        with self.store.transaction() as db:
            for member in ('A','B'):
                proof=json.loads(self.store._member(db,member)['proof'])
                proof['git']={'path':str(self.project)}
                db.execute('UPDATE members SET proof=? WHERE id=?',(json.dumps(proof),member))
        self.store.assign('owner','原任务','A',['left/'])
        self.store.assign('other','另一目录','B',['right/'])
        self.assertEqual(self.store.task('other')['status'],'pending')
        reasons=next(t for t in self.view()['tasks'] if t['id']=='other')['admission']['B']
        self.assertIn(['owner'],[r['objects'] for r in reasons if r['code']=='WORKSPACE_OCCUPIED'])

    def prepare_boundary(self):
        self.store.assign('one','工作','B',['file'],resources=['device'])
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET delivery_status='accepted',remote_status='completed',process_status='completed'")
            db.execute("UPDATE tasks SET status='blocked'")
        self.store.assign('dependent','后续','A',['other'],dependencies=['one'])

    def release(self):
        return self.store.release_task_boundary(*self.actor('B'),'one','记录原工作和工具终态')

    def test_TREE02_release_resources_preserves_dependency(self):
        self.prepare_boundary()
        self.assertTrue(self.release()['saved'])
        self.store.schedule()
        task=self.store.task('one')
        self.assertEqual(task['status'],'handed_back')
        self.assertEqual(task['result'],'记录原工作和工具终态')
        self.assertEqual(self.store.task('dependent')['status'],'pending')
        self.assertFalse(self.view()['resources'])

    def test_TREE03_approval_blocks_release(self):
        self.prepare_boundary()
        with self.store.transaction() as db:
            db.execute("""INSERT INTO approval_requests(id,member,task_id,review_message,event,digest,status,expires,created,updated)
                SELECT 'approval','B','one',id,'{}','digest','pending',9999999999,1,1 FROM messages WHERE task_id='one'""")
        for state in ('pending','allowed','granted','unknown'):
            with self.store.transaction() as db:
                db.execute('UPDATE approval_requests SET status=?',(state,))
            with self.assertRaisesRegex(PairError,'approval unresolved'):
                self.release()
            self.assertEqual(self.store.task('one')['status'],'blocked')
            self.assertEqual(self.view()['resources'][0]['task_id'],'one')

    def test_TREE05_duplicate_release_never_unlocks_next_owner(self):
        self.prepare_boundary()
        self.release()
        self.store.assign('next','接手','A',['next'],resources=['device'])
        with self.assertRaisesRegex(PairError,'Active owned'):
            self.release()
        self.assertEqual(self.view()['resources'][0]['task_id'],'next')
        self.assertEqual(self.store.task('one')['status'],'handed_back')

    def test_TREE08_racing_release_and_resource_assignment(self):
        self.prepare_boundary()
        results=test_rc_offline.race(lambda n:self.release() if n==0 else
            self.store.assign('next','接手','A',['next'],resources=['device']))
        self.assertTrue(all(isinstance(r,dict) for r in results),results)
        self.store.schedule()
        self.assertEqual(self.store.task('next')['status'],'active')
        self.assertEqual([r['task_id'] for r in self.view()['resources']],['next'])
        with self.assertRaises(PairError):
            self.release()
        self.assertEqual(self.view()['resources'][0]['task_id'],'next')

    def test_PAUSE10_concurrent_resume_and_restart(self):
        self.store.control('paused')
        def resume(n):
            return self.store.request_resume(*self.actor(('A','B')[n]),instruction='继续本协作',idempotency_key='resume-'+str(n))
        requests=test_rc_offline.race(resume)
        self.assertEqual(requests[0]['id'],requests[1]['id'])
        self.store=Store('test',home=self.home)
        self.assertEqual(resume(0)['id'],requests[0]['id'])
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM control_requests WHERE kind='resume'").fetchone()[0],1)
            self.assertEqual(self.store._coordinator(db),'A')
            self.assertTrue(self.store._recovery_gate(db))

    def test_PAUSE23_abort_resume_transaction_then_retry(self):
        self.store.assign('work','任务','B',['src/'])
        def request():
            return self.store.request_resume(*self.actor(),instruction='继续本协作',idempotency_key='resume')
        with self.store.transaction() as db:
            db.execute("""CREATE TRIGGER fail_resume AFTER INSERT ON control_requests
                         WHEN NEW.kind='resume' BEGIN SELECT RAISE(ABORT,'inject'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError,'inject'):
            request()
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0],'running')
            self.assertEqual(db.execute("SELECT count(*) FROM control_requests WHERE kind='resume'").fetchone()[0],0)
            db.execute('DROP TRIGGER fail_resume')
        rid=request()['id']
        self.store=Store('test',home=self.home)
        self.assertEqual(request()['id'],rid)
        transport=test_core.FakeTransport(self.store)
        self.assertFalse(Daemon(self.store,transport).dispatch_one())
        self.assertFalse(transport.calls)
        self.assertEqual(self.store.task('work')['status'],'active')

    def test_POLICY02_resume_cannot_enable_later_disabled_policy(self):
        from tests.recovery_fixture import resume_for_test
        policy=self.enable('transport')
        self.store.control('paused')
        self.store.recovery_policy(*self.actor(),'transport',enabled=False,basis='明确关闭传输恢复',
                                   expected_version=policy['version'])
        resume_for_test(self.store)
        self.store=Store('test',home=self.home)
        self.store.schedule()
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT enabled FROM recovery_policies WHERE domain='transport'").fetchone()[0],0)
            self.assertFalse(self.store._recovery_policy_valid(db,'transport'))

    def test_WATCH04_preflight_retry_then_unknown_reopens_same_id(self):
        from scripts.pair_transport import TransportError,DeliveryUnknown
        msg=self.store.send('A','B','验证同一消息')
        transport=test_core.FakeTransport(self.store,TransportError('not started',retryable=True))
        daemon=Daemon(self.store,transport,max_attempts=3)
        self.assertTrue(daemon.dispatch_one())
        with self.store.transaction() as db:
            db.execute('UPDATE messages SET next_attempt=0')
        transport.error=DeliveryUnknown('after write')
        self.assertTrue(daemon.dispatch_one())
        self.assertEqual([m['id'] for actor,m in transport.calls],[msg['id']]*2)
        self.store=Store('test',home=self.home)
        transport=test_core.FakeTransport(self.store)
        daemon=Daemon(self.store,transport)
        self.assertFalse(daemon.dispatch_one())
        transport.observation={'turn_id':'same','remote_status':'completed'}
        daemon.reconcile()
        self.assertEqual(self.store.message(msg['id'])['turn_id'],'same')
        self.assertFalse(daemon.dispatch_one())
        self.assertFalse(transport.calls)

    def legacy(self,busy=False):
        # 通过旧版的真实迁移链建库，在 schema 13 边界停下。
        from scripts.pair_core import SCHEMA
        class Legacy(Store):
            def _upgrade_next(self,db):
                if db.execute('PRAGMA user_version').fetchone()[0]!=13:
                    raise AssertionError('expected schema 13')
        old=Legacy('old',home=self.home,create=True)
        old.directory.mkdir(parents=True)
        with closing(sqlite3.connect(old.path)) as db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO collaborations(id,project,base_commit,status,created) VALUES('old',?,?,'paused',1)",
                       (str(self.project),'a'*40))
            for key in ('A','B'):
                member=self.store.member(key)
                db.execute("INSERT INTO members VALUES(?,?,?,?,?,?,?)",
                           (key,self.sessions[key],self.directories[key],'queue',0,member['proof'],0))
            db.execute("""INSERT INTO messages(id,sender,recipient,kind,body,dedupe_key,fingerprint,delivery_status,
                          remote_status,remote_result,created,updated) VALUES(
                          'old','A','B','note','历史','old','hash','accepted','completed',?,0,0)""",
                       (json.dumps({'workspace_busy':False}),))
            db.commit()
        old=Legacy('old',home=self.home)
        if busy:
            with closing(sqlite3.connect(old.path)) as db:
                db.execute('UPDATE messages SET remote_result=?',(json.dumps({'workspace_busy':True}),))
                db.commit()
        return old

    def test_MIG03_busy_workspace_blocks_upgrade(self):
        old=self.legacy(busy=True)
        state=diagnose(old.state_root,'old')
        self.assertEqual(state['schema'],13)
        self.assertEqual([r['id'] for r in state['unresolved_executions']],['old'])
        before=old.path.read_bytes()
        with self.assertRaisesRegex(PairError,'Legacy delivery unresolved'):
            Store('old',home=self.home)
        self.assertEqual(before,old.path.read_bytes())
        self.assertEqual(list(old.directory.glob('schema-v13-*.backup.sqlite3')),[])
        with closing(sqlite3.connect(old.path)) as db:
            db.execute('UPDATE messages SET remote_result=?',(json.dumps({'workspace_busy':False}),))
            db.commit()
        Store('old',home=self.home)
        self.assertEqual(diagnose(old.state_root,'old')['schema'],14)

    def test_MIG03_clear_workspace_preserves_history(self):
        old=self.legacy()
        with closing(sqlite3.connect(old.path)) as db:
            runtime=list(db.execute('SELECT * FROM reviewer_runtime'))
        upgraded=Store('old',home=self.home)
        self.assertEqual(upgraded.message('old')['body'],'历史')
        self.assertEqual(upgraded.member('A')['session_uuid'],self.sessions['A'])
        with upgraded.transaction() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],14)
            self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM reviewer_runtime')],runtime)
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')

    def test_RO01_schema13_under_read_guard(self):
        from scripts import pair
        old=self.legacy()
        before=old.path.read_bytes()
        with patch.object(Store,'__init__',side_effect=AssertionError('must not initialize')):
            for name in ('diagnose-blockers','doctor'):
                for key,version in [('old',13),('test',14)]:
                    args=pair.build_parser().parse_args([name,'--state-root',str(old.state_root),'--pair',key])
                    self.assertEqual(pair.execute(args)['schema'],version)
            with closing(sqlite3.connect(old.path,timeout=1)) as writer:
                writer.execute('BEGIN EXCLUSIVE')
                try:
                    with self.assertRaises((OSError,ValueError,sqlite3.Error)):
                        diagnose(old.state_root,'old')
                finally:
                    writer.rollback()
        self.assertEqual(before,old.path.read_bytes())

    def test_RO02_snapshot_does_not_dispatch_or_mutate(self):
        self.store.assign('base','依赖','B',['base/'])
        self.store.assign('other','下游','A',['other/'],dependencies=['base'])
        def run(n):
            if n:
                self.store.schedule()
                return
            return self.view()
        def guarded(n):
            if n:
                return run(n)
            try:
                return run(n)
            except (ValueError,OSError,sqlite3.OperationalError):
                return None
        state,scheduled=test_rc_offline.race(guarded)
        self.assertIsNone(scheduled)
        if state is None:
            state=self.view()
        self.assertTrue(state['read_only'])
        self.assertFalse(state['runtime_observed'])
        self.assertEqual(state['freshness'],'database_snapshot_only')
        self.assertEqual(self.store.task('other')['status'],'pending')
        self.assertEqual(len(self.store.status()['messages']),1)

    def test_S23_planned_order_rechecked_at_assignment(self):
        from scripts.pair_balance import plan_work
        units=[dict(id='first',allow=['a/'],effort=5),dict(id='next',allow=['b/'],effort=3,depends_on=['first'])]
        self.assertEqual(plan_work(dict(units=units))['batches'],[['first'],['next']])
        for unit in units:
            self.store.assign(unit['id'],unit['id'],'B',unit['allow'],dependencies=unit.get('depends_on',[]))
        self.assertEqual(self.store.task('next')['status'],'pending')
        transport=test_core.FakeTransport(self.store)
        self.assertTrue(Daemon(self.store,transport).dispatch_one())
        self.assertEqual(transport.calls[0][1]['task_id'],'first')

    def test_S03_single_writer_on_shared_resource(self):
        def register(n):
            return self.store.assign('job'+str(n),'写公共接口',('A','B')[n],[str(n)+'.py'],resources=['public-api'])
        results=test_rc_offline.race(register)
        self.assertTrue(all(isinstance(r,dict) for r in results))
        self.store.schedule()
        state=self.view()
        self.assertEqual(sorted(t['status'] for t in state['tasks']),['active','pending'])
        self.assertEqual([t['id'] for t in state['tasks'] if t['status']=='active'],
                         [r['task_id'] for r in state['resources']])


class AuxiliaryTests(unittest.TestCase):
    setUp=test_auxiliary_v14.AuxiliaryTests.setUp
    tearDown=test_core.CoreTests.tearDown
    actor=test_auxiliary_v14.AuxiliaryTests.actor
    candidate=test_auxiliary_v14.AuxiliaryTests.candidate
    queue=test_auxiliary_v14.AuxiliaryTests.queue
    reserve=test_auxiliary_v14.AuxiliaryTests.reserve
    start_fixture=test_auxiliary_v14.AuxiliaryTests.start_fixture
    end_fixture=test_auxiliary_v14.AuxiliaryTests.end_fixture

    def test_POOL04_four_parents_yield_only_after_terminal_then_resume(self):
        self.store.auxiliary_policy(*self.actor(),concurrency=4,reason='四席离线验证')
        candidate=self.candidate()
        parents={}
        for i in range(4):
            key='parent'+str(i)
            self.queue(key,candidate=candidate)
            parents[key]=self.reserve(key)
            self.start_fixture(parents[key])
        for key,ticket in parents.items():
            self.queue('sub-'+key,candidate=candidate,parent_task=key,role='validation')
            with self.assertRaisesRegex(PairError,'Parent execution unresolved'):
                self.store.wait_auxiliary(*self.actor(),key,['sub-'+key],'未结束')
        self.assertEqual(self.store.auxiliary_status(*self.actor())['active_slots'],4)
        for key,ticket in parents.items():
            self.end_fixture(ticket)
            self.store.wait_auxiliary(*self.actor(),key,['sub-'+key],'等候子项')
        self.assertEqual(self.store.auxiliary_status(*self.actor())['active_slots'],0)
        for key in parents:
            child=self.reserve('sub-'+key)
            self.start_fixture(child)
            self.end_fixture(child)
        for key,ticket in parents.items():
            again=self.reserve(key)
            self.assertNotEqual(ticket['execution_id'],again['execution_id'])
            self.start_fixture(again)
            self.end_fixture(again)
        state=self.store.auxiliary_status(*self.actor())
        self.assertEqual(state['audits'][0]['charged'],12)
        self.assertEqual(state['active_slots'],0)

    def test_POOL02_simultaneous_reservations_for_one_child(self):
        candidate=self.queue('parent')
        self.queue('child',candidate=candidate,parent_task='parent',role='validation')
        results=test_rc_offline.race(lambda i:self.reserve('child'))
        self.assertEqual(sum(isinstance(r,dict) for r in results),1)
        state=self.store.auxiliary_status(*self.actor())
        self.assertEqual((state['active_slots'],state['audits'][0]['reserved']),(1,1))

    def test_POOL01_compete_for_last_slot_unknown_survives_restart(self):
        self.store.auxiliary_policy(*self.actor(),concurrency=1,reason='仅一个测试名额')
        candidate=self.queue('first')
        self.queue('second',candidate=candidate)
        results=test_rc_offline.race(lambda i:self.reserve(('first','second')[i]))
        self.assertEqual(sum(isinstance(r,dict) for r in results),1)
        ticket=next(r for r in results if isinstance(r,dict))
        self.store.auxiliary_unknown(*self.actor(),ticket['execution_id'],ticket['lease'],'回执丢失')
        self.store=Store('test',home=self.home)
        state=self.store.auxiliary_status(*self.actor())
        self.assertEqual(state['active_slots'],1)
        self.assertEqual(state['audits'][0]['reserved'],1)
        self.assertEqual(len(self.store.visible_members()),2)

    def test_BUDGET02_reopen_after_start_and_duplicate_turn(self):
        self.queue()
        ticket=self.reserve()
        self.start_fixture(ticket)
        self.store=Store('test',home=self.home)
        with self.store.transaction() as db:
            row=self.store._auxiliary_execution(db,ticket['execution_id'],ticket['lease'])
            self.store._record_auxiliary_turn(db,row['id'],ticket['lease'],row['turn_id'])
        self.end_fixture(ticket)
        self.store=Store('test',home=self.home)
        state=self.store.auxiliary_status(*self.actor())
        self.assertEqual(state['active_slots'],0)
        self.assertEqual((state['audits'][0]['charged'],state['audits'][0]['reserved']),(1,0))


class InterruptedTests(unittest.TestCase):
    setUp=test_aborted_turn_receipts.AbortedReconcileTests.setUp
    reconcile=test_aborted_turn_receipts.AbortedReconcileTests.reconcile
    reconcile_turns=test_aborted_turn_receipts.AbortedReconcileTests.reconcile_turns

    def test_TURN02_wrong_types_do_not_change_permission(self):
        for value in (None,'',False,[],{},123,'other'):
            before=self.f.store.path.read_bytes()
            with self.subTest(value=value),self.assertRaisesRegex(PairError,'identity mismatch'):
                self.reconcile_turns([dict(self.f.full,threadId=value)])
            self.assertEqual(before,self.f.store.path.read_bytes())
            self.assertEqual(self.f.permission_status(),'granted')

    def test_TURN03_late_conflicting_page_both_orders(self):
        for bad in (dict(self.f.full,completedAt=789),dict(self.f.full,status='completed')):
            for data in ([bad,self.f.full],[self.f.full,bad]):
                before=self.f.store.path.read_bytes()
                with self.assertRaisesRegex(PairError,'Ambiguous reconciliation turn'):
                    self.reconcile_turns(iter(data))
                self.assertEqual(before,self.f.store.path.read_bytes())

    def test_TURN07_nonzero_aborted_never_approves_business(self):
        rows=[json.loads(line) for line in self.path.read_text(encoding='utf8').splitlines()]
        for row in rows:
            if row['payload'].get('item',{}).get('type')=='CommandExecution':
                row['payload']['item'].update(exit_code=7,status='failed')
        self.path.write_text(''.join(json.dumps(row)+'\n' for row in rows),encoding='utf8')
        self.f.full['items'][0].update(exit_code=7,status='failed')
        result=self.reconcile()
        self.assertFalse(result['work_approved'])
        self.assertEqual(self.f.permission_status(),'failed')

    def test_TURN06_time_disagreement_ignores_other_success_fields(self):
        self.f.full['completedAt']=122
        result=self.reconcile()
        self.assertFalse(result['work_approved'])
        self.assertEqual(self.f.permission_status(),'unknown')

    def test_TURN01_wrong_cwd_cannot_settle_interrupted_execution(self):
        self.f.full['items'][0]['cwd']=str(self.f.home)
        result=self.reconcile()
        self.assertFalse(result['work_approved'])
        self.assertEqual(self.f.permission_status(),'unknown')


class ControlTests(unittest.TestCase):
    setUp=test_core.CoreTests.setUp
    tearDown=test_core.CoreTests.tearDown
    source=test_control_events_v14.ControlEventsV14Tests.source
    line=staticmethod(test_control_events_v14.ControlEventsV14Tests.line)
    aborted=staticmethod(test_control_events_v14.ControlEventsV14Tests.aborted)
    append=test_control_events_v14.ControlEventsV14Tests.append
    finish=test_handoff_balance.HandoffTests.finish
    acknowledge=test_handoff_balance.HandoffTests.acknowledge
    close_result=test_handoff_balance.HandoffTests.close_result

    def test_PAUSE12_interruption_and_cursor_commit_together(self):
        member,path,observer=self.source()
        observer._read_member(member,path)
        initial=path.stat().st_size
        self.append(path,self.aborted())
        with self.store.transaction() as db:
            db.execute("""CREATE TRIGGER fault AFTER INSERT ON control_requests
                          BEGIN SELECT RAISE(ABORT,'control fault'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError,'control fault'):
            observer._read_member(member,path)
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT position FROM control_event_cursors').fetchone()[0],initial)
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0],'running')
            db.execute('DROP TRIGGER fault')
        self.store=Store('test',home=self.home)
        observer=pair_control_events._MemberObserver(self.store,member_id='A')
        observer._read_member(member,path)
        observer._read_member(member,path)
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM control_requests').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0],'paused')
            self.assertEqual(db.execute('SELECT position FROM control_event_cursors').fetchone()[0],path.stat().st_size)

    def test_FLOW01_reopen_after_completion_preserves_one_pending_plan(self):
        self.store.setting('window_flow',{'goal':'原目标'})
        self.store.assign('first','第一项','B',['src/'])
        self.finish('first')
        self.store=Store('test',home=self.home)
        self.close_result('first')
        for _ in range(3):
            self.store=Store('test',home=self.home)
            self.store.schedule()
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE kind='result'").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM tasks WHERE task_kind='planning'").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE task_id LIKE 'pair-plan-%'").fetchone()[0],1)

    def test_BLOCK03_one_concurrent_attempt_then_unknown(self):
        def start(n):
            with self.store.transaction() as db:
                return self.store._start_recovery_attempt(db,'coordination','issue','same',{'worker':n})
        results=test_rc_offline.race(start)
        self.assertEqual(sorted(r['started'] for r in results),[False,True])
        with self.store.transaction() as db:
            self.store._finish_recovery_attempt(db,'coordination','issue','same','unknown',{})
        self.store=Store('test',home=self.home)
        self.assertFalse(start(3)['started'])
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM recovery_attempts').fetchone()[0],1)

    def test_COUNT01_all_domains_reopen_at_limits(self):
        for kind,limit in [('coordination',3),('bridge_restart',3),('product_repair',2),
                           ('approval_failure',2),('auxiliary_start',64)]:
            with self.subTest(kind=kind):
                for i in range(limit):
                    with self.store.transaction() as db:
                        self.store._start_recovery_attempt(db,kind,'root',str(i),{},now=1000+i)
                        self.store._finish_recovery_attempt(db,kind,'root',str(i),'unknown',{})
                self.store=Store('test',home=self.home)
                with self.store.transaction() as db:
                    first=self.store._start_recovery_attempt(db,kind,'root','0',{},now=1100)
                    self.assertFalse(first['started'])
                    self.assertEqual(first['state'],'unknown')
                    self.assertEqual(db.execute('SELECT count(*) FROM recovery_attempts WHERE kind=?',(kind,)).fetchone()[0],limit)
                    with self.assertRaisesRegex(PairError,'budget exhausted'):
                        self.store._start_recovery_attempt(db,kind,'root','overflow',{},now=1100)

    def test_BLOCK04_readonly_calls_do_not_consume_budget(self):
        for _ in range(3):
            diagnose(self.store.state_root,'test')
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM recovery_attempts').fetchone()[0],0)

    def test_S22_delivery_and_digest_shared_with_coordinator(self):
        self.store.assign('base','交付','B',['base/'])
        self.finish('base')
        self.assertEqual(self.store.read_delivery('A',self.sessions['A'],self.directories['A'],
                                                  'delivery:base')['text'],'具体交付与证据引用')
        self.acknowledge('A','delivery:base')
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM record_acks WHERE member='A'").fetchone()[0],1)


class WatchTests(unittest.TestCase):
    setUp=test_watchdog_v14.WatchdogTests.setUp
    tearDown=test_core.CoreTests.tearDown
    status=test_watchdog_v14.WatchdogTests.status
    configure=test_watchdog_v14.WatchdogTests.configure
    tick=test_watchdog_v14.WatchdogTests.tick
    attempts=test_watchdog_v14.WatchdogTests.attempts
    launch_success=test_watchdog_v14.WatchdogTests.launch_success

    def test_WATCH02_self_exit_is_not_an_explicit_stop(self):
        self.configure()
        event=threading.Event()
        event.set()
        with patch('scripts.pair_windows.bridge') as launch:
            self.assertTrue(pair_watchdog.watchdog_loop(self.store,self.cli,stop_event=event)['recovery_intent_preserved'])
            launch.assert_not_called()
        self.assertTrue(self.store.setting(pair_watchdog.SETTING)['enabled'])
        self.assertEqual(self.attempts(),0)
        pair_watchdog.disable_watchdog(self.store,reason='明确停止')
        self.store=Store('test',home=self.home)
        self.assertEqual(pair_watchdog.watchdog_loop(self.store,self.cli)['state'],'disabled')

    def test_WATCH03_revoked_during_backoff(self):
        self.configure()
        self.assertEqual(self.tick(1000)[0]['state'],'backoff')
        self.store.recovery_policy('A',self.sessions['A'],self.directories['A'],'transport',
                                   enabled=False,expected_version=2,basis='撤销本轮恢复')
        result,calls=self.tick(1005)
        self.assertEqual(calls,0)
        self.assertEqual(self.attempts(),0)
        self.assertEqual(result['state'],'blocked')
        self.assertEqual(result['reason'],'transport_policy_unavailable')
        self.assertEqual(self.tick(1010)[1],0)
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM recovery_outbox WHERE id LIKE 'watchdog-blocked:%'").fetchone()[0],1)

    def test_WATCH01_lock_held_then_process_exits(self):
        self.configure()
        _,calls=self.tick(1000,observation=self.original,locked=True)
        self.assertEqual(calls,0)
        self.assertEqual(self.attempts(),0)
        self.assertEqual(self.tick(1001)[0]['state'],'backoff')
        self.assertEqual(self.tick(1006,self.launch_success)[1],1)
        self.assertEqual(self.attempts(),1)

class ManagedTests(unittest.TestCase):
    setUp=test_managed_review.ManagedReviewTests.setUp
    tearDown=test_core.CoreTests.tearDown
    actor=test_managed_review.ManagedReviewTests.actor
    request=test_managed_review.ManagedReviewTests.request
    allow=test_managed_review.ManagedReviewTests.allow

    def test_PAUSE06_consumed_grant_survives_pause_without_reissue(self):
        req=self.request()
        self.allow(req)
        self.store.managed_approval_result(req['id'])
        self.store.control('paused')
        with self.store.transaction() as db:
            row=db.execute('SELECT status FROM managed_permissions WHERE id=?',(req['id'],)).fetchone()
            self.assertIn(row[0],('granted','unknown'))
        self.assertNotEqual(self.store.managed_approval_result(req['id'])['status'],'allowed')

    def test_CTL02_unsent_grant_is_not_consumable_after_pause(self):
        req=self.request()
        self.allow(req)
        self.store.control('paused')
        self.assertNotEqual(self.store.managed_approval_result(req['id'])['status'],'allowed')
        self.store=Store('test',home=self.home)
        self.assertNotEqual(self.store.managed_approval_result(req['id'])['status'],'allowed')

    def test_PAUSE07_consumption_races_pause(self):
        req=self.request()
        self.allow(req)
        def run(i):
            if i:
                self.store.control('paused')
                return 'paused'
            return self.store.managed_approval_result(req['id'])['status']
        decision,paused=test_rc_offline.race(run)
        self.assertEqual(paused,'paused')
        with self.store.transaction() as db:
            state=db.execute('SELECT status FROM managed_permissions WHERE id=?',(req['id'],)).fetchone()[0]
        if decision=='allowed':
            self.assertIn(state,('granted','unknown'))
        else:
            self.assertNotIn(state,('granted','success'))
        self.assertNotEqual(self.store.managed_approval_result(req['id'])['status'],'allowed')


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.case=test_final_receipt_settlement.FinalSettlementTests()
        self.case.setUp()
        self.addCleanup(self.case.tearDown)
        self.addCleanup(self.case.doCleanups)

    def test_PAUSE16_no_public_receipt_access_during_pause(self):
        from scripts.pair_review_receipts import read_receipts
        f=self.case
        f.rollout([f.item])
        f.store.control('paused')
        with self.assertRaisesRegex(ValueError,'Stale receipt'):
            read_receipts(f.store.directory,f.controller._receipt_binding(f.stage),
                          observer_factory=lambda **kw:self.fail('public observer started'))

    def test_PAUSE16_stop_is_not_pause(self):
        f=self.case
        f.rollout([f.item])
        f.store.control('stopped')
        with self.assertRaisesRegex(ValueError,'Stale receipt'):
            f.finish()
        self.assertFalse(f.events('review_recorded'))

    def test_PAUSE16_changed_control_while_reading_cannot_commit(self):
        f=self.case
        f.rollout([f.item])
        f.store.control('paused')
        f.mutate=lambda:f.store.control('stopped')
        with self.assertRaisesRegex(ValueError,'Stale receipt'):
            f.finish()
        self.assertFalse(f.events('review_recorded'))
        self.assertFalse(f.events('managed_permission_execution_result'))

    def test_PAUSE16_malformed_report_cannot_pass(self):
        f=self.case
        f.rollout([f.item])
        f.store.control('paused')
        f.full['items']=[f.item,dict(f.message,phase='final_answer',text='{')]
        with self.assertRaises(ValueError):
            f.finish()
        self.assertFalse(f.events('review_recorded'))
        self.assertEqual(f.permission_status(),'success')

    def test_PAUSE16_old_execution_change_rejected(self):
        f=self.case
        f.rollout([f.item])
        f.store.control('paused')
        def mutate():
            with f.store.transaction() as db:
                db.execute("UPDATE review_stages SET execution_id='replacement' WHERE id=?",(f.stage['id'],))
        f.mutate=mutate
        with self.assertRaisesRegex(ValueError,'Stale receipt'):
            f.finish()
        self.assertFalse(f.events('review_recorded'))
        self.assertFalse(f.events('managed_permission_execution_result'))

    def test_EXEC06_malformed_report_preserves_original_receipt(self):
        f=self.case
        f.rollout([f.item])
        path=f.home/'sessions/final.jsonl'
        before=path.read_bytes()
        f.full['items']=[f.item,dict(f.message,phase='final_answer',text='{')]
        with self.assertRaises(ValueError):
            f.finish()
        self.assertFalse(f.events('review_recorded'))
        self.assertEqual(before,path.read_bytes())
        with f.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM managed_permissions').fetchone()[0],1)

    def test_PAUSE16_paused_notification_preserved_without_new_dispatch(self):
        f=self.case
        f.rollout([f.item])
        f.store.control('paused')
        f.finish()
        self.assertEqual(f.events('review_model_notification')[-1]['raw_messages'],[f.raw])
        with f.store.transaction() as db:
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0],'paused')
        transport=test_core.FakeTransport(f.store)
        self.assertFalse(Daemon(f.store,transport).dispatch_one())
        self.assertFalse(transport.calls)

    def test_PAUSE16_complete_report_can_settle_while_paused(self):
        f=self.case
        f.rollout([f.item])
        f.store.control('paused')
        result=f.finish()
        # 已结束的工具可记为成功，暂停中的业务仍不得放行。
        self.assertEqual(result['verdict'],'needs_validation')
        self.assertEqual(f.permission_status(),'success')
        self.assertTrue(f.events('review_controller_report'))
        with f.store.transaction() as db:
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0],'paused')


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.ctx=VerifiedProducer('0.177.4',{},'format-only')
        self.argv=['C:\\Program Files\\Python\\python.exe','-B',r'tests\子目录\check.py']
        self.raw=dict(id='tool',type='CommandExecution',status='completed',exit_code=0,
                      cwd=os.getcwd(),source='unified_exec_startup',command=self.argv)
        self.display=dict(id='tool',type='commandExecution',status='completed',exitCode=0,
                          cwd=os.getcwd(),source='unifiedExecStartup',command=strict_display(self.argv))

    def test_CONTRACT01_shell_wrapper_cannot_satisfy_python_contract(self):
        wrapped=['pwsh.exe','-NoProfile','-Command',self.display['command']]
        raw=dict(self.raw,command=wrapped)
        api=dict(self.display,command=strict_display(wrapped))
        merged=receipt_items([api],self.ctx,rollout_items=[raw])
        self.assertEqual(len(merged),1)
        self.assertTrue(command_matches(api['command'],merged[0],producer_version=self.ctx))
        self.assertFalse(command_matches(self.display['command'],merged[0],producer_version=self.ctx))
        self.assertFalse(receipt_items([self.display],self.ctx,rollout_items=[raw]))

    def test_CONTRACT02_distinguish_json_escape_and_literal_backslashes(self):
        restored=json.loads(json.dumps(self.raw,ensure_ascii=True))
        self.assertEqual(restored['command'],self.argv)
        merged=receipt_items([self.display],self.ctx,rollout_items=[restored])
        self.assertEqual(merged[0]['command_argv'],self.argv)
        changed=[part.replace(chr(92),chr(92)*2) for part in self.argv]
        self.assertFalse(receipt_items([self.display],self.ctx,rollout_items=[dict(restored,command=changed)]))

    def test_EVID01_inner_log_cannot_replace_original_tool(self):
        nested=dict(self.display,aggregatedOutput=json.dumps(self.raw))
        self.assertIsNotNone(command_receipt(nested))
        self.assertFalse(receipt_items([nested],self.ctx,rollout_items=[]))
        self.assertFalse(receipt_items([nested],self.ctx,rollout_items=[dict(self.raw,id='inner')]))
