"""RC4 隔离故障注入。子进程仅操作本用例新建的临时数据库。"""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from scripts import pair_runtime_apply as runtime
from scripts.pair_core import Daemon, PairError, Store
from scripts.install_skill import package_manifest
from tests import test_core, test_rc3_stability, test_auxiliary_v14, test_rc_offline, test_recovery_v14
from tests.recovery_fixture import resume_for_test
from tests.test_handoff_balance import quota


def interrupt_fixture(case,body):
    """只结束本函数新建且到达指定事务边界的子进程。"""
    marker=case.root/'ready'
    program="""import sys,time,sqlite3
from pathlib import Path
from scripts.pair_core import Store,Daemon
from scripts import pair_runtime_apply as runtime
from tests import test_core
store=Store('test',home=Path(sys.argv[1]))
def checkpoint():
    Path(sys.argv[2]).touch()
    time.sleep(90)
"""+body
    with subprocess.Popen([sys.executable,'-B','-X','utf8','-c',program,str(case.home),str(marker)],
            cwd=Path(__file__).resolve().parents[1],stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)) as child:
        deadline=time.monotonic()+40
        while not marker.exists() and child.poll() is None and time.monotonic()<deadline:
            time.sleep(.03)
        reached=marker.exists() and child.poll() is None
        if child.poll() is None:
            child.kill()
        _,error=child.communicate(timeout=15)
        case.assertTrue(reached,error.decode('utf8',errors='replace'))
        case.assertNotEqual(child.returncode,0)
    case.store=Store('test',home=case.home)
    with case.store.transaction() as db:
        case.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
        case.assertFalse(db.execute('PRAGMA foreign_key_check').fetchall())


class SwitchTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    tearDown = test_core.CoreTests.tearDown
    actor = test_rc3_stability.RecoveryTests.actor
    enable = test_rc3_stability.RecoveryTests.enable
    fixture = test_rc3_stability.RecoveryTests.fixture
    queued = test_rc3_stability.RecoveryTests.queued
    pending_switch = test_rc3_stability.RecoveryTests.pending_switch
    prepared = test_rc3_stability.RecoveryTests.prepared

    def selected(self):
        self.prepared()
        root = Path(runtime.__file__).resolve().parent.parent
        checksum = runtime.digest(package_manifest(root))
        plan = dict(new_runtime_digest=checksum, verification_contract=runtime.CHECK_CONTRACT)
        selection = dict(root=str(root), application='switch', manifest_digest=checksum,
                         nonce='fixture-nonce', state='launching')
        with self.store.transaction() as db:
            db.execute('UPDATE recovery_applications SET plan=?', (json.dumps(plan),))
            db.execute("UPDATE runtime SET owner='new-owner'")
            self.store._put(db,runtime.SELECTION,selection)
            self.store._put(db,'runtime_copy:switch',dict(destination=str(root),manifest_digest=checksum))
        runtime.record_loaded_runtime(self.store)
        current = self.store.setting('runtime_loaded_v14')['process']
        # 假设旧 PID 已被系统复用，当前进程的实际创建时间仍由操作系统提供。
        old = dict(current,created=current['created']-1)
        self.store.setting('runtime_drain_v14',dict(application='switch',state='draining',
                           old=dict(process=old,owner='old-owner')))
        return root

    def reconcile(self):
        with patch.object(self.store,'status',return_value={'runtime':dict(
                owner='new-owner',probe_confirmed=True,probe_ack='local-probe')}):
            return self.store.reconcile_runtime_application(*self.actor(),'switch')

    def test_APPLY07_ordinary_start_cannot_repeat_launch_in_progress(self):
        root=self.selected()
        with self.assertRaisesRegex(PairError,'Runtime switch pending'):
            runtime.selected_entry(self.store,root/'scripts/pair.py')

    def test_APPLY05_drain_failure_rolls_back_both_records(self):
        self.selected()
        with self.store.transaction() as db:
            db.execute("""CREATE TRIGGER fault BEFORE INSERT ON pair_settings
                WHEN NEW.key='runtime_drain_v14' BEGIN SELECT RAISE(ABORT,'fixture fault'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError,'fixture fault'):
            self.reconcile()
        self.store=Store('test',home=self.home)
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT state FROM recovery_applications').fetchone()[0],'unknown')
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='recovery_application_verified'").fetchone()[0],0)
            db.execute('DROP TRIGGER fault')
        self.assertEqual(self.reconcile()['state'],'applied_and_verified')
        self.assertEqual(self.store.setting('runtime_drain_v14')['state'],'complete')

    def test_APPLY04_rejects_different_loaded_process(self):
        self.selected()
        selection=self.store.setting(runtime.SELECTION)
        selection['process']=dict(self.store.setting('runtime_loaded_v14')['process'],created=1)
        self.store.setting(runtime.SELECTION,selection)
        with self.assertRaisesRegex(PairError,'process'):
            self.reconcile()

    def test_APPLY05_process_loss_in_drain_update_preserves_unknown(self):
        root=self.selected()
        interrupt_fixture(self,"""
from unittest.mock import patch
original=store._put
def fail_at_drain(db,key,value):
    if key=='runtime_drain_v14':
        assert db.execute('SELECT state FROM recovery_applications').fetchone()[0]=='applied_and_verified'
        checkpoint()
    original(db,key,value)
store._put=fail_at_drain
a=store.member('A')
with patch.object(store,'status',return_value={'runtime':dict(owner='new-owner',probe_confirmed=True,probe_ack='local')}):
    store.reconcile_runtime_application('A',a['session_uuid'],a['cwd'],'switch')
""")
        self.assertEqual(self.store.setting('runtime_drain_v14')['state'],'draining')
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT state FROM recovery_applications').fetchone()[0],'unknown')
            self.assertTrue(self.store._recovery_gate(db))
        self.assertEqual(self.reconcile()['state'],'applied_and_verified')
        self.assertEqual(runtime.selected_entry(self.store,root/'scripts/pair.py'),root/'scripts/pair.py')
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='recovery_application_verified'").fetchone()[0],1)

    def test_APPLY04_copy_alone_cannot_prove_loaded_root(self):
        self.selected()
        loaded=self.store.setting('runtime_loaded_v14')
        loaded['root']=str(self.root/'wrong')
        self.store.setting('runtime_loaded_v14',loaded)
        with self.assertRaisesRegex(PairError,'selection changed'):
            self.reconcile()
        with self.assertRaisesRegex(PairError,'Runtime reconciliation required'):
            self.store.reconcile_recovery_application(*self.actor(),'switch')
        self.assertEqual(self.store.setting('runtime_drain_v14')['state'],'draining')

    def test_APPLY07_selected_launch_requires_correct_identity_and_state(self):
        root=self.selected()
        selection=self.store.setting(runtime.SELECTION)
        selection['state']='selected'
        self.store.setting(runtime.SELECTION,selection)
        with self.store.transaction() as db:
            db.execute("UPDATE recovery_applications SET state='prepared'")
        entry=root/'scripts/pair.py'
        with self.assertRaises(PairError):
            runtime.selected_entry(self.store,entry,runtime_application='different')
        self.assertEqual(runtime.selected_entry(self.store,entry,runtime_application='switch'),entry)
        with self.assertRaisesRegex(PairError,'pending'):
            runtime.selected_entry(self.store,entry)

    def test_APPLY08_pause_during_confirmation_cannot_be_released(self):
        self.selected()
        self.store.control('paused')
        self.assertEqual(self.reconcile()['state'],'applied_and_verified')
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0],'paused')
            self.assertNotIn('RUNTIME_SWITCH_PENDING',{r['code'] for r in self.store._recovery_gate(db)})
        self.assertFalse(Daemon(self.store,test_core.FakeTransport()).dispatch_one())

    def test_APPLY08_revoke_before_commit_keeps_both_gates(self):
        self.selected()
        self.store.setting('authorization_version',99)
        with self.assertRaisesRegex(PairError,'authorization missing'):
            self.reconcile()
        self.assertEqual(self.store.setting('runtime_drain_v14')['state'],'draining')
        with self.store.transaction() as db:
            self.assertTrue(self.store._recovery_gate(db))


class CrashTests(unittest.TestCase):
    setUp=test_core.CoreTests.setUp
    tearDown=test_core.CoreTests.tearDown

    def test_STATE04_abrupt_exit_with_uncommitted_pages(self):
        self.store.assign('before','已提交','B',['src/'])
        interrupt_fixture(self,"""
with store.transaction() as db:
    db.execute('PRAGMA cache_size=8')
    db.execute("UPDATE tasks SET status='completed'")
    db.execute("DELETE FROM messages")
    for n in range(128):
        store.event(db,'uncommitted',payload='x'*8192,n=n)
    checkpoint()
""")
        self.assertEqual(self.store.task('before')['status'],'active')
        with self.store.transaction() as db:
            self.assertFalse(db.execute("SELECT 1 FROM events WHERE kind='uncommitted'").fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE task_id='before'").fetchone()[0],1)

    def test_APPLY06_backup_crash_before_publish_preserves_new_facts(self):
        archive=self.home/'staged.sqlite3'
        interrupt_fixture(self,"""
def lose_receipt(temp,dest):
    assert temp.is_file() and not dest.exists()
    checkpoint()
runtime._publish_new_file=lose_receipt
runtime._write_runtime_backup(store.path,store.home/'staged.sqlite3')
""")
        self.assertFalse(archive.exists())
        self.assertEqual(len(list(self.home.glob('staged.sqlite3.partial-*'))),1)
        self.store.assign('after','中断后的新事实','A',['after'])
        runtime._write_runtime_backup(self.store.path,archive)
        with closing(sqlite3.connect(archive.as_uri()+'?mode=ro',uri=True)) as db:
            self.assertEqual(db.execute("SELECT id FROM tasks").fetchone()[0],'after')
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')

    def test_APPLY06_unrelated_backup_is_never_overwritten(self):
        dest=self.root/'backup.sqlite3'
        dest.write_bytes(b'user-owned')
        with self.assertRaises(FileExistsError):
            runtime._write_runtime_backup(self.store.path,dest)
        self.assertEqual(dest.read_bytes(),b'user-owned')

    def test_WATCH03_dispatch_interruption_does_not_replay(self):
        message=self.store.send('A','B','保留投递事实')
        interrupt_fixture(self,"""
class Lost(test_core.FakeTransport):
    def start(self,member,message):
        checkpoint()
Daemon(store,Lost(store)).dispatch_one()
""")
        self.assertEqual(self.store.message(message['id'])['delivery_status'],'delivering')
        self.store.recover('after-crash')
        transport=test_core.FakeTransport(self.store)
        daemon=Daemon(self.store,transport)
        self.assertFalse(daemon.dispatch_one())
        self.assertEqual(self.store.message(message['id'])['delivery_status'],'unknown')
        self.assertFalse(transport.calls)

    def test_PAUSE12_killed_pause_registration_can_be_retried_once(self):
        interrupt_fixture(self,"""
actor=store.member('A')
original=store.event
def fault(db,kind,**data):
    original(db,kind,**data)
    if kind=='pause_requested':
        checkpoint()
store.event=fault
store.request_pause('A',actor['session_uuid'],actor['cwd'],reason='pause',idempotency_key='one')
""")
        args=('A',self.sessions['A'],self.directories['A'])
        with self.store.transaction() as db:
            self.assertFalse(db.execute('SELECT 1 FROM control_requests').fetchone())
        first=self.store.request_pause(*args,reason='pause',idempotency_key='one')
        self.store=Store('test',home=self.home)
        second=self.store.request_pause(*args,reason='pause',idempotency_key='one')
        self.assertEqual(first['id'],second['id'])
        self.assertTrue(second['duplicate'])

class ReviewPoolTests(unittest.TestCase):
    setUp=test_auxiliary_v14.AuxiliaryTests.setUp
    tearDown=test_core.CoreTests.tearDown
    actor=test_auxiliary_v14.AuxiliaryTests.actor
    candidate=test_auxiliary_v14.AuxiliaryTests.candidate
    queue=test_auxiliary_v14.AuxiliaryTests.queue
    reserve=test_auxiliary_v14.AuxiliaryTests.reserve
    start_fixture=test_auxiliary_v14.AuxiliaryTests.start_fixture
    end_fixture=test_auxiliary_v14.AuxiliaryTests.end_fixture

    def second_config(self):
        other=self.root/'second-profile'
        other.mkdir()
        with self.store.transaction() as db:
            db.execute("UPDATE members SET codex_home=? WHERE id='B'",(str(other),))
        self.store.allow_auxiliary_config(*self.actor(),'allowed-b','B','独立测试配置')

    def test_APOOL01_same_account_two_profiles_share_lower_quota(self):
        self.second_config()
        self.queue()
        now=time.time()
        self.store.save_quota('A',quota(80,pool='same',now=now))
        self.store.save_quota('B',quota(0,pool='same',now=now))
        self.assertEqual(self.store.quota()['A']['remaining'],0)
        with self.assertRaisesRegex(PairError,'quota exhausted'):
            self.reserve()
        self.store.save_quota('B',quota(0,pool='different',now=now))
        self.assertEqual(self.store.quota()['A']['remaining'],80)
        self.assertTrue(self.reserve()['execution_id'])

    def test_APOOL02_worker_consent_never_applies_to_auxiliary_or_hard_limit(self):
        self.queue()
        now=time.time()
        self.store.save_quota('A',quota(2,pool='a',now=now))
        with self.store.transaction() as db:
            version=self.store._member(db,'A')['binding_version']
            consent=self.store._record_quota_user_event(db,'A','忽略额度',event_id='worker',
                source_identity='local',session=self.sessions['A'],binding_version=version)
            self.assertTrue(consent['enabled'])
        with self.assertRaisesRegex(PairError,'quota protected'):
            self.reserve()
        proposal=self.store.prepare_auxiliary_quota_consent(*self.actor(),'allowed-a')
        with self.store.transaction() as db:
            grant=self.store._record_auxiliary_quota_user_event(db,'A',proposal['confirmation_text'],
                event_id='separate',source_identity='local',session=self.sessions['A'],binding_version=version)
            self.assertTrue(grant['enabled'])
        self.store.save_quota('A',quota(0,pool='a',now=now))
        with self.assertRaisesRegex(PairError,'quota exhausted'):
            self.reserve()

    def test_BUDGET01_config_change_and_candidate_revision_keep_charges(self):
        self.second_config()
        candidate=self.queue('initial')
        first=self.reserve('initial')
        self.start_fixture(first)
        self.end_fixture(first)
        with self.store.transaction() as db:
            db.execute("UPDATE review_stages SET status='needs_validation' WHERE id=?",(candidate['stage_id'],))
            db.execute("UPDATE tasks SET status='delivered',commits_json=? WHERE id='product'",(json.dumps(['c'*40]),))
        stage=self.store.submit_stage(*self.actor('B'),'product',{'kind':'commit','head':'c'*40},
            [{'member':'B','provider':'openai','model':'gpt-6.1-sol','session_uuid':self.sessions['B']}],
            [],{'objective':'新版本','acceptance':['准确结果'],'environment':{},'lockfiles':[],'baseline':'a'*40})
        newer=self.store.register_audit(*self.actor(),'renamed',stage['id'],tracks=['ocr'],
            coverage_units=[dict(id='source',track='ocr',required=True)])
        self.assertEqual(newer['audit_id'],candidate['audit_id'])
        self.assertNotEqual(newer['id'],candidate['id'])
        self.queue('followup',candidate=newer)
        second=self.store.reserve_auxiliary(*self.actor(),'followup','allowed-b')
        self.start_fixture(second)
        self.end_fixture(second)
        self.store=Store('test',home=self.home)
        audits=self.store.auxiliary_status(*self.actor())['audits']
        self.assertEqual([(a['charged'],a['budget']) for a in audits],[(2,64)])

    def test_CTX02_changing_config_does_not_make_discoverer_independent(self):
        self.second_config()
        candidate=self.queue('found',role='discovery')
        first=self.reserve('found')
        context=self.start_fixture(first)
        self.end_fixture(first)
        self.queue('recheck',candidate=candidate,role='validation',independent_of=['found'])
        second=self.store.reserve_auxiliary(*self.actor(),'recheck','allowed-b')
        with self.assertRaisesRegex(PairError,'independence|Fresh context|Independent reviewer'):
            self.start_fixture(second,context=context)
        self.assertEqual(self.store.auxiliary_status(*self.actor())['audits'][0]['charged'],1)

    def test_MPOOL01_new_lease_rejects_previous_owner_after_reuse(self):
        candidate=self.queue('one')
        first=self.reserve('one')
        self.start_fixture(first)
        self.end_fixture(first)
        self.queue('two',candidate=candidate)
        second=self.reserve('two',reviewer_id=first['reviewer_id'])
        self.assertGreater(second['epoch'],first['epoch'])
        with self.assertRaisesRegex(PairError,'Stale auxiliary'):
            self.store.auxiliary_unknown(*self.actor(),first['execution_id'],first['lease'],'迟到')
        with self.store.transaction() as db:
            row=self.store._auxiliary_execution(db,second['execution_id'],second['lease'])
            self.assertEqual(row['state'],'reserved')

    def test_MPOOL02_pause_and_restart_do_not_free_unconfirmed_work(self):
        self.store.auxiliary_policy(*self.actor(),concurrency=2,reason='并发核对')
        candidate=self.queue('one')
        self.queue('two',candidate=candidate)
        first,second=self.reserve('one'),self.reserve('two')
        self.start_fixture(first)
        self.store.auxiliary_unknown(*self.actor(),first['execution_id'],first['lease'],'未知')
        self.store.request_pause(*self.actor(),reason='全组暂停',idempotency_key='pause-pool')
        self.store=Store('test',home=self.home)
        with self.assertRaisesRegex(PairError,'not running'):
            self.start_fixture(second)
        state=self.store.auxiliary_status(*self.actor())
        self.assertEqual(state['active_slots'],2)
        self.assertEqual((state['audits'][0]['charged'],state['audits'][0]['reserved']),(1,1))

    def test_ROLE02_finished_reviewer_can_receive_next_analysis(self):
        candidate=self.queue('one')
        first=self.reserve('one')
        context=self.start_fixture(first)
        self.end_fixture(first)
        self.queue('two',candidate=candidate)
        second=self.reserve('two',reviewer_id=first['reviewer_id'])
        self.start_fixture(second,context=context)
        self.end_fixture(second)
        self.assertEqual(self.store.auxiliary_status(*self.actor())['audits'][0]['charged'],2)


class ControlTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    tearDown = test_core.CoreTests.tearDown
    actor = test_recovery_v14.RecoveryV14Tests.actor
    enable = test_recovery_v14.RecoveryV14Tests.enable

    def test_PAUSE10_two_windows_share_resume_without_delegating_approval(self):
        self.store.control('paused')
        results = test_rc_offline.race(lambda n: self.store.request_resume(
            *self.actor('AB'[n]), instruction='继续', idempotency_key=f'resume-{n}'))
        self.assertEqual(results[0]['id'], results[1]['id'])
        self.store = Store('test', home=self.home)
        with self.assertRaises(PairError):
            self.store.reconcile_resume(*self.actor('B'), results[0]['id'], tasks=[])
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0], 'paused')

    def test_PAUSE14_missing_either_confirmation_keeps_resources(self):
        self.store.assign('work', 'work', 'B', ['src'], resources=['shared-database'])
        req = self.store.request_pause(*self.actor(), reason='暂停', idempotency_key='pause')
        for stopped, settled in [(False, True), (True, False), (False, False)]:
            self.store._recovery_evidence_adapter = test_recovery_v14.EvidenceFixture(
                all_scope_executors_stopped=stopped, inflight_operations_reconciled=settled)
            result = self.store.confirm_pause(*self.actor('B'), req['id'])
            self.assertEqual(result['state'], 'pausing')
            self.assertFalse(result['all_executors_stopped'])
            with self.store.transaction() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM resource_locks').fetchone()[0], 1)

    def test_POLICY02_revoke_all_during_pause_survives_resume_recovery_and_restart(self):
        for domain in test_recovery_v14.DOMAINS:
            self.enable(domain)
        self.store.control('paused')
        for row in self.store.recovery_status(*self.actor())['policies']:
            self.store.recovery_policy(*self.actor(), row['domain'], enabled=False,
                                       basis='用户撤销', expected_version=row['version'])
        resume_for_test(self.store)
        self.store.recover_safe(*self.actor())
        self.store = Store('test', home=self.home)
        rows = self.store.recovery_status(*self.actor())['policies']
        self.assertEqual(len(rows), 4)
        self.assertFalse(any(row['enabled'] for row in rows))

    def test_REC01_stopped_cannot_reopen_with_old_grants(self):
        for domain in test_recovery_v14.DOMAINS:
            self.enable(domain)
        self.store.control('stopped')
        self.store = Store('test', home=self.home)
        with self.assertRaises(PairError):
            self.store.request_resume(*self.actor(), instruction='继续', idempotency_key='late')
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0], 'stopped')


class PackageTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    tearDown = test_core.CoreTests.tearDown

    def verify(self, *options):
        source = self.root / 'package'
        source.mkdir(exist_ok=True)
        (source / 'SKILL.md').write_bytes(b'fixture')
        (source / 'package-manifest.json').write_text(json.dumps({
            'schema_version': 1, 'files': {'SKILL.md': hashlib.sha256(b'fixture').hexdigest()}
        }), encoding='utf8')
        if 'tamper' in options:
            (source / 'SKILL.md').write_bytes(b'changed')
            options = ()
        return subprocess.run([sys.executable, '-I', '-B', str(Path(runtime.__file__).with_name(
            'install_skill.py')), '--source', str(source), '--verify-only', *options],
            cwd=self.root, capture_output=True, encoding='utf8', timeout=20)

    def test_verify_only_rejects_modified_file_without_repair(self):
        result = self.verify('tamper')
        self.assertEqual(result.returncode, 1)
        self.assertFalse(json.loads(result.stdout)['verified'])
        self.assertEqual((self.root / 'package' / 'SKILL.md').read_bytes(), b'changed')

    def test_verify_only_cannot_be_combined_with_install(self):
        target = self.root / 'never-installed'
        self.assertEqual(self.verify('--home', str(target)).returncode, 2)
        self.assertFalse(target.exists())
