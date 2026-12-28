"""Focused regression tests for Wave 2-3 Backend Track P1 fixes (H02, H03, H06, M03+P2, M01, H10)."""
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import uuid
import zipfile
from http.server import ThreadingHTTPServer

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tools'))

from ai_process import AIUnavailable, EncoderProcess
from ai_profiles import DEFAULT_PROFILE
from ai_scope import validate_scope
from ai_search import AISearch
from audio_direct_feature import AudioDirectFeature
from create_preview_fixture import png
from page_batch import start_batch
from page_index import PageIndex
from page_text import PageTextIndex
from previews import PreviewReader
from production import ProductionCatalog
from production_server import DisabledAI, production_handler
from result_sessions import ResultSessions, ResultUnavailable
from shelves import ShelfStore
from tag_candidate_search import search_candidates
from tag_suggestions import TagProposal, TagSuggestions, TaggerInfo
from video_direct_feature import VideoDirectFeature


class _TextOnlyEncoder:
    available = True
    device = 'cpu-test'
    profile = replace(DEFAULT_PROFILE, dimension=8, modalities=('text',))

    def encode(self, operation, value):
        return [1.0] + [0.0] * 7

    def close(self):
        pass


class _CoverSkippingEncoder:
    available = True
    device = 'cpu-test'
    profile = replace(DEFAULT_PROFILE, dimension=8)

    def __init__(self, skip_index=0):
        self.calls = 0
        self.skip_index = skip_index

    def encode(self, operation, value):
        idx = self.calls
        self.calls += 1
        if operation == 'image' and idx == self.skip_index:
            return None
        return [1.0] + [0.0] * 7

    def close(self):
        pass


class _FakeTagger:
    info = TaggerInfo('wave2-test', '1', 'model-w2', 'rev-1', 'cover-v1')

    def __init__(self):
        self.output = [TagProposal('候補A', '根拠A')]

    def suggest(self, source, cancelled):
        return self.output


class _FakeTextExtractor:
    info = TaggerInfo('wave2-text', '1', 'text-m1', 'rev-1', 'page-v1')

    def extract(self, payload, cancelled):
        return '図書室 テスト本文'


class _HTTPHelperMixin:
    def _start_server(self, catalog, *, ai=None, tagger=None, text_extractor=None, audio_feature=None, video_feature=None):
        handler = production_handler(
            catalog, 'wave2-token', ai=ai or DisabledAI(), tagger=tagger,
            text_extractor=text_extractor, audio_feature=audio_feature, video_feature=video_feature,
        )
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(5)
            for obj in (handler.results, handler.animations, handler.thumbnails,
                        handler.setup_jobs, handler.audio_content, handler.video_content):
                obj.close()

        self.addCleanup(stop)
        origin = f'http://127.0.0.1:{server.server_port}'
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def request(path, body=None, token='wave2-token'):
            headers = {'Origin': origin, 'X-Aredoko-Token': token}
            data = None
            if body is not None:
                headers['Content-Type'] = 'application/json'
                data = json.dumps(body).encode('utf-8')
            req = urllib.request.Request(origin + path, data=data, headers=headers)
            try:
                with opener.open(req, timeout=5) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as err:
                with err:
                    return err.code, json.load(err)

        return request, handler


class H02ScopeArchiveTests(unittest.TestCase):
    def test_validate_scope_preserves_archive_and_collapses_only_full_coverage(self):
        self.assertEqual(validate_scope({'kind': 'archive'})['kind'], 'archive')
        self.assertEqual(validate_scope({'kind': 'archive,image'})['kind'], 'image,archive')
        self.assertEqual(validate_scope({'kind': 'image,archive'})['kind'], 'image,archive')
        self.assertEqual(validate_scope({'kind': 'compressed,image'})['kind'], 'image,compressed')
        # 6 elements missing 'material' MUST NOT collapse to ''!
        six_without_material = validate_scope({'kind': 'book,image,video,audio,compressed,archive'})
        self.assertEqual(six_without_material['kind'], 'book,image,video,audio,compressed,archive')
        # All 6 UI groups collapse to ''.
        self.assertEqual(validate_scope({'kind': 'book,image,video,audio,compressed,material'})['kind'], '')
        # All 6 persistent TYPES collapse to ''.
        self.assertEqual(validate_scope({'kind': 'book,image,video,audio,archive,material'})['kind'], '')
        # All 7 query kinds collapse to ''.
        self.assertEqual(validate_scope({'kind': 'book,image,video,audio,compressed,archive,material'})['kind'], '')

    def test_archive_scope_selects_only_zip_items_in_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            media = base / 'media'
            media.mkdir()
            with zipfile.ZipFile(media / 'pack.zip', 'w') as zf:
                zf.writestr('01.png', png())
            with zipfile.ZipFile(media / 'comic.cbz', 'w') as zf:
                zf.writestr('01.png', png())
            (media / 'pic.png').write_bytes(png())
            (media / 'sound.wav').write_bytes(b'generated-wav')

            cat = ProductionCatalog(base / 'catalog.sqlite')
            self.addCleanup(cat.close)
            root = cat.add_root(str(media))
            cat.start_scan(root)
            cat._worker.join(10)

            ai = AISearch(cat, _TextOnlyEncoder())
            self.addCleanup(ai.close)
            self.assertEqual(ai.coverage({'root_ids': [root], 'kind': 'archive'})['candidate_total'], 1)
            self.assertEqual(ai.coverage({'root_ids': [root], 'kind': 'archive,image'})['candidate_total'], 2)
            self.assertEqual(ai.coverage({'root_ids': [root], 'kind': 'compressed'})['candidate_total'], 2)


class H03ExcludesTagAndBusy503Tests(_HTTPHelperMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.media = self.base / 'media'
        self.media.mkdir()
        (self.media / 'keep.png').write_bytes(png(color=(20, 40, 200)))
        (self.media / 'secret.png').write_bytes(png(color=(200, 40, 20)))
        with zipfile.ZipFile(self.media / 'book.cbz', 'w') as zf:
            zf.writestr('01.png', png())
        self.catalog = ProductionCatalog(self.base / 'catalog.sqlite')
        self.addCleanup(self.catalog.close)
        self.root = self.catalog.add_root(str(self.media))
        self.catalog.index.scan(self.root)
        self.catalog.sync_index()
        self.by_title = {r['title']: r['id'] for r in self.catalog.search()['items']}

    def test_tag_candidate_search_applies_excludes_immediately_before_rescan(self):
        tagger = _FakeTagger()
        service = TagSuggestions(self.catalog, tagger)
        keep_id = self.by_title['keep.png']
        secret_id = self.by_title['secret.png']
        service.generate(keep_id, uuid.uuid4().hex)
        service.generate(secret_id, uuid.uuid4().hex)
        self.assertEqual(search_candidates(service, '')['total'], 2)

        # Exclude secret.png WITHOUT rescanning: must vanish immediately from both COUNT and rows.
        self.catalog.set_excludes(self.root, ['secret.png'])
        all_res = search_candidates(service, '')
        self.assertEqual(all_res['total'], 1)
        self.assertEqual([i['id'] for i in all_res['items']], [keep_id])
        scoped_res = search_candidates(service, '候補A', root_ids=[self.root])
        self.assertEqual(scoped_res['total'], 1)
        self.assertEqual([i['id'] for i in scoped_res['items']], [keep_id])

    def test_direct_routes_accept_tag_filter_and_audio_video_features_allow_tag(self):
        tagger = _FakeTagger()
        extractor = _FakeTextExtractor()
        keep_id = self.by_title['keep.png']
        secret_id = self.by_title['secret.png']
        book_id = self.by_title['book.cbz']
        self.catalog.update([keep_id, book_id], {'tags': ['対象タグ']})
        self.catalog.update([secret_id], {'tags': ['別タグ']})

        suggestions = TagSuggestions(self.catalog, tagger)
        suggestions.generate(keep_id, uuid.uuid4().hex)
        suggestions.generate(secret_id, uuid.uuid4().hex)

        previews = PreviewReader(self.catalog)
        pindex = PageIndex(self.catalog, previews)
        ptext = PageTextIndex(self.catalog, pindex, extractor)
        pindex.refresh(book_id)
        listing = pindex.list(book_id)
        ptext.generate(book_id, [listing['pages'][0]['page_id']], listing['source_revision'], uuid.uuid4().hex)

        recorded = []

        class _StubAudioFeature:
            def status(self): return {'supported': True, 'available': True, 'state': 'idle'}
            def search(self, query, **opts): recorded.append(('audio.search', query, opts)); return {'items': [], 'total': 0}
            def similar(self, item_id, **opts): recorded.append(('audio.similar', item_id, opts)); return {'items': [], 'total': 0}
            def search_video_audio(self, query, **opts): recorded.append(('va.search', query, opts)); return {'items': [], 'total': 0}
            def similar_video_audio(self, item_id, **opts): recorded.append(('va.similar', item_id, opts)); return {'items': [], 'total': 0}
            def close(self): pass

        class _StubVideoFeature:
            def status(self): return {'supported': True, 'available': True, 'state': 'idle'}
            def search(self, query, **opts): recorded.append(('video.search', query, opts)); return {'items': [], 'total': 0}
            def similar(self, item_id, **opts): recorded.append(('video.similar', item_id, opts)); return {'items': [], 'total': 0}
            def close(self): pass

        request, _ = self._start_server(
            self.catalog, tagger=tagger, text_extractor=extractor,
            audio_feature=_StubAudioFeature(), video_feature=_StubVideoFeature(),
        )

        # Direct HTTP routes accept 'tag' and filter accurately.
        st, body = request('/api/library/tag-suggestions/search', {'query': '', 'tag': '対象タグ'})
        self.assertEqual((st, body['total'], [i['id'] for i in body['items']]), (200, 1, [keep_id]))
        st, body = request('/api/library/tag-suggestions/search', {'query': '', 'tag': '該当なし'})
        self.assertEqual((st, body['total']), (200, 0))

        st, body = request('/api/library/page-text/search', {'query': '図書室', 'tag': '対象タグ'})
        self.assertEqual((st, body['total'], [i['id'] for i in body['items']]), (200, 1, [book_id]))
        st, body = request('/api/library/page-text/search', {'query': '図書室', 'tag': '別タグ'})
        self.assertEqual((st, body['total']), (200, 0))

        for route, payload in (
            ('/api/library/video-ai/search', {'query': 'テスト', 'tag': '対象タグ'}),
            ('/api/library/video-ai/similar', {'item_id': 1, 'tag': '対象タグ'}),
            ('/api/library/video-audio-ai/search', {'query': 'テスト', 'tag': '対象タグ'}),
            ('/api/library/video-audio-ai/similar', {'item_id': 1, 'tag': '対象タグ'}),
            ('/api/library/audio-ai/search', {'query': 'テスト', 'tag': '対象タグ'}),
            ('/api/library/audio-ai/similar', {'item_id': 1, 'tag': '対象タグ'}),
        ):
            st, _ = request(route, payload)
            self.assertEqual(st, 200, route)
        self.assertEqual(len(recorded), 6)
        self.assertTrue(all(call[2].get('tag') == '対象タグ' for call in recorded))

        # Verify real AudioDirectFeature._search and VideoDirectFeature.search accept 'tag' before _ensure().
        audio_feat = AudioDirectFeature(self.catalog, DisabledAI())
        video_feat = VideoDirectFeature(self.catalog, DisabledAI())
        self.addCleanup(audio_feat.close)
        self.addCleanup(video_feat.close)
        # Valid tag passes validation and reaches AIUnavailable (no encoder), NOT ValueError('Invalid ... options').
        with self.assertRaises(AIUnavailable):
            audio_feat.search('雨', tag='対象タグ')
        with self.assertRaises(AIUnavailable):
            audio_feat.search_video_audio('雨', tag='対象タグ')
        with self.assertRaises(AIUnavailable):
            video_feat.search('雨', tag='対象タグ')
        # Invalid empty tag still fails validation with ValueError.
        with self.assertRaises(ValueError):
            audio_feat.search('雨', tag='   ')
        with self.assertRaises(ValueError):
            video_feat.search('雨', tag='   ')

    def test_only_sqlite_busy_or_locked_returns_503_on_get_and_post(self):
        _, handler = self._start_server(self.catalog)
        # Exercise the dispatch boundary directly so we can verify the original
        # exception reaches the server's error handler without a retry response.
        instance = handler.__new__(handler)
        for method in ('GET', 'POST'):
            dispatch = getattr(instance, 'do_' + method)
            for code, message, retry in (
                (sqlite3.SQLITE_BUSY_SNAPSHOT, 'snapshot conflict', True),
                (sqlite3.SQLITE_LOCKED_SHAREDCACHE, 'shared cache conflict', True),
                (None, 'database is busy', True),
                (None, 'database table is locked', True),
                (sqlite3.SQLITE_FULL, 'database or disk is full', False),
                (None, 'attempt to write a readonly database', False),
                (sqlite3.SQLITE_ERROR, 'no such table: busy', False),
                (None, 'no such table: locked', False),
                (None, 'no such table: missing', False),
            ):
                error = sqlite3.OperationalError(message)
                if code is not None:
                    error.sqlite_errorcode = code
                with self.subTest(method=method, message=message), \
                     patch.object(instance, '_handle_' + method, side_effect=error), \
                     patch.object(instance, 'send') as send:
                    if retry:
                        dispatch()
                        send.assert_called_once_with(503, {'error': 'Database busy; retry shortly'})
                    else:
                        with self.assertRaises(sqlite3.OperationalError) as raised:
                            dispatch()
                        self.assertIs(raised.exception, error)
                        send.assert_not_called()

    def test_sqlite_locked_returns_http_503_on_get_and_post(self):
        request, _ = self._start_server(self.catalog)
        with patch.object(self.catalog, 'search', side_effect=sqlite3.OperationalError('database is locked')):
            st, body = request('/api/items')
        self.assertEqual((st, body), (503, {'error': 'Database busy; retry shortly'}))

        with patch.object(self.catalog, 'registered_roots', side_effect=sqlite3.OperationalError('database is locked')):
            st, body = request('/api/library/roots')
        self.assertEqual((st, body), (503, {'error': 'Database busy; retry shortly'}))

        with patch.object(self.catalog, 'update', side_effect=sqlite3.OperationalError('database is locked')):
            st, body = request('/api/items/update', {'ids': [self.by_title['keep.png']], 'changes': {'favorite': True}})
        self.assertEqual((st, body), (503, {'error': 'Database busy; retry shortly'}))

        with patch.object(self.catalog.terms, 'upsert', side_effect=sqlite3.OperationalError('database is locked')):
            st, body = request('/api/library/terms', {'term': 'テスト語'})
        self.assertEqual((st, body), (503, {'error': 'Database busy; retry shortly'}))


class H06DeadlockAndShelfHygieneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.media = self.base / 'media'
        self.media.mkdir()
        (self.media / 'visible.png').write_bytes(png())
        (self.media / 'excluded.png').write_bytes(png())
        self.catalog = ProductionCatalog(self.base / 'catalog.sqlite')
        self.addCleanup(self.catalog.close)
        self.root = self.catalog.add_root(str(self.media))
        self.catalog.index.scan(self.root)
        self.catalog.sync_index()
        self.by_title = {r['title']: r['id'] for r in self.catalog.search()['items']}

    def test_term_relations_shares_catalog_guard_and_concurrent_delete_history_never_deadlocks(self):
        self.assertIs(self.catalog.terms._guard, self.catalog._guard)
        item_id = self.by_title['visible.png']
        errors = []
        stop = threading.Event()

        def term_writer():
            try:
                for i in range(60):
                    if stop.is_set():
                        return
                    self.catalog.terms.upsert({'term': f'語{i % 10}', 'aliases': [f'別{i % 10}'], 'related': ['関連']})
                    if i % 5 == 0:
                        self.catalog.terms.import_entries({
                            'format': 'aredoko-related-terms',
                            'version': 1,
                            'entries': [{'term': '一括語', 'aliases': ['一括別'], 'related': ['関連']}],
                        })
                    if i % 7 == 0:
                        try:
                            self.catalog.terms.delete('一括語')
                        except KeyError:
                            pass
            except Exception as ex:
                errors.append(ex)
                stop.set()

        def history_writer():
            try:
                for _ in range(60):
                    if stop.is_set():
                        return
                    gen = self.catalog.history_status()['generation']
                    self.catalog.record_view(item_id, gen)
                    res = self.catalog.delete_history(generation=gen, consent=True)
                    # Also exercise removed == 0 branch.
                    self.catalog.delete_history(generation=res['generation'], consent=True)
            except Exception as ex:
                errors.append(ex)
                stop.set()

        t1 = threading.Thread(target=term_writer)
        t2 = threading.Thread(target=history_writer)
        t1.start()
        t2.start()
        t1.join(15)
        t2.join(15)
        self.assertFalse(t1.is_alive(), 'Potential deadlock in term_writer')
        self.assertFalse(t2.is_alive(), 'Potential deadlock in history_writer')
        self.assertEqual(errors, [])

    def test_delete_history_generation_semantics_for_removed_and_zero_removed(self):
        item_id = self.by_title['visible.png']
        gen0 = self.catalog.result_generation()
        hgen = self.catalog.history_status()['generation']
        self.catalog.record_view(item_id, hgen)
        # Recording a view must NOT invalidate frozen history sessions.
        self.assertEqual(self.catalog.result_generation(), gen0)

        # Deleting an existing history entry increments result_generation atomically.
        res1 = self.catalog.delete_history(generation=hgen, consent=True)
        self.assertEqual(res1['removed'], 1)
        gen1 = self.catalog.result_generation()
        self.assertGreater(gen1[1], gen0[1])

        # Deleting when removed == 0 STILL increments result_generation.
        res2 = self.catalog.delete_history(generation=res1['generation'], consent=True)
        self.assertEqual(res2['removed'], 0)
        gen2 = self.catalog.result_generation()
        self.assertGreater(gen2[1], gen1[1])

    def test_set_root_shelf_checks_enabled_first_honors_excludes_and_strips_whitespace(self):
        # 1. Exclusions honored during fill_unset=True.
        self.catalog.set_excludes(self.root, ['excluded.png'])
        res = self.catalog.set_root_shelf(self.root, '  作品棚  ', fill_unset=True)
        self.assertEqual(res, {'default_shelf': '作品棚', 'updated': 1})
        self.assertEqual(self.catalog.get(self.by_title['visible.png'])['shelf'], '作品棚')
        self.assertEqual(self.catalog.get(self.by_title['excluded.png'])['shelf'], '')
        self.assertEqual(self.catalog.get(self.by_title['excluded.png'])['shelf_ids'], [])

        # 2. Whitespace-only shelf never creates a whitespace shelf entry.
        self.catalog.update([self.by_title['visible.png']], {'shelf': '   '})
        self.assertEqual(self.catalog.get(self.by_title['visible.png'])['shelf'], '')
        self.assertEqual(self.catalog.get(self.by_title['visible.png'])['shelf_ids'], [])
        with self.catalog.connect() as db:
            ShelfStore.scalar_in_transaction(db, 'item', [self.by_title['visible.png']], ' \t ')
        self.assertNotIn('   ', self.catalog.shelves())
        self.assertNotIn(' \t ', self.catalog.shelves())

        # 3. enabled=1 is checked BEFORE scalar_in_transaction (even on multi-shelf or unknown root).
        s1 = self.catalog.change_shelf('create', name='棚1')['id']
        s2 = self.catalog.change_shelf('create', name='棚2')['id']
        self.catalog.set_root_shelves([self.root], [s1, s2], fill_unset=False)
        self.catalog.unregister_root(self.root)
        with self.assertRaisesRegex(ValueError, 'Unknown registered root'):
            self.catalog.set_root_shelf(self.root, '新棚')
        with self.assertRaisesRegex(ValueError, 'Unknown registered root'):
            self.catalog.set_root_shelf(999999, '新棚')
        self.assertNotIn('新棚', self.catalog.shelves())


class M03P2ResultSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.media = self.base / 'media'
        self.media.mkdir()
        img = png()
        for i in range(10):
            (self.media / f'{i:02d}.png').write_bytes(img)
        self.catalog = ProductionCatalog(self.base / 'catalog.sqlite')
        self.addCleanup(self.catalog.close)
        self.root = self.catalog.add_root(str(self.media))
        self.catalog.index.scan(self.root)
        self.catalog.sync_index()
        self.items = self.catalog.search()['items']
        self.owner = ResultSessions(
            self.catalog,
            lambda conds, consume, cancelled: self.catalog.search(limit=120, result_sink=consume, cancelled=cancelled),
            parent=self.base,
        )
        self.addCleanup(self.owner.close)

    def test_stopped_session_is_removed_retired_and_does_not_poison_new_sessions(self):
        sid1 = '1' * 32
        self.owner.create(sid1, {'mode': 'literal'})
        session = self.owner.sessions[sid1]
        directory = session.path.parent

        # Force an exception inside retain() after commit by sabotaging session.db.
        # session.edit() catches it in retain(), sets session.stop.set(), and returns kept_session=False.
        real_db = session.db

        class _FailingWriteDB:
            def __getattr__(self, name):
                return getattr(real_db, name)

            def __enter__(self):
                raise sqlite3.OperationalError('disk full during retain patch')

            def __exit__(self, *args):
                return False

        session.db = _FailingWriteDB()
        result = self.owner.edit(sid1, [self.items[0]['id']], 'favorite_add', [], keep_session=True)
        self.assertFalse(result['kept_session'])
        self.assertTrue(session.stop.is_set())
        # Session was removed from self.sessions, retired, and cleaned up!
        self.assertNotIn(sid1, self.owner.sessions)
        self.assertIn(sid1, self.owner.retired)
        self.assertFalse(directory.exists())
        self.assertEqual(session.bytes(), 0)

        # Creating 3 new sessions works cleanly without FileNotFoundError or lost capacity.
        for ch in ('2', '3', '4'):
            self.owner.create(ch * 32, {'mode': 'literal'})
        self.assertEqual(len(self.owner.sessions), 3)

    def test_frozen_result_bytes_returns_zero_when_stopped_or_missing(self):
        sid = '5' * 32
        self.owner.create(sid, {'mode': 'literal'})
        session = self.owner.sessions[sid]
        self.assertGreater(session.bytes(), 0)
        session.stop.set()
        self.assertEqual(session.bytes(), 0)
        session.stop.clear()
        with patch.object(Path, 'stat', side_effect=FileNotFoundError):
            self.assertEqual(session.bytes(), 0)

    def test_currents_reuses_root_resolve_within_one_call_only(self):
        import previews
        sid = '6' * 32
        self.owner.create(sid, {'mode': 'literal'})
        resolved_roots = []
        orig_resolve = Path.resolve

        def spy_resolve(path_self, *args, **kwargs):
            if str(path_self).endswith('media'):
                resolved_roots.append(path_self)
            return orig_resolve(path_self, *args, **kwargs)

        with patch.object(Path, 'resolve', spy_resolve):
            res = self.owner.read(sid, 0, 10)
        self.assertEqual(len(res['items']), 10)
        # Only 1 root resolve for all 10 items in a single _currents() call!
        self.assertEqual(len(resolved_roots), 1)

        with patch.object(Path, 'resolve', spy_resolve):
            self.owner.read(sid, 0, 10)
        # Fresh per-call cache on the next read -> exactly 1 more root resolve.
        self.assertEqual(len(resolved_roots), 2)


class M01PageBatchSkippedCountTests(unittest.TestCase):
    def test_skipped_pages_are_not_counted_as_indexed_in_page_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            media = base / 'media'
            media.mkdir()
            with zipfile.ZipFile(media / 'comic.cbz', 'w') as zf:
                zf.writestr('01.png', png(color=(10, 20, 30)))
                zf.writestr('02.png', png(color=(40, 50, 60)))
            cat = ProductionCatalog(base / 'catalog.sqlite')
            self.addCleanup(cat.close)
            root = cat.add_root(str(media))
            cat.index.scan(root)
            cat.sync_index()
            book_id = cat.search()['items'][0]['id']

            encoder = _CoverSkippingEncoder(skip_index=0)
            ai = AISearch(cat, encoder)
            self.addCleanup(ai.close)
            ai.pages.index.refresh(book_id)
            listing = ai.pages.index.list(book_id)
            req = {
                'item_id': book_id,
                'revision': listing['source_revision'],
                'page_ids': [p['page_id'] for p in listing['pages']],
            }
            start_batch(ai, [req], {'root_ids': [root]}, 128, ai.profile.key)
            ai.worker.join(15)
            st = ai.status()
            self.assertEqual(st['state'], 'complete', st)
            self.assertEqual(st['processed'], 2)
            self.assertEqual(st['skipped'], 1)
            self.assertEqual(st['indexed'], 1)
            self.assertEqual(st['books'][0]['indexed'], 1)
            self.assertEqual(st['books_completed'], 1)


class H10WorkerAndProcessLifecycleTests(unittest.TestCase):
    def test_ai_worker_and_tagger_worker_watch_both_parent_pid_and_os_getppid(self):
        import ai_worker
        import tagger_worker

        for mod, argv in (
            (ai_worker, ['ai_worker.py', '--model', 'dummy', '--parent-pid', '11111']),
            (tagger_worker, ['tagger_worker.py', '--profile-json', '{}', '--parent-pid', '11111']),
        ):
            watched = []

            class _FakeThread:
                def __init__(self, target=None, args=(), daemon=None):
                    if target is ai_worker.monitor_parent:
                        watched.append(args[0])

                def start(self):
                    pass

            with self.subTest(module=mod.__name__), \
                 patch.object(sys, 'argv', argv), \
                 patch('os.getppid', return_value=22222), \
                 patch.object(mod.threading, 'Thread', _FakeThread), \
                 patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(b''), encoding='utf-8')), \
                 patch.object(sys, 'stdout', io.StringIO()), \
                 patch.object(sys, 'stderr', io.StringIO()):
                try:
                    mod.main()
                except Exception:
                    pass
            self.assertEqual(set(watched), {11111, 22222})

    def test_encoder_stop_closes_pipes_even_on_wait_timeout(self):
        proc = EncoderProcess('fake-python', 'fake-model', DEFAULT_PROFILE)
        closed = []

        class _FakePipe:
            def __init__(self, name):
                self.name = name

            def close(self):
                closed.append(self.name)

        class _HangingProcess:
            def __init__(self):
                self.stdin = _FakePipe('stdin')
                self.stdout = _FakePipe('stdout')
                self.killed = False

            def poll(self):
                return None

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired(cmd='fake', timeout=timeout)

        fake = _HangingProcess()
        proc.process = fake
        proc._stop()
        self.assertTrue(fake.killed)
        self.assertIsNone(proc.process)
        self.assertEqual(closed, ['stdin', 'stdout'])

    def test_encoder_close_kills_active_process_before_acquiring_lock(self):
        proc = EncoderProcess('fake-python', 'fake-model', DEFAULT_PROFILE)
        entered_wait = threading.Event()
        closed = []

        class _FakePipe:
            def __init__(self, name):
                self.name = name

            def write(self, data):
                pass

            def flush(self):
                pass

            def close(self):
                closed.append(self.name)

        class _BlockingProcess:
            def __init__(self):
                self.stdin = _FakePipe('stdin')
                self.stdout = _FakePipe('stdout')
                self.killed = threading.Event()

            def poll(self):
                return 0 if self.killed.is_set() else None

            def kill(self):
                self.killed.set()
                proc.responses.put_nowait({'error': 'Worker stopped'})

            def wait(self, timeout=None):
                return 0

        fake = _BlockingProcess()
        proc.process = fake
        proc.device = 'cpu'
        errors = []

        def in_flight():
            with proc.lock:
                entered_wait.set()
                try:
                    proc._response(timeout=180)
                except Exception as ex:
                    errors.append(ex)

        worker = threading.Thread(target=in_flight)
        worker.start()
        self.assertTrue(entered_wait.wait(2))
        started = time.monotonic()
        proc.close()
        elapsed = time.monotonic() - started
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertLess(elapsed, 2.0)
        self.assertTrue(fake.killed.is_set())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], AIUnavailable)
        self.assertEqual(closed, ['stdin', 'stdout'])

    def test_ai_worker_document_batch_skips_image_auto_tune(self):
        import ai_worker

        class _FakeCuda:
            def is_available(self): return True
            def is_bf16_supported(self): return False
            def mem_get_info(self): return (8000 * 1024 * 1024, 12000 * 1024 * 1024)
            def max_memory_allocated(self): return 0
            def synchronize(self): pass
            def empty_cache(self): pass

        class _FakeTorch:
            float32 = 'float32'
            bfloat16 = 'bfloat16'
            cuda = _FakeCuda()

            class _Ctx:
                def __enter__(self): return None
                def __exit__(self, *a): return False

            def inference_mode(self): return self._Ctx()

        class _FakeModel:
            dimension = 4

            def __init__(self):
                self.text_calls = []
                self.image_calls = []

            def encode_texts(self, kind, texts, batch_size=16):
                self.text_calls.append((kind, list(texts), batch_size))
                return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

            def encode_images(self, images, batch_size=4):
                self.image_calls.append((len(images), batch_size))
                return [[1.0, 0.0, 0.0, 0.0] for _ in images]

        fake_model = _FakeModel()
        fake_torch = _FakeTorch()
        fake_adapters = types.SimpleNamespace(load_adapter=lambda *a, **kw: fake_model)
        auto_tune_calls = []

        def spy_auto_tune(*a, **kw):
            auto_tune_calls.append(True)
            return {
                'tuned_image_batch': 8,
                'tuned_text_batch': 128,
                'tuned_images_per_sec': 50.0,
                'vram_free_mib': 8000,
                'device': 'cuda',
                'source': 'gpu-benchmark',
            }

        import base64
        req1 = json.dumps({'operation': 'document_batch', 'texts': ['hello', 'world'], 'mode': 'turbo'})
        req2 = json.dumps({'operation': 'image_batch', 'images': [base64.b64encode(png()).decode('ascii')], 'mode': 'normal'})
        fake_in = io.StringIO(req1 + '\n' + req2 + '\n')
        fake_out = io.StringIO()

        with patch.object(sys, 'argv', ['ai_worker.py', '--model', 'dummy', '--parent-pid', str(os.getpid())]), \
             patch.dict(sys.modules, {'torch': fake_torch, 'ai_adapters': fake_adapters}), \
             patch.object(ai_worker, '_auto_tune_batch', side_effect=spy_auto_tune), \
             patch.object(ai_worker.threading, 'Thread', lambda *a, **kw: types.SimpleNamespace(start=lambda: None)), \
             patch.object(sys, 'stdin', fake_in), \
             patch.object(sys, 'stdout', fake_out):
            ai_worker.main()

        lines = [json.loads(line) for line in fake_out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0]['ready'])
        # First request (document_batch) ran with VRAM-derived batch_size=128 and NO auto_tune!
        self.assertNotIn('auto_tune', lines[1])
        self.assertEqual(fake_model.text_calls, [('document', ['hello', 'world'], 128)])
        # Second request (image_batch) triggered _auto_tune_batch once.
        self.assertEqual(len(auto_tune_calls), 1)
        self.assertIn('auto_tune', lines[2])


if __name__ == '__main__':
    unittest.main()
