"""AR-13 Release comparison. Invoked by PAYMENT_COST=1 bash tests/typed/check.sh."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time

here = Path(__file__).resolve().parent
neton = Path(sys.argv[2]).resolve()
sys.path.insert(0, str(neton / "tools/ci"))
from durable_dc03 import database, request
from native_process import server

host = {"darwin": "macosArm64", "linux": "linuxX64"}[sys.platform]
target = host[0].upper() + host[1:]
out = here.parents[1] / "build/payment-cost" / host
variants = ("base", "ws", "typed")


def timed_build(args, task, log):
    start = time.monotonic()
    with log.open("w") as stream:
        subprocess.run([*args, "--console=plain", "--init-script", here / "phases.gradle", task],
                       stdout=stream, stderr=subprocess.STDOUT, check=True)
    elapsed = round(time.monotonic() - start, 3)
    phases = {}
    for name in ("kspKotlin", "compileKotlin", "linkReleaseExecutable"):
        path = ":downstream-contract:" + name + target
        rows = re.findall(rf"^PAYMENT_PHASE {path} (\d+) (\w+)$", log.read_text(), re.M)
        if len(rows) != 1 or rows[0][1] != "executed":
            raise RuntimeError(f"Missing or reused phase {path}: {rows}, see {log}")
        phases[name] = int(rows[0][0])
    return elapsed, phases


def build():
    out.mkdir(parents=True, exist_ok=True)
    (out / "phases.json").unlink(missing_ok=True)
    with tempfile.TemporaryDirectory() as work:
        # Mutate only an isolated consumer. Keep its relative finance source path.
        project = Path(work) / "application/tests/typed"
        shutil.copytree(here, project, ignore=shutil.ignore_patterns("build", ".gradle", "__pycache__"))
        finance = Path("neton-application-module-finance/src/commonMain")
        shutil.copytree(here.parents[2] / finance, Path(work) / finance)
        source = project / "cost/common/Main.kt"
        original = source.read_text()
        edited = original.replace('text("ready")', 'text("ready-2")')
        if edited == original:
            raise RuntimeError("missing incremental edit marker")
        for variant in variants:
            args = ["./gradlew", *sys.argv[3:], "--no-build-cache", "-Pneton.database.driver=postgres",
                    f"-Pneton.contractDir={project}", f"-Ppayment.cost={variant}"]
            task = f":downstream-contract:linkReleaseExecutable{target}"
            source.write_text(original)
            subprocess.run([*args, ":downstream-contract:clean", ":downstream-contract:api:compileKotlin" + target],
                           check=True)
            times = dict(target=host, phasesMs={}, cache="no-build-cache; dependencies warm",
                         lockSha256=hashlib.sha256((here.parents[1] / "scripts/ci/dependencies.lock").read_bytes()).hexdigest())
            artifact = project / "build/bin" / host / "releaseExecutable/downstream-contract.kexe"
            for phase in ("clean", "incremental"):
                if phase == "incremental":
                    source.write_text(edited)
                times[phase], times["phasesMs"][phase] = timed_build(
                    args, task, out / f"{variant}-{phase}.log")
                digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
                if phase == "clean":
                    binary = out / variant
                    shutil.copy2(artifact, binary)
                    times.update(sha256=digest, size=binary.stat().st_size)
                elif digest == times["sha256"]:
                    raise RuntimeError("source edit left the Release binary unchanged")
            (out / f"{variant}-build.json").write_text(json.dumps(times))
            print("BUILD_COST", variant, times, flush=True)


def measure(variant, root, env, port, sql):
    started = time.monotonic()
    with server([out / variant], root, env, port, sql, stdout=subprocess.DEVNULL) as proc:
        for _ in range(200):
            if proc.poll() is not None:
                raise RuntimeError("startup failed")
            try:
                if request(port, "/ready") == (200, b"ready"):
                    break
            except ConnectionError:
                pass
            time.sleep(.05)
        else:
            raise TimeoutError(variant)
        def query():
            code, raw = request(port, "/cost/1")
            if code != 200 or json.loads(raw)["data"] != {"status": "PROCESSING", "messageId": None}:
                raise ValueError((variant, code, raw))
        query()
        first_ms = round((time.monotonic() - started) * 1000, 3)
        for _ in range(99):
            query()
        samples, rss = [], []
        for _ in range(10):
            for _ in range(100):
                start = time.perf_counter_ns()
                query()
                samples.append(time.perf_counter_ns() - start)
            rss.append(int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(proc.pid)])))
    return dict(mode=variant, firstPaymentMs=first_ms, rps=round(1e9 * len(samples) / sum(samples), 1),
                p99us=sorted(samples)[989] / 1000, rssKiB=statistics.median(rss),
                latencyNs=samples, rssSamplesKiB=rss)


def toolchain():
    app = here.parents[1]
    catalog = (app / "gradle/libs.versions.toml").read_text()
    wrapper = (app / "gradle/wrapper/gradle-wrapper.properties").read_text()
    return dict(kotlin=re.search(r'^kotlin = "([^"]+)"', catalog, re.M)[1],
                  ksp=re.search(r'^ksp = "([^"]+)"', catalog, re.M)[1],
                  gradle=re.search(r'gradle-([0-9.]+)-', wrapper)[1])


def summarize():
    report = dict(target=host, **toolchain(), variants={})
    for variant in variants:
        record = json.loads((out / f"{variant}-build.json").read_text())
        if record["sha256"] != hashlib.sha256((out / variant).read_bytes()).hexdigest():
            raise RuntimeError(f"Wrong binary for {variant}")
        samples = [json.loads((out / f"{variant}-{i}.json").read_text())["firstPaymentMs"]
                   for i in range(3)]
        record.update(firstPaymentMs=samples, medianMs=statistics.median(samples), maxMs=max(samples))
        report["variants"][variant] = record
    (out / "phases.json").write_text(json.dumps(report, indent=2))


def run():
    if sys.argv[1] == "run":
        (out / "phases.json").unlink(missing_ok=True)
    finance = here.parents[2] / "neton-application-module-finance/sql/postgresql"
    with database("outbox") as (db, sql), tempfile.TemporaryDirectory() as root:
        for name in ("V001__schema", "V003__consumption_balance"):
            sql((finance / (name + ".sql")).read_text())
        sql("CREATE TABLE system_menus (name text, updated_at bigint, parent_id bigint, type int, path text)")
        sql((finance / "V006__finance_tables.sql").read_text())
        sql("""INSERT INTO finance_money_message_notification_outbox
            (id,event_type,payload_json,ref_type,ref_id,status) VALUES
            (1,'RED_PACKET_CARD','{}','RED_PACKET',1,0)""")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        config = Path(root) / "config"
        config.mkdir()
        (config / "application.conf").write_text(f'[application]\nname="cost"\nversion="1"\n[server]\nhost="127.0.0.1"\nport={port}\n')
        (config / "delivery.conf").write_text("retentionSeconds = 600\n")
        (config / "window.conf").write_text("acceptSeconds = 120\n")
        env = dict(os.environ, DB=db, PORT=str(port))
        if sys.argv[1] == "debug":
            from debug_feedback import run_debug
            return run_debug(here, host, target, root, env, port, sql, toolchain())
        for i in range(3):
            for variant in variants[i:] + variants[:i]:
                result = measure(variant, root, env, port, sql)
                (out / f"{variant}-{i}.json").write_text(json.dumps(result))
                print("RUN_COST", variant, result["rps"], result["p99us"], result["rssKiB"], flush=True)

    summarize()


if __name__ == "__main__":
    {"build": build, "run": run, "debug": run}[sys.argv[1]]()
