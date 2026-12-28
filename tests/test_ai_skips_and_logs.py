import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))

from ai_profiles import DEFAULT_PROFILE
from ai_search import AISearch, classify_skip_reason
from log_manager import (
    DEFAULT_MAX_LOG_MB,
    append_ai_index_log,
    enforce_log_limit,
    list_logs,
    load_log_config,
    read_log_tail,
    save_log_config,
)
from previews import PreviewBusyError, PreviewUnavailable
from production import ProductionCatalog
from production_server import production_handler


class _BatchStubEncoder:
    supports_prepared_rgb = True
    resident = False
    device = 'cpu'
    telemetry = {}

    def __init__(self, profile=DEFAULT_PROFILE):
        self.profile = profile
        self.available = True

    def encode(self, operation, value):
        return [float(i == (1 if operation == 'query' else 0)) for i in range(self.profile.dimension)]

    def encode_batch(self, operation, values, *, mode='normal'):
        return [
            [float(i == (1 if operation == 'query' else 0)) for i in range(self.profile.dimension)]
            for _ in values
        ]

    def close(self):
        pass


class AISkipAndLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.lib = self.root / 'library'
        self.lib.mkdir()
        self.logs_dir = self.root / 'logs'
        self.db = self.root / 'catalog.sqlite'
        self.catalog = ProductionCatalog(self.db)
        self.addCleanup(self.catalog.close)
        self.root_id = self.catalog.add_root(str(self.lib))
        self.encoder = _BatchStubEncoder()
        self.ai = AISearch(self.catalog, self.encoder)
        self.ai.logs_dir = self.logs_dir
        self.ai.data_dir = self.root
        self.addCleanup(self.ai.close)

    def _valid_png(self, name):
        # Minimal valid 1x1 PNG bytes via Pillow
        from PIL import Image
        import io
        buf = io.BytesIO()
        Image.new('RGB', (8, 8), color=(120, 80, 40)).save(buf, format='PNG')
        path = self.lib / name
        path.write_bytes(buf.getvalue())
        return path

    def test_persistent_skip_records_clear_coverage_and_log_output(self):
        self._valid_png('ok.png')
        (self.lib / 'broken.png').write_bytes(b'not-a-real-png-header')
        (self.lib / 'empty.cbz').write_bytes(b'PK\x05\x06' + b'\x00' * 18)  # empty zip archive
        self.catalog.index.scan(self.root_id)
        self.catalog.sync_index()

        rows = self.catalog.search('', '', 'all', 0)['items']
        by_name = {r['title']: r['id'] for r in rows}
        self.assertEqual(set(by_name), {'ok.png', 'broken.png', 'empty.cbz'})

        scope = {'root_ids': [self.root_id], 'book_pages': 'all_pages'}
        st1 = self.ai.start(scope=scope)
        self.ai.worker.join(15)
        st1 = self.ai.status()
        self.assertEqual(st1['state'], 'complete', st1)

        # Coverage separates skipped items from truly unindexed remaining items.
        # empty.cbz has kind='book' (no cover source_contract -> base text vector is ready -> fresh_total=2),
        # while its all_pages scan fails with archive_no_images -> book_pages_skipped_total=1.
        cov = self.ai.coverage(scope=scope)
        self.assertEqual(cov['target_total'], 3)
        self.assertEqual(cov['fresh_total'], 2)
        self.assertEqual(cov['skipped_total'], 1)
        self.assertEqual(cov['remaining_total'], 0)
        self.assertEqual(cov['book_target_total'], 1)
        self.assertEqual(cov['book_pages_skipped_total'], 1)
        self.assertEqual(cov['book_pages_remaining_total'], 0)
        self.assertEqual(cov['coverage_status'], 'ready')

        # Skip report shows structured reasons and ai-index.log was written.
        report = self.ai.skipped_report()
        self.assertEqual(report['total'], 2)  # broken.png (item) + empty.cbz (book_pages)
        codes = {entry['reason_code'] for entry in report['items']}
        self.assertIn('archive_no_images', codes)
        self.assertIn('decode_failed', codes)
        log_file = self.logs_dir / 'ai-index.log'
        self.assertTrue(log_file.is_file())
        log_text = log_file.read_text(encoding='utf-8')
        self.assertIn('broken.png', log_text)
        self.assertIn('empty.cbz', log_text)

        # Second pass skips known unreadable items quickly without throwing or leaving phantom remaining counts.
        self.ai.start(scope=scope)
        self.ai.worker.join(15)
        st2 = self.ai.status()
        self.assertEqual(st2['state'], 'complete', st2)
        self.assertEqual(st2['skipped'], 2)

        # Modifying broken.png changes its revision -> automatically becomes unindexed again!
        ok_bytes = (self.lib / 'ok.png').read_bytes()
        (self.lib / 'broken.png').write_bytes(ok_bytes + b'\x00')
        os.utime(self.lib / 'broken.png', None)
        self.catalog.index.scan(self.root_id)
        self.catalog.sync_index()
        cov_after_fix = self.ai.coverage(scope=scope)
        self.assertEqual(cov_after_fix['remaining_total'], 1)

        self.ai.start(scope=scope)
        self.ai.worker.join(15)
        cov_rebuilt = self.ai.coverage(scope=scope)
        self.assertEqual(cov_rebuilt['fresh_total'], 3)
        self.assertEqual(cov_rebuilt['skipped_total'], 0)
        self.assertEqual(cov_rebuilt['remaining_total'], 0)

        # Clear remaining skips -> empty.cbz returns to book_pages_remaining_total == 1
        cleared = self.ai.clear_skipped()
        self.assertGreaterEqual(cleared['cleared'], 1)
        cov_cleared = self.ai.coverage(scope=scope)
        self.assertEqual(cov_cleared['book_pages_skipped_total'], 0)
        self.assertEqual(cov_cleared['book_pages_remaining_total'], 1)

    def test_classify_skip_reason_covers_known_errors(self):
        self.assertEqual(classify_skip_reason(PreviewBusyError('busy'))[0], 'busy_timeout')
        self.assertEqual(classify_skip_reason(PreviewUnavailable('Image exceeds preview limit'))[0], 'image_too_large')
        self.assertEqual(classify_skip_reason(PreviewUnavailable('ZIP64 archives are not supported'))[0], 'archive_unsupported')
        self.assertEqual(classify_skip_reason(PreviewUnavailable('Location unavailable'))[0], 'file_unavailable')
        self.assertEqual(classify_skip_reason(PreviewUnavailable('Archive has no supported image'))[0], 'archive_no_images')

    def test_pruning_requires_owned_session_and_every_entry_to_be_safe(self):
        self.logs_dir.mkdir()
        foreign = self.logs_dir / 'backup'
        invalid = self.logs_dir / ('20261120-000002-' + 'A' * 32)
        mixed, nested, active, owned = [
            self.logs_dir / ('20261120-000001-' + ch * 32) for ch in 'abcd']
        for folder in (foreign, invalid, mixed, nested, active, owned):
            folder.mkdir()
            (folder / 'app.log').write_bytes(b'keep')
        (foreign / 'app.log').write_bytes(b'x' * (6 * 1024 * 1024))
        (mixed / 'manifest.json').write_bytes(b'{}')
        (nested / 'child.log').mkdir()
        (owned / 'app.log.bak').write_bytes(b'old')
        (self.logs_dir / 'startup-notes.txt').write_bytes(b'mine')
        startup = self.logs_dir / ('frontend-startup-' + '9' * 32 + '.log')
        startup.write_bytes(b'old')
        for clear in (False, True):
            result = enforce_log_limit(self.logs_dir, 5, active_session_dir=active, clear_old=clear)
            self.assertEqual(result['pruned_files'], 0 if clear else 3)
            self.assertFalse(owned.exists())
            self.assertFalse(startup.exists())
            for folder in (foreign, invalid, mixed, nested, active):
                self.assertTrue((folder / 'app.log').is_file(), folder)
            self.assertEqual((mixed / 'manifest.json').read_bytes(), b'{}')
            self.assertTrue((nested / 'child.log').is_dir())
            self.assertEqual((self.logs_dir / 'startup-notes.txt').read_bytes(), b'mine')

    def test_hardlinks_block_read_append_trim_prune_and_settings(self):
        session = self.logs_dir / ('20261120-000001-' + 'a' * 32)
        session.mkdir(parents=True)
        (session / 'backend.log').write_bytes(b'keep sibling')
        original = self.root / 'original'
        contents = b'x' * 20000
        original.write_bytes(contents)
        links = (session / 'app.log', self.logs_dir / 'ai-index.log',
                 self.logs_dir / ('startup-' + 'a' * 32 + '.log'))
        for link in links:
            os.link(original, link)
        append_ai_index_log(self.logs_dir, 'do not append')
        with self.assertRaises(ValueError):
            read_log_tail(self.logs_dir, 'ai-index.log')
        self.assertEqual([row['id'] for row in list_logs(self.logs_dir)['files']],
                         [session.name + '/backend.log'])
        self.assertEqual(enforce_log_limit(self.logs_dir, 5, clear_old=True)['pruned_files'], 0)
        self.assertEqual((session / 'backend.log').read_bytes(), b'keep sibling')
        self.assertEqual(original.read_bytes(), contents)
        self.assertTrue(all(link.samefile(original) for link in links))
        save_log_config(self.root, 9)
        os.link(self.root / 'log-settings.json', self.root / 'copy')
        self.assertEqual(load_log_config(self.root)['max_log_mb'], DEFAULT_MAX_LOG_MB)
        with self.assertRaises(ValueError):
            save_log_config(self.root, 10)

    @unittest.skipUnless(os.name == 'nt', 'NTFS junction')
    def test_log_junctions_are_not_traversed_even_above_data(self):
        import _winapi
        data = self.root / 'other' / 'data'
        logs = data / 'logs'
        logs.mkdir(parents=True)
        save_log_config(data, 7)
        contents = b'x' * 20000
        (logs / 'ai-index.log').write_bytes(contents)
        self.logs_dir.mkdir()
        session = self.logs_dir / ('20261120-000001-' + 'a' * 32)
        _winapi.CreateJunction(str(logs), str(session))
        alias = self.root / 'alias'
        _winapi.CreateJunction(str(data.parent), str(alias))
        unsafe = alias / 'data'
        for path in (self.logs_dir, unsafe / 'logs'):
            self.assertEqual(list_logs(path), {'total_bytes': 0, 'files': []})
            self.assertEqual(enforce_log_limit(path, 5, clear_old=True)['pruned_files'], 0)
        with self.assertRaises(ValueError):
            read_log_tail(self.logs_dir, session.name + '/ai-index.log')
        append_ai_index_log(unsafe / 'logs', 'ignored')
        self.assertEqual(load_log_config(unsafe)['max_log_mb'], DEFAULT_MAX_LOG_MB)
        with self.assertRaises(ValueError):
            save_log_config(unsafe, 10)
        self.assertEqual(load_log_config(data)['max_log_mb'], 7)
        self.assertTrue(session.is_junction())
        self.assertEqual((logs / 'ai-index.log').read_bytes(), contents)

    def test_failed_trim_and_locked_startup_log_preserve_originals(self):
        self.logs_dir.mkdir()
        log = self.logs_dir / 'winui.log'
        contents = b'old\n' * 6000 + b'newest\n'
        log.write_bytes(contents)
        startup = self.logs_dir / ('startup-' + 'a' * 32 + '.log')
        startup.write_bytes(b'open')
        unlink = Path.unlink
        def locked(path):
            if path == startup:
                raise PermissionError
            unlink(path)
        with patch('log_manager.os.replace', side_effect=PermissionError), patch.object(Path, 'unlink', locked):
            self.assertEqual(enforce_log_limit(self.logs_dir, 5, clear_old=True)['pruned_files'], 0)
        self.assertEqual(set(self.logs_dir.iterdir()), {log, startup})
        self.assertEqual(log.read_bytes(), contents)
        self.assertEqual(startup.read_bytes(), b'open')
        enforce_log_limit(self.logs_dir, 5, clear_old=True)
        self.assertLessEqual(log.stat().st_size, 16384)
        self.assertTrue(log.read_bytes().endswith(b'newest\n'))
        self.assertFalse(startup.exists())

    def test_log_manager_limits_and_http_endpoints(self):
        self.assertEqual(load_log_config(self.root)['max_log_mb'], DEFAULT_MAX_LOG_MB)
        save_log_config(self.root, 5)
        self.assertEqual(load_log_config(self.root)['max_log_mb'], 5)
        with self.assertRaises(ValueError):
            save_log_config(self.root, 4)

        self.logs_dir.mkdir(parents=True, exist_ok=True)
        # Create old closed session directories exceeding 5 MB limit
        old_session = self.logs_dir / '20261120-000001-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        old_session.mkdir()
        (old_session / 'backend-error.log').write_bytes(b'X\n' * (3 * 1024 * 1024))
        active_session = self.logs_dir / '20261128-235959-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
        active_session.mkdir()
        (active_session / 'app.log').write_text('active line\n', encoding='utf-8')
        append_ai_index_log(self.logs_dir, 'test skip line', data_dir=self.root)

        res = enforce_log_limit(self.logs_dir, 5, active_session_dir=active_session)
        self.assertFalse(old_session.exists())
        self.assertTrue(active_session.exists())
        self.assertLessEqual(res['total_bytes'], 5 * 1024 * 1024)

        # Reject traversal / non-.log / symlink reads
        with self.assertRaises(ValueError):
            read_log_tail(self.logs_dir, '../secret.log')
        with self.assertRaises(ValueError):
            read_log_tail(self.logs_dir, 'notlog.txt')

        # The restored catalog lives below data, while the launcher still uses data/logs.
        restored = self.root / 'restores' / ('c' * 32)
        restored.mkdir(parents=True)
        catalog = ProductionCatalog(restored / 'catalog.sqlite')
        self.addCleanup(catalog.close)
        ai = AISearch(catalog, _BatchStubEncoder())
        self.addCleanup(ai.close)
        save_log_config(restored, 11)
        from http.server import ThreadingHTTPServer
        token = 'tok-test'
        handler_cls = production_handler(catalog, token, ai=ai, logs_dir=self.logs_dir, session_logs_dir=active_session)
        for owner in (handler_cls.setup_jobs, handler_cls.animations, handler_cls.results, handler_cls.thumbnails,
                      handler_cls.backup_jobs, handler_cls.restore_jobs):
            self.addCleanup(owner.close)
        self.assertEqual(ai.logs_dir, self.logs_dir)
        self.assertEqual(ai.data_dir, self.root)
        srv = ThreadingHTTPServer(('127.0.0.1', 0), handler_cls)
        self.addCleanup(srv.server_close)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(srv.shutdown)
        port = srv.server_port
        headers = {'Host': f'127.0.0.1:{port}', 'Origin': f'http://127.0.0.1:{port}', 'X-Aredoko-Token': token}

        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        self.addCleanup(conn.close)
        conn.request('GET', '/api/library/logs', headers=headers)
        r1 = conn.getresponse()
        body1 = json.loads(r1.read())
        self.assertEqual(r1.status, 200)
        self.assertEqual(body1['max_log_mb'], 5)
        self.assertTrue(any(f['id'] == 'ai-index.log' for f in body1['files']))

        conn.request('GET', '/api/library/logs/read?file=ai-index.log', headers=headers)
        r2 = conn.getresponse()
        body2 = json.loads(r2.read())
        self.assertEqual(r2.status, 200)
        self.assertIn('test skip line', body2['content'])

        conn.request('POST', '/api/library/logs/config', body=json.dumps({'max_log_mb': 25}), headers={**headers, 'Content-Type': 'application/json'})
        r3 = conn.getresponse()
        body3 = json.loads(r3.read())
        self.assertEqual(r3.status, 200)
        self.assertEqual(body3['max_log_mb'], 25)
        self.assertEqual(load_log_config(self.root)['max_log_mb'], 25)
        self.assertEqual(load_log_config(restored)['max_log_mb'], 11)

        backup = {'consent': True, 'output': str(self.logs_dir / 'backup'),
                  'selection': {'settings': True, 'history': True, 'reader_progress': True, 'vectors': False}}
        conn.request('POST', '/api/library/backup/start', body=json.dumps(backup),
                     headers={**headers, 'Content-Type': 'application/json'})
        rejected = conn.getresponse()
        rejected.read()
        self.assertEqual(rejected.status, 400)
        self.assertIsNone(handler_cls.backup_jobs.thread)

        conn.request('GET', '/api/library/ai/skipped', headers=headers)
        r4 = conn.getresponse()
        self.assertEqual(r4.status, 200)
        r4.read()


if __name__ == '__main__':
    unittest.main()
