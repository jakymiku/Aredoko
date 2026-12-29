"""Small, resumable semantic-search slice; source media remain read-only."""
from array import array
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, closing
from datetime import datetime, timezone
import hashlib
import io
from itertools import islice
import json
import math
import operator
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
import traceback
import native_accel
from ai_process import AIUnavailable, MAX_AI_IMAGE_PIXELS, prepare_rgb_image
from ai_profiles import DEFAULT_PROFILE
from log_manager import append_ai_index_log
from runtime_paths import runtime_verification_status
from ai_vectors import normalized
from ai_ranking import POLICIES,fuse_modalities
from library_index import TYPES, _excluded
from media_filters import QUERY_KINDS,kind_clause,parse_kinds
from ai_scope import validate_scope, scope_clause
from writer_fence import ConnectionWriteFence
from inference_ownership import InferenceOwnership
from search_terms import normalize, normalize_tags
from ai_result_groups import boundary
from ai_score_spool import ScoreSpool, ScoreSpoolError, SearchCancelled
from previews import PreviewReader, PreviewUnavailable, PreviewBusyError, ReaderChanged, _strip_extended_prefix
from storage_lease import win_long_path
from search_requests import SearchRequests
from index_continuation import IndexContinuation, JOB as CONTINUATION_JOB, public_state
from tag_semantics import PendingTagVectors
from page_semantics import CONTRACT as PAGE_CONTRACT, PageVectors, SCHEMA as PAGE_VECTOR_SCHEMA, unpack as unpack_page_vector
from audio_semantics import AudioSpeechVectors, SCHEMA as AUDIO_SEGMENT_SCHEMA
from audio_acoustics import AudioAcousticVectors, SCHEMA as AUDIO_ACOUSTIC_SCHEMA

MAX_ITEMS=1_000_000
ROW_BATCH_SIZE=256
VECTOR_BATCH_SIZE=2048
_SINGLE_ROOT_KEYSET_THRESHOLD=5000
PROGRESS_INTERVAL=16
# Input preprocessing is independent of the embedding model/vector space. Old
# text vectors stay reusable; images/video need one explicit rebuild after the
# representative-frame implementations change.
IMAGE_SOURCE_CONTRACT='representative-image:v1'
VIDEO_SOURCE_CONTRACT='timecoded-video:v1'
class AIBusy(RuntimeError): pass

def source_contract(row,profile):
    if 'cover' not in profile.modalities:return None
    return {'image':IMAGE_SOURCE_CONTRACT,'video':VIDEO_SOURCE_CONTRACT}.get(row.get('kind'))

def revision(row):
    fields=[row['root_id'],row['relative_path'],row['size_bytes'],row['mtime_ns'],row['title'],row['tags']]
    return hashlib.sha256(json.dumps(fields,ensure_ascii=False,sort_keys=True).encode()).hexdigest()


MEDIA_LABELS={'book':'本','image':'画像','video':'動画','audio':'音楽','archive':'ZIP','material':'素材'}

def _document(row,shelves):
    names=[shelves[i] for i in row.get('shelf_ids',()) if i in shelves]
    shelf='、'.join(names) or row.get('shelf') or ''
    return '\n'.join((row['title'],MEDIA_LABELS.get(row['kind'],row['kind']),shelf,
                      row['relative_path'],'、'.join(row['tags'])))[:4096]


def _utc_now_iso():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def classify_skip_reason(exc_or_msg, row_kind=''):
    if isinstance(exc_or_msg, PreviewBusyError):
        return 'busy_timeout', '読込待ちがタイムアウトしました（再試行で解消する場合があります）'
    if isinstance(exc_or_msg, (FileNotFoundError, PermissionError)):
        return 'file_unavailable', '元ファイルが見つからないかアクセスできません'
    msg = str(exc_or_msg or '')
    if 'Image exceeds preview limit' in msg or 'Archive image exceeds preview limits' in msg or 'pixel' in msg or '64MP' in msg:
        return 'image_too_large', '画像ファイルサイズ（8MB）または画素数上限（64MP）を超えています'
    if 'Video exceeds input limit' in msg:
        return 'video_too_large', '動画ファイルが解析上限サイズを超えています'
    if 'Archive has no supported image' in msg or 'empty_pages' in msg:
        return 'archive_no_images', 'アーカイブ内に対象の画像ページがありません'
    if ('ZIP64' in msg or 'Archive exceeds preview limit' in msg or 'Invalid archive' in msg
            or 'Invalid or unsupported archive' in msg or 'Archive directory' in msg or 'Reader requires a CBZ' in msg):
        return 'archive_unsupported', '未対応・破損・暗号化または上限超過のアーカイブ（ZIP64/512MB超等）です'
    if 'Location unavailable' in msg or 'Location excluded' in msg or 'Linked locations' in msg or 'Page source unavailable' in msg:
        return 'file_unavailable', '元ファイルが見つからないかアクセスできません'
    return 'decode_failed', '画像・動画のデコードに失敗しました（破損または非対応形式）'


def _classify_prepare_failure(src):
    if src is None:
        return 'decode_failed', '画像データを読み込めませんでした'
    if len(src) > 8 * 1024 * 1024:
        return 'image_too_large', '画像ファイルサイズ（8MB）を超えています'
    # Never mutate process-global PIL.Image.MAX_IMAGE_PIXELS across worker threads.
    if native_accel.available():
        dims = native_accel.probe_image(src)
        if dims is not None and dims[0] * dims[1] > MAX_AI_IMAGE_PIXELS:
            return 'image_too_large', f'画像の画素数（{dims[0]}x{dims[1]}）が上限（64MP）を超えています'
    try:
        from PIL import Image
        with Image.open(io.BytesIO(src)) as im:
            if im.width * im.height > MAX_AI_IMAGE_PIXELS:
                return 'image_too_large', f'画像の画素数（{im.width}x{im.height}）が上限（64MP）を超えています'
    except Exception as error:
        if type(error).__name__ in ('DecompressionBombError', 'DecompressionBombWarning'):
            return 'image_too_large', '画像の画素数が上限（64MP）を超えています'
    return 'decode_failed', '画像のデコードに失敗しました（破損または非対応形式）'


CURRENT_VECTOR_STORE_USER_VERSION = 1

class VectorStore:
    def __init__(self,path,profile=DEFAULT_PROFILE,*,writer_fence=None):
        self.path=Path(path)
        self.profile=profile
        self.dimension=profile.dimension
        self.writer_fence=writer_fence
        self._scoring=threading.local()
        if self.path.exists() and self.path.stat().st_size > 0:
            with closing(sqlite3.connect(self.path, timeout=5)) as check_db:
                ver = check_db.execute('PRAGMA user_version').fetchone()[0]
                supported=CURRENT_VECTOR_STORE_USER_VERSION
                # Historical in-catalog vector tables share the catalog's version;
                # Standalone v1 adds direct-audio tables; legacy stores stay v0.
                if ver in (1,2,3):
                    tables={row[0] for row in check_db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if {'production_marker','items','item_locations','library_roots','shelves','item_shelves','root_shelves'}<=tables and (ver==1 or 'registered_root_preferences' in tables):supported=ver
                if ver > supported:
                    raise AIUnavailable(f'Unsupported vector store user_version {ver} > {supported}; please update Aredoko.')
        with self.connect() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS ai_profile(value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS ai_vectors(item_id INTEGER NOT NULL, revision TEXT NOT NULL,
                    modality TEXT NOT NULL, vector BLOB NOT NULL, PRIMARY KEY(item_id,modality));
                CREATE TABLE IF NOT EXISTS ai_proposal_vectors(item_id INTEGER PRIMARY KEY,batch_id INTEGER NOT NULL,
                    source_revision TEXT NOT NULL,signature TEXT NOT NULL,vector BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS ai_video_frames(item_id INTEGER NOT NULL, revision TEXT NOT NULL,
                    at_ms INTEGER NOT NULL CHECK(at_ms>=0 AND at_ms<=86400000), vector BLOB NOT NULL,
                    PRIMARY KEY(item_id,at_ms));
                CREATE TABLE IF NOT EXISTS ai_source_contracts(item_id INTEGER PRIMARY KEY,
                    revision TEXT NOT NULL, contract TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS ai_skipped_items(
                    item_id INTEGER NOT NULL,
                    scope_kind TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    skipped_at TEXT NOT NULL,
                    PRIMARY KEY(item_id,scope_kind));
                CREATE TABLE IF NOT EXISTS ai_state(id INTEGER PRIMARY KEY CHECK(id=1), json TEXT NOT NULL);
            ''')
            db.executescript(PAGE_VECTOR_SCHEMA)
            db.executescript(AUDIO_SEGMENT_SCHEMA)
            db.executescript(AUDIO_ACOUSTIC_SCHEMA)
            profile=db.execute('SELECT value FROM ai_profile').fetchone()
            if profile and profile[0]!=self.profile.key: raise AIUnavailable('Vector profile mismatch')
            if not profile: db.execute('INSERT INTO ai_profile VALUES(?)',(self.profile.key,))
        state=self.state()
        if state.get('state') in ('running','cancelling'):
            self.save_state({**state,'state':'interrupted','error':'索引作成が中断されました。再実行で保存済み分から続けられます。'})
    @contextmanager
    def scoring_reads(self):
        # Page/audio rankers use connect() too. Share only on the query thread,
        # leaving the data_version monitor and concurrent writers independent.
        with self.connect() as db:
            self._scoring.db=db
            try:yield db
            finally:del self._scoring.db

    @contextmanager
    def connect(self):
        shared=getattr(self._scoring,'db',None)
        if shared is not None:
            with shared:yield shared
            return
        db=sqlite3.connect(self.path,timeout=30)
        fenced=ConnectionWriteFence(self.writer_fence) if self.writer_fence is not None else None
        if fenced is not None:db.set_authorizer(fenced.authorize)
        try:
            with db:yield db
        finally:
            try:db.close()
            finally:
                if fenced is not None:fenced.close()
    def checkpoint(self):
        try:
            with self.connect() as db:
                db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        except Exception:
            pass
    def state(self):
        with self.connect() as db: row=db.execute('SELECT json FROM ai_state WHERE id=1').fetchone()
        return json.loads(row[0]) if row else {'state':'idle','processed':0,'total':0,'indexed':0,'skipped':0,'error':''}
    def save_state(self,state):
        with self.connect() as db: db.execute('INSERT OR REPLACE INTO ai_state VALUES(1,?)',(json.dumps(state,ensure_ascii=False),))
    def fresh_ids(self,rows):
        if not rows:return set()
        if len(rows)>ROW_BATCH_SIZE:raise ValueError('Freshness batch exceeds limit')
        eligible={row['id']:(revision(row),source_contract(row,self.profile)) for row in rows}
        with self.connect() as db:
            records=db.execute("SELECT v.item_id,v.revision,c.revision,c.contract FROM ai_vectors v "
                "LEFT JOIN ai_source_contracts c ON c.item_id=v.item_id WHERE v.modality='text' AND v.item_id IN ("+
                ','.join('?' for _ in eligible)+')',list(eligible)).fetchall()
        return {item_id for item_id,rev,source_rev,contract in records
                if eligible[item_id][0]==rev and (eligible[item_id][1] is None or
                   (source_rev==rev and contract==eligible[item_id][1]))}

    def fresh(self,item_id,rev,contract=None):
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM ai_vectors WHERE item_id=? AND revision=? AND modality='text'",(item_id,rev)).fetchone():return False
            return contract is None or db.execute('SELECT 1 FROM ai_source_contracts WHERE item_id=? AND revision=? AND contract=?',(item_id,rev,contract)).fetchone() is not None
    def fresh_row(self,row):
        return self.fresh(row['id'],revision(row),source_contract(row,self.profile))
    def text(self,row):
        return self._vector(row,'text')
    def texts(self,rows):
        if not rows:return {}
        if len(rows)>ROW_BATCH_SIZE:raise ValueError('Text vector batch exceeds limit')
        expected={row['id']:revision(row) for row in rows}
        with self.connect() as db:
            records=db.execute("SELECT item_id,revision,vector FROM ai_vectors WHERE modality='text' AND item_id IN ("+
                ','.join('?' for _ in expected)+')',list(expected)).fetchall()
        out={}
        for item_id,rev,blob in records:
            if expected.get(item_id)!=rev:continue
            try:
                vec=array('f');vec.frombytes(blob)
                if len(vec)!=self.dimension or any(not math.isfinite(x) for x in vec) or abs(sum(x*x for x in vec)-1)>1e-4:continue
                out[item_id]=normalized(vec,self.dimension)
            except (ValueError,TypeError):continue
        return out
    def put(self,item_id,rev,vectors,video_frames=None,*,source_contract=None):
        self.put_many([(item_id,rev,vectors,video_frames,source_contract)])
    def put_many(self,records,*,completed_ids=()):
        if not records:return
        prepared=[]
        for item_id,rev,vectors,video_frames,source_contract in records:
            # Validate every modality before replacing any previous revision atomically.
            if not vectors or any(mode not in self.profile.modalities for mode in vectors):
                raise ValueError('Unsupported vector modality')
            if source_contract is not None and (source_contract not in (IMAGE_SOURCE_CONTRACT,VIDEO_SOURCE_CONTRACT) or 'cover' not in self.profile.modalities):
                raise ValueError('Unsupported source preprocessing')
            packed={mode:array('f',normalized(vec,self.dimension)).tobytes() for mode,vec in vectors.items()}
            packed_frames=[]
            if video_frames:
                if 'cover' not in self.profile.modalities:
                    raise ValueError('Unsupported vector modality')
                for at_ms,vec in video_frames:
                    if type(at_ms) is not int or not 0<=at_ms<=86_400_000:
                        raise ValueError('Invalid video frame timestamp')
                    packed_frames.append((item_id,rev,at_ms,array('f',normalized(vec,self.dimension)).tobytes()))
            prepared.append((item_id,rev,packed,packed_frames,source_contract))
        ids=[entry[0] for entry in prepared]
        marks=','.join('?' for _ in ids)
        vector_rows=[(item_id,rev,mode,data) for item_id,rev,packed,_,_ in prepared for mode,data in packed.items()]
        frame_rows=[row for _,_,_,frames,_ in prepared for row in frames]
        contract_rows=[(item_id,rev,contract) for item_id,rev,_,_,contract in prepared if contract is not None]
        # A text-only fallback for a failed visual must retain its skip.
        clear_skip_ids=[item_id for item_id,_,_,_,contract in prepared
                        if contract is not None or item_id in completed_ids]
        with self.connect() as db:
            db.execute('DELETE FROM ai_vectors WHERE item_id IN ('+marks+')',ids)
            db.execute('DELETE FROM ai_video_frames WHERE item_id IN ('+marks+')',ids)
            db.execute('DELETE FROM ai_source_contracts WHERE item_id IN ('+marks+')',ids)
            if clear_skip_ids:
                c_marks=','.join('?' for _ in clear_skip_ids)
                db.execute("DELETE FROM ai_skipped_items WHERE scope_kind='item' AND item_id IN ("+c_marks+')',clear_skip_ids)
            db.executemany('INSERT INTO ai_vectors VALUES(?,?,?,?)',vector_rows)
            if frame_rows:
                db.executemany('INSERT INTO ai_video_frames VALUES(?,?,?,?)',frame_rows)
            if contract_rows:
                db.executemany('INSERT INTO ai_source_contracts VALUES(?,?,?)',contract_rows)
    def record_skips(self,records):
        if not records:return
        with self.connect() as db:
            for offset in range(0,len(records),ROW_BATCH_SIZE):
                batch=records[offset:offset+ROW_BATCH_SIZE]
                db.executemany(
                    'INSERT OR REPLACE INTO ai_skipped_items(item_id,scope_kind,revision,reason_code,detail,skipped_at) VALUES(?,?,?,?,?,?)',
                    batch)
    def clear_skips(self,item_ids=None,*,scope_kind=None,reason_code=None):
        clauses=[];params=[]
        if scope_kind is not None:
            clauses.append('scope_kind=?');params.append(scope_kind)
        if reason_code:
            clauses.append('reason_code=?');params.append(reason_code)
        total_deleted=0
        with self.connect() as db:
            if item_ids is None:
                where=(' WHERE '+' AND '.join(clauses)) if clauses else ''
                cur=db.execute('DELETE FROM ai_skipped_items'+where,params)
                return cur.rowcount or 0
            if not item_ids:return 0
            for offset in range(0,len(item_ids),ROW_BATCH_SIZE):
                batch=item_ids[offset:offset+ROW_BATCH_SIZE]
                all_clauses=[*clauses,'item_id IN ('+','.join('?' for _ in batch)+')']
                cur=db.execute('DELETE FROM ai_skipped_items WHERE '+' AND '.join(all_clauses),[*params,*batch])
                total_deleted+=cur.rowcount or 0
        return total_deleted
    def skipped_ids_for_rows(self,rows,scope_kind='item',retry_reason=None):
        if not rows or retry_reason=='':return set()
        # Busy timeouts are transient on normal builds. An explicit retry
        # selects only the requested reason, including for book pages.
        retry_code='busy_timeout' if retry_reason is None else retry_reason
        expected={row['id']:revision(row) for row in rows}
        ids=list(expected)
        out=set()
        with self.connect() as db:
            for offset in range(0,len(ids),ROW_BATCH_SIZE):
                batch=ids[offset:offset+ROW_BATCH_SIZE]
                rows_db=db.execute(
                    "SELECT item_id,revision,reason_code FROM ai_skipped_items WHERE scope_kind=? AND item_id IN ("
                    +','.join('?' for _ in batch)+')',[scope_kind,*batch]).fetchall()
                for iid,rev,rc in rows_db:
                    if expected.get(iid)==rev and rc!=retry_code:
                        out.add(iid)
        return out
    def cover(self,row):
        """Current-profile, current-revision origin; never infer or read media."""
        return self._vector(row,'cover')
    def video_frames(self,row):
        """Current-profile, current-revision video frames [(at_ms, vector), ...]."""
        with self.connect() as db:
            records=db.execute("SELECT at_ms,vector FROM ai_video_frames WHERE item_id=? AND revision=? ORDER BY at_ms",
                               (row['id'],revision(row))).fetchall()
        frames=[]
        for at_ms,data in records:
            if not (isinstance(at_ms,int) and 0<=at_ms<=86_400_000):continue
            try:
                vec=array('f');vec.frombytes(data)
                if len(vec)!=self.dimension or any(not math.isfinite(x) for x in vec) or abs(sum(x*x for x in vec)-1)>1e-4:continue
                frames.append((at_ms,normalized(vec,self.dimension)))
            except (ValueError,TypeError):continue
        if not frames:
            cover=self.cover(row)
            if cover is not None:
                frames=[(0,cover)]
        return frames
    def _vector(self,row,modality):
        with self.connect() as db:
            record=db.execute("SELECT vector FROM ai_vectors WHERE item_id=? AND revision=? AND modality=?",
                              (row['id'],revision(row),modality)).fetchone()
        if record is None:return None
        try:
            vec=array('f');vec.frombytes(record[0])
            if len(vec)!=self.dimension or any(not math.isfinite(x) for x in vec) or abs(sum(x*x for x in vec)-1)>1e-4:return None
            return normalized(vec,self.dimension)
        except (ValueError,TypeError):return None
    def rank_with_content(self,rows,query,source="all",ranking="max",page_scores=None,audio_scores=None):
        if ranking not in POLICIES:raise ValueError('Unknown ranking policy')
        scores,video_hits,page_hits,audio_hits=self.scores_with_content(rows,query,source,page_scores,audio_scores=audio_scores)
        # Keep the whole-pool oracle available; streaming callers fuse only once.
        return fuse_modalities(scores,ranking),video_hits,page_hits
    def _vector_scores(self,db,eligible,video_ids,query,source,query_frames,origin_hits,check=None):
        if query_frames is not None and len(query_frames)>0:
            active_frames=[(ms,normalized(v,self.dimension)) for ms,v in query_frames]
            is_multi=True
        else:
            active_frames=[(0,normalized(query,self.dimension))]
            is_multi=False
        scores={}
        video_hits={}
        # Read only candidate IDs; unrelated persisted vectors need not be scanned.
        ids=list(eligible)
        dim=self.dimension
        expect_bytes=dim*4
        use_native=native_accel.available()
        single_meta=[];single_chunks=[]
        multi_meta=[];multi_chunks=[]
        vf_meta=[];vf_chunks=[]
        def flush(meta,chunks):
            if not meta:return
            if check is not None:check()
            frames=active_frames[:1] if meta is single_meta else active_frames
            values,best,valid=native_accel.score_f32_batch(
                [v for _,v in frames],b''.join(chunks),len(meta),dim,normalize_vec=False)
            for idx,(item_id,key) in enumerate(meta):
                if not valid[idx]:continue
                score=values[idx]
                if meta is vf_meta:
                    prev=scores.get(item_id,{}).get('cover')
                    if prev is not None and (score<prev or score==prev and item_id in video_hits):continue
                    video_hits[item_id]=key
                    key='cover'
                elif key=='cover' and item_id in video_hits:
                    # Frames may have filled their buffer before this cover.
                    if score<=scores[item_id]['cover']:continue
                    del video_hits[item_id]
                scores.setdefault(item_id,{})[key]=score
                if origin_hits is not None and key=='cover':origin_hits[item_id]=frames[best[idx]][0]
            meta.clear();chunks.clear()

        for offset in range(0,len(ids),ROW_BATCH_SIZE):
            if check is not None:check()
            batch=ids[offset:offset+ROW_BATCH_SIZE]
            marks=','.join('?' for _ in batch)
            if source!='all':
                sql='SELECT item_id,revision,modality,vector FROM ai_vectors WHERE item_id IN ('+marks+') AND modality=?'
                qparams=batch+[source]
            else:
                sql='SELECT item_id,revision,modality,vector FROM ai_vectors WHERE item_id IN ('+marks+')'
                qparams=batch
            for item_id,rev,mode,data in db.execute(sql,qparams):
                if mode not in self.profile.modalities or eligible.get(item_id)!=rev: continue
                if use_native:
                    if not isinstance(data,(bytes,bytearray,memoryview)) or len(data)!=expect_bytes:continue
                    raw=bytes(data)
                    if is_multi and mode=='cover':
                        multi_meta.append((item_id,mode));multi_chunks.append(raw)
                        if len(multi_meta)==VECTOR_BATCH_SIZE:flush(multi_meta,multi_chunks)
                    else:
                        single_meta.append((item_id,mode));single_chunks.append(raw)
                        if len(single_meta)==VECTOR_BATCH_SIZE:flush(single_meta,single_chunks)
                    continue
                try:
                    vec=array('f');vec.frombytes(data)
                except (ValueError,TypeError):continue
                if len(vec)!=dim: continue
                sq=sum(map(operator.mul,vec,vec))
                if not math.isfinite(sq) or abs(sq-1)>1e-4: continue
                if is_multi and mode=='cover':
                    best_score=None;best_orig_ms=0
                    for orig_ms,orig_vec in active_frames:
                        s=sum(map(operator.mul,orig_vec,vec))
                        if best_score is None or s>best_score:
                            best_score=s;best_orig_ms=orig_ms
                    scores.setdefault(item_id,{})[mode]=best_score
                    if origin_hits is not None:origin_hits[item_id]=best_orig_ms
                else:
                    score=sum(map(operator.mul,active_frames[0][1],vec))
                    scores.setdefault(item_id,{})[mode]=score
                    if origin_hits is not None and mode=='cover':origin_hits[item_id]=active_frames[0][0]
            if video_ids and source in ('all','cover') and 'cover' in self.profile.modalities:
                vbatch=[iid for iid in batch if iid in video_ids]
                if vbatch:
                    vsql='SELECT item_id,revision,at_ms,vector FROM ai_video_frames WHERE item_id IN ('+','.join('?' for _ in vbatch)+') ORDER BY item_id,at_ms'
                    for item_id,rev,at_ms,data in db.execute(vsql,vbatch):
                        if eligible.get(item_id)!=rev:continue
                        if not (isinstance(at_ms,int) and 0<=at_ms<=86_400_000):continue
                        if use_native:
                            if not isinstance(data,(bytes,bytearray,memoryview)) or len(data)!=expect_bytes:continue
                            vf_meta.append((item_id,at_ms));vf_chunks.append(bytes(data))
                            if len(vf_meta)==VECTOR_BATCH_SIZE:flush(vf_meta,vf_chunks)
                            continue
                        try:
                            vec=array('f');vec.frombytes(data)
                        except (ValueError,TypeError):continue
                        if len(vec)!=dim: continue
                        sq=sum(map(operator.mul,vec,vec))
                        if not math.isfinite(sq) or abs(sq-1)>1e-4: continue
                        if is_multi:
                            for orig_ms,orig_vec in active_frames:
                                score=sum(map(operator.mul,orig_vec,vec))
                                prev=scores.get(item_id,{}).get('cover')
                                if prev is None or score>prev or (score==prev and item_id not in video_hits):
                                    scores.setdefault(item_id,{})['cover']=score
                                    video_hits[item_id]=at_ms
                                    if origin_hits is not None:origin_hits[item_id]=orig_ms
                        else:
                            score=sum(map(operator.mul,active_frames[0][1],vec))
                            prev=scores.get(item_id,{}).get('cover')
                            if prev is None or score>prev or (score==prev and item_id not in video_hits):
                                scores.setdefault(item_id,{})['cover']=score
                                video_hits[item_id]=at_ms
                                if origin_hits is not None:origin_hits[item_id]=active_frames[0][0]
        flush(single_meta,single_chunks)
        flush(multi_meta,multi_chunks)
        flush(vf_meta,vf_chunks)
        for vid in video_ids:
            if vid in scores and 'cover' in scores[vid] and vid not in video_hits:
                video_hits[vid]=0
        return scores,video_hits

    def scoring_batches(self,batches,query,source,check,*,query_frames=None):
        # Group bounded SQL pages for the native call, then hand the original
        # 256-row pages back to evidence merging and the ranking spool.
        count=VECTOR_BATCH_SIZE//ROW_BATCH_SIZE if native_accel.available() else 1
        db=self._scoring.db
        while group:=list(islice(batches,count)):
            if callable(query):query=query()
            revisions={row['id']:revision(row) for rows in group for row in rows}
            videos={row['id'] for rows in group for row in rows if row['kind']=='video'}
            origins={} if query_frames else None
            scores,hits=self._vector_scores(db,revisions,videos,query,source,query_frames,origins,check)
            for rows in group:
                check()
                eligible={row['id']:revisions[row['id']] for row in rows}
                page=({i:scores[i] for i in eligible if i in scores},{i:hits[i] for i in eligible if i in hits})
                yield rows,eligible,query,page,origins

    def scores_with_content(self,rows,query,source="all",page_scores=None,*,query_frames=None,origin_hits=None,audio_scores=None,revisions=None,page_origin_hits=None,vector_scores=None):
        """Raw modality scores with exactly the existing normalization/dot order."""
        eligible=revisions if revisions is not None else {row['id']:revision(row) for row in rows}
        if vector_scores is None:
            videos={row['id'] for row in rows if row.get('kind')=='video'}
            with self.connect() as db:
                vector_scores=self._vector_scores(db,eligible,videos,query,source,query_frames,origin_hits)
        scores,video_hits=vector_scores
        page_hits={}
        if source in ('all','cover') and 'cover' in self.profile.modalities:
            for item_id,(score,evidence) in (page_scores or {}).items():
                if item_id in eligible and score>=scores.get(item_id,{}).get('cover',-2):
                    scores.setdefault(item_id,{})['cover']=score
                    page_hits[item_id]=evidence
                    video_hits.pop(item_id,None)
                    if origin_hits is not None and page_origin_hits is not None and item_id in page_origin_hits:
                        origin_hits[item_id]=page_origin_hits[item_id]
        audio_hits={}
        if source in ('all','text') and audio_scores:
            for item_id,(score,evidence) in audio_scores.items():
                if item_id in eligible:
                    prev=scores.get(item_id,{}).get('text')
                    if prev is None or score>=prev:
                        scores.setdefault(item_id,{})['text']=score
                        audio_hits[item_id]=evidence
        return scores,video_hits,page_hits,audio_hits
    def rank_with_evidence(self,rows,query,source="all",ranking="max"):
        ranked,video_hits,_=self.rank_with_content(rows,query,source,ranking)
        return ranked,video_hits
    def rank(self,rows,query,source="all",ranking="max"):
        ranked,_=self.rank_with_evidence(rows,query,source,ranking)
        return ranked

class AISearch:
    def __init__(self,catalog,encoder,store_path=None,ranking='mean-rrf'):
        if ranking not in POLICIES:raise ValueError('Unknown ranking policy')
        self.ranking=ranking
        self.catalog,self.encoder=catalog,encoder
        self.profile=getattr(encoder,'profile',DEFAULT_PROFILE)
        self.pending_tags=PendingTagVectors(self)
        self.store=VectorStore(store_path or self.profile.store_path(catalog.path),self.profile,writer_fence=getattr(catalog,'writer_fence',None))
        self.previews=PreviewReader(catalog,max_slots=12)
        self.pages=PageVectors(self)
        self.audio_speech=AudioSpeechVectors(self)
        self.audio_acoustics=AudioAcousticVectors(self)
        # A scan follow-up captures/observes its exact worker under this guard
        # while calling start/status/cancel, which share the same lock.
        self.guard=threading.RLock()
        self.cancel=threading.Event()
        self.worker=None
        self.inference_group=InferenceOwnership() if callable(getattr(encoder,'release',None)) else None
        self.inference=self.inference_group.for_encoder(encoder) if self.inference_group is not None else threading.Lock()
        self._closed=False
        self.search_requests=SearchRequests()
        self.continuation=IndexContinuation(self,MAX_ITEMS)
        self._last_activity=time.monotonic()
        self._idle_seconds=0
        self._index_pause_ms=0
        self._index_mode='normal'
        self._index_mode_explicit=False
        self._idle_stop=threading.Event()
        self._idle_wake=threading.Event()
        self._idle_thread=None
        self.logs_dir=None
        self.data_dir=None

    def _log_skip(self,row,scope_kind,reason_code,detail):
        if not self.logs_dir:
            return
        try:
            append_ai_index_log(
                self.logs_dir,
                f"[{scope_kind}] reason={reason_code} id={row.get('id')} kind={row.get('kind','')} title={row.get('title','')!r} path={row.get('relative_path','')!r} detail={detail}",
                data_dir=self.data_dir,
            )
        except Exception:
            pass

    def configure(self,idle_release_seconds=0,index_pause_ms=0,index_mode=None):
        """Runtime resource policy, independent of vector-space identity."""
        if type(idle_release_seconds) is not int or not 0<=idle_release_seconds<=3600:
            raise ValueError('Idle release must be 0..3600 seconds')
        if type(index_pause_ms) is not int or not 0<=index_pause_ms<=2000:
            raise ValueError('Index pause must be 0..2000 milliseconds')
        if index_mode is not None and (type(index_mode) is not str or index_mode not in ('normal','turbo')):
            raise ValueError('Index mode must be normal or turbo')
        with self.guard:
            if self._closed: raise AIUnavailable('AI is closing')
            self._idle_seconds=idle_release_seconds
            self._index_pause_ms=index_pause_ms
            if index_mode is not None:
                self._index_mode=index_mode
                self._index_mode_explicit=True
            if idle_release_seconds and self._idle_thread is None:
                self._idle_thread=threading.Thread(target=self._idle_loop,name='aredoko-ai-idle',daemon=True)
                self._idle_thread.start()
            self._idle_wake.set()
        return self.resource_policy()

    def resource_policy(self):
        policy={'idle_release_seconds':self._idle_seconds,'index_pause_ms':self._index_pause_ms}
        if self._index_mode_explicit:policy['index_mode']=self._index_mode
        return policy

    def _idle_loop(self):
        """Cancelable monotonic timer; release() shares the inference guard."""
        while not self._idle_stop.is_set():
            self._idle_wake.wait(timeout=0.2)
            self._idle_wake.clear()
            if self._idle_stop.is_set() or not self._idle_seconds:
                continue
            if not bool(getattr(self.encoder,'resident',False)):
                continue
            if time.monotonic()-self._last_activity < self._idle_seconds:
                continue
            try:
                self._release(if_idle=True)
            except (AIBusy,AIUnavailable):
                # The next tick checks again. Never interrupt a live query/job.
                continue

    def _scope(self,value):
        if value is None:return None  # Existing unscoped API behavior.
        scope=validate_scope(value)
        roots=scope['root_ids']
        if roots:
            with self.catalog.connect() as db:
                count=db.execute('SELECT count(*) FROM library_roots WHERE enabled=1 AND id IN ('+
                    ','.join('?' for _ in roots)+')',roots).fetchone()[0]
            if count!=len(roots):raise ValueError('Unknown registered root')
        return scope

    def _row_query_parts(self,kind='',view='all',scope=None):
        parse_kinds(kind)
        if view not in ('all','favorites','unreviewed','shelf'):
            raise ValueError('Invalid filter')
        scope=self._scope(scope)
        scoped_where,values=scope_clause(scope)
        where=["l.status='present'",'r.enabled=1',*scoped_where]
        clauses,parameters=kind_clause(kind);where.extend(clauses);values.extend(parameters)
        where.extend({'favorites':['i.favorite=1'],'unreviewed':['i.reviewed=0'],'shelf':["i.shelf<>''"],'all':[]}[view])
        # Choose join driver dynamically via a bounded covering-index probe:
        # large or multi-root scopes use the ID-keyset driver (avoiding repeated
        # temp B-tree sorts per 256-row page); small single roots use plain JOIN
        # so SQLite's planner drives from the single root without a full ID scan.
        roots=scope['root_ids'] if scope is not None else None
        if roots is not None and len(roots)==1:
            with self.catalog.connect() as db:
                large_root=db.execute(
                    "SELECT 1 FROM library_locations WHERE root_id=? AND status='present' LIMIT 1 OFFSET ?",
                    (roots[0],_SINGLE_ROOT_KEYSET_THRESHOLD)).fetchone() is not None
            if large_root:
                join=(self.catalog.JOIN+'JOIN library_roots r ON r.id=l.root_id ').replace(' JOIN ',' CROSS JOIN ')
            else:
                join=self.catalog.JOIN+'JOIN library_roots r ON r.id=l.root_id '
        else:
            join=(self.catalog.JOIN+'JOIN library_roots r ON r.id=l.root_id ').replace(' JOIN ',' CROSS JOIN ')
        return scope,join,' AND '.join(where),values

    def _iter_rows(self,kind='',view='all',limit=MAX_ITEMS,scope=None,*,all_candidates=False,check=None):
        if type(limit) is not int or not 1<=limit<=MAX_ITEMS:
            raise ValueError('Invalid candidate limit')
        scope,join,where_sql,values=self._row_query_parts(kind,view,scope)
        # New records cannot lengthen a running enumeration indefinitely.
        with self.catalog.connect() as db:
            upper=db.execute('SELECT COALESCE(MAX(id),0) FROM items').fetchone()[0]
        excludes_cache={}
        last=0;yielded=0
        while last<upper and (all_candidates or yielded<limit):
            if check is not None:check()
            with self.catalog.connect() as db:
                rows=db.execute('SELECT '+self.catalog.FIELDS+',r.excludes_json'+join+'WHERE '+where_sql+
                    ' AND i.id>? AND i.id<=? ORDER BY i.id LIMIT ?',
                    values+[last,upper,ROW_BATCH_SIZE]).fetchall()
            if not rows:break
            last=rows[-1]['id']
            # Exclusions do not consume eligible coverage, even before a rescan.
            for row in rows:
                ex_json=row['excludes_json']
                ex=excludes_cache.get(ex_json)
                if ex is None:
                    ex=tuple(json.loads(ex_json))
                    excludes_cache[ex_json]=ex
                if _excluded(row['relative_path'],ex):continue
                yield self.catalog.item(row);yielded+=1
                if not all_candidates and yielded>=limit:break

    def _count_candidates(self,limit=MAX_ITEMS,scope=None):
        _,join,where_sql,values=self._row_query_parts(scope=scope)
        from production import _exclude_matcher
        excludes_cache={}
        total=0;last_included=0
        with self.catalog.connect() as db:
            upper=db.execute('SELECT COALESCE(MAX(id),0) FROM items').fetchone()[0]
            last=0
            while last<upper and total<limit:
                rows=db.execute('SELECT i.id,l.relative_path,r.excludes_json'+join+'WHERE '+where_sql+
                    ' AND i.id>? AND i.id<=? ORDER BY i.id LIMIT ?',
                    values+[last,upper,1024]).fetchall()
                if not rows:break
                last=rows[-1]['id']
                for row in rows:
                    ex_json=row['excludes_json']
                    if ex_json not in excludes_cache:
                        excludes_cache[ex_json]=None if ex_json=='[]' else _exclude_matcher(tuple(json.loads(ex_json)))
                    matcher=excludes_cache[ex_json]
                    if matcher is not None and matcher(row['relative_path']):continue
                    total+=1;last_included=row['id']
                    if total>=limit:break
        return total,last_included

    def _iter_id_batches(self,limit=MAX_ITEMS,scope=None,*,upper_id=None):
        _,join,where_sql,values=self._row_query_parts(scope=scope)
        if upper_id is None:
            with self.catalog.connect() as db:
                upper_id=db.execute('SELECT COALESCE(MAX(id),0) FROM items').fetchone()[0]
        excludes_cache={}
        last=0;yielded=0
        while last<upper_id and yielded<limit:
            with self.catalog.connect() as db:
                rows=db.execute('SELECT i.id,l.relative_path,r.excludes_json'+join+'WHERE '+where_sql+
                    ' AND i.id>? AND i.id<=? ORDER BY i.id LIMIT ?',
                    values+[last,upper_id,ROW_BATCH_SIZE]).fetchall()
            if not rows:break
            last=rows[-1]['id']
            batch=[]
            for row in rows:
                ex_json=row['excludes_json']
                ex=excludes_cache.get(ex_json)
                if ex is None:
                    ex=tuple(json.loads(ex_json))
                    excludes_cache[ex_json]=ex
                if _excluded(row['relative_path'],ex):continue
                batch.append(row['id']);yielded+=1
                if yielded>=limit:break
            if batch:yield batch
    def _rows(self,kind='',view='all',limit=MAX_ITEMS):
        # Legacy bounded metadata helper; full searches use _search_batches.
        return list(self._iter_rows(kind,view,limit))
    def _current_rows(self,ids,scope=None):
        if not ids:return {}
        if len(ids)>ROW_BATCH_SIZE:raise ValueError('Metadata batch exceeds limit')
        scoped_where,values=scope_clause(scope)
        clause=" AND "+" AND ".join(scoped_where) if scoped_where else ''
        join=self.catalog.JOIN.replace(' JOIN ',' CROSS JOIN ')+'JOIN library_roots r ON r.id=l.root_id'
        with self.catalog.connect() as db:
            rows=db.execute('SELECT '+self.catalog.FIELDS+',r.excludes_json'+join+' WHERE i.id IN ('+
                ','.join('?' for _ in ids)+") AND l.status='present' AND r.enabled=1"+clause,ids+values).fetchall()
        return {row['id']:self.catalog.item(row) for row in rows
                if not _excluded(row['relative_path'],tuple(json.loads(row['excludes_json'])))}
    def _search_batches(self,kind,view,scope,check,allowed=None,exclude_id=None):
        batch=[]
        for row in self._iter_rows(kind,view,limit=MAX_ITEMS,scope=scope,all_candidates=True,check=check):
            if row['id']==exclude_id or allowed is not None and row['kind'] not in allowed:continue
            batch.append(row)
            if len(batch)==ROW_BATCH_SIZE:
                yield batch
                batch=[]
        if batch:yield batch

    @contextmanager
    def _search_workspace(self,scope,cancelled=None):
        """Optimistic change detection, not an atomic snapshot of several DBs.

        Keep the same monitor connections: data_version is connection-relative.
        The reader monitor also checks annotation and catalog generations.
        """
        with self.catalog.search_monitor() as catalog_version,self.store.connect() as vector_db:
            in_catalog=self.store.path==self.catalog.path
            def versions():
                return catalog_version(),None if in_catalog else vector_db.execute('PRAGMA data_version').fetchone()[0]
            with self.catalog._guard:
                version=versions();profile=self.profile.key
            def interrupted():return self._closed or cancelled is not None and cancelled()
            def check():
                if cancelled is not None and cancelled():raise SearchCancelled('Search cancelled')
                if self._closed:raise AIUnavailable('AI is closing')
                if self.catalog.scan_state()['state'] in ('running','cancelling'):
                    raise AIBusy('フォルダのスキャン完了後に検索してください。')
                if profile!=self.profile.key or version!=versions():
                    raise AIBusy('検索対象または索引が更新されました。もう一度検索してください。')
                self._scope(scope)
            check()
            try:
                with self.store.scoring_reads(), ScoreSpool(cancelled=interrupted) as spool:
                    yield spool,check
            except SearchCancelled as error:
                if self._closed:raise AIUnavailable('AI is closing') from error
                raise
            except (ScoreSpoolError,OSError) as error:
                raise AIUnavailable('検索用の作業領域を使用できません。空き容量を確認して再検索してください。') from error

    def _search_page_rows(self,spool,selected,scope,check):
        ids=[item for item,_ in selected['ranked']]
        evidence=spool.evidence(ids)
        current=self._current_rows(ids,scope)
        if any(item not in current or revision(current[item])!=evidence[item]['revision'] for item in ids):
            raise AIBusy('検索対象が更新されました。もう一度検索してください。')
        # Page evidence was checked per batch; recheck returned pages against
        # physical changes that do not write the catalog during later batches.
        for item in ids:
            match=evidence[item].get('ai_page_match')
            if match is not None:
                try:
                    source=self.pages.index.previews.tag_source(item)
                except (PreviewUnavailable,OSError) as error:
                    raise AIBusy('一致ページの元ファイルを確認できません。もう一度検索してください。') from error
                if source['revision']!=match['source_revision']:
                    raise AIBusy('一致ページの元ファイルが更新されました。もう一度検索してください。')
        check()
        return current,evidence

    def coverage(self,scope=None,limit=MAX_ITEMS):
        """CPU-only, refreshable counts. Retains at most one 256-row batch."""
        if type(limit) is not int or not 1<=limit<=MAX_ITEMS:raise ValueError('Invalid index limit')
        with self.guard:
            if self._closed:raise AIUnavailable('AI is closing')
            indexing_active=bool(self.worker and self.worker.is_alive())
        scope,join,where_sql,values=self._row_query_parts(scope=scope)
        if self.catalog.scan_state()['state'] in ('running','cancelling'):
            raise AIBusy('フォルダのスキャン完了後に確認してください。')
        from production import _exclude_matcher
        excludes_cache={}
        want_all_pages=bool(scope and scope.get('book_pages')=='all_pages' and 'cover' in self.profile.modalities)
        total=targeted=fresh=skipped_total=0;batch=[]
        book_target=book_pages_ready=book_pages_skipped=0;book_batch=[]
        with self.catalog.connect() as cat_db, self.store.connect() as vec_db:
            upper=cat_db.execute('SELECT COALESCE(MAX(id),0) FROM items').fetchone()[0]
            has_vectors=indexing_active or vec_db.execute("SELECT 1 FROM ai_vectors WHERE modality='text' LIMIT 1").fetchone() is not None
            has_skips=vec_db.execute('SELECT 1 FROM ai_skipped_items LIMIT 1').fetchone() is not None
            has_pending=bool(
                cat_db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_proposal_batches'").fetchone()
                and cat_db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_proposals'").fetchone()
                and cat_db.execute("SELECT 1 FROM tag_proposals WHERE state='pending' LIMIT 1").fetchone()
            )
            has_page_heads=bool(want_all_pages and cat_db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='page_heads'").fetchone())
            has_page_vectors=bool(want_all_pages and (indexing_active or vec_db.execute('SELECT 1 FROM ai_page_vectors LIMIT 1').fetchone()))
            def flush(rows_batch):
                nonlocal fresh, skipped_total
                if not rows_batch:return
                eligible={r['id']:(revision(r),source_contract(r,self.profile)) for r in rows_batch}
                regular=set()
                if has_vectors:
                    records=vec_db.execute(
                        "SELECT v.item_id,v.revision,c.revision,c.contract FROM ai_vectors v "
                        "LEFT JOIN ai_source_contracts c ON c.item_id=v.item_id WHERE v.modality='text' AND v.item_id IN ("
                        +','.join('?' for _ in eligible)+')',list(eligible)).fetchall()
                    regular={item_id for item_id,rev,source_rev,contract in records
                             if eligible[item_id][0]==rev and (eligible[item_id][1] is None or
                                (source_rev==rev and contract==eligible[item_id][1]))}
                    if has_pending and regular:
                        pending=self.pending_tags.snapshots([r['id'] for r in rows_batch])
                        ready_ids=(regular-set(pending)) | (regular & self.pending_tags.ready_ids(pending))
                    else:
                        ready_ids=regular
                    fresh+=len(ready_ids)
                unready_ids=[r['id'] for r in rows_batch if r['id'] not in regular]
                if has_skips and unready_ids:
                    skip_rows=vec_db.execute(
                        "SELECT item_id,revision,reason_code FROM ai_skipped_items WHERE scope_kind='item' AND item_id IN ("
                        +','.join('?' for _ in unready_ids)+')',unready_ids).fetchall()
                    for item_id,rev,rc in skip_rows:
                        if eligible[item_id][0]==rev and rc!='busy_timeout':
                            skipped_total+=1
                if want_all_pages:
                    target_books=[r for r in rows_batch if r['kind'] in ('book','archive')]
                    if target_books:
                        flush_books(target_books)
                rows_batch.clear()
            def flush_books(book_rows):
                nonlocal book_pages_ready, book_pages_skipped
                if not book_rows:
                    return
                book_ids=[r['id'] for r in book_rows]
                rev_map={r['id']:revision(r) for r in book_rows}
                ready_books=set()
                if has_page_heads and has_page_vectors:
                    marks=','.join('?' for _ in book_ids)
                    head_rows=cat_db.execute(
                        'SELECT h.item_id,s.source_revision,s.page_count FROM page_heads h '
                        'JOIN page_snapshots s ON s.id=h.snapshot_id WHERE h.item_id IN ('+marks+')',
                        book_ids).fetchall()
                    expected_books={r[0]:(r[1],r[2]) for r in head_rows}
                    if expected_books:
                        v_marks=','.join('?' for _ in expected_books)
                        vec_rows=vec_db.execute(
                            'SELECT item_id,source_revision,COUNT(*) FROM ai_page_vectors '
                            'WHERE contract=? AND item_id IN ('+v_marks+') GROUP BY item_id,source_revision',
                            [PAGE_CONTRACT,*expected_books]).fetchall()
                        for item_id,rev,cnt in vec_rows:
                            exp=expected_books.get(item_id)
                            if exp is not None and exp[0]==rev and cnt>=exp[1]:
                                ready_books.add(item_id)
                        book_pages_ready+=len(ready_books)
                if has_skips:
                    unready_book_ids=[iid for iid in book_ids if iid not in ready_books]
                    if unready_book_ids:
                        b_marks=','.join('?' for _ in unready_book_ids)
                        bskip_rows=vec_db.execute(
                            "SELECT item_id,revision,reason_code FROM ai_skipped_items WHERE scope_kind='book_pages' AND item_id IN ("
                            +b_marks+')',unready_book_ids).fetchall()
                        for item_id,rev,rc in bskip_rows:
                            if rev_map.get(item_id)==rev and rc!='busy_timeout':
                                book_pages_skipped+=1
                book_rows.clear()
            last=0
            sql=('SELECT i.id,i.title,i.kind,i.tags,l.root_id,l.relative_path,l.size_bytes,l.mtime_ns,r.excludes_json'
                 +join+'WHERE '+where_sql+' AND i.id>? AND i.id<=? ORDER BY i.id LIMIT ?')
            while last<upper:
                rows=cat_db.execute(sql,values+[last,upper,1024]).fetchall()
                if not rows:break
                last=rows[-1]['id']
                for row in rows:
                    ex_json=row['excludes_json']
                    if ex_json not in excludes_cache:
                        excludes_cache[ex_json]=None if ex_json=='[]' else _exclude_matcher(tuple(json.loads(ex_json)))
                    matcher=excludes_cache[ex_json]
                    if matcher is not None and matcher(row['relative_path']):continue
                    total+=1
                    if targeted<limit:
                        targeted+=1
                        if want_all_pages and row['kind'] in ('book','archive'):
                            book_target+=1
                        if has_vectors or has_skips or want_all_pages:
                            raw_tags=row['tags']
                            batch.append({
                                'id':row['id'],'title':row['title'],'kind':row['kind'],
                                'tags':[] if raw_tags=='[]' else json.loads(raw_tags),
                                'root_id':row['root_id'],'relative_path':row['relative_path'],
                                'size_bytes':row['size_bytes'],'mtime_ns':row['mtime_ns'],
                            })
                            if len(batch)==ROW_BATCH_SIZE:
                                flush(batch)
            flush(batch)
        remaining_total=max(0,targeted-fresh-skipped_total)
        book_pages_remaining=max(0,book_target-book_pages_ready-book_pages_skipped)
        cov_status=('empty_scope' if targeted==0
                    else ('unindexed' if (fresh==0 and skipped_total==0)
                          else ('partially_indexed' if (remaining_total>0 or book_pages_remaining>0)
                                else 'ready')))
        return {'scope':scope,'candidate_total':total,'target_total':targeted,
                'fresh_total':fresh,'skipped_total':skipped_total,'remaining_total':remaining_total,
                'coverage_limit':MAX_ITEMS,'index_limit':limit,'refresh_required_on_change':True,
                'coverage_status':cov_status,
                'book_pages':'all_pages' if want_all_pages else 'cover_only',
                'book_target_total':book_target,
                'book_pages_ready_total':book_pages_ready,
                'book_pages_skipped_total':book_pages_skipped,
                'book_pages_remaining_total':book_pages_remaining}

    def skipped_report(self,*,reason='',limit=200,offset=0):
        with self.guard:
            if self._closed:raise AIUnavailable('AI is closing')
        if type(reason) is not str or len(reason)>64:
            raise ValueError('Invalid skip reason filter')
        if type(limit) is not int or not 1<=limit<=500 or type(offset) is not int or offset<0:
            raise ValueError('Invalid skipped paging')
        with self.store.connect() as db:
            stored=db.execute(
                'SELECT item_id,scope_kind,revision,reason_code,detail,skipped_at '
                'FROM ai_skipped_items ORDER BY skipped_at DESC, item_id DESC'
            ).fetchall()
        if not stored:
            return {'total':0,'by_reason':{},'items':[]}
        unique_ids=list(dict.fromkeys(r[0] for r in stored))
        current={}
        for pos in range(0,len(unique_ids),ROW_BATCH_SIZE):
            current.update(self._current_rows(unique_ids[pos:pos+ROW_BATCH_SIZE]))
        rev_cache={iid:revision(row) for iid,row in current.items()}
        by_reason={}
        matched=[]
        for iid,scope_kind,rev,rc,detail,skipped_at in stored:
            row=current.get(iid)
            if row is None or rev_cache.get(iid)!=rev:
                continue
            by_reason[rc]=by_reason.get(rc,0)+1
            if reason and rc!=reason:
                continue
            matched.append({
                'item_id':iid,'title':row['title'],'relative_path':row['relative_path'],
                'kind':row['kind'],'scope_kind':scope_kind,'reason_code':rc,
                'detail':detail,'skipped_at':skipped_at,
            })
        return {'total':sum(by_reason.values()),'filtered_total':len(matched),
                'by_reason':by_reason,'items':matched[offset:offset+limit]}

    def clear_skipped(self,*,reason='',scope_kind=None,scope=None):
        if scope_kind not in (None,'item','book_pages'):
            raise ValueError('Invalid skip scope kind')
        if type(reason) is not str or len(reason)>64:
            raise ValueError('Invalid skip reason filter')
        with self.guard:
            if self._closed:raise AIUnavailable('AI is closing')
            if self.worker and self.worker.is_alive():
                raise AIBusy('AI索引を作成中です。')
            with self.catalog._guard if scope is not None else nullcontext():
                ids=None
                if scope is not None:
                    # Apply current exclusions and both shelf filters to skipped IDs only.
                    scope=self._scope(scope)
                    ids=[]
                    with self.store.connect() as db:
                        cursor=db.execute('SELECT DISTINCT item_id FROM ai_skipped_items')
                        while batch:=cursor.fetchmany(ROW_BATCH_SIZE):
                            ids.extend(self._current_rows([r[0] for r in batch],scope))
                cleared=self.store.clear_skips(ids,scope_kind=scope_kind,reason_code=reason)
        return {'cleared':cleared}

    def status(self):
        with self.guard: state=self.store.state()
        resident=bool(getattr(self.encoder,'resident',False))
        available=bool(self.encoder.available)
        st=state.get('state','idle')
        if not available:
            status_code = 'model_missing'
        elif st in ('failed', 'error'):
            status_code = 'worker_failed'
        elif st in ('running', 'cancelling', 'interrupted', 'cancelled'):
            status_code = st
        else:
            status_code = 'ready'
        return {**public_state(state),'available':available,
                'status_code':status_code,
                'resident':resident,'worker_state':'loaded' if resident else 'unloaded',
                'device':getattr(self.encoder,'device','') if resident else '',
                'index_mode':self._index_mode,
                'limit':MAX_ITEMS,'model':self.profile.label,'model_id':self.profile.model_id,'profile':self.profile.key,
                'modalities':list(self.profile.modalities),'dimension':self.profile.dimension,'ranking':self.ranking,
                'telemetry':getattr(self.encoder,'telemetry',{}) if resident else {},
                'resource_policy':self.resource_policy(),
                'runtime_verification':runtime_verification_status(getattr(self.encoder,'python',None)) if available else {'state':'idle','files_done':0,'files_total':0,'bytes_done':0,'bytes_total':0,'elapsed_seconds':0.0,'slow':False,'error':''}}
    def start(self,limit=MAX_ITEMS,scope=None,retry_skipped_reason=None):
        status,_=self.start_owned(limit=limit,scope=scope,retry_skipped_reason=retry_skipped_reason)
        return status

    def start_owned(self,limit=MAX_ITEMS,scope=None,retry_skipped_reason=None):
        if retry_skipped_reason is not None and (type(retry_skipped_reason) is not str or len(retry_skipped_reason)>64):
            raise ValueError('Invalid retry reason')
        if type(limit) is not int or not 1<=limit<=MAX_ITEMS: raise ValueError('Invalid index limit')
        scope=self._scope(scope)
        if not self.encoder.available: raise AIUnavailable('AI環境が未導入です。setup-ai.ps1を実行してください。')
        with self.guard:
            if self._closed: raise AIUnavailable('AI is closing')
            if self.worker and self.worker.is_alive(): raise AIBusy('AI索引を作成中です。')
            if self.catalog.scan_state()['state'] in ('running','cancelling'): raise AIBusy('フォルダのスキャン完了後に実行してください。')
        total,upper_id=self._count_candidates(limit=limit,scope=scope)
        with self.guard:
            if self._closed: raise AIUnavailable('AI is closing')
            if self.worker and self.worker.is_alive(): raise AIBusy('AI索引を作成中です。')
            if self.catalog.scan_state()['state'] in ('running','cancelling'): raise AIBusy('フォルダのスキャン完了後に実行してください。')
            scope=self._scope(scope)
            self.cancel.clear()
            self.store.save_state({'state':'running','processed':0,'total':total,'indexed':0,'skipped':0,'reused':0,'error':'','scope':scope})
            options={'upper_id':upper_id,'limit':total}
            if retry_skipped_reason is not None:options['retry_skipped_reason']=retry_skipped_reason
            worker=threading.Thread(target=self._build,args=(None,scope),kwargs=options,daemon=True)
            self.worker=worker
            worker.start()
            return self.status(),worker
    def _build(self,ids,scope=None,initial_state=None,*,upper_id=0,limit=0,retry_skipped_reason=None):
        total_hint=len(ids) if ids is not None else (initial_state['total'] if initial_state is not None else limit)
        state=dict(initial_state) if initial_state is not None else {'state':'running','processed':0,'total':total_hint,'indexed':0,'skipped':0,'reused':0,'error':'','scope':scope}
        continuing=state.get('job')==CONTINUATION_JOB
        if continuing and state['continuation'].get('version')==1:
            state['_pins']={item:(rev,sig) for item,rev,sig in state['continuation']['entries']}
        def saved():return {k:v for k,v in state.items() if k!='_pins'}
        def save_progress():
            with self.guard:
                self.store.save_state({**saved(),'state':'cancelling' if self.cancel.is_set() else 'running'})
        io_pool=None
        try:
            with self.inference:
                if continuing and state['continuation'].get('version')==2:
                    batch_iter=self.continuation.iter_chunks(state['continuation'])
                elif ids is not None:
                    batch_iter=((None,ids[offset:offset+ROW_BATCH_SIZE]) for offset in range(0,len(ids),ROW_BATCH_SIZE))
                elif limit>0:
                    batch_iter=((None,batch) for batch in self._iter_id_batches(limit=limit,scope=scope,upper_id=upper_id))
                else:
                    batch_iter=()
                want_all_pages=bool(scope and scope.get('book_pages')=='all_pages' and 'cover' in self.profile.modalities)
                use_prepared_rgb=bool(getattr(self.encoder,'supports_prepared_rgb',False))
                use_fast_cover=getattr(self.previews.read_cover,'__func__',None) is PreviewReader.read_cover
                root_cache={}
                shelves=None
                for chunk_idx,batch in batch_iter:
                    if self.cancel.is_set():break
                    if continuing:
                        with self.catalog._guard:
                            if chunk_idx is not None:
                                self.continuation.check_chunk(state,chunk_idx,batch)
                            else:
                                self.continuation.check(state,batch)
                    rows=self._current_rows(batch,scope)
                    present_rows=[rows[i] for i in batch if i in rows]
                    if shelves is None and any(r.get('shelf_ids') for r in present_rows):
                        with self.catalog.connect() as db:
                            shelves=dict(db.execute('SELECT id,name FROM shelves'))
                    known_item_skips=self.store.skipped_ids_for_rows(present_rows,'item',retry_skipped_reason) if not continuing else set()
                    known_book_skips=self.store.skipped_ids_for_rows(present_rows,'book_pages',retry_skipped_reason) if want_all_pages and not continuing else set()
                    pending=self.pending_tags.snapshots(list(rows))
                    if hasattr(self.encoder,'encode_batch') and not self._index_pause_ms:
                        missing=len(batch)-len(present_rows)
                        state['skipped']+=missing
                        state['processed']+=missing
                        if not present_rows:
                            save_progress()
                            continue
                        fresh_set=self.store.fresh_ids(present_rows)
                        ready_rows=[
                            r for r in present_rows
                            if r['id'] in fresh_set
                            and r['id'] not in pending
                            and not (want_all_pages and r['kind'] in ('book','archive'))
                        ]
                        book_skip_only_rows=[
                            r for r in present_rows
                            if r['id'] in fresh_set
                            and r['id'] not in pending
                            and want_all_pages and r['kind'] in ('book','archive') and r['id'] in known_book_skips
                        ]
                        item_skip_only_rows=[
                            r for r in present_rows
                            if r['id'] not in fresh_set
                            and r['id'] in known_item_skips
                            and (not want_all_pages or r['kind'] not in ('book','archive') or r['id'] in known_book_skips)
                        ]
                        if ready_rows:
                            if continuing:
                                with self.catalog._guard:
                                    self.continuation.check(state,[r['id'] for r in ready_rows])
                                    ready_checked=self.continuation.ready_for_scope(ready_rows,{},scope)
                                    state['indexed']+=len(ready_checked)
                                    state['reused']+=len(ready_checked)
                                    state['skipped']+=len(ready_rows)-len(ready_checked)
                            else:
                                state['indexed']+=len(ready_rows)
                                state['reused']=state.get('reused',0)+len(ready_rows)
                            state['processed']+=len(ready_rows)
                        skip_fast_rows=[*book_skip_only_rows,*item_skip_only_rows]
                        if skip_fast_rows:
                            state['skipped']+=len(skip_fast_rows)
                            state['processed']+=len(skip_fast_rows)
                        ready_ids={r['id'] for r in ready_rows} | {r['id'] for r in skip_fast_rows}
                        work_rows=[r for r in present_rows if r['id'] not in ready_ids]
                        if not work_rows:
                            save_progress()
                            continue
                        if io_pool is None:
                            io_pool=ThreadPoolExecutor(max_workers=min(6,os.cpu_count() or 4))

                        def _read_and_prepare_cover(iid,loc_row,rc_snapshot):
                            if self.cancel.is_set():
                                return None,None
                            for attempt in range(5):
                                try:
                                    if use_fast_cover:
                                        src,_=self.previews.read_cover(iid,row=loc_row,row_loaded=True,root_cache=dict(rc_snapshot))
                                    elif hasattr(self.previews,'read_cover'):
                                        src,_=self.previews.read_cover(iid)
                                    else:
                                        src,_=self.previews.read(iid)
                                    if use_prepared_rgb and src is not None:
                                        prep=prepare_rgb_image(src)
                                        if prep is None:
                                            return None,_classify_prepare_failure(src)
                                        return prep,None
                                    if src is None:
                                        return None,('decode_failed','画像データを読み込めませんでした')
                                    return src,None
                                except PreviewBusyError as ex:
                                    if attempt<4 and not self.cancel.is_set():
                                        time.sleep(0.01*(attempt+1))
                                        continue
                                    return None,classify_skip_reason(ex)
                                except (PreviewUnavailable,OSError) as ex:
                                    return None,classify_skip_reason(ex)

                        def _read_and_prepare_video(vid):
                            if self.cancel.is_set():
                                return [],None
                            try:
                                extracted=self.previews.video_representative_frames(vid) if hasattr(self.previews,'video_representative_frames') else [(0,self.previews.read(vid)[0])]
                            except (PreviewUnavailable,OSError) as ex:
                                return [],classify_skip_reason(ex,'video')
                            if not use_prepared_rgb:
                                out_list=list(extracted)
                                return (out_list,None) if out_list else ([],('decode_failed','動画の代表フレームを取得できませんでした'))
                            out_frames=[]
                            for at_ms,frame_png in extracted:
                                prepared=prepare_rgb_image(frame_png)
                                if prepared is not None:
                                    out_frames.append((at_ms,prepared))
                            return (out_frames,None) if out_frames else ([],('decode_failed','動画フレームのデコードに失敗しました'))

                        def _start_visual_prefetch(target_rows):
                            if 'cover' not in self.profile.modalities:
                                return None
                            unfresh=[r for r in target_rows if r['id'] not in fresh_set and r['id'] not in known_item_skips]
                            if not unfresh:
                                return None
                            cover_rows=[r for r in unfresh if r['kind'] in ('image','book','archive')]
                            video_rows=[r for r in unfresh if r['kind']=='video']
                            if not cover_rows and not video_rows:
                                return None
                            loc_rows={}
                            if cover_rows and use_fast_cover:
                                loc_rows=self.previews.load_location_rows([r['id'] for r in cover_rows])
                                for loc in loc_rows.values():
                                    rpath=loc['path']
                                    if rpath not in root_cache:
                                        try:
                                            rp=Path(rpath)
                                            rc=(*reversed(rp.parents),rp)
                                            root_cache[rpath]=(rp,rc,_strip_extended_prefix(win_long_path(rp).resolve(strict=True)))
                                        except OSError:
                                            pass
                            rc_snapshot=dict(root_cache)
                            cover_futs=[io_pool.submit(_read_and_prepare_cover,r['id'],loc_rows.get(r['id']),rc_snapshot) for r in cover_rows]
                            video_futs=[io_pool.submit(_read_and_prepare_video,vr['id']) for vr in video_rows]
                            return (cover_rows,cover_futs,video_rows,video_futs)

                        def _cancel_prefetch(pref):
                            if pref is None:
                                return
                            _,c_futs,_,v_futs=pref
                            for fut in (*c_futs,*v_futs):
                                fut.cancel()

                        def _slice_sub_batch(pos):
                            step=64 if self._index_mode=='turbo' else 16
                            return work_rows[pos:pos+step]

                        sub_offset=0
                        cur_sub_rows=_slice_sub_batch(sub_offset)
                        sub_offset+=len(cur_sub_rows)
                        cur_prefetch=_start_visual_prefetch(cur_sub_rows) if cur_sub_rows else None
                        while cur_sub_rows:
                            if self.cancel.is_set():
                                _cancel_prefetch(cur_prefetch)
                                break
                            sub_rows=cur_sub_rows
                            mode=self._index_mode
                            next_sub_rows=_slice_sub_batch(sub_offset) if sub_offset<len(work_rows) and not self.cancel.is_set() else []
                            sub_offset+=len(next_sub_rows)
                            next_prefetch=None
                            unfresh_rows=[r for r in sub_rows if r['id'] not in fresh_set and r['id'] not in known_item_skips]
                            committed_ids=set();stale_ids=set();contract_skipped_ids=set()
                            visual_skip_reasons={}
                            if unfresh_rows:
                                rev_by_id={r['id']:revision(r) for r in unfresh_rows}
                                saved_texts=self.store.texts(unfresh_rows)
                                need_text_rows=[r for r in unfresh_rows if r['id'] not in saved_texts]
                                text_vecs=dict(saved_texts)
                                if need_text_rows:
                                    doc_inputs=[_document(r,shelves or {}) for r in need_text_rows]
                                    encoded_texts=self.encoder.encode_batch('document',doc_inputs,mode=mode)
                                    for r,vec in zip(need_text_rows,encoded_texts):
                                        text_vecs[r['id']]=vec
                                if self.cancel.is_set():
                                    _cancel_prefetch(cur_prefetch)
                                    break
                                cover_vecs={};video_frames_by_id={}
                                if cur_prefetch is not None:
                                    cover_rows,cover_futs,video_rows,video_futs=cur_prefetch
                                    cover_results=[fut.result() for fut in cover_futs]
                                    video_results=[fut.result() for fut in video_futs]
                                    if self.cancel.is_set():
                                        break
                                    # Overlap disk read + Pillow decode of next sub-batch with GPU image inference of current sub-batch.
                                    if next_sub_rows:
                                        next_prefetch=_start_visual_prefetch(next_sub_rows)
                                    valid_covers=[]
                                    for r,(data,reason_info) in zip(cover_rows,cover_results):
                                        if data is not None:
                                            valid_covers.append((r['id'],data))
                                        elif reason_info is not None:
                                            visual_skip_reasons[r['id']]=reason_info
                                    if valid_covers:
                                        encoded_covers=self.encoder.encode_batch('image',[data for _,data in valid_covers],mode=mode)
                                        for (cid,_),vec in zip(valid_covers,encoded_covers):
                                            if vec is not None:
                                                cover_vecs[cid]=vec
                                            else:
                                                visual_skip_reasons.setdefault(cid,('decode_failed','画像のAIエンコードに失敗しました'))
                                    if video_rows:
                                        frame_requests=[]
                                        for vr,(extracted,reason_info) in zip(video_rows,video_results):
                                            vid=vr['id']
                                            if not extracted and reason_info is not None:
                                                visual_skip_reasons[vid]=reason_info
                                            for at_ms,frame_item in extracted:
                                                frame_requests.append((vid,at_ms,frame_item))
                                        if self.cancel.is_set():
                                            _cancel_prefetch(next_prefetch)
                                            break
                                        if frame_requests:
                                            encoded_frames=self.encoder.encode_batch('image',[fp for _,_,fp in frame_requests],mode=mode)
                                            if self.cancel.is_set():
                                                _cancel_prefetch(next_prefetch)
                                                break
                                            for (vid,at_ms,_),vec in zip(frame_requests,encoded_frames):
                                                if vec is not None:
                                                    video_frames_by_id.setdefault(vid,[]).append((at_ms,vec))
                                            for vid,vlist in video_frames_by_id.items():
                                                if vlist:cover_vecs[vid]=vlist[0][1]
                                            for vr in video_rows:
                                                if vr['id'] not in cover_vecs:
                                                    visual_skip_reasons.setdefault(vr['id'],('decode_failed','動画フレームのAIエンコードに失敗しました'))
                                elif next_sub_rows and not self.cancel.is_set():
                                    next_prefetch=_start_visual_prefetch(next_sub_rows)
                                if self.cancel.is_set():
                                    _cancel_prefetch(next_prefetch)
                                    break
                                with self.catalog._guard if continuing else nullcontext():
                                    if continuing:
                                        if self.cancel.is_set():raise InterruptedError()
                                        self.continuation.check(state,[r['id'] for r in unfresh_rows])
                                    current_map=self._current_rows([r['id'] for r in unfresh_rows],scope)
                                    to_commit=[];skip_records=[];now_iso=_utc_now_iso()
                                    for r in unfresh_rows:
                                        iid=r['id'];rev=rev_by_id[iid]
                                        current=current_map.get(iid)
                                        if current is None or revision(current)!=rev:
                                            stale_ids.add(iid)
                                            continue
                                        vectors={'text':text_vecs[iid]}
                                        if iid in cover_vecs:vectors['cover']=cover_vecs[iid]
                                        vframes=video_frames_by_id.get(iid)
                                        expected=source_contract(r,self.profile)
                                        visual_ready='cover' in vectors and (r['kind']!='video' or bool(vframes))
                                        if expected is not None and not visual_ready:
                                            rc,det=visual_skip_reasons.get(iid,('decode_failed','画像・動画のプレビューを取得できませんでした'))
                                            skip_records.append((iid,'item',rev,rc,det,now_iso))
                                            self._log_skip(r,'item',rc,det)
                                            contract_skipped_ids.add(iid)
                                            if iid in saved_texts:
                                                continue
                                        to_commit.append((iid,rev,vectors,vframes,expected if visual_ready else None))
                                        if iid not in contract_skipped_ids:
                                            committed_ids.add(iid)
                                    if to_commit:
                                        self.store.put_many(to_commit,completed_ids=committed_ids)
                                    if skip_records:
                                        self.store.record_skips(skip_records)
                            else:
                                _cancel_prefetch(cur_prefetch)
                                if next_sub_rows and not self.cancel.is_set():
                                    next_prefetch=_start_visual_prefetch(next_sub_rows)
                            newly_indexed_ids=[];did_infer_ids=set();page_skip_records=[]
                            for r in sub_rows:
                                if self.cancel.is_set():break
                                item_id=r['id']
                                if item_id in stale_ids:
                                    state['skipped']+=1
                                    state['processed']+=1
                                    continue
                                if item_id in known_item_skips and (not want_all_pages or r['kind'] not in ('book','archive') or item_id in known_book_skips):
                                    state['skipped']+=1
                                    state['processed']+=1
                                    continue
                                did_infer=item_id in committed_ids
                                indexed_before=state['indexed']
                                if item_id in contract_skipped_ids:
                                    state['skipped']+=1
                                else:
                                    state['indexed']+=1
                                tag_ready,tag_inferred=self.pending_tags.build(r,pending.get(item_id),scope,self.cancel.is_set)
                                did_infer=did_infer or tag_inferred
                                if not tag_ready and state['indexed']>indexed_before:
                                    state['indexed']-=1;state['skipped']+=1
                                if (not self.cancel.is_set()
                                        and want_all_pages and r['kind'] in ('book','archive')
                                        and item_id not in known_book_skips):
                                    try:
                                        if getattr(self.pages.index_all_pages,'__func__',None) is PageVectors.index_all_pages:
                                            did_pages,page_skip=self.pages.index_all_pages_detailed(item_id,scope)
                                        else:
                                            did_pages,page_skip=self.pages.index_all_pages(item_id,scope),None
                                        if did_pages:
                                            did_infer=True
                                        if page_skip is not None:
                                            rc,det=page_skip
                                            page_skip_records.append((item_id,'book_pages',revision(r),rc,det,_utc_now_iso()))
                                            self._log_skip(r,'book_pages',rc,det)
                                            if state['indexed']>indexed_before:
                                                state['indexed']-=1;state['skipped']+=1
                                        else:
                                            self.store.clear_skips([item_id],scope_kind='book_pages')
                                    except (PreviewUnavailable,ReaderChanged,PreviewBusyError,KeyError,OSError) as ex:
                                        rc,det=classify_skip_reason(ex,r['kind'])
                                        page_skip_records.append((item_id,'book_pages',revision(r),rc,det,_utc_now_iso()))
                                        self._log_skip(r,'book_pages',rc,det)
                                        if state['indexed']>indexed_before:
                                            state['indexed']-=1;state['skipped']+=1
                                if state['indexed']>indexed_before:
                                    newly_indexed_ids.append(item_id)
                                    if did_infer:did_infer_ids.add(item_id)
                                    elif not continuing:state['reused']=state.get('reused',0)+1
                                state['processed']+=1
                            if page_skip_records:
                                self.store.record_skips(page_skip_records)
                            if continuing and newly_indexed_ids and not self.cancel.is_set():
                                with self.catalog._guard:
                                    self.continuation.check(state,newly_indexed_ids)
                                    current_verify=self._current_rows(newly_indexed_ids,scope)
                                    snapshots=self.pending_tags.snapshots(newly_indexed_ids)
                                    ready_set=self.continuation.ready_for_scope(list(current_verify.values()),snapshots,scope)
                                    for item_id in newly_indexed_ids:
                                        if item_id not in ready_set:
                                            state['indexed']-=1;state['skipped']+=1
                                        elif item_id not in did_infer_ids:
                                            state['reused']+=1
                            save_progress()
                            if self.cancel.is_set():
                                _cancel_prefetch(next_prefetch)
                                break
                            cur_sub_rows=next_sub_rows
                            cur_prefetch=next_prefetch
                        continue
                    fresh_set=self.store.fresh_ids(present_rows)
                    for item_id in batch:
                        if self.cancel.is_set():break
                        did_infer=False
                        indexed_before=state['indexed']
                        row=rows.get(item_id)
                        if row is None:
                            state['skipped']+=1
                        else:
                            rev=revision(row)
                            if item_id in known_item_skips and (not want_all_pages or row['kind'] not in ('book','archive') or item_id in known_book_skips):
                                state['skipped']+=1
                                state['processed']+=1
                                if state['processed']%PROGRESS_INTERVAL==0:
                                    with self.guard:
                                        self.store.save_state({**saved(),'state':'cancelling' if self.cancel.is_set() else 'running'})
                                continue
                            if item_id not in fresh_set and item_id not in known_item_skips:
                                saved_text=self.store.text(row)
                                vectors={'text':saved_text if saved_text is not None else self.encoder.encode('document',_document(row,shelves or {}))}
                                did_infer=True
                                video_frames=[];item_skip_reason=None
                                if 'cover' in self.profile.modalities and row['kind'] in ('image','book','archive'):
                                    try:
                                        source,_=self.previews.read_cover(item_id) if hasattr(self.previews,'read_cover') else self.previews.read(item_id)
                                        cover=self.encoder.encode('image',source)
                                        if cover is not None:vectors['cover']=cover
                                        else:item_skip_reason=('decode_failed','画像のAIエンコードに失敗しました')
                                    except (PreviewUnavailable,OSError) as ex:
                                        item_skip_reason=classify_skip_reason(ex,row['kind'])
                                elif 'cover' in self.profile.modalities and row['kind']=='video':
                                    try:
                                        extracted=self.previews.video_representative_frames(item_id) if hasattr(self.previews,'video_representative_frames') else [(0,self.previews.read(item_id)[0])]
                                        for at_ms,frame_png in extracted:
                                            if self.cancel.is_set():break
                                            vec=self.encoder.encode('image',frame_png)
                                            if vec is not None:video_frames.append((at_ms,vec))
                                        if video_frames:
                                            vectors['cover']=video_frames[0][1]
                                        else:
                                            item_skip_reason=('decode_failed','動画フレームのAIエンコードに失敗しました')
                                    except (PreviewUnavailable,OSError) as ex:
                                        item_skip_reason=classify_skip_reason(ex,'video')
                                # A cancelled multi-frame pass must not mark a partial video
                                # as fresh or replace its previous complete revision.
                                if self.cancel.is_set() and (row['kind']=='video' or retry_skipped_reason is not None):
                                    state['processed']+=1
                                    break
                                # Recheck presence, exclusions and revision before publishing.
                                with self.catalog._guard if continuing else nullcontext():
                                    if continuing:
                                        if self.cancel.is_set():raise InterruptedError()
                                        self.continuation.check(state,[item_id])
                                    current=self._current_rows([item_id],scope).get(item_id)
                                    if current is None or revision(current)!=rev:
                                        state['skipped']+=1
                                    else:
                                        expected=source_contract(row,self.profile)
                                        visual_ready='cover' in vectors and (row['kind']!='video' or bool(video_frames))
                                        if expected is not None and not visual_ready:
                                            rc,det=item_skip_reason or ('decode_failed','画像・動画のプレビューを取得できませんでした')
                                            self.store.record_skips([(item_id,'item',rev,rc,det,_utc_now_iso())])
                                            self._log_skip(row,'item',rc,det)
                                            state['skipped']+=1
                                            if saved_text is None:
                                                self.store.put(item_id,rev,vectors,video_frames,source_contract=None)
                                        else:
                                            self.store.put_many([(item_id,rev,vectors,video_frames,expected)],completed_ids=(item_id,))
                                            state['indexed']+=1
                            else:state['indexed']+=1
                        if row is not None and not self.cancel.is_set():
                            tag_ready,tag_inferred=self.pending_tags.build(row,pending.get(item_id),scope,self.cancel.is_set)
                            did_infer=did_infer or tag_inferred
                            if not tag_ready and state['indexed']>indexed_before:
                                state['indexed']-=1;state['skipped']+=1
                        if (row is not None and not self.cancel.is_set()
                                and scope and scope.get('book_pages')=='all_pages'
                                and 'cover' in self.profile.modalities and row['kind'] in ('book','archive')
                                and item_id not in known_book_skips):
                            try:
                                if getattr(self.pages.index_all_pages,'__func__',None) is PageVectors.index_all_pages:
                                    did_pages,page_skip=self.pages.index_all_pages_detailed(item_id,scope)
                                else:
                                    did_pages,page_skip=self.pages.index_all_pages(item_id,scope),None
                                if did_pages:
                                    did_infer=True
                                if page_skip is not None:
                                    rc,det=page_skip
                                    self.store.record_skips([(item_id,'book_pages',rev,rc,det,_utc_now_iso())])
                                    self._log_skip(row,'book_pages',rc,det)
                                    if state['indexed']>indexed_before:
                                        state['indexed']-=1;state['skipped']+=1
                                else:
                                    self.store.clear_skips([item_id],scope_kind='book_pages')
                            except (PreviewUnavailable,ReaderChanged,PreviewBusyError,KeyError,OSError) as ex:
                                rc,det=classify_skip_reason(ex,row['kind'])
                                self.store.record_skips([(item_id,'book_pages',rev,rc,det,_utc_now_iso())])
                                self._log_skip(row,'book_pages',rc,det)
                                if state['indexed']>indexed_before:
                                    state['indexed']-=1;state['skipped']+=1
                        elif (row is not None and not self.cancel.is_set()
                                and scope and scope.get('book_pages')=='all_pages'
                                and row['kind'] in ('book','archive')
                                and item_id in known_book_skips and state['indexed']>indexed_before):
                            state['indexed']-=1;state['skipped']+=1
                        if not continuing and not self.cancel.is_set() and state['indexed']>indexed_before and not did_infer:
                            state['reused']=state.get('reused',0)+1
                        if continuing and not self.cancel.is_set():
                            with self.catalog._guard:
                                self.continuation.check(state,[item_id])
                                current=self._current_rows([item_id],scope).get(item_id)
                                snapshots=self.pending_tags.snapshots([item_id])
                                if state['indexed']>indexed_before:
                                    if item_id not in self.continuation.ready_for_scope([current],snapshots,scope):
                                        state['indexed']-=1;state['skipped']+=1
                                    elif not did_infer:state['reused']+=1
                        state['processed']+=1
                        # Vectors commit atomically per item. Progress may lag by 15;
                        # a restart discovers saved revisions rather than re-encoding.
                        if state['processed']%PROGRESS_INTERVAL==0:
                            with self.guard:
                                self.store.save_state({**saved(),'state':'cancelling' if self.cancel.is_set() else 'running'})
                        # Load-shedding is optional and cancelable. Not a GPU
                        # utilization/FPS limit. Never pace interactive search.
                        if did_infer and state['processed']<state['total'] and self._index_pause_ms:
                            if self.cancel.wait(self._index_pause_ms/1000):
                                break
                if ids is None and not continuing and not self.cancel.is_set() and state['processed']<state['total']:
                    missing=state['total']-state['processed']
                    state['skipped']+=missing;state['processed']+=missing
                if continuing and not self.cancel.is_set():
                    with self.catalog._guard:
                        if state['continuation'].get('version')==2:
                            for c_idx,c_ids in self.continuation.iter_chunks(state['continuation']):
                                self.continuation.check_chunk(state,c_idx,c_ids)
                        else:
                            for offset in range(0,len(ids),ROW_BATCH_SIZE):
                                self.continuation.check(state,ids[offset:offset+ROW_BATCH_SIZE])
                state['state']='cancelled' if self.cancel.is_set() else 'complete'
                if state['state']=='complete':
                    state.pop('continuation',None)
        except Exception as ex:
            # close() interrupts a blocked encoder by killing its subprocess.
            if self.cancel.is_set() and isinstance(ex,(InterruptedError,AIUnavailable)):
                state['state']='cancelled';state['error']=''
            elif isinstance(ex,InterruptedError):
                state['state']='failed';state['error']='索引を完了できませんでした。対象を確認してください。'
            else:
                traceback.print_exc(file=sys.stderr); sys.stderr.flush()
                state['state']='failed';state['error']='AI索引を作成できませんでした（'+type(ex).__name__+'）。ローカルログを確認してください。'
        finally:
            if io_pool is not None:
                io_pool.shutdown(wait=True,cancel_futures=True)
            # Covers both actual inference and cached rebuilds.
            self._last_activity=time.monotonic()
            with self.guard:self.store.save_state(saved())
    def cancel_build(self):
        self.cancel.set()
        with self.guard:
            state=self.store.state()
            if state['state']=='running': self.store.save_state({**state,'state':'cancelling'})
        return {'cancel_requested':True}
    def search(self,query,kind='',view='all',page=0,limit=60,source='all',ranking=None,scope=None,literal_only=False,group_threshold=None,result_group='all',*,cancelled=None,result_sink=None):
        if not isinstance(query,str) or not 0<len(query.strip())<=300 or type(page) is not int or page<0 or type(limit) is not int or not 1<=limit<=120:
            raise ValueError('Invalid semantic search')
        if result_group not in ('all','leading','other'):raise ValueError('Invalid result group')
        if type(literal_only) is not bool:raise ValueError('Invalid literal evidence filter')
        scope=self._scope(scope)
        parse_kinds(kind)
        if view not in ('all','favorites','unreviewed','shelf'):
            raise ValueError('Invalid filter')
        ranking=self.ranking if ranking is None else ranking
        if ranking not in POLICIES:raise ValueError('Unknown ranking policy')
        if source not in ('all','text','cover'): raise ValueError('Invalid semantic source')
        if source=='cover' and 'cover' not in self.profile.modalities:
            raise AIUnavailable('選択中のモデルは画像の見た目の検索に対応していません。名前・タグの意味（AI）を使ってください。')
        selected_policy=ranking if source=='all' and 'cover' in self.profile.modalities else 'max'
        boundary([], 'reciprocal-rank' if selected_policy=='mean-rrf' else 'cosine',group_threshold)
        if not self.encoder.available: raise AIUnavailable('AI環境が未導入です。')
        if not self.inference.acquire(blocking=False): raise AIBusy('AI索引を作成中です。完了後に検索してください。')
        try:
            with self._search_workspace(scope,cancelled) as (spool,check):
                candidate_total=indexed_total=hybrid_literal_total=0
                words=list(dict.fromkeys(normalize(query).split()))
                alternatives=[]
                expansions=[]
                if source in ('all','text') and hasattr(self.catalog,'terms'):
                    with self.catalog.connect() as db:
                        alternatives,expansions=self.catalog.terms.expand(words,db)
                related=[(options[0],options[1:]) for options in alternatives if len(options)>1]
                allowed=('image','book','archive','video') if source=='cover' else None
                include_pages=scope is None or scope.get('book_pages')!='cover_only'
                batches=self._search_batches(kind,view,scope,check,allowed)
                def encode_query():return normalized(self.encoder.encode('query',query),self.profile.dimension)

                def add_match(item,rev,modes,direct_hits,related_hits,content):
                    hits=direct_hits+related_hits
                    matched=[]
                    if source in ('all','text') and hits:
                        modes['literal']=min(1.0,(direct_hits+0.85*related_hits)/len(words))
                        if direct_hits:matched.append('name_tag')
                        if related_hits:matched.append('related_term')
                    # Page/frame and audio matches share the cover/text slots.
                    if 'text' in modes and 'audio_match_ms' not in content:matched.append('text_meaning')
                    if 'cover' in modes and 'ai_page_match' not in content and 'video_match_ms' not in content:matched.append('visual')
                    if 'ai_page_match' in content:matched.append('page')
                    if 'video_match_ms' in content:matched.append('video')
                    if 'audio_match_ms' in content:matched.append('audio')
                    payload={'revision':rev,'literal_hits':hits,'literal_words':len(words),
                             'matched_modalities':matched,**content}
                    spool.add(item,modes,literal_hits=hits,literal_words=len(words),payload=payload)

                for rows,revisions,query_vector,vectors,_ in self.store.scoring_batches(batches,encode_query,source,check):
                    candidate_total+=len(rows)
                    page_scores=self.pages.rank(rows,query_vector,check=check) if (source in ('all','cover') and include_pages) else {}
                    speech_scores=self.audio_speech.rank(rows,query_vector,check=check) if source in ('all','text') else {}
                    acoustic_scores=self.audio_acoustics.rank(rows,query,query_vector,check=check) if source in ('all','text') else {}
                    audio_scores=dict(speech_scores)
                    for aid,(ascore,aevid) in acoustic_scores.items():
                        if aid not in audio_scores or ascore>audio_scores[aid][0]:
                            audio_scores[aid]=(ascore,aevid)
                    scores,video_hits,page_hits,audio_hits=self.store.scores_with_content(rows,query_vector,source,page_scores,audio_scores=audio_scores,revisions=revisions,vector_scores=vectors)
                    if source=='all' and scores and not indexed_total:
                        for item,rev,direct,related_count in spool.pending_literals():
                            add_match(item,rev,{},direct,related_count,{})
                            hybrid_literal_total+=1
                    indexed_total+=len(scores)
                    for row in rows:
                        item=row['id']
                        modes=scores.get(item)
                        if modes is None and source!='all':continue
                        hay=normalize(row['title'])+'\x1f'+normalize_tags(row['tags'])+'\x1f'+normalize(row.get('shelf') or '')
                        direct_hits=sum(word in hay for word in words)
                        related_hits=sum(word not in hay and any(option in hay for option in options)
                                         for word,options in related) if related else 0
                        if modes is None:
                            if not (direct_hits or related_hits):continue
                            if not indexed_total:
                                spool.defer_literal(item,revisions[item],direct_hits,related_hits)
                                continue
                            hybrid_literal_total+=1
                            modes={}
                        content={}
                        if item in video_hits:content['video_match_ms']=video_hits[item]
                        if item in page_hits:content['ai_page_match']=page_hits[item]
                        if item in audio_hits:
                            content['audio_match_ms']=audio_hits[item]['start_ms']
                            content['audio_match_snippet']=audio_hits[item]['snippet']
                        add_match(item,revisions[item],modes,direct_hits,related_hits,content)
                    check()
                spool.finalize(selected_policy)
                def build_page(selected):
                    with self.catalog._guard:
                        check()
                        current,evidence=self._search_page_rows(spool,selected,scope,check)
                        items=[]
                        cut=selected['group_boundary']
                        for item,score in selected['ranked']:
                            payload=evidence[item]
                            entry={**current[item],'literal_hits':payload['literal_hits'],'literal_words':payload['literal_words'],
                                   'semantic_score':round(score,6),'similarity_group':'leading' if cut is None or score>=cut else 'other'}
                            for key in ('matched_modalities','video_match_ms','ai_page_match','audio_match_ms','audio_match_snippet'):
                                if key in payload:entry[key]=payload[key]
                            items.append(entry)
                    if candidate_total == 0:
                        search_status = 'out_of_scope'
                    elif indexed_total == 0:
                        search_status = 'unindexed'
                    elif indexed_total < candidate_total:
                        search_status = 'partially_indexed'
                    else:
                        search_status = 'ready'
                    return {**{key:val for key,val in selected.items() if key!='ranked'},'items':items,'mode':'semantic',
                            'coverage_limit':MAX_ITEMS,'index_limit':MAX_ITEMS,'source':source,'ranking':selected_policy,
                            'score_kind':'reciprocal-rank' if selected_policy=='mean-rrf' else 'cosine',
                            'scope':scope,'literal_only':literal_only,'result_group':result_group,
                            'search_status':search_status,
                            **({'expansions':expansions} if expansions else {}),
                            **({'hybrid_literal_total':hybrid_literal_total} if hybrid_literal_total else {}),
                            'search_complete':True,'search_candidate_total':candidate_total,'indexed_total':indexed_total}
                if result_sink is None:
                    return build_page(spool.page(page,limit,literal_only=literal_only,group_threshold=group_threshold,result_group=result_group))
                with spool.open_page_stream(limit,literal_only=literal_only,group_threshold=group_threshold,result_group=result_group) as stream_page:
                    return result_sink(lambda number:build_page(stream_page(number)))
        finally:
            self._last_activity=time.monotonic()
            self.inference.release()

    def release(self):
        """Refuse a busy encoder; never touch the profile, catalog or vector DB."""
        return self._release()

    def similar(self,item_id,kind='',view='all',page=0,limit=60,scope=None,origin_page=None,origin_ms=None,*,cancelled=None,result_sink=None):
        """Item-origin, page-origin, or video-frame-origin visual cosine search.

        The origin must be in scope, but need not satisfy result-only kind/view
        filters. Missing/stale cover vectors return an explicit empty fallback,
        never a text embedding masquerading as an image match.
        """
        if type(item_id) is not int or not 1<=item_id<=9223372036854775807:
            raise ValueError('Invalid item')
        if type(page) is not int or page<0 or type(limit) is not int or not 1<=limit<=120:
            raise ValueError('Invalid paging')
        if origin_page is not None and origin_ms is not None:
            raise ValueError('Cannot specify both origin_page and origin_ms')
        if origin_page is not None and (type(origin_page) is not int or not 0<=origin_page<10000):
            raise ValueError('Invalid origin page')
        if origin_ms is not None and (type(origin_ms) is not int or not 0<=origin_ms<=86_400_000):
            raise ValueError('Invalid origin timestamp')
        parse_kinds(kind)
        if view not in ('all','favorites','unreviewed','shelf'):
            raise ValueError('Invalid filter')
        scope=self._scope(scope)
        if not self.inference.acquire(blocking=False):raise AIBusy('AI索引または検索を処理中です。完了後に類似検索してください。')
        try:
            if self._closed:raise AIUnavailable('AI is closing')
            if self.catalog.scan_state()['state'] in ('running','cancelling'):
                raise AIBusy('フォルダのスキャン完了後に類似検索してください。')
            with self._search_workspace(scope,cancelled) as (spool,check):
                origin=self._current_rows([item_id],scope).get(item_id)
                if origin is None:raise KeyError(item_id)
                if origin['kind'] not in ('image','book','archive','video','audio'):
                    raise ValueError('Invalid similarity source')
                if origin_page is not None and origin['kind'] not in ('book','archive'):
                    raise ValueError('Origin page requires a book or archive')
                if origin_ms is not None and origin['kind']!='video':
                    raise ValueError('Origin timestamp requires a video')
                is_audio=origin['kind']=='audio'
                result={'total':0,'items':[],'page':page,'limit':limit,'mode':'similar',
                        'origin_id':item_id,'origin_kind':origin['kind'],'origin_revision':revision(origin),'profile':self.profile.key,
                        'scope':scope,'source':'acoustic' if is_audio else 'cover','ranking':'max','score_kind':'cosine',
                        'coverage_limit':MAX_ITEMS,'similarity_status':'unsupported_profile'}
                if origin_page is not None:
                    result['origin_page']=origin_page
                if origin_ms is not None:
                    result['origin_ms']=origin_ms
                if not is_audio and 'cover' not in self.profile.modalities:
                    return result if result_sink is None else result_sink(lambda number:{**result,'page':number})
                if is_audio:
                    origin_frames=self.audio_acoustics.acoustic_frames(origin)
                    if not origin_frames:
                        empty={**result,'similarity_status':'unindexed'}
                        return empty if result_sink is None else result_sink(lambda number:{**empty,'page':number})
                    candidate_total=indexed_total=0
                    for rows in self._search_batches(kind,view,scope,check,('audio',),item_id):
                        candidate_total+=len(rows)
                        scores,audio_hits,origin_hits=self.audio_acoustics.score_candidates(rows,origin_frames,check=check)
                        for row in rows:
                            rid=row['id']
                            if rid in scores:
                                pl={'revision':revision(row)}
                                if rid in audio_hits:pl['audio_match_ms']=audio_hits[rid]
                                if rid in origin_hits:pl['origin_match_ms']=origin_hits[rid]
                                spool.add(rid,{'acoustic':scores[rid]},payload=pl)
                        indexed_total+=len(scores)
                        check()
                    spool.finalize('max')
                    def build_acoustic_page(selected):
                        with self.catalog._guard:
                            check()
                            current,payloads=self._search_page_rows(spool,selected,scope,check)
                            latest=self._current_rows([item_id],scope).get(item_id)
                            if latest is None:raise KeyError(item_id)
                            if revision(latest)!=revision(origin):raise AIBusy('起点の作品が更新されました。類似検索をやり直してください。')
                            items=[]
                            for key,score in selected['ranked']:
                                row_dict={**current[key],'semantic_score':round(score,6),'similarity_origin_id':item_id,
                                          'similarity_evidence':'acoustic'}
                                pl=payloads.get(key,{})
                                if 'audio_match_ms' in pl:row_dict['audio_match_ms']=pl['audio_match_ms']
                                if 'origin_match_ms' in pl:row_dict['origin_match_ms']=pl['origin_match_ms']
                                items.append(row_dict)
                            check()
                        return {**result,'total':selected['total'],'page':selected['page'],'items':items,'similarity_status':'ready',
                                'search_complete':True,'search_candidate_total':candidate_total,'indexed_total':indexed_total,'index_limit':MAX_ITEMS}
                    if result_sink is None:
                        return build_acoustic_page(spool.page(page,limit))
                    with spool.open_page_stream(limit) as stream_page:
                        return result_sink(lambda number:build_acoustic_page(stream_page(number)))
                if origin_page is not None:
                    query=None
                    try:
                        tag_rev=self.previews.tag_source(item_id)['revision']
                    except (PreviewUnavailable,ReaderChanged,OSError):
                        tag_rev=None
                    if tag_rev is not None:
                        with self.store.connect() as db:
                            rec=db.execute('SELECT vector FROM ai_page_vectors WHERE item_id=? AND source_revision=? AND page=? AND contract=?',
                                (item_id,tag_rev,origin_page,PAGE_CONTRACT)).fetchone()
                        if rec is not None:
                            query=unpack_page_vector(rec[0],self.profile.dimension)
                    if query is None:
                        if not self.encoder.available:
                            empty={**result,'similarity_status':'unindexed'}
                            return empty if result_sink is None else result_sink(lambda number:{**empty,'page':number})
                        try:
                            manifest=self.previews.page_catalog(item_id)
                            if origin_page>=len(manifest['pages']):raise KeyError(item_id)
                            page_bytes,_,_=self.previews.page_source(item_id,origin_page,manifest['revision'])
                            encoded=self.encoder.encode('image',page_bytes)
                            if encoded is not None:query=normalized(encoded,self.profile.dimension)
                        except PreviewBusyError as ex:
                            raise AIBusy('元ページを読み込み中です。少し待ってから再度お試しください。') from ex
                        except (PreviewUnavailable,ReaderChanged,OSError) as ex:
                            raise KeyError(item_id) from ex
                    if query is None:
                        empty={**result,'similarity_status':'unindexed'}
                        return empty if result_sink is None else result_sink(lambda number:{**empty,'page':number})
                    origin_frames=None
                    track_origin_hits=False
                elif origin_ms is not None:
                    query=None
                    if self.encoder.available:
                        try:
                            manifest=self.previews.video_manifest(item_id)
                            try:
                                frame_png,_=self.previews.video_frame(item_id,origin_ms,manifest['revision'])
                            except PreviewUnavailable:
                                if origin_ms<=0:raise
                                frame_png,_=self.previews.video_frame(item_id,max(0,origin_ms-250),manifest['revision'])
                            encoded=self.encoder.encode('image',frame_png)
                            if encoded is not None:query=normalized(encoded,self.profile.dimension)
                        except PreviewBusyError as ex:
                            raise AIBusy('動画のフレームを読み込み中です。少し待ってから再度お試しください。') from ex
                        except (PreviewUnavailable,ReaderChanged,OSError) as ex:
                            raise KeyError(item_id) from ex
                    else:
                        saved_frames=self.store.video_frames(origin)
                        if saved_frames:
                            closest=min(saved_frames,key=lambda pair:abs(pair[0]-origin_ms))
                            if abs(closest[0]-origin_ms)<=1000:
                                query=closest[1]
                    if query is None:
                        empty={**result,'similarity_status':'unindexed'}
                        return empty if result_sink is None else result_sink(lambda number:{**empty,'page':number})
                    origin_frames=None
                    track_origin_hits=False
                elif origin['kind']=='video':
                    origin_frames=self.store.video_frames(origin)
                    if not origin_frames:
                        empty={**result,'similarity_status':'unindexed'}
                        return empty if result_sink is None else result_sink(lambda number:{**empty,'page':number})
                    query=origin_frames[0][1]
                    track_origin_hits=True
                else:
                    query=self.store.cover(origin)
                    if query is None:
                        empty={**result,'similarity_status':'unindexed'}
                        return empty if result_sink is None else result_sink(lambda number:{**empty,'page':number})
                    origin_frames=None
                    track_origin_hits=False
                include_pages=scope is None or scope.get('book_pages')!='cover_only'
                candidate_total=indexed_total=0
                batches=self._search_batches(kind,view,scope,check,('image','book','archive','video'),item_id)
                for rows,revisions,_,vectors,origin_hits in self.store.scoring_batches(batches,query,'cover',check,query_frames=origin_frames):
                    candidate_total+=len(rows)
                    page_origin_hits={} if track_origin_hits else None
                    if include_pages:
                        if origin_frames and len(origin_frames)>1:
                            page_scores={}
                            for orig_ms,orig_vec in origin_frames:
                                frame_pages=self.pages.rank(rows,orig_vec,check=check)
                                for pid,(pscore,pevid) in frame_pages.items():
                                    if pid not in page_scores or pscore>page_scores[pid][0]:
                                        page_scores[pid]=(pscore,pevid)
                                        if page_origin_hits is not None:page_origin_hits[pid]=orig_ms
                        else:
                            page_scores=self.pages.rank(rows,query,check=check)
                            if page_origin_hits is not None and origin_frames:
                                first_ms=origin_frames[0][0]
                                for pid in page_scores:page_origin_hits[pid]=first_ms
                    else:
                        page_scores={}
                    scores,video_hits,page_hits,_=self.store.scores_with_content(rows,query,'cover',page_scores=page_scores,query_frames=origin_frames,origin_hits=origin_hits,revisions=revisions,page_origin_hits=page_origin_hits,vector_scores=vectors)
                    for row in rows:
                        rid=row['id']
                        if rid in scores:
                            pl={'revision':revisions[rid]}
                            if rid in video_hits:pl['video_match_ms']=video_hits[rid]
                            if rid in page_hits:pl['ai_page_match']=page_hits[rid]
                            if origin_hits is not None and rid in origin_hits:pl['origin_match_ms']=origin_hits[rid]
                            spool.add(rid,scores[rid],payload=pl)
                    indexed_total+=len(scores)
                    check()
                spool.finalize('max')
                def build_similar_page(selected):
                    with self.catalog._guard:
                        check()
                        current,payloads=self._search_page_rows(spool,selected,scope,check)
                        latest=self._current_rows([item_id],scope).get(item_id)
                        if latest is None:raise KeyError(item_id)
                        if revision(latest)!=revision(origin):raise AIBusy('起点の作品が更新されました。類似検索をやり直してください。')
                        items=[]
                        for key,score in selected['ranked']:
                            row_dict={**current[key],'semantic_score':round(score,6),'similarity_origin_id':item_id,
                                      'similarity_evidence':'cover'}
                            pl=payloads.get(key,{})
                            if 'video_match_ms' in pl:row_dict['video_match_ms']=pl['video_match_ms']
                            if 'ai_page_match' in pl:row_dict['ai_page_match']=pl['ai_page_match']
                            if 'origin_match_ms' in pl:row_dict['origin_match_ms']=pl['origin_match_ms']
                            items.append(row_dict)
                        check()
                    return {**result,'total':selected['total'],'page':selected['page'],'items':items,'similarity_status':'ready',
                            'search_complete':True,'search_candidate_total':candidate_total,'indexed_total':indexed_total,'index_limit':MAX_ITEMS}
                if result_sink is None:
                    return build_similar_page(spool.page(page,limit))
                with spool.open_page_stream(limit) as stream_page:
                    return result_sink(lambda number:build_similar_page(stream_page(number)))
        finally:
            self.inference.release()

    def _release(self,if_idle=False):
        if not self.inference.acquire(blocking=False):
            raise AIBusy('AI検索または索引を処理中です。完了後に解放してください。')
        try:
            if not self.guard.acquire(blocking=False):
                raise AIBusy('AIの状態更新中です。')
            try:
                if self._closed: raise AIUnavailable('AI is closing')
                if self.worker and self.worker.is_alive():
                    raise AIBusy('AI索引を作成中です。')
                # A query or policy update can finish after the timer
                # precheck. Recheck age under both shared guards.
                if if_idle and (not self._idle_seconds or
                        time.monotonic()-self._last_activity < self._idle_seconds):
                    return {"released":False,"resident":bool(getattr(self.encoder,"resident",False))}
                result=self.encoder.release()
                self._last_activity=time.monotonic()
                return result
            finally:
                self.guard.release()
        finally:
            self.inference.release()

    def close(self):
        # Set shutdown first; a pending search cannot relaunch after close.
        with self.guard:
            if self._closed:return
            self._closed=True
            self.search_requests.close()
            self.cancel.set()
            self._idle_stop.set()
            self._idle_wake.set()
        if self._idle_thread and self._idle_thread is not threading.current_thread():
            self._idle_thread.join()
        # Unblock any in-flight worker encode before joining the thread so
        # shutdown never stalls up to 300s waiting on a busy child process.
        self.encoder.close()
        if self.worker and self.worker.is_alive():
            self.worker.join()
        with self.inference:
            self.encoder.close()
        self.store.checkpoint()

