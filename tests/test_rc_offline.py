"""2.0 候选包的并发、权限与调度边界。"""
from concurrent.futures import ThreadPoolExecutor
import threading
import unittest

from scripts.pair_core import PairError
from scripts.pair_diagnostics import diagnose
from tests import test_check_contract_revision, test_recovery_v14, test_core


def race(action):
    barrier = threading.Barrier(2, timeout=10)
    def worker(n):
        barrier.wait()
        try:
            return action(n)
        except PairError as exc:
            return str(exc)
    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(worker, range(2)))


class CandidateTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    tearDown = test_core.CoreTests.tearDown
    actor = test_recovery_v14.RecoveryV14Tests.actor
    fixture = test_recovery_v14.RecoveryV14Tests.fixture
    enable = test_recovery_v14.RecoveryV14Tests.enable
    queued = test_recovery_v14.RecoveryV14Tests.queued
    running = test_recovery_v14.RecoveryV14Tests.running

    def test_SCOPE01_readonly_plan_does_not_resume_existing_recovery(self):
        from scripts import pair
        from unittest.mock import patch
        import io
        self.queued()
        self.store.control('paused')
        before=self.store.path.read_bytes()
        args=pair.build_parser().parse_args(['plan-work','--input-stdin'])
        with patch.object(pair,'Store',side_effect=AssertionError('plan opened state')), \
             patch('scripts.pair_windows.execute',side_effect=AssertionError('started windows')), \
             patch('sys.stdin',io.StringIO('{"units":[{"id":"new","effort":2,"allow":["plan.md"]}]}')):
            self.assertTrue(pair.execute(args)['advisory_only'])
        self.assertEqual(before,self.store.path.read_bytes())

    def test_S10_verification_layer_has_separate_required_checks(self):
        import json
        self.store.setting('review_required',True)
        for key,kind,parents in [('unit','implementation',[]),('integration','verification',['unit'])]:
            checks=[dict(name=key,command='python -B -m unittest tests.test_'+key,required=True)]
            self.store.assign(key,key,'B',[key+'.py'],task_kind=kind,
                              dependencies=parents,required_checks=checks)
            self.assertEqual(json.loads(self.store.task(key)['required_checks']),checks)
        self.assertEqual(self.store.task('unit')['status'],'active')
        self.assertEqual(self.store.task('integration')['status'],'pending')
        with self.assertRaises(PairError):
            self.store.assign('no-check','missing','A',['missing.py'],task_kind='verification')

    @staticmethod
    def plan(schema=14):
        return dict(old_runtime_digest='a'*64,new_runtime_digest='b'*64,state_schema=schema,
                    backup_ref='fixture:state',verification_contract='c'*64,allowed_paths=['runtime'])

    def test_AUTH02_review_cannot_enable_application(self):
        req,_=self.queued()
        with self.assertRaisesRegex(PairError,'authorization missing.*patch_application'):
            self.store.prepare_recovery_application(*self.actor(),req['id'],'stage-old-one',
                                                    self.plan(),idempotency_key='outside')
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM recovery_applications').fetchone()[0],0)

    def test_APPLY05_unknown_cannot_be_reapplied(self):
        req,_=self.queued()
        policy=self.enable('patch_application')
        with self.store.transaction() as db:
            db.execute("""INSERT INTO recovery_applications VALUES(
                'interrupted',?,'stage-old-one',?,'{}','digest','attempt',?,?,'unknown',1,NULL,1,1)""",
                (req['id'],'1'*64,policy['version'],self.store._authorization_version(db)))
        from scripts.pair_core import Store
        reopened=Store('test',home=self.home)
        with self.assertRaisesRegex(PairError,'preparation unavailable'):
            reopened.begin_recovery_application(*self.actor(),'interrupted')
        with self.assertRaisesRegex(PairError,'Reviewed application changed'):
            reopened.reconcile_recovery_application(*self.actor(),'interrupted')
        with reopened.transaction() as db:
            self.assertEqual([tuple(r) for r in db.execute('SELECT id,state,generation FROM recovery_applications')],
                             [('interrupted','unknown',1)])

    def test_MIG02_older_schema_refused_after_execution(self):
        req,_,_,_=self.running()
        self.enable('patch_application')
        with self.store.transaction() as db:
            before=dict(self.store._recovery_request(db,req['id']))
        with self.assertRaisesRegex(PairError,'Incomplete application boundary'):
            self.store.prepare_recovery_application(*self.actor(),req['id'],'stage-old-one',
                                                    self.plan(13),idempotency_key='old-schema')
        with self.store.transaction() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],14)
            self.assertEqual(dict(self.store._recovery_request(db,req['id'])),before)

    def test_AUTH04_binding_change_rejects_old_claim(self):
        req,_=self.queued()
        claim=self.store.claim_review_recovery(*self.actor(),req['id'])
        with self.store.transaction() as db:
            db.execute("UPDATE members SET binding_version=binding_version+1 WHERE id='A'")
        with self.assertRaisesRegex(PairError,'binding changed'):
            self.store.begin_review_recovery(*self.actor(),req['id'],claim['token'])

    def test_DIAG05_unresolved_normal_prerequisite_blocks_exception(self):
        req,_=self.queued()
        claim=self.store.claim_review_recovery(*self.actor(),req['id'])
        self.store.assign('ordinary','独立前置','A',['other/'])
        with self.store.transaction() as db:
            db.execute("INSERT INTO dependencies VALUES('repair','ordinary')")
        with self.assertRaisesRegex(PairError,'Normal prerequisite unresolved'):
            self.store.begin_review_recovery(*self.actor(),req['id'],claim['token'])
        self.assertEqual(self.store.task('ordinary')['status'],'active')

    def test_EXEC03_chunk_is_not_command_identity(self):
        from scripts.pair_transport import command_receipt
        from scripts.pair_review_receipts import receipt_items
        item=dict(type='commandExecution',chunk_id='chunk',command='Get-Location',
                  status='completed',exitCode=0,cwd=str(self.project),source='unifiedExecStartup')
        self.assertIsNone(command_receipt(item))
        self.assertEqual(receipt_items([item],'0.163.0'),[])

    def test_REC08_disappeared_cycle_routes_back_to_review(self):
        req,_=self.queued()
        claim=self.store.claim_review_recovery(*self.actor(),req['id'])
        with self.store.transaction() as db:
            db.execute("UPDATE review_stages SET status='failed' WHERE task_id='old-two'")
            db.execute("UPDATE tasks SET status='needs_fix' WHERE id='old-two'")
        with self.assertRaisesRegex(PairError,'普通审核'):
            self.store.begin_review_recovery(*self.actor(),req['id'],claim['token'])
        with self.store.transaction() as db:
            self.assertIsNone(self.store._recovery_request(db,req['id'])['execution_id'])
            self.assertEqual(db.execute("SELECT status FROM review_stages WHERE task_id='old-one'").fetchone()[0],
                             'needs_validation')

    def test_CONTRACT06_weaker_command_requires_new_review(self):
        case=test_check_contract_revision.ContractRevisionTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        self.addCleanup(case.doCleanups)
        case.fixture()
        case.revise(required_checks=[dict(name='inventory',command='echo ok',argv=['echo','ok'],required=True)])
        new=case.submit()
        self.assertNotEqual(new['digest'],case.stage['digest'])
        self.assertEqual(new['status'],'pending')
        with case.store.transaction() as db:
            self.assertFalse(case.store._stage_passed(db,'api'))

    def test_ASSIGN01_concurrent_assignment_preserves_one_complete_contract(self):
        self.store.setting('review_required',True)
        def action(n):
            key=str(n)
            return self.store.assign('one','one','B',[key+'.py'],acceptance=[key],
                                     required_checks=[dict(name=key,command='check '+key)])
        results=race(action)
        self.assertEqual(sum(isinstance(r,dict) for r in results),1)
        import json
        task=self.store.task('one')
        key=json.loads(task['required_checks'])[0]['name']
        self.assertEqual(json.loads(task['allowed_paths']),[key+'.py'])
        self.assertEqual(json.loads(task['acceptance']),[key])
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE task_id='one'").fetchone()[0],1)

    def test_S27_priority_checked_when_resuming(self):
        from tests.recovery_fixture import resume_for_test
        self.store.control('paused')
        self.store.assign('low','先登记','B',['low/'],priority=1)
        self.store.assign('high','后登记','B',['high/'],priority=90)
        resume_for_test(self.store)
        self.store.schedule()
        self.assertEqual(self.store.task('high')['status'],'active')
        self.assertEqual(self.store.task('low')['status'],'pending')

    def test_DIAG01_task_limit_without_stages(self):
        self.fixture()
        with self.store.transaction() as db:
            db.execute("UPDATE review_stages SET status='failed'")
        state=diagnose(self.store.state_root,'test')
        counts={r['kind']:r['count'] for r in state['limits'] if r['member']=='B'}
        self.assertEqual(counts,{'task_capacity':2,'stage_capacity':0})
        codes={r['code'] for r in state['reasons']}
        self.assertIn('MEMBER_REVIEW_BACKLOG_LIMIT',codes)
        self.assertNotIn('STAGE_REVIEW_BACKLOG_LIMIT',codes)

    def test_DIAG02_stage_limit_without_running_reviewer(self):
        self.fixture()
        state=diagnose(self.store.state_root,'test')
        self.assertNotIn('running',{s['status'] for s in state['stages']})
        self.assertIn('STAGE_REVIEW_BACKLOG_LIMIT',{r['code'] for r in state['reasons']})

    def test_CLAIM01_concurrent_claim_one_token(self):
        req,_=self.queued()
        results=race(lambda n:self.store.claim_review_recovery(*self.actor(),req['id']))
        self.assertEqual(sorted(r['claimed'] for r in results),[False,True])
        token=next(r['token'] for r in results if r['claimed'])
        self.assertEqual(token,self.store.recover_review_claim(*self.actor(),req['id'])['token'])

    def test_AUTH01_no_permit(self):
        proposal=self.fixture()
        req=self.store.propose_review_recovery(*self.actor(),proposal,idempotency_key='no-permit')
        self.assertFalse(self.store.claim_review_recovery(*self.actor(),req['id'])['claimed'])
        with self.assertRaises(PairError):
            self.store.begin_review_recovery(*self.actor(),req['id'],'invalid')

    def test_AUTH05_disable_after_claim(self):
        req,_=self.queued()
        claim=self.store.claim_review_recovery(*self.actor(),req['id'])
        with self.store.transaction() as db:
            ver=db.execute("SELECT version FROM recovery_policies WHERE domain='review_recovery'").fetchone()[0]
        self.store.recovery_policy(*self.actor(),'review_recovery',enabled=False,basis='本次测试撤销',expected_version=ver)
        with self.assertRaises(PairError):
            self.store.begin_review_recovery(*self.actor(),req['id'],claim['token'])
        with self.store.transaction() as db:
            self.assertIsNone(self.store._recovery_request(db,req['id'])['execution_id'])

    def test_AUTH06_expired_running_permit_never_replays(self):
        req,_,claim,_=self.running()
        with self.store.transaction() as db:
            execution=self.store._recovery_request(db,req['id'])['execution_id']
            db.execute("UPDATE recovery_requests SET expires_at=1 WHERE id=?",(req['id'],))
        self.store.schedule()
        with self.assertRaises(PairError):
            self.store.begin_review_recovery(*self.actor(),req['id'],claim['token'])
        with self.store.transaction() as db:
            row=self.store._recovery_request(db,req['id'])
            self.assertIn(row['status'],('running','unknown'))
            self.assertEqual(row['execution_id'],execution)

    def test_S02_waiting_dependency_does_not_block_independent_work(self):
        self.store.assign('base','前置','A',['base/'])
        self.store.assign('waiting','等待前置','B',['blocked/'],dependencies=['base'])
        self.store.assign('other','独立','B',['independent/'])
        self.assertEqual(self.store.task('waiting')['status'],'pending')
        self.assertEqual(self.store.task('other')['status'],'active')

    def test_CONTRACT08_different_revisions_compete(self):
        case=test_check_contract_revision.ContractRevisionTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        self.addCleanup(case.doCleanups)
        case.fixture()
        results=race(lambda n:case.revise(reason='different request '+str(n)))
        self.assertEqual(sum(isinstance(r,dict) for r in results),1)
        self.assertIn('Revision conflict',next(r for r in results if isinstance(r,str)))
        self.assertEqual(case.store.task('api')['requirements_version'],2)
