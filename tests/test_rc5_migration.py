"""旧连接在版本切换前后必须受到相同的写入约束。"""
from contextlib import closing
import sqlite3
import unittest
from unittest.mock import patch

from scripts.pair_core import PairError, Store
from tests import test_core, test_rc_boundaries


class MigrationTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    tearDown = test_core.CoreTests.tearDown
    legacy = test_rc_boundaries.RecoveryTests.legacy

    def upgrade(self):
        return Store('old', home=self.home)

    def test_MIG03_cached_statement_and_reopened_legacy_writer(self):
        old = self.legacy()
        sql = "UPDATE messages SET body=? WHERE id='old'"
        with closing(sqlite3.connect(old.path, isolation_level=None)) as held:
            held.execute(sql, ('升级前',))
            new = self.upgrade()
            for statement, args in [(sql, ('迟到',)),
                                    ("DELETE FROM messages WHERE id='old'", ()),
                                    ("INSERT INTO pair_settings VALUES('late','true')", ())]:
                with self.assertRaisesRegex(sqlite3.OperationalError, 'codex_pair_writer_v14'):
                    held.execute(statement, args)
            self.assertEqual(held.execute('SELECT body FROM messages').fetchone()[0], '升级前')
        with closing(sqlite3.connect(old.path)) as other:
            with self.assertRaisesRegex(sqlite3.OperationalError, 'codex_pair_writer_v14'):
                other.execute("UPDATE collaborations SET status='running'")
        new.setting('current', True)
        self.assertTrue(self.upgrade().setting('current'))
        self.assertIsNone(new.setting('late'))
        with new.transaction() as db:
            tables = {r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'")}
            triggers = [r[0] for r in db.execute(
                "SELECT tbl_name FROM sqlite_master WHERE type='trigger' AND name GLOB 'pair_v14_*'")]
            self.assertCountEqual(triggers, list(tables) * 3)
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_MIG03_guard_install_failure_rolls_back_version_and_schema(self):
        old = self.legacy()
        install = Store._guard_legacy_writers

        def interrupt(db):
            install(db)
            raise sqlite3.OperationalError('injected migration failure')

        with patch.object(Store, '_guard_legacy_writers', staticmethod(interrupt)):
            with self.assertRaisesRegex(sqlite3.OperationalError, 'injected'):
                self.upgrade()
        with closing(sqlite3.connect(old.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 13)
            self.assertFalse(db.execute(
                "SELECT name FROM sqlite_master WHERE name GLOB 'pair_v14_*' OR name='auxiliary_tasks'").fetchall())
            db.execute("UPDATE messages SET body='恢复旧操作'")
            db.commit()
        self.assertEqual(self.upgrade().message('old')['body'], '恢复旧操作')

    def test_MIG03_writer_excluded_between_preflight_and_commit(self):
        old = self.legacy()
        install = Store._guard_legacy_writers
        with closing(sqlite3.connect(old.path, timeout=0)) as writer:
            def concurrent(db):
                with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                    writer.execute('BEGIN IMMEDIATE')
                install(db)

            with patch.object(Store, '_guard_legacy_writers', staticmethod(concurrent)):
                self.upgrade()
        with closing(sqlite3.connect(next(old.directory.glob('schema-v13-*.backup.sqlite3')))) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 13)
            self.assertEqual(db.execute('SELECT body FROM messages').fetchone()[0], '历史')

    def test_MIG03_preserve_nonempty_legacy_review_after_reconciliation(self):
        old = self.legacy()
        with closing(sqlite3.connect(old.path)) as db:
            db.execute("""INSERT INTO reviewer_runtime(id,epoch,state,attempt,session_uuid,codex_home,cwd,
                       model,parent_session,execution_id,turn_id,last_progress,created,updated)
                       VALUES(1,7,'unknown','try','session','home','cwd','gpt-test','parent','exec','turn',1,1,1)""")
            db.execute("""INSERT INTO managed_permissions(id,epoch,session,execution_id,request,digest,
                       operation,authorization_version,status,expires,review_message,attempt,created)
                       VALUES('permit',7,'session','exec','{}','digest','read',1,'unknown',10,'old',1,1)""")
            db.execute("""INSERT INTO tasks(id,title,body,assignee,allowed_paths,status,created,updated)
                        VALUES('job','旧任务','原交付','B','[]','needs_validation',1,1)""")
            db.execute("""INSERT INTO review_stages(id,task_id,version,requirements_version,artifact,digest,
                       contributors,checks,payload,status,reviewer_epoch,reviewer_session,execution_id,
                       turn_id,verdict,evidence,created,updated) VALUES('stage','job',1,1,'{}','stage-digest',
                       '[]','[]','{}','needs_validation',7,'session','exec','turn','needs_validation','原报告',1,1)""")
            db.commit()
            with self.assertRaisesRegex(PairError, 'Legacy execution unresolved'):
                self.upgrade()
            db.execute("UPDATE reviewer_runtime SET state='idle'")
            db.commit()
            with self.assertRaisesRegex(PairError, 'Legacy execution unresolved'):
                self.upgrade()
            db.execute("UPDATE managed_permissions SET status='denied'")
            db.commit()
            tables = ['reviewer_runtime', 'managed_permissions', 'review_stages']
            before = [db.execute('SELECT * FROM ' + t).fetchall() for t in tables]
        self.upgrade()
        with self.upgrade().transaction() as db:
            for table, expected in zip(tables, before):
                self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM ' + table)], expected)
            self.assertFalse(db.execute('SELECT * FROM auxiliary_sessions').fetchall())
