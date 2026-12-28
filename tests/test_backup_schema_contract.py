"""Contract tests keeping backup schema, viewer settings, and root purge cleanup in sync."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))

from ai_profiles import DEFAULT_PROFILE
from ai_search import VectorStore
import ai_store_cleanup
from audio_direct_index import TABLES as AUDIO_DIRECT_TABLES
from production import ProductionCatalog
import storage_backup as recovery
from video_direct_index import TABLES as VIDEO_DIRECT_TABLES


def _table_columns(db):
    return {
        row[0]: [list(col[1:]) for col in db.execute(f'PRAGMA table_info({row[0]})')]
        for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    }


class BackupSchemaContractTests(unittest.TestCase):
    def test_storage_schema_matches_live_catalog_and_vector_ddl(self):
        schema = json.loads((ROOT / 'app' / 'storage_schema_v1.json').read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            catalog = ProductionCatalog(base / 'catalog.sqlite')
            self.addCleanup(catalog.close)
            with catalog.connect() as db:
                cat_actual = _table_columns(db)
            self.assertEqual(set(cat_actual) - set(schema['catalog']), set())
            for name, cols in cat_actual.items():
                self.assertEqual(cols, schema['catalog'][name], f'catalog table {name} drifted')

            store_path = DEFAULT_PROFILE.store_path(catalog.path)
            VectorStore(store_path, DEFAULT_PROFILE)
            with closing(sqlite3.connect(store_path)) as db:
                vec_actual = _table_columns(db)
            with closing(sqlite3.connect(':memory:')) as db:
                for stmt in AUDIO_DIRECT_TABLES + VIDEO_DIRECT_TABLES:
                    db.execute(stmt)
                vec_actual.update(_table_columns(db))

            self.assertEqual(set(vec_actual), set(schema['vectors']))
            for name, cols in vec_actual.items():
                self.assertEqual(cols, schema['vectors'][name], f'vector table {name} drifted')

            item_bearing = {
                name for name, cols in vec_actual.items()
                if any(col[0] == 'item_id' for col in cols)
            }
            self.assertEqual(item_bearing - set(ai_store_cleanup.VECTOR_TABLES), set())

            # Freshly initialized catalog + vector store must pass backup validation directly.
            recovery._database(catalog.path, 'catalog')
            recovery._database(store_path, 'vectors')

    def test_legacy_vector_store_without_ai_skipped_items_still_validates(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            catalog = ProductionCatalog(base / 'catalog.sqlite')
            self.addCleanup(catalog.close)
            store_path = DEFAULT_PROFILE.store_path(catalog.path)
            VectorStore(store_path, DEFAULT_PROFILE)
            with closing(sqlite3.connect(store_path)) as db:
                with db:
                    db.execute('DROP TABLE ai_skipped_items')
            recovery._database(store_path, 'vectors')

    def test_current_winui_viewer_settings_including_max_log_mb_accepted_and_validated(self):
        current_payload = {
            'version': 1,
            'wheel_up_advances': False,
            'library_item_scale': 100,
            'library_view': 'list',
            'theme': 'system',
            'enlarge_small_images': False,
            'always_show_controls': False,
            'loop_book_pages': False,
            'double_click_viewer': 'internal',
            'ai_setup_features': 3,
            'open_details_on_click': False,
            'language': 'system',
            'max_log_mb': 50,
        }
        for valid_limit in (5, 50, 500):
            payload = {**current_payload, 'max_log_mb': valid_limit}
            recovery._configuration('viewer_settings', json.dumps(payload).encode('utf-8'))

        # Legacy payload without max_log_mb remains accepted.
        legacy = {k: v for k, v in current_payload.items() if k != 'max_log_mb'}
        recovery._configuration('viewer_settings', json.dumps(legacy).encode('utf-8'))

        for invalid_limit in (0, 4, 501, -1, True, False, '50', 50.0, None):
            payload = {**current_payload, 'max_log_mb': invalid_limit}
            with self.subTest(max_log_mb=invalid_limit), self.assertRaises(recovery.RecoveryError):
                recovery._configuration('viewer_settings', json.dumps(payload).encode('utf-8'))

    def test_purge_inactive_root_cleans_ai_skipped_items_in_profile_store(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            folder = base / 'media'
            folder.mkdir()
            (folder / 'bad.png').write_bytes(b'not-a-png')
            catalog = ProductionCatalog(base / 'catalog.sqlite')
            self.addCleanup(catalog.close)
            root_id = catalog.add_root(str(folder))
            catalog.index.scan(root_id)
            catalog.sync_index()
            item_id = catalog.search('', '', 'all', 0)['items'][0]['id']

            store = VectorStore(DEFAULT_PROFILE.store_path(catalog.path), DEFAULT_PROFILE)
            store.record_skips([(item_id, 'item', 'rev-1', 'decode_failed', 'broken', '2026-12-28T00:00:00Z')])
            with store.connect() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM ai_skipped_items').fetchone()[0], 1)

            # Full backup + restore roundtrip with ai_skipped_items populated and max_log_mb present.
            viewer_path = base / 'viewer-settings.json'
            viewer_path.write_text(json.dumps({'version': 1, 'wheel_up_advances': False, 'max_log_mb': 75}), encoding='utf-8')
            bundle = base / 'bundle'
            restored = base / 'restored'
            recovery.backup(catalog.path, bundle, viewer_settings=viewer_path)
            recovery.restore(bundle, restored)
            restored_store = DEFAULT_PROFILE.store_path(restored / 'catalog.sqlite')
            with closing(sqlite3.connect(restored_store)) as db:
                self.assertEqual(db.execute('SELECT reason_code FROM ai_skipped_items WHERE item_id=?', (item_id,)).fetchone()[0], 'decode_failed')
            self.assertEqual(json.loads((restored / 'settings' / 'viewer-settings.json').read_text(encoding='utf-8'))['max_log_mb'], 75)

            catalog.unregister_root(root_id)
            catalog.purge_inactive_root(root_id, consent=True)
            with store.connect() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM ai_skipped_items').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
