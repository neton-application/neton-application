"""Run against a disposable local PostgreSQL cluster. Pass the Neton checkout as argv[1]."""
import http.client
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

here = Path(__file__).resolve().parent
neton = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(neton / "tools/ci"))
from durable_dc03 import database, expect, request

payment = here.parents[2] / "neton-application-module-payment"
binary = here / "build/bin/macosArm64/debugExecutable/downstream-contract.kexe"

with database("outbox") as (db, sql), database("receiver") as (inbox, target), tempfile.TemporaryDirectory() as work:
    sql((payment / "sql/postgresql/V001__schema.sql").read_text())
    sql("""INSERT INTO pay_money_message_notification_outbox
        (id,event_type,payload_json,ref_type,ref_id,status) VALUES
        (1,'RED_PACKET_CARD','{}','RED_PACKET',1,0),
        (2,'MONEY_TRANSFER_CARD','{}','MONEY_TRANSFER',2,0)""")
    target("CREATE TABLE history(kind text, ref_id bigint, message text)")
    target("CREATE TABLE counts(kind text)")
    target("CREATE TABLE delivery_checks(ref_id bigint)")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = Path(work) / "config"
    config.mkdir()
    (config / "application.conf").write_text(
        f'[application]\nname = "typed"\n[server]\nhost = "127.0.0.1"\nport = {port}\n')
    proc = subprocess.Popen([binary], cwd=work, env=dict(os.environ, DB=db, INBOX=inbox, PORT=str(port)))
    try:
        for _ in range(200):
            if proc.poll() is not None:
                raise RuntimeError("fixture exited during startup")
            try:
                if request(port, "/ready") == (200, b"ready"):
                    break
            except OSError:
                pass
            time.sleep(.05)
        else:
            raise TimeoutError("fixture not ready")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        try:
            conn.request("POST", "/verify", b"")
            response = conn.getresponse()
            expect((response.status, response.read()), (200, b"PASS"))
        finally:
            conn.close()
        expect(target("SELECT count(*) FROM history"), "3")
        expect(target("SELECT count(*) FROM counts"), "2")
        expect(target("SELECT ref_id FROM delivery_checks"), "1")
        print("PASS delivery policy, discovered payment queries, transactional publish, rollback and replay")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
