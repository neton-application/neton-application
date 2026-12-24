"""Measure the actual payment edit/build/restart loop in a disposable project."""
import hashlib
import json
import os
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


def read_phases(lines):
    phases = {}
    for path, ms, state in re.findall(r"^PAYMENT_PHASE (\S+) (\d+) (\w+)$", lines, re.M):
        if path in phases:
            raise RuntimeError("Duplicate Gradle task observation")
        phases[path] = dict(ms=int(ms), state=state)
    return phases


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
    flags = [arg.split("=", 1)[1] for arg in sys.argv[3:] if arg.startswith("-Pkotlin.incremental.native=")]
    if flags:
        if len(flags) != 1 or flags[0] not in ("true", "false"):
            raise ValueError("Pass exactly one kotlin.incremental.native=true or false")
        out /= "incremental" if flags[0] == "true" else "baseline"
        toolchain = dict(toolchain, nativeIncrementalRequested=flags[0] == "true")
    out.mkdir(parents=True, exist_ok=True)
    report = out / ("restart.json" if os.getenv("PAYMENT_RESTART") == "1" else "feedback.json")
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
        if os.getenv("PAYMENT_RESTART") == "1":
            # The private copy stays immutable until all paired launches finish.
            # Always build and validate it before allowing a direct restart.
            expected = {"status": "PROCESSING", "messageId": None}
            cmd = [*args, "--init-script", here / "phases.gradle", link]
            flags = {"checked": "--no-configuration-cache", "cached": "--configuration-cache"}
            if any(flag in args for flag in flags.values()):
                raise ValueError("Restart comparison controls its own configuration cache flags")
            for mode, flag in flags.items():
                with (out / f"warm-{mode}.log").open("w") as stream:
                    subprocess.run([*cmd, flag], stdout=stream, stderr=subprocess.STDOUT, check=True, timeout=900)
            digest = hashlib.sha256(binary.read_bytes()).hexdigest()
            probe(binary, root, env, port, sql, expected, time.monotonic())
            for index in range(5):
                modes = ["checked", "cached", "direct"]
                for mode in modes[index % 3:] + modes[:index % 3]:
                    start = time.monotonic()
                    if mode in flags:
                        log = out / f"{index}-{mode}.log"
                        with log.open("w") as stream:
                            subprocess.run([*cmd, flags[mode]], stdout=stream, stderr=subprocess.STDOUT,
                                           check=True, timeout=900)
                        lines = log.read_text()
                        if mode == "cached" and "Configuration cache entry reused." not in lines.splitlines():
                            raise RuntimeError(f"Configuration cache missed, see {log}")
                        verify_tasks("restart", read_phases(lines), module, target)
                    if hashlib.sha256(binary.read_bytes()).hexdigest() != digest:
                        raise RuntimeError("Restart comparison binary changed")
                    result = probe(binary, root, env, port, sql, expected, start)
                    samples.append(dict(mode=mode, round=index, sha256=digest, **result))
                    print("RESTART_PAYMENT", index, mode, result["feedbackMs"], flush=True)
            return write_report(report, host, toolchain, samples, here)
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
                reused = "Configuration cache entry reused." in log.read_text().splitlines()
                if "--configuration-cache" in args and (index or mode != "clean") and not reused:
                    raise RuntimeError(f"Configuration cache missed in {index}-{mode}, see {log}")
                result = probe(binary, root, env, port, sql, expected, start)
                digest = hashlib.sha256(binary.read_bytes()).hexdigest()
                if mode in ("logic", "dto", "restart") and (digest == prior) != (mode == "restart"):
                    raise RuntimeError(f"Unexpected binary reuse or drift in {mode}")
                prior = digest
                phases = read_phases(log.read_text())
                verify_tasks(mode, phases, module, target)
                result.update(configurationCacheReused=reused, mode=mode, round=index, sha256=digest, phases=phases,
                              buildMs=round((built - start) * 1000, 2))
                samples.append(result)
                (out / f"{index}-{mode}.json").write_text(json.dumps(result, indent=2))
                print("DEBUG_PAYMENT", index, mode, result["feedbackMs"], flush=True)
    write_report(report, host, toolchain, samples, here)


def write_report(report, host, toolchain, samples, here):
    summary = {}
    for mode in sorted({row["mode"] for row in samples}):
        values = [row["feedbackMs"] for row in samples if row["mode"] == mode]
        summary[mode] = dict(medianMs=statistics.median(values), maxMs=max(values))
        if "phases" in samples[0]:
            links = [phase for row in samples if row["mode"] == mode for path, phase in row["phases"].items()
                     if path.startswith(":downstream-contract:linkDebugExecutable")]
            if len(links) != len(values):
                raise RuntimeError(f"Expected a single Debug link per sample in {mode}")
            executed = [phase["ms"] for phase in links if phase["state"] == "executed"]
            summary[mode].update(linkRuns=len(executed),
                                 medianLinkMs=statistics.median(executed) if executed else None)
    lock = here.parents[1] / "scripts/ci/dependencies.lock"
    report.write_text(json.dumps(dict(target=host, **toolchain, summary=summary, samples=samples,
        lockSha256=hashlib.sha256(lock.read_bytes()).hexdigest()), indent=2))
