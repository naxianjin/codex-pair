"""RC8 隔离验收。外部审核证明使用夹具，不接触真实账号。"""
import copy
import json
import time
import hashlib
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts.pair_core import Store, PairError, FileLock, Daemon
from scripts.pair_recovery import digest
from tests import test_recovery_v14, test_core, test_watchdog_v14, test_assistance, test_managed_review
from tests.test_rc_offline import race


class ReuseTests(unittest.TestCase):
    base = test_recovery_v14.RecoveryV14Tests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    supersession_fixture = base.supersession_fixture

    def prepare(self, partial=False):
        self.supersession_fixture(whole_task=True)
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET task_kind='repair' WHERE id='new'")
            db.execute("""INSERT INTO tasks(id,title,body,assignee,allowed_paths,status,acceptance,
                       required_checks,created,updated)
                       SELECT 'other',title,body,assignee,allowed_paths,status,acceptance,required_checks,
                       created,updated FROM tasks WHERE id='old'""")
            db.execute("""INSERT INTO review_stages(id,task_id,version,requirements_version,artifact,digest,
                       contributors,checks,payload,status,verdict,evidence,created,updated)
                       SELECT 'other-stage','other',1,1,artifact,?,contributors,checks,payload,status,verdict,
                       evidence,created,updated FROM review_stages WHERE id='old-stage'""", ('c'*64,))
            stage = db.execute("SELECT * FROM review_stages WHERE id='new-stage'").fetchone()
            payload = json.loads(stage['payload'])
            env = dict(environment={'platform':'fixture'}, lockfiles=['fixed'], baseline='a'*40)
            payload.update(env)
            for task in ('old','other'):
                original = db.execute('SELECT payload FROM review_stages WHERE task_id=?', (task,)).fetchone()
                material = dict(json.loads(original[0]), allow_review_reuse=True, **env)
                db.execute('UPDATE review_stages SET payload=? WHERE task_id=?',(json.dumps(material),task))
            entry = copy.deepcopy(payload['supersedes'][0])
            entry.update(source_task='other', source_digest=self.store._remaining_source(db,'other')[1])
            entry['source_obligations'] = {k.replace('old-stage','other-stage'):v
                                           for k,v in entry['source_obligations'].items()}
            for item in entry['coverage']:
                item['old'] = item['old'].replace('old-stage','other-stage')
            if partial:
                entry['coverage'].pop()
            payload['supersedes'].append(entry)
            paths = json.loads(db.execute("SELECT allowed_paths FROM tasks WHERE id='new'").fetchone()[0])
            self.fixed = digest(dict(task='new',requirements_version=1,allowed_paths=paths,
                                     artifact={},contributors=[],checks=[],payload=payload))
            db.execute("UPDATE review_stages SET digest=?,payload=? WHERE id='new-stage'",
                       (self.fixed,json.dumps(payload)))
            producer = self.store._option(db,'reviewer_producer:formal-execution')
            producer['binding']['digest'] = self.fixed
            self.store._put(db,'reviewer_producer:formal-execution',producer)
            db.execute("""UPDATE events SET data=json_set(data,'$.digest',?)
                       WHERE kind='review_effective_verdict'""",(self.fixed,))
        self.stable = self.store.register_recovery_relation(
            *self.actor(),'new',['old','other'],[],'same-cause','同一批修复的两个目标')['id']

    def plan(self, task='old'):
        return self.store.plan_review_reuse(*self.actor(),self.stable,'new-stage',self.fixed,task)

    def state(self):
        return {p['task']:p for p in self.store.review_reuse_status(*self.actor())['plans']}

    def tick(self):
        with self.store.transaction() as db:
            self.store._recovery_tick(db)

    def test_REC09_one_formal_execution_two_independent_settlements(self):
        self.prepare()
        self.plan()
        self.tick()
        with self.store.transaction() as db:
            self.assertTrue(self.store._task_obligation_satisfied(db,'old'))
            self.assertFalse(self.store._task_obligation_satisfied(db,'other'))
        self.plan('other')
        self.store = Store('test',home=self.home)
        race(lambda _: self.tick())
        self.assertTrue(self.plan('other')['duplicate'])
        state = self.state()
        self.assertTrue(all(state[k]['effective'] for k in ('old','other')))
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM obligation_supersessions').fetchone()[0],2)
            self.assertEqual(db.execute("SELECT count(*) FROM recovery_outbox WHERE id LIKE 'reuse:%'").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='review_effective_verdict'").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM review_stages WHERE status='needs_validation'").fetchone()[0],2)

    def test_STATE03_incomplete_second_mapping_never_releases_it(self):
        self.prepare(partial=True)
        self.plan()
        self.plan('other')
        self.tick()
        state = self.state()
        self.assertTrue(state['old']['effective'])
        self.assertIn('Incomplete obligation',state['other']['reason'])
        with self.store.transaction() as db:
            self.assertFalse(self.store._task_obligation_satisfied(db,'other'))

    def test_PAUSE15_evidence_drift_invalidates_reference(self):
        self.prepare()
        self.plan()
        self.tick()
        with self.store.transaction() as db:
            db.execute("UPDATE review_stages SET evidence='{}' WHERE id='new-stage'")
        self.assertFalse(self.state()['old']['effective'])

    def test_PAUSE15_environment_and_legacy_contract_refused(self):
        self.prepare()
        for raw in ('{}','{"baseline":"different","lockfiles":[],"environment":{}}'):
            with self.store.transaction() as db:
                db.execute("UPDATE review_stages SET payload=? WHERE id='old-stage'",(raw,))
            with self.assertRaisesRegex(PairError, 'environment changed'):
                self.plan()

    def test_REC10_cancel_before_settlement_and_scope_mismatch(self):
        self.prepare()
        with self.assertRaises(PairError):
            self.plan('new')
        with self.assertRaises(PairError):
            self.store.plan_review_reuse(*self.actor('B'),self.stable,'new-stage',self.fixed,'old')
        self.store.cancel_review_reuse(*self.actor(),self.plan()['id'])
        self.tick()
        self.assertEqual(self.state()['old']['state'],'cancelled')

    def test_SUPER01_precommit_waits_for_pass_and_notifies_once(self):
        self.prepare()
        with self.store.transaction() as db:
            db.execute("UPDATE review_stages SET status='pending', verdict=NULL WHERE id='new-stage'")
        self.plan()
        self.tick()
        self.assertEqual(self.state()['old']['state'],'pending')
        with self.store.transaction() as db:
            db.execute("UPDATE review_stages SET status='passed',verdict='passed' WHERE id='new-stage'")
        self.store.schedule()
        self.store.schedule()
        self.assertTrue(self.state()['old']['effective'])
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE dedupe_key LIKE 'recovery-outbox:reuse:%'").fetchone()[0],1)

    def test_REC10_authorization_change_blocks_pending_reuse(self):
        self.prepare()
        self.plan()
        self.store.setting('authorization_version',99)
        self.tick()
        self.assertIn('authority',self.state()['old']['reason'])

    def test_PAUSE15_unsupported_contract_cannot_be_opted_in_by_new_stage(self):
        self.prepare()
        with self.store.transaction() as db:
            db.execute("""UPDATE review_stages SET payload=json_remove(payload,'$.allow_review_reuse')
                          WHERE id='old-stage'""")
        with self.assertRaisesRegex(PairError, 'environment changed'):
            self.plan()

    def test_REC09_one_root_cannot_apply_to_an_unregistered_task(self):
        self.prepare()
        with self.store.transaction() as db:
            key = 'recovery_relation:'+self.stable
            data = self.store._option(db,key)
            data['blocked_tasks'] = ['old']
            self.store._put(db,key,data)
        self.plan()
        with self.assertRaisesRegex(PairError, 'scope mismatch'):
            self.plan('other')

    def test_STATE03_changed_payload_and_missing_producer_fail_closed(self):
        self.prepare()
        self.plan()
        with self.store.transaction() as db:
            db.execute("DELETE FROM pair_settings WHERE key='reviewer_producer:formal-execution'")
        self.tick()
        self.assertIn('producer',self.state()['old']['reason'])
        with self.store.transaction() as db:
            db.execute("UPDATE review_stages SET payload=json_set(payload,'$.baseline','changed') WHERE id='new-stage'")
        self.tick()
        self.assertIn('material mismatch',self.state()['old']['reason'])

    def test_SUPER01_cli_authorizes_only_one_task_and_pause_defers_settlement(self):
        from scripts import pair, pair_next_commands
        from types import SimpleNamespace
        import io
        self.prepare()
        def command(name, payload=None):
            args = [name,'--member','A','--session',self.sessions['A'],'--worktree',self.directories['A']]
            if payload:
                args.append('--input-stdin')
            with patch('sys.stdin',io.StringIO(json.dumps(payload))):
                return pair_next_commands.execute(self.store,pair.build_parser().parse_args(args),
                                                  SimpleNamespace(validate_actor=lambda *_: None))
        values = dict(stable_id=self.stable,replacement_stage='new-stage',
                      expected_digest=self.fixed,source_task='old')
        with self.assertRaises(ValueError):
            command('plan-review-reuse',dict(values,approved=True))
        plan = command('plan-review-reuse',values)
        self.store.control('paused')
        self.tick()
        result = command('review-reuse-status')
        self.assertEqual([r['state'] for r in result['plans']],['pending'])
        self.assertEqual(command('cancel-review-reuse',{'plan_id':plan['id']})['state'],'cancelled')


class QueueTests(unittest.TestCase):
    base = test_recovery_v14.RecoveryV14Tests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    enable = base.enable
    fixture = base.fixture
    queued = base.queued

    def prepare(self):
        req,_ = self.queued()
        self.ids = [req['id'],'second','third']
        with self.store.transaction() as db:
            for key in self.ids[1:]:
                # 每个排队事项独立登记，候选文件、权限和完整阅读条件相同。
                for table, field in [('recovery_requests','id'),('recovery_reads','recovery_id')]:
                    row = dict(db.execute('SELECT * FROM '+table+' WHERE '+field+'=?',(req['id'],)).fetchone())
                    row[field] = key
                    if field=='id':
                        row.update(stable_blocker=key,idempotency_key=key)
                    db.execute('INSERT INTO '+table+' VALUES('+','.join('?' for _ in row)+')',tuple(row.values()))

    def claim(self, index):
        return self.store.claim_review_recovery(*self.actor(),self.ids[index])

    def test_REC02_fifo_across_reopen_and_single_winner(self):
        self.prepare()
        self.assertEqual(self.claim(2)['ahead'], self.ids[0])
        self.store = Store('test',home=self.home)
        self.assertEqual(self.claim(1)['ahead'], self.ids[0])
        self.assertTrue(self.claim(0)['claimed'])
        self.assertEqual(self.claim(1)['reason'],'recovery_channel_occupied')
        self.store.revoke_review_recovery(*self.actor(),self.ids[0],reason='未开始，已撤回')
        self.assertEqual(self.claim(2)['ahead'], self.ids[1])
        self.assertTrue(self.claim(1)['claimed'])
        self.store.revoke_review_recovery(*self.actor(),self.ids[1],reason='撤回')
        self.assertTrue(self.claim(2)['claimed'])

    def test_REC02_expired_and_unread_do_not_starve_ready_item(self):
        self.prepare()
        with self.store.transaction() as db:
            db.execute('UPDATE recovery_requests SET expires_at=1 WHERE id=?',(self.ids[0],))
            db.execute("DELETE FROM recovery_reads WHERE recovery_id='second'")
        self.assertTrue(self.claim(2)['claimed'])

    def test_REC02_three_real_registrations_order_and_independent_work(self):
        from scripts.pair_diagnostics import diagnose
        first, proposal = self.queued()
        self.ids = [first['id']]
        for n in (1,2):
            root = self.project / ('candidate'+str(n))
            root.mkdir()
            file = root / 'patch.py'
            file.write_bytes(str(n).encode())
            proposal.update(candidate_root=str(root),manifest=[dict(path='patch.py',
                sha256=hashlib.sha256(file.read_bytes()).hexdigest())],
                blocker_snapshot_digest=diagnose(self.store.state_root,'test',task_id='repair')['state_digest'])
            request = self.store.propose_review_recovery(*self.actor(),proposal,idempotency_key='new'+str(n))
            self.ids.append(request['id'])
            self.store.authorize_review_recovery(*self.actor(),request['id'],request['digest'],basis='单独授权')
            self.store.read_review_recovery(*self.actor(),request['id'],limit=2000)
        self.assertEqual(self.claim(2)['ahead'],self.ids[0])
        self.assertTrue(self.claim(0)['claimed'])
        self.assertEqual(self.store.assign('independent','独立任务','A',['unrelated'])['status'],'active')
        self.store.revoke_review_recovery(*self.actor(),self.ids[0],reason='未启动撤回')
        self.assertEqual(self.claim(2)['ahead'],self.ids[1])
        self.assertTrue(self.claim(1)['claimed'])


class MonitorTests(unittest.TestCase):
    base = test_watchdog_v14.WatchdogTests
    setUp = base.setUp
    tearDown = base.tearDown
    configure = base.configure
    status = base.status

    def test_WATCH02_next_status_reports_exit_without_restarting(self):
        self.configure()
        with patch('scripts.pair_windows.bridge') as launch:
            with FileLock(self.store.directory/'watchdog.lock'):
                self.assertEqual(self.store.status()['watchdog']['loop_lock'],'held')
            view = Store('test',home=self.home).status()
            self.assertEqual(view['watchdog']['loop_lock'],'free')
            self.assertTrue(any('守护未确认' in item.get('reason','') for item in view['waiting']))
            launch.assert_not_called()
            self.store.control('stopped')
            self.assertFalse(self.store.status()['watchdog']['enabled'])


class PriorityTests(unittest.TestCase):
    base = test_assistance.AssistanceTests
    setUp = base.setUp
    tearDown = base.tearDown
    binding = base.binding
    request = base.request
    task = base.task
    payload = base.payload

    def test_S18_assistance_precedes_ordinary_note(self):
        self.store.send('B','A','普通进展',kind='note')
        _,_,request = self.request()
        transport = test_core.FakeTransport(self.store)
        self.assertTrue(Daemon(self.store,transport).dispatch_one())
        self.assertEqual(transport.calls[0][1]['id'],request['message_id'])


class ApprovalTests(unittest.TestCase):
    from tests.test_delegation import DelegationTests as base
    setUp = base.setUp
    tearDown = base.tearDown
    binding = base.binding
    enable = base.enable
    event = base.event
    request = base.request
    expire = base.expire

    def test_COUNT02_real_timeout_then_pause_then_new_authorization(self):
        from tests.recovery_fixture import resume_for_test
        self.enable()
        first = self.request()
        self.expire(first)
        self.store.prepare_approval_retry(*self.binding('A'),first['id'],'确认未执行')
        self.request(turn='paused')
        self.store.control('paused')
        resume_for_test(self.store)
        self.enable()
        self.store = Store('test',home=self.home)
        last = self.request(turn='last')
        self.expire(last)
        with self.store.transaction() as db:
            record = db.execute('SELECT attempt,retry_state FROM approval_requests WHERE id=?',(last['id'],)).fetchone()
            self.assertEqual(tuple(record),(2,'needs_user'))


class DispatchTests(unittest.TestCase):
    base = test_recovery_v14.RecoveryV14Tests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    enable = base.enable
    remaining_fixture = base.remaining_fixture

    def test_S28_initial_and_retry_do_not_send_changed_candidate(self):
        source, kwargs, _ = self.remaining_fixture(provider='openai')
        self.store.continue_remaining_work(*self.actor(), 'saved', 'remaining', source['source_digest'], **kwargs)
        path = self.root/'B'/'patch.py'
        original = path.read_bytes()
        path.write_bytes(b'changed')
        transport = test_core.FakeTransport(self.store)
        daemon = Daemon(self.store, transport)
        for state in ('pending', 'retry'):
            with self.store.transaction() as db:
                db.execute("UPDATE messages SET delivery_status=? WHERE task_id='remaining' AND kind='task'",(state,))
            daemon.dispatch_one()
            with self.store.transaction() as db:
                msg = db.execute("SELECT * FROM messages WHERE task_id='remaining' AND kind='task'").fetchone()
                self.assertEqual(msg['attempts'], 0)
                self.assertIn('Continuation blocked',msg['error'])
        self.assertFalse(any(m['task_id']=='remaining' and m['kind']=='task' for _,m in transport.calls))
        path.write_bytes(original)
        with self.store.transaction() as db:
            self.assertTrue(daemon._continuation_ready(db,msg))

    def test_PAUSE19_retirement_and_modified_workspace_preserve_user_file(self):
        source, kwargs, _ = self.remaining_fixture(provider='openai', pinned=True)
        self.store.control('paused')
        path = self.root/'B'/'patch.py'
        path.write_bytes(b'user edit')
        with self.store.transaction() as db:
            db.execute("UPDATE members SET lifecycle='retired' WHERE id='B'")
        with self.assertRaises(PairError):
            self.store.continue_remaining_work(*self.actor(), 'saved', 'remaining', source['source_digest'], **kwargs)
        self.assertEqual(path.read_bytes(), b'user edit')
        self.assertEqual(self.store.task('saved')['status'], 'handed_back')


class ManagedTests(unittest.TestCase):
    base = test_managed_review.ManagedReviewTests
    setUp = base.setUp
    tearDown = base.tearDown
    request = base.request
    release = base.release
    actor = base.actor

    def test_BLOCK05_native_timeout_survives_cancel_and_changed_authority(self):
        first = self.request()
        with self.store.transaction() as db:
            db.execute('UPDATE managed_permissions SET expires=?',(time.time()-1,))
            self.store.approval_tick(db)
        self.release()
        self.store.prepare_approval_retry(*self.actor(),first['id'],'已核实未执行')
        self.lease = self.store.acquire_reviewer(self.ticket['epoch'], self.proof['id'], self.proof)
        paused = self.request('turn-two')
        self.store.control('paused')
        with self.store.transaction() as db:
            db.execute("UPDATE collaborations SET status='running'")
            self.store._put(db,'authorization_version',self.store._authorization_version(db)+1)
        third = self.request('turn-three')
        with self.store.transaction() as db:
            db.execute('UPDATE managed_permissions SET expires=? WHERE id=?',(time.time()-1, third['id']))
            self.store.approval_tick(db)
            self.store.approval_tick(db)
            rows = {r['id']:r for r in db.execute('SELECT * FROM managed_permissions')}
            self.assertEqual(rows[paused['id']]['retry_state'],'cancelled')
            self.assertEqual(rows[third['id']]['retry_state'],'needs_user')
            self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE kind='blocked'").fetchone()[0],1)


class GitTests(unittest.TestCase):
    from tests.test_integration import IntegrationTests as base
    setUp = base.setUp
    tearDown = base.tearDown
    arguments = base.arguments
    commit = base.commit
    deliver = base.deliver

    def test_S13_only_integration_receiver_advances(self):
        from scripts import pair, pair_git
        from tests.test_integration import git
        third = pair_git.create_worktrees(str(self.project),'third','HEAD',roles=('c',))['c']
        self.store.configure_git(self.store.git_context()['repo'],{'c':third})
        session = '00000000-0000-0000-0000-000000000003'
        path = third['path']
        a = self.store.member('A')
        invitation = self.store.create_invite('A',a['session_uuid'],a['cwd'],target='C')
        window = dict(session_uuid=session,cwd=path,codex_home=str(self.home),
                      proof=dict(id=session,cwd=path,modelProvider='openai',model='gpt-test'))
        self.store.accept_invite(invitation,window,pair.worktree_proof(self.store,'C',path))
        marker = Path(path)/'user.txt'
        marker.write_bytes(b'local change')
        sha = self.commit('B','feature.py','result = 1')
        self.deliver(['feature.py'],[sha])
        positions = {m:self.store.member(m)['cwd'] for m in 'ABC'}
        def heads():
            return {m:git(p,'rev-parse','HEAD') for m,p in positions.items()}
        before = heads()
        self.assertTrue(pair.execute(self.arguments('integrate','--task','delivery'))['success'])
        after = heads()
        self.assertEqual([m for m in positions if before[m]!=after[m]],['A'])
        self.assertEqual(marker.read_bytes(),b'local change')
        self.assertFalse((Path(path)/'feature.py').exists())

    def test_TREE09_dirty_and_foreign_files_never_enter_authorized_delivery(self):
        from scripts import pair
        from tests.test_integration import git
        root = Path(self.trees['b']['path'])
        local = root/'untracked.txt'
        local.write_bytes(b'keep')
        before = git(self.trees['a']['path'],'rev-parse','HEAD')
        first = self.commit('B','allowed/code.py','feature')
        other = self.commit('B','other/change.txt','unrelated')
        self.deliver(['allowed/'],[first,other])
        with self.assertRaises((PairError,RuntimeError)):
            pair.execute(self.arguments('integrate','--task','delivery'))
        self.assertEqual(git(self.trees['a']['path'],'rev-parse','HEAD'),before)
        self.assertEqual(local.read_bytes(),b'keep')
        self.assertEqual((root/'other/change.txt').read_text(),'unrelated')


    def test_PAUSE19_branch_change_and_member_exit_preserve_edits(self):
        from tests.recovery_fixture import resume_for_test
        from tests.test_integration import git
        root = Path(self.trees['b']['path'])
        self.store.control('paused')
        marker = root/'user.txt'
        marker.write_bytes(b'original user edit')
        actor = self.store.member('A')
        def action(index):
            if not index:
                return git(root,'switch','-c','user-during-pause')
            return self.store.retire_member('A', actor['session_uuid'], actor['cwd'], 'B',
                                            execution_resolved=True, evidence='临时成员无在途任务')
        race(action)
        self.assertEqual(self.store.member('B')['lifecycle'],'retired')
        resume_for_test(self.store)
        self.assertEqual(self.store.member('B')['lifecycle'],'retired')
        self.assertEqual(git(root,'branch','--show-current'),'user-during-pause')
        self.assertEqual(marker.read_bytes(),b'original user edit')
        self.assertFalse(self.store.status()['messages'])


class EvidenceTests(unittest.TestCase):
    base = ReuseTests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    supersession_fixture = base.supersession_fixture
    prepare = base.prepare
    state = base.state
    tick = base.tick
    plan = base.plan

    def test_REC10_reopen_and_loss_of_one_original_does_not_affect_peer(self):
        self.prepare()
        self.plan()
        self.plan('other')
        self.tick()
        self.store = Store('test',home=self.home)
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET status='cancelled' WHERE id='old'")
        status = self.state()
        self.assertFalse(status['old']['effective'])
        self.assertTrue(status['other']['effective'])

    def test_STATE03_shared_report_without_required_receipt_releases_nothing(self):
        self.prepare()
        self.plan()
        self.plan('other')
        with self.store.transaction() as db:
            db.execute("""UPDATE review_stages SET evidence=json_set(evidence,'$.checks[0].evidence',json('[]'))
                       WHERE id='new-stage'""")
        self.tick()
        for entry in self.state().values():
            self.assertIn('checks missing',entry['reason'])
        with self.store.transaction() as db:
            self.assertFalse(db.execute('SELECT 1 FROM obligation_supersessions').fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM recovery_outbox WHERE id LIKE 'reuse:%'").fetchone())

    def test_REC09_report_producer_revoked_after_acceptance_invalidates_all_links(self):
        self.prepare()
        self.plan()
        self.plan('other')
        self.tick()
        with self.store.transaction() as db:
            db.execute("DELETE FROM pair_settings WHERE key='reviewer_producer:formal-execution'")
        self.assertEqual([r['effective'] for r in self.state().values()],[False,False])


class EligibilityTests(unittest.TestCase):
    base = test_recovery_v14.RecoveryV14Tests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    enable = base.enable
    fixture = base.fixture
    queued = base.queued
    running = base.running

    def test_REC06_invalid_provider_and_contributor_cannot_take_over(self):
        self.fixture()
        with self.store.transaction() as db:
            task = db.execute("SELECT * FROM tasks WHERE id='repair'").fetchone()
            reviewer = self.store._member(db,'A')
            self.store._independent_recovery_actor(db,reviewer,task)
            wrong = json.loads(reviewer['proof'])
            wrong.update(modelProvider='unsupported')
            with self.assertRaisesRegex(PairError,'Official GPT'):
                self.store._independent_recovery_actor(db,dict(reviewer,proof=json.dumps(wrong)),task)
            with self.assertRaisesRegex(PairError,'Independent recovery'):
                self.store._independent_recovery_actor(db,self.store._member(db,'B'),task)
            db.execute("UPDATE review_stages SET task_id='repair',contributors=? WHERE id='stage-old-one'",
                       (json.dumps([{'member':'A'}]),))
            with self.assertRaisesRegex(PairError,'Independent recovery'):
                self.store._independent_recovery_actor(db,reviewer,task)

    def test_REC06_started_or_unknown_cannot_be_reassigned(self):
        req, _, _, started = self.running()
        for state in ('running','unknown'):
            if state=='unknown':
                self.store._recovery_evidence_adapter = test_recovery_v14.EvidenceFixture(execution_terminal=False)
                self.store.reconcile_review_recovery(*self.actor(),req['id'])
            with self.assertRaisesRegex(PairError,'unresolved'):
                self.store.revoke_review_recovery(*self.actor(),req['id'],reason='试图换人')
            with self.assertRaisesRegex(PairError,'binding changed'):
                self.store.claim_review_recovery(*self.actor('B'),req['id'])
            with self.store.transaction() as db:
                old = self.store._recovery_request(db,req['id'])
                self.assertEqual((old['status'],old['execution_id']),(state,started['execution_id']))

    def test_BLOCK01_three_unsuccessful_rounds_never_start_a_fourth(self):
        req, proposal = self.queued()
        with self.store.transaction() as db:
            for n in ('one','two'):
                self.store._start_recovery_attempt(db,'coordination',proposal['stable_blocker'],n,{})
                self.store._finish_recovery_attempt(db,'coordination',proposal['stable_blocker'],n,'review_failed',{})
        claim = self.store.claim_review_recovery(*self.actor(),req['id'])
        self.store._recovery_evidence_adapter = test_recovery_v14.EvidenceFixture(
            explicit_admission_cycle=True, isolation_verified=True, executor_gates_verified=True,
            resources_available=True, identity_current=True, execution_terminal=True)
        run = self.store.begin_review_recovery(*self.actor(),req['id'],claim['token'])
        result = self.store.finish_review_recovery(*self.actor(),req['id'],claim['token'],
                                                   epoch=run['epoch'],report={'verdict':'needs_fix'})
        self.assertEqual(result['status'],'review_failed')
        self.store = Store('test',home=self.home)
        with self.assertRaisesRegex(PairError,'budget exhausted'):
            with self.store.transaction() as db:
                self.store._start_recovery_attempt(db,'coordination',proposal['stable_blocker'],'fourth',{})
        self.assertEqual(self.store.assign('free','无关任务','A',['free'])['status'],'active')

    def test_PAUSE10_unchecked_work_stays_blocked_when_a_goes_offline(self):
        for key in ('independent','unverified'):
            self.store.assign(key,key,'B',[key])
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET delivery_status='accepted',remote_status='completed',process_status='completed' WHERE task_id='independent'")
        req = self.store.request_resume(*self.actor('B'),instruction='继续',idempotency_key='continue')
        self.store._recovery_evidence_adapter = test_recovery_v14.EvidenceFixture(
            source_is_current_user_instruction=True,all_required_gates_verified=True)
        self.store.reconcile_resume(*self.actor(),req['id'],tasks=['independent'])
        with self.store.transaction() as db:
            db.execute("UPDATE members SET online=0 WHERE id='A'")
        self.store = Store('test',home=self.home)
        with self.store.transaction() as db:
            self.assertFalse(self.store._recovery_gate(db,member='B',task_id='independent'))
            self.assertTrue(self.store._recovery_gate(db,member='B',task_id='unverified'))
            self.assertEqual(self.store._option(db,'approval_authority','A'),'A')


class CapacityTests(unittest.TestCase):
    from tests.test_auxiliary_v14 import AuxiliaryTests as base
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    candidate = base.candidate
    queue = base.queue
    reserve = base.reserve
    start_fixture = base.start_fixture

    def test_TRACK01_registered_tracks_cannot_be_replaced_after_failed_report(self):
        target = self.queue()
        ticket = self.reserve()
        self.start_fixture(ticket)
        with self.store.transaction() as db:
            row = self.store._auxiliary_execution(db,ticket['execution_id'],ticket['lease'])
            report = dict(verdict='needs_fix',checks=[],findings=[])
            self.store._save_auxiliary_report(db,row,report,report,dict(errors=[],coverage_complete=True),
                                              dict(formal_checks_verified=True,fixture_only=True))
        with self.assertRaisesRegex(PairError,'scope immutable'):
            self.store.register_audit(*self.actor(),'renamed',target['stage_id'],tracks=['cloudflare'],
                                      coverage_units=[dict(id='new',track='cloudflare',required=True)])
        self.assertEqual(self.store.settle_audit(*self.actor(),target['id'])['verdict'],'needs_validation')

    def test_S25_coordination_and_last_verification_slot_survive_extra_search(self):
        target = self.queue('check',role='final_verification')
        self.queue('search',candidate=target,role='discovery')
        with self.store.transaction() as db:
            db.execute('UPDATE auxiliary_audits SET budget=1,completion_reserve=1')
        self.store.send('B','A','普通进展',kind='note')
        question = self.store.send('B','A','需要明确的协调决定',kind='question')
        transport = test_core.FakeTransport(self.store)
        dispatched, check = race(lambda i: self.reserve('check') if i else Daemon(self.store,transport).dispatch_one())
        self.assertTrue(dispatched)
        self.assertEqual(transport.calls[0][1]['id'],question['id'])
        self.assertIn('execution_id',check)
        with self.assertRaises(PairError):
            self.reserve('search')


class ReminderTests(unittest.TestCase):
    base = test_managed_review.ManagedReviewTests
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor

    def test_REC12_ten_minute_reminder_does_not_release_or_recharge(self):
        with self.store.transaction() as db:
            old = self.store._reviewer_row(db)
        start = old['last_progress']
        self.assertFalse(self.store.reviewer_reminder(now=start+599)['notify'])
        self.assertTrue(self.store.reviewer_reminder(now=start+600)['notify'])
        self.store = Store('test',home=self.home)
        self.assertFalse(self.store.reviewer_reminder(now=start+1200)['notify'])
        with self.store.transaction() as db:
            current = self.store._reviewer_row(db)
            for field in ('owner','state','execution_id','epoch'):
                self.assertEqual(current[field],old[field])
            self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE dedupe_key LIKE 'reviewer-stalled:%'").fetchone()[0],1)


class ImportTests(unittest.TestCase):
    from tests.test_offline_gaps import HistoryTests as base
    setUp = base.setUp
    tearDown = base.tearDown
    actor = base.actor
    enable = base.enable
    fixture = base.fixture
    transfer = base.transfer

    def test_BOOT02_repeated_import_has_stable_digest_and_cannot_pass_destination(self):
        new, actor, stable = self.transfer()
        with new.transaction() as db:
            initial = new._option(db,'recovery_import:'+stable)
        again = new.import_recovery_history(*actor,self.store.state_root,'test',stable,'fix2','复核来源')
        self.assertEqual(initial['source_digest'],again['source_digest'])
        self.assertEqual(again['origin']['origin_pair'],'test')
        self.assertFalse(again['permissions_imported'])
        with new.transaction() as db:
            self.assertFalse(new._task_obligation_satisfied(db,'fix2'))
            self.assertFalse(db.execute('SELECT 1 FROM review_stages').fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM recovery_attempts WHERE state='failed'").fetchone()[0],3)
            self.assertEqual(new._member(db,'A')['session_uuid'],self.sessions['B'])
