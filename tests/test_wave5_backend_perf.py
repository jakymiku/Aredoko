"""Wave 5A regression checks on generated media and isolated stores."""
from contextlib import closing
import io
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from ai_profiles import DEFAULT_PROFILE
from ai_search import AISearch, VectorStore, revision
from audio_acoustics import ACOUSTIC_DIMENSION
from live_backup import BackupSelection, capture_live
import previews
from production import ProductionCatalog
from production_server import create_ai
from storage_backup import RecoveryError, restore
from test_audio_acoustics import DummyEncoder
from thumbnail_cache import ThumbnailCache


class Wave5BackendTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.catalog = ProductionCatalog(self.base / 'library.sqlite')
        self.addCleanup(self.catalog.close)
        self.media = self.base / 'media'
        self.media.mkdir()
        self.vectors = DEFAULT_PROFILE.store_path(self.catalog.path)

    def scan(self, folder_books=False):
        self.root = self.catalog.add_root(str(self.media), folder_books=folder_books)
        self.catalog.index.scan(self.root)
        self.catalog.sync_index()
        return self.catalog.search()['items']

    def cache(self):
        cache = ThumbnailCache(previews.PreviewReader(self.catalog))
        self.addCleanup(cache.close)
        return cache

    @staticmethod
    def png(color):
        from PIL import Image
        stream = io.BytesIO()
        Image.new('RGB', (32, 32), color).save(stream, 'PNG', compress_level=0)
        return stream.getvalue()

    def test_zip_opens_and_content_scope_invalidation(self):
        book = self.media / 'sample.cbz'
        def write(color):
            with zipfile.ZipFile(book, 'w') as archive:
                archive.writestr('10.png', self.png('green'))
                archive.writestr('2.png', self.png(color))
        write('red')
        before = book.read_bytes()
        info = book.stat()
        item = self.scan()[0]['id']
        cache = self.cache()
        with patch('zipfile.ZipFile', wraps=zipfile.ZipFile) as opened:
            first = cache.read(item)
            self.assertEqual(opened.call_count, 1)
            opened.reset_mock()
            with patch.object(cache, '_decode', side_effect=AssertionError('decoded RAM hit')):
                self.assertEqual(cache.read(item), first)
            self.assertEqual(opened.call_count, 0)
        self.assertEqual(book.read_bytes(), before)
        self.assertEqual(book.stat().st_mtime_ns, info.st_mtime_ns)
        write('blue')
        os.utime(book, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(book.stat().st_size, info.st_size)
        self.assertNotEqual(cache.read(item), first)
        self.catalog.set_excludes(self.root, ['*.cbz'])
        with self.assertRaises(previews.PreviewUnavailable):
            cache.read(item)
        self.catalog.set_excludes(self.root, [])
        os.utime(book, ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))
        with self.assertRaises(previews.ReaderChanged):
            cache.read(item)

    def test_exclusion_during_decode_prevents_cache_publication(self):
        with zipfile.ZipFile(self.media / 'book.zip', 'w') as archive:
            archive.writestr('01.png', self.png('red'))
        item = self.scan()[0]['id']
        cache = self.cache()
        decode = cache._decode
        def exclude(*args):
            self.catalog.set_excludes(self.root, ['*.zip'])
            return decode(*args)
        with patch.object(cache, '_decode', side_effect=exclude), self.assertRaises(previews.PreviewUnavailable):
            cache.read(item)
        self.assertFalse(cache.cache)

    def test_folder_hit_checks_both_inventories_and_noncover_changes(self):
        folder = self.media / 'book'
        folder.mkdir()
        (folder / '01.png').write_bytes(self.png('red'))
        other = folder / '02.png'
        other.write_bytes(self.png('blue'))
        item = self.scan(folder_books=True)[0]['id']
        cache = self.cache()
        with patch('previews.folder_pages', wraps=previews.folder_pages) as scans:
            first = cache.read(item)
            self.assertLessEqual(scans.call_count, 6)
            scans.reset_mock()
            self.assertEqual(cache.read(item), first)
            self.assertEqual(scans.call_count, 2)
        other.write_bytes(b'changed')
        with self.assertRaises(previews.ReaderChanged):
            cache.read(item)

    def test_one_copy_and_verification_per_pinned_database(self):
        (self.media / 'image.png').write_bytes(b'fixture')
        item = self.scan()[0]['id']
        store = VectorStore(self.vectors, writer_fence=self.catalog.writer_fence)
        store.save_state({'state': 'complete', 'processed': 1})
        calls = []
        fence = self.catalog.writer_fence
        class Traced(sqlite3.Connection):
            def backup(db, *args, **kwargs):
                calls.append(('copy', fence.paused))
                if len(calls) == 1:
                    self.catalog.update([item], {'tags': ['later']})
                    store.save_state({'state': 'complete', 'processed': 2})
                return super().backup(*args, **kwargs)

            def execute(db, sql, *args, **kwargs):
                if 'integrity_check' in sql.lower():
                    calls.append(('verify', fence.paused))
                return super().execute(sql, *args, **kwargs)

        output = self.base / 'bundle'
        def publish(commit):
            self.assertFalse(output.exists())
            commit()
            self.assertTrue((output / 'manifest.json').is_file())
        connect = sqlite3.connect
        with patch('sqlite3.connect', side_effect=lambda *a, **kw: connect(*a, factory=Traced, **kw)):
            capture_live(self.catalog, output, quiesce=fence.pause,
                         selection=BackupSelection(vectors=True), publish=publish)
        self.assertEqual(calls, [('copy', False)] * 2 + [('verify', False)] * 2)
        self.assertEqual(self.catalog.get(item)['tags'], ['later'])
        self.assertEqual(store.state()['processed'], 2)
        restored = self.base / 'restored'
        restore(output, restored)
        with closing(sqlite3.connect(restored / 'catalog.sqlite')) as db:
            self.assertEqual(json.loads(db.execute('SELECT tags FROM items').fetchone()[0]), [])
        with closing(sqlite3.connect(DEFAULT_PROFILE.store_path(restored / 'catalog.sqlite'))) as db:
            self.assertEqual(json.loads(db.execute('SELECT json FROM ai_state').fetchone()[0])['processed'], 1)

    def test_unsupported_schema_cannot_be_redacted_or_published(self):
        with self.catalog.connect() as db:
            db.execute('CREATE TRIGGER unexpected AFTER DELETE ON view_history BEGIN DELETE FROM items; END')
        output = self.base / 'bundle'
        with self.assertRaisesRegex(RecoveryError, 'Unsupported database objects'):
            capture_live(self.catalog, output, quiesce=self.catalog.writer_fence.pause,
                         selection=BackupSelection(history=False))
        self.assertFalse(output.exists())
        self.assertFalse(list(self.base.glob('.aredoko-capture-*')))

    def test_change_before_atomic_publication_is_rejected(self):
        output = self.base / 'bundle'
        def publish(commit):
            stage, = self.base.glob('.aredoko-capture-*')
            (stage / 'catalog.sqlite').write_bytes(b'changed')
            commit()
        with self.assertRaisesRegex(RecoveryError, 'Bundle file changed'):
            capture_live(self.catalog, output, quiesce=self.catalog.writer_fence.pause, publish=publish)
        self.assertFalse(output.exists())
        self.assertFalse(list(self.base.glob('.aredoko-capture-*')))

    def test_vector_failures_are_distinct_from_missing_models(self):
        def status():
            ai = create_ai(self.catalog, models_root=self.base / 'missing')
            try:
                value = ai.status()
                self.assertFalse(value['available'])
                self.assertNotIn(str(self.base), value['error'])
                if value['status_code'] != 'model_missing':
                    self.assertNotEqual(value['model'], '未導入')
                return value['status_code'], value['error']
            finally:
                ai.close()
        self.assertEqual(status()[0], 'model_missing')
        with closing(sqlite3.connect(self.vectors)) as db, db:
            db.execute("UPDATE ai_profile SET value='other'")
        self.assertEqual(status()[0], 'corrupt_profile')
        with closing(sqlite3.connect(self.vectors)) as db:
            db.execute('PRAGMA user_version=99')
        version, guidance = status()
        self.assertEqual(version, 'stale_index')
        self.assertIn('Aredoko', guidance)
        self.vectors.write_bytes(b'invalid SQLite header')
        corrupt, guidance = status()
        self.assertEqual(corrupt, 'stale_index')
        self.assertIn('AI索引', guidance)
        self.assertEqual(self.vectors.read_bytes(), b'invalid SQLite header')

    def test_invalid_vector_schema_and_saved_state_are_index_failures(self):
        with closing(sqlite3.connect(self.vectors)) as db:
            db.execute('CREATE TABLE ai_profile(wrong TEXT)')
        self.assertEqual(create_ai(self.catalog).status()['status_code'], 'stale_index')
        with closing(sqlite3.connect(self.vectors)) as db, db:
            db.execute('DROP TABLE ai_profile')
            db.execute("INSERT INTO ai_state VALUES(1, 'invalid JSON')")
        self.assertEqual(create_ai(self.catalog).status()['status_code'], 'stale_index')

    def test_partial_descriptor_does_not_reorder_text_cosines(self):
        for name in ('a.wav', 'b.wav', 'c.wav'):
            (self.media / name).write_bytes(b'RIFF generated')
        rows = self.scan()
        ai = AISearch(self.catalog, DummyEncoder())
        self.addCleanup(ai.close)
        for row, cosine in zip(rows, (.25, .40, .55)):
            vector = [cosine, math.sqrt(1 - cosine**2)] + [0.] * (DEFAULT_PROFILE.dimension - 2)
            ai.store.put(row['id'], revision(row), {'text': vector})
        weak = rows[0]
        ai.audio_acoustics.put_features(weak['id'], revision(weak), [{
            'at_ms': 500, 'vector': [1.] + [0.] * (ACOUSTIC_DIMENSION - 1),
            'descriptors': ['grand piano'],
        }])
        for query in ('piano', 'soft piano'):
            score, evidence = ai.audio_acoustics.rank(rows, query)[weak['id']]
            self.assertGreater(score, 0)
            self.assertLess(score, .25)
            self.assertEqual(evidence['start_ms'], 500)
            for policy in ('max', 'mean-rrf'):
                result = ai.search(query, source='text', ranking=policy)
                self.assertEqual([r['id'] for r in result['items']], [r['id'] for r in reversed(rows)])
