# Repolindo 0.0.1-exp7 query parser; adapted local FTS5 catalogue.
# GPL-3.0-or-later
import re, sqlite3
from contextlib import closing
_QUERY_PART_RE = re.compile(r'"([^"\n]+)"|([^\s"\n]+)')
_WORD_RE = re.compile(r"[\w.+:/@-]+", re.UNICODE)
class SearchError(RuntimeError): pass

def _safe_match_query(text: str) -> tuple[str, list[str]]:
    raw = str(text or "").strip()
    if not raw:
        raise SearchError("Enter search text.")
    clauses: list[str] = []
    display_terms: list[str] = []
    for match in _QUERY_PART_RE.finditer(raw):
        quoted = match.group(1)
        unquoted = match.group(2)
        if quoted is not None:
            words = _WORD_RE.findall(quoted)
            if not words:
                continue
            phrase = " ".join(words)
            clauses.append('"' + phrase.replace('"', '""') + '"')
            display_terms.append(phrase)
        elif unquoted is not None:
            words = _WORD_RE.findall(unquoted)
            for word in words:
                clauses.append('"' + word.replace('"', '""') + '"')
                display_terms.append(word)
    if not clauses:
        raise SearchError("Search text does not contain searchable terms.")
    return " AND ".join(clauses), display_terms



from pathlib import Path
from contextlib import contextmanager
import os, tempfile, shutil, fcntl, json, time, hashlib
from collections import OrderedDict
from threading import RLock
from .discovery_engine import discover, manual_paths, confirmed_absent, SOURCE_ERRORS, source_evidence, source_unchanged, MAX_RECORDS
from .library_engine import render_manual, check_stop, Stopped, LibraryError, capture_directory
from .export_engine import InternalStorage, StorageError, _identity

SCHEMA=4
MAX_BODY_BYTES=8*1024*1024
MAX_TOTAL_BYTES=2*1024**3
MAX_DB_BYTES=8*1024**3
VALIDATION_CACHE=OrderedDict()
_VALIDATION_LOCK=RLock()
DOCUMENT_COLUMNS=("id","name","section","description","path","target","signature","body","error")
@contextmanager
def connect(path,readonly=True):
    if readonly and any(os.path.lexists(str(path)+suffix) for suffix in ('-wal','-shm','-journal')):
        raise sqlite3.OperationalError('Active catalogue has SQLite auxiliary files; read access refused')
    db=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro&immutable=1',uri=True) if readonly else sqlite3.connect(path)
    db.row_factory=sqlite3.Row
    try:
        db.execute("PRAGMA temp_store=MEMORY")
        yield db
    finally:
        try: db.set_progress_handler(None,0)
        finally: db.close()

def _db_key(path):
    result=[]
    for suffix in ('','-wal','-shm','-journal'):
        try:
            st=Path(str(path)+suffix).stat()
            result.append((st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns))
        except FileNotFoundError: result.append(None)
    return tuple(result)


def _valid_stored_path(value, *, directory=False):
    # Validate stored Linux path syntax only, not current filesystem state.
    # Missing, inaccessible and external paths can be legitimate historical data.
    if not isinstance(value,str) or not value or '\x00' in value or not Path(value).is_absolute():
        return False
    return directory or value.rsplit('/',1)[-1] not in ('','.','..')


def _validate(db, *, stop=None):
    schema=db.execute('PRAGMA user_version').fetchone()[0]
    def outcome(state, detail, usable=False, fts=False):
        return dict(state=state,detail=detail,usable=usable,fts=fts,schema=schema)
    if schema not in (1,2,3,SCHEMA): return outcome('Incompatible','Unsupported schema')
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required={'documents','sources'} | ({'acquisition'} if schema>=2 else set())
    if not required <= tables: return outcome('Damaged','Required catalogue table missing')
    if 'path' not in {r[1] for r in db.execute('PRAGMA table_info(sources)')}: return outcome('Damaged','Required source column missing')
    for row in db.execute('SELECT path FROM sources'):
        if not _valid_stored_path(row[0],directory=True): return outcome('Damaged',f'Invalid recorded source directory: {row[0]!r}')
    columns={r[1] for r in db.execute('PRAGMA table_info(documents)')}
    if not set(DOCUMENT_COLUMNS) <= columns:
        return outcome('Damaged','Required document column missing')
    integrity=[r[0] for r in db.execute('PRAGMA quick_check')]
    # Newer SQLite versions report virtual-table corruption in quick_check.
    # A known FTS-only failure does not make the primary documents unreadable.
    fts_damaged=integrity==['malformed inverted index for FTS5 table main.manual_fts']
    if integrity!=['ok'] and not fts_damaged:
        return outcome('Damaged','SQLite structural integrity failed')
    count=readable=retained=total_bytes=0
    seen=set()
    for r in db.execute("SELECT id,name,section,description,path,target,signature,error,typeof(body) AS body_type,length(CAST(body AS BLOB)) AS size FROM documents"):
        if stop is not None: check_stop(stop)
        ident=r['id']
        if not isinstance(ident,str) or not ident.strip() or '\x00' in ident or ident in seen:
            return outcome('Damaged',f'Invalid or duplicate document identity: {ident!r}')
        for field in ('path','target'):
            if not _valid_stored_path(r[field]):
                return outcome('Damaged',f'Invalid document {field} for record {ident!r}: {r[field]!r}')
        if r['body_type']!='text' or not all(isinstance(r[k],str) for k in DOCUMENT_COLUMNS if k!='body'):
            return outcome('Damaged',f'Invalid document field type for record {ident!r}')
        # Current records use the source pathname digest, not the resolved
        # target. Keep older opaque identities readable for legacy compatibility.
        if schema>=3 and ident!=hashlib.sha256(os.fsencode(r['path'])).hexdigest():
            return outcome('Damaged',f'Invalid document identity {ident!r}: does not match source path {r["path"]!r}')
        seen.add(ident); count+=1
        if count>MAX_RECORDS: return outcome('Damaged','Catalogue record limit exceeded')
        size=r['size']; total_bytes+=size
        if size>MAX_BODY_BYTES or total_bytes>MAX_TOTAL_BYTES: return outcome('Damaged','Rendered content limit exceeded')
        if size: readable+=1; retained+=bool(r['error'])
    if schema>=2:
        try:
            reports=db.execute('SELECT report FROM acquisition').fetchall()
            if len(reports)!=1: raise ValueError('Invalid report count')
            report=json.loads(reports[0][0]); counts=report['counts']
            if not isinstance(report['timestamp_ns'],int) or not all(isinstance(report[k],list) for k in ('warnings','directories','outcomes')): raise ValueError('Invalid report fields')
            if not all(isinstance(w,str) for w in report['warnings']): raise ValueError('Invalid warning')
            if not all(isinstance(x,dict) and all(isinstance(x.get(k),str) for k in ('path','state','detail')) for field in ('directories','outcomes') for x in report[field]): raise ValueError('Invalid acquisition entry')
            for field in ('directories','outcomes'):
                for entry in report[field]:
                    if not _valid_stored_path(entry['path'],directory=field=='directories'):
                        return outcome('Damaged',f'Invalid acquisition {field} path: {entry["path"]!r}')
            for field in ('roots','explicit_roots'):
                if field in report:
                    if not isinstance(report[field],list): return outcome('Damaged',f'Invalid acquisition {field} list')
                    for root in report[field]:
                        if not _valid_stored_path(root,directory=True):
                            return outcome('Damaged',f'Invalid acquisition {field} directory: {root!r}')
            if not all(type(counts.get(k)) is int and counts[k]>=0 for k in ('total','readable','retained','unavailable','updated','removed','reused','warnings','failed')): raise ValueError('Invalid acquisition count')
            if counts['failed']!=retained+count-readable or counts['warnings']!=len(report['warnings']): raise ValueError('Invalid failure count')
            if any(counts[k]!=v for k,v in [('total',count),('readable',readable),('retained',retained),('unavailable',count-readable)]): raise ValueError('Inconsistent counts')
        except (ValueError,TypeError,KeyError,IndexError): return outcome('Damaged','Invalid acquisition diagnostics')
    if fts_damaged:
        return outcome('Damaged','SQLite reported a malformed FTS index',True)
    fts='manual_fts' in tables
    if schema>=2 and type(counts.get('fts')) is not bool:
        return outcome('Damaged','Invalid index availability metadata',True)
    if schema>=2 and counts['fts']!=fts:
        return outcome('Damaged','Expected search index missing or unexpected',True)
    if fts:
        try:
            if db.execute('SELECT count(*) FROM manual_fts').fetchone()[0]!=count:
                return outcome('Damaged','Search index record count differs',True)
        except sqlite3.Error as exc:
            return outcome('Damaged',f'FTS validation failed: {exc}',True)
    if schema<SCHEMA:
        return outcome('Legacy','Legacy catalogue; upgrade on next successful scan',True,fts)
    if not fts:
        return outcome('Ready — Fallback','Intentional non-FTS5 catalogue',True)
    return outcome('Ready','Catalogue and search index available',True,True)


def validation(path, *, force=False, stop=None):
    path=Path(path).absolute()
    try:
        key=_db_key(path)
        if key[0] is None: return dict(state='Not Indexed',detail='No catalogue',usable=False,fts=False,schema=None)
        with _VALIDATION_LOCK:
            cached=VALIDATION_CACHE.get(str(path))
            if not force and cached and cached[0]==key: return dict(cached[1])
        if key[0][2]>MAX_DB_BYTES: raise LibraryError('Database size limit exceeded')
        with connect(path) as db:
            _interruptible(db,stop)
            result=_validate(db,stop=stop)
        if stop is not None: check_stop(stop)
        if _db_key(path)!=key: return dict(state='Stale',detail='Database changed during validation',usable=False,fts=False,schema=None)
        with _VALIDATION_LOCK:
            VALIDATION_CACHE[str(path)]=(key,result); VALIDATION_CACHE.move_to_end(str(path))
            while len(VALIDATION_CACHE)>8: VALIDATION_CACHE.popitem(last=False)
        return dict(result)
    except Stopped: raise
    except (sqlite3.Error,OSError,ValueError,LibraryError) as exc:
        if stop is not None: check_stop(stop)
        return dict(state='Unreadable' if isinstance(exc,PermissionError) else 'Damaged',detail=str(exc),usable=False,fts=False,schema=None)


def valid(path):
    # A valid readable catalogue may have a damaged derived search index.
    return validation(path)['usable']


def description(text):
    lines=text.splitlines()
    for i,line in enumerate(lines):
        if line.strip()=='NAME':
            parts=[]
            for part in lines[i+1:]:
                if not part.strip():
                    if parts: break
                    continue
                if part==part.strip() and part.isupper(): break
                parts.append(part.strip())
            value=' '.join(parts)
            return re.split(r'\s+[-–—]\s+',value,maxsplit=1)[-1][:600]
    return ''

def _diagnostic_snapshot(report):
    # Directory entry sets are transient deletion evidence, not persisted.
    return {key: value for key, value in report.items() if key != 'listed'}


def _record_attempt(path, report, state, message, storage):
    storage.verify(refresh=True)
    payload = dict(_diagnostic_snapshot(report), state=state, message=message,
                   timestamp_ns=time.time_ns())
    fd, name = tempfile.mkstemp(prefix='attempt-', suffix='.json', dir=path.parent)
    identity=_identity(os.fstat(fd))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=True)
            stream.flush()
            os.fsync(stream.fileno())
        storage.verify(refresh=True,extra=(Path(name),))
        storage.replace_owned(Path(name),path.parent/'last-attempt.json',identity)
    finally:
        storage.remove_owned(Path(name),identity)


def scan(path,stop,progress=lambda *a:None,roots=None,renderer=render_manual):
    path=Path(path)
    report = {'warnings': [], 'directories': []}
    check_stop(stop)
    # Resolve all configured paths before any directory or lock is created.
    configured=manual_paths(report,stop)
    if report.get('path_failure'):
        raise LibraryError(f"Cannot establish configured manual paths: {report['path_failure']}. Acquisition storage rejected; acquisition not started.")
    if roots is None: roots=configured
    else:
        roots=list(roots); report['explicit_roots']=[str(Path(r).absolute()) for r in roots]
    protected_roots=list(dict.fromkeys([*configured,*roots]))
    storage=None
    started=False
    try:
        storage=InternalStorage(path,protected_roots,stop)
        storage.create()
        storage.verify()
        fd=os.open('scan.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,0o600,dir_fd=storage.parent_fd)
        with os.fdopen(fd,'a+b') as lock:
            storage.verify()
            if os.fstat(lock.fileno()).st_nlink!=1 or _identity(os.fstat(lock.fileno()))!=_identity((path.parent/'scan.lock').lstat()):
                raise StorageError('Unsafe storage location: scan lock changed.')
            try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError: raise LibraryError('Another Manpage Explorer scan is active.')
            started=True
            try:
                with capture_directory(path.parent,storage.verify_capture):
                    return _scan(path,stop,progress,roots,renderer,report,storage)
            except StorageError: raise
            except Exception as exc:
                if isinstance(exc,sqlite3.Error) and stop.is_set(): exc=Stopped('Scan stopped')
                try: _record_attempt(path,report,'Cancelled' if isinstance(exc,Stopped) else 'Failed',str(exc),storage)
                except (OSError,ValueError) as diagnostic_error:
                    if not isinstance(exc,Stopped): raise LibraryError(f'{exc}; could not save attempt diagnostics: {diagnostic_error}') from exc
                raise exc
    except StorageError as exc:
        phase='acquisition stopped' if started else 'acquisition not started'
        raise LibraryError(f'{exc} Acquisition storage rejected; {phase}.') from exc
    finally:
        if storage is not None:storage.close()


def _scan(path,stop,progress,roots,renderer,report,storage):
    path=Path(path); check_stop(stop)
    if renderer is render_manual and not shutil.which('man'): raise LibraryError("Install the native 'man' formatter before scanning.")
    storage.verify()
    initial_key=_db_key(path)
    status=validation(path,stop=stop)
    if status['state']!='Not Indexed' and not status['usable']:
        raise LibraryError(f"Existing catalogue {status['state']}: {status['detail']}; preserved for recovery.")
    progress('Discovering local manpages…',0,0)
    if not roots: raise LibraryError('No configured manual paths found')
    records,warnings=discover(roots,stop,report)
    if not any(d['state']=='Accessible' for d in report['directories']):
        raise LibraryError('No accessible manual directories; previous index preserved.')
    old_key=_db_key(path)
    if initial_key!=old_key: raise LibraryError('Active catalogue changed during discovery')
    if any(x is not None for x in old_key[1:]): raise LibraryError('Active catalogue has SQLite auxiliary files; replacement unsafe')
    old_size=old_key[0][2] if old_key[0] else 0
    if shutil.disk_usage(path.parent).free < old_size+16*1024**2: raise LibraryError('Insufficient staging disk space')
    storage.verify(refresh=True)
    fd,tmp=tempfile.mkstemp(prefix='scan-',suffix='.sqlite3',dir=path.parent); stage_identity=_identity(os.fstat(fd)); os.close(fd)
    stage_files=tuple(Path(tmp+s) for s in ('','-journal','-wal','-shm'))
    old=None; failed=reused=retained=unavailable=updated=removed=added=rendered=fts_updates=fts_removed=0
    try:
        previous={}; old_roots=[]
        if status['usable']:
            old=sqlite3.connect(path.resolve().as_uri()+'?mode=ro&immutable=1',uri=True); old.row_factory=sqlite3.Row
            old.execute('PRAGMA temp_store=MEMORY'); old.execute('BEGIN')
            previous={r['id']:dict(r) for r in old.execute('SELECT id,name,section,path,target,signature,error FROM documents')}
            old_roots=[r[0] for r in old.execute('SELECT path FROM sources')]
        found={r['id'] for r in records}; deleted=[]
        for ident,prior in previous.items():
            check_stop(stop)
            if ident in found: continue
            if confirmed_absent(prior['path'],report): deleted.append(ident); removed+=1; continue
            reason=('Manual path discovery failed; absence cannot be confirmed' if report.get('path_failure') else 'Source outside current scope or not successfully inspected; absence cannot be confirmed')
            records.append(dict(prior,root='',signature='',error=reason))
        if len(records)>MAX_RECORDS: raise LibraryError('Catalogue record limit exceeded')
        protection_roots=list(dict.fromkeys([str(Path(r).absolute()) for r in roots]+report.get('roots',[])+old_roots))
        for root in old_roots:
            if root not in report.get('roots',[]) and root not in [d['path'] for d in report['directories']]:
                report['directories'].append(dict(path=root,state='Outside current configured scope',detail='Previously recorded source directory'))
        report['outcomes']=[]
        storage.verify(extra=stage_files)
        with connect(tmp,False) as db:
            copied=old is not None and status['schema']==SCHEMA and status['state']!='Damaged'
            if copied:
                def backup_progress(*args): check_stop(stop)
                old.backup(db,pages=256,progress=backup_progress)
            else:
                db.executescript('CREATE TABLE documents(id TEXT PRIMARY KEY,name TEXT,section TEXT,description TEXT,path TEXT,target TEXT,signature TEXT,body TEXT,error TEXT); CREATE TABLE sources(path TEXT); CREATE TABLE acquisition(report TEXT NOT NULL);')
            _interruptible(db,stop)
            db.execute('PRAGMA journal_mode=DELETE')
            db.execute(f'PRAGMA max_page_count={MAX_DB_BYTES//db.execute("PRAGMA page_size").fetchone()[0]}')
            db.execute(f'PRAGMA user_version={SCHEMA}')
            # A copied FTS index must pass its own native integrity check before reuse.
            rebuild=status['state']!='Ready'
            if not rebuild:
                try: db.execute("INSERT INTO manual_fts(manual_fts) VALUES('integrity-check')")
                except sqlite3.Error: rebuild=True
            fts=True
            if rebuild:
                db.execute('DROP TABLE IF EXISTS manual_fts')
                try: db.execute('CREATE VIRTUAL TABLE manual_fts USING fts5(id UNINDEXED,name,description,body)')
                except sqlite3.OperationalError as exc:
                    if 'no such module' not in str(exc).lower(): raise
                    fts=False
            for ident in deleted:
                db.execute('DELETE FROM documents WHERE id=?',(ident,))
                if fts and not rebuild: db.execute('DELETE FROM manual_fts WHERE id=?',(ident,)); fts_removed+=1
            db.execute('DELETE FROM sources'); db.executemany('INSERT INTO sources VALUES (?)',[(r,) for r in protection_roots])
            total_bytes=0; canonical=[Path(r) for r in report.get('roots',[])]
            for i,r in enumerate(records):
                check_stop(stop)
                storage.check_stage(stage_files,stage_identity)
                body=''; error=r.get('error',''); prior=None
                if r['id'] in previous: prior=old.execute('SELECT * FROM documents WHERE id=?',(r['id'],)).fetchone()
                signature=r['signature']; target=r['target']
                if not error:
                    try:
                        if not source_unchanged(signature,stop):
                            resolved,signature=source_evidence(r['path'],r['root'],canonical,stop)
                            target=str(resolved)
                    except Stopped: raise
                    except SOURCE_ERRORS as exc:
                        error=f"Source revalidation failed: {str(exc)[:900] or type(exc).__name__}"
                if not error and prior and status['schema'] in (3,SCHEMA) and not prior['error'] and prior['signature']==signature and prior['body']:
                    body=prior['body']; reused+=1
                elif not error:
                    try:
                        body=renderer(Path(target),r['root'],stop); rendered+=1
                        if not isinstance(body,str) or not body.strip(): raise LibraryError('No readable manual text')
                        if len(body.encode('utf-8'))>MAX_BODY_BYTES: raise LibraryError('Rendered document exceeds size limit')
                        if not source_unchanged(signature,stop): raise LibraryError('Manual source changed during rendering')
                        if prior and prior['body']: updated+=1
                    except Stopped: raise
                    except SOURCE_ERRORS as exc: error=str(exc)[:1000] or type(exc).__name__
                if error:
                    failed+=1
                    if prior and prior['body'] and prior['body'].strip():
                        body=prior['body']; signature=prior['signature']; target=prior['target']; retained+=1; state='Retained'
                    else: body=''; signature=''; unavailable+=1; state='Unavailable'
                    report['outcomes'].append(dict(path=r['path'],state=state,detail=error))
                storage.check_stage(stage_files,stage_identity)
                desc=description(body); total_bytes+=len(body.encode('utf-8'))
                if total_bytes>MAX_TOTAL_BYTES: raise LibraryError('Aggregate rendered content limit exceeded')
                values=(r['id'],r['name'],r['section'],desc,r['path'],target,signature,body,error)
                if not prior: added+=1
                if not copied or not prior or tuple(prior[k] for k in DOCUMENT_COLUMNS)!=values:
                    db.execute('INSERT INTO documents VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,section=excluded.section,description=excluded.description,path=excluded.path,target=excluded.target,signature=excluded.signature,body=excluded.body,error=excluded.error',values)
                indexed=(r['id'],r['name'],desc,body)
                if fts and (rebuild or not prior or tuple(prior[k] for k in ('id','name','description','body'))!=indexed):
                    if not rebuild and prior: db.execute('DELETE FROM manual_fts WHERE id=?',(r['id'],))
                    db.execute('INSERT INTO manual_fts VALUES (?,?,?,?)',indexed); fts_updates+=1
                if i%20==0 or i+1==len(records):
                    progress('Indexing manuals',i+1,len(records))
                    if shutil.disk_usage(path.parent).free<8*1024**2: raise LibraryError('Insufficient staging disk space')
            result=dict(total=len(records),failed=failed,reused=reused,warnings=len(warnings),fts=fts,readable=len(records)-unavailable,retained=retained,unavailable=unavailable,updated=updated,removed=removed,added=added,rendered=rendered,fts_updates=fts_updates,fts_removed=fts_removed,rebuild=bool(rebuild and fts))
            report['counts']=result
            if records and failed==len(records): raise LibraryError('No manual successfully acquired or reused; previous index preserved.')
            if not records and warnings: raise LibraryError('Discovery incomplete; previous index preserved.')
            storage.check_stage(stage_files,stage_identity)
            report['timestamp_ns']=time.time_ns()
            db.execute('DELETE FROM acquisition'); db.execute('INSERT INTO acquisition VALUES (?)',(json.dumps(_diagnostic_snapshot(report),ensure_ascii=True),))
            if fts: db.execute("INSERT INTO manual_fts(manual_fts) VALUES('integrity-check')")
            verdict=_validate(db,stop=stop)
            if verdict['state'] not in ('Ready','Ready — Fallback'): raise LibraryError('Index validation failed: '+verdict['detail'])
            db.commit()
        check_stop(stop)
        if _db_key(path)!=old_key: raise LibraryError('Active catalogue changed during scan; replacement cancelled')
        check_stop(stop)
        # Recheck configured roots as well as the original acquisition scope.
        current_paths={}
        latest_roots=manual_paths(current_paths,stop)
        if current_paths.get('path_failure'):
            raise StorageError('Cannot re-establish manual paths before activation: '+current_paths['path_failure'])
        storage.roots=tuple(dict.fromkeys([*storage.roots,*latest_roots]))
        storage.verify(refresh=True,extra=stage_files)
        if _db_key(path)!=old_key: raise LibraryError('Active catalogue changed during final storage validation')
        check_stop(stop)
        if _identity(Path(tmp).lstat())!=stage_identity: raise StorageError("Staging database identity changed")
        storage.replace_owned(Path(tmp),path,stage_identity)
        with _VALIDATION_LOCK: VALIDATION_CACHE.pop(str(path.absolute()),None)
        return result
    finally:
        if old: old.close()
        # SQLite owns auxiliary cleanup. Remove only our known staging inode.
        storage.remove_owned(Path(tmp),stage_identity)


def acquisition_details(path,stop=None):
    """Last committed report plus a distinct newer unsuccessful attempt."""
    path=Path(path); committed=None; attempt=None
    if validation(path,stop=stop)['usable']:
        with connect(path) as db:
            _interruptible(db,stop)
            if db.execute('PRAGMA user_version').fetchone()[0]>=2:
                row=db.execute('SELECT report FROM acquisition').fetchone()
                if row: committed=json.loads(row[0])
    try:
        with open(path.parent/'last-attempt.json',encoding='utf-8') as stream:
            attempt=json.load(stream)
    except FileNotFoundError:
        pass
    if attempt and committed and attempt['timestamp_ns']<=committed['timestamp_ns']:
        attempt=None
    return committed,attempt

# Search results are metadata only; bodies and snippets are fetched separately.
COLS="id,name,section,description,path,error,CASE WHEN length(body)>0 AND error='' THEN 'Available' WHEN length(body)>0 THEN 'Retained' ELSE 'Unavailable' END AS availability"
SORT_COLUMNS={'name','section','description','path','availability'}
RESULT_BATCH=200


def generation_key(path):
    return _db_key(path)


def _word_patterns(terms):
    # Approximate the default FTS tokenizer only in the non-FTS fallback.
    patterns=[]
    for term in terms:
        words=re.findall(r'[^\W_]+',term)
        if words:
            patterns.append(re.compile(r'(?<![^\W_])'+r'[\W_]+'.join(map(re.escape,words))+r'(?![^\W_])',re.IGNORECASE))
    return patterns


def _fallback_tier(patterns, name, description, body):
    if not patterns:return -1
    if all(p.search(description) for p in patterns):return 2
    return 3 if all(any(p.search(field) for field in (name,description,body)) for p in patterns) else -1


def _fallback_snippet(text, patterns):
    if not text or not patterns:return ''
    pattern=re.compile('|'.join(p.pattern for p in patterns),re.IGNORECASE)
    match=pattern.search(text)
    if not match:return ''
    start=max(0,match.start()-90); end=min(len(text),match.end()+140)
    return (('…' if start else '')+pattern.sub(lambda m:'['+m.group()+']',text[start:end][:320])+('…' if end<len(text) else ''))[:512]


def _query_parts(raw):
    try:return _safe_match_query(raw)
    except SearchError:return None,[]


def _name_tier(raw,name):
    name=name.casefold()
    return 0 if name==raw else 1 if raw and raw in name else 4


def _interruptible(db, stop):
    if stop is not None:
        db.set_progress_handler(lambda: int(stop.is_set()),1000)
        check_stop(stop)


def search_results(path, query='', section='', *, sort_column=None, reverse=False, stop=None):
    """FTS5 determines indexed matches; partial manual names remain accessible.

    Return complete metadata for sorting/export. Never transfer document bodies
    to the result list. Use word/phrase matching only for explicit fallback.
    """
    if stop is not None: check_stop(stop)
    key=generation_key(path); state=validation(path,stop=stop)
    if state['state']=='Not Indexed':
        return dict(rows=[],total=0,state=state,key=key)
    if not state['usable']: raise SearchError(f"Index {state['state']}: {state['detail']}")
    raw=query.strip().casefold(); name_query=raw.strip('"')
    exact=re.fullmatch(r'([^\s]+)\(([0-9][\w]*)\)',raw) or re.fullmatch(r'([0-9][\w]*)\s+([^\s]+)',raw)
    params=[section,section]; where='(?="" OR section=?)'
    order='name COLLATE NOCASE,section,path,id'; hits={}; ranks={}
    try:
        with connect(path) as db:
            _interruptible(db,stop)
            db.create_function('casefold',1,str.casefold)
            if exact:
                name,sec=exact.groups() if '(' in raw else exact.groups()[::-1]
                rows=[dict(r) for r in db.execute(f'SELECT {COLS} FROM documents WHERE {where} AND casefold(name)=? AND casefold(section)=? ORDER BY {order}',[*params,name,sec])]
            elif not raw:
                rows=[]
                for r in db.execute(f'SELECT {COLS} FROM documents WHERE {where} ORDER BY {order}',params):
                    if stop is not None:check_stop(stop)
                    rows.append(dict(r))
            else:
                match,terms=_query_parts(raw)
                if state['fts']:
                    descriptions=set()
                    if match:
                        for r in db.execute('SELECT id FROM manual_fts WHERE manual_fts MATCH ?',('description : ('+match+')',)):
                            if stop is not None:check_stop(stop)
                            descriptions.add(r[0])
                        for r in db.execute(f'SELECT d.*,bm25(manual_fts,0,8,4,1) AS score FROM (SELECT {COLS} FROM documents WHERE {where}) AS d JOIN manual_fts ON d.id=manual_fts.id WHERE manual_fts MATCH ?',[*params,match]):
                            if stop is not None:check_stop(stop)
                            row=dict(r); ident=row['id']; ranks[ident]=row.pop('score')
                            hits[ident]=(row,min(_name_tier(name_query,row['name']),2 if ident in descriptions else 3))
                    # The only substring matching in this path is manual names.
                    if name_query:
                        for r in db.execute(f'SELECT {COLS} FROM documents WHERE {where} AND instr(casefold(name),?)>0',[*params,name_query]):
                            if stop is not None:check_stop(stop)
                            row=dict(r); hits[row['id']]=(row,_name_tier(name_query,row['name']))
                else:
                    patterns=_word_patterns(terms)
                    def tier(n,d,b):
                        name_rank=_name_tier(name_query,n)
                        return name_rank if name_rank<2 else _fallback_tier(patterns,n,d,b)
                    db.create_function('match_tier',3,tier)
                    for r in db.execute(f'SELECT {COLS},match_tier(name,description,body) AS tier FROM documents WHERE {where} AND tier>=0',params):
                        if stop is not None:check_stop(stop)
                        row=dict(r); hits[row['id']]=(row,row.pop('tier'))
                rows=[row for row,tier in sorted(hits.values(),key=lambda item:(item[1],ranks.get(item[0]['id'],0),item[0]['name'].casefold(),item[0]['section'],item[0]['path'],item[0]['id']))]
            if sort_column in SORT_COLUMNS:
                rows.sort(key=lambda r:str(r.get(sort_column,'')).casefold(),reverse=reverse)
    except sqlite3.Error as exc:
        if stop is not None: check_stop(stop)
        raise SearchError(f'SQLite search failed: {exc}') from exc
    if stop is not None: check_stop(stop)
    if generation_key(path)!=key: raise SearchError('Catalogue changed during search')
    return dict(rows=rows,total=len(rows),state=state,key=key)


def matching_snippets(path, query, ids, key, stop=None):
    if not query.strip(): return {}
    if generation_key(path)!=key: raise SearchError('Catalogue changed before snippet retrieval')
    ids=list(ids)[:RESULT_BATCH]; result={}
    if not ids:return result
    raw=query.strip().casefold(); exact=re.fullmatch(r'([^\s]+)\(([0-9][\w]*)\)',raw) or re.fullmatch(r'([0-9][\w]*)\s+([^\s]+)',raw)
    state=validation(path,stop=stop)
    if not state['usable']: raise SearchError(f"Index {state['state']}: {state['detail']}")
    match,terms=_query_parts(raw); slots=','.join('?' for _ in ids)
    with connect(path) as db:
        _interruptible(db,stop)
        if not exact and state['fts'] and match:
            for row in db.execute(f"SELECT id,snippet(manual_fts,-1,'[',']',' … ',24) AS excerpt FROM manual_fts WHERE manual_fts MATCH ? AND id IN ({slots})",[match,*ids]):
                if stop is not None:check_stop(stop)
                result[row['id']]=row['excerpt'][:512]
        missing=[ident for ident in ids if ident not in result]
        if missing:
            slots=','.join('?' for _ in missing)
            fields='id,name,section' if exact or state['fts'] else 'id,name,section,description,body'
            patterns=_word_patterns(terms) if not exact and not state['fts'] else []
            for row in db.execute(f'SELECT {fields} FROM documents WHERE id IN ({slots})',missing):
                if stop is not None:check_stop(stop)
                if exact:excerpt=f"[{row['name']}({row['section']})]"
                elif state['fts']:excerpt=f"[{row['name']}]"
                else:excerpt=_fallback_snippet(row['body'],patterns) or _fallback_snippet(row['description'],patterns) or f"[{row['name']}]"
                result[row['id']]=excerpt
    if stop is not None:check_stop(stop)
    if generation_key(path)!=key: raise SearchError('Catalogue changed during snippet retrieval')
    return {ident:result[ident] for ident in ids if ident in result}


def catalogue(path,query='',section=''):
    # Backend compatibility API; UI uses the explicit result envelope.
    return search_results(path,query,section)['rows']

def read_page(path,ident):
    with connect(path) as db:
        row=db.execute('SELECT * FROM documents WHERE id=?',(ident,)).fetchone()
        if row is None: raise LibraryError('Manual no longer in catalogue')
        if not row['body']: raise LibraryError(row['error'] or 'No readable manual text')
        if not isinstance(row['body'],str): raise LibraryError('Invalid cached manual text')
        if len(row['body'].encode('utf-8'))>MAX_BODY_BYTES: raise LibraryError('Rendered document exceeds size limit')
        return row['body']

def sources(path,stop=None):
    if not validation(path,stop=stop)['usable']: return []
    with connect(path) as db:
        _interruptible(db,stop)
        return [r[0] for r in db.execute('SELECT path FROM sources')]


def reference_record(records, name, section, roots=()):
    """Readable targets first, then acquisition root precedence, then stable ties."""
    ordered=[Path(root) for root in roots if isinstance(root,str)]
    def priority(record):
        path=Path(record['path'])
        rank=next((i for i,root in enumerate(ordered) if path.is_relative_to(root)),len(ordered))
        state=record.get('availability','Available')
        return (state=='Unavailable',rank,state=='Retained',record['path'],record['id'])
    return min((r for r in records if r['name']==name and r['section']==section),key=priority,default=None)


def history_target(history, position, step, records):
    """Find the next readable record without changing the committed cursor."""
    if step not in (-1,1):raise ValueError('Invalid navigation direction')
    target=position+step
    while 0<=target<len(history):
        record=records.get(history[target])
        if record and record.get('availability')!='Unavailable':return target
        target+=step
    return None


def reconcile_history(history, position, records):
    """Remove absent identities while mapping the last committed cursor."""
    kept=[]; cursor=-1
    for i,ident in enumerate(history):
        if ident not in records:continue
        if not kept or kept[-1]!=ident:kept.append(ident)
        if i<=position:cursor=len(kept)-1
    return kept,cursor


def commit_history(history, position, ident, target=None):
    if target is not None:
        if not 0<=target<len(history) or history[target]!=ident:raise ValueError('Obsolete history target')
        return history,target
    if 0<=position<len(history) and history[position]==ident:return history,position
    entries=(history[:position+1]+[ident])[-200:]
    return entries,len(entries)-1


class LatestRequests:
    """Bounded coalescing mailbox shared by the Qt worker and its owner."""
    def __init__(self):
        from threading import Condition
        self.condition=Condition(); self.pending={}; self.active=None; self.closed=False
    def submit(self,kind,token,args):
        from threading import Event
        if kind not in ('search','page','snippets'): raise ValueError('Unknown read request')
        with self.condition:
            if self.closed:return False
            self.cancel(kind)
            self.pending[kind]=(kind,token,args,Event()); self.condition.notify_all(); return True
    def cancel(self,*kinds):
        with self.condition:
            for kind in kinds:
                old=self.pending.pop(kind,None)
                if old: old[3].set()
                if self.active and self.active[0]==kind: self.active[3].set()
            self.condition.notify_all()
    def close(self):
        with self.condition:
            self.closed=True
            self.cancel('search','page','snippets')
    def take(self,stop):
        with self.condition:
            if not self.pending and not stop.is_set() and not self.closed: self.condition.wait(timeout=.05)
            if stop.is_set() or self.closed or not self.pending: return None
            # Prefer the interactive page over additional snippet work.
            kind=next(k for k in ('search','page','snippets') if k in self.pending)
            self.active=self.pending.pop(kind); return self.active
    def complete(self,task):
        with self.condition:
            if self.active is task: self.active=None


def execute_read(path,kind,args,stop):
    """Read-only worker operations; all returned data belongs to one generation."""
    check_stop(stop)
    if kind=='search':
        query,section,sort_column,reverse,known_key=args
        result=search_results(path,query,section,sort_column=sort_column,reverse=reverse,stop=stop)
        key=result['key']; rows=result['rows']; result['positions']={r['id']:i for i,r in enumerate(rows)}
        if key!=known_key:
            all_rows=result if not query.strip() and not section and not sort_column else search_results(path,stop=stop)
            if all_rows['key']!=key: raise SearchError('Catalogue changed during inventory loading')
            result['catalogue']=all_rows['rows']; result['record_ids']={r['id'] for r in all_rows['rows']}
            result['sections']=sorted({r['section'] for r in all_rows['rows']},key=lambda s:(int(re.match(r'\d+',s).group()) if re.match(r'\d+',s) else 0,s))
            result['retained']=sum(r['availability']=='Retained' for r in all_rows['rows'])
            result['unavailable']=sum(r['availability']=='Unavailable' for r in all_rows['rows'])
            try: result['diagnostics']=(sources(path,stop),*acquisition_details(path,stop),None)
            except (OSError,sqlite3.Error,ValueError,KeyError,TypeError) as exc: result['diagnostics']=([],None,None,str(exc))
        result['snippets']=matching_snippets(path,query,[r['id'] for r in rows[:RESULT_BATCH]],key,stop) if rows and query.strip() else {}
        result['query']=query; result['section']=section
    elif kind=='page':
        ident,key=args
        if generation_key(path)!=key: raise SearchError('Catalogue changed before manual retrieval')
        try: result=dict(body=read_page(path,ident),error='',key=key,id=ident)
        except LibraryError as exc: result=dict(body='',error=str(exc),key=key,id=ident)
    elif kind=='snippets':
        query,ids,key=args
        result=dict(snippets=matching_snippets(path,query,ids,key,stop),key=key)
    else: raise ValueError('Unknown read request')
    check_stop(stop)
    if generation_key(path)!=result['key']:
        raise SearchError('Catalogue changed during retrieval')
    return result
