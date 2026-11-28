"""Symlink-safe application log management, tail reading, and size enforcement."""
from contextlib import suppress
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading

DEFAULT_MAX_LOG_MB = 50
MIN_MAX_LOG_MB = 5
MAX_MAX_LOG_MB = 500
DEFAULT_READ_BYTES = 131_072
MAX_READ_BYTES = 262_144
CONFIG_FILENAME = 'log-settings.json'

_LOCK = threading.RLock()
_TRIM_MARKER = b'[... older log entries trimmed to respect max log size ...]\n'


def validate_max_log_mb(value):
    if type(value) is not int or not MIN_MAX_LOG_MB <= value <= MAX_MAX_LOG_MB:
        raise ValueError(f'Log size limit must be {MIN_MAX_LOG_MB}..{MAX_MAX_LOG_MB} MB')
    return value


def _safe_non_symlink_chain(root, target):
    resolved_root = Path(root).resolve()
    current = target
    while True:
        if current.is_symlink():
            return False
        if current == root or current.resolve() == resolved_root:
            return True
        parent = current.parent
        if parent == current:
            return False
        current = parent


def _config_path(data_dir):
    return Path(data_dir) / CONFIG_FILENAME


def load_log_config(data_dir):
    path = _config_path(data_dir)
    try:
        if not path.exists() or path.is_symlink() or path.stat().st_size > 4096:
            return {'max_log_mb': DEFAULT_MAX_LOG_MB}
        payload = json.loads(path.read_text(encoding='utf-8-sig'))
        if (not isinstance(payload, dict)
                or payload.get('version') != 1
                or set(payload) != {'version', 'max_log_mb'}):
            return {'max_log_mb': DEFAULT_MAX_LOG_MB}
        return {'max_log_mb': validate_max_log_mb(payload['max_log_mb'])}
    except (OSError, ValueError, json.JSONDecodeError):
        return {'max_log_mb': DEFAULT_MAX_LOG_MB}


def save_log_config(data_dir, max_log_mb):
    limit_mb = validate_max_log_mb(max_log_mb)
    data_path = Path(data_dir)
    data_path.mkdir(parents=True, exist_ok=True)
    path = _config_path(data_path)
    if path.is_symlink():
        raise ValueError('Unsafe log settings file')
    serialized = json.dumps({'version': 1, 'max_log_mb': limit_mb}, ensure_ascii=False)
    tmp_path = None
    with _LOCK:
        try:
            fd, tmp_path = tempfile.mkstemp(prefix='.log-settings-', suffix='.tmp', dir=data_path)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(serialized)
            os.replace(tmp_path, path)
        finally:
            if tmp_path and Path(tmp_path).exists():
                with suppress(OSError):
                    Path(tmp_path).unlink()
    return {'max_log_mb': limit_mb}


def _trim_file_keep_newest(path, target_bytes):
    if path.is_symlink() or not path.is_file():
        return 0
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    if size <= target_bytes or target_bytes < 1024:
        return 0
    keep = max(512, target_bytes // 2)
    try:
        with path.open('rb') as stream:
            stream.seek(max(0, size - keep))
            tail = stream.read()
        nl = tail.find(b'\n')
        if 0 <= nl < len(tail) - 1:
            tail = tail[nl + 1:]
        new_data = _TRIM_MARKER + tail
        with path.open('wb') as stream:
            stream.write(new_data)
        return max(0, size - len(new_data))
    except OSError:
        return 0


def append_ai_index_log(logs_dir, line, *, max_log_mb=None, data_dir=None):
    if not logs_dir:
        return
    logs_path = Path(logs_dir)
    if logs_path.is_symlink():
        return
    if max_log_mb is None:
        max_log_mb = load_log_config(data_dir)['max_log_mb'] if data_dir else DEFAULT_MAX_LOG_MB
    limit_mb = validate_max_log_mb(max_log_mb)
    max_file_bytes = max(1024 * 1024, (limit_mb * 1024 * 1024) // 4)
    stamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    clean_line = str(line).replace('\r', ' ').replace('\n', ' ')
    entry = f'{stamp} {clean_line}\n'.encode('utf-8', errors='replace')
    with _LOCK:
        logs_path.mkdir(parents=True, exist_ok=True)
        target = logs_path / 'ai-index.log'
        if target.is_symlink():
            return
        with target.open('ab') as stream:
            stream.write(entry)
        with suppress(OSError):
            if target.stat().st_size > max_file_bytes:
                _trim_file_keep_newest(target, max_file_bytes)


def _walk_ordinary_files(logs_path):
    files = []
    if not logs_path.exists() or logs_path.is_symlink() or not logs_path.is_dir():
        return files
    for dirpath, dirnames, filenames in os.walk(logs_path, topdown=True, followlinks=False):
        dp = Path(dirpath)
        kept = []
        for d in dirnames:
            child = dp / d
            if not child.is_symlink():
                kept.append(d)
        dirnames[:] = kept
        for f in filenames:
            fp = dp / f
            if fp.is_symlink():
                continue
            try:
                st = fp.stat()
            except OSError:
                continue
            files.append((fp, st.st_size, st.st_mtime))
    return files


def _dir_size_and_mtime(dir_path):
    total = 0
    latest = 0.0
    try:
        latest = dir_path.stat().st_mtime
    except OSError:
        return 0, 0.0
    for fp, sz, mt in _walk_ordinary_files(dir_path):
        total += sz
        if mt > latest:
            latest = mt
    return total, latest


def enforce_log_limit(logs_dir, max_log_mb, *, active_session_dir=None, clear_old=False):
    limit_mb = validate_max_log_mb(max_log_mb)
    max_bytes = limit_mb * 1024 * 1024
    logs_path = Path(logs_dir)
    if not logs_path.exists() or logs_path.is_symlink():
        return {'total_bytes': 0, 'pruned_files': 0, 'max_log_mb': limit_mb}
    active_resolved = Path(active_session_dir).resolve() if active_session_dir else None
    pruned = 0
    with _LOCK:
        files = _walk_ordinary_files(logs_path)
        total_bytes = sum(sz for _, sz, _ in files)
        if clear_old or total_bytes > max_bytes:
            candidates = []
            try:
                children = list(logs_path.iterdir())
            except OSError:
                children = []
            for child in children:
                if child.is_symlink():
                    continue
                if child.is_dir():
                    try:
                        if active_resolved is not None and child.resolve() == active_resolved:
                            continue
                    except OSError:
                        continue
                    sz, mt = _dir_size_and_mtime(child)
                    file_count = len(_walk_ordinary_files(child))
                    candidates.append(('dir', mt, child, sz, max(1, file_count)))
                elif child.is_file() and (
                    child.name.startswith('startup-') or child.name.startswith('frontend-startup-')
                ):
                    try:
                        st = child.stat()
                    except OSError:
                        continue
                    candidates.append(('file', st.st_mtime, child, st.st_size, 1))
            candidates.sort(key=lambda item: item[1])
            for kind, _, target, sz, cnt in candidates:
                if not clear_old and total_bytes <= max_bytes:
                    break
                try:
                    if kind == 'dir':
                        shutil.rmtree(target, ignore_errors=False)
                    else:
                        target.unlink()
                    total_bytes = max(0, total_bytes - sz)
                    pruned += cnt
                except OSError:
                    continue
            if clear_old:
                for name in ('ai-index.log', 'winui.log'):
                    fp = logs_path / name
                    if fp.is_file() and not fp.is_symlink():
                        try:
                            cur = fp.stat().st_size
                            if cur > 16384:
                                _trim_file_keep_newest(fp, 16384)
                        except OSError:
                            pass
            elif total_bytes > max_bytes:
                per_file_cap = max(65536, max_bytes // 4)
                for name in ('ai-index.log', 'winui.log'):
                    if total_bytes <= max_bytes:
                        break
                    fp = logs_path / name
                    if fp.is_file() and not fp.is_symlink():
                        reduced = _trim_file_keep_newest(fp, per_file_cap)
                        total_bytes = max(0, total_bytes - reduced)
        remaining_files = _walk_ordinary_files(logs_path)
        remaining_total = sum(sz for _, sz, _ in remaining_files)
    return {'total_bytes': remaining_total, 'pruned_files': pruned, 'max_log_mb': limit_mb}


def list_logs(logs_dir, *, active_session_dir=None, limit=40):
    logs_path = Path(logs_dir)
    if not logs_path.exists() or logs_path.is_symlink() or not logs_path.is_dir():
        return {'total_bytes': 0, 'files': []}
    resolved_root = logs_path.resolve()
    active_resolved = Path(active_session_dir).resolve() if active_session_dir else None
    all_files = _walk_ordinary_files(logs_path)
    total_bytes = sum(sz for _, sz, _ in all_files)
    entries = []
    for fp, sz, mt in all_files:
        if fp.suffix.lower() != '.log':
            continue
        try:
            rel = fp.resolve().relative_to(resolved_root).as_posix()
        except (OSError, ValueError):
            continue
        is_active = False
        if active_resolved is not None:
            with suppress(OSError, ValueError):
                fp.resolve().relative_to(active_resolved)
                is_active = True
        modified_iso = datetime.fromtimestamp(mt, tz=timezone.utc).astimezone().strftime('%Y-%m-%d %H:%M:%S')
        entries.append((mt, {
            'id': rel,
            'name': rel,
            'size_bytes': sz,
            'modified_at': modified_iso,
            'active': is_active,
        }))
    entries.sort(key=lambda pair: (pair[1]['id'] == 'ai-index.log', pair[1]['active'], pair[0]), reverse=True)
    return {'total_bytes': total_bytes, 'files': [entry for _, entry in entries[:limit]]}


_VALID_LOG_ID = re.compile(r'[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)?\.log\Z')


def read_log_tail(logs_dir, file_id, max_bytes=DEFAULT_READ_BYTES):
    if type(file_id) is not str or not _VALID_LOG_ID.fullmatch(file_id) or '..' in file_id.split('/'):
        raise ValueError('Invalid log file identifier')
    if type(max_bytes) is not int or not 1024 <= max_bytes <= MAX_READ_BYTES:
        raise ValueError('Invalid log read byte limit')
    logs_path = Path(logs_dir)
    if not logs_path.exists() or logs_path.is_symlink() or not logs_path.is_dir():
        raise FileNotFoundError('Log directory missing')
    resolved_root = logs_path.resolve()
    target = logs_path.joinpath(*file_id.split('/'))
    if not _safe_non_symlink_chain(logs_path, target):
        raise ValueError('Unsafe log path')
    try:
        resolved_target = target.resolve(strict=True)
        resolved_target.relative_to(resolved_root)
    except (OSError, ValueError) as exc:
        raise FileNotFoundError('Log file not found') from exc
    if not resolved_target.is_file():
        raise FileNotFoundError('Log file not found')
    size = resolved_target.stat().st_size
    read_len = min(size, max_bytes)
    with resolved_target.open('rb') as stream:
        if size > read_len:
            stream.seek(size - read_len)
        raw = stream.read(read_len)
    truncated = size > read_len
    if truncated:
        nl = raw.find(b'\n')
        if 0 <= nl < len(raw) - 1:
            raw = raw[nl + 1:]
    text = raw.decode('utf-8', errors='replace')
    return {
        'id': file_id,
        'name': resolved_target.name,
        'size_bytes': size,
        'truncated': truncated,
        'content': text,
    }
