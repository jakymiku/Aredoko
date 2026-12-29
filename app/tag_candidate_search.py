"""Explicit latest-batch pending-label search. Never modifies confirmed tags."""
import json
from shelves import shelf_clause
from previews import PreviewBusyError, PreviewUnavailable, ReaderChanged
from media_filters import QUERY_KINDS,kind_clause,parse_kinds,tag_clause
from production import _exclude_matcher
from search_terms import normalize, split_terms


def validate_candidate_search(query='', kind='', view='all', page=0, root_ids=None, shelf=None, model=None, shelf_ids=None, tag=None):
    try:
        parse_kinds(kind)
    except ValueError as error:
        raise ValueError('Invalid candidate search') from error
    if not isinstance(query,str) or len(query)>300 or view not in ('all','favorites','unreviewed','shelf'):
        raise ValueError('Invalid candidate search')
    if type(page) is not int or not 0<=page<=1000000:raise ValueError('Invalid page')
    if shelf is not None and (not isinstance(shelf,str) or len(shelf)>80):raise ValueError('Invalid shelf')
    if model is not None and (not isinstance(model,str) or not 1<=len(model)<=256):raise ValueError('Invalid model')
    if root_ids is not None:
        if (type(root_ids) is not list or not 1<=len(root_ids)<=256 or
            any(type(i) is not int or not 1<=i<=9223372036854775807 for i in root_ids) or len(set(root_ids))!=len(root_ids)):
            raise ValueError('Invalid roots')
        root_ids=sorted(root_ids)
    shelf_clause(shelf,shelf_ids)
    tag_clause(tag)
    terms=split_terms(query)
    return terms


def search_candidates(service, query='', kind='', view='all', page=0, root_ids=None, shelf=None, model=None, shelf_ids=None, tag=None,
                      *, result_sink=None, cancelled=None):
    terms=validate_candidate_search(query,kind,view,page,root_ids,shelf,model,shelf_ids,tag)
    catalog=service.catalog
    # Snapshot the DB scope and bounded page source checks against root edits.
    # No model is called; only these <=60 sources are checked for freshness.
    with catalog.connect() as db:
        if cancelled is not None:
            db.set_progress_handler(lambda: int(cancelled()), 1000)
        with catalog._guard:
            db.create_function('candidate_normalize',1,normalize,deterministic=True)
            where=["l.status='present'",'l.root_id IN (SELECT id FROM library_roots WHERE enabled=1)',
                   'b.id=(SELECT max(latest.id) FROM tag_proposal_batches latest WHERE latest.item_id=i.id)',
                   "EXISTS(SELECT 1 FROM tag_proposals p WHERE p.batch_id=b.id AND p.state='pending')"]
            values=[]
            rules=dict(db.execute('SELECT id,excludes_json FROM library_roots WHERE enabled=1'))
            if root_ids is not None:
                if any(rid not in rules for rid in root_ids):raise ValueError('Unknown registered root')
                placeholders=','.join('?' for _ in root_ids)
                where.append(f'l.root_id IN ({placeholders})');values.extend(root_ids)
            relevant_ids=rules.keys() if root_ids is None else root_ids
            matchers={rid:_exclude_matcher(json.loads(rules[rid])) for rid in relevant_ids if rules[rid]!='[]'}
            excluded_roots=[rid for rid,matcher in matchers.items() if matcher is not None]
            if excluded_roots:
                db.create_function('aredoko_location_visible',2,lambda root,path:int(root in rules and (matchers.get(root) is None or not matchers[root](path))),deterministic=True)
                if len(excluded_roots)==len(relevant_ids):
                    where.append('aredoko_location_visible(l.root_id,l.relative_path)=1')
                else:
                    marks=','.join('?' for _ in excluded_roots)
                    where.append(f'(l.root_id NOT IN ({marks}) OR aredoko_location_visible(l.root_id,l.relative_path)=1)')
                    values.extend(excluded_roots)
            clauses,parameters=kind_clause(kind);where.extend(clauses);values.extend(parameters)
            where.extend({'all':[],'favorites':['i.favorite=1'],'unreviewed':['i.reviewed=0'],'shelf':["i.shelf<>''"]}[view])
            shelf_where,shelf_values=shelf_clause(shelf,shelf_ids)
            where.extend(shelf_where);values.extend(shelf_values)
            tag_where,tag_values=tag_clause(tag)
            where.extend(tag_where);values.extend(tag_values)
            if model is not None:where.append("json_extract(b.producer_json,'$.model')=?");values.append(model)
            for term in terms:
                where.append("EXISTS(SELECT 1 FROM tag_proposals p WHERE p.batch_id=b.id AND p.state='pending' AND instr(candidate_normalize(p.tag),?)>0)")
                values.append(term)
            clause=catalog.JOIN+' JOIN tag_proposal_batches b ON b.item_id=i.id WHERE '+' AND '.join(where)
            total=db.execute('SELECT count(*)'+clause,values).fetchone()[0]
            select=('SELECT '+catalog.FIELDS+',b.id AS batch_id,b.source_revision,b.producer_json,b.evidence_json'
                    +clause+' ORDER BY i.id')

            def render(rows,number):
                tags_by_batch={r['batch_id']:[] for r in rows}
                if rows:
                    marks=','.join('?' for _ in rows)
                    for batch_id,label in db.execute(
                            f"SELECT batch_id,tag FROM tag_proposals WHERE batch_id IN ({marks}) AND state='pending' ORDER BY batch_id,id",
                            list(tags_by_batch)):
                        if not terms or any(term in normalize(label) for term in terms):
                            tags_by_batch[batch_id].append(label)
                    # As in PageIndex.states, fetch locations once and verify each
                    # handle independently, even when one source is stale or busy.
                    locations={r['item_id']:r for r in db.execute(
                        'SELECT m.item_id,l.*,r.path,r.excludes_json FROM item_locations m '
                        'JOIN library_locations l ON l.id=m.location_id '
                        f'JOIN library_roots r ON r.id=l.root_id WHERE r.enabled=1 AND m.item_id IN ({marks})',
                        [r['id'] for r in rows])}
                root_cache={}
                items=[]
                for raw in rows:
                    row=dict(raw)
                    batch_id=row.pop('batch_id');revision=row.pop('source_revision')
                    producer=json.loads(row.pop('producer_json'));evidence=json.loads(row.pop('evidence_json'))
                    item=catalog.item(row)
                    try:
                        source=service.previews._read(item['id'],operation='tag_source',
                            row=locations.get(item['id']),row_loaded=True,root_cache=root_cache)
                        state='current' if source['revision']==revision else 'stale'
                    except ReaderChanged:state='stale'
                    except PreviewBusyError:state='unverified'
                    except (PreviewUnavailable,OSError):state='unavailable'
                    item['proposal_match']={'batch_id':batch_id,'source_revision':revision,'source_state':state,
                                            'state':'pending','tags':tags_by_batch[batch_id],'producer':producer,'evidence':evidence}
                    items.append(item)
                return {'total':total,'page':number,'limit':60,'search_mode':'pending-proposals','items':items}

            if result_sink is None:
                return render(db.execute(select+' LIMIT 60 OFFSET ?',values+[page*60]).fetchall(),page)
            cursor=db.execute(select,values)
        next_page=0
        def read_page(number):
            nonlocal next_page
            if type(number) is not int or number!=next_page:
                raise ValueError('Result cursor must be consumed sequentially')
            next_page+=1
            with catalog._guard:
                return render(cursor.fetchmany(60),number)
        try:
            return result_sink(read_page)
        finally:
            cursor.close()
