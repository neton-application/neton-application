"""Measure the actual payment edit/build/restart loop in a disposable project."""
import hashlib
import json
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

from durable_dc03 import request
from native_process import server


def probe(binary, root, env, port, sql, expected, start):
    launched = time.monotonic()
    with server([binary], root, env, port, sql, stdout=subprocess.DEVNULL) as proc:
        for _ in range(500):
            if proc.poll() is not None:
                raise RuntimeError("Debug binary exited before payment response")
            try:
                code, raw = request(port, "/cost/1")
            except ConnectionRefusedError:
                time.sleep(.01)
                continue
            if code != 200 or json.loads(raw)["data"] != expected:
                raise RuntimeError("Stale or invalid payment response")
            received = time.monotonic()
            break
        else:
            raise TimeoutError("Payment query was never ready")
    return {key: round(delta * 1000, 2) for key, delta in {
        "firstPaymentMs": received - launched, "feedbackMs": received - start,
        "stopMs": time.monotonic() - received}.items()}


def verify_tasks(mode, phases, module, target):
    for prefix in (module, module + "api:"):
        tasks = ["compileKotlin", "kspKotlin"]
        if prefix == module:
            tasks.append("linkDebugExecutable")
        reused = mode == "restart" or (mode == "logic" and prefix != module)
        expected = "unchanged" if reused else "executed"
        for task in tasks:
            path = prefix + task + target
            actual = phases.get(path, {}).get("state")
            if actual != expected:
                raise RuntimeError(f"{mode}: {path} expected {expected}, got {actual}")


def run_debug(here, host, target, root, env, port, sql, toolchain):
    out = here.parents[1] / "build/payment-debug" / host
    out.mkdir(parents=True, exist_ok=True)
    report = out / "feedback.json"
    report.unlink(missing_ok=True)
    samples = []
    with tempfile.TemporaryDirectory() as work:
        project = Path(work) / "application/tests/typed"
        shutil.copytree(here, project, ignore=shutil.ignore_patterns("build", ".gradle", "__pycache__"))
        finance = Path("neton-application-module-finance/src/commonMain")
        shutil.copytree(here.parents[2] / finance, Path(work) / finance)
        source = project / "cost/common/Main.kt"
        api = project / "api/src/nativeMain/kotlin/Api.kt"
        original, dto = source.read_text(), api.read_text()
        if original.count("DeliveryStatus(state, message)") != 1 or dto.count("val messageId: String?") != 1:
            raise RuntimeError("Payment source markers changed")
        args = ["./gradlew", *sys.argv[3:], "--no-build-cache", "--console=plain",
                "-Pneton.database.driver=postgres", f"-Pneton.contractDir={project}", "-Ppayment.cost=base"]
        module = ":downstream-contract:"
        link = module + "linkDebugExecutable" + target
        binary = project / "build/bin" / host / "debugExecutable/downstream-contract.kexe"
        for index in range(5):
            source.write_text(original)
            api.write_text(dto)
            expected = {"status": "PROCESSING", "messageId": None}
            prior = None
            for mode in ("clean", "logic", "dto", "restart", "rebuild"):
                if mode in ("clean", "rebuild"):
                    subprocess.run([*args, module + "clean", module + "api:clean"], check=True)
                start = time.monotonic()
                if mode == "logic":
                    marker = f"-v{index}"
                    source.write_text(original.replace("DeliveryStatus(state, message)",
                                                        f'DeliveryStatus(state + "{marker}", message)'))
                    expected["status"] += marker
                if mode == "dto":
                    alias = f"message_{index}"
                    api.write_text(dto.replace("val messageId: String?",
                        f'@kotlinx.serialization.SerialName("{alias}") val messageId: String?'))
                    expected[alias] = expected.pop("messageId")
                log = out / f"{index}-{mode}.log"
                with log.open("w") as stream:
                    subprocess.run([*args, "--init-script", here / "phases.gradle", link],
                                   stdout=stream, stderr=subprocess.STDOUT, check=True, timeout=900)
                built = time.monotonic()
                result = probe(binary, root, env, port, sql, expected, start)
                digest = hashlib.sha256(binary.read_bytes()).hexdigest()
                if mode in ("logic", "dto", "restart") and (digest == prior) != (mode == "restart"):
                    raise RuntimeError(f"Unexpected binary reuse or drift in {mode}")
                prior = digest
                phases = {}
                for path, ms, state in re.findall(r"^PAYMENT_PHASE (\S+) (\d+) (\w+)$", log.read_text(), re.M):
                    if path in phases:
                        raise RuntimeError("Duplicate Gradle task observation")
                    phases[path] = dict(ms=int(ms), state=state)
                verify_tasks(mode, phases, module, target)
                result.update(mode=mode, round=index, sha256=digest, phases=phases,
                              buildMs=round((built - start) * 1000, 2))
                samples.append(result)
                (out / f"{index}-{mode}.json").write_text(json.dumps(result, indent=2))
                print("DEBUG_PAYMENT", index, mode, result["feedbackMs"], flush=True)
    summary = {}
    for mode in sorted({row["mode"] for row in samples}):
        values = [row["feedbackMs"] for row in samples if row["mode"] == mode]
        summary[mode] = dict(medianMs=statistics.median(values), maxMs=max(values))
    lock = here.parents[1] / "scripts/ci/dependencies.lock"
    report.write_text(json.dumps(dict(target=host, **toolchain, summary=summary, samples=samples,
        lockSha256=hashlib.sha256(lock.read_bytes()).hexdigest()), indent=2))
