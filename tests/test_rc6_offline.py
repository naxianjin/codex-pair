"""RC6 写入保护、故障恢复及并发控制的隔离测试。"""
from contextlib import closing
import os
import sqlite3
import time
import unittest
from unittest.mock import patch

from scripts.pair_core import Daemon, PairError, Store
from scripts.pair_diagnostics import diagnose
from tests import test_core, test_rc4_followup, test_recovery_v14
from tests import test_managed_review, test_windows
from tests.recovery_fixture import resume_for_test
from tests.test_rc_offline import race
from tests.test_handoff_balance import quota


class GuardTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    tearDown = test_core.CoreTests.tearDown

    def reopen(self):
        return Store('test', home=self.home)

    def backups(self):
        return list(self.store.directory.glob('schema-v14-*.backup.sqlite3'))

    def unguard(self, *, partial=False):
        # 只改本测试新建的库，重现早期 schema 14。
        with self.store.transaction() as db:
            names = db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name GLOB 'pair_v14_*'").fetchall()
            self.assertGreater(len(names), 3)
            for (name,) in names:
                if not partial or name == 'pair_v14_UPDATE_pair_settings':
                    db.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
            self.assertTrue(Store._missing_writer_guards(db))

    def test_MIG03_new_database_guard_includes_late_workload_table(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            for table in ('workload_turns', 'messages', 'managed_permissions', 'auxiliary_sessions'):
                with self.assertRaisesRegex(sqlite3.OperationalError, 'codex_pair_writer_v14'):
                    db.execute('DELETE FROM ' + table)
        self.reopen()
        self.assertFalse(self.backups())

    def test_MIG03_existing_database_cold_and_held_writers(self):
        self.unguard()
        sql = "UPDATE pair_settings SET value='1' WHERE key='legacy'"
        self.store.setting('legacy', 0)
        self.assertTrue(diagnose(self.store.state_root, 'test')['read_only'])
        self.assertFalse(self.backups())
        with closing(sqlite3.connect(self.store.path, isolation_level=None)) as old:
            old.execute(sql)
            current = self.reopen()
            current.setting('legacy', 2)
            with self.assertRaisesRegex(sqlite3.OperationalError, 'codex_pair_writer_v14'):
                old.execute(sql)
        self.assertEqual(self.reopen().setting('legacy'), 2)
        self.assertEqual(len(self.backups()), 1)
        with closing(sqlite3.connect(self.backups()[0])) as db:
            self.assertEqual(db.execute("SELECT value FROM pair_settings WHERE key='legacy'").fetchone()[0], '1')
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_MIG03_partial_install_repaired_by_initialize_once(self):
        self.unguard(partial=True)
        with self.assertRaisesRegex(PairError, 'Existing pair differs'):
            Store.initialize('test', str(self.project), 'b'*40, home=self.home)
        self.assertFalse(self.backups())
        current = Store.initialize('test', str(self.project), 'a'*40, home=self.home)
        with current.transaction() as db:
            self.assertFalse(Store._missing_writer_guards(db))
        self.reopen()
        self.assertEqual(len(self.backups()), 1)

    def test_MIG03_two_concurrent_openers_create_one_backup(self):
        self.unguard()
        results = race(lambda _: self.reopen())
        self.assertTrue(all(isinstance(r, Store) for r in results), results)
        self.assertEqual(len(self.backups()), 1)

    def test_MIG03_conflict_is_not_replaced(self):
        self.unguard(partial=True)
        with self.store.transaction() as db:
            db.execute('CREATE TRIGGER pair_v14_UPDATE_pair_settings BEFORE UPDATE ON pair_settings BEGIN SELECT 1; END')
        with self.assertRaisesRegex(PairError, 'Writer guard conflict'):
            self.reopen()
        self.assertFalse(self.backups())

    def test_MIG03_backup_collision_preserves_previous_snapshot(self):
        self.unguard()
        backup = self.store.directory / 'schema-v14-collision.backup.sqlite3'
        backup.write_bytes(b'previous')
        with patch('scripts.pair_core.secrets.token_hex', return_value='collision'):
            with self.assertRaises(FileExistsError):
                self.reopen()
        self.assertEqual(backup.read_bytes(), b'previous')
        with self.store.transaction() as db:
            self.assertTrue(Store._missing_writer_guards(db))

    def test_S17_saturated_oldest_precedes_new_high_priority_queue(self):
        self.store.control('paused')
        self.store.assign('oldest', '先登记', 'B', ['early'], priority=0)
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET created=? WHERE id='oldest'", (time.time()-6200,))
        names = ['urgent-' + str(i) for i in range(30)]
        for name in names:
            self.store.assign(name, '高优先级', 'B', [name], priority=100)
        self.store = self.reopen()
        resume_for_test(self.store)
        self.assertEqual(self.store.task('oldest')['status'], 'active')
        self.assertTrue(all(self.store.task(name)['status'] == 'pending' for name in names))

    def test_STATE04_rollback_on_partial_guard_write_and_retry(self):
        self.unguard()
        def interrupt(db):
            db.execute(Store._missing_writer_guards(db)[0])
            raise sqlite3.OperationalError('fixture disk full')
        with patch.object(Store, '_guard_legacy_writers', staticmethod(interrupt)):
            with self.assertRaisesRegex(sqlite3.OperationalError, 'disk full'):
                self.reopen()
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sqlite_master WHERE name GLOB 'pair_v14_*'").fetchone()[0], 0)
        with self.reopen().transaction() as db:
            self.assertFalse(Store._missing_writer_guards(db))


class RecoveryTests(unittest.TestCase):
    base = test_rc4_followup.RecoveryRaceTests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    enable = base.enable
    fixture = base.fixture
    queued = base.queued
    prepare = base.prepare
    begin = base.begin
    attempts = base.attempts

    def test_STATE04_unknown_execution_survives_failed_heartbeat_and_clock_jumps(self):
        self.prepare()
        started = self.begin(self.token)
        self.store._recovery_evidence_adapter = test_recovery_v14.EvidenceFixture(execution_terminal=False)
        self.store.reconcile_review_recovery(*self.actor(), self.key)
        before = self.attempts()
        with self.store.transaction() as db:
            db.execute("UPDATE runtime SET owner='worker',heartbeat=123 WHERE id=1")
            db.execute("""CREATE TRIGGER fail_heartbeat BEFORE UPDATE OF heartbeat ON runtime
                       BEGIN SELECT RAISE(ABORT, 'disk failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'disk failure'):
            self.store.heartbeat('worker')
        self.store = Store('test', home=self.home)
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT heartbeat FROM runtime').fetchone()[0], 123)
            db.execute('DROP TRIGGER fail_heartbeat')
        for now in (time.time()+86400, 1, time.time()):
            with patch('time.time', return_value=now):
                self.assertFalse(self.store.claim_review_recovery(*self.actor(), self.key)['claimed'])
                with self.assertRaises(PairError):
                    self.begin(self.token)
        self.assertEqual(before, self.attempts())
        with self.store.transaction() as db:
            self.assertEqual(self.store._recovery_request(db, self.key)['execution_id'], started['execution_id'])

    def test_BLOCK04_paused_ticks_sleep_and_send_nothing(self):
        self.store.control('paused')
        transport = test_core.FakeTransport(self.store)
        daemon = Daemon(self.store, transport, poll_interval=.025)
        waits = []
        original = time.sleep
        def observe(delay):
            if delay == .025:
                waits.append(delay)
            original(delay)
        with patch('scripts.pair_core.time.sleep', side_effect=observe):
            daemon.run(max_ticks=12)
        self.assertEqual(len(waits), 11)
        self.assertFalse(transport.calls)


class PoolTests(unittest.TestCase):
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

    def test_MIG03_unresolved_slots_prevent_retrofit(self):
        first, second = self.pair(start=False)
        GuardTests.unguard(self, partial=True)
        with self.assertRaisesRegex(PairError, 'Unresolved schema 14'):
            Store('test', home=self.home)
        self.assertEqual(self.store.auxiliary_status(*self.actor())['active_slots'], 2)
        self.assertFalse(GuardTests.backups(self))
        for t in (first, second):
            self.store.cancel_auxiliary_reservation(*self.actor(), t['execution_id'], t['lease'], '未启动')
        with Store('test', home=self.home).transaction() as db:
            self.assertFalse(Store._missing_writer_guards(db))

    def test_MPOOL02_exhausted_profile_and_retired_peer_do_not_share_slots(self):
        first, second = self.pair(start=False)
        self.store.save_quota('A', quota(75, pool='left', now=time.time()))
        self.store.save_quota('B', quota(0, pool='right', now=time.time()))
        with self.assertRaisesRegex(PairError, 'quota exhausted'):
            self.start_fixture(second)
        self.start_fixture(first)
        with self.assertRaisesRegex(PairError, 'execution unresolved'):
            self.store.retire_auxiliary(*self.actor(), first['reviewer_id'], first['epoch'], '仍在执行')
        self.save(first, 'first')
        self.store.retire_auxiliary(*self.actor(), first['reviewer_id'], first['epoch'], '已结算')
        self.store = Store('test', home=self.home)
        self.assertEqual(self.store.auxiliary_status(*self.actor())['active_slots'], 1)
        self.assertEqual(self.settle()['verdict'], 'needs_validation')
        self.store.save_quota('B', quota(70, pool='right', now=time.time()))
        self.start_fixture(second)
        self.save(second, 'second')
        self.assertEqual(self.settle()['verdict'], 'passed')

    def test_REPORT02_conflict_settlement_dedupes_and_requires_new_context(self):
        first, second = self.pair(start=False)
        contexts = [self.start_fixture(t) for t in (first, second)]
        self.save(first, 'first')
        with self.store.transaction() as db:
            row = self.store._auxiliary_execution(db, second['execution_id'], second['lease'])
            report = {'verdict': 'needs_fix', 'findings': [], 'checks': []}
            self.store._save_auxiliary_report(
                db, row, report, report, {'errors': [], 'coverage_complete': True},
                {'formal_checks_verified': True, 'fixture_only': True})
        for result in race(lambda _: self.settle()):
            self.assertEqual(result['verdict'], 'needs_validation')
            self.assertIn('conflicting_conclusions_require_fresh_context', result['reasons'])
        with self.store.transaction() as db:
            rows = db.execute("SELECT id FROM auxiliary_tasks WHERE role='conflict_review'").fetchall()
            self.assertEqual(len(rows), 1)
        self.store = Store('test', home=self.home)
        ticket = self.reserve(rows[0][0])
        for old in contexts:
            with self.assertRaisesRegex(PairError, 'independence|Fresh context'):
                self.start_fixture(ticket, context=old)
        self.assertEqual(self.store.auxiliary_status(*self.actor())['audits'][0]['charged'], 2)
        self.start_fixture(ticket)
        self.assertEqual(self.store.auxiliary_status(*self.actor())['audits'][0]['charged'], 3)

    def test_REPORT02_candidate_change_blocks_late_report_and_settlement(self):
        first, second = self.pair()
        self.save(first, 'original')
        with self.store.transaction() as db:
            original = tuple(db.execute('SELECT * FROM auxiliary_reports').fetchone())
            db.execute("UPDATE review_stages SET status='stale' WHERE id=?", (self.target['stage_id'],))
        results = race(lambda i: self.settle() if i else self.save(second, 'late'))
        for result in results:
            self.assertIn('Stale audit candidate', result)
        with self.store.transaction() as db:
            self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM auxiliary_reports')], [original])
            self.assertEqual(self.store._auxiliary_active(db), 1)

    def test_CTL02_pause_shuts_both_entry_points_without_releasing_leases(self):
        tickets = self.pair(start=False)
        self.store.request_pause(*self.actor('B'), reason='两个窗口暂停', idempotency_key='pause-all')
        self.store = Store('test', home=self.home)
        results = race(lambda i: self.start_fixture(tickets[i]))
        for result in results:
            self.assertIn('not running', result)
        state = self.store.auxiliary_status(*self.actor())
        self.assertEqual(state['active_slots'], 2)
        self.assertEqual(state['audits'][0]['charged'], 0)


class ApprovalTests(unittest.TestCase):
    base = test_managed_review.ManagedReviewTests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    request = base.request
    allow = base.allow

    def test_CTL02_inflight_grant_survives_pause_but_second_cannot_start(self):
        first = self.request()
        self.allow(first)
        self.assertEqual(self.store.managed_approval_result(first['id'])['status'], 'allowed')
        with self.assertRaisesRegex(PairError, 'Managed execution unresolved'):
            self.request('turn-two')
        self.store.control('paused')
        self.store = Store('test', home=self.home)
        results = race(lambda _: self.store.managed_approval_result(first['id']))
        self.assertTrue(all(r['status'] != 'allowed' for r in results))
        with self.store.transaction() as db:
            states = dict(db.execute('SELECT id,status FROM managed_permissions'))
            self.assertIn(states[first['id']], ('granted', 'unknown'))
            self.assertEqual(set(states), {first['id']})
            self.assertTrue(self.store._approval_unresolved(db, grants_only=True))

    def test_CTL02_revocation_races_approval_and_disallows_old_receipt(self):
        req = self.request()
        self.allow(req)
        def perform(i):
            if i:
                self.store.setting('approval_assistance', False)
                return 'revoked'
            return self.store.managed_approval_result(req['id'])['status']
        status, revoked = race(perform)
        self.assertEqual(revoked, 'revoked')
        self.assertIn(status, ('allowed', 'expired'))
        self.store = Store('test', home=self.home)
        self.assertFalse(self.store.setting('approval_assistance'))
        with self.store.transaction() as db:
            state = db.execute('SELECT status FROM managed_permissions WHERE id=?', (req['id'],)).fetchone()[0]
            self.assertEqual(state == 'granted', status == 'allowed')
        self.assertNotEqual(self.store.managed_approval_result(req['id'])['status'], 'allowed')


class BridgeTests(unittest.TestCase):
    base = test_windows.WindowTests
    setUp = base.setUp
    tearDown = base.tearDown
    run_cli = base.run_cli
    start = base.start

    def setup_bridge(self):
        started = self.start()
        self.bridge_patch.stop()
        self.store = Store(started['pair'], state_root=started['state_root'])

    def test_WATCH03_delayed_ack_reuses_existing_locked_process(self):
        from scripts import pair_windows, pair
        from scripts.pair_core import FileLock
        from concurrent.futures import ThreadPoolExecutor
        self.setup_bridge()
        self.store.recover('fixture')
        with FileLock(self.store.daemon_lock), ThreadPoolExecutor(1) as pool:
            def delayed_ack():
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    with self.store.transaction() as db:
                        if db.execute('SELECT probe FROM runtime').fetchone()[0]:
                            break
                    time.sleep(.02)
                else:
                    self.fail('未发出探测')
                time.sleep(.45)
                self.store.heartbeat('fixture')
            worker = pool.submit(delayed_ack)
            with patch.object(pair_windows.subprocess, 'Popen') as launch:
                result = pair_windows.bridge(self.store, pair)
                launch.assert_not_called()
            worker.result(timeout=6)
            self.assertTrue(result['reused'])
            self.assertEqual(result['pid'], os.getpid())

    def test_WATCH03_stale_ack_cannot_launch_second_process(self):
        from scripts import pair_windows, pair
        from scripts.pair_core import FileLock
        self.setup_bridge()
        self.store.recover('fixture')
        with self.store.transaction() as db:
            db.execute("UPDATE runtime SET probe='old',probe_ack='old'")
        with FileLock(self.store.daemon_lock), patch.object(pair_windows.subprocess, 'Popen') as launch:
            with self.assertRaisesRegex(PairError, 'Bridge not responding'):
                pair_windows.bridge(self.store, pair)
            launch.assert_not_called()

    def test_WATCH03_new_process_requires_own_pid_and_lock(self):
        from scripts import pair_windows, pair
        from unittest.mock import Mock
        self.setup_bridge()
        status = self.store.status()
        process = Mock(pid=123)
        process.poll.side_effect = [None, None, 9]
        replies = [status, {'runtime': dict(pid=456, lock_held=True, probe_confirmed=True)},
                   {'runtime': dict(pid=123, lock_held=False, probe_confirmed=True)}]
        with patch.object(pair_windows, '_children', []), patch.object(self.store, 'status', side_effect=replies), \
                patch.object(pair_windows, 'subprocess', wraps=pair_windows.subprocess) as proc:
            launch = proc.Popen = Mock(return_value=process)
            with self.assertRaisesRegex(PairError, 'Bridge exited'):
                pair_windows.bridge(self.store, pair)
            self.assertEqual(launch.call_count, 1)
