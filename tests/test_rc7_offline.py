"""RC7 只使用临时协作和窗口夹具。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from pathlib import Path
import hashlib
import time
import unittest
from unittest.mock import patch

from scripts.pair_core import Daemon, FileLock, PairError, Store
from scripts.pair_diagnostics import diagnose, render_overview
from tests import test_core, test_rc_boundaries, test_rc4_followup, test_windows
from tests.test_rc_offline import race
from tests.test_handoff_balance import quota


class ProbeTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    tearDown = test_core.CoreTests.tearDown

    def test_WATCH03_two_windows_do_not_replace_each_others_challenge(self):
        self.store.recover('owner')
        peer = Store('test', home=self.home)
        started = Event()

        def second():
            started.set()
            return peer.status(probe_timeout=3)['runtime']

        def wait_for_probe(previous):
            limit = time.monotonic() + 2
            while time.monotonic() < limit:
                with self.store.transaction() as db:
                    current = db.execute('SELECT probe FROM runtime').fetchone()[0]
                if current and current != previous:
                    return current
                time.sleep(.02)
            self.fail('窗口未发出新探测')

        with ThreadPoolExecutor(2) as pool:
            a = pool.submit(self.store.status, probe_timeout=3)
            first = wait_for_probe(None)
            b = pool.submit(second)
            self.assertTrue(started.wait(1))
            time.sleep(.12)
            self.store.heartbeat('owner')
            self.assertTrue(a.result(timeout=4)['runtime']['probe_confirmed'])
            self.assertNotEqual(first, wait_for_probe(first))
            self.store.heartbeat('owner')
            self.assertTrue(b.result(timeout=4)['probe_confirmed'])

    def test_WATCH03_wait_budget_exhausted_does_not_borrow_ack(self):
        self.store.recover('owner')
        with self.store.transaction() as db:
            db.execute("UPDATE runtime SET probe='earlier',probe_ack='earlier'")
        with FileLock(self.store.directory / 'status-probe.lock'):
            state = self.store.status(probe_timeout=.05)['runtime']
            self.assertFalse(state['probe_confirmed'])
            self.assertFalse(self.store.status()['runtime']['probe_confirmed'])
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT probe FROM runtime').fetchone()[0], 'earlier')

    def test_WATCH03_invalid_timeout_never_waits_for_probe(self):
        for value in (float('nan'), float('inf'), -1, 31):
            with self.assertRaisesRegex(PairError, 'probe must be'):
                self.store.status(probe_timeout=value)

    def test_WATCH03_failed_probe_does_not_leave_lock(self):
        with patch.object(self.store, '_status_snapshot', side_effect=RuntimeError('fixture')):
            with self.assertRaisesRegex(RuntimeError, 'fixture'):
                self.store.status(probe_timeout=.1)
        with FileLock(self.store.directory / 'status-probe.lock'):
            pass


class BoundaryTests(unittest.TestCase):
    base = test_rc_boundaries.RecoveryTests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    prepare_boundary = base.prepare_boundary
    release = base.release
    view = base.view
    fixture = base.fixture
    enable = base.enable
    view_for_repair = base.view_for_repair

    def test_REC04_overlapping_approval_and_turn_block_until_both_settle(self):
        self.prepare_boundary()
        with self.store.transaction() as db:
            db.execute("""INSERT INTO approval_requests(id,member,task_id,review_message,event,digest,status,expires,created,updated)
                       SELECT 'approval','B','one',id,'{}','digest','unknown',9999999999,1,1
                       FROM messages WHERE task_id='one'""")
            db.execute("UPDATE messages SET delivery_status='unknown' WHERE task_id='one'")
        with self.assertRaisesRegex(PairError, 'approval unresolved'):
            self.release()
        with self.store.transaction() as db:
            db.execute("UPDATE approval_requests SET status='denied'")
        self.store = Store('test', home=self.home)
        with self.assertRaisesRegex(PairError, 'Turn still running'):
            self.release()
        self.assertEqual(self.view()['resources'][0]['task_id'], 'one')
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET delivery_status='accepted' WHERE task_id='one'")
        self.assertTrue(self.release()['saved'])
        self.assertFalse(self.view()['resources'])

    def test_TREE08_release_and_dispatch_share_only_one_resource_owner(self):
        self.prepare_boundary()
        self.store.assign('next', '接手', 'A', ['next'], resources=['device'])
        self.assertEqual(self.store.task('next')['status'], 'pending')
        transport = test_core.FakeTransport(self.store)
        daemon = Daemon(self.store, transport)

        def dispatch():
            self.store.schedule()
            return daemon.dispatch_one()

        released, sent = race(lambda i: dispatch() if i else self.release())
        self.assertTrue(released['saved'])
        self.assertIsInstance(sent, bool)
        dispatch()
        self.assertEqual([m['task_id'] for _, m in transport.calls], ['next'])
        with self.assertRaises(PairError):
            self.release()
        self.assertEqual([r['task_id'] for r in self.view()['resources']], ['next'])

    def test_REC03_waiting_dependency_never_creates_recovery_attempt(self):
        self.store.assign('before', '前置', 'A', ['a'])
        self.store.assign('after', '后续', 'B', ['b'], dependencies=['before'])
        for _ in range(4):
            self.store.schedule()
            view = diagnose(self.store.state_root, 'test', task_id='after')
            reasons = next(t for t in view['tasks'] if t['id']=='after')['admission']['B']
            self.assertIn('DEPENDENCY_UNSATISFIED', [r['code'] for r in reasons])
            self.assertEqual(self.store.task('after')['status'], 'pending')
        with self.store.transaction() as db:
            for table in ['recovery_requests', 'recovery_attempts', 'recovery_outbox']:
                self.assertFalse(db.execute('SELECT 1 FROM ' + table).fetchone())

    def test_REC05_changed_candidate_cannot_inherit_grant_or_expand_scope(self):
        proposal = self.fixture()
        with self.store.transaction() as db:
            for key in ('old-one', 'old-two'):
                db.execute("UPDATE tasks SET report_to='B' WHERE id=?", (key,))
                db.execute("INSERT INTO deliveries VALUES(?,?,?,'[]',?,1)",
                           ('delivery:'+key, key, key, key*8))
        proposal['required_deliveries'] = ['delivery:old-one']
        for revision in range(2):
            proposal['blocker_snapshot_digest'] = self.view_for_repair()
            req = self.store.propose_review_recovery(
                *self.actor(), proposal, idempotency_key='grant-'+str(revision))
            self.store.authorize_review_recovery(*self.actor(), req['id'], req['digest'], basis='只读第一份')
            with self.assertRaisesRegex(PairError, 'access denied'):
                self.store.read_delivery(*self.actor(), 'delivery:old-one')
            self.store.grant_recovery_delivery_access(*self.actor(), req['id'], 'delivery:old-one', 'old-one'*8)
            with self.assertRaisesRegex(PairError, 'outside scope'):
                self.store.grant_recovery_delivery_access(*self.actor(), req['id'], 'delivery:old-two', 'old-two'*8)
            self.assertEqual(self.store.read_delivery(*self.actor(), 'delivery:old-one')['text'], 'old-one')
            self.store.revoke_review_recovery(*self.actor(), req['id'], reason='重新固定')
            candidate = Path(proposal['candidate_root']) / 'patch.py'
            candidate.write_bytes(b'answer = 43\n')
            proposal['manifest'][0]['sha256'] = hashlib.sha256(candidate.read_bytes()).hexdigest()
            proposal['purpose'] = '复核修订后候选'


    def test_FLOW04_repeated_resume_identifies_pending_reconciliation(self):
        self.store.assign('work', '原工作', 'B', ['src'])
        self.store.control('paused')
        ids = set()
        for n in range(5):
            request = self.store.request_resume(*self.actor('AB'[n % 2]),
                                                instruction='继续', idempotency_key='resume-'+str(n))
            ids.add(request['id'])
            view = diagnose(self.store.state_root, 'test', overview=True)
            self.assertIn('继续请求尚在核查', render_overview(view))
            self.store = Store('test', home=self.home)
        self.assertEqual(len(ids), 1)
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM control_requests WHERE kind='resume'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE task_id='work'").fetchone()[0], 1)


class AuditTests(unittest.TestCase):
    base = test_rc4_followup.ParallelPoolTests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    candidate = base.candidate
    queue = base.queue
    reserve = base.reserve
    start_fixture = base.start_fixture
    formal_parent_fixture = base.formal_parent_fixture
    second_config = base.second_config
    pair = base.pair
    settle = base.settle
    save = base.save

    def test_TRACK02_three_conflict_rounds_then_no_more_automatic_work(self):
        first, second = self.pair()
        self.save(first, 'initial')
        with self.store.transaction() as db:
            row = self.store._auxiliary_execution(db, second['execution_id'], second['lease'])
            report = {'verdict': 'needs_fix', 'findings': [], 'checks': []}
            self.store._save_auxiliary_report(db, row, report, report,
                {'errors': [], 'coverage_complete': True}, {'formal_checks_verified': True, 'fixture_only': True})
        for n in range(3):
            for result in race(lambda _: self.settle()):
                self.assertEqual(result['verdict'], 'needs_validation')
                self.assertIn('conflicting_conclusions_require_fresh_context', result['reasons'])
            self.store = Store('test', home=self.home)
            with self.store.transaction() as db:
                pending = db.execute("SELECT id FROM auxiliary_tasks WHERE role='conflict_review' AND status='pending'").fetchall()
            self.assertEqual(len(pending), 1)
            ticket = self.reserve(pending[0][0])
            self.start_fixture(ticket)
            self.save(ticket, 'conflict-'+str(n))
        for _ in range(5):
            result = self.settle()
            self.assertIn('conflict_review_limit_requires_coordinator', result['reasons'])
            self.assertEqual(result['verdict'], 'needs_validation')
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM auxiliary_tasks WHERE role='conflict_review'").fetchone()[0], 3)
            self.assertEqual(self.store._auxiliary_active(db), 0)
        self.assertEqual(self.store.auxiliary_status(*self.actor())['audits'][0]['charged'], 5)

    def test_BUDGET02_last_slot_reserved_for_verification_under_contention(self):
        self.store.auxiliary_policy(*self.actor(), concurrency=2, reason='并行核对')
        target = self.queue('hunt', role='discovery')
        self.queue('verify', candidate=target, role='final_verification')
        with self.store.transaction() as db:
            db.execute('UPDATE auxiliary_audits SET budget=1,completion_reserve=1')
        hunt, verify = race(lambda i: self.reserve(('hunt', 'verify')[i]))
        self.assertIn('budget reserved', hunt)
        self.start_fixture(verify)
        self.assertEqual(self.store.auxiliary_status(*self.actor())['audits'][0]['charged'], 1)

    def test_APOOL01_shared_zero_blocks_both_then_separate_pool_recovers(self):
        first, second = self.pair(start=False)
        now = time.time()
        self.store.save_quota('A', quota(75, pool='shared', now=now))
        self.store.save_quota('B', quota(0, pool='shared', now=now))
        self.assertEqual(self.store.quota()['A']['remaining'], 0)
        for ticket in (first, second):
            with self.assertRaisesRegex(PairError, 'quota exhausted'):
                self.start_fixture(ticket)
        self.store = Store('test', home=self.home)
        self.store.save_quota('B', quota(0, pool='separate', now=time.time()))
        self.start_fixture(first)
        with self.assertRaisesRegex(PairError, 'quota exhausted'):
            self.start_fixture(second)
        state = self.store.auxiliary_status(*self.actor())
        self.assertEqual((state['audits'][0]['charged'], state['audits'][0]['reserved']), (1, 1))


class StartupTests(unittest.TestCase):
    base = test_windows.WindowTests
    setUp = base.setUp
    tearDown = base.tearDown
    start = base.start
    run_cli = base.run_cli

    def test_WATCH03_unconfirmed_start_reports_last_observation_and_keeps_child(self):
        from unittest.mock import Mock
        from scripts import pair_windows, pair
        started = self.start()
        self.bridge_patch.stop()
        store = Store(started['pair'], state_root=started['state_root'])
        first = store.status()
        delayed = {'runtime': dict(pid=456, lock_held=True, probe_confirmed=False)}
        child = Mock(pid=456)
        child.poll.return_value = None
        with patch.object(pair_windows, '_children', []), \
                patch.object(pair_windows, 'subprocess', wraps=pair_windows.subprocess) as proc, \
                patch.object(pair_windows, 'time', wraps=time) as clock, \
                patch.object(store, 'status', side_effect=[first, delayed]):
            proc.Popen = Mock(return_value=child)
            clock.monotonic.side_effect = [0, 0, .01, 9]
            with self.assertRaisesRegex(PairError, 'Bridge startup unconfirmed') as caught:
                pair_windows.bridge(store, pair)
            for hint in ('PID=456', '进程匹配=True', '持锁=True', '本次回执=False', 'status --probe 3',
                         'bridge.stdout.log', 'bridge.stderr.log'):
                self.assertIn(hint, str(caught.exception))
            self.assertEqual(proc.Popen.call_count, 1)
            child.kill.assert_not_called()
            child.terminate.assert_not_called()
            self.assertEqual(pair_windows._children, [child])


class LockTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    tearDown = test_core.CoreTests.tearDown

    def test_WATCH03_first_byte_is_written_only_after_lock(self):
        path = self.root / 'initial.lock'
        original = Path.open
        attempted = []
        class Observed:
            def __init__(self, stream):
                self.stream = stream

            def __getattr__(self, attr):
                return getattr(self.stream, attr)

            def write(self, data):
                with patch.object(Path, 'open', original):
                    rival = FileLock(path)
                    try:
                        with self_case.assertRaisesRegex(PairError, 'Lock held'):
                            rival.acquire()
                    finally:
                        rival.release()
                attempted.append(data)
                return self.stream.write(data)
        self_case = self
        with patch.object(Path, 'open', lambda p, *args: Observed(original(p, *args))):
            with FileLock(path):
                self.assertEqual(attempted, [b'0'])
        self.assertEqual(path.read_bytes(), b'0')

    def test_WATCH03_failed_initial_write_releases_handle(self):
        from unittest.mock import Mock
        path = self.root / 'broken.lock'
        stream = path.open('a+b')
        wrapped = Mock(wraps=stream)
        wrapped.write.side_effect = PermissionError('fixture')
        lock = FileLock(path)
        with patch.object(Path, 'open', return_value=wrapped):
            with self.assertRaisesRegex(PermissionError, 'fixture'):
                lock.acquire()
        self.assertTrue(stream.closed)
        self.assertIsNone(lock.stream)
        with FileLock(path):
            self.assertEqual(path.stat().st_size, 1)

    def test_WATCH03_first_use_contention_preserves_exclusion(self):
        from threading import Barrier, Lock
        entered = Lock()
        for i in range(30):
            path = self.root / f'first-{i}.lock'
            barrier = Barrier(4, timeout=10)
            def worker(n):
                barrier.wait()
                with FileLock(path, timeout=5):
                    self.assertTrue(entered.acquire(blocking=False))
                    try:
                        time.sleep(.002)
                    finally:
                        entered.release()
                return n
            with ThreadPoolExecutor(4) as pool:
                self.assertEqual(list(pool.map(worker, range(4))), list(range(4)))
            self.assertEqual(path.read_bytes(), b'0')


class RestartTests(unittest.TestCase):
    base = test_rc_boundaries.RecoveryTests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    enable = base.enable
    fixture = base.fixture
    queued = base.queued

    def test_PAUSE12_lost_outbox_receipt_does_not_repeat_notice_or_business(self):
        from scripts.pair_transport import DeliveryUnknown
        from tests.recovery_fixture import resume_for_test
        self.enable('continuation')
        self.store.request_pause(*self.actor(), reason='暂停', idempotency_key='pause')
        with self.store.transaction() as db:
            intent = self.store._record_continuation(
                db, logical_goal='goal', action='read_result', payload={'scope': 'current'},
                idempotency_key='next-action', recipient='A')
            self.store._recovery_tick(db)
            self.assertFalse(db.execute('SELECT 1 FROM messages').fetchone())
        self.store = Store('test', home=self.home)
        resume_for_test(self.store)
        transport = test_core.FakeTransport(self.store, error=DeliveryUnknown('lost'))
        Daemon(self.store, transport).dispatch_one()
        self.assertEqual(len(transport.calls), 1)
        key = transport.calls[0][1]['id']
        self.store = Store('test', home=self.home)
        restarted = test_core.FakeTransport(self.store)
        daemon = Daemon(self.store, restarted)
        for _ in range(4):
            self.store.schedule()
            self.assertFalse(daemon.dispatch_one())
        restarted.observation = {'turn_id': 'original', 'remote_status': 'completed'}
        daemon.reconcile()
        self.assertEqual(self.store.message(key)['turn_id'], 'original')
        self.assertFalse(restarted.calls)
        with self.store.transaction() as db:
            rows = db.execute('SELECT message_id FROM recovery_outbox WHERE intent_id=?', (intent['id'],)).fetchall()
            self.assertEqual([row[0] for row in rows], [key])
            self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone()[0], 1)

    def test_BOOT01_new_home_and_pair_do_not_inherit_permits(self):
        request, _ = self.queued()
        ticket = self.store.claim_review_recovery(*self.actor(), request['id'])
        self.store.control('stopped')
        other = self.root / 'another-home'
        other.mkdir()
        fresh = Store.initialize('next', str(self.project), 'a'*40, home=other)
        actor = ('A', self.sessions['B'], self.directories['B'])
        fresh.join(*actor, backend='queue', owned=False, proof={'id': actor[1], 'cwd': actor[2]})
        state = fresh.recovery_status(*actor)
        self.assertFalse(any(r['enabled'] for r in state['policies']))
        with self.assertRaisesRegex(PairError, 'Recovery not found'):
            fresh.begin_review_recovery(*actor, request['id'], ticket['token'])
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0], 'stopped')
            self.assertFalse(db.execute('SELECT 1 FROM recovery_execution_attempts').fetchone())

    def test_REC01_policy_is_scoped_to_authority_and_stopped_pair(self):
        domains = ('transport', 'continuation', 'review_recovery', 'patch_application')
        for name in domains:
            self.enable(name)
        with self.store.transaction() as db:
            self.assertTrue(all(self.store._recovery_policy_valid(db, name) for name in domains))
            self.store._put(db, 'authorization_version', self.store._authorization_version(db) + 1)
            self.assertFalse(any(self.store._recovery_policy_valid(db, name) for name in domains))
        self.store.control('stopped')
        self.store = Store('test', home=self.home)
        for name in domains:
            with self.assertRaisesRegex(PairError, 'Inactive recovery scope'):
                self.enable(name)
