"""Run a child tree in a Windows kill-on-close Job Object."""
import ctypes
from ctypes import wintypes
import os
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryFile


class BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
        ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t), ("active_process_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t), ("priority_class", wintypes.DWORD),
        ("scheduling_class", wintypes.DWORD),
    ]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [("basic", BasicLimits), ("io", ctypes.c_ulonglong * 6),
                ("memory_limits_and_peaks", ctypes.c_size_t * 4)]


def run_windows(argv, *, cwd, env, check_state, input):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateJobObjectW
    create.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    create.restype = wintypes.HANDLE
    configure = kernel.SetInformationJobObject
    configure.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    assign = kernel.AssignProcessToJobObject
    assign.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    check_state()
    job = create(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not configure(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        # The bootstrap waits for one byte before it may create descendants.
        # Closing the parent's pipe before assignment also makes it exit.
        with (NamedTemporaryFile(dir=cwd) as prompt,
              TemporaryFile() as out, TemporaryFile() as err):
            prompt.write(input)
            prompt.flush()
            bootstrap = [sys.executable, "-I", "-S", os.path.abspath(__file__), prompt.name, *argv]
            proc = subprocess.Popen(bootstrap, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                    stdout=out, stderr=err, creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                if not assign(job, int(proc._handle)):
                    raise ctypes.WinError(ctypes.get_last_error())
                proc.stdin.write(b"1")
                proc.stdin.close()
                while proc.poll() is None:
                    check_state()
                    try:
                        proc.wait(timeout=0.15)
                    except subprocess.TimeoutExpired:
                        pass
                check_state()
            finally:
                close(job)
                job = None
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                proc.stdin.close()
            out.seek(0)
            err.seek(0)
            return subprocess.CompletedProcess(argv, proc.returncode, out.read(), err.read())
    finally:
        if job:
            close(job)


if __name__ == "__main__":
    if os.read(0, 1) == b"1":
        # Share delete access so cancellation can close the input while Windows
        # is still releasing the last handle inherited by a descendant.
        with os.fdopen(os.open(sys.argv[1], os.O_RDONLY | os.O_BINARY | os.O_TEMPORARY), "rb") as prompt:
            sys.exit(subprocess.call(sys.argv[2:], stdin=prompt))
