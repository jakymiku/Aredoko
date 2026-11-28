import base64
from contextlib import nullcontext
from dataclasses import replace
import io
import json
from pathlib import Path
import queue
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch
import zipfile
import zlib

from PIL import Image, ImageOps

APP_DIR = Path(__file__).resolve().parent.parent / 'app'
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from ai_process import AIUnavailable, EncoderProcess, PreparedRGBImage, prepare_rgb_image
from ai_profiles import DEFAULT_PROFILE
from ai_scope import validate_scope
from ai_search import AISearch
from ai_worker import _auto_tune_batch, _decode_image_b64, _decode_image_item, _encode_with_oom_backoff
from production import ProductionCatalog
from result_sessions import IndexStamp, ResultSessions


def _make_image_bytes(fmt, size, mode='RGB', color=(40, 120, 210), exif_orientation=None):
    im = Image.new(mode, size, color)
    try:
        # Paint non-uniform pixels so orientation/resize differences are detectable.
        px = im.load()
        for y in range(min(32, size[1])):
            for x in range(min(32, size[0])):
                if mode == 'RGBA':
                    px[x, y] = ((x * 7) % 255, (y * 11) % 255, 190, 220)
                else:
                    px[x, y] = ((x * 7) % 255, (y * 11) % 255, 190)
        buf = io.BytesIO()
        save_kwargs = {}
        if exif_orientation is not None:
            exif = im.getexif()
            exif[0x0112] = exif_orientation
            save_kwargs['exif'] = exif.tobytes()
        im.save(buf, format=fmt, **save_kwargs)
        return buf.getvalue()
    finally:
        im.close()


class AISpeedupUnitTests(unittest.TestCase):
    def test_prepared_rgb_matches_worker_decode_bit_for_bit(self):
        cases = [
            _make_image_bytes('JPEG', (1200, 900)),
            _make_image_bytes('JPEG', (1000, 600), exif_orientation=6),
            _make_image_bytes('PNG', (1400, 700), mode='RGBA'),
            _make_image_bytes('PNG', (320, 240), mode='RGB'),
        ]
        for raw in cases:
            legacy = _decode_image_b64(base64.b64encode(raw).decode('ascii'), Image, ImageOps)
            prepared = prepare_rgb_image(raw)
            self.assertIsInstance(prepared, PreparedRGBImage)
            wire = {'w': prepared.width, 'h': prepared.height, 'zrgb': base64.b64encode(prepared.zrgb).decode('ascii')}
            fast = _decode_image_item(wire, Image, ImageOps)
            try:
                self.assertIsNotNone(legacy)
                self.assertIsNotNone(fast)
                self.assertEqual(fast.size, legacy.size)
                self.assertEqual(fast.mode, legacy.mode)
                self.assertEqual(fast.tobytes(), legacy.tobytes())
            finally:
                if legacy is not None:
                    legacy.close()
                if fast is not None:
                    fast.close()

        # Corrupt / oversized (>8 MiB) / >64 MP / zlib bomb rejection, while 20 MP succeeds
        self.assertIsNone(prepare_rgb_image(b'not-an-image'))
        self.assertIsNone(prepare_rgb_image(b'x' * (8 * 1024 * 1024 + 1)))
        hi_res_png = _make_image_bytes('PNG', (5000, 4000), color=(0, 0, 0))
        hi_prep = prepare_rgb_image(hi_res_png)
        self.assertIsInstance(hi_prep, PreparedRGBImage)
        hi_dec = _decode_image_b64(base64.b64encode(hi_res_png).decode('ascii'), Image, ImageOps)
        try:
            self.assertIsNotNone(hi_dec)
            self.assertEqual((hi_prep.width, hi_prep.height), hi_dec.size)
        finally:
            if hi_dec is not None:
                hi_dec.close()

        over_64mp = _make_image_bytes('PNG', (9000, 8000), color=(0, 0, 0))
        self.assertIsNone(prepare_rgb_image(over_64mp))
        self.assertIsNone(_decode_image_b64(base64.b64encode(over_64mp).decode('ascii'), Image, ImageOps))

        bomb_payload = zlib.compress(b'\x00' * 4096)
        self.assertIsNone(_decode_image_item({
            'w': 2, 'h': 2, 'zrgb': base64.b64encode(bomb_payload).decode('ascii'),
        }, Image, ImageOps))

    def test_auto_tune_scales_to_64_on_12gb_vram_and_stops_on_oom(self):
        class FakeTorch:
            def __init__(self, free_mib):
                self.free_mib = free_mib
                self.emptied = 0
                self.cuda = self

            def mem_get_info(self):
                return (self.free_mib * 1024 * 1024, 12288 * 1024 * 1024)

            def inference_mode(self):
                return nullcontext()

            def synchronize(self):
                pass

            def empty_cache(self):
                self.emptied += 1

        class FakeModel:
            def __init__(self, oom_at=None):
                self.seen_batches = []
                self.oom_at = oom_at

            def encode_images(self, images, batch_size=4):
                self.seen_batches.append((len(images), batch_size))
                if self.oom_at is not None and batch_size >= self.oom_at:
                    raise RuntimeError('CUDA out of memory')
                return [[1.0] for _ in images]

        # Faster throughput as batch increases -> chooses 64 when 9600 MiB free
        torch_high = FakeTorch(9600)
        model_high = FakeModel()
        times = iter([
            # warmup uses no timer; candidates: 4, 8, 16, 32, 48, 64 -> 2 perf_counter calls per candidate
            0.0, 1.60,   # bs=4: 16 imgs / 1.6s = 10 ips
            2.0, 2.80,   # bs=8: 16 imgs / 0.8s = 20 ips
            3.0, 3.40,   # bs=16: 16 imgs / 0.4s = 40 ips
            4.0, 4.45,   # bs=32: 32 imgs / 0.45s = 71.1 ips
            5.0, 5.55,   # bs=48: 48 imgs / 0.55s = 87.3 ips
            6.0, 6.62,   # bs=64: 64 imgs / 0.62s = 103.2 ips
        ])
        with patch('ai_worker.time.perf_counter', side_effect=lambda: next(times)):
            tuned = _auto_tune_batch(model_high, torch_high, 'cuda', DEFAULT_PROFILE, Image)
        self.assertEqual(tuned['tuned_image_batch'], 64)
        self.assertEqual(tuned['tuned_text_batch'], 128)
        self.assertEqual([b for _, b in model_high.seen_batches], [1, 4, 8, 16, 32, 48, 64])

        # Simulated OOM at batch_size=48 stops cleanly, calls empty_cache, keeps 32
        torch_oom = FakeTorch(9600)
        model_oom = FakeModel(oom_at=48)
        times2 = iter([
            0.0, 1.60,
            2.0, 2.80,
            3.0, 3.40,
            4.0, 4.45,
            5.0,
        ])
        with patch('ai_worker.time.perf_counter', side_effect=lambda: next(times2)):
            tuned_oom = _auto_tune_batch(model_oom, torch_oom, 'cuda', DEFAULT_PROFILE, Image)
        self.assertEqual(tuned_oom['tuned_image_batch'], 32)
        self.assertGreaterEqual(torch_oom.emptied, 1)

        # Lower VRAM tiers probe smaller ranges
        for free_mib, expected_text in ((6000, 128), (3500, 64), (2000, 64), (1000, 32)):
            t_low = FakeTorch(free_mib)
            m_low = FakeModel()
            res = _auto_tune_batch(m_low, t_low, 'cuda', DEFAULT_PROFILE, Image)
            self.assertEqual(res['tuned_text_batch'], expected_text)

    def test_encode_with_oom_backoff_halves_batch_size(self):
        attempts = []
        class TorchStub:
            def __init__(self):
                self.emptied = 0
                self.cuda = self
            def empty_cache(self):
                self.emptied += 1

        torch_stub = TorchStub()
        def encode_fn(items, batch_size):
            attempts.append(batch_size)
            if batch_size > 16:
                raise RuntimeError('CUDA out of memory')
            return [[1.0] for _ in items]

        out = _encode_with_oom_backoff(encode_fn, ['a', 'b'], 64, 'cuda', torch_stub)
        self.assertEqual(attempts, [64, 32, 16])
        self.assertEqual(torch_stub.emptied, 2)
        self.assertEqual(len(out), 2)

    def test_encoder_process_wire_supports_64_prepared_and_mixed_batches(self):
        proc = EncoderProcess('fake-python', 'fake-model', DEFAULT_PROFILE)
        sent = []

        class FakeStdin:
            def write(self, s):
                sent.append(json.loads(s))
            def flush(self):
                pass
            def close(self):
                pass

        class FakeProcess:
            def __init__(self):
                self.stdin = FakeStdin()
                self.stdout = types.SimpleNamespace(close=lambda: None)
                self.dead = False
            def poll(self):
                return 0 if self.dead else None
            def kill(self):
                self.dead = True
            def wait(self, timeout=None):
                pass

        prep_ok = prepare_rgb_image(_make_image_bytes('PNG', (64, 64)))
        prep_bad = PreparedRGBImage(800, 800, b'x')
        values = [prep_ok] * 62 + [b'raw-img-bytes', prep_bad, 'not-bytes']

        responses = iter([
            {'profile': DEFAULT_PROFILE.key, 'dimension': 768, 'device': 'cuda'},
            {'vectors': [[1.0] + [0.0] * 767 for _ in range(63)], 'elapsed_ms': 10, 'peak_memory_mib': 2000},
            {'vectors': [[1.0] + [0.0] * 767 for _ in range(100)], 'elapsed_ms': 5, 'peak_memory_mib': 2000},
        ])
        with patch.object(EncoderProcess, 'available', property(lambda self: True)), \
             patch('ai_process.subprocess.Popen', return_value=FakeProcess()), \
             patch('ai_process.threading.Thread'), \
             patch.object(proc, '_response', side_effect=lambda *a, **kw: next(responses)):
            out = proc.encode_batch('image', values, mode='turbo')
            self.assertEqual(len(out), 65)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]['operation'], 'image_batch')
            self.assertEqual(len(sent[0]['images']), 63)
            self.assertIsInstance(sent[0]['images'][0], dict)
            self.assertIsInstance(sent[0]['images'][-1], str)
            self.assertIsNone(out[-2])
            self.assertIsNone(out[-1])

            docs = proc.encode_batch('document', [f'doc-{i}' for i in range(100)], mode='turbo')
            self.assertEqual(len(docs), 100)
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[1]['operation'], 'document_batch')
            self.assertEqual(len(sent[1]['texts']), 100)
            proc.close()

    def test_double_buffered_ai_search_and_64_page_all_pages_turbo(self):
        class FastPreparedEncoder:
            available = True
            device = 'cuda'
            supports_prepared_rgb = True

            def __init__(self):
                self.profile = replace(DEFAULT_PROFILE, dimension=8)
                self.image_batches = []
                self.doc_batches = []
                self.hook = None

            def encode(self, operation, value):
                return [float(i == 0) for i in range(self.profile.dimension)]

            def encode_batch(self, operation, values, *, mode='normal'):
                if self.hook is not None:
                    self.hook(operation, values, mode)
                if operation == 'document':
                    self.doc_batches.append((len(values), mode))
                    return [[float(i == 0) for i in range(self.profile.dimension)] for _ in values]
                for v in values:
                    if not isinstance(v, PreparedRGBImage):
                        raise AssertionError(f'Expected PreparedRGBImage, got {type(v)}')
                self.image_batches.append((len(values), mode))
                return [[float(i == 1) for i in range(self.profile.dimension)] for _ in values]

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / 'media'
            media.mkdir()
            png_bytes = _make_image_bytes('PNG', (64, 64))
            for idx in range(85):
                (media / f'img_{idx:03d}.png').write_bytes(png_bytes)
            with zipfile.ZipFile(media / 'book80.cbz', 'w') as zf:
                for p in range(80):
                    zf.writestr(f'{p:03d}.png', png_bytes)

            cat = ProductionCatalog(root / 'catalog.sqlite')
            self.addCleanup(cat.close)
            root_id = cat.add_root(str(media))
            cat.start_scan(root_id)
            cat._worker.join(20)

            enc = FastPreparedEncoder()
            ai = AISearch(cat, enc)
            self.addCleanup(ai.close)
            ai.configure(index_mode='turbo')
            scope = {'root_ids': [root_id], 'book_pages': 'all_pages'}
            ai.start(scope=scope)
            ai.worker.join(30)
            st = ai.status()
            self.assertEqual(st['state'], 'complete', st)
            self.assertEqual(st['indexed'], 86)
            self.assertEqual(st['skipped'], 0)
            # First sub-batch in turbo mode processes 64 items (including book80.cbz cover),
            # book80.cbz indexes its 80 internal pages as (64, 16), then sub-batch 2 processes remaining 22 covers.
            self.assertEqual(enc.image_batches, [(64, 'turbo'), (64, 'turbo'), (16, 'turbo'), (22, 'turbo')])
            with ai.store.connect() as db:
                book_row = next(r for r in ai._rows(limit=200) if r['kind'] in ('book', 'archive'))
                cnt = db.execute('SELECT count(*) FROM ai_page_vectors WHERE item_id=?', (book_row['id'],)).fetchone()[0]
                self.assertEqual(cnt, 80)

            # Second run reuses all 86 without inferring any covers/pages
            before_batches = len(enc.image_batches)
            ai.start(scope=scope)
            ai.worker.join(20)
            st2 = ai.status()
            self.assertEqual(st2['state'], 'complete', st2)
            self.assertEqual(st2['reused'], 86)
            self.assertEqual(len(enc.image_batches), before_batches)

            # Cancellation mid-pipeline after first sub-batch saves partial progress cleanly
            ai2 = AISearch(cat, FastPreparedEncoder(), store_path=root / 'vec2.sqlite')
            self.addCleanup(ai2.close)
            ai2.configure(index_mode='turbo')
            def _cancel_on_second_img_batch(operation, values, mode):
                if operation == 'image' and len(values) < 64:
                    ai2.cancel.set()
            ai2.encoder.hook = _cancel_on_second_img_batch
            ai2.start(scope={'root_ids': [root_id], 'book_pages': 'cover_only'})
            ai2.worker.join(20)
            st3 = ai2.status()
            self.assertEqual(st3['state'], 'cancelled', st3)
            self.assertGreaterEqual(st3['indexed'], 64)
            self.assertLess(st3['indexed'], 86)

    def test_page_snapshot_refresh_does_not_invalidate_literal_result_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / 'media'
            media.mkdir()
            png_bytes = _make_image_bytes('PNG', (64, 64))
            (media / 'cover.png').write_bytes(png_bytes)
            with zipfile.ZipFile(media / 'comic.cbz', 'w') as zf:
                for p in range(4):
                    zf.writestr(f'{p:02d}.png', png_bytes)

            cat = ProductionCatalog(root / 'catalog.sqlite')
            self.addCleanup(cat.close)
            rid = cat.add_root(str(media))
            cat.start_scan(rid)
            cat._worker.join(20)

            enc = types.SimpleNamespace(
                available=True,
                device='cuda',
                supports_prepared_rgb=False,
                profile=replace(DEFAULT_PROFILE, dimension=8),
                encode=lambda op, v: [float(i == 0) for i in range(8)],
                encode_batch=lambda op, vs, *, mode='normal': [[float(i == 0) for i in range(8)] for _ in vs],
                close=lambda: None,
            )
            ai = AISearch(cat, enc)
            self.addCleanup(ai.close)
            image_stamp = IndexStamp(ai)
            def stamp_for(conds):
                m = conds.get('mode')
                if m == 'page-text':
                    return cat.page_generation()
                if m in ('semantic', 'similar', 'pending-proposals-semantic'):
                    return image_stamp()
                return None

            sessions = ResultSessions(
                cat,
                lambda conds, consume, cancelled: cat.search(limit=120, query=conds['query'], kind=conds['kind'], view=conds['view'], result_sink=consume, cancelled=cancelled),
                index_stamp=image_stamp,
                index_stamp_for=stamp_for,
            )
            self.addCleanup(sessions.close)

            gen_before = cat.result_generation()
            page_gen_before = cat.page_generation()
            sid = 'a' * 32
            sessions.create(sid, {'mode': 'literal', 'query': '', 'kind': '', 'view': 'all'})
            ai.start(scope={'root_ids': [rid], 'book_pages': 'all_pages'})
            ai.worker.join(20)
            self.assertEqual(ai.status()['state'], 'complete')
            self.assertEqual(cat.result_generation(), gen_before)
            self.assertGreater(cat.page_generation(), page_gen_before)
            r = sessions.read(sid, 0, 60)
            self.assertEqual(r['total'], 2)

    def test_multi_kind_filter_in_catalog_ai_search_and_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / 'media'
            media.mkdir()
            png_bytes = _make_image_bytes('PNG', (64, 64))
            (media / 'pic.png').write_bytes(png_bytes)
            with zipfile.ZipFile(media / 'arch.cbz', 'w') as zf:
                zf.writestr('01.png', png_bytes)
            (media / 'book.pdf').write_bytes(b'%PDF-1.4\n%%EOF\n')
            (media / 'clip.mp4').write_bytes(b'ftypmp42' + b'\0' * 64)

            cat = ProductionCatalog(root / 'catalog.sqlite')
            self.addCleanup(cat.close)
            rid = cat.add_root(str(media))
            cat.start_scan(rid)
            cat._worker.join(20)

            res = cat.search(kind='image,compressed')
            titles = {item['title'] for item in res['items']}
            self.assertEqual(titles, {'pic.png', 'arch.cbz'})

            res_bv = cat.search(kind='book,video')
            self.assertEqual({item['title'] for item in res_bv['items']}, {'book.pdf', 'arch.cbz', 'clip.mp4'})

            scoped = validate_scope({'root_ids': [rid], 'kind': 'compressed,image'})
            self.assertEqual(scoped['kind'], 'image,compressed')
            all_six = validate_scope({'root_ids': [rid], 'kind': 'book,image,video,audio,compressed,material'})
            self.assertEqual(all_six['kind'], '')

            for bad in ('image,image', 'image,unknown', ',image', 'image,'):
                with self.assertRaises(ValueError):
                    cat.search(kind=bad)
                with self.assertRaises(ValueError):
                    validate_scope({'kind': bad})

            enc = types.SimpleNamespace(
                available=True,
                device='cuda',
                supports_prepared_rgb=False,
                profile=replace(DEFAULT_PROFILE, dimension=8),
                encode=lambda op, v: [float(i == 0) for i in range(8)],
                encode_batch=lambda op, vs, *, mode='normal': [[float(i == 0) for i in range(8)] for _ in vs],
                close=lambda: None,
            )
            ai = AISearch(cat, enc)
            self.addCleanup(ai.close)
            ai.start(scope={'root_ids': [rid], 'book_pages': 'cover_only'})
            ai.worker.join(20)
            sem = ai.search('test', kind='image,compressed', scope={'root_ids': [rid], 'book_pages': 'cover_only'})
            self.assertEqual({item['title'] for item in sem['items']}, {'pic.png', 'arch.cbz'})


if __name__ == '__main__':
    unittest.main()
