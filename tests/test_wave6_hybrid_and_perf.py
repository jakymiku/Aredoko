"""Generated works and deterministic vectors. No model downloads or user library."""
import contextlib
from dataclasses import replace
import http.client
from http.server import ThreadingHTTPServer
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'app'), str(ROOT / 'tools')]
from ai_profiles import DEFAULT_PROFILE
from ai_process import AIUnavailable
from ai_ranking import fuse_modalities
from ai_score_spool import ScoreSpool
from ai_search import AIBusy, AISearch, revision
from create_preview_fixture import png
from production import ProductionCatalog
from production_server import DisabledAI, production_handler
from tag_candidate_search import search_candidates
from tag_suggestions import SuggestionConflict
import tagger_worker
import test_page_text
import test_tag_suggestions
import test_wd_tagger


# One relevant work per query. Six related-looking shrine photos distract the
# semantic encoder. It recognizes kind/shelf and scenery but misses proper names.
CASES = {
    '東方 巫女': '博麗霊夢.jpg',
    '博麗': '博麗霊夢.jpg',
    'れいむ': '博麗霊夢.jpg',
    '紫陽': '花便り.jpg',
    '未整理の猫': '未整理の猫.jpg',
    '夕暮れ 音楽': '環境音.wav',
    '雨の日に読む本': '短編集.cbz',
    '海辺の風景': '浜辺.jpg',
}


class FixtureEncoder:
    available = True
    profile = replace(DEFAULT_PROFILE, dimension=5)

    def __init__(self):
        self.documents = []

    def encode(self, operation, value):
        if operation == 'query':
            axis = {'夕暮れ 音楽': 1, '雨の日に読む本': 2, '海辺の風景': 3}.get(value, 0)
            return [float(i == axis) for i in range(5)]
        if operation == 'image':
            return [0, 0, 0, 0, 1]
        self.documents.append(value)
        return [0.5 if '神社' in value else 0.2 if '博麗' in value else 0.1,
                int('音楽' in value and '夕暮れ' in value), int('本' in value and '雨天' in value),
                int('浜辺' in value), 1.]

    def close(self):
        pass


class Library(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.catalog = ProductionCatalog(self.base / 'catalog.sqlite')
        self.addCleanup(self.catalog.close)
        self.encoder = FixtureEncoder()
        self.ai = AISearch(self.catalog, self.encoder)
        self.addCleanup(self.ai.close)

    def register(self, folder, titles):
        directory = self.base / folder
        directory.mkdir()
        data = png()
        for title in titles:
            (directory / title).write_bytes(data)
        root = self.catalog.add_root(str(directory))
        self.catalog.index.scan(root)
        self.catalog.sync_index()
        return root, {r['title']: r['id'] for r in self.ai._rows() if r['root_id'] == root}

    def build(self, **kwargs):
        self.ai.start(**kwargs)
        self.ai.worker.join(10)
        self.assertEqual(self.ai.status()['state'], 'complete')


class HybridTests(Library):
    def setUp(self):
        super().setUp()
        titles = list(dict.fromkeys(CASES.values())) + ['東方巫女.jpg', '古都.jpg']
        titles.extend(f'神社{i}.jpg' for i in range(6))
        self.root, self.ids = self.register('works', titles)
        self.assertEqual(len(self.ids), 14)
        self.catalog.terms.upsert({'term': '博麗霊夢', 'aliases': ['レイム'], 'related': ['東方']})
        for name, changes in [('博麗霊夢.jpg', {'tags': ['紅白の巫女']}),
                              ('花便り.jpg', {'tags': ['紫陽花']}),
                              ('環境音.wav', {'shelf': '夕暮れ'}),
                              ('短編集.cbz', {'shelf': '雨天'})]:
            self.catalog.update([self.ids[name]], changes)
        self.catalog.set_excludes(self.root, ['東方巫女.jpg'])
        self.scope = self.ai._scope({'book_pages': 'cover_only'})
        with patch.object(self.ai.previews, 'read_cover', return_value=(png(), 'image/png')):
            self.ai._build([i for name, i in self.ids.items() if name != '未整理の猫.jpg'], self.scope)
        self.assertEqual(self.ai.status()['state'], 'complete')

    def test_japanese_recall_and_mrr(self):
        rows = self.ai._rows()
        self.assertEqual(len(rows), 13)
        for policy in ('max', 'mean-rrf'):
            ranks = [[], []]
            for query, title in CASES.items():
                query_vec = self.encoder.encode('query', query)
                baseline = [i for i, _ in self.ai.store.rank(rows, query_vec, ranking=policy)]
                result = self.ai.search(query, ranking=policy, scope=self.scope)
                hybrid = [item['id'] for item in result['items']]
                self.assertNotIn(self.ids['東方巫女.jpg'], hybrid)
                self.assertEqual((result['indexed_total'], result['search_candidate_total']), (12, 13))
                for bucket, order in zip(ranks, (baseline, hybrid)):
                    target = self.ids[title]
                    bucket.append(order.index(target)+1 if target in order else None)

            def metrics(order):
                return (sum(bool(r and r <= 5) for r in order) / len(order),
                        sum(1/r for r in order if r) / len(order))
            before, after = map(metrics, ranks)
            print(f'Japanese synthetic benchmark ({policy}), Recall@5 / MRR: {before} -> {after}')
            self.assertGreater(after[0], before[0])
            self.assertGreater(after[1], before[1])
            self.assertLessEqual(ranks[1][0], 5)
            self.assertEqual(ranks[1][-3:], [1, 1, 1])

    def test_related_direct_and_unindexed_evidence(self):
        result = self.ai.search('東方　巫女', ranking='max', literal_only=True)
        self.assertEqual(result['expansions'], self.catalog.search('東方 巫女')['expansions'])
        item, = result['items']
        self.assertEqual((item['title'], item['literal_hits'], item['semantic_score']), ('博麗霊夢.jpg', 2, .925))
        self.assertEqual(item['matched_modalities'], ['name_tag', 'related_term', 'text_meaning', 'visual'])
        self.assertNotIn('hybrid_literal_total', result)
        direct = self.ai.search('博麗霊夢', source='text', literal_only=True)['items'][0]
        self.assertEqual(direct['matched_modalities'], ['name_tag', 'text_meaning'])
        self.assertNotIn('expansions', self.ai.search('東方', source='cover'))
        self.catalog.terms.upsert({'term': '未整理の猫', 'related': ['にゃんこ']})
        for query, evidence in [('未整理の猫', 'name_tag'), ('にゃんこ', 'related_term')]:
            result = self.ai.search(query, ranking='max', limit=1, result_sink=lambda read: read(0))
            self.assertEqual((result['total'], result['hybrid_literal_total']), (13, 1))
            self.assertEqual(result['items'][0]['matched_modalities'], [evidence])
            self.assertEqual(self.ai.search(query, source='text', literal_only=True)['total'], 0)
            self.catalog.update([self.ids['未整理の猫.jpg']], {'favorite': True})
            empty = self.ai.search(query, view='favorites')
            self.assertEqual((empty['total'], empty['indexed_total'], empty['search_status']), (0, 0, 'unindexed'))
            self.assertNotIn('hybrid_literal_total', empty)

    def test_literal_before_first_indexed_batch_and_no_vector_scope(self):
        unindexed = self.catalog.get(self.ids['未整理の猫.jpg'])
        indexed = self.catalog.get(self.ids['浜辺.jpg'])
        with patch.object(self.ai, '_search_batches', return_value=iter([[unindexed], [indexed]])):
            result = self.ai.search('未整理', ranking='max')
        self.assertEqual((result['total'], result['indexed_total'], result['hybrid_literal_total']), (2, 1, 1))
        self.assertEqual(result['items'][0]['id'], unindexed['id'])
        with patch.object(self.ai, '_search_batches', return_value=iter([[unindexed]])), patch.object(ScoreSpool, 'add') as add:
            self.assertEqual(self.ai.search('未整理')['search_status'], 'unindexed')
            add.assert_not_called()

    def test_page_video_and_audio_evidence_including_zero_timestamp(self):
        page_id = self.ids['短編集.cbz']
        audio_id = self.ids['環境音.wav']
        _, movies = self.register('movies', ['夜.mp4'])
        video_id = movies['夜.mp4']
        self.ai.store.put(video_id, revision(self.catalog.get(video_id)),
                          {'text': [0, 0, 0, 0, 1]}, [(0, [1, 0, 0, 0, 0])])
        pages = {page_id: (1., {'page': 0, 'source_revision': 'fixture'})}
        speech = {audio_id: (1., {'start_ms': 0, 'snippet': '夕暮れ'})}
        with (patch.object(self.ai.pages, 'rank', return_value=pages),
              patch.object(self.ai.pages.index.previews, 'tag_source', return_value={'revision': 'fixture'}),
              patch.object(self.ai.audio_speech, 'rank', return_value=speech)):
            rows = {r['id']: r for r in self.ai.search('夜')['items']}
        self.assertEqual(rows[page_id]['matched_modalities'], ['text_meaning', 'page'])
        self.assertEqual(rows[video_id]['matched_modalities'], ['name_tag', 'text_meaning', 'video'])
        self.assertEqual(rows[video_id]['video_match_ms'], 0)
        self.assertEqual(rows[audio_id]['matched_modalities'], ['audio'])
        self.assertEqual(rows[audio_id]['audio_match_ms'], 0)

    def test_multi_shelf_batch_and_scalar_documents_keep_revision(self):
        iid = self.ids['環境音.wav']
        self.assertTrue(any('夕暮れ' in d and '音楽' in d for d in self.encoder.documents))
        self.assertTrue(any('雨天' in d and '本' in d for d in self.encoder.documents))
        before = revision(self.catalog.get(iid))
        extra = self.catalog.shelf_store.create('録音集')
        self.catalog.update([iid], {'shelf_ids': self.catalog.get(iid)['shelf_ids'] + [extra]})
        self.assertEqual(revision(self.catalog.get(iid)), before)
        self.assertTrue(self.ai.store.fresh_row(self.catalog.get(iid)))
        self.catalog.update([iid], {'tags': ['野外']})
        with patch.object(self.encoder, 'encode_batch', create=True,
                          side_effect=lambda op, values, mode: [self.encoder.encode(op, v) for v in values]):
            self.build(scope={'kind': 'audio'})
        self.assertTrue(all(w in self.encoder.documents[-1] for w in ('録音集', '夕暮れ', '音楽', '野外')))

    def test_literal_ties_and_disk_fusion_agree(self):
        scores = {1: {'text': .2, 'literal': 1.}, 2: {'text': .1, 'literal': 1.},
                  3: {'text': .7}, 4: {'literal': 1.}}
        with ScoreSpool() as spool:
            for i, modes in scores.items():
                spool.add(i, modes)
            spool.finalize('mean-rrf')
            self.assertEqual(list(spool.ranked()), fuse_modalities(scores, 'mean-rrf'))
            self.assertGreater(dict(spool.ranked())[4], 0)


class SkipTests(Library):
    def setUp(self):
        super().setUp()
        self.root, ids = self.register('one', ['a.png', 'b.png', 'c.png', 'book.cbz'])
        _, other = self.register('two', ['d.png'])
        self.ids = {**ids, **other}
        self.catalog.update([self.ids[name] for name in ('a.png', 'b.png', 'd.png', 'book.cbz')], {'shelf': '対象'})
        self.scope = {'root_ids': [self.root], 'shelf': '対象', 'book_pages': 'all_pages'}
        self.ai.store.record_skips([
            (i, 'book_pages' if name == 'book.cbz' else 'item', revision(self.catalog.get(i)),
             'other' if name == 'b.png' else 'decode_failed', 'fixture', 'before')
            for name, i in self.ids.items()])

    def remaining(self):
        return {r['title'] for r in self.ai.skipped_report()['items']}

    def test_busy_cancel_success_and_reason(self):
        with self.ai.inference:
            self.ai.start(scope=self.scope, retry_skipped_reason='')
            with self.assertRaises(AIBusy):
                self.ai.start(scope=self.scope, retry_skipped_reason='decode_failed')
            self.ai.cancel_build()
        self.ai.worker.join(10)
        self.assertEqual(self.ai.status()['state'], 'cancelled')
        self.assertEqual(self.remaining(), set(self.ids))
        with patch.object(self.ai.pages, 'index_all_pages', return_value=True) as pages:
            self.build(scope=self.scope)
            self.assertEqual(self.remaining(), set(self.ids))
            self.build(scope=self.scope, retry_skipped_reason='decode_failed')
            pages.assert_called_once_with(self.ids['book.cbz'], self.ai._scope(self.scope))
        self.assertEqual(self.remaining(), {'b.png', 'c.png', 'd.png'})
        with patch.object(self.encoder, 'encode_batch', create=True,
                          side_effect=lambda op, values, mode: [self.encoder.encode(op, v) for v in values]):
            self.build(scope={**self.scope, 'kind': 'image'}, retry_skipped_reason='')
        self.assertEqual(self.remaining(), {'c.png', 'd.png'})

    def test_failed_retry_preserves_skip_with_partial_text_vector(self):
        scope = {**self.scope, 'kind': 'image'}
        with patch.object(self.ai.previews, 'read_cover', side_effect=OSError('fixture')):
            self.build(scope=scope, retry_skipped_reason='decode_failed')
        self.assertEqual(self.remaining(), set(self.ids))
        item = self.catalog.get(self.ids['a.png'])
        self.assertIsNotNone(self.ai.store.text(item))
        self.assertFalse(self.ai.store.fresh_row(item))
        self.build(scope=scope, retry_skipped_reason='')
        self.assertEqual(self.remaining(), {'book.cbz', 'c.png', 'd.png'})

    def test_http_clear_retry_and_invalid_scope(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), production_handler(self.catalog, 'fixture', self.ai))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def post(action, body, expected):
            with contextlib.closing(http.client.HTTPConnection(*server.server_address, timeout=10)) as conn:
                conn.request('POST', '/api/library/ai/' + action, json.dumps(body),
                             {'Content-Type': 'application/json', 'X-Aredoko-Token': 'fixture',
                              'Origin': f'http://127.0.0.1:{server.server_port}'})
                response = conn.getresponse()
                data = json.load(response)
                self.assertEqual(response.status, expected, data)
                return data
        for body in ({'scope': None}, {'scope': {'root_ids': [999]}}, {'scope_kind': 'unknown'}):
            post('skipped/clear', body, 400)
        post('index', {'retry_skipped_reason': True}, 400)
        with self.ai.inference:
            self.ai.start(scope={'root_ids': []})
            post('index', {'scope': self.scope, 'retry_skipped_reason': ''}, 409)
            self.assertEqual(self.remaining(), set(self.ids))
        self.ai.worker.join(10)
        cleared = post('skipped/clear', {'scope': self.scope, 'scope_kind': 'item', 'reason_code': 'decode_failed'}, 200)
        self.assertEqual(cleared, {'cleared': 1})
        self.assertEqual(self.remaining(), {'b.png', 'c.png', 'book.cbz', 'd.png'})
        post('index', {'scope': self.scope, 'retry_skipped_reason': 'other'}, 200)
        self.ai.worker.join(10)
        self.assertEqual(self.remaining(), {'c.png', 'book.cbz', 'd.png'})



@contextlib.contextmanager
def traced(catalog):
    statements = []
    connect = catalog.connect

    @contextlib.contextmanager
    def trace(**kwargs):
        with connect(**kwargs) as db:
            db.set_trace_callback(statements.append)
            yield db

    with patch.object(catalog, 'connect', trace):
        yield statements


class PageTests(test_page_text.TextFixture, unittest.TestCase):
    def test_batched_evidence_exclusions_and_stream(self):
        self.generate()
        for name in ('asset.png', 'comic.cbz'):
            item = self.ids[name]
            self.pages.refresh(item)
            listing = self.pages.list(item)
            self.generate(item_id=item, revision=listing['source_revision'],
                          page_ids=[p['page_id'] for p in listing['pages']])
        with self.catalog.connect() as db:
            db.execute("UPDATE library_roots SET excludes_json='[]'")
        with traced(self.catalog) as sql:
            result = self.texts.search('図書室', result_sink=lambda read: read(0))
        self.assertEqual(result['total'], 3)
        self.assertEqual(result, self.texts.search('図書室'))
        self.assertEqual(sum('AS excerpt' in q for q in sql), 1)
        self.assertFalse(any('aredoko_page_visible' in q for q in sql))
        for row in result['items']:
            match = row['page_text_match']
            self.assertEqual(match['source_state'], 'current')
            self.assertEqual([p['page'] for p in match['pages']], list(range(match['matching_pages'])))
        sessions = production_handler(self.catalog, 'fixture', DisabledAI()).results
        self.addCleanup(sessions.close)
        session_id = 'a' * 32
        sessions.create(session_id, {'mode': 'page-text', 'query': '図書室'})
        self.assertEqual(sessions.read(session_id)['items'], result['items'])
        self.catalog.set_excludes(self.root, ['comic.cbz'])
        self.assertEqual(self.texts.search('図書室')['total'], 2)
        with self.assertRaises(ValueError):
            self.texts.search('図書室', result_sink=lambda read: read(1))


class CandidateTests(test_tag_suggestions.TagFixture, unittest.TestCase):
    def test_pending_labels_batched_and_paged(self):
        for n in range(59):
            (self.media / f'{n:02}.png').write_bytes(self.path.read_bytes())
        self.scan()
        with self.catalog.connect() as db:
            db.execute("UPDATE library_roots SET excludes_json='[]'")
        for row in self.catalog.search(limit=120)['items']:
            self.generate(row['id'])
        with traced(self.catalog) as sql:
            stream = search_candidates(self.service, '生成', result_sink=lambda read: [read(0), read(1)])
        self.assertEqual([len(page['items']) for page in stream], [60, 1])
        self.assertEqual(sum('SELECT count(*)' in q for q in sql), 1)
        self.assertEqual(sum('SELECT batch_id,tag FROM tag_proposals' in q for q in sql), 2)
        self.assertFalse(any('aredoko_location_visible' in q for q in sql))
        self.assertEqual(stream, [search_candidates(self.service, '生成', page=n) for n in range(2)])
        for page in stream:
            for row in page['items']:
                self.assertEqual(row['proposal_match']['tags'], ['生成候補'])
                self.assertEqual(row['proposal_match']['source_state'], 'current')
        sessions = production_handler(self.catalog, 'fixture', DisabledAI(), tagger=self.adapter).results
        self.addCleanup(sessions.close)
        session_id = 'b' * 32
        sessions.create(session_id, {'mode': 'pending-proposals', 'query': '生成'})
        self.assertEqual(sessions.read(session_id, 60, 1)['items'], stream[1]['items'])
        (self.media / stream[1]['items'][0]['relative_path']).write_bytes(b'changed fixture')
        with traced(self.catalog) as sql:
            changed = search_candidates(self.service, '生成', page=1)
        self.assertEqual(changed['items'][0]['proposal_match']['source_state'], 'stale')
        self.assertEqual(sum('SELECT m.item_id,l.*' in q for q in sql), 1)
        self.catalog.set_excludes(self.root, ['*.png'])
        self.assertEqual(search_candidates(self.service, '生成')['total'], 1)


class ResidentTests(unittest.TestCase):
    # Same five-label fake profile as the existing worker protocol suite.
    setUp = test_wd_tagger.WDTests.setUp

    @contextlib.contextmanager
    def worker(self, second='ok'):
        response = json.dumps({'key': self.profile.key, 'scores': [.1, .8, .9, .1, .1]})
        program = f"""
import json,sys,time
for n,line in enumerate(sys.stdin.buffer):
    assert set(json.loads(line)) == {{'image'}}
    if n and {second!r} == 'hang':
        time.sleep(30)
    print('bad' if n and {second!r} == 'error' else {response!r}, flush=True)
"""
        processes = []
        popen = subprocess.Popen

        def spawn(command, **kwargs):
            self.assertIn('--parent-pid', command)
            process = popen([sys.executable, '-u', '-c', program], **kwargs)
            processes.append(process)
            return process

        with patch('wd_tagger.subprocess.Popen', side_effect=spawn):
            yield processes

    def test_reuses_process_and_closes_pipes(self):
        with self.worker() as processes:
            first = self.adapter.suggest(self.source, lambda: False)
            self.assertTrue(first)
            self.assertEqual(self.adapter.suggest(self.source, lambda: False), first)
            process, = processes
            self.assertIsNone(process.poll())
            self.adapter.close()
            self.assertIsNotNone(process.poll())
            self.assertTrue(process.stdin.closed and process.stdout.closed)

    def test_second_request_cancel_or_error_kills_and_allows_restart(self):
        for mode, failure in [('hang', SuggestionConflict), ('error', AIUnavailable)]:
            with self.subTest(mode=mode), self.worker(mode) as processes:
                self.adapter.suggest(self.source, lambda: False)
                ticks = iter([False, False, True])
                with self.assertRaises(failure):
                    self.adapter.suggest(self.source, lambda: mode == 'hang' and next(ticks, True))
                process, = processes
                self.assertIsNotNone(process.poll())
                self.assertTrue(self.adapter.suggest(self.source, lambda: False))
                self.assertEqual(len(processes), 2)
                self.adapter.release()

    def test_idle_timer_releases_and_next_call_restarts(self):
        with self.worker() as processes, patch('wd_tagger.IDLE_SECONDS', .1):
            self.adapter.suggest(self.source, lambda: False)
            timer = self.adapter._idle
            timer.join(timeout=5)
            self.assertFalse(timer.is_alive())
            self.assertIsNotNone(processes[0].poll())
            self.adapter.suggest(self.source, lambda: False)
            self.assertEqual(len(processes), 2)

    def test_worker_loads_verified_session_once_for_two_lines(self):
        source = SimpleNamespace(buffer=io.BytesIO(b'{"image":"YQ=="}\n{"image":"Yg=="}\n'))
        output = io.StringIO()
        session = SimpleNamespace()
        ort = SimpleNamespace(__version__=tagger_worker.RUNTIME_VERSION, SessionOptions=SimpleNamespace,
                              ExecutionMode=SimpleNamespace(ORT_SEQUENTIAL=1), InferenceSession=lambda *a, **k: session)
        argv = ['tagger', '--profile-json', self.profile.document, '--parent-pid', '1',
                '--models-root', str(self.repo / 'models')]
        with (patch.object(sys, 'argv', argv), patch.object(sys, 'stdin', source), patch.object(sys, 'stdout', output),
              patch.dict(sys.modules, {'onnxruntime': ort}), patch('tagger_worker.threading.Thread'),
              patch.object(ort, 'InferenceSession', wraps=ort.InferenceSession) as load,
              patch.object(tagger_worker.WDProfile, 'verify', wraps=self.profile.verify) as verify,
              patch.object(tagger_worker, 'infer', return_value=[.5]*5) as infer):
            tagger_worker.main()
        self.assertEqual([c.args[1] for c in infer.call_args_list], [b'a', b'b'])
        self.assertEqual(verify.call_count, 1)
        self.assertTrue(verify.call_args.kwargs['hashes'])
        self.assertEqual(load.call_count, 1)
        self.assertEqual([json.loads(line)['key'] for line in output.getvalue().splitlines()], [self.profile.key]*2)


if __name__ == '__main__':
    unittest.main()
