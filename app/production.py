"""Production catalog: read-only locations + separately editable metadata."""
import fnmatch
import json
import re
import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path, PurePosixPath
from catalog import Catalog
from shelves import ShelfStore, shelf_clause
from root_preferences import RootPreferences
from media_filters import QUERY_KINDS,kind_clause,parse_kinds,tag_clause
from writer_fence import WriterFence,ConnectionWriteFence
from library_index import LibraryIndex, TYPES, is_folder_book, folder_title
from search_terms import register as register_search_terms, split_terms, explain_matches
from term_relations import TermRelations


def _exclude_matcher(patterns):
    """Compile exclude patterns once per root; returns None when empty."""
    if not patterns:
        return None
    exact = frozenset(p.casefold() for p in patterns if '/' not in p and not any(c in p for c in '*?['))
    globs = tuple(re.compile(fnmatch.translate(p.casefold())).match for p in patterns if '/' in p or any(c in p for c in '*?['))
    if not globs:
        def match(rel_path):
            if '/' not in rel_path and rel_path not in ('.', '..'):
                return rel_path.casefold() in exact
            return any(part.casefold() in exact for part in PurePosixPath(rel_path).parts)
        return match
    def match(rel_path):
        parts = PurePosixPath(rel_path).parts
        if not parts:
            return False
        if len(parts) == 1:
            part = parts[0].casefold()
            return part in exact or any(g(part) is not None for g in globs)
        partial = ''
        for i, raw in enumerate(parts):
            comp = raw.casefold()
            partial = comp if i == 0 else f'{partial}/{comp}'
            if comp in exact or any(g(comp) is not None or g(partial) is not None for g in globs):
                return True
        return False
    return match


class HistoryChanged(ValueError):
    """A delayed history operation belongs to an obsolete clear generation."""


SCAN_MODES = ('list', 'list_and_ai')

class ScanBusyError(ValueError):
    """A mutation should be retried after the atomic scan completes."""


class ProductionCatalog(Catalog):
    def __init__(self, path):
        self.writer_fence=WriterFence()
        self._result_generation = 0
        self._page_generation = 0
        self._result_generation_lock = threading.RLock()
        self._reader_lock = threading.Lock()
        self._reader_db = None
        self._searches = 0
        # Never reinterpret an existing fictional demo database as a real library.
        if Path(path).exists() and Path(path).stat().st_size > 0:
            with closing(sqlite3.connect(path)) as db:
                user_ver = db.execute("PRAGMA user_version").fetchone()[0]
                if user_ver > 3:
                    raise ValueError(f"Unsupported database schema user_version {user_ver} > 3; please update Aredoko.")
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if 'items' in tables and 'production_marker' not in tables:
                    raise ValueError('Use a separate production database, not the demo database')
        super().__init__(path,supported_schema=3)
        self._guard = threading.Lock()
        self.index = LibraryIndex(path, writer_fence=self.writer_fence)
        self.terms = TermRelations(self.connect, guard=self._guard)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS production_marker(version INTEGER);
                CREATE TABLE IF NOT EXISTS item_locations (
                    item_id INTEGER PRIMARY KEY REFERENCES items(id),
                    location_id INTEGER NOT NULL UNIQUE REFERENCES library_locations(id));
                CREATE TABLE IF NOT EXISTS reader_progress (
                    item_id INTEGER PRIMARY KEY REFERENCES items(id),
                    revision TEXT NOT NULL, page INTEGER NOT NULL CHECK(page>=0 AND page<10000),
                    mode TEXT NOT NULL CHECK(mode IN ('single','rtl','ltr')));
                CREATE TABLE IF NOT EXISTS view_history (
                    item_id INTEGER PRIMARY KEY REFERENCES items(id),
                    opened_ns INTEGER NOT NULL, open_count INTEGER NOT NULL DEFAULT 1);
                CREATE INDEX IF NOT EXISTS view_history_recent ON view_history(opened_ns DESC);
                CREATE TABLE IF NOT EXISTS scan_jobs (
                    id INTEGER PRIMARY KEY, root_id INTEGER NOT NULL, state TEXT NOT NULL,
                    discovered INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '');
                UPDATE scan_jobs SET state='interrupted',error='Restart the scan to resume safely'
                    WHERE state IN ('running','cancelling');
            ''')
        import secrets
        self._history_generation = secrets.token_hex(16)
        self._history_requires_generation = False
        self._state_epoch = 0
        self._cancel = threading.Event()
        self._worker = None
        self._progress = 0
        self._scan_mode = 'list'
        self._scan_stage = 'idle'
        self._scan_ai_state = 'none'
        self._scan_ai_error = ''
        self._scan_roots = ()
        self._scan_completed_roots=()
        self._scan_ai_counts=(0,0)
        self._scan_job_id=0
        self._scan_access_denied_count=0
        self._scan_access_denied_entries=[]
        self._scan_access_denied_truncated=False
        self._scan_finished={}
        self.ai_scan_hook = None
        self.shelf_store=ShelfStore(self.connect)
        self.shelf_store.migrate()
        self.root_preferences=RootPreferences(self.connect)
        self.root_preferences.migrate()
        # Recover a crash between index commit and catalog publication.
        self.sync_index()

    @contextmanager
    def connect(self, *, shared=None):
        # Observe query-affecting writes at the shared connection boundary.
        # View/position writes and background page-snapshot indexing leave
        # literal/history/semantic frozen results intact.
        changed = False
        page_changed = False
        def observe(action, table, column, database, trigger):
            nonlocal changed, page_changed
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE) and database == 'main':
                if table in ('page_snapshots', 'page_entries', 'page_heads'):
                    page_changed = True
                elif table == 'view_history':
                    if action == sqlite3.SQLITE_DELETE:
                        changed = True
                elif table not in ('reader_progress', 'scan_jobs'):
                    changed = True
            return sqlite3.SQLITE_OK
        fenced=ConnectionWriteFence(self.writer_fence,observe)
        try:
            with (super().connect() if shared is None else shared) as db:
                db.execute('PRAGMA synchronous=NORMAL')
                db.execute('PRAGMA cache_size=-16384')
                db.execute('PRAGMA temp_store=MEMORY')
                db.set_authorizer(fenced.authorize)
                before = db.total_changes
                try:
                    yield db
                except BaseException:
                    # Conservatively invalidate even a rolled-back write attempt.
                    if (changed or page_changed) and db.total_changes != before:
                        with self._result_generation_lock:
                            if changed:
                                self._result_generation += 1
                            if page_changed:
                                self._page_generation += 1
                    raise
                else:
                    if (changed or page_changed) and db.total_changes != before:
                        # Publish generation and commit together to session readers.
                        with self._result_generation_lock:
                            db.commit()
                            if changed:
                                self._result_generation += 1
                            if page_changed:
                                self._page_generation += 1
                finally:
                    db.set_authorizer(None)
        finally:fenced.close()

    def result_generation(self):
        with self._result_generation_lock:
            return self._state_epoch, self._result_generation

    @contextmanager
    def search_monitor(self):
        # data_version ignores commits on its own connection. Only the two
        # reader operations below share this handle, serialized with sampling.
        # Even an external commit between two page turns remains observable.
        with self._reader_lock:
            if self._reader_db is None:
                self._reader_db = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
                self._reader_db.row_factory = sqlite3.Row
            self._searches += 1
        def version():
            with self._reader_lock:
                return self.result_generation(), self._reader_db.execute('PRAGMA data_version').fetchone()[0]
        try:
            yield version
        finally:
            with self._reader_lock:
                self._searches -= 1
                if not self._searches:
                    self._reader_db.close()
                    self._reader_db = None

    def page_generation(self):
        with self._result_generation_lock:
            return self._page_generation

    def seed(self, count=0):
        raise ValueError('Synthetic seeding is not available in production')

    def sync_index(self, root_id=None):
        with self._guard:
            with self.connect() as db:
                rows = db.execute('SELECT l.id,l.relative_path,l.kind,m.item_id,i.title AS item_title,i.kind AS item_kind,r.default_shelf,r.path FROM library_locations l '
                                  'JOIN library_roots r ON r.id=l.root_id '
                                  'LEFT JOIN item_locations m ON m.location_id=l.id '
                                  'LEFT JOIN items i ON i.id=m.item_id WHERE '+
                                  ('l.root_id=? AND ' if root_id is not None else '')+
                                  # Relative paths use POSIX separators. Check the last
                                  # component, including folder books, inside SQLite.
                                  # A root book derives its title from the root path.
                                  "(i.id IS NULL OR i.kind<>l.kind OR l.relative_path='./' OR "
                                  "instr(i.title,'/') OR substr('/'||rtrim(l.relative_path,'/'),-length(i.title)-1)<>'/'||i.title)",
                                  () if root_id is None else (root_id,))
                for row in rows:
                    title = (folder_title(row['path'], row['relative_path']) if is_folder_book(row['relative_path'])
                             else Path(row['relative_path']).name)
                    if row['item_id'] is None:
                        item_id = db.execute('INSERT INTO items(title,kind,tags,shelf) VALUES(?,?,?,?)',
                                             (title,row['kind'],'[]',row['default_shelf'])).lastrowid
                        db.execute('INSERT INTO item_locations VALUES(?,?)',(item_id,row['id']))
                        if row['default_shelf']:
                            db.execute('INSERT OR IGNORE INTO shelves(name) VALUES(?)',(row['default_shelf'],))
                            db.execute('INSERT OR IGNORE INTO root_shelves SELECT l.root_id,s.id FROM library_locations l JOIN shelves s ON s.name=? WHERE l.id=? AND NOT EXISTS(SELECT 1 FROM root_shelves rs WHERE rs.root_id=l.root_id)',(row['default_shelf'],row['id']))
                        db.execute('INSERT INTO item_shelves SELECT ?,shelf_id FROM root_shelves WHERE root_id=(SELECT root_id FROM library_locations WHERE id=?)',(item_id,row['id']))
                    elif row['item_title'] != title or row['item_kind'] != row['kind']:
                        # Only source-derived fields; never overwrite user tags/favorites.
                        db.execute('UPDATE items SET title=?,kind=? WHERE id=?',
                                   (title,row['kind'],row['item_id']))
            self._state_epoch += 1

    @staticmethod
    def item(row):
        result = dict(row)
        raw_tags = result['tags']
        result['tags'] = [] if raw_tags == '[]' else json.loads(raw_tags)
        result['favorite'] = bool(result['favorite'])
        result['reviewed'] = bool(result['reviewed'])
        result['synthetic'] = False
        raw_shelves = result.get('shelf_ids')
        if isinstance(raw_shelves, str):
            result['shelf_ids'] = [] if raw_shelves == '[]' else json.loads(raw_shelves)
        return result

    JOIN = (' FROM items i JOIN item_locations m ON m.item_id=i.id '
            'JOIN library_locations l ON l.id=m.location_id ')
    FIELDS = 'i.*,(SELECT json_group_array(shelf_id) FROM (SELECT shelf_id FROM item_shelves WHERE item_id=i.id ORDER BY shelf_id)) shelf_ids,l.root_id,l.relative_path,l.status AS availability,l.size_bytes,l.mtime_ns'
    FIELDS_NO_SHELVES = "i.*,'[]' AS shelf_ids,l.root_id,l.relative_path,l.status AS availability,l.size_bytes,l.mtime_ns"

    def search(self, query='', kind='', view='all', page=0, limit=60, root_id=None, root_ids=None, shelf=None, shelf_ids=None, tag=None, *, result_sink=None, cancelled=None):
        parse_kinds(kind)
        if view not in ('all','favorites','unreviewed','shelf','history'):
            raise ValueError('Invalid filter')
        tag_where,tag_values=tag_clause(tag)
        if type(page) is not int or page<0 or not 1<=limit<=120 or len(query)>300:
            raise ValueError('Invalid paging')
        if root_id is not None and root_ids is not None:
            raise ValueError('Invalid root filter')
        if root_id is not None:
            if type(root_id) is not int or not 1<=root_id<=9223372036854775807:
                raise ValueError('Invalid root filter')
            selected_roots = [root_id]
        elif root_ids is not None:
            if (not isinstance(root_ids, (list, tuple)) or not 1<=len(root_ids)<=256
                    or any(type(r) is not int or not 1<=r<=9223372036854775807 for r in root_ids)
                    or len(set(root_ids)) != len(root_ids)):
                raise ValueError('Invalid root filter')
            selected_roots = sorted(root_ids)
        else:
            selected_roots = None
        if result_sink is not None and (not callable(result_sink) or page!=0):
            raise ValueError('Sequential result sink requires page zero')
        def check_cancelled():
            if cancelled is not None and cancelled():raise InterruptedError('Search cancelled')
        check_cancelled()
        terms=split_terms(query)
        with self.connect() as db:
            if cancelled is not None:db.set_progress_handler(lambda:int(cancelled()),1000)
            if selected_roots is not None:
                placeholders = ','.join('?' for _ in selected_roots)
                active = {r[0] for r in db.execute(f'SELECT id FROM library_roots WHERE enabled=1 AND id IN ({placeholders})', selected_roots)}
                if len(active) != len(selected_roots):
                    raise ValueError('Unknown registered root')
            # Every normalized word must appear in the title or tags (AND), so
            # "巫女 東方", "東方　巫女", "ﾚｲﾑ" and "REIMU" variants still find a
            # file. The user's related-term dictionary may add OR alternatives
            # to a word; it never removes the word or relaxes the filters.
            alternatives,expansions=self.terms.expand(terms,db)
            where, values = ["l.status='present'",'l.root_id IN (SELECT id FROM library_roots WHERE enabled=1)'], []
            # Exclusions apply immediately, including before the next scan.
            rules={r['id']:tuple(json.loads(r['excludes_json'])) if r['excludes_json']!='[]' else ()
                   for r in db.execute('SELECT id,excludes_json FROM library_roots WHERE enabled=1')}
            relevant_ids=rules.keys() if selected_roots is None else selected_roots
            matchers={rid:_exclude_matcher(rules[rid]) for rid in relevant_ids if rules[rid]}
            excluded_roots=[rid for rid,matcher in matchers.items() if matcher is not None]
            if excluded_roots:
                db.create_function('aredoko_location_visible',2,lambda root,path:int(root in rules and (matchers.get(root) is None or not matchers[root](path))),deterministic=True)
                if len(excluded_roots)==len(relevant_ids):
                    where.append('aredoko_location_visible(l.root_id,l.relative_path)=1')
                else:
                    marks=','.join('?' for _ in excluded_roots)
                    where.append(f'(l.root_id NOT IN ({marks}) OR aredoko_location_visible(l.root_id,l.relative_path)=1)')
                    values.extend(excluded_roots)
            if terms:
                register_search_terms(db,alternatives)
                where.append('aredoko_match(i.title,i.tags)>=0')
            if selected_roots is not None:
                if len(selected_roots) == 1:
                    where.append('l.root_id=?'); values.append(selected_roots[0])
                else:
                    where.append('l.root_id IN (' + ','.join('?' for _ in selected_roots) + ')')
                    values.extend(selected_roots)
            clauses,parameters=kind_clause(kind);where.extend(clauses);values.extend(parameters)
            shelf_where,shelf_values=shelf_clause(shelf,shelf_ids)
            where.extend(shelf_where);values.extend(shelf_values)
            where.extend(tag_where);values.extend(tag_values)
            where.extend({'favorites':['i.favorite=1'],'unreviewed':['i.reviewed=0'],
                          'shelf':["i.shelf<>''"],'history':[],'all':[]}[view])
            join=self.JOIN
            if view=='history':
                join=(' FROM view_history h INDEXED BY view_history_recent CROSS JOIN items i ON i.id=h.item_id '
                      'CROSS JOIN item_locations m ON m.item_id=i.id CROSS JOIN library_locations l ON l.id=m.location_id ')
            clause=join+' WHERE '+' AND '.join(where)
            total=db.execute('SELECT count(*)'+clause,values).fetchone()[0]
            has_shelves=db.execute('SELECT 1 FROM item_shelves LIMIT 1').fetchone() is not None
            fields=self.FIELDS if has_shelves else self.FIELDS_NO_SHELVES
            partial=None
            if total==0 and len(terms)>=2:
                # Nothing has every word: offer items missing exactly one word
                # (e.g. a generic word like "キャラ"), clearly labelled partial.
                # Filters still apply unchanged; longer matched spellings first, then id.
                required=len(terms)-1
                where[where.index('aredoko_match(i.title,i.tags)>=0')]=f'aredoko_cover(i.title,i.tags)>={required}'
                clause=join+' WHERE '+' AND '.join(where)
                total=db.execute('SELECT count(*)'+clause,values).fetchone()[0]
                # An empty fallback stays an ordinary empty result, so the UI
                # never claims to show partial matches it does not have.
                partial={'words':len(terms),'required':required} if total else None
                select='SELECT '+fields+clause
                order=' ORDER BY aredoko_specific(i.title,i.tags) DESC, i.id'
            elif expansions:
                select=f'SELECT {fields},aredoko_match(i.title,i.tags) AS direct_hits'+clause
                order=' ORDER BY direct_hits DESC, aredoko_specific(i.title,i.tags) DESC, i.id'
            else:
                select='SELECT '+fields+clause
                order=' ORDER BY i.id'
            if view=='history':
                order=' ORDER BY h.opened_ns DESC, h.item_id DESC'
            def reply(rows,number):
                items=[self.item(r) for r in rows]
                if terms:
                    for item in items:item['search_evidence']=explain_matches(item['title'],item['tags'],alternatives)
                result={'total':total,'page':number,'limit':limit,'items':items}
                if partial:
                    for item in items:item['match']='partial'
                    result['partial']=partial
                    if expansions:result['expansions']=expansions
                elif expansions:
                    for item,row in zip(items,rows):
                        item.pop('direct_hits',None)
                        item['match']='direct' if row['direct_hits']==len(terms) else 'related'
                    result['expansions']=expansions
                return result
            if result_sink is None:
                rows=db.execute(select+order+' LIMIT ? OFFSET ?',values+[limit,page*limit]).fetchall() if total else []
                check_cancelled()
                return reply(rows,page)
            # Only a bounded page escapes this cursor. Count/filter/order are
            # evaluated once, without repeating COUNT and increasing OFFSET.
            cursor=db.execute(select+order,values) if total else None
            next_page=0
            def render_page(number):
                nonlocal next_page
                check_cancelled()
                if type(number) is not int or number!=next_page:raise ValueError('Result cursor must be consumed sequentially')
                next_page+=1
                return reply(cursor.fetchmany(limit) if cursor is not None else [],number)
            try:return result_sink(render_page)
            finally:
                if cursor is not None:cursor.close()

    def get(self,item_id):
        if type(item_id) is not int or not 1<=item_id<=9223372036854775807:
            raise ValueError('Invalid item')
        with self.connect() as db:
            row=db.execute('SELECT '+self.FIELDS+self.JOIN+' WHERE i.id=?',(item_id,)).fetchone()
        if row is None: raise KeyError(item_id)
        return self.item(row)

    def _require_idle(self):
        if self._worker and self._worker.is_alive() and self._scan_stage!='ai':
            raise ScanBusyError('Scan in progress; retry after it completes')

    def update(self, ids, changes):
        # Share the launch guard so a scan cannot start between the check and
        # metadata commit. Fail promptly rather than waiting on SQLite's writer.
        with self._guard:
            self._require_idle()
            shelf_ids=None
            if isinstance(changes,dict) and 'shelf_ids' in changes:
                if 'shelf' in changes:raise ValueError('Choose shelf names or IDs, not both')
                changes=dict(changes);shelf_ids=changes.pop('shelf_ids')
                from shelves import identity
                if not isinstance(shelf_ids,list) or len(shelf_ids)>64 or len(set(map(identity,shelf_ids)))!=len(shelf_ids):raise ValueError('Invalid shelf selection')
                # Validate IDs and optional metadata with the established contract.
                if changes:changes=Catalog.prepare_update(ids,changes)
                else:
                    Catalog.prepare_update(ids,{'favorite':False});changes={}
            else:
                changes=Catalog.prepare_update(ids,changes)
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                marks=','.join('?' for _ in ids)
                count=db.execute(f'SELECT count(*) FROM items WHERE id IN ({marks})',ids).fetchone()[0]
                if count!=len(set(ids)):raise KeyError('Some items no longer exist')
                if shelf_ids is not None:ShelfStore.replace_in_transaction(db,'item',ids,shelf_ids)
                if 'shelf' in changes:
                    changes['shelf']=changes['shelf'].strip()
                    ShelfStore.scalar_in_transaction(db,'item',ids,changes['shelf'])
                if changes:
                    assignments=','.join(f'{key}=?' for key in changes)
                    db.execute(f'UPDATE items SET {assignments} WHERE id IN ({marks})',list(changes.values())+ids)
            return {'updated':count}

    def edit_result_selection(self,ids,operation,shelf_ids,validate,check,after_commit=None):
        from selection_edits import apply,validate_edit
        ids=validate_edit(ids,operation,shelf_ids)
        with self._guard:
            self._require_idle()
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                # The result owner takes its own lock before this catalog guard.
                # Validate every source/scope before writing any annotation.
                validate()
                apply(db,ids,operation,shelf_ids)
                check()  # Cancellation/index changes before commit roll back all.
            # Only the result owner may patch its private snapshot after the
            # commit, before another guarded catalog mutation can intervene.
            kept=after_commit() if after_commit is not None else False
        return {'updated':len(ids),'item_ids':ids,'operation':operation,'kept_session':kept}

    def history_status(self):
        with self._guard:
            with self.connect() as db:
                count = db.execute('SELECT count(*) FROM view_history').fetchone()[0]
            return {'generation': self._history_generation, 'count': count}

    def delete_history(self, *, generation, item_ids=None, consent=False):
        import secrets
        if consent is not True:
            raise ValueError('Explicit history deletion consent required')
        if item_ids is not None and (not isinstance(item_ids, list) or not 1 <= len(item_ids) <= 256 or
                any(type(value) is not int or not 1 <= value <= 9223372036854775807 for value in item_ids) or len(set(item_ids)) != len(item_ids)):
            raise ValueError('Invalid history item IDs')
        with self._guard:
            if type(generation) is not str or generation != self._history_generation:
                raise HistoryChanged('History generation changed')
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if item_ids is None:
                    removed = db.execute('DELETE FROM view_history').rowcount
                else:
                    removed = db.execute('DELETE FROM view_history WHERE item_id IN (' + ','.join('?' for _ in item_ids) + ')', item_ids).rowcount
            if not removed:
                with self._result_generation_lock:
                    self._result_generation += 1
            self._history_generation = secrets.token_hex(16)
            self._history_requires_generation = True
            return {'removed': removed, 'generation': self._history_generation}

    def record_view(self, item_id, generation=None):
        import time
        from library_index import _excluded
        if type(item_id) is not int or not 1<=item_id<=9223372036854775807:raise ValueError('Invalid item')
        with self._guard:
            if generation is None and self._history_requires_generation or generation is not None and (type(generation) is not str or generation != self._history_generation):
                raise HistoryChanged('History generation changed')
            with self._reader_lock, self.connect(shared=self._reader_db) as db:
                db.execute('BEGIN IMMEDIATE')
                row=db.execute('SELECT l.status,l.relative_path,r.enabled,r.excludes_json FROM item_locations m JOIN library_locations l ON l.id=m.location_id JOIN library_roots r ON r.id=l.root_id WHERE m.item_id=?',(item_id,)).fetchone()
                if row is None or not row['enabled'] or row['status']!='present' or _excluded(row['relative_path'],tuple(json.loads(row['excludes_json']))):raise KeyError(item_id)
                db.execute('INSERT INTO view_history(item_id,opened_ns) VALUES(?,?) ON CONFLICT(item_id) DO UPDATE SET opened_ns=excluded.opened_ns,open_count=view_history.open_count+1',(item_id,time.time_ns()))
        return {'recorded':item_id}

    def reader_progress(self, item_id):
        if type(item_id) is not int or not 1 <= item_id <= 9223372036854775807:
            raise ValueError('Invalid item')
        with self.connect() as db:
            row=db.execute('SELECT l.relative_path,l.status,r.enabled,r.excludes_json FROM item_locations m '
                'JOIN library_locations l ON l.id=m.location_id JOIN library_roots r ON r.id=l.root_id '
                'WHERE m.item_id=?',(item_id,)).fetchone()
            if row is None or not row['enabled'] or row['status'] != 'present' or not (is_folder_book(row['relative_path']) or Path(row['relative_path']).suffix.lower() in ('.cbz','.zip')):
                raise KeyError(item_id)
            from library_index import _excluded
            if _excluded(row['relative_path'],tuple(json.loads(row['excludes_json']))):raise KeyError(item_id)
            saved=db.execute('SELECT revision,page,mode FROM reader_progress WHERE item_id=?',(item_id,)).fetchone()
            return {'progress':dict(saved) if saved is not None else None}

    def save_reader_progress(self, item_id, value, previews):
        import re
        from previews import ReaderChanged
        if type(item_id) is not int or not 1 <= item_id <= 9223372036854775807:
            raise ValueError('Invalid item')
        if not isinstance(value,dict) or set(value) != {'revision','page','mode'}:
            raise ValueError('Invalid reading progress')
        revision,page,mode=value['revision'],value['page'],value['mode']
        if type(revision) is not str or re.fullmatch(r'[0-9a-f]{64}',revision) is None or type(page) is not int or not 0 <= page < 10000 or type(mode) is not str or mode not in ('single','rtl','ltr'):
            raise ValueError('Invalid reading progress')
        # Same guard as source-derived index publication/metadata changes.
        # A stale reader never overwrites a newer archive's saved position.
        with self._guard:
            self._require_idle()
            manifest=previews.manifest(item_id)
            if revision != manifest['revision']:raise ReaderChanged('Archive changed')
            if page >= manifest['page_count']:raise ValueError('Invalid reading page')
            with self._reader_lock, self.connect(shared=self._reader_db) as db:
                db.execute('INSERT INTO reader_progress(item_id,revision,page,mode) VALUES(?,?,?,?) '
                    'ON CONFLICT(item_id) DO UPDATE SET revision=excluded.revision,page=excluded.page,mode=excluded.mode',
                    (item_id,revision,page,mode))
        return {'saved':True}

    def set_root_shelves(self,root_ids,shelf_ids,fill_unset=False):
        from shelves import identity
        from library_index import _excluded
        if not isinstance(root_ids,list) or not 1<=len(root_ids)<=256 or len(set(map(identity,root_ids)))!=len(root_ids):raise ValueError('Invalid root filter')
        if type(fill_unset) is not bool:raise ValueError('Expected a boolean')
        with self._guard:
            self._require_idle()
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                marks=','.join('?' for _ in root_ids)
                rules={r['id']:tuple(json.loads(r['excludes_json'])) for r in db.execute('SELECT id,excludes_json FROM library_roots WHERE enabled=1 AND id IN ('+marks+')',root_ids)}
                if len(rules)!=len(root_ids):raise ValueError('Unknown registered root')
                ShelfStore.replace_in_transaction(db,'root',root_ids,shelf_ids)
                targets=[]
                if fill_unset and shelf_ids:
                    for row in db.execute("SELECT i.id,l.root_id,l.relative_path FROM items i JOIN item_locations m ON m.item_id=i.id JOIN library_locations l ON l.id=m.location_id WHERE l.status='present' AND l.root_id IN ("+marks+") AND NOT EXISTS(SELECT 1 FROM item_shelves sm WHERE sm.item_id=i.id)",root_ids):
                        if not _excluded(row['relative_path'],rules[row['root_id']]):targets.append(row['id'])
                    for start in range(0,len(targets),256):ShelfStore.replace_in_transaction(db,'item',targets[start:start+256],shelf_ids)
        return {'root_ids':sorted(root_ids),'shelf_ids':sorted(shelf_ids),'updated':len(targets)}

    def set_root_shelf(self,root_id,shelf,fill_unset=False):
        if type(root_id) is not int or not 1<=root_id<=9223372036854775807:raise ValueError('Invalid root ID')
        if not isinstance(shelf,str) or len(shelf)>80:raise ValueError('Shelf must be 80 characters or less')
        if type(fill_unset) is not bool:raise ValueError('Expected a boolean')
        shelf=shelf.strip()
        with self._guard:
            self._require_idle()
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                row=db.execute('SELECT excludes_json FROM library_roots WHERE id=? AND enabled=1',(root_id,)).fetchone()
                if row is None:
                    raise ValueError('Unknown registered root')
                excludes=tuple(json.loads(row['excludes_json']))
                ShelfStore.scalar_in_transaction(db,'root',[root_id],shelf)
                changed=0
                if fill_unset and shelf:
                    matcher=_exclude_matcher(excludes)
                    targets=[r['id'] for r in db.execute(
                        "SELECT i.id,l.relative_path FROM items i JOIN item_locations m ON m.item_id=i.id JOIN library_locations l ON l.id=m.location_id "
                        "WHERE l.root_id=? AND l.status='present' AND i.shelf='' AND NOT EXISTS(SELECT 1 FROM item_shelves sm WHERE sm.item_id=i.id)",
                        (root_id,))
                        if matcher is None or not matcher(r['relative_path'])]
                    if targets:ShelfStore.scalar_in_transaction(db,'item',targets,shelf)
                    changed=len(targets)
        return {'default_shelf':shelf,'updated':changed}

    def unregister_root(self,root_id):
        with self._guard:
            self._require_idle()
            res = self.index.unregister(root_id)
            self._state_epoch += 1
            return res

    def purge_inactive_root(self, root_id, consent=False):
        """Permanently delete an unregistered root's DB records while leaving files untouched.

        Active roots are rejected. Root IDs are never reused after purge so any
        previously saved scope referencing root_id stays invalid rather than
        silently matching a later registered folder.
        """
        if consent is not True:
            raise ValueError('Explicit folder purge consent required')
        if type(root_id) is not int or not 1 <= root_id <= 9223372036854775807:
            raise ValueError('Invalid root ID')
        with self._guard:
            self._require_idle()
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT id, enabled FROM library_roots WHERE id=?', (root_id,)).fetchone()
                if row is None:
                    raise KeyError(root_id)
                if row['enabled']:
                    raise ValueError('Unregister the root before purging database records')
                # Profile DBs are separate files, not tables in this catalog.
                # Remove derived data first; any failure keeps manual records
                # and the inactive root available for a safe retry.
                from ai_store_cleanup import purge_profile_stores
                try:
                    purge_profile_stores(self.path, root_id)
                except ValueError as error:
                    raise ValueError('AI index cleanup failed; library records were kept') from error
                db.execute('UPDATE library_root_seq SET max_id = max(max_id, ?) WHERE id=1', (root_id,))
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                item_subquery = ('SELECT m.item_id FROM item_locations m '
                                 'JOIN library_locations l ON l.id=m.location_id WHERE l.root_id=?')
                if 'page_text_heads' in tables and 'page_snapshots' in tables:
                    db.execute(f'DELETE FROM page_text_heads WHERE snapshot_id IN (SELECT id FROM page_snapshots WHERE item_id IN ({item_subquery}))', (root_id,))
                if 'page_texts' in tables and 'page_snapshots' in tables:
                    db.execute(f'DELETE FROM page_texts WHERE snapshot_id IN (SELECT id FROM page_snapshots WHERE item_id IN ({item_subquery}))', (root_id,))
                if 'page_heads' in tables:
                    db.execute(f'DELETE FROM page_heads WHERE item_id IN ({item_subquery})', (root_id,))
                if 'page_entries' in tables and 'page_snapshots' in tables:
                    db.execute(f'DELETE FROM page_entries WHERE snapshot_id IN (SELECT id FROM page_snapshots WHERE item_id IN ({item_subquery}))', (root_id,))
                if 'page_snapshots' in tables:
                    db.execute(f'DELETE FROM page_snapshots WHERE item_id IN ({item_subquery})', (root_id,))
                if 'tag_proposals' in tables and 'tag_proposal_batches' in tables:
                    db.execute(f'DELETE FROM tag_proposals WHERE batch_id IN (SELECT id FROM tag_proposal_batches WHERE item_id IN ({item_subquery}))', (root_id,))
                if 'tag_proposal_batches' in tables:
                    db.execute(f'DELETE FROM tag_proposal_batches WHERE item_id IN ({item_subquery})', (root_id,))
                for table in ('ai_vectors','ai_video_frames','ai_source_contracts','ai_skipped_items','ai_proposal_vectors','ai_page_vectors','ai_audio_segments','ai_audio_acoustics','ai_audio_direct_windows','ai_audio_direct_sources','ai_video_direct_windows','ai_video_direct_sources'):
                    if table in tables:
                        db.execute(f'DELETE FROM {table} WHERE item_id IN ({item_subquery})', (root_id,))
                db.execute(f'DELETE FROM reader_progress WHERE item_id IN ({item_subquery})', (root_id,))
                db.execute(f'DELETE FROM view_history WHERE item_id IN ({item_subquery})', (root_id,))
                db.execute('CREATE TEMP TABLE purge_item_ids(id INTEGER PRIMARY KEY)')
                db.execute('INSERT INTO purge_item_ids '+item_subquery,(root_id,))
                removed_items=db.execute('SELECT count(*) FROM purge_item_ids').fetchone()[0]
                db.execute('DELETE FROM item_locations WHERE location_id IN (SELECT id FROM library_locations WHERE root_id=?)', (root_id,))
                db.execute('DELETE FROM item_shelves WHERE item_id IN (SELECT id FROM purge_item_ids)')
                db.execute('DELETE FROM root_shelves WHERE root_id=?',(root_id,))
                db.execute('DELETE FROM registered_root_preferences WHERE root_id=?',(root_id,))
                db.execute('DELETE FROM items WHERE id IN (SELECT id FROM purge_item_ids)')
                removed_locations = db.execute('DELETE FROM library_locations WHERE root_id=?', (root_id,)).rowcount
                db.execute('DELETE FROM scan_jobs WHERE root_id=?', (root_id,))
                db.execute('DELETE FROM library_roots WHERE id=? AND enabled=0', (root_id,))
            self._state_epoch += 1
        return {'purged': root_id, 'removed_items': removed_items, 'removed_locations': removed_locations}

    def set_excludes(self, root_id, patterns):
        with self._guard:
            self._require_idle()
            res = self.index.set_excludes(root_id, patterns)
            self._state_epoch += 1
            return res

    def change_shelf(self,operation,**values):
        with self._guard:
            self._require_idle()
            if operation=='create':return {'id':self.shelf_store.create(values['name'])}
            if operation=='rename':self.shelf_store.rename(values['shelf_id'],values['name']);return {'renamed':values['shelf_id']}
            if operation=='delete':self.shelf_store.delete(values['shelf_id']);return {'deleted':values['shelf_id']}
            if operation=='assign':self.shelf_store.replace(values['entity'],values['object_ids'],values['shelf_ids']);return {'updated':len(values['object_ids'])}
            raise ValueError('Invalid shelf operation')

    def registered_roots(self,include_inactive=False):
        rows=self.index.roots(include_inactive=include_inactive)
        with self.connect() as db:
            preferences={row[0]:(bool(row[1]),row[2]) for row in db.execute('SELECT root_id,favorite,startup_scan FROM registered_root_preferences')}
            memberships={}
            for row in db.execute('SELECT root_id,shelf_id FROM root_shelves ORDER BY root_id,shelf_id'):memberships.setdefault(row[0],[]).append(row[1])
        for row in rows:
            row['favorite'],row['startup_scan']=preferences.get(row['id'],(False,'none'));row['shelf_ids']=memberships.get(row['id'],[])
        return rows

    def set_root_favorite(self,root_id,favorite):
        with self._guard:
            self._require_idle()
            return self.root_preferences.set_favorite(root_id,favorite)

    def set_root_startup_scan(self,root_ids,mode):
        with self._guard:
            self._require_idle()
            return self.root_preferences.set_startup_scan(root_ids,mode)

    def shelf_descriptors(self):
        # Same registered-root/exclusion visibility as library search; no source I/O.
        with self._guard, self.connect() as db:
            rules={r['id']:tuple(json.loads(r['excludes_json'])) for r in db.execute('SELECT id,excludes_json FROM library_roots WHERE enabled=1')}
            matchers={rid:_exclude_matcher(pats) for rid,pats in rules.items()}
            if any(matchers.values()):
                db.create_function('aredoko_shelf_visible',2,lambda root,path:int(root in rules and (matchers.get(root) is None or not matchers[root](path))),deterministic=True)
                visible_filter='aredoko_shelf_visible(l.root_id,l.relative_path)=1'
            else:
                visible_filter='l.root_id IN (SELECT id FROM library_roots WHERE enabled=1)'
            rows=db.execute(f"WITH visible AS (SELECT sm.shelf_id,i.id,i.kind,l.status FROM item_shelves sm JOIN items i ON i.id=sm.item_id JOIN item_locations m ON m.item_id=i.id JOIN library_locations l ON l.id=m.location_id WHERE l.status='present' AND {visible_filter}) SELECT s.id,s.name,count(v.id) item_count,min(CASE WHEN v.status='present' AND v.kind IN ('image','book','archive','video') THEN v.id END) representative_id FROM shelves s LEFT JOIN visible v ON v.shelf_id=s.id GROUP BY s.id ORDER BY s.name,s.id").fetchall()
            result=[]
            for row in rows:
                entry=dict(row);representative=entry.pop('representative_id')
                sample=db.execute('SELECT '+self.FIELDS+self.JOIN+'WHERE i.id=?',(representative,)).fetchone() if representative is not None else None
                entry['representative']=self.item(sample) if sample is not None else None
                result.append(entry)
            return result

    def shelves(self):
        with self.connect() as db:
            return [row[0] for row in db.execute('SELECT name FROM shelves ORDER BY name,id')]

    def add_root(self,path,excludes=None,default_shelf='',folder_books=None,recursive=None):
        if not isinstance(path,str) or not path or not Path(path).is_absolute():
            raise ValueError('Choose an absolute folder path')
        source=Path(path).resolve()
        if self.path.resolve().is_relative_to(source):
            raise ValueError('The library must not contain the application database')
        with self._guard:
            self._require_idle()
            res = self.index.add_root(path,excludes,default_shelf,folder_books,recursive,metadata_hook=lambda db,rid: ShelfStore.scalar_in_transaction(db,'root',[rid],default_shelf.strip()))
            self._state_epoch += 1
            return res

    def scan_state(self,job_id=None):
        if job_id is not None and job_id!=self._scan_job_id and job_id in self._scan_finished:
            return dict(self._scan_finished[job_id])
        with self.connect() as db:
            row=db.execute('SELECT * FROM scan_jobs'+(' ORDER BY id DESC LIMIT 1' if job_id is None else ' WHERE id=?'),() if job_id is None else (job_id,)).fetchone()
        result=dict(row) if row else {'id':0,'state':'idle','discovered':0,'error':''}
        if job_id is not None and job_id!=self._scan_job_id:
            return {**result,'stage':result['state'],'ai_state':'unknown','mode':'unknown',
                    'skipped_access_denied':0,'access_denied_entries':[],'access_denied_truncated':False}
        if result['state'] in ('running','cancelling'):
            result['discovered']=self._progress
        result['mode']=self._scan_mode
        result['stage']='list' if result['state'] in ('running','cancelling') else (self._scan_stage if self._scan_stage!='idle' else result['state'])
        result['ai_state']=self._scan_ai_state
        result['ai_error']=self._scan_ai_error
        result['root_ids']=list(self._scan_roots) if self._scan_roots else ([result['root_id']] if result.get('root_id') else [])
        result['completed_root_ids']=list(self._scan_completed_roots)
        result['ai_processed'],result['ai_total']=self._scan_ai_counts
        result['skipped_access_denied']=self._scan_access_denied_count
        result['access_denied_entries']=list(self._scan_access_denied_entries)
        result['access_denied_truncated']=self._scan_access_denied_truncated
        return result

    def _remember_scan(self,job):
        self._scan_finished[job]=self.scan_state()
        while len(self._scan_finished)>16:self._scan_finished.pop(next(iter(self._scan_finished)))

    def _scan_ai_progress(self,state):
        self._scan_ai_state=state.get('state','failed')
        self._scan_ai_error=state.get('error','')
        self._scan_ai_counts=(state.get('processed',0),state.get('total',0))

    def start_scan(self, root_id=None, mode='list', *, root_ids=None, after_scan=None, finished=None):
        if mode not in SCAN_MODES:
            raise ValueError('Invalid scan mode')
        if (root_id is None) == (root_ids is None):
            raise ValueError('Invalid root')
        if root_id is not None:
            if type(root_id) is not int or not 1<=root_id<=9223372036854775807:
                raise ValueError('Invalid root')
            target_roots=[root_id]
        else:
            if not isinstance(root_ids,(list,tuple)) or not 1<=len(root_ids)<=256:
                raise ValueError('Invalid root')
            for r in root_ids:
                if type(r) is not int or not 1<=r<=9223372036854775807:
                    raise ValueError('Invalid root')
            if len(set(root_ids))!=len(root_ids):raise ValueError('Invalid root')
            target_roots=list(root_ids)
        with self._guard:
            if self._worker and self._worker.is_alive():
                raise ValueError('A scan is already running')
            for rid in target_roots:
                self.index.locations(rid,limit=1)  # Validate before creating a job.
            self._cancel.clear(); self._progress=0
            self._scan_mode=mode
            self._scan_stage='list'
            self._scan_ai_state='pending' if mode=='list_and_ai' else 'none'
            self._scan_ai_error=''
            self._scan_roots=tuple(target_roots)
            self._scan_completed_roots=()
            self._scan_ai_counts=(0,0)
            self._scan_access_denied_count=0
            self._scan_access_denied_entries=[]
            self._scan_access_denied_truncated=False
            with self.connect() as db:
                job=db.execute("INSERT INTO scan_jobs(root_id,state) VALUES(?,'running')",(target_roots[0],)).lastrowid
            self._scan_job_id=job
            hook=after_scan or self.ai_scan_hook
            def run():
                try:self._scan(job,tuple(target_roots),mode,hook)
                finally:
                    if finished is not None:finished.set()
            self._worker=threading.Thread(target=run,daemon=True)
            self._worker.start()
            return {'job_id':job,'mode':mode,'stage':'list','root_ids':list(target_roots)}

    def _scan(self,job,target_roots,mode='list',after_scan=None):
        if isinstance(target_roots,int):
            target_roots=(target_roots,)
        state,error='complete',''
        total_discovered=0
        try:
            for rid in target_roots:
                if self._cancel.is_set():
                    raise InterruptedError()
                res=self.index.scan(rid,cancelled=self._cancel.is_set,
                                    progress=lambda n,base=total_discovered:setattr(self,'_progress',base+n))
                denied_count=int(res.get('skipped_access_denied') or 0)
                if denied_count>0:
                    self._scan_access_denied_count+=denied_count
                    if res.get('access_denied_truncated'):
                        self._scan_access_denied_truncated=True
                    with self.connect() as db:
                        root_row=db.execute('SELECT path FROM library_roots WHERE id=?',(rid,)).fetchone()
                    root_path=root_row['path'] if root_row else ''
                    for entry in res.get('access_denied_entries') or ():
                        if len(self._scan_access_denied_entries)>=500:
                            self._scan_access_denied_truncated=True
                            break
                        self._scan_access_denied_entries.append({
                            'root_id':rid,
                            'root_path':root_path,
                            'relative_path':entry['relative_path'],
                            'is_dir':bool(entry['is_dir']),
                        })
                total_discovered+=res['discovered']
                self._progress=total_discovered
                self.sync_index(root_id=rid)
                self._scan_completed_roots+= (rid,)
        except InterruptedError: state='cancelled'
        except Exception as ex:
            # Store a concise local diagnostic, never returned with filesystem paths.
            state,error='failed',type(ex).__name__+': scan failed; check folder availability'
        with self.connect() as db:
            db.execute('UPDATE scan_jobs SET state=?,discovered=?,error=? WHERE id=?',
                       (state,self._progress,error,job))
        if state!='complete':
            self._scan_stage=state
            if mode=='list_and_ai':
                self._scan_ai_state='cancelled' if state=='cancelled' else 'skipped'
            self._remember_scan(job)
            return
        if mode=='list' or after_scan is None:
            self._scan_stage='complete'
            self._scan_ai_state='none'
        else:
            if self._cancel.is_set():
                self._scan_stage='complete'
                self._scan_ai_state='cancelled'
            else:
                self._scan_stage='ai'
                self._scan_ai_state='running'
                try:
                    final=after_scan(target_roots,total_discovered,self._cancel.is_set)
                    self._scan_ai_progress(final or {'state':'complete'})
                except Exception as ex:
                    self._scan_ai_state='failed'
                    self._scan_ai_error='AI索引を完了できませんでした。AI検索の準備と実行状態を確認してください。'
                finally:self._scan_stage='complete'
        self._remember_scan(job)

    def cancel_scan(self,expected_job_id=None):
        with self._guard:
            if expected_job_id is not None and expected_job_id!=self._scan_job_id:return {'cancel_requested':False}
            self._cancel.set()
            return {'cancel_requested':True}

    def close(self):
        self._cancel.set()
        if self._worker: self._worker.join(timeout=10)
        super().close()
