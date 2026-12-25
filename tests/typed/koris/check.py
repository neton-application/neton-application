"""Run the finance acceptance against a fresh loopback Koris and the independent SDK."""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import ExitStack

framework, sdk, server = (Path(arg).resolve(strict=True) for arg in sys.argv[1:])
with ExitStack() as stack:
    sockets = [stack.enter_context(socket.socket()) for _ in range(3)]
    for s in sockets:
        s.bind(("127.0.0.1", 0))
    client, peer, metrics = [s.getsockname()[1] for s in sockets]

url = f"http://127.0.0.1:{peer}"
args = [server, "--client-addr", f"127.0.0.1:{client}", "--listen-metrics-url", f"127.0.0.1:{metrics}",
        "--listen-peer-urls", url, "--initial-advertise-peer-urls", url, "--initial-cluster", f"default={url}"]
http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with tempfile.TemporaryDirectory() as work, subprocess.Popen(args, cwd=work) as node:
    try:
        deadline = time.monotonic() + 30
        while node.poll() is None and time.monotonic() < deadline:
            try:
                with http.open(f"http://127.0.0.1:{metrics}/readyz", timeout=1) as r:
                    if r.status == 200:
                        break
            except OSError:
                time.sleep(.1)
        else:
            raise RuntimeError("Koris is not ready")
        env = dict(os.environ, PAYMENT_KORIS_PORT=str(client), EVENT_TEST="reusable")
        subprocess.run(["bash", "tests/typed/check.sh", framework, "--include-build", sdk,
                        "-Ppayment.koris=true", "-Pneton.publicWebSocketAcceptance=true",
                        "-Pneton.websocketAuthAcceptance=true", "-Pnetonstream.local=false",
                        "--max-workers=2"], cwd=Path(__file__).resolve().parents[3], env=env, check=True)
    finally:
        node.terminate()
        try:
            node.wait(timeout=20)
        except subprocess.TimeoutExpired:
            node.kill()
            raise
    if node.returncode:
        raise RuntimeError("unclean Koris shutdown")
