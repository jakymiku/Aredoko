"""Online capture primitive. Caller MUST quiesce every logical writer owner.

Production callers use the shared writer fence. Media/runtime/model/thumbnail
files are never read; frontend settings may be supplied as validated bytes.
"""
from contextlib import ExitStack,closing,contextmanager
from dataclasses import dataclass
from datetime import datetime,timezone
from pathlib import Path
import json,os,platform,secrets,shutil,sqlite3,time
from storage_backup import (_budget,_stores,_profiles,_read_small,_configuration,
                            _write,_profile_suffix,_database,_entry,_sealed,_connect,_validate_manifest,
                            DEFAULT_MAX_BYTES,RecoveryError,CATALOG,NAME,FORMAT,VERSION)
from storage_lease import plain_path,identity,storage_lease,StorageBusyError

@dataclass(frozen=True)
class BackupSelection:
    settings:bool=True
    history:bool=True
    reader_progress:bool=True
    vectors:bool=False
    def __post_init__(self):
        if any(type(value) is not bool for value in (self.settings,self.history,self.reader_progress,self.vectors)):raise RecoveryError('Invalid backup selection')


@contextmanager
def _catalog_boundary(catalog,check):
    # Keep guard-before-pause ordering, but never make an owned cancellation
    # wait for an unrelated long catalog operation to release its guard.
    while not catalog._guard.acquire(timeout=.05):check()
    try:
        check();yield
    finally:catalog._guard.release()


def capture_live(catalog,output,*,quiesce,selection=BackupSelection(),settings=None,viewer_settings=None,
                 profiles=None,extra_profiles=(),tagger_profiles=(),viewer_data=None,active_profile=None,active_tagger_profile=None,active_profile_data=None,active_tagger_data=None,active_profile_override=None,max_bytes=DEFAULT_MAX_BYTES,
                 cancelled=None,progress=None,publish=None):
    if not isinstance(selection,BackupSelection) or not callable(quiesce):raise RecoveryError('Explicit writer coordination required')
    if viewer_data is not None:
        if viewer_settings is not None or not isinstance(viewer_data,bytes):raise RecoveryError('Invalid viewer snapshot')
        _configuration('viewer_settings',viewer_data)
    limit=_budget(max_bytes);source=plain_path(catalog.path);output=plain_path(Path(os.path.abspath(output)),missing=True,directory=True)
    if output.exists():raise RecoveryError('Output must be a new directory')
    parent=plain_path(output.parent,directory=True)
    stage=parent/('.aredoko-capture-'+secrets.token_hex(16));stage.mkdir(mode=0o700);owned=identity(stage)
    def check():
        if cancelled is not None and cancelled():raise InterruptedError('Backup cancelled')
    def report(stage_name,done=0,total=None):
        check()
        if progress is not None:progress({'stage':stage_name,'bytes_done':done,'bytes_total':total})
    try:
        report('waiting')
        # Safe operation boundaries, not a raw file copy of a live SQLite DB.
        with ExitStack() as readers, ExitStack() as boundary:
            boundary.enter_context(_catalog_boundary(catalog,check))
            boundary.enter_context(quiesce(cancelled=cancelled))
            catalog._require_idle();check();report('capturing')
            stores=_stores(source) if selection.vectors else []
            paths=[source,*stores];sources=[];reserved=[];configs=[];config_sources=[];directory_profiles=[]
            if selection.settings:
                for role,path,relative,budget in [('ai_settings',settings,'settings/ai-settings.json',16384),('viewer_settings',viewer_settings,'settings/viewer-settings.json',2048)]:
                    if path is not None:
                        data=_read_small(path,budget);_configuration(role,data);configs.append((relative,data,role));config_sources.append((path,data,budget))
                if viewer_data is not None:configs.append(('settings/viewer-settings.json',viewer_data,'viewer_settings'))
                directory_profiles=_profiles(profiles)
                for path in [*directory_profiles,*map(plain_path,extra_profiles)]:
                    data=_read_small(path,16384);_configuration('profile',data);configs.append(('profiles/'+path.name,data,'profile'));config_sources.append((path,data,16384))
                for path in map(plain_path,tagger_profiles):
                    data=_read_small(path,16384);_configuration('tagger_profile',data);configs.append(('tagger-profiles/'+path.name,data,'tagger_profile'));config_sources.append((path,data,16384))
            names=[relative.casefold() for relative,_,_ in configs]
            if len(set(names))!=len(names) or sum(role=='profile' for _,_,role in configs)>64 or sum(role=='tagger_profile' for _,_,role in configs)>16:raise RecoveryError('Duplicate or excessive profiles')
            if any(role in ('profile','tagger_profile') and NAME.fullmatch(Path(relative).name) is None for relative,_,role in configs):raise RecoveryError('Invalid profile filename')
            if selection.settings:
                if active_profile_override is not None and type(active_profile_override) is not bool:raise RecoveryError('Invalid active profile mode')
                for role,data,relative in [('active_profile',active_profile_data,'active/ai-profile.json'),('active_tagger_profile',active_tagger_data,'active/tagger-profile.json')]:
                    if data is not None:
                        if not isinstance(data,bytes) or len(data)>8192:raise RecoveryError('Invalid active profile snapshot')
                        _configuration(role,data);configs.append((relative,data,role))
                for name,role,prefix in [(active_profile,'profile','profiles/'),(active_tagger_profile,'tagger_profile','tagger-profiles/')]:
                    if name is not None and (not isinstance(name,str) or NAME.fullmatch(name) is None or not any(path==prefix+name and kind==role for path,_,kind in configs)):
                        raise RecoveryError('Active profile is not included in backup')
                if (active_profile_data is not None or active_profile is not None) and not any(role=='ai_settings' for _,_,role in configs):
                    # Preserve the implicit default pending choice independently
                    # of the active override. Never change source preferences.
                    data=b'{"version":1,"profile":"default"}';_configuration('ai_settings',data)
                    configs.append(('settings/ai-settings.json',data,'ai_settings'))
            for path in paths:
                check()
                expected=identity(path);guard=boundary.enter_context(closing(_connect(path,'rw')))
                try:guard.execute('BEGIN IMMEDIATE')
                except sqlite3.OperationalError as error:raise StorageBusyError('Database busy at backup boundary') from error
                boundary.callback(guard.rollback);reserved.append((path,expected))
            # Reserve every database before pinning any reader, including
            # cooperating external SQLite writers, so the cut is cross-DB.
            for path,expected in reserved:
                check()
                reader=readers.enter_context(closing(_connect(path)))
                reader.execute('BEGIN');reader.execute('SELECT count(*) FROM sqlite_schema').fetchone()
                if identity(path)!=expected:raise RecoveryError('Database identity changed during capture')
                sources.append((path,reader,expected))
            estimate=sum(db.execute('PRAGMA page_count').fetchone()[0]*db.execute('PRAGMA page_size').fetchone()[0] for _,db,_ in sources)+sum(len(data) for _,data,_ in configs)
            if estimate>limit:raise RecoveryError('Backup exceeds byte limit')
            report('capturing',0,estimate)
            if selection.vectors and _stores(source)!=stores:raise RecoveryError('Storage membership changed')
            if selection.settings:
                if _profiles(profiles)!=directory_profiles:raise RecoveryError('Profile membership changed during capture')
                for path,data,budget in config_sources:
                    if _read_small(path,budget)!=data:raise RecoveryError('Settings changed during capture')
            # Each explicit read transaction now owns the same cut. Release
            # reservations, writer fence and catalog guard before copying.
            boundary.close()
            check()
            if shutil.disk_usage(parent).free<2*estimate+8*1024**2:raise RecoveryError('Insufficient free space')
            started=time.monotonic();done=0;snapshots=[]
            for index,(path,reader,expected) in enumerate(sources):
                check()
                role='catalog' if index==0 else 'vectors'
                relative=CATALOG+path.name[len(source.name):]
                destination=stage/relative
                plain_path(destination,missing=True).touch(exist_ok=False)
                captured=identity(destination)
                _sealed(destination)
                with closing(_connect(destination,'rw')) as target:
                    page_size=reader.execute('PRAGMA page_size').fetchone()[0]
                    def copying(status,remaining,total):
                        check()
                        if status in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):raise StorageBusyError('Snapshot blocked')
                        if done+total*page_size>limit:raise RecoveryError('Backup exceeds byte limit')
                        if time.monotonic()-started>600:raise RecoveryError('Capture time limit exceeded')
                        report('capturing',done+(total-remaining)*page_size,estimate)
                    reader.backup(target,pages=256,progress=copying,sleep=.01);target.execute('PRAGMA journal_mode=DELETE');target.commit()
                reader.rollback()
                done+=destination.stat().st_size
                if identity(plain_path(path))!=expected:raise RecoveryError('Database identity changed during capture')
                snapshots.append((relative,role,captured))

        # These sealed copies are the actual payload. Only a redacted catalog
        # needs verification both before executing DELETE and after mutation.
        report('packing')
        entries=[];missing=[];verified={}
        if not selection.history:missing.append('view_history')
        if not selection.reader_progress:missing.append('reader_progress')
        with storage_lease(stage/CATALOG):
            for relative,role,captured in snapshots:
                check()
                path=plain_path(stage/relative)
                if identity(path)!=captured:raise RecoveryError('Snapshot identity changed')
                _sealed(path)
                verified[path]=path.stat()
                schema,profile=_database(path,role)
                if role=='vectors' and relative!=CATALOG+_profile_suffix(profile):
                    raise RecoveryError('Vector namespace filename mismatch')
                if role=='catalog' and missing:
                    with closing(_connect(path,'rw')) as db, db:
                        if not selection.history:db.execute('DELETE FROM view_history')
                        if not selection.reader_progress:db.execute('DELETE FROM reader_progress')
                    verified[path]=path.stat()
                    if _database(path,role)!=(schema,profile):raise RecoveryError('Snapshot schema mismatch')
                check()
                entries.append(_entry(stage,relative,role,schema=schema,profile=profile))
            for relative,data,role in configs:
                check()
                _write(stage/relative,data)
                verified[stage/relative]=(stage/relative).stat()
                entries.append(_entry(stage,relative,role))
        roles={role for _,_,role in configs}
        for role,name in [('ai_settings','ai_settings'),('viewer_settings','viewer_settings'),
                          ('profile','profiles'),('tagger_profile','tagger_profiles')]:
            if role not in roles:missing.append(name)
        active={'ai_profile':None,'tagger_profile':None,'ai_override':False}
        if selection.settings:
            active['ai_profile']='active/ai-profile.json' if active_profile_data is not None else 'profiles/'+active_profile if active_profile else None
            active['tagger_profile']='active/tagger-profile.json' if active_tagger_data is not None else 'tagger-profiles/'+active_tagger_profile if active_tagger_profile else None
            active['ai_override']=active_profile is not None if active_profile_override is None else active_profile_override
        manifest={'format':FORMAT,'version':VERSION,'created_at':datetime.now(timezone.utc).isoformat(),
                  'runtime':{'python':platform.python_version(),'platform':platform.system()},
                  'cache_policy':'included' if selection.vectors else 'omitted','not_included':missing,
                  'entries':entries,'active_selection':active}
        used=_validate_manifest(manifest,limit)
        payload=(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n').encode()

        def commit():
            if identity(plain_path(stage,directory=True))!=owned:raise RecoveryError('Capture staging identity changed')
            if plain_path(output,missing=True,directory=True).exists():raise RecoveryError('Output must be a new directory')
            # Publication may have waited behind cancellation. Do not rename a
            # replaced payload or a database reopened for writing meanwhile.
            for path,before in verified.items():
                after=plain_path(path).stat()
                if not os.path.samestat(before,after) or (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
                    raise RecoveryError('Bundle file changed')
                if path.suffix=='.sqlite':_sealed(path)
            _write(stage/'manifest.json',payload)
            stage.rename(output)
        check()
        if publish is None:commit()
        else:publish(commit)
        return {'directory':str(output),'files':len(entries),'bytes':used,'cache_policy':manifest['cache_policy'],
                'selection':{'settings':selection.settings,'history':selection.history,'reader_progress':selection.reader_progress,'vectors':selection.vectors}}
    finally:
        # Recursive cleanup is restricted to the freshly created absolute
        # staging child and its original physical identity. Never remove output.
        if stage.exists():
            if stage.parent!=parent or not stage.is_absolute() or plain_path(stage,directory=True)!=stage or identity(stage)!=owned:raise RecoveryError('Capture staging identity changed; kept untouched')
            shutil.rmtree(stage)
