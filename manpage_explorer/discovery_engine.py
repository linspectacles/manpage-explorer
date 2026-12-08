# Local offline acquisition for LinSpectacles; GPL-3.0-or-later.
from pathlib import Path
import os, re, shutil, subprocess, stat, hashlib, gzip, bz2, lzma, zlib
import select, selectors, time, io, threading, json
from .library_engine import check_stop, Stopped, LibraryError, wait_process, reap_process, capture_environment

SECTION_DIR = re.compile(r'man([0-9][A-Za-z0-9]*)$')
COMPRESS = ('.gz', '.bz2', '.xz', '.lzma', '.zst', '.Z')
DEFAULT_ROOTS = ('/usr/local/share/man', '/usr/share/man', '/usr/local/man', '/usr/man')
LIMIT = 16 * 1024 * 1024
LZMA_MEMORY_LIMIT = 128 * 1024 * 1024
SOURCE_ERRORS = (OSError, ValueError, RuntimeError, EOFError, zlib.error, lzma.LZMAError)


def manual_paths(report=None, stop=None):
    """Keep configured roots even when inaccessible; do not hide manpath failure."""
    report = {} if report is None else report
    stop = stop if stop is not None else threading.Event()
    check_stop(stop)
    raw = ''
    tool = shutil.which('manpath')
    if tool:
        try:
            # No filesystem-backed temporary output before source protection is
            # known. Bound the preflight pipe buffers while retaining cancellation.
            with subprocess.Popen([tool], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, start_new_session=True) as proc:
                try:
                    deadline=time.monotonic()+5
                    buffers={proc.stdout:bytearray(),proc.stderr:bytearray()}
                    with selectors.DefaultSelector() as sel:
                        for stream,limit in ((proc.stdout,1024*1024),(proc.stderr,65536)):
                            sel.register(stream,selectors.EVENT_READ,limit)
                        while sel.get_map():
                            check_stop(stop)
                            remaining=deadline-time.monotonic()
                            if remaining<=0: raise LibraryError('Subprocess timed out')
                            for key,_ in sel.select(min(.025,remaining)):
                                buf=buffers[key.fileobj]
                                chunk=os.read(key.fd,min(65536,key.data-len(buf)+1))
                                if not chunk:sel.unregister(key.fileobj);continue
                                if len(buf)+len(chunk)>key.data:raise LibraryError('Subprocess exceeded output limit')
                                buf.extend(chunk)
                    code=wait_process(proc,stop,deadline)
                    if code:raise ValueError(bytes(buffers[proc.stderr][:2048]).decode('utf-8','replace').strip() or f'manpath exited {code}')
                    raw=bytes(buffers[proc.stdout]).decode('utf-8','replace').strip()
                finally:reap_process(proc)
            if not raw:
                raise ValueError('manpath returned no paths')
        except Stopped:
            raise
        except (OSError, subprocess.SubprocessError, ValueError, LibraryError) as exc:
            report['path_failure'] = f'manpath failed: {exc}; using fallback paths'
    check_stop(stop)
    if not raw:
        raw = os.environ.get('MANPATH', '')
    values = raw.split(':') if raw else []
    if not values or '' in values:
        values += list(DEFAULT_ROOTS)
    report['explicit_roots'] = [str(Path(v).expanduser().absolute()) for v in raw.split(':') if v]
    return list(dict.fromkeys(Path(v).expanduser().absolute() for v in values if v))


def _allowed(path, roots):
    return any(path.is_relative_to(r) for r in roots)


def _external_read(stream, suffix, stop):
    tool = shutil.which('zstd' if suffix == '.zst' else 'uncompress')
    if not tool:
        raise ValueError(f'No decompressor available for {suffix}')
    args = [tool, '-d', '-c', '-M128MB'] if suffix == '.zst' else [tool, '-c']
    with subprocess.Popen(args, stdin=stream, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=True, env=capture_environment()) as proc:
        data = bytearray()
        deadline = time.monotonic() + 15
        try:
            while True:
                check_stop(stop)
                if time.monotonic() >= deadline:
                    raise ValueError('Decompression timed out')
                if not select.select([proc.stdout], [], [], .05)[0]:
                    continue
                chunk = os.read(proc.stdout.fileno(), min(65536, LIMIT - len(data) + 1))
                if not chunk:
                    break
                if len(data) + len(chunk) > LIMIT:
                    raise ValueError('Decompressed manual exceeds size limit')
                data.extend(chunk)
            if wait_process(proc, stop, deadline):
                raise ValueError(f'Invalid or unsupported {suffix} data')
            return bytes(data)
        except Stopped:
            raise
        except LibraryError as exc:
            raise ValueError(str(exc)) from exc
        finally:
            reap_process(proc)


def _read_lzma(stream, stop):
    """Bound decoder memory and output; support concatenated XZ streams."""
    raw = stream.read(LIMIT + 1)
    if not raw or len(raw) > LIMIT:
        raise ValueError('Empty or oversized LZMA source')
    data = bytearray()
    pos = 0
    while pos < len(raw):
        check_stop(stop)
        start = pos
        decoder = lzma.LZMADecompressor(format=lzma.FORMAT_AUTO,
                                        memlimit=LZMA_MEMORY_LIMIT)
        while not decoder.eof:
            check_stop(stop)
            if decoder.needs_input:
                chunk = raw[pos:pos + 65536]
                if not chunk:
                    raise ValueError('Truncated LZMA stream')
                pos += len(chunk)
            else:
                chunk = b''
            data.extend(decoder.decompress(chunk, max_length=min(65536, LIMIT + 1 - len(data))))
            if len(data) > LIMIT:
                raise ValueError('Decompressed manual exceeds size limit')
        pos -= len(decoder.unused_data)
        if raw[start:start+6] == b'\xfd7zXZ\x00':
            padding = pos
            while pos < len(raw) and raw[pos] == 0:
                pos += 1
            if (pos-padding) % 4:
                raise ValueError('Invalid XZ stream padding')
    return bytes(data)


def _read_source(path, stop):
    # Open a regular file without following a replaced final symlink or blocking
    # on a replaced FIFO. Read through EOF to validate compression and aliases.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > LIMIT:
            raise ValueError('Not a bounded regular source')
        if path.suffix in ('.zst', '.Z'):
            return _external_read(stream, path.suffix, stop)
        if path.suffix in ('.xz', '.lzma'):
            return _read_lzma(stream, stop)
        opener = {'.gz': gzip.GzipFile, '.bz2': bz2.BZ2File}.get(path.suffix)
        def read_all(source):
            data = bytearray()
            while True:
                check_stop(stop)
                chunk = source.read(min(65536, LIMIT + 1 - len(data)))
                if not chunk:
                    return bytes(data)
                data.extend(chunk)
                if len(data) > LIMIT:
                    raise ValueError('Decompressed manual exceeds size limit')
        if opener:
            with opener(stream) if opener is not gzip.GzipFile else opener(fileobj=stream) as source:
                return read_all(source)
        return read_all(stream)


MAX_RECORDS = 100000
MAX_DIRECTORY_ENTRIES = 200000


def _stat_key(st):
    return [st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def _source_attributes(path):
    """Ordinary attributes of a source name and its resolved regular file."""
    path = Path(path)
    link = path.lstat()
    try:
        resolved = path.resolve(strict=True)
    except RuntimeError as exc:
        raise ValueError('Symbolic link cycle') from exc
    st = resolved.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_size > LIMIT:
        raise ValueError('Not a bounded regular source')
    return [str(path), str(resolved), _stat_key(link), _stat_key(st)]


def alias_target(path, root, roots, stop=None, evidence=None):
    """Resolve pure .so stubs and regular-file symlinks, not roff inclusions."""
    stop = stop if stop is not None else threading.Event()
    root = Path(root)
    roots = [Path(r) for r in roots]
    seen = set()
    for _ in range(24):
        check_stop(stop)
        before = _source_attributes(path)
        resolved = Path(before[1])
        if resolved in seen:
            raise ValueError('Alias cycle')
        seen.add(resolved)
        data = _read_source(resolved, stop)
        if _source_attributes(path) != before:
            raise ValueError('Source changed while reading alias')
        if evidence is not None:
            evidence.append(before)
        significant = []
        for line in io.BytesIO(data):
            if not line.strip() or line.startswith((b'.\\"', b"'\\\"")):
                continue
            significant.append(line.rstrip())
            if len(significant) > 1:
                break
        m = re.fullmatch(rb'\.so[ \t]+([^\s]+)', significant[0]) if len(significant) == 1 else None
        if not m:
            return resolved
        ref = Path(os.fsdecode(m.group(1)))
        # Prefer the source's root (including its locale), then other roots.
        # A relative basename may also refer to a file in the source section.
        # Only follow .so names inside a configured tree; regular-file symlinks
        # there may legitimately resolve outside it (e.g. Fedora alternatives).
        bases = dict.fromkeys([root / ref, Path(path).parent / ref, *(r / ref for r in roots)])
        found = None
        for base in bases:
            for ext in ('',) + COMPRESS:
                candidate = Path(os.path.abspath(str(base) + ext))
                if not _allowed(candidate, roots):
                    continue
                # Directory symlinks must not turn an arbitrary .so path into
                # an unprotected external lookup. Existing source-tree links
                # remain legitimate and are protected by the storage guard.
                try:
                    candidate.lstat()
                except FileNotFoundError:
                    continue
                found = candidate
                break
            if found is not None:
                break
        if found is None:
            raise ValueError('Missing .so target within manual roots')
        path = found
    raise ValueError('Alias depth exceeded')


def source_evidence(path, root, roots, stop):
    evidence = []
    target = alias_target(Path(path), root, roots, stop, evidence)
    return target, json.dumps(evidence, ensure_ascii=True, separators=(',', ':'))


def source_unchanged(signature, stop):
    """Check the already resolved alias chain without rereading manual text."""
    evidence = json.loads(signature)
    for item in evidence:
        check_stop(stop)
        if _source_attributes(item[0]) != item:
            return False
    return bool(evidence)


def discover(roots, stop, report=None):
    report = {} if report is None else report
    explicit = set(report.get('explicit_roots', ()))
    # Only resolved roots are used as allowed source boundaries. Keep failures
    # separately, rather than interpreting them as an empty directory.
    canonical = []
    directories = report.setdefault('directories', [])
    listed = report.setdefault('listed', {})
    warnings = report.setdefault('warnings', [])
    if report.get('path_failure'):
        warnings.append(report['path_failure'])
    seen = set()
    records = []

    def warn(path, exc):
        message = f'{path}: {exc}'
        warnings.append(message)
        return message

    for raw in roots:
        check_stop(stop)
        raw = Path(raw).absolute()
        try:
            root = raw.resolve()
        except (OSError, RuntimeError) as exc:
            directories.append(dict(path=str(raw), state='Read failed', detail=warn(raw, exc)))
            continue
        if root not in canonical:
            canonical.append(root)
    report['roots'] = [str(r) for r in canonical]

    def listing(path, *, root=False):
        check_stop(stop)
        try:
            if not _allowed(path.resolve(), canonical):
                raise ValueError('Directory outside allowed manual paths')
            children = []
            for child in path.iterdir():
                check_stop(stop)
                if len(children) >= MAX_DIRECTORY_ENTRIES:
                    raise OverflowError("Manual directory entry limit exceeded")
                children.append(child)
        except Stopped:
            raise
        except SOURCE_ERRORS as exc:
            state = ('Missing' if isinstance(exc, FileNotFoundError) else
                     'Permission denied' if isinstance(exc, PermissionError) else 'Read failed')
            optional = root and str(path) in DEFAULT_ROOTS and str(path) not in explicit and state == 'Missing'
            detail = str(exc) if optional else warn(path, exc)
            directories.append(dict(path=str(path), state=state, detail=detail))
            return None
        listed[str(path)] = {p.name for p in children}
        if root:
            directories.append(dict(path=str(path), state='Accessible', detail=''))
        return children

    for root in canonical:
        children = listing(root, root=True)
        if children is None:
            continue
        locales = [(root, children)]
        for p in children:
            if p.name == 'en' or re.match(r'^en[_\-.]', p.name):
                # A locale named like a file is not an accessible directory.
                locales.append((p, listing(p)))
        for locale, sections in locales:
            if sections is None:
                continue
            for section_dir in sections:
                if not SECTION_DIR.fullmatch(section_dir.name):
                    continue
                files = listing(section_dir)
                if files is None:
                    continue
                for path in files:
                    check_stop(stop)
                    filename = path.name
                    for ext in COMPRESS:
                        if filename.endswith(ext):
                            filename = filename[:-len(ext)]
                            break
                    if '.' not in filename:
                        continue
                    name, section = filename.rsplit('.', 1)
                    if not name or not re.fullmatch(r'[0-9][A-Za-z0-9]*', section):
                        continue
                    ident = str(path)
                    if ident in seen:
                        continue
                    seen.add(ident)
                    record = dict(id=hashlib.sha256(os.fsencode(ident)).hexdigest(), name=name,
                                  section=section, path=ident, target=ident, root=str(locale),
                                  signature='', error='')
                    try:
                        target, signature = source_evidence(path, locale, canonical, stop)
                        record.update(target=str(target), signature=signature)
                    except Stopped:
                        raise
                    except SOURCE_ERRORS as exc:
                        record['error'] = warn(path, exc)
                    if len(records) >= MAX_RECORDS: raise OverflowError("Manual catalogue record limit exceeded")
                    records.append(record)
    records.sort(key=lambda r: (r['name'].casefold(), r['section'], r['path']))
    return records, warnings


def confirmed_absent(path, report):
    """Deletion evidence requires a successfully enumerated ancestor within scope."""
    if report.get('path_failure'):
        return False
    path = Path(path)
    for parent in path.parents:
        names = report.get('listed', {}).get(str(parent))
        if names is not None:
            return path.relative_to(parent).parts[0] not in names
    return False
