"""Run against a disposable local PostgreSQL cluster. Pass the Neton checkout as argv[1]."""
import http.client
import os
from pathlib import Path
import socket
from uuid import UUID
import subprocess
import sys
import tempfile
import time

here = Path(__file__).resolve().parent
neton = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(neton / "tools/ci"))
from native_process import server
from durable_dc03 import database, expect, request
from durable_event_capacity import activate, handoff

finance = here.parents[2] / "neton-application-module-finance"
host = {"darwin": "macosArm64", "linux": "linuxX64", "win32": "mingwX64"}[sys.platform]
suffix = ".exe" if sys.platform == "win32" else ".kexe"
binary = here / "build/bin" / host / "debugExecutable" / ("downstream-contract" + suffix)
if not __debug__:
    raise RuntimeError("contract checks require assertions")

with database("outbox") as (db, sql), database("receiver") as (inbox, target), tempfile.TemporaryDirectory() as work:
    mode = os.environ.get("EVENT_TEST", "legacy")
    if mode not in {"legacy", "reusable", "capacity"}:
        raise ValueError("unknown EVENT_TEST mode")
    if mode != "legacy":
        schema = neton / "neton-durable/sql/postgresql"
        sql("UPDATE nd_outbox_writer SET writable=false")
        for version in ("V079", "V084"):
            sql(next(schema.glob(version + "__*.sql")).read_text())
        activate(sql, sql("SELECT nd_event_seal()"), 2)
    sql((finance / "sql/postgresql/V001__schema.sql").read_text())
    sql((finance / "sql/postgresql/V003__consumption_balance.sql").read_text())
    sql("CREATE TABLE system_menus (name text, updated_at bigint, parent_id bigint, type int, path text)")
    sql((finance / "sql/postgresql/V006__finance_tables.sql").read_text())
    sql("""INSERT INTO finance_money_message_notification_outbox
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
        f'[application]\nname = "typed"\nversion = "1.0"\n[server]\nhost = "127.0.0.1"\nport = {port}\n')
    env = dict(os.environ, DB=db, INBOX=inbox, PORT=str(port), WRITER_GENERATION="1" if mode == "legacy" else "2")
    if os.environ.get("DOC_TEST") == "1":
        from payment_doc import verify_docs
        verify_docs(binary, Path(work), env, port, sql)
    output = Path(work) / "payment.log"
    with output.open("wb") as log, server([binary], work, env, port, sql, stdout=log) as proc:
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
        if mode != "legacy":
            if mode == "capacity":
                subprocess.run([binary, "capacity"], cwd=work, env=env, check=True, timeout=1800)
            extra = 20000 if mode == "capacity" else 0
            expect(sql("SELECT identities,occupied,retired FROM nd_event_capacity"), f"{7+extra}|6|{1+extra}")

            def verify_restored(name, generation):
                restored = dict(env, DB=db.rsplit("/", 1)[0]+"/"+name, WRITER_GENERATION=str(generation))
                subprocess.run([binary, "restored"], cwd=work, env=restored, check=True, timeout=60)

            handoff(sql, 7+extra, 2, verify_restored)
            print("PASS V084 capacity", sql("SELECT * FROM nd_event_capacity"))
        print("PASS delivery policy, discovered payment queries, transactional publish, rollback and replay")
    # Reject extra fields, including accidental request bodies, authorization headers or database URLs.
    lines = [line for line in output.read_text(encoding="utf-8").splitlines() if line.startswith("PAYMENT_DIAG")]
    expect(lines[:3], [
        "PAYMENT_DIAG config_rejected active=first",
        "PAYMENT_DIAG discovery_empty target=payment active=second",
        "PAYMENT_DIAG discovery_recovered target=payment active=second",
    ])
    expect(len(lines), 7)
    invocation = UUID(lines[3].split()[2].removeprefix("invocation="))
    operations = [UUID(line.split()[3].removeprefix("operation=")) for line in lines[3:5]]
    expect(len(set(operations)), 2)
    expect(lines[3:], [
        f"PAYMENT_DIAG {state} invocation={invocation} operation={operation} target={subscription} pinned=first"
        for state in ("READY", "HANDED_OFF")
        for operation, subscription in zip(operations, ("history.count", "history.record"))
    ])
    print("PASS payment diagnostics and subscription recovery")
    if env.get("PAYMENT_KORIS_PORT"):
        expect(output.read_text(encoding="utf-8").splitlines().count("KORIS_PAYMENT_OK"), 1)
        print("PASS Koris publication, stale CAS rejection, discovery and lease removal")
