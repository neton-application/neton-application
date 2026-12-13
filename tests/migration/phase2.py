"""Called by command.sh inside its disposable loopback cluster."""
import json
import os
import re
import subprocess
import sys
import time

binary, admin = sys.argv[1:]
assert re.fullmatch(r"postgresql://migrator:test@127\.0\.0\.1:\d+/postgres", admin)
env = {k: os.environ[k] for k in ("PATH", "HOME")}
uri = admin.rsplit("/", 1)[0] + "/phase2"


def sql(statement, database=uri):
    return subprocess.check_output(
        ["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", database, "-c", statement],
        text=True, timeout=8,
    ).strip()


def start(*args, db=uri):
    argv = [binary, "migrate", *args]
    if "--format" not in args:
        argv.append("--format=json")
    if db:
        argv.append("--database.default.uri=" + db)
    return subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def finish(proc, code, error=None):
    try:
        out, err = proc.communicate(timeout=25)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise
    assert proc.returncode == code, (proc.returncode, out, err)
    data = json.loads(out)
    assert data["schemaVersion"] == 1 and data["exitCode"] == code
    assert (data["error"] or {}).get("code") == error, data
    assert "postgresql://" not in out and "migrator:test" not in out
    return data


sql("CREATE DATABASE phase2", admin)
for args in [("bad",), ("up", "extra"), ("up", "--unknown.namespace=unused"), ("up", "--lock-timeout=-1"),
             ("up", "--lock-timeout=oops"), ("status", "--dry-run"),
             ("verify", "--lock-timeout=1"), ("up", "--dry-run", "--lock-timeout", "0")]:
    finish(start(*args), 64, "INVALID_ARGUMENTS")
finish(start("status", db=None), 4, "DATABASE_CONNECT_FAILED")
finish(start("verify"), 3, "HISTORY_MISSING")
finish(start("status", "--format", "json"), 1)
plan = finish(start("up", "--dry-run"), 1)
assert plan["dryRun"] and not plan["historyExists"]
scripts = plan["scripts"]
assert len(scripts) == plan["summary"]["pending"] > 0
assert all(s["order"] == n and s["checksum"] for n, s in enumerate(scripts, 1))
assert sql("SELECT count(*) FROM pg_tables WHERE schemaname='public'") == "0"
print("PASS JSON, validation, empty database dry run")

# Stop the first DDL while the real CLI owns the lock. No test hooks in production.
sql("""CREATE FUNCTION slow_ddl() RETURNS event_trigger LANGUAGE plpgsql AS $$
       BEGIN PERFORM pg_sleep(4); END $$;
       CREATE EVENT TRIGGER slow_create ON ddl_command_start
       WHEN TAG IN ('CREATE TABLE') EXECUTE FUNCTION slow_ddl()""")


def blocked_writer():
    proc = start("up")
    for _ in range(120):
        pid = sql("""SELECT pid FROM pg_locks JOIN pg_stat_activity USING(pid)
                     WHERE locktype='advisory' AND granted AND datname='phase2'
                     AND wait_event='PgSleep'""")
        if pid.isdigit():
            return proc, pid
        if proc.poll() is not None:
            raise AssertionError(proc.communicate())
        time.sleep(.05)
    proc.kill()
    proc.wait()
    raise AssertionError("no writer holding advisory lock on DDL session")


owner, pid = blocked_writer()
failure = finish(start("up", "--lock-timeout=0"), 2, "MIGRATION_LOCK_TIMEOUT")
assert failure["error"]["retryable"]
before = time.monotonic()
finish(start("up", "--lock-timeout", "1"), 2, "MIGRATION_LOCK_TIMEOUT")
assert .9 <= time.monotonic() - before < 3
finish(start("up", "--dry-run"), 1)
assert sql("SELECT pg_terminate_backend(" + pid + ")") == "t"
finish(owner, 2, "MIGRATION_LOCK_LOST")
assert sql("SELECT to_regclass('neton_schema_history') IS NULL") == "t"
print("PASS lock contention, bounded wait, read-only preview, session loss")

owner, pid = blocked_writer()
owner.kill()
owner.wait(timeout=5)
# PostgreSQL may finish sleeping before noticing client exit.
for _ in range(150):
    if sql("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND pid=" + pid) == "0":
        break
    time.sleep(.05)
else:
    raise AssertionError("lock survived client termination")
sql("DROP EVENT TRIGGER slow_create; DROP FUNCTION slow_ddl()")
print("PASS forced process termination releases lock")

# Track the transaction and backend of every committed record, without modifying any module SQL.
sql("""CREATE TABLE audit_history(module_id text, version text, backend int, tx bigint);
       CREATE FUNCTION audit_apply() RETURNS trigger LANGUAGE plpgsql AS $$
       BEGIN
         IF NOT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory'
                        AND granted AND pid=pg_backend_pid()) THEN
           RAISE EXCEPTION 'history recorded without migration lock';
         END IF;
         INSERT INTO audit_history VALUES (NEW.module_id,NEW.version,pg_backend_pid(),txid_current());
         RETURN NEW;
       END $$;
       CREATE FUNCTION attach_audit() RETURNS event_trigger LANGUAGE plpgsql AS $$
       BEGIN
         IF EXISTS (SELECT 1 FROM pg_event_trigger_ddl_commands()
                    WHERE object_identity='public.neton_schema_history') THEN
           CREATE TRIGGER record_apply BEFORE INSERT ON neton_schema_history
             FOR EACH ROW EXECUTE FUNCTION audit_apply();
         END IF;
       END $$;
       CREATE EVENT TRIGGER install_audit ON ddl_command_end
       WHEN TAG IN ('CREATE TABLE') EXECUTE FUNCTION attach_audit()""")
# Fail the second history write. The first script must remain committed, the second
# must roll back, and the waiter must re-read the failure rather than retry it.
sql("CREATE DATABASE phase2_failure TEMPLATE phase2", admin)
failure_uri = uri + "_failure"
sql("""CREATE OR REPLACE FUNCTION audit_apply() RETURNS trigger LANGUAGE plpgsql AS $$
       BEGIN
         IF NEW.success AND (SELECT count(*) FROM neton_schema_history) = 1 THEN
           PERFORM pg_sleep(.4);
           RAISE EXCEPTION 'private-driver-detail';
         END IF;
         RETURN NEW;
       END $$""", failure_uri)
pair = [start("up", db=failure_uri) for _ in range(2)]
errors = []
for worker in pair:
    out, err = worker.communicate(timeout=15)
    assert worker.returncode == 2 and "private-driver-detail" not in out, (out, err)
    report = json.loads(out)
    errors.append(report["error"]["code"])
    if report["error"]["code"] == "SCRIPT_FAILED":
        assert report["summary"]["applied"] == 1
        assert [row["state"] for row in report["scripts"]] == ["APPLIED", "FAILED"]
assert sorted(errors) == ["PREVIOUS_FAILURE", "SCRIPT_FAILED"], errors
assert sql("SELECT success FROM neton_schema_history ORDER BY success DESC", failure_uri) == "t\nf"
print("PASS two writers, partial commit, failure redaction and blocked retry")

workers = [start("up") for _ in range(10)]
results = [finish(worker, 0) for worker in workers]
assert sorted(r["summary"]["applied"] for r in results) == [0] * 9 + [len(scripts)]
applied = next(r["scripts"] for r in results if r["scripts"])
assert [(s["moduleId"], s["version"]) for s in scripts] == [(s["moduleId"], s["version"]) for s in applied]
assert sql("SELECT count(*) FROM neton_schema_history WHERE success") == str(len(scripts))
assert sql("SELECT count(DISTINCT backend) FROM audit_history") == "1"
assert sql("SELECT count(DISTINCT tx) FROM audit_history") == str(len(scripts))
assert sql("SELECT count(*) FROM audit_history") == str(len(scripts))
sql("DROP EVENT TRIGGER install_audit")
assert finish(start("up", "--dry-run"), 0)["scripts"] == []
finish(start("verify"), 0)
finish(start("status"), 0)
print("PASS 10 concurrent writers, one execution of", len(scripts), "scripts in plan order")

# Hold the real key from a separate backend. A second history table must not contend.
sql("CREATE TABLE alternate_history AS SELECT * FROM neton_schema_history")
holder = subprocess.Popen(["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", uri, "-c",
    "SELECT pg_advisory_lock(hashtextextended('neton-migration:public:neton_schema_history',0)); SELECT pg_sleep(12)"],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(100):
        pid = sql("""SELECT pid FROM pg_locks JOIN pg_stat_activity USING(pid)
                     WHERE locktype='advisory' AND granted AND datname='phase2'""")
        if pid.isdigit():
            break
        time.sleep(.05)
    assert pid.isdigit()
    finish(start("up", "--lock-timeout=0"), 2, "MIGRATION_LOCK_TIMEOUT")
    finish(start("up", "--lock-timeout=0", "--database.migration.history_table=alternate_history"), 0)
finally:
    if pid.isdigit():
        sql("SELECT pg_terminate_backend(" + pid + ")")
    holder.wait(timeout=15)
print("PASS different history tables do not contend")

sql("UPDATE neton_schema_history SET module_id='gone_'||module_id")
for args in [("up",), ("up", "--dry-run"), ("status",), ("verify",)]:
    finish(start(*args), 3, "SCRIPT_MISSING")
sql("UPDATE neton_schema_history SET module_id=substr(module_id,6), checksum='changed'")
for args in [("up",), ("up", "--dry-run"), ("status",), ("verify",)]:
    finish(start(*args), 3, "CHECKSUM_MISMATCH")
sql("UPDATE neton_schema_history SET success=false")
for args in [("up",), ("up", "--dry-run"), ("status",)]:
    finish(start(*args), 2, "PREVIOUS_FAILURE")
print("PASS missing, checksum and failed history blockers")
