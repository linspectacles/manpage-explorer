# LinSpectacles - GPL-3.0-or-later
# Local export destination protection. No Qt dependency.
from pathlib import Path
import os
import errno
import secrets
import shutil
import sqlite3
import stat
import subprocess


class ExportError(OSError):
    """An export could not be completed safely."""


DEFAULT_MANUAL_PATHS = (
    '/usr/local/share/man', '/usr/share/man', '/usr/local/man', '/usr/man',
)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def configured_manual_paths():
    """Include explicit paths and conventional roots, even if currently absent.

    Unlike acquisition, an installed but failing manpath is not silently ignored:
    export must not proceed with an uncertain protection set.
    """
    values = list(DEFAULT_MANUAL_PATHS)
    values.extend(os.environ.get('MANPATH', '').split(':'))
    tool = shutil.which('manpath')
    if tool:
        try:
            result = subprocess.run([tool], capture_output=True, text=True,
                                    timeout=5, check=True)
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise ExportError(f'Cannot establish configured manual paths: {exc}') from exc
        if not result.stdout.strip():
            raise ExportError('Cannot establish configured manual paths: manpath returned no paths.')
        values.extend(result.stdout.strip().split(':'))
    return [Path(value).expanduser() for value in values if value]


def _absolute(path):
    return Path(os.path.abspath(os.fspath(path)))


def _identity(st):
    return st.st_dev, st.st_ino


def _existing(path):
    try:
        return path.stat()
    except FileNotFoundError:
        return None


class Protection:
    def __init__(self):
        self.manual_paths = set()
        self.application_paths = set()
        self.identities = set()
        self._visited_dirs = set()

    def add(self, path, *, manual):
        path = Path(path).expanduser()
        # Keep both the configured name and the resolved target, including
        # missing locations and dangling links. Resolution errors fail closed.
        resolved = path.resolve(strict=False)
        paths = self.manual_paths if manual else self.application_paths
        paths.update((_absolute(path), resolved))
        st = _existing(resolved)
        if st is not None:
            self.identities.add(_identity(st))
        return resolved, st

    def protect_tree(self, path, *, manual, stop=None, allow_cycles=False):
        root, st = self.add(path, manual=manual)
        if st is None:
            return
        if not stat.S_ISDIR(st.st_mode):
            raise ExportError(f'Protected directory is not a directory: {path}')
        # Include symlink targets outside the protected tree, even before the
        # first scan. Directory identities avoid link loops. Do not open or
        # decompress any manual contents here.
        pending = [root]
        while pending:
            if stop is not None:
                from .library_engine import check_stop
                check_stop(stop)
            directory = pending.pop()
            st = directory.stat()
            key = _identity(st)
            visit_key = (manual, key)
            if visit_key in self._visited_dirs:
                continue
            self._visited_dirs.add(visit_key)
            self.identities.add(key)
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        try:
                            target, target_st = self.add(entry.path, manual=manual)
                        except (RuntimeError,OSError) as exc:
                            if not allow_cycles or (isinstance(exc,OSError) and exc.errno!=errno.ELOOP): raise
                            # A cyclic link has no accessible target. Its name remains protected.
                            self.manual_paths.add(_absolute(entry.path))
                            continue
                        if target_st is not None and stat.S_ISDIR(target_st.st_mode):
                            pending.append(target)
                    else:
                        info = entry.stat(follow_symlinks=False)
                        self.identities.add(_identity(info))
                        if stat.S_ISDIR(info.st_mode):
                            pending.append(Path(entry.path))

    def check(self, path, identities=()):
        if any(path.is_relative_to(root) for root in self.manual_paths):
            raise ExportError('The selected destination is within a protected manual source directory or is a manual source.')
        if any(path.is_relative_to(root) for root in self.application_paths):
            raise ExportError('The selected destination belongs to protected application data.')
        if any(key in self.identities for key in identities):
            raise ExportError('The selected destination refers to a protected filesystem object.')


def build_protection(index, settings_file, application_root, records=()):
    """Current configuration plus last persisted scan, not just visible rows."""
    try:
        protection = Protection()
        index = Path(index).expanduser()
        settings_file = Path(settings_file).expanduser()
        if not settings_file.is_absolute() or not settings_file.name:
            raise ExportError('Cannot establish the application configuration location.')
        for path in (index.parent, settings_file.parent, application_root):
            protection.protect_tree(path, manual=False)
        for path in (index, settings_file):
            protection.add(path, manual=False)
        roots = configured_manual_paths()
        sources = list(records)
        # A missing index is normal before the first scan. An existing but
        # unreadable index is not: its recorded sources cannot be established.
        index_stat = _existing(index)
        if index_stat is not None or index.is_symlink():
            if index_stat is None or not stat.S_ISREG(index_stat.st_mode):
                raise ExportError('Cannot establish sources from a non-regular or dangling index.')
            if any(os.path.lexists(str(index)+suffix) for suffix in ('-wal','-shm','-journal')):
                raise ExportError('Cannot establish sources while SQLite auxiliary files exist.')
            db = sqlite3.connect(index.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)
            try:
                db.execute('BEGIN')
                recorded_roots = [Path(row[0]) for row in db.execute('SELECT path FROM sources')]
                if not recorded_roots or any(not root.is_absolute() for root in recorded_roots):
                    raise ExportError('Cannot establish the manual directories recorded in the index.')
                roots.extend(recorded_roots)
                sources.extend({'path': row[0], 'target': row[1]}
                               for row in db.execute('SELECT path, target FROM documents'))
            finally:
                db.close()
        elif sources:
            raise ExportError('The cached catalogue is missing; its previously recorded source directories cannot be established.')
        for root in roots:
            protection.protect_tree(root, manual=True)
        for record in sources:
            for field in ('path', 'target'):
                value = record.get(field)
                if value:
                    if not Path(value).is_absolute():
                        raise ExportError('Cannot establish an absolute recorded manual source path.')
                    protection.add(value, manual=True)
        return protection
    except ExportError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error) as exc:
        raise ExportError(f'Cannot establish protected source locations: {exc}') from exc


def _open_parent(parent):
    """Pin the directory and reject symlink components at every level."""
    fd = os.open('/', _DIR_FLAGS)
    identities = [_identity(os.fstat(fd))]
    try:
        for part in parent.parts[1:]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            identities.append(_identity(os.fstat(fd)))
        return fd, tuple(identities)
    except BaseException:
        os.close(fd)
        raise


def _destination_stat(fd, name):
    try:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise ExportError('Choose a regular file, not a directory, symbolic link or special file.')
    # Reject all multiply linked destinations, even if the other link is
    # unknown. Replacing one link would otherwise change its path identity.
    if st.st_nlink != 1:
        raise ExportError('Export to a multiply linked file is not permitted.')
    return st


def _signature(st):
    if st is None:
        return None
    return (_identity(st), st.st_mode, st.st_nlink, st.st_size,
            st.st_mtime_ns, st.st_ctime_ns)


def _write_payload(fd, text):
    with os.fdopen(fd, 'w', encoding='utf-8', newline='', closefd=False) as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())


def atomic_export(destination, text, protection_factory):
    """Write only through a pinned directory, never truncate a destination.

    Recheck protection and destination identity immediately before commit.
    Linux does not provide a compare-and-replace operation for an existing
    name; these checks are not a security boundary against a concurrent
    adversarial directory rename by a process with the same privileges.
    """
    raw = Path(destination).expanduser()
    if not raw.name or '..' in raw.parts:
        raise ExportError('Choose an explicit file path without parent-directory traversal.')
    path = _absolute(raw)
    parent_fd = None
    temp_name = None
    temp_identity = None
    committed = False
    try:
        protection = protection_factory()
        protection.check(path)
        parent_fd, ancestors = _open_parent(path.parent)
        before = _destination_stat(parent_fd, path.name)
        protection.check(path, ancestors + ((_identity(before),) if before else ()))
        for _ in range(32):
            candidate = '.manpage-export-' + secrets.token_hex(16) + '.tmp'
            try:
                fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                             os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent_fd)
            except FileExistsError:
                continue
            temp_name = candidate
            break
        else:
            raise ExportError('Could not allocate a temporary export file.')
        try:
            temp_identity = _identity(os.fstat(fd))
            _write_payload(fd, text)
        finally:
            os.close(fd)
        current_protection = protection_factory()
        check_fd, check_ancestors = _open_parent(path.parent)
        try:
            if check_ancestors != ancestors:
                raise ExportError('The destination directory changed during export.')
            current = _destination_stat(parent_fd, path.name)
            if _signature(current) != _signature(before):
                raise ExportError('The destination changed during export.')
            for guard in (protection, current_protection):
                guard.check(path, ancestors + ((_identity(current),) if current else ()))
            temp_stat = os.stat(temp_name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISREG(temp_stat.st_mode) or _identity(temp_stat) != temp_identity or temp_stat.st_nlink != 1:
                raise ExportError('The temporary export file changed during export.')
            if before is None:
                # A new destination must not replace a file created by another
                # process between the final check and commit.
                os.link(temp_name, path.name, src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd, follow_symlinks=False)
                committed = True
            else:
                os.replace(temp_name, path.name, src_dir_fd=parent_fd,
                           dst_dir_fd=parent_fd)
                temp_name = None
                committed = True
        finally:
            os.close(check_fd)
        return path
    except ExportError:
        raise
    except (OSError, RuntimeError, ValueError, UnicodeError) as exc:
        raise ExportError(f'Could not safely write the export: {exc}') from exc
    finally:
        if parent_fd is not None:
            try:
                if temp_name is not None:
                    try:
                        current_temp = os.stat(temp_name, dir_fd=parent_fd, follow_symlinks=False)
                        if _identity(current_temp) != temp_identity:
                            raise ExportError('Temporary export name changed; refusing to remove another file.')
                        os.unlink(temp_name, dir_fd=parent_fd)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        message = 'Export committed, but temporary-file cleanup failed' if committed else 'Export aborted; temporary-file cleanup failed'
                        raise ExportError(f'{message}: {exc}') from exc
            finally:
                os.close(parent_fd)


class StorageError(ExportError):
    """Internal storage could not be isolated from documentation sources."""


def manual_protection(index, roots, stop=None):
    """Manual-only guard; internal application writes may use their own storage.

    Read historical evidence without opening a writable SQLite connection or
    creating WAL/SHM files. An unreadable catalogue is not permission to write.
    """
    try:
        guard = Protection()
        index = _absolute(Path(index).expanduser())
        paths = dict.fromkeys(Path(p).expanduser() for p in (*DEFAULT_MANUAL_PATHS, *os.environ.get('MANPATH','').split(':'), *roots) if p)
        for root in paths:
            guard.protect_tree(root, manual=True, stop=stop, allow_cycles=True)
        # Reject an unsafe index location before opening historical evidence.
        check_internal_file(guard, index)
        for suffix in ('-wal','-shm','-journal'):
            aux = Path(str(index)+suffix)
            check_internal_file(guard, aux)
            if aux.exists():
                raise StorageError(f'Unsafe storage location: {aux}: active catalogue has SQLite auxiliary files.')
        if index.exists():
            db = sqlite3.connect(index.as_uri()+'?mode=ro&immutable=1', uri=True)
            try:
                recorded_roots=list(db.execute('SELECT path FROM sources'))
                if not recorded_roots: raise StorageError('Cannot establish historical manual directory protection: no recorded roots.')
                for (root,) in recorded_roots:
                    if not isinstance(root,str) or not Path(root).is_absolute():
                        raise StorageError('Cannot establish historical manual directory protection.')
                    path = Path(root).expanduser()
                    if path not in paths:
                        guard.protect_tree(path, manual=True, stop=stop, allow_cycles=True)
                        paths[path]=None
                for record in db.execute('SELECT path,target FROM documents'):
                    for value in record:
                        if not isinstance(value,str) or not Path(value).is_absolute():
                            raise StorageError('Cannot establish historical manual source protection.')
                        recorded=Path(value)
                        # Already enumerated roots protect their descendants and
                        # resolved symlink targets; avoid resolving every old row twice.
                        if recorded in guard.manual_paths or any(parent in guard.manual_paths for parent in recorded.parents): continue
                        try: guard.add(value,manual=True)
                        except (RuntimeError,OSError) as exc:
                            if isinstance(exc,OSError) and exc.errno!=errno.ELOOP: raise
                            guard.manual_paths.add(_absolute(value))
            finally: db.close()
        guard.manual_ancestors={parent for root in guard.manual_paths for parent in root.parents}
        return guard
    except StorageError: raise
    except (OSError, ValueError, TypeError, sqlite3.Error, RuntimeError) as exc:
        from .library_engine import Stopped
        if isinstance(exc,Stopped): raise
        raise StorageError(f'Cannot establish protected source locations: {exc}') from exc


def _internal_path(guard, path, directory=False):
    path = Path(path).expanduser()
    if not path.is_absolute() or '..' in path.parts:
        raise StorageError(f'Unsafe storage location: {path}: an absolute path without traversal is required.')
    # Reject symlink components rather than following a mutable destination.
    for part in (*reversed(path.parents), path):
        try: info = part.lstat()
        except FileNotFoundError: continue
        if stat.S_ISLNK(info.st_mode):
            raise StorageError(f'Unsafe storage location: {path}: symbolic link {part}.')
        if part != path and not stat.S_ISDIR(info.st_mode):
            raise StorageError(f'Unsafe storage location: {path}: non-directory ancestor {part}.')
        if _identity(info) in guard.identities:
            raise StorageError(f'Unsafe storage location: {path}: protected filesystem identity at {part}.')
    resolved = path.resolve(strict=False)
    if any(candidate in guard.manual_paths or any(parent in guard.manual_paths for parent in candidate.parents)
           or (directory and candidate in getattr(guard,'manual_ancestors',set()))
           for candidate in (path,resolved)):
        raise StorageError(f'Unsafe storage location: {path}: overlaps a protected manual source location.')
    return path


def check_internal_file(guard, path):
    path = _internal_path(guard,path)
    try: info=path.lstat()
    except FileNotFoundError: return path
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise StorageError(f'Unsafe storage location: {path}: not a singly linked regular file.')
    return path


def check_internal_directory(guard, path):
    path = _internal_path(guard,path,True)
    try: info=path.lstat()
    except FileNotFoundError: return path
    if not stat.S_ISDIR(info.st_mode):
        raise StorageError(f'Unsafe storage location: {path}: not a directory.')
    return path


class InternalStorage:
    """Pin storage identity across the acquisition and recheck before writes."""
    def __init__(self,index,roots,stop=None):
        self.index=Path(index).expanduser()
        self.roots=tuple(roots)
        self.guard=manual_protection(self.index,self.roots,stop)
        self.directory=check_internal_directory(self.guard,self.index.parent)
        self.identity=None
        self.parent_fd=None
        self._manpath=os.environ.get('MANPATH')

    def verify(self, *, refresh=False, extra=()):
        guard=manual_protection(self.index,self.roots) if refresh else self.guard
        for g in ((self.guard,guard) if refresh else (self.guard,)):
            check_internal_directory(g,self.directory)
            for path in (self.index,self.directory/'scan.lock',self.directory/'last-attempt.json',
                         *(Path(str(self.index)+s) for s in ('-wal','-shm','-journal')), *extra):
                check_internal_file(g,path)
        if self.identity is not None and _identity(self.directory.stat())!=self.identity:
            raise StorageError(f'Unsafe storage location: {self.directory}: directory changed during acquisition.')

    def verify_capture(self):
        # Formatter scratch space uses only this directory, not the catalogue,
        # lock or diagnostic file. Named storage is checked at write boundaries.
        if os.environ.get('MANPATH')!=self._manpath:
            self.verify(refresh=True)
        check_internal_directory(self.guard,self.directory)
        if _identity(self.directory.stat())!=self.identity:
            raise StorageError(f'Unsafe storage location: {self.directory}: directory changed during acquisition.')

    def check_stage(self, paths, stage_identity):
        if os.environ.get('MANPATH')!=self._manpath:
            self.verify(refresh=True,extra=paths)
            self._manpath=os.environ.get('MANPATH')
        if _identity(self.directory.lstat())!=self.identity:
            raise StorageError(f'Unsafe storage location: {self.directory}: directory changed during acquisition.')
        for path in paths:
            try: info=path.lstat()
            except FileNotFoundError:
                if path==paths[0]: raise StorageError('Staging database disappeared during acquisition.')
                continue
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or _identity(info) in self.guard.identities
                    or (path==paths[0] and _identity(info)!=stage_identity)):
                raise StorageError(f'Unsafe storage location: {path}: staging file changed or protected.')

    def create(self):
        self.verify()
        self.directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.verify()
        self.identity=_identity(self.directory.stat())
        self.parent_fd, self.ancestors=_open_parent(self.directory)

    def replace_owned(self,source,destination,identity):
        self.verify(extra=(source,destination))
        info=os.stat(Path(source).name,dir_fd=self.parent_fd,follow_symlinks=False)
        if _identity(info)!=identity or not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:
            raise StorageError(f'Unsafe storage location: {source}: temporary file identity changed.')
        os.replace(Path(source).name,Path(destination).name,src_dir_fd=self.parent_fd,dst_dir_fd=self.parent_fd)

    def close(self):
        if self.parent_fd is not None:
            os.close(self.parent_fd); self.parent_fd=None

    def remove_owned(self,path,identity=None):
        # Only remove the original inode through the pinned directory; never
        # operate on a replacement directory or name supplied at the old path.
        if self.parent_fd is None:return
        try: st=os.stat(Path(path).name,dir_fd=self.parent_fd,follow_symlinks=False)
        except FileNotFoundError:return
        if identity is None or _identity(st)!=identity or not stat.S_ISREG(st.st_mode) or st.st_nlink!=1:
            raise StorageError(f'Unsafe storage location: {path}: temporary file identity changed.')
        # Refuse deletion if the directory itself was moved into source scope.
        actual=Path(os.readlink(f'/proc/self/fd/{self.parent_fd}'))
        guard=manual_protection(self.index,self.roots) if actual==self.directory else self.guard
        check_internal_directory(guard,actual)
        check_internal_file(guard,actual/Path(path).name)
        os.unlink(Path(path).name,dir_fd=self.parent_fd)
