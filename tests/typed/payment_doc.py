"""Optional DOC-05 acceptance against the actual payment outbox and loopback HTTP."""
import http.client
import json
import os
import shutil
from pathlib import Path
import subprocess
import time

from native_process import server
from durable_dc03 import request
from neton_doc import SCALAR, package_doc


def verify_receipt(port, raw):
    document = json.loads(raw)
    assert document["tags"] == [{"name": "Payment", "description": "支付"}], document["tags"]
    op = document["paths"]["/payment/{kind}/receipt/{id}"]["get"]
    assert document["paths"]["/payment/{kind}/batch"]["get"]["tags"] == ["Payment"]
    assert op["tags"] == ["Payment", "Receipt"], op["tags"]
    assert op["deprecated"] and "400" in op["responses"]
    assert b"internalOnly" not in raw and b"MUST_NOT_LEAK" not in raw
    assert [(x["in"], x["name"], x.get("required", False)) for x in op["parameters"]] == [
        ("path", "kind", True), ("path", "id", True), ("header", "X-Channel", False),
        ("header", "X-Locale", False), ("cookie", "view", True), ("query", "note", False),
    ]
    cases = [
        ("", [], None),
        ("", [("Cookie", "view=short")], ("", None, "short", None)),
        ("?note=", [("X-Locale", ""), ("Cookie", "view=")], ("", "", "", None)),
        ("?note=%20&note=next", [("Cookie", "view=normal")], ("", None, "normal", None)),
        ("?note=a&note=b", [("x-channel", "a"), ("X-Channel", "b"), ("Cookie", "view=x; view=y")],
         ("a", None, "y", "a")),
    ]
    for query, headers, expected in cases:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.putrequest("GET", "/payment/RED_PACKET/receipt/1" + query)
            for key, value in headers:
                conn.putheader(key, value)
            conn.endheaders()
            response = conn.getresponse()
            body = json.loads(response.read())
            if expected is None:
                assert response.status == 400 and body["errors"][0]["field"] == "view", body
            else:
                assert response.status == 200 and body["data"] == dict(
                    state="PROCESSING", **dict(zip(("channel", "locale", "view", "note"), expected))
                ), body
        finally:
            conn.close()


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
    # The application owns this list independently of KSP and exportDoc.
    expected = [{"method": "GET", "path": "/payment/" + path}
                for path in ("{kind}", "{kind}/batch", "{kind}/receipt/{id}")]
    expected.append(dict(method="GET", path="/payment/internal/status", excluded="diagnostic"))
    inventory = root / "mounted.json"
    inventory.write_text(json.dumps(expected))
    # Older pinned packagers lack --inventory. Always check their private ledger too.
    from inspect import signature
    options = {"inventory": inventory} if "inventory" in signature(package_doc).parameters else {}
    report = package_doc(source, root, Path(archive), **options)
    assert sorted(report["coverage"], key=lambda r: r["path"]) == sorted(expected, key=lambda r: r["path"])
    if options:
        assert len(report["inventorySha256"]) == 64
        print("NETON_PAYMENT_INVENTORY_OK")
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
            verify_receipt(port, raw)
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
