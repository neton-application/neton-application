"""Optional DOC-05 acceptance against the actual payment outbox and loopback HTTP."""
import json
import os
import shutil
from pathlib import Path
import subprocess
import time

from native_process import server
from durable_dc03 import request
from neton_doc import SCALAR, package_doc


def verify_docs(binary, root, env, port, sql):
    npm = shutil.which("npm")
    if not npm:
        raise FileNotFoundError("payment document acceptance requires npm")

    def run(*args):
        subprocess.run(args, cwd=root, check=True, timeout=100)

    source = root / "export"
    subprocess.run([binary, "export", "--file"], cwd=root, check=True, timeout=15)
    archive = os.environ.get("NETON_SCALAR_ARCHIVE")
    # The beta.1 packager calls bare npm, which CreateProcess cannot resolve to npm.cmd.
    # Supply the archive through its existing SHA-256 checked input on every host.
    if not archive:
        name = subprocess.check_output(
            [npm, "pack", "--silent", "--ignore-scripts", "@scalar/api-reference@" + SCALAR],
            cwd=root, text=True, timeout=100,
        ).strip()
        archive = root / name
    report = package_doc(source, root, Path(archive))
    assert any(item.get("excluded") == "diagnostic" for item in report["coverage"])
    public = root / "public"
    shutil.copytree(public / "doc-assets", root / "doc-assets")
    raw = (public / "openapi.json").read_bytes()
    assert b"internal" not in raw and b"PRIVATE_KDOC" not in raw
    batch = json.loads(raw)["paths"]["/payment/{kind}/batch"]["get"]
    assert "summary" not in batch and "description" not in batch["parameters"][1]
    assert batch["parameters"][1]["explode"] and batch["parameters"][1]["schema"]["type"] == "array"
    operation = json.loads(raw)["paths"]["/payment/{kind}"]["get"]
    assert operation["summary"] == "查询投递结果", ascii(operation["summary"])
    assert operation["tags"] == ["Payment"], operation["tags"]
    _, ref, details = operation["parameters"]
    assert ref["name"] == "ref_id" and ref["required"] and ref["schema"]["example"] == 1
    assert details["schema"]["default"] is True
    invalid = operation["responses"]["400"]["content"]["application/json"]["schema"]
    response = operation["responses"]["200"]
    assert response["description"] == "当前投递结果"
    data = response["content"]["application/json"]["schema"]["properties"]["data"]
    assert data["description"] == "支付消息投递结果"
    assert data["properties"]["message_id"]["description"] == "消息编号"
    cli = [npm, "exec", "--yes", "--package=@redocly/cli@2.84.0", "--", "redocly"]
    run(*cli, "lint", "public/openapi.json", "--extends=spec")
    run(*cli, "generate-client", "public/openapi.json", "--output=client.ts",
        f"--server-url=http://127.0.0.1:{port}")
    run(npm, "exec", "--yes", "--package=typescript@5.9.3", "--", "tsc", "--strict",
        "--noEmitOnError", "--target", "es2022", "--module", "es2022", "--outDir", "compiled", "client.ts")
    clean = {k: v for k, v in env.items() if k not in {"NETON_ENV", "ENV", "NODE_ENV", "DOC_CUSTOM"}}
    for name, custom in [(None, False), ("prod", False), ("unknown", False), ("dev", True), ("dev", False)]:
        child = clean.copy()
        if name:
            child["NETON_ENV"] = name
        if custom:
            child["DOC_CUSTOM"] = "yes"
        with server([binary, "docs"], root, child, port, sql) as proc:
            for _ in range(200):
                if proc.poll() is not None:
                    raise RuntimeError("payment server failed to start")
                try:
                    status, body = request(port, "/payment/internal/status")
                    assert status == 200, (status, body)
                    break
                except ConnectionError:
                    time.sleep(.05)
            else:
                raise TimeoutError("payment server")
            if name != "dev" or custom:
                for path in ("/docs", "/openapi.json", "/docs/scalar.js"):
                    assert request(port, path)[0] == 404, (name, path)
            if name != "dev":
                continue
            spec, ui = ("/api/spec.json", "/api/docs") if custom else ("/openapi.json", "/docs")
            status, body = request(port, spec)
            assert status == 200 and body == raw, (status, body[:300])
            assert spec.encode() in request(port, ui)[1]
            assert request(port, ui + "/scalar.js") == (200, (public / "doc-assets/scalar.js").read_bytes())
            status, missing = request(port, "/payment/RED_PACKET")
            error = json.loads(missing)
            assert status == 400 and error["code"] == invalid["properties"]["code"]["const"]
            assert error["data"] is None and error["errors"][0]["field"] == "ref_id"
            run("node", "--input-type=module", "-e", """
              import assert from 'node:assert/strict';
              import {paymentDelivery, batchDelivery, ApiError} from './compiled/client.js';
              const path = {kind:'RED_PACKET'};
              const result = await paymentDelivery({path,query:{ref_id:1}});
              assert.deepEqual(result.data,{state:'PROCESSING',message_id:null});
              const batch = await batchDelivery({path,query:{ids:[1,2]}});
              assert.deepEqual(batch.data,[result.data,result.data]);
              await assert.rejects(()=>paymentDelivery({path,query:{ref_id:'invalid'}}),
                error=>error instanceof ApiError && error.status===400);
            """)
    print("NETON_PAYMENT_DOC_OK")
