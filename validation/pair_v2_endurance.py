"""P4 离线重复运行检查。仓库根目录执行 python -B -m validation.pair_v2_endurance -v。"""
import json
import os
import random
from scripts.pair_transport import DeliveryUnknown
from scripts.pair_balance import choose, plan_work
import unittest

from scripts.pair_core import Daemon, PairError, Store
from tests import test_core, test_windows


class AlternatingDeliveryTests(unittest.TestCase):
    """真实领取、分页、确认、依赖、持久化与调度。只模拟窗口传输和回合终态。"""
    setUp = test_core.CoreTests.setUp
    tearDown = test_core.CoreTests.tearDown

    def reopen(self):
        self.store = Store('test', home=self.home)
        self.transport = test_core.FakeTransport(self.store)
        self.daemon = Daemon(self.store, self.transport)

    def dispatch(self, kind, member, task):
        self.assertTrue(self.daemon.dispatch_one())
        actor, message = self.transport.calls[-1]
        self.assertEqual((actor['id'], message['kind'], message['task_id']), (member, kind, task))
        binding = member, self.sessions[member], self.directories[member]
        receipt = self.store.claim(*binding, message_id=message['id'])
        self.assertTrue(receipt['claimed'])
        self.assertFalse(self.store.claim(*binding, message_id=message['id'])['claimed'])
        return (*binding, message['id'], receipt['claim_token']), json.loads(message['envelope'])

    def terminal(self, message_id):
        self.transport.observation = {'turn_id': 'turn-' + message_id, 'remote_status': 'completed'}
        self.daemon.reconcile()

    def test_60_auto_tasks_balance_unequal_observed_cost(self):
        """注入 A 每项 200、B 每项 100 的读数，验证实际调度，未使用真实账号。"""
        self.reopen()
        counts = {'A': 0, 'B': 0}
        for n in range(60):
            task = 'cost-' + str(n)
            owner = self.store.assign(task, '自动分配', 'auto', ['src/'], effort=1)['assignee']
            counts[owner] += 1
            work, _ = self.dispatch('task', owner, task)
            usage = {'threadId': work[1], 'turnId': 'turn-' + work[3],
                     'tokenUsage': {'last': {'totalTokens': 200 if owner == 'A' else 100}}}
            for _ in range(2):
                self.assertTrue(self.store.record_usage(owner, usage))
            self.store.complete(*work, '完成 ' + task)
            self.terminal(work[3])
            result, _ = self.dispatch('result', 'A', task)
            delivery = 'delivery:' + task
            page = self.store.read_delivery(*result[:3], delivery)
            self.assertIsNone(page['next_offset'])
            self.store.ack_delivery(*result[:3], delivery, page['digest'])
            self.store.complete(*result, '确认')
            self.terminal(result[3])
            if n == 29:
                self.reopen()
        balance = self.store.status()['balance']
        self.assertEqual(balance['usage_turns'], 60)
        self.assertEqual(counts, {'A': 20, 'B': 40})
        self.assertEqual(balance['observed_tokens'], {'A': 4000, 'B': 4000})
        self.assertEqual(balance['shares'], {'A': .5, 'B': .5})

    def test_unknown_after_reopen_never_replays(self):
        for n in range(30):
            self.reopen()
            message = self.store.send('A','B','断点 '+str(n))
            self.transport.error = DeliveryUnknown('after write')
            self.daemon.dispatch_one()
            self.assertEqual(len(self.transport.calls),1)
            self.reopen()
            self.assertFalse(self.daemon.dispatch_one())
            self.transport.observation = dict(turn_id='found-'+str(n),remote_status='completed')
            self.daemon.reconcile()
            self.assertEqual(self.store.message(message['id'])['turn_id'],'found-'+str(n))
            self.assertFalse(self.transport.calls)
            args = ('B', self.sessions['B'], self.directories['B'])
            claim = self.store.claim(*args,message_id=message['id'])
            self.store.complete(*args,message['id'],claim['claim_token'],'已核对')

    def test_quota_transitions(self):
        for i in range(500):
            left, right, expected = [(69,50,'B'),(70,50,'A'),(71,50,'A'),(0,50,'B'),(0,0,None)][i%5]
            quotas = {m: dict(pool=m, limit_id='local', remaining=q, reliability='fresh',
                              windows=[dict(duration_mins=300)]) for m,q in [('A',left),('B',right)]}
            self.assertEqual(choose(['A','B'],5,quotas,{'A':10,'B':0})[0],expected)
            quotas['B']['reliability']='stale'
            self.assertEqual(choose(['A','B'],5,quotas,{'A':10,'B':0})[0],'B')

    def test_alternating_deliveries_with_reopens(self):
        self.reopen()
        parent = None
        rounds = 300 if os.environ.get('CODEX_PAIR_LONG_RUN') == '1' else 100
        for n in range(rounds):
            task = 'step-' + str(n)
            owner, peer = ('A', 'B') if n % 2 else ('B', 'A')
            self.store.assign(task, '阶段 ' + str(n), owner, ['src/'], report_to=peer,
                              dependencies=[parent] if parent else [])
            work, envelope = self.dispatch('task', owner, task)
            if parent:
                self.assertIn('delivery:' + parent, envelope['required_deliveries'])
            body = task + ' 中文分页证据🙂' * 700
            self.store.complete(*work, body)
            self.assertTrue(self.store.complete(*work, body)['duplicate'])
            if n % 10 == 0:
                self.reopen()
            self.terminal(work[3])
            result, envelope = self.dispatch('result', peer, task)
            delivery = 'delivery:' + task
            self.assertEqual(envelope['required_deliveries'], [delivery])
            page = self.store.read_delivery(*result[:3], delivery, limit=1500)
            parts = [page['text']]
            with self.assertRaises(PairError):
                self.store.ack_delivery(*result[:3], delivery, page['digest'])
            while page['next_offset'] is not None:
                page = self.store.read_delivery(*result[:3], delivery, offset=page['next_offset'], limit=1500)
                parts.append(page['text'])
            self.assertEqual(''.join(parts), body)
            self.store.ack_delivery(*result[:3], delivery, page['digest'])
            self.store.complete(*result, '读完并确认')
            self.terminal(result[3])
            self.store.schedule()
            self.assertFalse(self.daemon.dispatch_one())
            parent = task
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tasks WHERE status='completed'").fetchone()[0], rounds)
            self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone()[0], 2*rounds)
            self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE process_status='completed' AND remote_status='completed' AND attempts=1").fetchone()[0], 2*rounds)
            self.assertEqual(db.execute('SELECT count(*) FROM record_acks').fetchone()[0], rounds)
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])


class PlanningTests(unittest.TestCase):
    def test_random_graphs(self):
        rng = random.Random(1215)
        for _ in range(500):
            units = {}
            seats = rng.randint(2,4)
            for n in range(rng.randint(1,40)):
                key = str(n)
                units[key] = dict(id=key, effort=rng.choice([1,2,3,5,8]),
                                  allow=[str(rng.randrange(8))+'/'], resources=[str(rng.randrange(6))],
                                  depends_on=[k for k in units if rng.random()<.08])
            data = dict(seats=seats,units=list(units.values()))
            plan = plan_work(data)
            rng.shuffle(data['units'])
            self.assertEqual(plan,plan_work(data))
            done = set()
            for batch in plan['batches']:
                self.assertLessEqual(len(batch),seats)
                self.assertTrue(all(set(units[k]['depends_on'])<=done for k in batch))
                self.assertFalse(done.intersection(batch))
                for field in ('allow','resources'):
                    self.assertEqual(len({units[k][field][0] for k in batch}),len(batch))
                done.update(batch)
            self.assertEqual(done,units.keys())


class RotatingWindowTests(unittest.TestCase):
    """真实临时 Git 和原窗口入口，沿用窗口测试的身份、消息桥及握手终态夹具。"""
    setUp = test_windows.WindowTests.setUp
    tearDown = test_windows.WindowTests.tearDown
    run_cli = test_windows.WindowTests.run_cli

    def test_20_new_pairs_alternate_original_windows(self):
        pairs = set()
        previous = None
        for n in range(20):
            first, second = ('A', 'B') if n % 2 == 0 else ('B', 'A')
            args = ('start', '--project', str(self.project), '--goal', '轮次 ' + str(n),
                    '--workspace-mode', 'shared', '--workspace-reason', '隔离验证角色轮换')
            started = self.run_cli(first, *args)
            self.assertEqual(started['role'], 'A')
            self.assertNotIn(started['pair'], pairs)
            pairs.add(started['pair'])
            if previous:
                with self.assertRaisesRegex(PairError, 'Invitation stopped'):
                    self.run_cli(first, 'accept', '--invite', previous)
            joined = self.run_cli(second, 'accept', '--invite', started['invite_path'])
            self.assertEqual((joined['role'], joined['pair']), ('B', started['pair']))
            store = Store(started['pair'], state_root=started['state_root'])
            for seat, window in [('A', first), ('B', second)]:
                self.assertEqual(store.member(seat)['session_uuid'], self.windows[window]['session_uuid'])
            # 本项只验角色，不把合成握手回执记为通信通过。
            with store.transaction() as db:
                count = db.execute("""UPDATE messages SET process_status='completed',remote_status='completed'
                    WHERE kind='question' AND dedupe_key LIKE 'window-handshake:%'""").rowcount
                self.assertEqual(count, 1)
            previous = started['invite_path']
        self.assertEqual(len(pairs), 20)


if __name__ == '__main__':
    unittest.main()
