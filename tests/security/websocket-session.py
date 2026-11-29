"""Real HTTP logout/refresh and WebSocket session binding against the acceptance executable."""

import base64
import hmac
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from urllib.request import Request, urlopen

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

if not __debug__:
    raise RuntimeError("Run the acceptance fixture with Python assertions enabled")


origin, device, redis_port = sys.argv[1:]
admin_one, admin_two, account_one, account_two = map(json.loads, sys.stdin)
admin = "/admin/system/auth"
account = "/app/auth"


def request(path, *, token=None, body=None):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body or {}).encode()
    with urlopen(Request(origin + path, data=data, headers=headers, method="POST"), timeout=5) as response:
        result = json.load(response)
        assert result["code"] == 0, (path, result["code"])
        return result.get("data")


def socket(realm, access):
    return connect(origin.replace("http://", "ws://") + f"/{realm}/__acceptance/ws-auth",
                   additional_headers={"Cookie": f"neton_session={access}"},
                   open_timeout=5, close_timeout=2)


def expect_denied(realm, access):
    try:
        with socket(realm, access):
            raise AssertionError("wrong realm or revoked credential upgraded")
    except InvalidStatus as rejected:
        assert rejected.response.status_code == 401


def echo(ws, bundle):
    ws.send("echo")
    assert ws.recv(timeout=5) == f"{bundle['userId']}:echo"


def expect_policy_close(ws):
    try:
        ws.recv(timeout=8)
        raise AssertionError("the revoked connection delivered a message")
    except ConnectionClosed as closed:
        assert closed.rcvd is not None and closed.rcvd.code == 1008, closed.rcvd


def shorten_access(access):
    # Run the real handshake/refresh with a service-signed, short-lived view of the same
    # access credential, without changing production TTL settings or waiting two hours.
    header, payload, _ = access.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    claims["exp"] = int(time.time()) + 6
    b64 = lambda value: base64.urlsafe_b64encode(value).rstrip(b"=").decode()
    signing_input = f"{header}.{b64(json.dumps(claims, separators=(',', ':')).encode())}"
    secret = os.environ["NETON_SECURITY__JWT__SECRETKEY"].encode()
    return f"{signing_input}.{b64(hmac.digest(secret, signing_input.encode(), 'sha256'))}"


def session_record(access):
    payload = access.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert claims["login_exp"] >= claims["exp"]
    key = f"neton:auth:session:revoked:{claims['realm']}:{claims['ssn']}"
    return subprocess.check_output(["redis-cli", "-p", redis_port, "--raw", "GET", key], text=True).strip()


def scenario(realm, auth, selected, sibling, other_realm, other):
    expect_denied(realm, other["accessToken"])
    with ExitStack() as stack:
        one = stack.enter_context(socket(realm, selected["accessToken"]))
        two = stack.enter_context(socket(realm, sibling["accessToken"]))
        unrelated = stack.enter_context(socket(other_realm, other["accessToken"]))
        short = stack.enter_context(socket(realm, shorten_access(sibling["accessToken"])))
        assert "Set-Cookie" not in short.response.headers
        for ws, user in ((one, selected), (two, sibling), (unrelated, other), (short, sibling)):
            echo(ws, user)
        ping = short.ping(b"ping")
        assert ping.wait(2)
        args = {"refreshToken": sibling["refreshToken"]}
        if auth == account:
            args["deviceId"] = device
        successor = request(auth + "/refresh-token", body=args)
        fresh = stack.enter_context(socket(realm, successor["accessToken"]))
        echo(fresh, sibling)
        expect_policy_close(short)
        # Refresh and heartbeats must not extend the old socket's fixed JWT deadline.
        echo(two, sibling)

        def capture_success(token):
            request(f"/{realm}/__acceptance/ws-auth/arm/check", token=token)
            pending = stack.enter_context(socket(realm, token))
            request("/__acceptance/ws-auth/await")
            pending.send("must not deliver")
            return pending

        if os.environ.get("NETON_WS_AUTH_PROBE") != "check":
            reverse = os.environ.get("NETON_WS_AUTH_PROBE") == "touch-reversed"
            touch_race(realm, auth, selected, one, before=(realm == "admin") != reverse, all_sessions=False)
            echo(two, sibling)
            echo(unrelated, other)
            touch_race(realm, auth, successor | {"userId": sibling["userId"]}, fresh, before=(realm == "app") != reverse, all_sessions=True)
            expect_policy_close(two)
            echo(unrelated, other)
            return

        late_single = capture_success(selected["accessToken"])
        request(auth + "/logout", token=selected["accessToken"])
        request("/__acceptance/ws-auth/release")
        expect_policy_close(one)
        expect_policy_close(late_single)
        expect_denied(realm, selected["accessToken"])
        echo(two, sibling)
        echo(unrelated, other)
        late_all = capture_success(successor["accessToken"])
        request(auth + "/logout-all", token=successor["accessToken"])
        request("/__acceptance/ws-auth/release")
        expect_policy_close(two)
        expect_policy_close(fresh)
        expect_policy_close(late_all)
        echo(unrelated, other)


def touch_race(realm, auth, bundle, ws, *, before, all_sessions):
    token = bundle["accessToken"]
    phase = "before-touch" if before else "after-touch"
    baseline = session_record(token)
    assert baseline.startswith("idle:")
    echo(ws, bundle)
    assert ws.ping(b"heartbeat").wait(2)
    ws.send("activity:not-a-number")
    assert ws.recv(timeout=5) == "invalid"
    ws.send(f"activity:{int(bundle['userId']) + 1}")
    assert ws.recv(timeout=5) == "forbidden"
    assert session_record(token) == baseline, "non-business traffic moved the idle deadline"

    request(f"/{realm}/__acceptance/ws-auth/arm/{phase}", token=token)
    ws.send(f"activity:{bundle['userId']}")
    assert ws.recv(timeout=5) == "accepted"
    request("/__acceptance/ws-auth/await")
    committed = session_record(token)
    if before:
        assert committed == baseline
    else:
        assert int(committed.removeprefix("idle:")) > int(baseline.removeprefix("idle:"))
    request(auth + ("/logout-all" if all_sessions else "/logout"), token=token)
    request("/__acceptance/ws-auth/release")
    expect_policy_close(ws)
    expect_denied(realm, token)
    assert session_record(token) == (committed if all_sessions else "1")


scenario("admin", admin, admin_one["data"], admin_two["data"], "app", account_two["data"])
replacement_admin = request(admin + "/login", body={"username": "admin", "password": "admin123"})
scenario("app", account, account_one["data"], account_two["data"], "admin", replacement_admin)
print("WS_AUTH_HTTP_INTEGRATION_OK")
