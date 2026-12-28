"""Symlink-safe application log management, tail reading, and size enforcement."""
from contextlib import suppress
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading

DEFAULT_MAX_LOG_MB = 50
MIN_MAX_LOG_MB = 5
MAX_MAX_LOG_MB = 500
DEFAULT_READ_BYTES = 131_072
MAX_READ_BYTES = 262_144
CONFIG_FILENAME = 'log-settings.json'

_LOCK = threading.RLock()
_SESSION = re.compile(r'\d{8}-\d{6}-[0-9a-f]{32}\Z', re.ASCII)
_STARTUP_LOG = re.compile(r'(?:frontend-)?startup-[0-9a-f]{32}\.log\Z')
_TRIM_MARKER = b'[... older log entries trimmed to respect max log size ...]\n'


def validate_max_log_mb(value):
    if type(value) is not int or not MIN_MAX_LOG_MB <= value <= MAX_MAX_LOG_MB:
        raise ValueError(f'Log size limit must be {MIN_MAX_LOG_MB}..{MAX_MAX_LOG_MB} MB')
    return value


def is_within_logs_dir(target_path, logs_dir):
    """Reject overlap in either direction, including aliases and new destinations."""
    target = Path(os.path.abspath(target_path))
    logs = Path(os.path.abspath(logs_dir))
    if target.is_relative_to(logs) or logs.is_relative_to(target):
        return True
    try:
        target, logs = target.resolve(), logs.resolve()
    except (OSError, RuntimeError) as error:
        raise ValueError('Cannot verify backup destination') from error
    return target.is_relative_to(logs) or logs.is_relative_to(target)


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def _ordinary_file(info):
    return stat.S_ISREG(info.st_mode) and not _linked(info) and info.st_nlink == 1


def _safe_non_symlink_chain(root, target, *, missing=False):
    root, target = Path(root).absolute(), Path(target).absolute()
    if not target.is_relative_to(root) or '..' in target.parts:
        return False
    # Inspect ancestors from the drive down, including those above the logs root.
    for part in reversed((target, *target.parents)):
        try:
            info = part.stat(follow_symlinks=False)
        except FileNotFoundError:
            return missing
        except OSError:
            return False
        if part == target and target != root:
            return _ordinary_file(info)
        if _linked(info) or not stat.S_ISDIR(info.st_mode):
            return False
    return True


def _config_path(data_dir):
    return Path(data_dir) / CONFIG_FILENAME


def load_log_config(data_dir):
    path = _config_path(data_dir)
    try:
        if not _safe_non_symlink_chain(data_dir, path) or path.stat(follow_symlinks=False).st_size > 4096:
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
    path = _config_path(data_path)
    serialized = json.dumps({'version': 1, 'max_log_mb': limit_mb}, ensure_ascii=False)
    tmp_path = None
    with _LOCK:
        if not _safe_non_symlink_chain(data_path, path, missing=True):
            raise ValueError('Unsafe log settings file')
        data_path.mkdir(parents=True, exist_ok=True)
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
    if target_bytes < 1024 or not _safe_non_symlink_chain(path.parent, path):
        return 0
    tmp_path = None
    try:
        original = path.stat(follow_symlinks=False)
        size = original.st_size
        if not _ordinary_file(original) or size <= target_bytes:
            return 0
        keep = target_bytes // 2
        with path.open('rb') as stream:
            stream.seek(size - keep)
            tail = stream.read(keep)
        nl = tail.find(b'\n')
        if 0 <= nl < len(tail) - 1:
            tail = tail[nl + 1:]
        new_data = _TRIM_MARKER + tail
        # Never truncate a live log in place. A sharing violation leaves it intact.
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            tmp_path = Path(stream.name)
            stream.write(new_data)
        current = path.stat(follow_symlinks=False)
        if (not _ordinary_file(current) or not os.path.samestat(original, current)
                or current.st_size != size or current.st_mtime_ns != original.st_mtime_ns):
            return 0
        os.replace(tmp_path, path)
        tmp_path = None
        return size - len(new_data)
    except OSError:
        return 0
    finally:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink()


def append_ai_index_log(logs_dir, line, *, max_log_mb=None, data_dir=None):
    if not logs_dir:
        return
    logs_path = Path(logs_dir)
    if max_log_mb is None:
        max_log_mb = load_log_config(data_dir)['max_log_mb'] if data_dir else DEFAULT_MAX_LOG_MB
    limit_mb = validate_max_log_mb(max_log_mb)
    max_file_bytes = max(1024 * 1024, (limit_mb * 1024 * 1024) // 4)
    stamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    clean_line = str(line).replace('\r', ' ').replace('\n', ' ')
    entry = f'{stamp} {clean_line}\n'.encode('utf-8', errors='replace')
    with _LOCK, suppress(PermissionError):
        target = logs_path / 'ai-index.log'
        if not _safe_non_symlink_chain(logs_path, target, missing=True):
            return
        logs_path.mkdir(parents=True, exist_ok=True)
        with target.open('ab') as stream:
            if not _ordinary_file(os.fstat(stream.fileno())):
                return
            stream.write(entry)
            size = stream.tell()
        if size > max_file_bytes:
            _trim_file_keep_newest(target, max_file_bytes)


def _walk_ordinary_files(logs_path):
    files = []
    if not _safe_non_symlink_chain(logs_path, logs_path):
        return files
    pending = [logs_path]
    while pending:
        directory = pending.pop()
        try:
            children = list(directory.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                info = child.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode) and not _linked(info):
                pending.append(child)
            elif _ordinary_file(info):
                files.append((child, info.st_size, info.st_mtime))
    return files


def _prune_candidates(logs_path, active):
    candidates = []
    try:
        children = list(logs_path.iterdir())
    except OSError:
        return candidates
    for child in children:
        try:
            info = child.stat(follow_symlinks=False)
            if _STARTUP_LOG.fullmatch(child.name) and _ordinary_file(info):
                candidates.append((info.st_mtime, None, [(child, info)]))
                continue
            if (not _SESSION.fullmatch(child.name) or not stat.S_ISDIR(info.st_mode)
                    or _linked(info) or child.resolve() == active):
                continue
            # A filtered walk would hide unsafe siblings and incomplete listings.
            files = []
            latest = info.st_mtime
            for path in child.iterdir():
                entry = path.stat(follow_symlinks=False)
                if not path.name.endswith(('.log', '.log.bak')) or not _ordinary_file(entry):
                    break
                files.append((path, entry))
                latest = max(latest, entry.st_mtime)
            else:
                candidates.append((latest, child, files))
        except OSError:
            continue
    return sorted(candidates, key=lambda item: item[0])


def enforce_log_limit(logs_dir, max_log_mb, *, active_session_dir=None, clear_old=False):
    limit_mb = validate_max_log_mb(max_log_mb)
    max_bytes = limit_mb * 1024 * 1024
    logs_path = Path(logs_dir)
    pruned = 0
    with _LOCK:
        total_bytes = sum(sz for _, sz, _ in _walk_ordinary_files(logs_path))
        if (clear_old or total_bytes > max_bytes) and _safe_non_symlink_chain(logs_path, logs_path):
            active = Path(active_session_dir).resolve() if active_session_dir else None
            for _, session, files in _prune_candidates(logs_path, active):
                if not clear_old and total_bytes <= max_bytes:
                    break
                try:
                    if session is not None and (not _safe_non_symlink_chain(session, session)
                            or set(session.iterdir()) != {path for path, _ in files}):
                        continue
                    for path, original in files:
                        if not _safe_non_symlink_chain(logs_path, path):
                            break
                        current = path.stat(follow_symlinks=False)
                        if not _ordinary_file(current) or not os.path.samestat(original, current):
                            break
                        path.unlink()
                        total_bytes -= original.st_size
                        pruned += 1
                    else:
                        if session is not None:
                            session.rmdir()
                except OSError:
                    continue
            cap = 16384 if clear_old else max(65536, max_bytes // 4)
            for name in ('ai-index.log', 'winui.log'):
                if not clear_old and total_bytes <= max_bytes:
                    break
                total_bytes -= _trim_file_keep_newest(logs_path / name, cap)
            total_bytes = sum(sz for _, sz, _ in _walk_ordinary_files(logs_path))
    return {'total_bytes': total_bytes, 'pruned_files': pruned, 'max_log_mb': limit_mb}


def list_logs(logs_dir, *, active_session_dir=None, limit=40):
    logs_path = Path(logs_dir)
    active_resolved = Path(active_session_dir).resolve() if active_session_dir else None
    all_files = _walk_ordinary_files(logs_path)
    total_bytes = sum(sz for _, sz, _ in all_files)
    entries = []
    for fp, sz, mt in all_files:
        if fp.suffix.lower() != '.log':
            continue
        rel = fp.relative_to(logs_path).as_posix()
        is_active = active_resolved is not None and fp.absolute().is_relative_to(active_resolved)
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
    if not _safe_non_symlink_chain(logs_path, logs_path):
        raise FileNotFoundError('Log directory missing')
    resolved_root = logs_path.resolve()
    target = logs_path.joinpath(*file_id.split('/'))
    if not _safe_non_symlink_chain(logs_path, target, missing=True):
        raise ValueError('Unsafe log path')
    try:
        resolved_target = target.resolve(strict=True)
        resolved_target.relative_to(resolved_root)
    except (OSError, ValueError) as exc:
        raise FileNotFoundError('Log file not found') from exc
    with resolved_target.open('rb') as stream:
        info = os.fstat(stream.fileno())
        if not _ordinary_file(info):
            raise ValueError('Unsafe log path')
        size = info.st_size
        read_len = min(size, max_bytes)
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
