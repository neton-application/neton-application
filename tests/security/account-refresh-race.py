"""Called by realm-session-e2e.sh against its disposable database and HTTP server."""
import concurrent.futures
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def main():
    base, db, log, device = sys.argv[1:]
    login = json.load(sys.stdin)["data"]

    def request(path, *, token=None, body=None):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request(base + path, headers=headers,
                                     data=None if body is None else json.dumps(body).encode())
        try:
            response = urllib.request.urlopen(req, timeout=18)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, response.headers, json.load(response)

    def refresh(token):
        return request("/app/auth/refresh-token", body={"refreshToken": token, "deviceId": device})

    def issued():
        return Path(log).read_bytes().count(b"auth.account.issued")

    before = issued()
    check(before > 0, "missing built-in account signer evidence")
    psql = ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-d", db]
    # Hold both HTTP requests at the account lookup preceding the Redis claim.
    # Observe the two waiting readers; launching two clients alone proves no overlap.
    with subprocess.Popen(psql, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as lock:
        lock.stdin.write("BEGIN; SET LOCAL idle_in_transaction_session_timeout='15s'; "
                         "LOCK TABLE account_users IN ACCESS EXCLUSIVE MODE; SELECT 'ready';\n")
        lock.stdin.flush()
        check(lock.stdout.readline().strip() == "ready", "failed to acquire test barrier")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(refresh, login["refreshToken"]) for _ in range(2)]
            try:
                deadline = time.monotonic() + 10
                while True:
                    count = subprocess.check_output(psql + ["-c",
                        "SELECT count(DISTINCT pid) FROM pg_locks WHERE relation='account_users'::regclass "
                        "AND database=(SELECT oid FROM pg_database WHERE datname=current_database()) "
                        "AND mode='AccessShareLock' AND NOT granted"], text=True)
                    if int(count) == 2:
                        break
                    check(time.monotonic() < deadline, "two live account requests did not reach barrier")
            finally:
                lock.communicate("COMMIT;\n", timeout=5)
            replies = sorted((call.result() for call in calls), key=lambda r: r[0])

    winner, loser = replies
    check([winner[0], loser[0]] == [200, 409], "expected one success and one HTTP conflict")
    check(loser[2]["code"] == 10205 and not loser[2].get("data"), "loser did not fail without credentials")
    check(not loser[1].get_all("Set-Cookie"), "loser attempted to set or clear Cookie")
    check(issued() - before == 1, "two requests did not produce exactly one signed bundle")
    bundle = winner[2]["data"]
    def verify_identity(access):
        status, _, profile = request("/app/member/user/get", token=access)
        check(status == 200 and str(profile["data"]["id"]) == str(login["userId"]), "wrong winner identity")
    verify_identity(bundle["accessToken"])
    status, _, renewed = refresh(bundle["refreshToken"])
    next_refresh = (renewed.get("data") or {}).get("refreshToken")
    check(status == 200 and next_refresh and next_refresh != bundle["refreshToken"], "successor did not rotate")
    verify_identity(renewed["data"]["accessToken"])
    check(issued() - before == 2, "follow-up exchange must issue one additional bundle")
    # The caller captures this via stdout; the logout test must use a still-current token.
    print(next_refresh)


if __name__ == "__main__":
    main()
