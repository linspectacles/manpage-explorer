# Repolindo 0.0.1-exp7 normalisation, unchanged; adapted bounded local rendering.
# GPL-3.0-or-later
import re, os, shutil, subprocess, tempfile, time, signal, selectors
from contextvars import ContextVar
from contextlib import contextmanager
_CAPTURE_DIRECTORY=ContextVar("manual_capture_directory",default=None)

@contextmanager
def capture_directory(directory, verify):
    token=_CAPTURE_DIRECTORY.set((directory,verify))
    try: yield
    finally: _CAPTURE_DIRECTORY.reset(token)

def capture_file():
    context=_CAPTURE_DIRECTORY.get()
    if context is None:
        return os.fdopen(os.memfd_create("manpage-capture",os.MFD_CLOEXEC),"w+b")
    directory,verify=context
    verify()
    return tempfile.TemporaryFile(dir=directory)

def capture_environment(env=None):
    env=os.environ.copy() if env is None else env
    context=_CAPTURE_DIRECTORY.get()
    if context is not None:
        directory,verify=context
        verify()
        env.update(TMPDIR=str(directory),TMP=str(directory),TEMP=str(directory))
    return env

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07]*(?:\x07|\x1b\\)")

def normalise_rendered_text(text: str) -> str:
    """Remove terminal formatting/overstrikes while preserving manual layout."""
    value = _ANSI_OSC_RE.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    value = _ANSI_CSI_RE.sub("", value)
    # man/groff commonly emits bold/underline as overstrike sequences.
    for _ in range(4):
        previous = value
        value = re.sub(r"_\x08([^\n])", r"\1", value)
        value = re.sub(r"([^\n])\x08_", r"\1", value)
        value = re.sub(r"([^\n])\x08\1", r"\1", value)
        if value == previous:
            break
    value = re.sub(r"[^\n]\x08", "", value)
    value = value.replace("\x08", "")
    lines = [line.rstrip() for line in value.split("\n")]
    # Keep intentional leading whitespace but trim purely terminal-generated edges.
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + ("\n" if lines else "")


class LibraryError(RuntimeError): pass
class Stopped(LibraryError): pass

def check_stop(stop):
    if stop.is_set(): raise Stopped('Scan stopped')

def reap_process(proc):
    """Reap our session leader; terminate remaining members of its process group.

    Every caller starts a private session. A formatter may have launched a
    helper even if its leader has already exited.
    """
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    finally:
        proc.wait()


def wait_process(proc, stop, deadline, output_limits=()):
    """Poll cooperatively, including the interval after stdout EOF."""
    while True:
        check_stop(stop)
        if any(os.fstat(stream.fileno()).st_size > limit for stream, limit in output_limits):
            raise LibraryError('Subprocess exceeded output limit')
        # Observe exit without reaping the leader, retaining its PID until
        # group cleanup. This avoids signalling a recycled process-group ID.
        result = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        if result is not None:
            return result.si_status if result.si_code == os.CLD_EXITED else -result.si_status
        if time.monotonic() >= deadline:
            raise LibraryError('Subprocess timed out')
        stop.wait(.025)


def collect_output(proc, stop, deadline, streams):
    """Collect bounded pipe output. An extra byte detects overflow, never stored."""
    buffers = {stream: bytearray() for stream, limit in streams}
    with selectors.DefaultSelector() as selector:
        for stream, limit in streams:
            selector.register(stream, selectors.EVENT_READ, limit)
        while selector.get_map():
            check_stop(stop)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LibraryError('Subprocess timed out')
            for key, _ in selector.select(min(.025, remaining)):
                check_stop(stop)
                if time.monotonic() >= deadline:
                    raise LibraryError('Subprocess timed out')
                buf = buffers[key.fileobj]
                room = key.data - len(buf)
                chunk = os.read(key.fd, min(65536, room + 1))
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                if len(chunk) > room:
                    raise LibraryError('Subprocess exceeded output limit')
                buf.extend(chunk)
    code = wait_process(proc, stop, deadline)
    check_stop(stop)
    return code, tuple(bytes(buffers[stream]) for stream, limit in streams)


def render_manual(source_path, root, stop):
    """Use native man formatting with Repolindo's layout and normalization."""
    man = shutil.which('man')
    if not man: raise LibraryError("The 'man' command is required.")
    env = capture_environment()
    for key in ('MANOPT','MANROFFSEQ','GROFF_COMMAND_PREFIX','GROFF_BIN_PATH','GROFF_TMAC_PATH','GROFF_FONT_PATH','GROFF_TYPESETTER','MANLESS','LESSOPEN','LESSCLOSE'):
        env.pop(key, None)
    env.update(MANPAGER='cat', PAGER='cat', MANWIDTH='100', TERM='dumb', GROFF_NO_SGR='1', MAN_DISABLE_SECCOMP='')
    # Do not set MAN_DISABLE_SECCOMP at all: preserve the formatter's sandbox.
    env.pop('MAN_DISABLE_SECCOMP',None)
    check_stop(stop)
    with subprocess.Popen([man,'--local-file','--no-hyphenation','--no-justification',str(source_path)], cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as proc:
        deadline=time.monotonic()+15
        try:
            code,(data,err)=collect_output(proc, stop, deadline, ((proc.stdout,8*1024*1024),(proc.stderr,1024*1024)))
            check_stop(stop)
            if code:
                raise LibraryError(err[:2048].decode('utf-8','replace').strip() or f'man exited {code}')
            text=normalise_rendered_text(data.decode('utf-8','replace'))
            if not text.strip(): raise LibraryError('No readable manual text')
            return text
        finally:
            reap_process(proc)
