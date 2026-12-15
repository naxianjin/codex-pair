"""离线规划、快照与只读构建边界。"""
import json
import unittest
from unittest.mock import Mock, patch

from scripts import pair, pair_producer, pair_transport
from scripts.pair_balance import plan_work
from scripts.pair_diagnostics import render_overview
from tests import test_core


class BatchTests(unittest.TestCase):
    def test_small_and_conflicting(self):
        a = dict(id='a',allow=['lib/'],effort=2)
        b = dict(id='b',allow=['doc'],effort=2)
        plan = {'units':[a,b]}
        self.assertEqual(plan_work(plan)['reason'],'small_scope')
        a.update(effort=5)
        self.assertEqual(plan_work(plan)['batches'],[['a','b']])
        b.update(allow=['LIB/file'])
        self.assertEqual(plan_work(plan)['batches'],[['a'],['b']])
        a.update(resources=['device'])
        b.update(resources=['DEVICE'],allow=['other'])
        self.assertEqual(plan_work(plan)['reason'],'serial_constraints')

    def test_dependencies_and_capacity(self):
        units = [dict(id=k,effort=3,allow=[k]) for k in 'abcd']
        units[0]['depends_on']=['b']
        self.assertEqual(plan_work(dict(units=units))['batches'],[['b','c'],['a','d']])
        self.assertEqual(plan_work(dict(units=units,seats=4))['batches'],[['b','c','d'],['a']])
        for bad in (dict(depends_on=['a']),dict(depends_on=['missing']),dict(effort=True),
                    dict(allow=['../x']),dict(id='a'),dict(status='active')):
            with self.subTest(bad=bad), self.assertRaises((ValueError,pair.PairError)):
                plan_work(dict(units=[units[0],dict(units[1],**bad)]))


class LocalTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    tearDown = test_core.CoreTests.tearDown

    def test_overview_shortcut_is_readonly_and_explains_pause(self):
        self.store.control('paused')
        self.store.assign('one','暂停期间等待','B',['src/'])
        before=self.store.path.read_bytes()
        args=['--pair','test','--state-root',str(self.store.state_root)]
        with patch.object(pair.Store,'__init__',side_effect=AssertionError('opened store')):
            short=pair.execute(pair.build_parser().parse_args(['overview']+args))
            full=pair.execute(pair.build_parser().parse_args(['doctor','--overview']+args))
        self.assertEqual(short,full)
        self.assertIn('核对用户暂停',render_overview(short))
        self.assertEqual(self.store.path.read_bytes(),before)

    def test_missing_inputs_have_actionable_examples(self):
        for command,hint in [('start','--goal'),('accept','--invite'),('overview','--state-root')]:
            with self.subTest(command=command),self.assertRaisesRegex(pair.PairError,hint):
                pair.execute(pair.build_parser().parse_args([command]))

    def test_overview_busy_and_compact_body(self):
        self.store.assign('one','标题','B',['lib/'],body='private-task-text')
        msg = self.store.message(self.store.status()['messages'][0]['id'])
        envelope = json.loads(self.store.envelope(self.store.member('B'),msg))
        self.assertEqual(envelope['body'],'private-task-text')
        self.assertNotIn('body',envelope['task'])
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET delivery_status='accepted',remote_status='completed',remote_result=?",
                       (json.dumps({'workspace_busy':True}),))
        before=self.store.path.read_bytes()
        args=pair.build_parser().parse_args(['doctor','--overview','--pair','test','--state-root',str(self.store.state_root)])
        with patch.object(pair.Store,'__init__',side_effect=AssertionError('must not open Store')):
            result=pair.execute(args)
        self.assertEqual(before,self.store.path.read_bytes())
        self.assertEqual(result['unresolved'],1)
        self.assertIn('EXECUTION_UNRESOLVED',render_overview(result))
        self.assertNotIn('private-task-text',json.dumps(result))
        self.assertNotIn('codex_home',json.dumps(result))

    def test_completed_task_waits_for_unknown_result_before_planning(self):
        from tests.test_handoff_balance import HandoffTests
        self.store.assign('one','交付','B',['src/'])
        HandoffTests.finish(self,'one')
        self.acknowledge = HandoffTests.acknowledge.__get__(self)
        HandoffTests.close_result(self,'one')
        self.store.setting('window_flow',{'goal':'继续'})
        self.store.setting('review_required',True)
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET delivery_status='unknown' WHERE kind='result'")
        self.store.schedule()
        self.assertEqual(len(self.store.status()['tasks']),1)
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET delivery_status='accepted',remote_status='completed' WHERE kind='result'")
        self.store.schedule()
        self.store.schedule()
        self.assertEqual(sum(t['task_kind']=='planning' for t in self.store.status()['tasks']),1)

    def test_changed_adapter_invalidates_ready_record(self):
        from tests.compatibility_fixture import register_cli_fixture
        register_cli_fixture(self.store, members=('A',))
        with self.store.transaction() as db:
            gate = self.store._cli_compatibility_gate
            self.assertEqual(gate(db,'A','new_delivery'),[])
            with patch('scripts.pair_compatibility._adapter_digest',return_value='0'*64):
                self.assertEqual(gate(db,'A','new_delivery'),['cli_adapter_changed'])

    def test_metadata_pin_never_grants_execution(self):
        exe=self.root/'cli.exe'
        exe.write_bytes(b'fixture')
        version='0.177.4'
        response=Mock(returncode=0, stdout='codex-cli '+version)
        with patch.object(pair_producer.subprocess,'run',return_value=response):
            with self.assertRaises(ValueError):
                pair_producer.prepare_launch([str(exe)],metadata_only=True)
            with patch.dict(pair_producer.PINNED_BUILDS,{version:pair_producer.file_identity(exe)['sha256']}):
                launch=pair_producer.prepare_launch([str(exe)],metadata_only=True)
                execution=pair_producer.prepare_launch([str(exe)])
                self.assertNotIn('metadata_only',execution)
                record=dict(binding={'turn':'test'},launch=launch,finished=True)
                with self.assertRaises(ValueError):
                    pair_producer.producer_context(record,record['binding'],live=False)
                record['launch']=execution
                self.assertTrue(pair_producer.strict_version(pair_producer.producer_context(record,record['binding'],live=False)))
            with self.assertRaises(ValueError):
                pair_producer.producer_context(record,record['binding'],live=False)
        observer=object.__new__(pair_transport.AppServer)
        observer.metadata_only=True
        observer.producer_launch=launch
        observer._quota_interrupt={'threadId':'test'}
        with self.assertRaises(pair_transport.TransportError):
            observer.rpc('turn/interrupt',observer._quota_interrupt)
        self.assertNotIn(version,pair_producer.SUPPORTED_VERSIONS)
