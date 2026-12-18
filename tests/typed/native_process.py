"""Observe the native process before fixture cleanup, including Windows console shutdown."""
from contextlib import contextmanager
import signal
import subprocess
import sys

from reference_gate import observe_shutdown, port_open


@contextmanager
def server(args, root, env, port, sql, **kwargs):
    windows = sys.platform == "win32"
    if windows:
        # Match reference_gate.main when the hosted runner starts without a console.
        import atexit
        import ctypes
        kernel = ctypes.windll.kernel32
        if not kernel.GetConsoleCP():
            if not kernel.AllocConsole():
                raise ctypes.WinError()
            atexit.register(kernel.FreeConsole)
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0
    process = subprocess.Popen(args, cwd=root, env=env, creationflags=flags, **kwargs)
    try:
        yield process
        # check.sh owns the entire temporary cluster, including both Durable databases.
        report = observe_shutdown(
            process, lambda: port_open(port),
            lambda: int(sql("SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend' "
                            "AND pid<>pg_backend_pid()")),
            shutdown_signal=signal.CTRL_BREAK_EVENT if windows else signal.SIGTERM,
        )
        print("PASS native shutdown", report)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
