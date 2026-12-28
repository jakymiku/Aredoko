"""Query categories are independent of persistent media classifications."""
from library_index import TYPES

QUERY_KINDS = frozenset(TYPES) | {'compressed'}
CANONICAL_KINDS = ('book', 'image', 'video', 'audio', 'compressed', 'material')
CANONICAL_QUERY_KINDS = ('book', 'image', 'video', 'audio', 'compressed', 'archive', 'material')


def parse_kinds(kind):
    """Parse empty string, single kind, or comma-separated unique valid kinds."""
    if not isinstance(kind, str):
        raise ValueError('Invalid media filter')
    if not kind:
        return ()
    parts = kind.split(',')
    if len(parts) > len(QUERY_KINDS) or any(part not in QUERY_KINDS for part in parts) or len(set(parts)) != len(parts):
        raise ValueError('Invalid media filter')
    return tuple(parts)


def kind_clause(kind):
    kinds = parse_kinds(kind)
    if not kinds:
        return [], []
    if len(kinds) == 1:
        single = kinds[0]
        if single == 'compressed':
            # Retain book=CBZ/PDF/EPUB and legacy archive=ZIP in storage/API rows.
            # Exact suffix comparison handles upper-case CBZ without wildcard paths.
            return ["(i.kind='archive' OR (i.kind='book' AND lower(substr(l.relative_path,-4))='.cbz'))"], []
        return ['i.kind=?'], [single]
    atoms, params = [], []
    for single in kinds:
        if single == 'compressed':
            atoms.append("(i.kind='archive' OR (i.kind='book' AND lower(substr(l.relative_path,-4))='.cbz'))")
        else:
            atoms.append('i.kind=?')
            params.append(single)
    return ['(' + ' OR '.join(atoms) + ')'], params


def normalize_tag_filter(tag):
    """Validate an optional confirmed-tag filter without partial or word splitting."""
    if tag is None:
        return None
    if type(tag) is not str:
        raise ValueError('Invalid tag filter')
    value = tag.strip()
    if not 1 <= len(value) <= 60:
        raise ValueError('Tag filter must contain 1 to 60 characters')
    return value


def tag_clause(tag=None):
    """Exact SQL predicate against confirmed i.tags JSON array."""
    value = normalize_tag_filter(tag)
    if value is None:
        return [], []
    return ['json_valid(i.tags) AND EXISTS(SELECT 1 FROM json_each(i.tags) jt WHERE jt.value=?)'], [value]
