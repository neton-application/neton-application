"""Run one real interface probe with an owned disposable Windows Redis process."""

import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time


def redis_bulk(port, *args):
    parts = [arg.encode("utf-8") for arg in args]
    frame = b"*" + str(len(parts)).encode() + b"\r\n"
    for part in parts:
        frame += b"$" + str(len(part)).encode() + b"\r\n" + part + b"\r\n"
    with socket.create_connection(("127.0.0.1", port), timeout=1) as connection:
        connection.sendall(frame)
        with connection.makefile("rb") as response:
            header = response.readline(128)
            if not header.startswith(b"$") or not header.endswith(b"\r\n"):
                raise OSError(f"Expected Redis bulk reply, got {header!r}")
            length = int(header[1:-2])
            if length == -1:
                return b""
            if not 0 <= length <= 1_048_576:
                raise OSError(f"Unexpected Redis reply length: {length}")
            value = response.read(length)
            if len(value) != length or response.read(2) != b"\r\n":
                raise OSError("Truncated Redis bulk reply")
            return value


def owns_port(pid, port, info):
    if os.name != "nt":
        return f"process_id:{pid}".encode() in info.splitlines()
    # Cygwin's PID can differ from the native PID returned by Popen.
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                             "Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 "
                             f"-LocalPort {port} -ErrorAction Stop | Select-Object -ExpandProperty OwningProcess"],
                            check=True, timeout=15, capture_output=True, text=True)
    return result.stdout.split() == [str(pid)]


def run(command):
    port = int(os.environ.get("E2E_REDIS_PORT", "6398"))
    with tempfile.TemporaryDirectory(prefix="neton-redis-") as directory:
        root = Path(directory)
        config = root / "redis.conf"
        config.write_text(f'bind 127.0.0.1\nport {port}\nsave ""\nappendonly no\n', encoding="ascii")
        log = root / "redis.log"
        with log.open("wb") as output:
            redis = subprocess.Popen(["redis-server", config.as_posix()], cwd=root,
                                     stdout=output, stderr=subprocess.STDOUT)
            try:
                for _ in range(30):
                    if redis.poll() is not None:
                        break
                    try:
                        info = redis_bulk(port, "INFO", "server")
                    except OSError:
                        time.sleep(0.2)
                        continue
                    if owns_port(redis.pid, port, info):
                        env = dict(os.environ, NETON_E2E_REDIS_NATIVE_PID=str(redis.pid))
                        return subprocess.run(command, env=env).returncode
                    time.sleep(0.2)
                print(log.read_text(encoding="utf-8", errors="replace"), flush=True)
                raise RuntimeError("Redis fixture did not acquire its port with the expected PID")
            finally:
                if redis.poll() is None:
                    redis.terminate()
                redis.wait(timeout=5)


if __name__ == "__main__":
    if sys.argv[1] == "run":
        sys.exit(run(sys.argv[2:]))
    if sys.argv[1] == "get":
        print(redis_bulk(int(sys.argv[2]), "GET", sys.argv[3]).decode())
        sys.exit(0)
    raise SystemExit("Expected run or get")
