"""Generated-only search, scan and portable startup work-count regressions."""
from array import array
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'app'), str(ROOT / 'tools')]
from ai_search import AISearch, AIBusy, revision, ROW_BATCH_SIZE, VECTOR_BATCH_SIZE
from ai_score_spool import ScoreSpool
from audit_large_library_boundary import seed, QueryOnlyEncoder
import launch_release as launcher
import native_accel
import portable_frontend
from production import ProductionCatalog
import release_runtime as runtime
from startup_scans import StartupScans
import startup_validation as cache
import test_portable_startup as portable


class SearchTests(unittest.TestCase):
    def fixture(self, count=12):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        cat, roots, _, books, _ = seed(Path(temp.name) / 'fixture', count, 10000)
        self.addCleanup(cat.close)
        ai = AISearch(cat, QueryOnlyEncoder())
        self.addCleanup(ai.close)
        return cat, ai, roots, next(iter(books))

    def test_native_batches_preserve_exact_scores_and_streaming(self):
        _, ai, _, _ = self.fixture(4097)
        batches = list(ai._search_batches('', 'all', None, lambda: None))
        self.assertEqual(ROW_BATCH_SIZE, 256)
        self.assertEqual(list(map(len, batches)), [256] * 16 + [1])
        rows = [row for batch in batches for row in batch]
        def records():
            for row in rows:
                x = 1. if row['id'] == 1 else (row['id'] % 67) / 70
                blob = array('f', [x, math.sqrt(1-x*x), 0.]).tobytes()
                for mode in ('text', 'cover'):
                    yield row['id'], revision(row), mode, blob
        with ai.store.connect() as db:
            db.executemany('INSERT INTO ai_vectors VALUES(?,?,?,?)', records())

        def score(queries, data, count, dim, **kwargs):
            # Generated query is the first unit vector. Exercise batching even
            # on a developer machine without the optional Rust library.
            self.assertEqual(list(queries[0]), [1., 0., 0.])
            return array('f', data)[::dim], [0]*count, bytes([1])*count
        native = native_accel.score_f32_batch if native_accel.available() else score
        for mode in ('text', 'cover'):
            with patch.object(native_accel, 'available', return_value=False):
                reference = ai.store.rank(rows if mode == 'text' else rows[1:], [1.,0.,0.], mode)
            ranked = []
            finalize = ScoreSpool.finalize
            def capture(spool, policy):
                finalize(spool, policy)
                ranked.extend(spool.ranked())
            with patch.object(native_accel, 'available', return_value=True), \
                    patch.object(native_accel, 'score_f32_batch', wraps=native) as calls, \
                    patch.object(ScoreSpool, 'finalize', capture), \
                    patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as opens:
                result = ai.search('vector-only-probe', source='text') if mode == 'text' else ai.similar(1)
            self.assertEqual(result['indexed_total'], len(reference))
            self.assertEqual([(i,s.hex()) for i,s in ranked], [(i,s.hex()) for i,s in reference])
            sizes = [call.args[2] for call in calls.call_args_list]
            self.assertEqual(sizes, [2048,2048,1] if mode == 'text' else [2048,2048])
            self.assertLessEqual(max(sizes), VECTOR_BATCH_SIZE)
            # One monitor plus a single scoring connection, including the origin.
            self.assertEqual(sum(c.args[0] == ai.store.path for c in opens.call_args_list),
                             2)

    def test_reader_writes_isolated_even_when_interleaved_with_external_commit(self):
        cat, ai, _, book = self.fixture()
        value = dict(revision=ai.previews.manifest(book)['revision'], page=0, mode='rtl')
        def read():
            cat.record_view(book)
            cat.save_reader_progress(book, value, ai.previews)
        with ThreadPoolExecutor(1) as pool, ai._search_workspace(None) as (_, check):
            pool.submit(read).result(5)
            check()
            pool.submit(read).result(5)
            check()
            with closing(sqlite3.connect(cat.path)) as db, db:
                db.execute("UPDATE library_locations SET mtime_ns=2 WHERE id=2")
            pool.submit(read).result(5)
            with self.assertRaises(AIBusy):check()
        self.assertEqual(cat.reader_progress(book)['progress'], value)

    def test_catalog_and_vector_changes_abort(self):
        cat, ai, roots, _ = self.fixture()
        def vector_change():
            with ai.store.connect() as db:
                db.execute("INSERT INTO ai_vectors VALUES(1,'revision','text',X'01')")
        for change in (lambda: cat.update([1], {'tags':['new']}),
                       lambda: cat.update([1], {'favorite':True}),
                       lambda: cat.change_shelf('create', name='other'),
                       lambda: cat.set_excludes(roots[0], ['skip']),
                       lambda: cat.unregister_root(roots[-1]), vector_change):
            with ai._search_workspace(None) as (_, check):
                change()
                with self.assertRaises(AIBusy):check()

    def test_history_join_ties_partial_matches_and_empty_rules(self):
        cat, _, roots, _ = self.fixture()
        with cat.connect() as db:
            self.assertEqual([db.execute('PRAGMA '+name).fetchone()[0] for name in
                              ('synchronous','cache_size','temp_store')], [1,-16384,2])
            db.execute("UPDATE library_roots SET excludes_json='[]'")
            db.executemany('INSERT INTO view_history(item_id,opened_ns) VALUES(?,?)', [(1,5),(2,8),(3,8)])
        statements = []
        connect = cat.connect
        @contextmanager
        def trace():
            with connect() as db:
                db.set_trace_callback(statements.append)
                yield db
        with patch.object(cat, 'connect', trace), patch('production._exclude_matcher', side_effect=AssertionError):
            first = cat.search(view='history', limit=2)
            second = cat.search(view='history', page=1, limit=2)
            partial = cat.search('generated absent', view='history')
        self.assertEqual(first['total'], 3)
        for items in (first['items'] + second['items'], partial['items']):
            self.assertEqual([r['id'] for r in items], [3,2,1])
        self.assertFalse(any('aredoko_location_visible' in q for q in statements))
        self.assertTrue(any('view_history_recent' in q for q in statements))
        cat.record_view(1)
        cat.set_excludes(roots[1], ['*.png'])
        self.assertEqual([r['id'] for r in cat.search(view='history')['items']], [1,3])


class ScanTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cat = ProductionCatalog(Path(temp.name)/'catalog.sqlite')
        self.addCleanup(self.cat.close)
        self.media = Path(temp.name)/'media'
        self.media.mkdir()
        (self.media/'a.png').write_bytes(b'generated')
        self.root = self.cat.add_root(str(self.media))

    def test_differential_scan_and_link_recovery(self):
        cat = self.cat
        cat.index.scan(self.root)
        self.assertIsNone(cat.sync_index())
        item = cat.search()['items'][0]['id']
        cat.update([item], {'tags':['keep']})
        with cat.connect() as db:
            db.execute("UPDATE library_locations SET last_seen_at='original'")
        (self.media/'b.png').write_bytes(b'generated')
        self.assertEqual(cat.index.scan(self.root)['unchanged'], 1)
        with cat.connect() as db:
            self.assertEqual(db.execute("SELECT last_seen_at FROM library_locations WHERE relative_path='a.png'").fetchone()[0], 'original')
            db.execute("UPDATE items SET title='wrong.png'")
        cat.sync_index(self.root)
        cat.sync_index()
        self.assertEqual(cat.search()['total'], 2)
        self.assertEqual(cat.get(item)['title'], 'a.png')
        self.assertEqual(cat.get(item)['tags'], ['keep'])

    def test_startup_wait_uses_completion_signal(self):
        cat = self.cat
        cat.set_root_startup_scan([self.root], 'list_and_ai')
        entered, release = threading.Event(), threading.Event()
        def ai_step(*args):
            entered.set()
            release.wait(5)
            return {'state':'complete'}
        cat.ai_scan_hook = ai_step
        queue = StartupScans(cat)
        self.addCleanup(queue.close)
        with patch.object(cat, 'scan_state', wraps=cat.scan_state) as reads:
            try:
                queue.start()
                self.assertTrue(entered.wait(3))
                self.assertFalse(release.wait(.18))
                self.assertEqual(reads.call_count, 0)
            finally:release.set()
            queue.worker.join(2)
            self.assertEqual(queue.state()['results'][0]['ai_state'], 'complete')
            self.assertLessEqual(reads.call_count, 2)


class ManagedStartupTests(unittest.TestCase):
    source = portable.PortableStagingTests.source

    def setUp(self):
        portable.PortableStagingTests.setUp(self)
        self.manifest = portable.PortableStagingTests.managed_stage(self)
        self.paths = launcher.managed_python_paths(self.base / 'generated runtime')
        base, env, package, wheel = self.paths
        files = {package.name:package, wheel.name:wheel, 'base/tools/python.exe':base/'tools/python.exe',
                 'env/Lib/site-packages/PIL/__init__.py':env/'Lib/site-packages/PIL/__init__.py',
                 'env/Scripts/python.exe':env/'Scripts/python.exe', 'env/Scripts/pythonw.exe':env/'Scripts/pythonw.exe'}
        for path in files.values():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'generated')
        for script in ('activate','activate.bat','activate.fish','Activate.ps1','deactivate.bat'):
            (env/'Scripts'/script).touch()
        (env/'pyvenv.cfg').write_text(
            f'home = {base / "tools"}\ninclude-system-site-packages = false\nversion = 3.13.17\n'
            f'executable = {base / "tools/python.exe"}\ncommand = generated\n', encoding='utf-8')
        hashes = {key:hashlib.sha256(path.read_bytes()).hexdigest() for key,path in files.items()}
        pin = hashlib.sha256(json.dumps(hashes, sort_keys=True, separators=(',',':')).encode()).hexdigest()
        self.enterContext(patch.object(cache, 'MANAGED_PAYLOAD', pin))
        self.directory = self.base / 'validation'

    def test_managed_hit_and_tamper_detection(self):
        def check():
            return cache.startup_preflight(self.output, self.directory, full, managed_paths=self.paths)
        with patch.object(runtime, 'verify_release', wraps=runtime.verify_release) as verify:
            def full():return verify(self.output)
            check()
            check()
            self.assertEqual(verify.call_count, 1)
            marker = self.output/'manifest.json'
            marker.write_bytes(marker.read_bytes()+b' ')
            check()
            self.assertEqual(verify.call_count, 2)
            base, env, package, wheel = self.paths
            for path in (base/'tools/python.exe', env/'Scripts/python.exe',
                         env/'Lib/site-packages/PIL/__init__.py', package, wheel):
                with self.subTest(path=path.name):
                    original = path.read_bytes()
                    info = path.stat()
                    path.write_bytes(b'x'*len(original))
                    os.utime(path, ns=(info.st_atime_ns,info.st_mtime_ns))
                    verify.side_effect = RuntimeError('external validation failed')
                    with self.assertRaisesRegex(RuntimeError, 'external validation'):check()
                    verify.side_effect = None
                    path.write_bytes(original)
            media = self.output/'runtime/media/ffmpeg.exe'
            info = media.stat()
            media.write_bytes(b'x'*info.st_size)
            os.utime(media, ns=(info.st_atime_ns,info.st_mtime_ns))
            with self.assertRaisesRegex(ValueError, 'file changed'):check()

    def test_managed_runtime_link_rejected_on_hit(self):
        def check():
            cache.startup_preflight(self.output, self.directory, lambda:runtime.verify_release(self.output),
                                    managed_paths=self.paths)
        check()
        if os.name == 'nt':
            import _winapi
            junction = self.paths[0]/'unexpected-link'
            _winapi.CreateJunction(str(self.paths[1]), str(junction))
            try:
                with self.assertRaisesRegex(ValueError, 'Linked'):check()
            finally:
                junction.rmdir()
        os.link(self.paths[1]/'Scripts/python.exe', self.base/'unexpected-alias')
        with self.assertRaisesRegex(ValueError, 'Hardlinked'):check()

    @unittest.skipUnless(os.name == 'nt', 'Windows launch and sharing flags')
    def test_managed_launch_hashes_bin_once_and_reuses_probe(self):
        original = runtime._hash_stream
        reads = Counter()
        def count(stream, progress):
            if isinstance(stream.name, int):
                reads[os.fstat(stream.fileno()).st_ino] += 1
            return original(stream, progress)
        exe = self.output/'bin/Aredoko.WinUI.exe'
        def session(*args, **kwargs):
            with self.assertRaises(PermissionError):exe.open('r+b').close()
            # Exercise the second receipt validation without launching the GUI.
            portable_frontend.inspect_portable(self.output/'bin')
        data = self.base/'isolated'
        ok = subprocess.CompletedProcess([], 0, '{"pass":true}', '')
        with patch.object(runtime, '_hash_stream', count), patch.object(launcher, 'run_session', session), \
                patch.object(launcher, '_runtime_check', return_value=ok) as commands:
            for _ in range(2):
                reads.clear()
                launcher._launch_once(self.output, data, {}, runtime_data=self.paths[0].parents[1])
                self.assertEqual(reads, Counter(p.stat().st_ino for p in (self.output/'bin').rglob('*') if p.is_file()))
                self.assertEqual(commands.call_count, 4)  # setup, venv + inline probe, two media tools
                self.assertEqual(sum('prepare_basic_runtime.py' in str(c.args[0]) for c in commands.call_args_list), 1)
                self.assertFalse(any('probe_release_runtime.py' in str(c.args[0]) for c in commands.call_args_list))
                with exe.open('r+b'):pass


if __name__ == '__main__':
    unittest.main()
