"""Run with python3 tests/typed/doc_metadata.py /path/to/neton [Gradle flags]."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

here = Path(__file__).resolve().parent
# Retain the checkout argument for compatibility with check.sh callers.
if len(sys.argv) < 2:
    raise SystemExit(__doc__)


def check(stage, *options, failure=None):
    result = subprocess.run([
        "./gradlew", *sys.argv[2:], "-Pneton.database.driver=postgres",
        f"-Pneton.contractDir={project}", "--build-cache", "-Pksp.incremental=true", *options,
        ":downstream-contract:kspKotlinMacosArm64"
    ], cwd=here.parents[1], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=300)
    if failure:
        assert result.returncode and failure in result.stdout, result.stdout[-4000:]
        return
    assert result.returncode == 0, result.stdout[-4000:]
    line = next(line for line in result.stdout.splitlines() if "> Task :downstream-contract:kspKotlinMacosArm64" in line)
    print(stage, line, flush=True)
    if stage == "restore":
        assert "FROM-CACHE" in line
    return (project / "build/generated/ksp/macosArm64/macosArm64Main/kotlin/neton/core/generated/GeneratedInitializer.kt").read_text()


with tempfile.TemporaryDirectory() as work:
    root = Path(work)
    project = root / "application/tests/typed"
    shutil.copytree(here, project, ignore=shutil.ignore_patterns("build", ".gradle", "__pycache__"))
    payment = "neton-application-module-payment"
    (root / payment).symlink_to(here.parents[2] / payment, target_is_directory=True)
    src = project / "src/macosArm64Main/kotlin"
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
    extra.unlink()
    assert check("delete", "--no-build-cache") == baseline
    source = src / "PaymentDoc.kt"
    original = source.read_text()
    source.write_text(original.replace('@ApiField("投递状态")', '@param:ApiField("投递状态") @property:ApiField("冲突")'))
    check("conflict", failure="NETON_DOC_FIELD_CONFLICT")
    source.write_text(original.replace('PaymentDelivery::class)', 'String::class)'))
    check("wrong response", failure="NETON_DOC_RESPONSE_TYPE")
    print("NETON_DOC_METADATA_OK")
