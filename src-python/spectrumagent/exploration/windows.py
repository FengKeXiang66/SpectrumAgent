"""Windows: capability-free AppContainer, read-only staging and a one-process Job."""
import atexit
import ctypes as c
from ctypes import wintypes as w
from contextlib import ExitStack, contextmanager
from functools import lru_cache
import importlib.util
import msvcrt
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
import time
from uuid import uuid4

kernel = c.WinDLL("kernel32", use_last_error=True)
ptr = c.c_void_p
size = c.c_size_t


class Startup(c.Structure):
    _fields_ = [('cb', w.DWORD), ('reserved', ptr), ('desktop', ptr), ('title', ptr),
                ('geometry', w.DWORD * 7), ('flags', w.DWORD), ('show', w.WORD),
                ('reserved2', w.WORD), ('reserved3', ptr), ('stdin', ptr),
                ('stdout', ptr), ('stderr', ptr), ('attributes', ptr)]


class Process(c.Structure):
    _fields_ = [('process', ptr), ('thread', ptr), ('pid', w.DWORD), ('tid', w.DWORD)]


class Limits(c.Structure):
    _fields_ = [('times', c.c_int64 * 2), ('flags', w.DWORD), ('min', size), ('max', size),
                ('count', w.DWORD), ('affinity', size), ('priority', w.DWORD), ('scheduling', w.DWORD)]


class Extended(c.Structure):
    _fields_ = [('basic', Limits), ('io', c.c_uint64 * 6), ('memory', size * 4)]


class Capabilities(c.Structure):
    _fields_ = [('sid', ptr), ('capabilities', ptr), ('count', w.DWORD), ('reserved', w.DWORD)]


def check(value):
    if not value:
        raise c.WinError(c.get_last_error())
    return value


def grant(path, sid, access="RX"):
    # Only newly staged copies, never the user's environment or project directory.
    inherit = '(OI)(CI)' if path.is_dir() else ''
    subprocess.run([str(Path(os.environ['SystemRoot']) / 'System32' / 'icacls.exe'), str(path), '/grant', f'*{sid}:{inherit}{access}'],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   check=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=15)


def local_root():
    # The desktop launcher can redirect TEMP into the project. Never disclose it.
    local = c.create_unicode_buffer(260)
    if c.windll.shell32.SHGetFolderPathW(None, 28, None, 0, local):
        raise OSError('LocalAppData unavailable')
    return Path(local.value)


def staging(prefix):
    return tempfile.TemporaryDirectory(dir=local_root(), prefix=f'{prefix}v11-{os.getpid()}-')


def cleanup_abandoned():
    # V1 used no PID. Only reclaim its exact runtime layout after a Windows reboot.
    root = local_root()
    kernel.GetTickCount64.restype = c.c_ulonglong
    boot = time.time() - kernel.GetTickCount64() / 1000
    for path in root.glob('spectrum-python-????????'):
        try:
            if path.resolve() != path or not path.is_dir() or path.stat().st_mtime >= boot:
                continue
            required = {'Lib', 'DLLs', 'python.exe', 'python3.dll'}
            entries = {item.name for item in path.iterdir()}
            if required <= entries and all(name.endswith('.dll') for name in entries - required):
                shutil.rmtree(path)
        except OSError:
            pass

    # New directories include the owner PID. Skip live or inaccessible owners.
    kernel.OpenProcess.restype = ptr
    for prefix in ('spectrum-python-v11-', 'spectrum-step-v11-'):
        for path in root.glob(prefix + '*'):
            owner, _, suffix = path.name[len(prefix):].partition('-')
            if not owner.isdecimal() or not 0 < int(owner) < 2**32 or len(suffix) != 8:
                continue
            handle = kernel.OpenProcess(0x00100000, False, w.DWORD(int(owner)))  # SYNCHRONIZE
            if handle:
                try:
                    if kernel.WaitForSingleObject(ptr(handle), 0) != 0:
                        continue
                finally:
                    kernel.CloseHandle(ptr(handle))
            elif c.get_last_error() != 87:  # ERROR_INVALID_PARAMETER: no such PID
                continue
            try:
                if path.is_dir() and path.resolve() == path and path.parent == root:
                    shutil.rmtree(path)
            except OSError:
                pass


@lru_cache(maxsize=1)
def runtime():
    stack = ExitStack()
    atexit.register(stack.close)
    return _runtime(stack)


def _runtime(stack):
    if getattr(sys, 'frozen', False):
        raise RuntimeError('需要独立的 Python 运行环境')
    cleanup_abandoned()
    temp = staging('spectrum-python-')
    stack.callback(temp.cleanup)
    root, base = Path(temp.name), Path(sys.base_prefix)
    sid, name = ptr(), w.LPWSTR()
    profile = 'SpectrumAgent.Explore.' + uuid4().hex
    hr = c.windll.userenv.CreateAppContainerProfile(profile, profile, profile, None, 0, c.byref(sid))
    if hr:
        raise OSError('AppContainer', hex(hr & 0xffffffff))
    stack.callback(c.windll.userenv.DeleteAppContainerProfile, profile)
    stack.callback(c.windll.advapi32.FreeSid, sid)
    check(c.windll.advapi32.ConvertSidToStringSidW(sid, c.byref(name)))
    identity = name.value
    kernel.LocalFree(name)
    grant(root, identity)
    ignore = shutil.ignore_patterns('__pycache__', '*.pyc', 'site-packages', 'test', 'tests', 'ensurepip')
    for item in ('Lib', 'DLLs'):
        shutil.copytree(base / item, root / item, ignore=ignore)
    for file in [base / 'python.exe', *base.glob('*.dll')]:
        shutil.copyfile(file, root / file.name)
    libs = root / 'Lib' / 'site-packages'
    libs.mkdir()
    for module in ('numpy', 'scipy', 'sklearn', 'joblib', 'threadpoolctl', 'pandas',
                   'narwhals', 'cloudpickle', 'dateutil', 'pytz', 'six', 'tzdata', 'lightgbm', 'xgboost', 'packaging'):
        spec = importlib.util.find_spec(module)
        if not spec or not spec.origin:
            continue
        source = Path(spec.origin)
        if source.name != '__init__.py':
            shutil.copyfile(source, libs / source.name)
            continue
        for directory in (source.parent, source.parent.with_suffix('.libs')):
            if directory.is_dir():
                shutil.copytree(directory, libs / directory.name, ignore=ignore)
    return temp, sid, identity


@contextmanager
def prepare(snapshot, stop):
    stop.check()
    _, _, identity = runtime()
    stop.check()
    with staging('spectrum-step-') as folder:
        work = Path(folder)
        grant(work, identity)
        if snapshot is not None:
            for name in ('dev.npz', 'dev.csv'):
                source = snapshot.with_name(name)
                if name == 'dev.csv' and not source.exists():
                    continue
                if source.resolve() != source:
                    raise OSError('Redirected snapshot')
                shutil.copyfile(source, work / name)
                stop.check()
        scratch = work / 'work'
        scratch.mkdir()
        grant(scratch, identity, 'M')
        yield work


@contextmanager
def evaluation(stop):
    # Fresh profile and runtime. No shared writable work directory or profile storage.
    stop.check()
    with ExitStack() as stack:
        isolated = _runtime(stack)
        stop.check()
        root = Path(stack.enter_context(staging('spectrum-step-')))
        grant(root, isolated[2])
        (root / 'work').mkdir()
        output = root / 'predictions.json'
        output.touch(exist_ok=False)
        grant(output, isolated[2], 'W')
        yield root, isolated


def execute(work, code, stop, timeout, *, isolated=None):
    stop.check()
    temp, sid, _ = isolated or runtime()
    python = Path(temp.name) / 'python.exe'
    with ExitStack() as stack:
        if work is None:
            work = stack.enter_context(prepare(None, stop))
        folder = str(work)
        (work / 'step.py').write_text(code, encoding='utf-8')
        kernel.CreateJobObjectW.restype = ptr
        job = ptr(check(kernel.CreateJobObjectW(None, None)))
        stack.callback(kernel.CloseHandle, job)
        # JOB_OBJECT_LIMIT_ACTIVE_PROCESS | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        limits = Extended(basic=Limits(flags=0x2008, count=1))
        check(kernel.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits)))
        length = size()
        kernel.InitializeProcThreadAttributeList(None, 2, 0, c.byref(length))
        attrs = c.create_string_buffer(length.value)
        check(kernel.InitializeProcThreadAttributeList(attrs, 2, 0, c.byref(length)))
        stack.callback(kernel.DeleteProcThreadAttributeList, attrs)
        caps = Capabilities(sid=sid)
        check(kernel.UpdateProcThreadAttribute(attrs, 0, 0x20009, c.byref(caps), c.sizeof(caps), None, None))
        proc = Process()
        buffers = [bytearray(), bytearray()]

        def drain(stream, output):
            while chunk := stream.read(8192):
                output.extend(chunk[:max(0, 24000 - len(output))])

        threads = []
        with ExitStack() as writers:
            files = [writers.enter_context(open(os.devnull, 'rb'))]
            for buf in buffers:
                r, out = os.pipe()
                stream = stack.enter_context(os.fdopen(r, 'rb', buffering=0))
                files.append(writers.enter_context(os.fdopen(out, 'wb')))
                threads.append(Thread(target=drain, args=(stream, buf), daemon=True))
            handles = (ptr * 3)(*(msvcrt.get_osfhandle(f.fileno()) for f in files))
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            check(kernel.UpdateProcThreadAttribute(attrs, 0, 0x20002, handles, c.sizeof(handles), None, None))
            info = Startup(cb=c.sizeof(Startup), flags=0x100, stdin=handles[0], stdout=handles[1],
                           stderr=handles[2], attributes=c.addressof(attrs))
            threads_per_lib = str(min(4, os.cpu_count() or 2))
            env = {'SYSTEMROOT': os.environ['SystemRoot'], 'TEMP': str(work / 'work'), 'TMP': str(work / 'work'),
                   'OPENBLAS_NUM_THREADS': threads_per_lib, 'OMP_NUM_THREADS': threads_per_lib,
                   'MKL_NUM_THREADS': threads_per_lib}
            env.update(USERPROFILE=folder, LOCALAPPDATA=folder, APPDATA=folder, USERNAME='sandbox',
                       SystemDrive=os.environ['SystemDrive'], windir=os.environ['SystemRoot'],
                       PATH=str(Path(os.environ['SystemRoot']) / 'System32'), PROGRAMDATA=folder)
            block = c.create_unicode_buffer(''.join(f'{k}={v}\0' for k,v in sorted(env.items())))
            command = c.create_unicode_buffer(f'"{python}" -I -B -u -X utf8 step.py')
            stop.check()
            # CREATE_NO_WINDOW | EXTENDED_STARTUPINFO_PRESENT | UNICODE_ENVIRONMENT | SUSPENDED
            check(kernel.CreateProcessW(str(python), command, None, None, True,
                                        0x08080404, block, folder, c.byref(info), c.byref(proc)))
            process, thread = ptr(proc.process), ptr(proc.thread)
            stack.callback(kernel.CloseHandle, process)
            stack.callback(kernel.CloseHandle, thread)
        try:
            check(kernel.AssignProcessToJobObject(job, process))
            for reader in threads:
                reader.start()
            if kernel.ResumeThread(thread) == -1:
                raise c.WinError(c.get_last_error())
            deadline = time.monotonic() + timeout
            while (status := kernel.WaitForSingleObject(process, 50)) == 258:
                stop.check()
                if time.monotonic() >= deadline:
                    raise TimeoutError()
            check(status == 0)
            result = w.DWORD()
            check(kernel.GetExitCodeProcess(process, c.byref(result)))
        finally:
            kernel.TerminateProcess(process, 1)
            kernel.WaitForSingleObject(process, 3000)
            for reader in threads:
                if reader.ident:
                    reader.join()
        return result.value, *(b.decode('utf-8', 'replace') for b in buffers)
