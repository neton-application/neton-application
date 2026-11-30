"""Run one real interface probe with an owned disposable Windows Redis process."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def main(command):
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
                    probe = subprocess.run(["redis-cli", "-h", "127.0.0.1", "-p", str(port),
                                            "--raw", "INFO", "server"],
                                           timeout=2, capture_output=True, text=True)
                    if probe.returncode == 0 and f"process_id:{redis.pid}" in probe.stdout.splitlines():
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
    sys.exit(main(sys.argv[1:]))
