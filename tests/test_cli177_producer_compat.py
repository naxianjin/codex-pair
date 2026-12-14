"""0.177.4 实录格式、构建限制及隔离审核结算。"""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import pair_producer as producer, pair_review_receipts as receipts
from tests import test_cli167_producer_compat as previous
from tests import test_compatibility_v14 as compatibility
from tests import test_strict_producer as lifecycle


VERSION = '0.177.4'


class FormatTests(previous.FormatTests):
    def setUp(self):
        sample = json.loads((Path(__file__).parent/'fixtures/producer-cli177.json').read_bytes())
        self.assertEqual(sample['provenance']['sha256'], producer.PINNED_BUILDS[VERSION])
        self.api, self.raw = sample['api'], sample['raw']
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.api['cwd'] = folder.name
        self.raw['cwd'] = Path(folder.name).as_uri()
        self.context = producer.VerifiedProducer(VERSION, {}, 'format-only')

    def test_version_string_unknown_neighbor_and_single_source_rejected(self):
        for version in (VERSION, producer.VerifiedProducer('0.177.5', {}, 'fixture')):
            self.assertEqual(receipts.receipt_items([self.api],version,rollout_items=[self.raw]),[])
        self.assertEqual(receipts.receipt_items([self.api],self.context,rollout_items=[]),[])
        self.assertEqual(receipts.receipt_items([],self.context,rollout_items=[self.raw]),[])


class PinTests(unittest.TestCase):
    def test_probe_requires_exact_hash_and_observed_tools(self):
        case=compatibility.CompatibilityProbeTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        cli=case.cli
        case.cli=lambda argv, **kw: (subprocess.CompletedProcess(argv,0,'codex-cli '+VERSION+'\n','')
                                    if argv[1:]==['--version'] else cli(argv,**kw))
        case.observer.producer_launch['version']=VERSION
        self.assertEqual(case.probe()['status'],'not_verified')
        with patch.dict(producer.PINNED_BUILDS,{VERSION:case.identity['sha256']}):
            result=case.probe()
            self.assertEqual(result['capabilities']['receipt_adapter']['format'],'strict_display_and_raw')
            for op in result['operations'].values():
                self.assertEqual(op['status'],'preflight_ready')
                self.assertFalse(op['execution_authorized'])
            case.observer.turns[0]['items']=[]
            self.assertEqual(case.probe()['operations']['review_settlement']['status'],'not_verified')


class LifecycleTests(previous.LifecycleTests):
    def setUp(self):
        self.case=lifecycle.ProducerLifecycleTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        launch=self.case.launch
        pin=patch.dict(producer.PINNED_BUILDS,{VERSION:launch['file']['sha256']})
        pin.start()
        self.addCleanup(pin.stop)
        launch['version']=VERSION
        fixture=self.case.f
        with fixture.store.transaction() as db:
            db.execute('DELETE FROM pair_settings WHERE key=?',(producer.KEY+fixture.lease['execution_id'],))
        self.case.record=producer.record_producer(fixture.store,fixture.stage['id'],fixture.controller.state,launch)

    def test_missing_pin_rejects_finished_history(self):
        self.case.test_final_query_settlement_and_report_use_bound_producer()
        record=self.case.f.store.setting(producer.KEY+self.case.f.lease['execution_id'])
        record['launch']['file']['sha256']='0'*64
        with self.assertRaises(ValueError):
            producer.producer_context(record,record['binding'],live=False)
