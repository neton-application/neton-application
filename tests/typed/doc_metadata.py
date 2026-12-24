"""Run with python3 tests/typed/doc_metadata.py /path/to/neton [Gradle flags]."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

here = Path(__file__).resolve().parent
# Retain the checkout argument for compatibility with check.sh callers.
if not __debug__ or len(sys.argv) < 2:
    raise SystemExit(__doc__)


host = {"darwin": "macosArm64", "linux": "linuxX64", "win32": "mingwX64"}[sys.platform]
task = ":downstream-contract:kspKotlin" + host[0].upper() + host[1:]


def check(stage, *options, failure=None):
    result = subprocess.run([
        here.parents[1] / ("gradlew.bat" if sys.platform == "win32" else "gradlew"), *sys.argv[2:], "-Pneton.database.driver=postgres",
        f"-Pneton.contractDir={project}", "--build-cache", "-Pksp.incremental=true", *options,
        task
    ], cwd=here.parents[1], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=300)
    if failure:
        assert result.returncode and failure in result.stdout, result.stdout[-4000:]
        return result.stdout
    assert result.returncode == 0, result.stdout[-4000:]
    line = next(line for line in result.stdout.splitlines() if f"> Task {task}" in line)
    print(stage, line, flush=True)
    if stage == "restore":
        assert "FROM-CACHE" in line
    return (project / f"build/generated/ksp/{host}/{host}Main/kotlin/neton/core/generated/GeneratedInitializer.kt").read_text()


with tempfile.TemporaryDirectory() as work:
    root = Path(work)
    project = root / "application/tests/typed"
    shutil.copytree(here, project, ignore=shutil.ignore_patterns("build", ".gradle", "__pycache__"))
    payment = "neton-application-module-finance"
    shutil.copytree(here.parents[2] / payment / "src/commonMain", root / payment / "src/commonMain")
    src = project / "src/nativeMain/kotlin"
    baseline = check("initial")
    assert "业务编号列表" not in baseline and "消息编号" in baseline
    enabled = check("kdoc", "-PdocKDoc=true")
    assert "业务编号列表" in enabled and "批量查询投递状态" in enabled and "PRIVATE_KDOC" not in enabled
    assert check("disable") == baseline
    extra = src / "Other.kt"
    extra.write_text('''package other
import neton.core.annotations.Controller
import neton.core.annotations.Get
annotation class ApiOperation(val summary: String)
@Controller("/extra")
class Extra {
    @ApiOperation("MUST_NOT_LEAK")
    @Get("/plain")
    fun plain() = "ok"
}
''')
    added = check("add")
    assert "MUST_NOT_LEAK" not in added and "other.Extra" in added and "paymentDelivery" in added
    shutil.rmtree(project / "build")
    assert check("restore") == added
    source = src / "PaymentDoc.kt"
    original = source.read_text()
    changed = original.replace('tags = ["Payment", "Receipt", "Receipt"]', 'tags = ["Receipt", "Audit"]')
    assert changed != original
    source.write_text(changed)
    tagged = check("receipt tags after cache restore", "--no-build-cache")
    assert 'listOf("Payment", "Receipt", "Audit")' in tagged and '"Audit"' not in baseline
    source.write_text(original)
    assert check("restore receipt tags", "--no-build-cache") == added
    source.write_text(original.replace("消息编号", "回执编号"))
    edited = check("edit after restore", "--no-build-cache")
    assert "回执编号" in edited and "消息编号" not in edited and "other.Extra" in edited
    extra.unlink()
    deleted = check("delete sibling", "--no-build-cache")
    assert "other.Extra" not in deleted and "回执编号" in deleted
    shutil.rmtree(project / "build")
    assert check("clean comparison", "--no-build-cache") == deleted
    source.write_text(original)
    assert check("restore original", "--no-build-cache") == baseline
    source.write_text(original.replace('@ApiField("投递状态")', '@param:ApiField("投递状态")\n    @property:ApiField("冲突")'))
    log = check("conflict", failure="NETON_DOC_FIELD_CONFLICT")
    lines = source.read_text().splitlines()
    for marker in ("@param:ApiField", "@property:ApiField"):
        number = next(i for i, line in enumerate(lines, 1) if marker in line)
        assert f"{marker} (PaymentDoc.kt:{number})" in log, log[-4000:]
    source.write_text(original.replace('PaymentDelivery::class)', 'String::class)'))
    check("wrong response", failure="NETON_DOC_RESPONSE_TYPE")
    source.write_text(original.replace('@Header("X-Locale")', '@Header("x-CHANNEL")'))
    check("header collision", failure="NETON_DOC_BINDING: duplicate binding HEADER x-CHANNEL")
    source.write_text(original.replace('@Cookie("view")', '@Cookie(" ")'))
    check("blank cookie name", failure="NETON_DOC_BINDING: empty name COOKIE")
    print("NETON_DOC_METADATA_OK")
