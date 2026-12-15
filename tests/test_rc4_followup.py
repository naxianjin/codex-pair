"""RC4 补测。仅在临时状态库中模拟外部证明和窗口身份。"""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from scripts.pair_core import PairError, Store, member_workspace
from scripts.pair_diagnostics import snapshot_from_db
from tests import test_auxiliary_v14, test_core, test_rc4_reliability, test_recovery_v14
from tests import test_assistance, test_windows, test_managed_review, test_check_contract_revision
from tests.test_rc_offline import race
from tests.recovery_fixture import resume_for_test


class RecoveryRaceTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    tearDown = test_core.CoreTests.tearDown
    actor = test_recovery_v14.RecoveryV14Tests.actor
    fixture = test_recovery_v14.RecoveryV14Tests.fixture
    queued = test_recovery_v14.RecoveryV14Tests.queued
    enable = test_recovery_v14.RecoveryV14Tests.enable

    def prepare(self):
        request, proposal = self.queued()
        self.key = request['id']
        self.token = self.store.claim_review_recovery(*self.actor(), self.key)['token']
        self.store._recovery_evidence_adapter = test_recovery_v14.EvidenceFixture(
            explicit_admission_cycle=True, isolation_verified=True, executor_gates_verified=True,
            resources_available=True, identity_current=True)
        return proposal

    def begin(self, token):
        return self.store.begin_review_recovery(*self.actor(), self.key, token)

    def attempts(self):
        with self.store.transaction() as db:
            return [tuple(row) for row in db.execute(
                'SELECT * FROM recovery_execution_attempts')]

    def test_COUNT02_concurrent_claim_receipts_charge_once_across_pause(self):
        self.prepare()
        token = self.store.recover_review_claim(*self.actor(), self.key)['token']
        outcomes = race(lambda i: self.begin((token, self.token)[i]))
        winners = [r for r in outcomes if isinstance(r, dict)]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0]['epoch'], 1)
        self.assertEqual(len(self.attempts()), 1)
        self.store.control('paused')
        self.store = Store('test', home=self.home)
        for _ in range(5):
            counts = self.store.recovery_status(*self.actor())['counts']
            self.assertEqual([r['attempts'] for r in counts], [1])
        with self.assertRaises(PairError):
            self.begin(token)
        self.assertEqual(len(self.attempts()), 1)

    def test_BLOCK04_repeated_resume_cannot_start_fourth_round(self):
        proposal = self.prepare()
        with self.store.transaction() as db:
            for i in range(3):
                self.store._start_recovery_attempt(
                    db, 'coordination', proposal['stable_blocker'], f'prior-{i}', {})
                self.store._finish_recovery_attempt(
                    db, 'coordination', proposal['stable_blocker'], f'prior-{i}', 'failed', {})
        for _ in range(3):
            resume_for_test(self.store)
            with self.assertRaisesRegex(PairError, 'Attempt budget exhausted'):
                self.begin(self.token)
            self.assertEqual(self.store.recovery_status(*self.actor())['counts'][0]['attempts'], 3)
        self.assertFalse(self.attempts())

    def test_REC11_cancelled_source_stays_inactive_after_pause_and_restart(self):
        self.prepare()
        self.store.control('paused')
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET status='cancelled' WHERE id='repair'")
        self.store = Store('test', home=self.home)
        resume_for_test(self.store)
        for _ in range(2):
            with self.assertRaisesRegex(PairError, 'cancelled'):
                self.begin(self.token)
            self.store.recover_safe(*self.actor())
        self.assertFalse(self.attempts())
        self.assertEqual(self.store.task('repair')['status'], 'cancelled')

    def test_REC07_old_token_races_new_permit(self):
        proposal = self.prepare()
        old = self.token
        self.store.revoke_review_recovery(*self.actor(), self.key, reason='原许可撤销')
        with self.assertRaisesRegex(PairError, 'Blocker snapshot changed'):
            self.store.propose_review_recovery(*self.actor(), proposal, idempotency_key='stale')
        with self.store.transaction() as db:
            proposal['blocker_snapshot_digest'] = snapshot_from_db(
                db, self.store.pair_id, task_id='repair')['state_digest']
        request = self.store.propose_review_recovery(
            *self.actor(), proposal, idempotency_key='reissue')
        self.assertNotEqual(self.key, request['id'])
        self.key = request['id']
        self.store.authorize_review_recovery(
            *self.actor(), self.key, request['digest'], basis='重新核对后签发')
        offset = 0
        while offset is not None:
            page = self.store.read_review_recovery(*self.actor(), self.key, offset=offset)
            offset = page['next_offset']
        current = self.store.claim_review_recovery(*self.actor(), self.key)['token']
        rejected, accepted = race(lambda i: self.begin((old, current)[i]))
        self.assertIn('Recovery claim required', rejected)
        self.assertEqual(accepted['status'], 'running')
        self.assertEqual(len(self.attempts()), 1)

    def test_STATE01_stop_and_begin_are_serialized(self):
        self.prepare()
        _, began = race(lambda i: self.begin(self.token) if i else self.store.control('stopped'))
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT status FROM collaborations').fetchone()[0], 'stopped')
        self.assertEqual(len(self.attempts()), int(isinstance(began, dict)))
        before = self.attempts()
        with self.assertRaises(PairError):
            self.begin(self.token)
        self.assertEqual(self.attempts(), before)

    def test_STATE01_stop_committed_before_begin_blocks_waiting_worker(self):
        self.prepare()
        waiting, release = Event(), Event()

        def worker():
            waiting.set()
            if not release.wait(10):
                raise AssertionError('未收到停止落库通知')
            return self.begin(self.token)

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(worker)
            try:
                self.assertTrue(waiting.wait(5))
                self.store.control('stopped')
            finally:
                release.set()
            with self.assertRaises(PairError):
                future.result(timeout=10)
        self.assertEqual(self.attempts(), [])

    def test_CTL02_revoke_and_start_have_only_one_winner(self):
        self.prepare()
        revoke, begin = race(lambda i: self.begin(self.token) if i else
                             self.store.revoke_review_recovery(*self.actor(), self.key, reason='撤销'))
        self.assertEqual(sum(isinstance(x, dict) for x in (revoke, begin)), 1)
        self.assertEqual(len(self.attempts()), int(isinstance(begin, dict)))
        with self.assertRaises(PairError):
            self.begin(self.token)


class ParallelPoolTests(unittest.TestCase):
    base = test_auxiliary_v14.AuxiliaryTests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    candidate = base.candidate
    queue = base.queue
    reserve = base.reserve
    start_fixture = base.start_fixture
    formal_parent_fixture = base.formal_parent_fixture
    second_config = test_rc4_reliability.ReviewPoolTests.second_config

    def pair(self, *, start=True):
        self.second_config()
        self.store.auxiliary_policy(*self.actor(), concurrency=2, reason='并行复核')
        self.target = self.candidate()
        self.formal_parent_fixture(self.target)
        for task in ('first', 'second'):
            self.queue(task, candidate=self.target, role='final_verification')
        tickets = [self.reserve('first'),
                   self.store.reserve_auxiliary(*self.actor(), 'second', 'allowed-b')]
        self.assertNotEqual(tickets[0]['reviewer_id'], tickets[1]['reviewer_id'])
        if start:
            for ticket in tickets:
                self.start_fixture(ticket)
        return tickets

    def save(self, ticket, label):
        with self.store.transaction() as db:
            row = self.store._auxiliary_execution(db, ticket['execution_id'], ticket['lease'])
            report = {'verdict': 'passed', 'findings': [], 'checks': [], 'fixture': label}
            return self.store._save_auxiliary_report(
                db, row, report, report, {'errors': [], 'coverage_complete': True},
                {'formal_checks_verified': True, 'fixture_only': True})

    def settle(self):
        return self.store.settle_audit(*self.actor(), self.target['id'])

    def test_MPOOL01_repeated_races_never_leak_slots_or_charge_unstarted_work(self):
        self.queue()
        rounds = 500 if os.environ.get('CODEX_PAIR_LONG_RUN') == '1' else 5
        seen = set()
        for i in range(rounds):
            attempts = race(lambda _: self.reserve())
            winners = [x for x in attempts if isinstance(x, dict)]
            self.assertEqual(len(winners), 1)
            ticket = winners[0]
            self.assertNotIn(ticket['execution_id'], seen)
            seen.add(ticket['execution_id'])
            if i % 10 == 0:
                self.store = Store('test', home=self.home)
            released = race(lambda _: self.store.cancel_auxiliary_reservation(
                *self.actor(), ticket['execution_id'], ticket['lease'], '尚未开始'))
            self.assertCountEqual([x['duplicate'] for x in released], [False, True])
            state = self.store.auxiliary_status(*self.actor())
            self.assertEqual(state['active_slots'], 0)
            self.assertEqual((state['audits'][0]['charged'], state['audits'][0]['reserved']), (0, 0))

    def test_REPORT02_concurrent_reports_and_late_rewrite(self):
        tickets = self.pair()
        results = race(lambda i: self.save(tickets[i], str(i)))
        self.assertTrue(all(r['saved'] for r in results))
        original = self.settle()
        self.assertEqual(original['verdict'], 'passed')
        self.assertEqual(len(set(original['report_digests'])), 2)
        self.store = Store('test', home=self.home)
        self.assertTrue(self.save(tickets[0], '0')['duplicate'])
        with self.assertRaisesRegex(PairError, 'Report already fixed'):
            self.save(tickets[0], '迟到的不同报告')
        self.assertCountEqual(self.settle()['report_digests'], original['report_digests'])

    def test_REPORT02_settlement_races_last_report(self):
        first, last = self.pair()
        self.save(first, 'first')
        interim = self.settle()
        self.assertNotEqual(interim['verdict'], 'passed')
        settled, saved = race(lambda i: self.save(last, 'last') if i else self.settle())
        self.assertTrue(saved['saved'])
        if settled['verdict'] == 'passed':
            self.assertEqual(len(set(settled['report_digests'])), 2)
        self.assertEqual(self.settle()['verdict'], 'passed')

    def test_MPOOL01_legacy_selector_and_mixed_leases_cannot_release_either(self):
        first, second = self.pair(start=False)
        self.assertIsNone(self.store.reviewer_status()['reviewer'])
        for execution, lease in [(first['execution_id'], second['lease']),
                                 (second['execution_id'], first['lease']),
                                 ('1', first['lease']), ('', '')]:
            with self.assertRaisesRegex(PairError, 'lease mismatch'):
                self.store.cancel_auxiliary_reservation(*self.actor(), execution, lease, '旧客户端')
        self.assertEqual(self.store.auxiliary_status(*self.actor())['active_slots'], 2)
        self.store.cancel_auxiliary_reservation(
            *self.actor(), first['execution_id'], first['lease'], '准确取消')
        self.start_fixture(second)
        self.assertEqual(self.store.auxiliary_status(*self.actor())['active_slots'], 1)

    def test_MPOOL02_lost_bindings_and_unknown_sessions_keep_own_slots(self):
        first, second = self.pair()
        for t in (first, second):
            self.store.auxiliary_unknown(*self.actor(), t['execution_id'], t['lease'], '会话失联')
        with self.store.transaction() as db:
            db.execute("UPDATE members SET online=0,verified=0 WHERE id IN ('A','B')")
        self.store = Store('test', home=self.home)
        with self.store.transaction() as db:
            self.assertEqual(self.store._auxiliary_active(db), 2)
            for t in (first, second):
                row = self.store._auxiliary_execution(db, t['execution_id'], t['lease'])
                self.assertEqual((row['state'], row['charged']), ('unknown', 1))

    def test_PAUSE18_resume_keeps_auxiliary_disable_and_quota_block(self):
        first, second = self.pair(start=False)
        self.store.setting('reviewer_auto', True)
        self.store.control('paused')
        self.store.setting('reviewer_auto', False)
        self.store.auxiliary_policy(*self.actor(), enabled=False, reason='用户关闭辅助池')
        resume_for_test(self.store)
        self.assertFalse(self.store.setting('reviewer_auto'))
        with self.assertRaisesRegex(PairError, 'pool disabled'):
            self.start_fixture(first)
        self.store.auxiliary_policy(*self.actor(), enabled=True, reason='仅重新启用辅助池')
        self.store.setting('quota_state:A', 'suspended')
        self.store.control('paused')
        resume_for_test(self.store)
        with self.assertRaisesRegex(PairError, 'Coordinator unavailable'):
            self.start_fixture(second)
        self.assertEqual(self.store.auxiliary_status(*self.actor())['audits'][0]['charged'], 0)


class CheckpointTests(unittest.TestCase):
    base = test_assistance.AssistanceTests
    setUp = base.setUp
    tearDown = base.tearDown
    binding = base.binding
    read_all = base.read_all
    prepare_checkpoints = base.prepare_checkpoints

    def test_S27_saved_pending_task_competes_with_new_urgent_work(self):
        self.prepare_checkpoints()
        self.store.control('paused')
        self.store.assign('saved', '原任务', 'B', ['old'], priority=1)
        self.store.save_checkpoint(*self.binding('B'), '排队中，未开始')
        self.assertEqual(self.store.task('saved')['status'], 'quota_wait')
        self.store = Store('test', home=self.home)
        self.store.assign('urgent', '新任务', 'B', ['new'], priority=95)
        self.store.resume_checkpoint(*self.binding('B'), '核对后恢复')
        self.store.consume_checkpoint(*self.binding('B'), 'B', self.read_all('B', 'B'), '按优先级调度')
        resume_for_test(self.store)
        self.assertEqual(self.store.task('urgent')['status'], 'active')
        self.assertEqual(self.store.task('saved')['status'], 'pending')
        self.assertEqual(self.store.task('saved')['priority'], 1)


class WorkspaceTests(unittest.TestCase):
    base = test_windows.WindowTests
    setUp = base.setUp
    tearDown = base.tearDown
    run_cli = base.run_cli
    finish_handshake = base.finish_handshake
    confirm_context = base.confirm_context

    def test_TREE06_parallel_workers_overlap_in_separate_git_trees(self):
        started = self.run_cli('A', 'start', '--project', str(self.project), '--goal', '并行隔离')
        self.run_cli('B', 'accept', '--invite', started['invite_path'])
        store = Store(started['pair'], state_root=started['state_root'])
        self.finish_handshake(store)
        trees = {m: Path(member_workspace(store.member(m))) for m in 'AB'}
        self.assertNotEqual(trees['A'], trees['B'])
        for m in 'AB':
            self.assertTrue(trees[m].is_relative_to(self.project))
            assigned = store.assign('job-' + m, '独立写入', m, ['same.txt'],
                                    acceptance=['仅修改本树文件'],
                                    required_checks=[{'name': 'diff', 'command': 'git diff --check'}])
            self.assertEqual(assigned['status'], 'active')
            message = next(row for row in store.status()['messages']
                           if row['kind'] == 'task' and row['task_id'] == 'job-' + m)
            actor = store.member(m)
            self.assertTrue(store.claim(m, actor['session_uuid'], actor['cwd'],
                                        message_id=message['id'])['claimed'])
        # 每个子进程在另一个进程开始后才能结束，不依靠耗时阈值判断重叠。
        worker = """from pathlib import Path
import sys, time
me, peer = sys.argv[1:]
Path('same.txt').write_text(me)
deadline = time.monotonic() + 10
while not (Path(peer) / 'same.txt').exists():
    if time.monotonic() > deadline:
        raise TimeoutError('parallel worker missing')
    time.sleep(.01)
print(Path.cwd())
"""

        def execute(m):
            return subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', '-c', worker,
                                   m, str(trees['B' if m == 'A' else 'A'])],
                                  cwd=trees[m], timeout=20, capture_output=True,
                                  encoding='utf8', check=True).stdout.strip()

        with ThreadPoolExecutor(max_workers=2) as pool:
            paths = list(pool.map(execute, 'AB'))
        for m, path in zip('AB', paths):
            self.assertEqual(trees[m], Path(path))
            self.assertEqual((trees[m] / 'same.txt').read_text(), m)
            self.assertEqual(store.member(m)['cwd'], self.windows[m]['cwd'])
        self.assertFalse((self.project / 'same.txt').exists())

    def test_TREE07_registration_failure_keeps_dirty_tree_and_starts_nothing(self):
        original = Store.configure_git
        created = []

        def fail_after_creation(store, repo, worktrees=None):
            if worktrees:
                path = Path(worktrees['a']['path'])
                self.assertTrue((path / '.git').is_file())
                self.assertTrue(path.is_relative_to(self.project))
                marker = path / 'unsaved.txt'
                marker.write_text('现场未提交', encoding='utf8')
                created.append(marker)
                raise PairError('fixture registration failure')
            return original(store, repo, worktrees)

        with patch.object(Store, 'configure_git', fail_after_creation):
            with self.assertRaisesRegex(PairError, 'fixture registration failure'):
                self.run_cli('A', 'start', '--project', str(self.project), '--goal', '登记中断')
        self.fake_bridge.assert_not_called()
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].read_text(encoding='utf8'), '现场未提交')
        path = next((self.project / '.codex-pair/state').glob('*/state.sqlite3'))
        store = Store(path.parent.name, state_root=path.parent.parent)
        self.assertFalse(store.visible_members())
        with store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone()[0], 0)
            intent = json.loads(db.execute(
                "SELECT value FROM pair_settings WHERE key LIKE 'managed_tree:%'").fetchone()[0])
            self.assertEqual(intent['state'], 'ready')
            self.assertEqual(Path(intent['path']), created[0].parent)


class RevisionRaceTests(unittest.TestCase):
    base = test_managed_review.ManagedReviewTests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    stage_helper = base.stage_helper
    review = base.review
    revise = test_check_contract_revision.ContractRevisionTests.revise

    def test_CONTRACT09_late_revision_cannot_mix_contracts_during_review(self):
        helper = self.stage_helper()
        helper.delivered()
        original = [{'name': 'unit', 'command': 'python -m unittest'}]
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET required_checks=? WHERE id='api'", (json.dumps(original),))
        self.stage = helper.submit()
        self.checks = [dict(name='unit', command='python -B -m unittest', required=True,
                            argv=['python', '-B', '-m', 'unittest'])]
        finish = self.store.finish_review
        ready, release = Event(), Event()

        def at_settlement(*args, **kwargs):
            ready.set()
            if not release.wait(10):
                raise AssertionError('审核结算超时')
            return finish(*args, **kwargs)

        with patch.object(self.store, 'finish_review', at_settlement), ThreadPoolExecutor(2) as pool:
            pending = pool.submit(self.review, self.stage, 'passed')
            try:
                if not ready.wait(5):
                    pending.result(timeout=1)
                    self.fail('未进入结算')
                with self.assertRaisesRegex(PairError, 'Exact terminal stage required'):
                    self.revise()
                revision = pool.submit(self.revise)
            finally:
                release.set()
            pending.result(timeout=10)
            with self.assertRaisesRegex(PairError, 'Exact terminal stage required'):
                revision.result(timeout=10)
        task = self.store.task('api')
        self.assertEqual(task['requirements_version'], 1)
        self.assertEqual(json.loads(task['required_checks']), original)
        with self.store.transaction() as db:
            row = db.execute('SELECT status,requirements_version,digest FROM review_stages').fetchone()
            self.assertEqual(tuple(row), ('passed', 1, self.stage['digest']))
