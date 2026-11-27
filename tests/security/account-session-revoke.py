"""Real HTTP session management; PostgreSQL only controls recorder write timing."""
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
from pathlib import Path

base, db, redis_port, log_file = sys.argv[1:]
psql = ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-d", db]
profile = "/app/member/user/get"
sessions = "/app/account/sessions"
late_ip = "192.0.2.99"


def check(ok, message):
    if not ok:
        raise AssertionError(message)


def http(path, access=None, body=None, expected=200, headers=None):
    headers = {"Content-Type": "application/json", **(headers or {})}
    if access:
        headers["Authorization"] = "Bearer " + access
    req = urllib.request.Request(base + path, headers=headers,
                                 data=None if body is None else json.dumps(body).encode())
    try:
        response = urllib.request.urlopen(req, timeout=10)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        check(response.status == expected, f"{path}: expected {expected}, got {response.status}")
        payload = json.load(response)
        if expected == 200:
            check(payload["code"] == 0, f"{path}: application error")
            return payload["data"]
        check(not payload.get("data") and not response.headers.get_all("Set-Cookie"),
              f"{path}: rejected response delivered data or changed Cookie")
        return payload["code"]


def login(mobile, ip, device=None):
    device = device or str(uuid.uuid4())
    headers = {"X-Forwarded-For": ip}
    http("/app/auth/send-sms-code", body={"mobile": mobile, "scene": 1}, headers=headers)
    code = subprocess.check_output(["redis-cli", "-p", redis_port, "--raw", "GET",
                                    f"neton:vc:account:login:sms:{mobile}"], text=True).strip()
    bundle = http("/app/auth/sms-login", body={"mobile": mobile, "smsCode": code,
                  "device": {"deviceId": device, "platform": "ios"}}, headers=headers)
    return bundle, device


def page(bundle):
    return http(sessions + "/page?pageSize=100", bundle["accessToken"])["list"]


def current(bundle):
    ids = {r["sessionId"] for r in page(bundle) if r["current"] and not r["revoked"]}
    check(len(ids) == 1, "expected exactly one current session")
    return ids.pop()


def refresh(bundle, device, expected=200, headers=None):
    return http("/app/auth/refresh-token", body={"refreshToken": bundle["refreshToken"],
                "deviceId": device}, expected=expected, headers=headers)


def wait_for(predicate, message):
    deadline = time.monotonic() + 8
    while not predicate():
        check(time.monotonic() < deadline, message)
        time.sleep(0.04)


def run():
    a, da = login("+8613900099111", "192.0.2.1")
    b, db_device = login("+8613900099111", "192.0.2.2")
    c, dc = login("+8613900099112", "192.0.2.3")
    sa, sb, sc = map(current, (a, b, c))
    check(a["userId"] == b["userId"] != c["userId"] and len({sa, sb, sc}) == 3,
          "invalid two-device / foreign-account fixture")
    check(http(profile, a["accessToken"])["id"] == a["userId"], "A not active before revocation")
    check(http(sessions + "/revoke", b["accessToken"], {"sessionId": sc})["revoked"] == 0,
          "foreign session accepted")

    # The isolated database and trigger disappear with the shell fixture. Only the
    # tagged worker INSERT waits; the revocation UPDATE can commit independently.
    subprocess.run(psql + ["-c", """
        CREATE FUNCTION delay_tagged_access() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN PERFORM pg_advisory_xact_lock(43621); RETURN NEW; END $$;
        CREATE TRIGGER delay_access BEFORE INSERT ON account_access_sessions FOR EACH ROW
        WHEN (NEW.kind = 'access' AND NEW.user_agent = 'late-session-fixture')
        EXECUTE FUNCTION delay_tagged_access();
    """], check=True)
    with subprocess.Popen(psql, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as barrier:
        barrier.stdin.write("BEGIN; SET LOCAL idle_in_transaction_session_timeout='30s'; "
                            "SELECT pg_advisory_xact_lock(43621); SELECT 'ready';\n")
        barrier.stdin.flush()
        try:
            check(barrier.stdout.readline() == "\n" and barrier.stdout.readline().strip() == "ready",
                  "failed to acquire recorder barrier")
            http(profile, a["accessToken"], headers={"X-Forwarded-For": late_ip,
                                                     "User-Agent": "late-session-fixture"})
            wait_for(lambda: subprocess.check_output(psql + ["-c",
                "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND objid=43621 "
                "AND database=(SELECT oid FROM pg_database WHERE datname=current_database()) "
                "AND NOT granted"], text=True).strip() == "1", "recorder never reached barrier")
            check(http(sessions + "/revoke", b["accessToken"], {"sessionId": sa})["revoked"] == 1,
                  "own session not revoked")
        finally:
            barrier.communicate("COMMIT;\n", timeout=5)

    http(profile, a["accessToken"], expected=401)
    check(refresh(a, da, expected=401) == 10010, "expected revoked refresh, not a generic failure")
    for bundle, device, sid in [(b, db_device, sb), (c, dc, sc)]:
        check(http(profile, bundle["accessToken"])["id"] == bundle["userId"], "survivor lost access")
        renewed = refresh(bundle, device)
        check(current(renewed) == sid and http(profile, renewed["accessToken"])["id"] == bundle["userId"],
              "survivor did not retain session and identity after refresh")
    def late_visible():
        rows = page(b)
        check(not any(r["sessionId"] == sc for r in rows), "foreign session visible")
        late = [r for r in rows if r["sessionId"] == sa and r["ip"] == late_ip and r["kind"] == "access"]
        if not late:
            return False
        check(all(r["revoked"] and not r["current"] for r in rows if r["sessionId"] == sa),
              "late observation displayed as active")
        return True
    wait_for(late_visible, "late recorder observation missing from HTTP page")


def batch_revoke():
    owner = "+8613900099121"
    a, da = login(owner, "192.0.2.11")
    b, db_device = login(owner, "192.0.2.12")
    keeper, dk = login(owner, "192.0.2.13")
    foreign, df = login("+8613900099122", "192.0.2.14")
    sa, sb, sk, sf = map(current, (a, b, keeper, foreign))
    check(a["userId"] == b["userId"] == keeper["userId"] != foreign["userId"]
          and len({sa, sb, sk, sf}) == 4, "invalid mixed-owner batch fixture")

    body = {"sessionIds": [sa, sf, sb, sa, sf]}

    def submit(expected):
        result = http(sessions + "/revoke-batch", keeper["accessToken"], body)
        check(result["revoked"] == expected, "batch did not count newly revoked sessions")

    def denied():
        for bundle, device in [(a, da), (b, db_device)]:
            http(profile, bundle["accessToken"], expected=401)
            check(refresh(bundle, device, expected=401) == 10010, "selected refresh not revoked")

    submit(2)
    denied()
    # A new login on the very same device is NOT a target of the original batch.
    fresh, dn = login(owner, "192.0.2.11", da)
    sn = current(fresh)
    check(fresh["userId"] == keeper["userId"] and sn not in {sa, sb, sk, sf},
          "relogin did not create a distinct session")
    submit(0)
    denied()
    for bundle, device, sid in [(keeper, dk, sk), (fresh, dn, sn), (foreign, df, sf)]:
        check(http(profile, bundle["accessToken"])["id"] == bundle["userId"],
              "batch or retry revoked a non-target access token")
        renewed = refresh(bundle, device)
        check(current(renewed) == sid and http(profile, renewed["accessToken"])["id"] == bundle["userId"],
              "non-target could not renew with the same identity and session")


@contextmanager
def database_barrier(statement):
    with subprocess.Popen(psql, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as lock:
        lock.stdin.write(f"BEGIN; SET LOCAL idle_in_transaction_session_timeout='30s'; "
                         f"{statement}; SELECT pg_backend_pid();\n")
        lock.stdin.flush()
        pid = int(lock.stdout.readline())
        try:
            yield pid
        finally:
            lock.communicate("COMMIT;\n", timeout=5)


@contextmanager
def hold_reads(table):
    with database_barrier(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE") as pid:
        def wait_for_reader(count=1, ownership_only=False):
            ownership = "AND a.query ILIKE '%SELECT DISTINCT session_id FROM account_access_sessions%'" if ownership_only else ""
            query = f"""SELECT count(DISTINCT l.pid) >= {count} FROM pg_locks l
                        JOIN pg_stat_activity a ON a.pid=l.pid WHERE NOT granted
                        AND relation='{table}'::regclass AND mode='AccessShareLock'
                        AND {pid}=ANY(pg_blocking_pids(l.pid)) {ownership}"""
            wait_for(lambda: subprocess.check_output(psql + ["-c", query], text=True).strip() == "t",
                     f"no HTTP reader blocked on {table}")
        yield wait_for_reader


def overlapping_single_revokes():
    mobile = "+8613900099161"
    target, target_device = login(mobile, "192.0.2.61")
    keeper, keeper_device = login(mobile, "192.0.2.62")
    target_sid, keeper_sid = map(current, (target, keeper))
    check(target_sid != keeper_sid and target["userId"] == keeper["userId"], "invalid two-login fixture")

    with ThreadPoolExecutor(max_workers=2) as pool:
        with hold_reads("account_access_sessions") as wait:
            jobs = [pool.submit(http, sessions + "/revoke", keeper["accessToken"], {"sessionId": target_sid})
                    for _ in range(2)]
            wait(count=2, ownership_only=True)
        counts = sorted(job.result()["revoked"] for job in jobs)
    check(counts == [0, 1], f"expected exactly one new revocation, got {counts}")
    http(profile, target["accessToken"], expected=401)
    check(refresh(target, target_device, expected=401) == 10010, "target refresh was not revoked")
    renewed = refresh(keeper, keeper_device)
    check(current(renewed) == keeper_sid and http(profile, renewed["accessToken"])["id"] == keeper["userId"],
          "unselected session could not renew with the same identity")


def overlapping_batches():
    devices = [login("+8613900099141", f"192.0.2.{i}") for i in range(41, 45)]
    bundles = [bundle for bundle, _ in devices]
    left, shared, right, survivor = [current(bundle) for bundle in bundles]
    check(len({left, shared, right, survivor}) == 4 and len({b["userId"] for b in bundles}) == 1,
          "invalid overlapping batch fixture")
    with ThreadPoolExecutor(max_workers=2) as pool:
        with hold_reads("account_access_sessions") as wait:
            jobs = [pool.submit(http, sessions + "/revoke-batch", bundles[-1]["accessToken"],
                                {"sessionIds": ids}) for ids in ([left, shared], [shared, right])]
            wait(count=2, ownership_only=True)
        counts = sorted(job.result()["revoked"] for job in jobs)
    check(counts == [1, 2], f"expected one winner for the shared session; got {counts}")
    for bundle, device in devices[:-1]:
        http(profile, bundle["accessToken"], expected=401)
        check(refresh(bundle, device, expected=401) == 10010, "selected refresh not revoked")
    renewed = refresh(*devices[-1])
    check(current(renewed) == survivor and http(profile, renewed["accessToken"])["id"] == bundles[-1]["userId"],
          "unselected session failed to renew")


def single_batch_overlap(single_first):
    mobile = "+8613900099151" if single_first else "+8613900099152"
    devices = [login(mobile, f"192.0.2.{i}") for i in range(51, 54)]
    shared, extra, keeper = [bundle for bundle, _ in devices]
    sid, extra_sid, keeper_sid = map(current, (shared, extra, keeper))
    check(len({sid, extra_sid, keeper_sid}) == 3 and shared["userId"] == extra["userId"] == keeper["userId"],
          "invalid single/batch fixture")
    single = (sessions + "/revoke", keeper["accessToken"], {"sessionId": sid})
    batch = (sessions + "/revoke-batch", keeper["accessToken"], {"sessionIds": [sid, extra_sid]})
    first, second = (single, batch) if single_first else (batch, single)
    with ThreadPoolExecutor(max_workers=2) as pool:
        # The first request has passed auth. Only the second needs account_users
        # while the first finishes its ownership query and revocation.
        with ExitStack() as ownership:
            wait = ownership.enter_context(hold_reads("account_access_sessions"))
            winner = pool.submit(http, *first)
            wait(ownership_only=True)
            with hold_reads("account_users") as wait_auth:
                follower = pool.submit(http, *second)
                wait_auth()
                ownership.close()
                first_count = winner.result()["revoked"]
            second_count = follower.result()["revoked"]
    counts = (first_count, second_count)
    check(counts == ((1, 1) if single_first else (2, 0)), f"{first[0]} first: unexpected counts {counts}")
    for bundle, device in devices[:2]:
        http(profile, bundle["accessToken"], expected=401)
        check(refresh(bundle, device, expected=401) == 10010, "selected refresh not revoked")
    renewed = refresh(*devices[2])
    check(current(renewed) == keeper_sid and http(profile, renewed["accessToken"])["id"] == keeper["userId"],
          "unselected session could not renew with the same identity")


def revoke_refresh_race(*, batch, revoke_first):
    case = (31 if batch else 71) + (0 if revoke_first else 1)
    mobile, ip = f"+86139000991{case}", f"192.0.2.{case}"
    origin = {"X-Forwarded-For": ip}
    target, device = login(mobile, ip)
    extra_targets = [login(mobile, ip)] if batch else []
    keeper, other_device = login(mobile, ip)
    selected = [target] + [bundle for bundle, _ in extra_targets]
    ids = [current(bundle) for bundle in selected]
    other_sid = current(keeper)
    check(len(set(ids)) == len(ids) and other_sid not in ids and
          all(bundle["userId"] == keeper["userId"] for bundle in selected),
          "invalid race sessions")
    path, body = ("/revoke-batch", {"sessionIds": ids}) if batch else ("/revoke", {"sessionId": ids[0]})
    def issue_count():
        return Path(log_file).read_bytes().count(b"auth.account.issued")

    before = issue_count()
    check(before > 0, "missing account signing evidence")
    with ThreadPoolExecutor(max_workers=2) as pool:
        def start_revoke(wait):
            job = pool.submit(http, sessions + path, keeper["accessToken"], body)
            wait(ownership_only=True)
            return job

        if revoke_first:
            # Let revoke finish authentication before locking account_users (auth
            # reads that table too). Keep refresh blocked until revoke returns.
            with ExitStack() as ownership:
                revoke = start_revoke(ownership.enter_context(hold_reads("account_access_sessions")))
                with hold_reads("account_users") as wait:
                    pending = pool.submit(refresh, target, device, 401, origin)
                    wait()
                    ownership.close()
                    check(revoke.result()["revoked"] == len(ids), f"{path}: wrong revocation count")
                check(pending.result() == 10010, "in-flight refresh did not report revocation")
            check(issue_count() == before, "revocation-first race signed credentials")
        else:
            with hold_reads("account_access_sessions") as wait:
                revoke = start_revoke(wait)
                successor = refresh(target, device, headers=origin)
                check(successor["refreshToken"] != target["refreshToken"], "refresh did not rotate")
                check(http(profile, successor["accessToken"])["id"] == target["userId"],
                      "successor was not usable before revocation")
            check(revoke.result()["revoked"] == len(ids), f"{path}: wrong revocation count")
            http(profile, successor["accessToken"], expected=401)
            check(refresh(successor, device, 401, origin) == 10010, "successor escaped revocation")
            check(issue_count() == before + 1, "refresh-first race did not issue exactly one bundle")

    http(profile, target["accessToken"], expected=401)
    for second, second_device in extra_targets:
        http(profile, second["accessToken"], expected=401)
        check(refresh(second, second_device, 401, origin) == 10010, "second selected session survived")
    renewed = refresh(keeper, other_device, headers=origin)
    check(current(renewed) == other_sid and http(profile, renewed["accessToken"])["id"] == keeper["userId"],
          f"{path}: affected renewal of an unselected session")


def logout_all_refresh_race(logout_first):
    case = 81 if logout_first else 82
    ip = f"192.0.2.{case}"
    origin = {"X-Forwarded-For": ip}
    mobile = f"+86139000991{case}"
    target, device = login(mobile, ip)
    other, other_device = login(mobile, ip)
    foreign, foreign_device = login(f"+86139000992{case}", ip)
    foreign_sid = current(foreign)
    check(target["userId"] == other["userId"] != foreign["userId"] and current(target) != current(other),
          "invalid logout-all fixture")
    def issued():
        return Path(log_file).read_bytes().count(b"auth.account.issued")

    def waiter(blocker, pattern):
        query = f"""SELECT pid FROM pg_stat_activity WHERE datname=current_database()
                    AND query ILIKE '{pattern}' AND {blocker}=ANY(pg_blocking_pids(pid))"""
        def get():
            return subprocess.check_output(psql + ["-c", query], text=True).strip()
        wait_for(get, f"did not observe blocked {pattern}")
        return int(get())

    before = issued()
    check(before > 0, "missing signing log")
    with ThreadPoolExecutor(max_workers=2) as pool:
        # A row lock queues the version bump before the signing fence. A SHARE
        # table lock instead blocks only the bump, letting refresh finish first.
        lock = (f"DO $$ BEGIN PERFORM id FROM account_users WHERE id={int(target['userId'])} FOR UPDATE; END $$"
                if logout_first else "LOCK TABLE account_users IN SHARE MODE")
        with database_barrier(lock) as holder:
            logout = pool.submit(http, "/app/auth/logout-all", other["accessToken"], {})
            updater = waiter(holder, '%UPDATE%account_users%session_version%')
            pending = pool.submit(refresh, target, device, 401 if logout_first else 200, origin)
            if logout_first:
                waiter(updater, '%account_users%FOR SHARE%')
            else:
                successor = pending.result()
                check(successor["refreshToken"] != target["refreshToken"] and
                      http(profile, successor["accessToken"])["id"] == target["userId"],
                      "refresh winner not usable before logout")
        logout.result()
        if logout_first:
            check(pending.result() == 10009, "stale refresh did not reject the account version")
        else:
            http(profile, successor["accessToken"], expected=401)
            check(refresh(successor, device, 401, origin) == 10009, "successor survived logout-all")
    for bundle, dev in ((target, device), (other, other_device)):
        http(profile, bundle["accessToken"], expected=401)
        check(refresh(bundle, dev, 401, origin) == 10009, "original session survived logout-all")
    check(issued() == before + (0 if logout_first else 1), "unexpected issuance during logout-all")
    renewed = refresh(foreign, foreign_device, headers=origin)
    check(current(renewed) == foreign_sid and http(profile, renewed["accessToken"])["id"] == foreign["userId"],
          "logout-all affected another account")


if __name__ == "__main__":
    run()
    batch_revoke()
    overlapping_single_revokes()
    overlapping_batches()
    single_batch_overlap(single_first=True)
    single_batch_overlap(single_first=False)
    for batch in (False, True):
        revoke_refresh_race(batch=batch, revoke_first=True)
        revoke_refresh_race(batch=batch, revoke_first=False)
    logout_all_refresh_race(logout_first=True)
    logout_all_refresh_race(logout_first=False)
