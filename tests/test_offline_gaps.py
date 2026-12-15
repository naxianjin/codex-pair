"""RC7 之后的离线缺口验证。所有可写状态都来自临时夹具。"""
import copy
import hashlib
import json
from pathlib import Path
import re
import unittest
from urllib.parse import unquote, urlsplit

from scripts import pair, pair_audit_adapter as adapter
from scripts.install_skill import package_manifest
from scripts.pair_core import Daemon, PairError, Store
from tests import test_assistance
from tests import test_audit_adapter, test_delegation, test_integration
from tests import test_core, test_team, test_recovery_v14, test_auxiliary_v14
from scripts.pair_diagnostics import diagnose
from tests.recovery_fixture import resume_for_test
from tests.test_rc_offline import race


class QuestionTests(unittest.TestCase):
    base = test_delegation.DelegationTests
    setUp = base.setUp
    tearDown = base.tearDown
    enable = base.enable
    binding = base.binding

    def ask(self, name):
        return self.store.send('B', 'A', name, kind='question', dedupe_key=name)['id']

    def escalate(self, key, reason='请确认目标'):
        return self.store.question_state(*self.binding('A'), key, 'needs_user', reason)

    def test_FLOW05_concurrent_escalations_emit_one_notification(self):
        self.enable()
        key = self.ask('目标')
        results = race(lambda _: self.escalate(key))
        self.assertCountEqual([r['notify_user'] for r in results], [True, False])
        self.store = Store('test', home=self.home)
        self.assertTrue(self.escalate(key, '重试')['duplicate'])
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='question_outcome'").fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT reason FROM delegation_questions WHERE id=?',
                                        (key,)).fetchone()[0], '请确认目标')
        self.assertTrue(self.escalate(self.ask('另一决定'))['notify_user'])
        with self.assertRaisesRegex(PairError, 'Reviewer required'):
            self.store.question_state(*self.binding('B'), key, 'needs_user', '无权转交')
        self.store.delegation_policy(*self.binding('A'), '用户撤权')
        with self.assertRaisesRegex(PairError, 'Question cancelled'):
            self.escalate(key)

    def test_FLOW05_loop_stop_and_manual_escalation_share_notification(self):
        self.enable()
        for n in range(2):
            key = self.ask(str(n))
            self.store.send('A', 'B', '待核实', kind='reply', reply_to=key)
        self.assertFalse(self.escalate(key)['notify_user'])
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='question_loop_stopped'").fetchone()[0], 1)
            self.assertFalse(db.execute("SELECT 1 FROM events WHERE kind='question_outcome'").fetchone())

    def test_FLOW05_adopted_reply_cannot_reopen(self):
        self.enable()
        key = self.ask('方案')
        self.store.send('A', 'B', '采用原方案', kind='reply', reply_to=key, progress_note='已确认')
        self.store.question_state(*self.binding('B'), key, 'adopted', '已执行')
        with self.assertRaisesRegex(PairError, 'already resolved'):
            self.escalate(key)


def local_links(root):
    """只检查发行清单内 Markdown 正文中的相对文件链接，不访问外部地址。"""
    files = package_manifest(root)
    links = []
    for name in files:
        if not name.endswith('.md'):
            continue
        path = root / name
        content = re.sub(r'(?ms)^`{3}.*?^`{3}', '', path.read_text(encoding='utf8'))
        for raw in re.findall(r'\]\(([^)\n]+)\)', content):
            url = urlsplit(raw)
            if url.scheme or url.netloc or not url.path:
                continue
            target = (path.parent / unquote(url.path)).resolve()
            if not target.is_relative_to(root) or target.relative_to(root).as_posix() not in files:
                raise ValueError(f'{name} 引用缺失或越界 {raw}')
            links.append((name, raw))
    return links


class AssetTests(unittest.TestCase):
    base = test_audit_adapter.AuditAdapterTests
    setUp = base.setUp
    adapt = base.adapt
    finding = base.finding

    def refresh(self, name):
        path = self.root / 'package-manifest.json'
        data = json.loads(path.read_bytes())
        data['files'][name] = hashlib.sha256((self.root/name).read_bytes()).hexdigest()
        path.write_text(json.dumps(data), encoding='utf8')

    def test_PACKAGE02_missing_link_and_unsupported_platform_are_explicit(self):
        self.assertTrue(local_links(Path(__file__).resolve().parents[1]))
        (self.root/'SKILL.md').write_text('[缺页](references/missing.md)', encoding='utf8')
        self.refresh('SKILL.md')
        with self.assertRaisesRegex(ValueError, 'SKILL.md.*references/missing.md'):
            local_links(self.root)
        result = adapter.dependency_status(platform_name='unsupported', root=self.root)
        self.assertEqual(result['reason'], 'unsupported_platform')
        for flag in ('capability_verified', 'executed', 'installed'):
            self.assertFalse(result[flag])

    def test_UPSTREAM01_license_and_asset_blobs_match_fixed_commits(self):
        lock = adapter.load_assets(self.root)['upstreams']
        licensed = set()
        for item in lock['files']:
            self.assertEqual(item['commit'], adapter.UPSTREAM_COMMITS[item['source']])
            data = (self.root/item['path']).read_bytes()
            blob = b'blob ' + str(len(data)).encode() + b'\0' + data
            self.assertEqual(hashlib.sha1(blob).hexdigest(), item['git_blob'])
            self.assertEqual(hashlib.sha256(data).hexdigest(), item['sha256'])
            if item['path'].startswith('licenses/'):
                self.assertIn(b'License', data)
                licensed.add(item['source'])
        self.assertEqual(licensed, set(adapter.UPSTREAM_COMMITS))
        name = lock['files'][0]['path']
        (self.root/name).write_bytes(b'changed')
        self.refresh(name)
        with self.assertRaisesRegex(adapter.AuditAdapterError, 'digest mismatch'):
            adapter.load_assets(self.root)

    def test_UPSTREAM01_changed_upstream_revision_rejected_even_if_repacked(self):
        name = 'assets/upstream-lock.json'
        path = self.root / name
        lock = json.loads(path.read_bytes())
        lock['files'][0]['commit'] = 'b' * 40
        path.write_text(json.dumps(lock), encoding='utf8')
        self.refresh(name)
        with self.assertRaisesRegex(adapter.AuditAdapterError, 'digest mismatch'):
            adapter.load_assets(self.root)

    def test_REPORT01_track_verdict_mapping_never_implies_formal_pass(self):
        for track in ('ocr', 'cloudflare'):
            self.context['track'] = track
            self.raw['context'] = copy.deepcopy(self.context)
            if track == 'cloudflare':
                self.raw['coverage_ledger'] = [{'coverage_id': 'unit-1', 'status': 'covered'}]
            for verdict in ('confirmed', 'needs_validation', 'rejected'):
                self.raw['findings'] = [dict(self.finding(), verdict=verdict)]
                self.raw['verdict'] = 'passed'
                result = self.adapt()
                self.assertEqual(result['adapted_report']['findings'][0]['verdict'], verdict)
                facts = result['validation']
                self.assertFalse(facts['eligible_for_settlement'])
                if verdict != 'rejected':
                    self.assertIn('unsupported_pass_claim', facts['errors'])
                else:
                    self.assertFalse(any('finding_needs_validation' in s for s in facts['needs_validation']))
                if track == 'cloudflare':
                    self.assertEqual(len(facts['required_validations']), 2)


class MultiBatchTests(unittest.TestCase):
    base = test_integration.IntegrationTests
    setUp = base.setUp
    tearDown = base.tearDown
    commit = base.commit
    arguments = base.arguments

    def deliver_batch(self, name, path, sha, dependencies=()):
        self.store.assign(name, '分批交付', 'B', [path], dependencies=list(dependencies))
        msg = next(m for m in self.store.status()['messages']
                   if m['kind']=='task' and m['task_id']==name)
        actor = self.store.member('B')
        binding = 'B', actor['session_uuid'], actor['cwd']
        for dependency in dependencies:
            key = 'delivery:' + dependency
            page = self.store.read_delivery(*binding, key)
            self.store.ack_delivery(*binding, key, page['digest'])
        claim = self.store.claim(*binding, message_id=msg['id'])
        self.store.complete(*binding, msg['id'], claim['claim_token'], '已完成', commits=[sha])
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET remote_status='completed',delivery_status='accepted',process_status='completed' WHERE task_id=?", (name,))

    def test_S16_two_batches_preserve_original_branch_and_no_reapply(self):
        a = Path(self.trees['a']['path'])
        b = Path(self.trees['b']['path'])
        git = test_integration.git
        original = git(self.project, 'rev-parse', 'HEAD')
        marker = self.project / 'unrelated.txt'
        marker.write_bytes(b'user change')
        for n in range(2):
            if n and self.store.status()['pair']['status'] == 'paused':
                resume_for_test(self.store)
            name = 'step'+str(n)
            path = name+'.txt'
            sha = self.commit('B', path, name)
            self.deliver_batch(name, path, sha, ['step0'] if n else [])
            result = pair.execute(self.arguments('integrate', '--task', name))
            self.assertTrue(result['success'])
            current = git(a, 'rev-parse', 'HEAD')
            self.assertEqual((a/path).read_text(), name)
            self.assertEqual(pair.execute(self.arguments('integrate', '--task', name)), result)
            self.assertEqual(git(a, 'rev-parse', 'HEAD'), current)
            self.assertEqual(git(b, 'rev-parse', 'HEAD'), sha)
            self.assertEqual(git(self.project, 'rev-parse', 'HEAD'), original)
            self.assertEqual(marker.read_bytes(), b'user change')
        self.assertEqual(git(a, 'rev-list', '--count', original+'..HEAD'), '2')
        self.assertEqual(git(a, 'tag'), '')
        self.assertEqual(git(a, 'remote'), '')


class StateTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    tearDown = test_core.CoreTests.tearDown
    actor = test_recovery_v14.RecoveryV14Tests.actor
    task = test_core.CoreTests.task
    window = test_team.TeamTests.window
    join = test_team.TeamTests.join
    supersession_fixture = test_recovery_v14.RecoveryV14Tests.supersession_fixture

    def test_TREE04_handed_back_a_keeps_b_and_d_visible_as_blockers(self):
        self.join(3, 'C')
        self.join(4, 'D')
        self.store.assign('a', '协调任务', 'A', ['a'])
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET remote_status='completed',delivery_status='accepted',process_status='completed' WHERE task_id='a'")
        self.store.setting('quota_state:B', 'saving')
        self.store.setting('quota_state:D', 'exhausted')
        for m in 'BD':
            self.store.assign('job'+m, '保留排队', m, [m])
        self.store.release_task_boundary(*self.actor(), 'a', '安全交回')
        self.store.schedule()
        state = diagnose(self.store.state_root, 'test')
        blockers = {r['member'] for r in state['reasons'] if r['code']=='QUOTA_UNAVAILABLE'}
        self.assertEqual(blockers, {'B', 'D'})
        self.assertEqual(self.store.task('a')['status'], 'handed_back')
        for m in 'BD':
            self.assertEqual(self.store.task('job'+m)['status'], 'pending')

    def test_BLOCK01_progress_on_third_round_does_not_block_task(self):
        self.task()
        for i in range(3):
            q = self.store.send('A', 'B', '问题'+str(i), kind='question', task_id='first')
            self.store.send('B', 'A', '处理结果', kind='reply', task_id='first', reply_to=q['id'],
                            progress_note='已核对交付并解决原问题' if i==2 else None)
        self.assertEqual(self.store.task('first')['no_progress_rounds'], 0)
        self.assertFalse([m for m in self.store.status()['messages'] if m['kind']=='blocked'])

    def test_SUPER04_other_pair_cannot_reuse_stage_or_resume_stopped_source(self):
        expected, coverage = self.supersession_fixture(whole_task=True)
        self.store.control('stopped')
        other_home = self.root / 'other-home'
        other_home.mkdir()
        other = Store.initialize('other', str(self.project), 'a'*40, home=other_home)
        for m in 'AB':
            other.join(*self.actor(m), backend='queue', owned=False,
                       proof={'id':self.sessions[m], 'cwd':self.directories[m]})
        with self.assertRaises(PairError):
            other.supersede_obligations(*self.actor(), 'old', 'new-stage', expected,
                                        coverage=coverage, idempotency_key='foreign')
        for s in (self.store, other):
            with s.transaction() as db:
                self.assertFalse(db.execute('SELECT 1 FROM obligation_supersessions').fetchone())
        self.assertEqual(self.store.status()['pair']['status'], 'stopped')


class TimeoutTests(unittest.TestCase):
    base = test_delegation.DelegationTests
    setUp = base.setUp
    tearDown = base.tearDown
    enable = base.enable
    binding = base.binding
    request = base.request
    event = base.event
    expire = base.expire

    def test_COUNT02_pause_after_timeout_does_not_rewrite_first_failure(self):
        self.enable()
        first = self.request()
        self.expire(first)
        self.store.prepare_approval_retry(*self.binding('A'), first['id'], '确认未执行')
        second = self.request(turn='b-2')
        self.store.control('paused')
        self.store = Store('test', home=self.home)
        resume_for_test(self.store)
        with self.store.transaction() as db:
            rows = {r['id']: r for r in db.execute('SELECT * FROM approval_requests')}
            self.assertEqual((rows[first['id']]['attempt'], rows[first['id']]['status']), (1, 'expired'))
            retry = rows[second['id']]
            self.assertEqual(retry['previous_id'], first['id'])
            self.assertEqual((retry['status'], retry['retry_state']), ('expired', 'cancelled'))
            self.assertEqual(len(rows), 2)


class HistoryTests(unittest.TestCase):
    base = test_recovery_v14.RecoveryV14Tests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    enable = base.enable
    fixture = base.fixture

    def transfer(self):
        self.fixture()
        ref = self.store.register_recovery_relation(*self.actor(), 'repair', [], ['stage-old-one'],
                                                    'original', '旧阶段缺项')
        stable = ref['id']
        with self.store.transaction() as db:
            for i in range(3):
                key = 'round'+str(i)
                self.store._start_recovery_attempt(db, 'coordination', stable, key, {})
                self.store._finish_recovery_attempt(db, 'coordination', stable, key, 'failed', {})
        self.store.control('stopped')
        before = self.store.path.read_bytes()
        home = self.root/'new-profile'
        home.mkdir()
        new = Store.initialize('next', str(self.project), 'a'*40, home=home)
        for m, old in [('A','B'), ('B','A')]:
            new.join(m, self.sessions[old], self.directories[old], backend='queue', owned=False,
                     proof={'id':self.sessions[old], 'cwd':self.directories[old]})
        new.assign('fix2', '新修复名', 'B', ['fix'], task_kind='repair')
        new.assign('blocked2', '目标', 'A', ['target'])
        actor = ('A', self.sessions['B'], self.directories['B'])
        for _ in range(2):
            result = new.import_recovery_history(*actor, self.store.state_root, 'test', stable,
                                                 'fix2', '接收旧阶段的三轮记录')
            self.assertFalse(result['permissions_imported'])
            self.assertEqual(result['source_pair'], 'test')
        self.assertEqual(self.store.path.read_bytes(), before)
        return new, actor, stable

    def test_BLOCK02_import_keeps_three_attempts_without_old_authority(self):
        new, actor, stable = self.transfer()
        record = new.register_recovery_relation(*actor, 'fix2', ['blocked2'], [], 'original',
                                                '沿用原根因', source_stable_id=stable)
        self.assertEqual(record['id'], stable)
        with new.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM recovery_attempts').fetchone()[0], 3)
            self.assertFalse(db.execute('SELECT 1 FROM recovery_policies WHERE enabled=1').fetchone())
        with self.assertRaisesRegex(PairError, 'budget exhausted'):
            with new.transaction() as db:
                new._start_recovery_attempt(db, 'coordination', stable, 'renamed', {})
        with self.assertRaises(PairError):
            new.register_recovery_relation(*actor, 'fix2', ['blocked2'], [], 'different',
                                           '改名', source_stable_id=stable)

    def test_BLOCK02_first_import_cannot_silently_change_root_cause(self):
        new, actor, stable = self.transfer()
        with self.assertRaisesRegex(PairError, 'identity'):
            new.register_recovery_relation(*actor, 'fix2', ['blocked2'], [], 'different',
                                           '不同问题', source_stable_id=stable)


class PoolTests(unittest.TestCase):
    base = test_auxiliary_v14.AuxiliaryTests
    setUp = base.setUp
    tearDown = base.tearDown
    candidate = base.candidate
    actor = base.actor
    reserve = base.reserve
    queue = base.queue
    start_fixture = base.start_fixture
    end_fixture = base.end_fixture

    def test_POOL04_a_can_split_cycle_without_releasing_unknown(self):
        target = self.queue('parent')
        ticket = self.reserve('parent')
        self.start_fixture(ticket)
        self.queue('cycle', candidate=target, parent_task='parent', dependencies=['parent'])
        with self.assertRaisesRegex(PairError, 'execution unresolved'):
            self.store.wait_auxiliary(*self.actor(), 'parent', ['cycle'], '尚未结束')
        self.assertEqual(self.store.auxiliary_status(*self.actor())['active_slots'], 1)
        self.end_fixture(ticket)
        with self.assertRaisesRegex(PairError, 'dependency cycle'):
            self.store.wait_auxiliary(*self.actor(), 'parent', ['cycle'], '循环依赖')
        self.queue('split', candidate=target, parent_task='parent')
        self.store.wait_auxiliary(*self.actor(), 'parent', ['split'], '先独立核对，再接续父任务')
        child = self.reserve('split')
        self.start_fixture(child)
        self.store.auxiliary_unknown(*self.actor(), child['execution_id'], child['lease'], '失去回执')
        with self.assertRaises(PairError):
            self.reserve('parent')
        state = self.store.auxiliary_status(*self.actor())
        self.assertEqual(state['active_slots'], 1)
        self.assertEqual(state['audits'][0]['charged'], 2)


    formal_parent_fixture = base.formal_parent_fixture
    settled_auxiliary_fixture = base.settled_auxiliary_fixture

    def test_AUTH03_integration_author_and_original_author_are_both_excluded(self):
        source = self.candidate()
        self.assertEqual(self.settled_auxiliary_fixture(source)['verdict'], 'passed')
        with self.store.transaction() as db:
            db.execute("""INSERT INTO integrations(id, task_id, receiver, commits_json, status, created, updated)
                        VALUES('joined','product','A','[]','completed',1,1)""")
        stage = self.store.integration_candidate(
            *self.actor(), [source['stage_id']], {'kind':'commit','head':'c'*40}, [],
            {'objective':'整合', 'acceptance':['回归通过'], 'environment':{}, 'lockfiles':[],
             'baseline':'a'*40, 'required_checks':[{'name':'unit','command':'python -B check.py'}]})
        target = self.store.register_audit(*self.actor(), 'integration-audit', stage['id'],
                                           tracks=['ocr'], coverage_units=[{'id':'source','track':'ocr','required':True}])
        self.queue('integration-review', candidate=target, role='final_verification')
        ticket = self.reserve('integration-review')
        for m in 'AB':
            with self.store.transaction() as db, self.assertRaisesRegex(PairError, 'Independent reviewer'):
                task = self.store._auxiliary_task(db, 'integration-review')
                self.store._auxiliary_independent(db, target, task, self.sessions[m])
            with self.assertRaisesRegex(PairError, 'identity mismatch|Independent reviewer'):
                self.start_fixture(ticket, context=self.sessions[m])
        self.start_fixture(ticket)
        with self.store.transaction() as db:
            self.assertEqual(self.store._auxiliary_execution(db, ticket['execution_id'], ticket['lease'])['charged'], 1)


class DispatchTests(unittest.TestCase):
    base = test_assistance.AssistanceTests
    setUp = base.setUp
    tearDown = base.tearDown
    binding = base.binding
    request = base.request
    task = base.task
    payload = base.payload

    def test_S11_older_business_waits_for_coordinator_question(self):
        self.store.assign('local', '已有任务', 'A', ['a'])
        question = self.store.send('B', 'A', '需要协调', kind='question')
        transport = test_core.FakeTransport(self.store)
        daemon = Daemon(self.store, transport)
        self.assertTrue(daemon.dispatch_one())
        self.assertEqual(transport.calls[0][1]['id'], question['id'])
        self.assertFalse(daemon.dispatch_one())
        self.assertEqual(len(transport.calls), 1)

    def test_S18_unknown_assistance_preserves_workspace_after_restart(self):
        _, _, request = self.request()
        owned = self.store.claim(*self.binding('A'), message_id=request['message_id'])
        self.store.begin_execution(*self.binding('A'), 'req1', owned['claim_token'], request['digest'], '核对授权')
        self.store.send('A', 'B', '不能重做原业务')
        self.store = Store('test', home=self.home)
        self.assertFalse(Daemon(self.store, test_core.FakeTransport(self.store)).dispatch_one())
        self.store.finish_execution(*self.binding('A'), 'req1', owned['claim_token'], 'unknown',
                                    {'summary':'未收到回执'})
        self.assertEqual(self.store.task('work')['status'], 'waiting_execution')
        with self.assertRaises(PairError):
            self.store.begin_execution(*self.binding('A'), 'req1', owned['claim_token'], request['digest'], '再次尝试')
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT status FROM execution_requests').fetchone()[0], 'unknown')

    def test_PAUSE10_offline_coordinator_cannot_be_impersonated_by_worker(self):
        self.store.control('paused')
        self.store.assign('safe', '已授权独立任务', 'B', ['safe'])
        req = self.store.request_resume(*self.binding('B'), instruction='继续', idempotency_key='resume')
        self.store._recovery_evidence_adapter = test_recovery_v14.EvidenceFixture(
            source_is_current_user_instruction=True, all_required_gates_verified=True)
        with self.store.transaction() as db:
            db.execute("UPDATE members SET online=0 WHERE id='A'")
        with self.assertRaises(PairError):
            self.store.reconcile_resume(*self.binding('B'), req['id'], tasks=['safe'])
        with self.store.transaction() as db:
            self.assertEqual(self.store._option(db, 'approval_authority', 'A'), 'A')
            self.assertTrue(self.store._recovery_gate(db, member='B', task_id='safe'))

    def test_S09_repeated_polling_does_not_create_silent_subtasks(self):
        msg, claim = self.task()
        for _ in range(3):
            self.store = Store('test', home=self.home)
            self.store.schedule()
        self.assertEqual([x['id'] for x in self.store.status()['tasks']], ['work'])
        self.assertEqual(self.store.message(msg['id'])['claim_token'], claim['claim_token'])


class RecoveryTests(unittest.TestCase):
    base = test_recovery_v14.RecoveryV14Tests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    enable = base.enable
    fixture = base.fixture
    queued = base.queued

    def test_REC09_duplicate_manifest_with_changed_scope_cannot_borrow_result(self):
        original, proposal = self.queued()
        proposal['blocker_snapshot_digest'] = diagnose(
            self.store.state_root, 'test', task_id='repair')['state_digest']
        for i, change in enumerate(({}, {'check_contract_digest':'d'*64}, {'purpose':'改目标'})):
            with self.assertRaisesRegex(PairError, 'already registered'):
                self.store.propose_review_recovery(
                    *self.actor(), dict(proposal, **change), idempotency_key='again'+str(i))
        with self.store.transaction() as db:
            rows = db.execute('SELECT id,status FROM recovery_requests').fetchall()
            self.assertEqual([tuple(row) for row in rows], [(original['id'], 'queued')])

    def test_BLOCK01_third_recovery_pass_keeps_original_obligations(self):
        request, proposal = self.queued()
        with self.store.transaction() as db:
            for i in range(2):
                self.store._start_recovery_attempt(db, 'coordination', proposal['stable_blocker'], str(i), {})
                self.store._finish_recovery_attempt(db, 'coordination', proposal['stable_blocker'], str(i), 'failed', {})
        claim = self.store.claim_review_recovery(*self.actor(), request['id'])
        self.store._recovery_evidence_adapter = test_recovery_v14.EvidenceFixture(
            explicit_admission_cycle=True, isolation_verified=True, executor_gates_verified=True,
            resources_available=True, identity_current=True, execution_terminal=True,
            official_dual_receipts=True, contract_satisfied=True, files_unchanged=True, independent_review=True)
        start = self.store.begin_review_recovery(*self.actor(), request['id'], claim['token'])
        result = self.store.finish_review_recovery(*self.actor(), request['id'], claim['token'],
                                                   epoch=start['epoch'], report={'verdict':'passed'})
        self.assertEqual(result['status'], 'review_passed')
        self.assertEqual(self.store.recovery_status(*self.actor())['counts'][0]['attempts'], 3)
        for task in ('old-one','old-two'):
            self.assertEqual(self.store.task(task)['status'], 'needs_validation')
