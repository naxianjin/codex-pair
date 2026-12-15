"""在仓库根目录运行 python -B -m validation.pair_v2_legacy_writer。仅使用本地固定版本和临时库。"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.pair_core import Store

LEGACY = 'ad8e3d4c94d601eb3f7030ae1304d14e05573f0f'
CLIENT = """
from pathlib import Path
import sqlite3
import sys
sys.path.insert(0, str(Path.cwd()))
from scripts.pair_core import Store, PairError

home = Path('home').resolve()
held = Store.initialize('legacy', str(Path('project').resolve()), 'a' * 40, home=home)
held.setting('sample', 1)
with held.transaction() as db:
    version = db.execute('PRAGMA user_version').fetchone()[0]
Path('ready').write_text(str(version), encoding='ascii')
if input() != 'migrated':
    raise RuntimeError('missing migration signal')
try:
    Store('legacy', home=home)
except PairError as exc:
    if 'Unsupported schema' not in str(exc):
        raise
else:
    raise AssertionError('legacy reopen accepted')
try:
    held.setting('sample', 2)
except sqlite3.OperationalError as exc:
    if 'codex_pair_writer_v14' not in str(exc):
        raise
else:
    raise AssertionError('legacy write accepted')
"""


class LegacyClientTests(unittest.TestCase):
    def test_MIG03_existing_v130_client_cannot_write_after_migration(self):
        import time

        def git(*args):
            return subprocess.check_output(
                ['git', '--no-replace-objects', *args], cwd=Path(__file__).resolve().parents[1],
                env=dict(os.environ, GIT_NO_LAZY_FETCH='1'))

        with tempfile.TemporaryDirectory(prefix='pair-legacy-') as folder:
            root = Path(folder)
            for name in ('home', 'project', 'scripts'):
                (root / name).mkdir()
            names = git('ls-tree', '-r', '--name-only', LEGACY, 'scripts').decode().splitlines()
            for name in names:
                if name.endswith('.py'):
                    dest = root / name
                    self.assertEqual(dest.resolve().parent, (root / 'scripts').resolve())
                    dest.write_bytes(git('show', LEGACY + ':' + name))
            args = [sys.executable, '-I', '-B', '-X', 'utf8', '-c', CLIENT]
            with subprocess.Popen(args, cwd=root, stdin=subprocess.PIPE, text=True,
                                  env=dict(os.environ, CODEX_HOME=str(root / 'home'))) as child:
                try:
                    deadline = time.monotonic() + 30
                    ready = root / 'ready'
                    while not ready.exists() or not ready.stat().st_size:
                        self.assertIsNone(child.poll(), '旧版建库提前退出')
                        self.assertLess(time.monotonic(), deadline, '旧版建库超时')
                        time.sleep(.05)
                    self.assertEqual(ready.read_text(encoding='ascii'), '13')
                    current = Store('legacy', home=root / 'home')
                    child.communicate('migrated\n', timeout=30)
                    self.assertEqual(child.returncode, 0)
                    self.assertEqual(current.setting('sample'), 1)
                    current.setting('sample', 3)
                    self.assertEqual(Store('legacy', home=root / 'home').setting('sample'), 3)
                finally:
                    if child.poll() is None:
                        child.kill()


if __name__ == '__main__':
    unittest.main()
