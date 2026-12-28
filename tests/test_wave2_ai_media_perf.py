"""Regression tests for Wave 2-4 Track P2 (AI search, ScoreSpool, media/cache/restore)."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import io
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))

from ai_process import AIUnavailable, prepare_rgb_image
from ai_profiles import DEFAULT_PROFILE
from ai_ranking import fuse_modalities
from ai_score_spool import ScoreSpool
from ai_search import AISearch, _classify_prepare_failure
from animation_sessions import Decoder, AnimationUnavailable
from previews import PreviewUnavailable
from production import ProductionCatalog
from thumbnail_disk import ThumbnailDisk
from video_compat import VideoCompatCache


class _StubEncoder:
    supports_prepared_rgb = True
    resident = False
    device = 'cpu'
    telemetry = {}

    def __init__(self, profile=DEFAULT_PROFILE):
        self.profile = profile
        self.available = True

    def encode(self, operation, value):
        return [1.0] + [0.0] * (self.profile.dimension - 1)

    def encode_batch(self, operation, values, *, mode='normal'):
        return [[1.0] + [0.0] * (self.profile.dimension - 1) for _ in values]

    def close(self):
        pass


class TrackP2RegressionTests(unittest.TestCase):
    def test_prepare_workers_leave_sibling_warning_policy_unchanged(self):
        from PIL import Image
        buf = io.BytesIO()
        Image.new('RGB', (4, 4)).save(buf, format='PNG')
        original_open = Image.open

        def blocked_open(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError('Image header read was not released')
            return original_open(*args, **kwargs)

        with patch('ai_search.native_accel.available', return_value=False), \
             patch.object(Image, 'open', blocked_open), patch.object(Image, 'MAX_IMAGE_PIXELS', 1000), \
             warnings.catch_warnings(record=True) as seen, ThreadPoolExecutor(1) as pool:
            warnings.simplefilter('always', Image.DecompressionBombWarning)
            filters = warnings.filters
            baseline = filters.copy()
            for operation in (_classify_prepare_failure, prepare_rgb_image):
                with self.subTest(operation=operation.__name__):
                    entered, release = threading.Event(), threading.Event()
                    seen.clear()
                    worker = pool.submit(operation, buf.getvalue())
                    try:
                        self.assertTrue(entered.wait(5))
                        warnings.warn('sibling', Image.DecompressionBombWarning)
                        self.assertEqual([str(w.message) for w in seen], ['sibling'])
                        self.assertIs(warnings.filters, filters)
                        self.assertEqual(filters, baseline)
                        self.assertEqual(Image.MAX_IMAGE_PIXELS, 1000)
                    finally:
                        release.set()
                    self.assertIsNotNone(worker.result(timeout=5))
                    self.assertIs(warnings.filters, filters)
                    self.assertEqual(filters, baseline)

    def test_close_during_blocked_encode_persists_cancelled(self):
        from PIL import Image
        entered, stopped = threading.Event(), threading.Event()

        class BlockingEncoder(_StubEncoder):
            def encode_batch(self, operation, values, *, mode='normal'):
                entered.set()
                if not stopped.wait(10):
                    raise TimeoutError('Encoder was not closed')
                raise AIUnavailable('Worker stopped')

            def close(self):
                stopped.set()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            media = root / 'media'
            media.mkdir()
            Image.new('RGB', (4, 4)).save(media / 'image.png')
            with closing(ProductionCatalog(root / 'catalog.sqlite')) as cat:
                rid = cat.add_root(str(media))
                cat.index.scan(rid)
                cat.sync_index()
                encoder = BlockingEncoder(replace(DEFAULT_PROFILE, dimension=4, modalities=('text',)))
                with closing(AISearch(cat, encoder)) as ai:
                    ai.start(scope={'root_ids': [rid]})
                    self.assertTrue(entered.wait(5))
                self.assertFalse(ai.worker.is_alive())
                state = ai.store.state()
                self.assertEqual((state['state'], state['error']), ('cancelled', ''))

    def test_classify_prepare_failure_never_mutates_global_max_image_pixels(self):
        from PIL import Image
        orig = Image.MAX_IMAGE_PIXELS
        try:
            Image.MAX_IMAGE_PIXELS = 12_345_678
            buf = io.BytesIO()
            Image.new('RGB', (4, 4), color=(1, 2, 3)).save(buf, format='PNG')
            _classify_prepare_failure(buf.getvalue())
            _classify_prepare_failure(b'not-a-valid-image')
            self.assertEqual(Image.MAX_IMAGE_PIXELS, 12_345_678)
        finally:
            Image.MAX_IMAGE_PIXELS = orig

    def test_prepare_rejects_oversized_headers_before_decoding(self):
        from PIL import Image
        buf = io.BytesIO()
        Image.new('RGB', (4, 4)).save(buf, format='PNG')
        raw = buf.getvalue()
        with patch('ai_search.native_accel.available', return_value=False), \
             patch('PIL.ImageOps.exif_transpose', side_effect=AssertionError('oversized image decoded')), \
             warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            # Exercise the AI dimension limit, a promoted Pillow warning and
            # Pillow's hard bomb error without allocating an oversized image.
            for pillow_limit in (1000, 12, 7):
                with self.subTest(limit=pillow_limit), patch.object(Image, 'MAX_IMAGE_PIXELS', pillow_limit), \
                     patch('ai_search.MAX_AI_IMAGE_PIXELS', 15), patch('ai_process.MAX_AI_IMAGE_PIXELS', 15):
                    self.assertIsNone(prepare_rgb_image(raw))
                    self.assertEqual(_classify_prepare_failure(raw)[0], 'image_too_large')
                    self.assertEqual(Image.MAX_IMAGE_PIXELS, pillow_limit)

    def test_all_pages_book_skip_only_does_not_double_count_processed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lib = root / 'lib'
            lib.mkdir()
            (lib / 'empty.cbz').write_bytes(b'PK\x05\x06' + b'\x00' * 18)
            cat = ProductionCatalog(root / 'catalog.sqlite')
            self.addCleanup(cat.close)
            rid = cat.add_root(str(lib))
            cat.index.scan(rid)
            cat.sync_index()
            ai = AISearch(cat, _StubEncoder(replace(DEFAULT_PROFILE, dimension=4)))
            self.addCleanup(ai.close)
            scope = {'root_ids': [rid], 'book_pages': 'all_pages'}
            ai.start(scope=scope)
            ai.worker.join(10)
            # Second run hits book_skip_only_rows path; must count processed=1 (not 2!).
            ai.start(scope=scope)
            ai.worker.join(10)
            st = ai.status()
            self.assertEqual(st['state'], 'complete', st)
            self.assertEqual(st['total'], 1)
            self.assertEqual(st['processed'], 1)
            self.assertEqual(st['skipped'], 1)
            self.assertEqual(st['reused'], 0)

    def test_score_spool_stream_matches_page_and_batched_rrf(self):
        total = 2200
        pages = range((total + 119) // 120)
        scores = {i: {'text': i / total, 'cover': (total + 1 - i) / total}
                  for i in range(1, total + 1)}
        with ScoreSpool() as spool:
            for item_id, modes in scores.items():
                spool.add(
                    item_id,
                    modes,
                    literal_hits=1 if item_id % 3 == 0 else 0,
                    literal_words=1,
                    payload={'n': item_id},
                )
            spool.finalize('mean-rrf')
            via_page = []
            for p in pages:
                via_page.extend(spool.page(p, 120)['ranked'])
            via_stream = []
            with spool.open_page_stream(120) as next_page:
                for p in pages:
                    res = next_page(p)
                    self.assertEqual(res['total'], total)
                    self.assertEqual(res['page'], p)
                    via_stream.extend(res['ranked'])
            self.assertEqual(via_stream, via_page)
            self.assertEqual(via_stream, fuse_modalities(scores, 'mean-rrf'))

    def test_acoustic_result_sink_streams_multiple_pages(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            media = root / 'media'
            media.mkdir()
            for i in range(4):
                (media / f'{i}.wav').write_bytes(b'generated-audio')
            with closing(ProductionCatalog(root / 'catalog.sqlite')) as cat:
                rid = cat.add_root(str(media))
                cat.index.scan(rid)
                cat.sync_index()
                origin, *others = sorted(row['id'] for row in cat.search()['items'])
                scores = {key: 1 / key for key in others}
                with closing(AISearch(cat, _StubEncoder())) as ai, \
                     patch.object(ai.audio_acoustics, 'acoustic_frames', return_value=[1]), \
                     patch.object(ai.audio_acoustics, 'score_candidates', return_value=(scores, {}, {})):
                    expected = [ai.similar(origin, limit=2, page=p) for p in range(2)]
                    with patch.object(ScoreSpool, 'page', side_effect=AssertionError('unexpected OFFSET')):
                        actual = ai.similar(origin, limit=2, result_sink=lambda read: [read(0), read(1)])
                    self.assertEqual(actual, expected)
                    self.assertEqual([row['id'] for page in actual for row in page['items']], others)

    def test_thumbnail_disk_recovers_hot_journal(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'thumbs.sqlite'
            key = ('v1', 'image', 1)
            original = b'\x89PNG\r\n\x1a\n' + b'A' * 131072
            with closing(ThumbnailDisk(path=path)) as disk:
                disk.put(key, (original, None))

            # Force dirty pages to spill, then exit without rolling back.
            subprocess.run([sys.executable, '-c', """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA cache_size=1')
db.execute('UPDATE thumbs SET png=zeroblob(length(png))')
os._exit(0)
""", str(path)], check=True, timeout=10)
            journal = Path(str(path) + '-journal')
            self.assertGreater(journal.stat().st_size, 512)
            self.assertNotEqual(journal.read_bytes()[:8], b'\0' * 8)
            with closing(ThumbnailDisk(path=path)) as disk:
                self.assertEqual(disk.get(key), (original, None))

    def test_thumbnail_disk_rejects_linked_companions_before_connect(self):
        for suffix in ('-journal', '-wal', '-shm'):
            for existing in (False, True):
                with self.subTest(suffix=suffix, existing=existing), tempfile.TemporaryDirectory() as td:
                    path = Path(td) / 'thumbs.sqlite'
                    if existing:
                        with closing(ThumbnailDisk(path=path)) as disk:
                            self.assertIsNotNone(disk._open())
                    target = Path(td) / 'protected'
                    target.write_bytes(b'unrelated')
                    companion = Path(str(path) + suffix)
                    if existing:
                        companion.hardlink_to(target)
                    else:
                        try:
                            companion.symlink_to(target)
                        except OSError as error:
                            if os.name != 'nt' or error.winerror != 1314:
                                raise
                            # A junction is a reparse point usable without symlink privilege.
                            import _winapi
                            folder = Path(td) / 'folder'
                            folder.mkdir()
                            _winapi.CreateJunction(str(folder), str(companion))
                    with closing(ThumbnailDisk(path=path)) as disk, patch('thumbnail_disk.sqlite3.connect') as connect:
                        self.assertIsNone(disk._open())
                        connect.assert_not_called()
                        self.assertTrue(disk.disabled)
                    self.assertEqual(path.exists(), existing)
                    self.assertTrue(companion.exists())
                    self.assertEqual(target.read_bytes(), b'unrelated')

    def test_thumbnail_full_replays_replacement_and_evictions_after_rollback(self):
        rollbacks = []
        connect = sqlite3.connect

        class FaultConnection(sqlite3.Connection):
            fault = None

            def fail_full(self):
                error = sqlite3.OperationalError('injected capacity error')
                error.sqlite_errorcode = sqlite3.SQLITE_FULL
                raise error

            def execute(self, sql, *args):
                if self.fault == 'insert' and sql.startswith('INSERT INTO thumbs'):
                    self.fail_full()
                return super().execute(sql, *args)

            def commit(self):
                if self.fault == 'commit':
                    self.fail_full()
                super().commit()

            def rollback(self):
                super().rollback()
                rollbacks.append((self.fault, disk._bytes, disk._count))
                self.fault = 'commit' if self.fault == 'insert' else None

        with tempfile.TemporaryDirectory() as td, \
             patch('thumbnail_disk.sqlite3.connect', lambda *a, **kw: connect(*a, factory=FaultConnection, **kw)), \
             closing(ThumbnailDisk(path=Path(td) / 'thumbs.sqlite', max_bytes=512 * 1024)) as disk:
            payload = b'\x89PNG\r\n\x1a\n' + b'A' * 8184
            for i in range(46):
                key = ('v1', 'image', i)
                disk.put(key, (payload, None))
            # Replace the newest key, which a retry evicting only oldest rows would miss.
            self.assertEqual(disk._count, 46)
            disk.db.fault = 'insert'
            replacement = payload * 8
            disk.put(key, (replacement, None))
            self.assertEqual(rollbacks, [(stage, 46 * len(payload), 46) for stage in ('insert', 'commit')])
            self.assertFalse(disk.disabled)
            self.assertEqual(disk.get(key), (replacement, None))
            totals = disk.db.execute('SELECT SUM(length(png)), COUNT(*) FROM thumbs').fetchone()
            self.assertEqual((disk._bytes, disk._count), totals)
            self.assertLessEqual(disk._bytes, 384 * 1024)
            self.assertIsNone(disk.get(('v1', 'image', 0)))

    def test_thumbnail_disk_evicts_near_page_cap(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / 'thumbs.sqlite'
            # Small 1 MiB cap exercises SQLite page overhead near max_page_count.
            disk = ThumbnailDisk(path=db_path, max_bytes=1 * 1024 * 1024)
            try:
                payload = b'\x89PNG\r\n\x1a\n' + (b'A' * 8184)
                for idx in range(250):
                    disk.put(('v1', 'image', idx + 1, 'rev', 0, 256), (payload, None))
                self.assertFalse(disk.disabled, 'ThumbnailDisk must evict & retry rather than disable on SQLITE_FULL')
                self.assertIsNotNone(disk.get(('v1', 'image', 250, 'rev', 0, 256)))
            finally:
                disk.close()

    def test_video_compat_unlinks_unpublished_mp4_on_revalidation_exception(self):
        class _FakePreviews:
            def __init__(self):
                self.calls = 0

            def video_compat_revision(self, item_id):
                self.calls += 1
                if self.calls >= 2:
                    raise PreviewUnavailable('Excluded mid-transcode')
                return 'a' * 64

            def open_video_for_compat(self, item_id, rev):
                class _Ctx:
                    def __enter__(self):
                        return io.BytesIO(b'fake'), rev
                    def __exit__(self, *args):
                        return False
                return _Ctx()

        cache = VideoCompatCache(_FakePreviews())
        self.addCleanup(cache.close)

        def fake_transcode(handle, target_path):
            target_path.write_bytes(b'0' * 128)
            return 128

        with patch.object(cache, '_transcode', side_effect=fake_transcode):
            with self.assertRaises(PreviewUnavailable):
                cache.manifest(1)
        out_dir = Path(cache.directory.name)
        self.assertEqual(list(out_dir.glob('*.mp4')), [])
        self.assertEqual(cache.total_bytes, 0)

    def test_animation_decoder_rejects_frame_exceeding_batch_budget(self):
        from PIL import Image
        # 6000x6000 RGBA = 144 MiB > 128 MiB MAX_BATCH_BYTES (within 64MP and 16384 edge)
        with tempfile.TemporaryFile() as fh:
            Image.new('1', (6000, 6000), color=0).save(fh, format='PNG')
            fh.seek(0)
            with self.assertRaises(AnimationUnavailable):
                Decoder(fh, {'revision': 'r', 'item_id': 1}, lambda rev: None, original_size=True)

    def test_single_root_join_driver_switches_by_root_size(self):
        import ai_search as ai_mod
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lib = root / 'lib'
            lib.mkdir()
            for idx in range(4):
                (lib / f'img{idx}.png').write_bytes(b'\x89PNG\r\n\x1a\n' + b'\x00' * 32)
            cat = ProductionCatalog(root / 'catalog.sqlite')
            self.addCleanup(cat.close)
            rid = cat.add_root(str(lib))
            cat.index.scan(rid)
            cat.sync_index()
            ai = AISearch(cat, _StubEncoder(replace(DEFAULT_PROFILE, dimension=4)))
            self.addCleanup(ai.close)
            _, join_small, _, _ = ai._row_query_parts(scope={'root_ids': [rid]})
            self.assertNotIn('CROSS JOIN', join_small)
            with patch.object(ai_mod, '_SINGLE_ROOT_KEYSET_THRESHOLD', 2):
                _, join_large, _, _ = ai._row_query_parts(scope={'root_ids': [rid]})
            self.assertIn('CROSS JOIN', join_large)


if __name__ == '__main__':
    unittest.main()
