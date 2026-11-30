#!/usr/bin/env bash
# 身份域隔离与会话吊销的负向 E2E（spec application/identity-realm §7、评审 R01–R05/R09）。
#
# 真实二进制 + 真实 PostgreSQL + 隔离的 Redis。管理员与终端用户刻意用同一个 id（1），
# 复现评审里取得 *:*:* 的条件，然后逐项断言「不该通过的都不通过」。
#
# 用法：tests/security/realm-session-e2e.sh
#   APP_BIN   应用二进制，默认 application/build/bin/macosArm64/debugExecutable/application.kexe
#   PGHOST/PGPORT/PGUSER/PGPASSWORD  PostgreSQL 连接（默认本机）
#   NETON_WS_AUTH_ACCEPTANCE=1  单独运行 WebSocket 验收，APP_BIN 须指向 websocketAuthAcceptance.kexe
#   WS_AUTH_PYTHON  带有 websockets Python 包的解释器（默认 python3）
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
APP_BIN="${APP_BIN:-$ROOT/application/build/bin/macosArm64/debugExecutable/application.kexe}"
PYTHON="${NETON_E2E_PYTHON:-python3}"
PGUSER="${PGUSER:-$(whoami)}"; PGHOST="${PGHOST:-localhost}"; PGPORT="${PGPORT:-5432}"
export PGUSER PGHOST PGPORT
DB="realm_e2e_$$"
PORT="${E2E_PORT:-18090}"
REDIS_PORT="${E2E_REDIS_PORT:-6398}"
U="http://127.0.0.1:$PORT"
CT="Content-Type: application/json"
WORK="$(mktemp -d)"
PASS=0; FAIL=0; APP_PID=""; REDIS_PID=""; DB_OWNED=0

cleanup() {
  [ -n "$APP_PID" ] && kill "$APP_PID" 2>/dev/null && wait "$APP_PID" 2>/dev/null
  [ -n "$REDIS_PID" ] && kill "$REDIS_PID" 2>/dev/null && wait "$REDIS_PID" 2>/dev/null
  if [ "$DB_OWNED" = 1 ]; then dropdb --if-exists --force "$DB" 2>/dev/null; fi
  rm -rf "$WORK"
}
trap cleanup EXIT INT TERM
pass() { echo "  ✅ $1"; PASS=$((PASS+1)); }
fail() { echo "  ❌ $1"; FAIL=$((FAIL+1)); }
expect() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (got $2, want $3)"; fi; }
q() { psql -d "$DB" -tAc "$1"; }
redis_get() {
  if [ -n "${NETON_E2E_REDIS_NATIVE_PID:-}" ]; then
    "$PYTHON" "$HERE/redis_fixture.py" get "$REDIS_PORT" "$1"
  else
    redis-cli -p "$REDIS_PORT" GET "$1"
  fi
}
rc() { redis-cli -p "$REDIS_PORT" "$@"; }
json() { "$PYTHON" -c "import sys,json;d=json.load(sys.stdin);print(eval('d'+sys.argv[1]))" "$1" 2>/dev/null; }
# status <method> <path> [token] [body] → HTTP 状态码
status() {
  curl -s -o /dev/null -w "%{http_code}" -X "$1" "$U$2" -H "$CT" ${3:+-H "Authorization: Bearer $3"} ${4:+-d "$4"}
}
# envelope <method> <path> [token] [body] → 响应体
envelope() {
  curl -s -X "$1" "$U$2" -H "$CT" ${3:+-H "Authorization: Bearer $3"} ${4:+-d "$4"}
}

export NETON_SECURITY__JWT__SECRETKEY="realm-e2e-only-jwt-secret-0123456789abcdef"
# 验证码模拟通道只允许在显式声明的开发/测试环境里开启（SecuritySettings.requireSimulationAllowed）。
export NETON_ENV=test
export NETON_SECURITY__VERIFICATION__SIMULATE=true
export NETON_SECURITY__VERIFICATION__RESEND_COOLDOWN_SECONDS=0
export NETON_REDIS__PORT="$REDIS_PORT"
if [ "${NETON_WS_AUTH_ACCEPTANCE:-0}" = 1 ]; then
  export NETON_SECURITY__SESSION__IDLE_SECONDS=45
fi

# ── 环境 ──
echo '[fixture] Starting Redis'
redis_owned() {
  local actual
  actual=$(rc --raw INFO server 2>/dev/null | tr -d '\r' | sed -n 's/^process_id://p')
  [ "$actual" = "$1" ]
}
if [ -z "${NETON_E2E_REDIS_NATIVE_PID:-}" ]; then
  redis-server --bind 127.0.0.1 --port "$REDIS_PORT" --save "" --appendonly no >"$WORK/redis.log" 2>&1 & REDIS_PID=$!
  for _ in $(seq 1 30); do redis_owned "$REDIS_PID" && break; kill -0 "$REDIS_PID" 2>/dev/null || break; sleep 0.2; done
  kill -0 "$REDIS_PID" 2>/dev/null && redis_owned "$REDIS_PID" || {
    echo "Redis fixture did not acquire its port"
    exit 1
  }
fi
echo '[fixture] Creating PostgreSQL database'
createdb "$DB" || { echo "createdb failed"; exit 1; }
DB_OWNED=1
cp -R "$ROOT/application/config" "$WORK/config"
# Only the disposable fixture trusts the loopback proxy used by the recorder test.
printf '\n[ratelimit]\ntrusted_proxies = "127.0.0.1,::1"\n' >>"$WORK/config/routing.conf"
sed -i.bak "s#postgresql://[^\"]*#postgresql://$PGUSER:${PGPASSWORD:-}@$PGHOST:$PGPORT/$DB#" "$WORK/config/database.conf" "$WORK/config/application.conf"
sed -i.bak "s/^port = .*/port = $PORT/" "$WORK/config/application.conf"
rm -f "$WORK/config/"*.bak

echo '[fixture] Migrating application database'
( cd "$WORK" && "$APP_BIN" migrate up >"$WORK/migrate.log" 2>&1 ) || { echo "migrate failed"; tail -5 "$WORK/migrate.log"; exit 1; }
echo "[0] 占位密钥必须拒绝启动"
( cd "$WORK" && NETON_SECURITY__JWT__SECRETKEY="REPLACE_ME_SET_NETON_SECURITY__JWT__SECRETKEY" exec "$APP_BIN" >"$WORK/placeholder.log" 2>&1 ) & ph=$!
for _ in $(seq 1 40); do kill -0 "$ph" 2>/dev/null || break; sleep 0.5; done
if kill -0 "$ph" 2>/dev/null; then
  kill "$ph"; wait "$ph" 2>/dev/null; fail "占位密钥：进程仍在运行"
else
  grep -q "JWT secret is still the placeholder" "$WORK/placeholder.log" && pass "占位密钥启动失败并给出原因" || fail "占位密钥：退出但原因不对 $(tail -2 "$WORK/placeholder.log")"
fi

( cd "$WORK" && exec "$APP_BIN" >"$WORK/app.log" 2>&1 ) & APP_PID=$!
ready=0
for _ in $(seq 1 60); do
  if [ "$(curl --connect-timeout 1 --max-time 2 -s -o /dev/null -w '%{http_code}' "$U/admin/system/site/public")" = 200 ]; then
    ready=1
    break
  fi
  kill -0 "$APP_PID" 2>/dev/null || break
  sleep 0.5
done
if [ "$ready" != 1 ]; then
  echo "Application startup did not reach the HTTP readiness endpoint"
  # This isolated test has not sent any login or credential-bearing requests yet.
  grep -m 1 -A 15 -E '^(Uncaught Kotlin exception:|Exception in thread)' "$WORK/app.log" ||
    tail -30 "$WORK/app.log"
  exit 1
fi
echo '[fixture] Application HTTP endpoint ready'

# ── 登录：管理员 id=1；账号注册后把 id 改成 1，再重新登录 ──
admin_login() {
  envelope POST /admin/system/auth/login "" "{\"username\":\"$1\",\"password\":\"$2\"}"
}
# The account module only accepts a client-generated lowercase UUID v4 device id; one per "install".
ACCOUNT_DEVICE=$("$PYTHON" -c 'import uuid; print(uuid.uuid4())')
DEVICE_JSON="{\"deviceId\":\"$ACCOUNT_DEVICE\",\"platform\":\"ios\"}"
account_login() {
  local mobile=$1
  envelope POST /app/auth/send-sms-code "" "{\"mobile\":\"$mobile\",\"scene\":1}" >/dev/null
  local code; code=$(redis_get "neton:vc:account:login:sms:$mobile")
  envelope POST /app/auth/sms-login "" "{\"mobile\":\"$mobile\",\"smsCode\":\"$code\",\"device\":$DEVICE_JSON}"
}
MOBILE="+8613900099001"
account_login "$MOBILE" >/dev/null
q "UPDATE account_users SET id = 1 WHERE mobile = '$MOBILE'" >/dev/null
UL=$(account_login "$MOBILE"); U_ACC=$(echo "$UL" | json "['data']['accessToken']"); U_REF=$(echo "$UL" | json "['data']['refreshToken']")
AL=$(admin_login admin admin123); A_ACC=$(echo "$AL" | json "['data']['accessToken']"); A_REF=$(echo "$AL" | json "['data']['refreshToken']")
[ -n "$U_ACC" ] || { echo "fixture member login failed"; exit 1; }
[ -n "$A_ACC" ] || { echo "fixture administrator login failed"; exit 1; }
if [ "${NETON_WS_AUTH_ACCEPTANCE:-0}" = 1 ]; then
  # Isolated mode uses its own disposable database and rate-limit budget.
  ws_admin_one=$(admin_login admin admin123)
  ws_admin_two=$(admin_login admin admin123)
  ws_account_one=$(account_login "$MOBILE")
  ws_account_two=$(account_login "$MOBILE")
  if printf '%s\n' "$ws_admin_one" "$ws_admin_two" "$ws_account_one" "$ws_account_two" |
      "${WS_AUTH_PYTHON:-$PYTHON}" "$HERE/websocket-session.py" "$U" "$ACCOUNT_DEVICE" "$REDIS_PORT"; then
    pass "WebSocket 真实升级、固定凭据期限、HTTP 刷新及注销"
    [ "$FAIL" = 0 ]
    exit $?
  else
    echo "WebSocket session fixture failed"
    exit 1
  fi
fi
expect "账号 id 与管理员 id 相同（复现条件）" "$(echo "$UL" | json "['data']['userId']")" "1"

m1=$(admin_login nobody_here wrongPassw0rd | json "['message']"); m2=$(admin_login admin wrongPassw0rd | json "['message']")
expect "管理员登录：不存在的用户与密码错误提示一致" "$m1" "$m2"

echo "[1] 身份域交叉矩阵"
expect "管理员 access → /admin 通过" "$(status GET /admin/system/user/profile/get "$A_ACC")" "200"
expect "账号 access → /app 通过" "$(status GET /app/member/user/get "$U_ACC")" "200"
expect "账号 access → /admin 拒绝" "$(status GET /admin/system/user/profile/get "$U_ACC")" "401"
expect "管理员 access → /app 拒绝" "$(status GET /app/member/user/get "$A_ACC")" "401"
expect "账号 refresh 当 access 用 → /app 拒绝" "$(status GET /app/member/user/get "$U_REF")" "401"
expect "管理员 refresh 当 access 用 → /admin 拒绝" "$(status GET /admin/system/user/profile/get "$A_REF")" "401"
r=$(envelope POST /admin/system/auth/refresh-token "" "{\"refreshToken\":\"$U_REF\"}")
expect "账号 refresh 换管理员令牌被拒" "$(echo "$r" | json "['data']['accessToken']")" ""
# well-formed device id, so only the realm differs
r=$(envelope POST /app/auth/refresh-token "" "{\"refreshToken\":\"$A_REF\",\"deviceId\":\"$ACCOUNT_DEVICE\"}")
expect "管理员 refresh 换账号令牌被拒" "$(echo "$r" | json "['data']['accessToken']")" ""

echo "[2] CSRF：凭 Cookie 的写请求必须带 X-Neton-Csrf"
c=$(curl -s -o /dev/null -w "%{http_code}" -X PUT "$U/admin/system/user/profile/update" -H "$CT" -H "Cookie: neton_session=$A_ACC" -d '{"nickname":"e2e"}')
expect "Cookie 写请求缺头 → 拒绝" "$c" "401"
c=$(curl -s -o /dev/null -w "%{http_code}" -X PUT "$U/admin/system/user/profile/update" -H "$CT" -H "Cookie: neton_session=$A_ACC" -H "X-Neton-Csrf: 1" -d '{"nickname":"e2e"}')
expect "Cookie 写请求带头 → 通过" "$c" "200"
c=$(curl -s -o /dev/null -w "%{http_code}" "$U/admin/system/user/profile/get" -H "Cookie: neton_session=$A_ACC")
expect "Cookie 读请求不需要头" "$c" "200"

echo "[3] 刷新令牌单次使用"
issued_before=$(grep -cF 'auth.admin.issued' "$WORK/logs/all.log") || { fail "缺少签发日志基线"; exit 1; }
refresh_probe() {
  curl -sS -D "$WORK/refresh-$1.headers" -o "$WORK/refresh-$1.json" -H "$CT" \
    -d "{\"refreshToken\":\"$A_REF\"}" "$U/admin/system/auth/refresh-token"
}
refresh_probe 1 & first_pid=$!
refresh_probe 2 & second_pid=$!
wait "$first_pid" && wait "$second_pid" || { fail "刷新传输失败"; exit 1; }
winner=1; loser=2
if [ "$(json "['code']" < "$WORK/refresh-1.json")" = "10205" ]; then winner=2; loser=1; fi
r1=$(cat "$WORK/refresh-$winner.json"); r2=$(cat "$WORK/refresh-$loser.json")
N_ACC=$(echo "$r1" | json "['data']['accessToken']")
[ -n "$N_ACC" ] && pass "首次刷新成功" || fail "未得到赢家凭据"
if grep -qi '^set-cookie:' "$WORK/refresh-$loser.headers"; then fail "失败响应修改 Cookie"; else pass "失败响应不修改 Cookie"; fi
expect "窗口内重复刷新返回冲突" "$(echo "$r2" | json "['code']")" "10205"
issued_after=$(grep -cF 'auth.admin.issued' "$WORK/logs/all.log")
expect "两请求只实际签发一套（同步日志）" "$((issued_after - issued_before))" "1"
expect "赢家 access 仍可访问受保护接口" "$(status GET /admin/system/user/profile/get "$N_ACC")" "200"
expect "赢家身份不变" "$(envelope GET /admin/system/user/profile/get "$N_ACC" | json "['data']['id']")" "$(echo "$AL" | json "['data']['userId']")"
q "SELECT 1" >/dev/null
JTI_KEY=$(rc --scan --pattern 'neton:auth:refresh:used:admin:*' | head -1)
NEXT_REF=$(echo "$r1" | json "['data']['refreshToken']")
rnext=$(envelope POST /admin/system/auth/refresh-token "" "{\"refreshToken\":\"$NEXT_REF\"}")
[ -n "$(echo "$rnext" | json "['data']['accessToken']")" ] && pass "赢家 refresh 仍可兑换" || fail "赢家无法续期"
rc set "$JTI_KEY" "$(( $(date +%s) - 120 ))" >/dev/null   # 把首次使用时间挪到窗口外，模拟被盗用后重放
r3=$(envelope POST /admin/system/auth/refresh-token "" "{\"refreshToken\":\"$A_REF\"}")
expect "窗口外重复使用 → 拒绝" "$(echo "$r3" | json "['data']['accessToken']")" ""
expect "重放后整个会话作废（刚换出的 access 也失效）" "$(status GET /admin/system/user/profile/get "$N_ACC")" "401"

if rotated_ref=$(printf '%s' "$UL" | python3 "$HERE/account-refresh-race.py" "$U" "$DB" "$WORK/logs/all.log" "$ACCOUNT_DEVICE"); then
  U_REF=$rotated_ref
  pass "账号并发只签一套；失败不改 Cookie；赢家身份与继任刷新有效"
else
  fail "账号并发刷新发布门槛"
fi
echo "[4] 退出只吊销当前会话"
if python3 "$HERE/account-session-revoke.py" "$U" "$DB" "$REDIS_PORT" "$WORK/logs/all.log"; then
  pass "会员精确注销、批次重试、并发批次去重、单次与批量注销两种顺序及刷新竞态"
else
  fail "会员单次/批量精确注销验收"
fi
S1=$(admin_login admin admin123 | json "['data']['accessToken']")
S2=$(admin_login admin admin123 | json "['data']['accessToken']")
expect "退出接口" "$(status POST /admin/system/auth/logout "$S1")" "200"
expect "退出后该会话 access 失效" "$(status GET /admin/system/user/profile/get "$S1")" "401"
expect "另一个会话不受影响" "$(status GET /admin/system/user/profile/get "$S2")" "200"
expect "账号退出" "$(status POST /app/auth/logout "$U_ACC")" "200"
expect "账号退出后 access 失效" "$(status GET /app/member/user/get "$U_ACC")" "401"
r=$(envelope POST /app/auth/refresh-token "" "{\"refreshToken\":\"$U_REF\",\"deviceId\":\"$ACCOUNT_DEVICE\"}")
expect "账号退出后 refresh 失效" "$(echo "$r" | json "['data']['accessToken']")" ""

echo "[5] 改密作废全部会话"
expect "管理员改密" "$(status PUT /admin/system/user/profile/update-password "$S2" '{"oldPassword":"admin123","newPassword":"admin12345"}')" "200"
expect "改密后旧会话失效" "$(status GET /admin/system/user/profile/get "$S2")" "401"
ADM=$(admin_login admin admin12345 | json "['data']['accessToken']")
[ -n "$ADM" ] && pass "新密码可登录" || fail "新密码登录失败"

echo "[6] 撤权即时生效（不等令牌过期）"
ROLE=$(envelope POST /admin/system/role/create "$ADM" '{"code":"e2e_viewer","name":"E2E Viewer"}' | json "['data']")
MENU=$(q "SELECT id FROM system_menus WHERE permission = 'system:user:query' ORDER BY id LIMIT 1")
envelope POST /admin/system/permission/assign-role-menu "$ADM" "{\"roleId\":$ROLE,\"menuIds\":[$MENU]}" >/dev/null
OPS=$(envelope POST /admin/system/user/create "$ADM" '{"username":"e2e_ops","password":"opsPassw0rd","nickname":"Ops"}' | json "['data']")
envelope POST /admin/system/permission/assign-user-role "$ADM" "{\"userId\":$OPS,\"roleIds\":[$ROLE]}" >/dev/null
OPS_ACC=$(admin_login e2e_ops opsPassw0rd | json "['data']['accessToken']")
expect "授权后可访问" "$(status GET '/admin/system/user/page?pageNo=1&pageSize=1' "$OPS_ACC")" "200"
OTHER=$(q "SELECT id FROM system_menus WHERE permission = 'system:role:query' ORDER BY id LIMIT 1")
envelope POST /admin/system/permission/assign-role-menu "$ADM" "{\"roleId\":$ROLE,\"menuIds\":[$OTHER]}" >/dev/null
expect "撤权后同一令牌立即 403" "$(status GET '/admin/system/user/page?pageNo=1&pageSize=1' "$OPS_ACC")" "403"
expect "新授予的权限同样立即生效" "$(status GET '/admin/system/role/page?pageNo=1&pageSize=1' "$OPS_ACC")" "200"

echo "[7] 按账号的登录失败冷却（管理员登录入口的 IP 限流此时已被前面的步骤用掉，改测账号入口）"
LOCK_MOBILE="+8613900099002"
m1=$(envelope POST /app/auth/login "" "{\"mobile\":\"$LOCK_MOBILE\",\"password\":\"wrongPassw0rd\",\"device\":$DEVICE_JSON}" | json "['message']")
m2=$(envelope POST /app/auth/login "" "{\"mobile\":\"$MOBILE\",\"password\":\"wrongPassw0rd\",\"device\":$DEVICE_JSON}" | json "['message']")
expect "账号登录：未注册号码与密码错误提示一致" "$m1" "$m2"
for i in 1 2 3 4; do envelope POST /app/auth/login "" "{\"mobile\":\"$LOCK_MOBILE\",\"password\":\"wrongPassw0rd\",\"device\":$DEVICE_JSON}" >/dev/null; done
r=$(envelope POST /app/auth/login "" "{\"mobile\":\"$LOCK_MOBILE\",\"password\":\"wrongPassw0rd\",\"device\":$DEVICE_JSON}")
echo "$r" | grep -q "LOGIN_LOCKED" && pass "连续失败 5 次后锁定" || fail "未锁定: $r"
RA=$(curl -s -D - -o /dev/null -X POST "$U/app/auth/login" -H "$CT" -d "{\"mobile\":\"$LOCK_MOBILE\",\"password\":\"wrongPassw0rd\",\"device\":$DEVICE_JSON}" | tr -d '\r' | awk -F': ' 'tolower($1)=="retry-after"{print $2}')
[ -n "$RA" ] && [ "$RA" -gt 0 ] && pass "冷却响应带 Retry-After（$RA 秒）" || fail "冷却响应缺 Retry-After"
LOCK_KEYS=$(rc --scan --pattern '*auth:fail:account:*' | tr '\n' ' ')
[ -n "$LOCK_KEYS" ] && ! echo "$LOCK_KEYS" | grep -q "13900099002" && pass "冷却键不含原始账号（摘要 + IP）" || fail "冷却键异常: $LOCK_KEYS"

echo "[8] 全端退出与登录审计"
D1=$(account_login "$MOBILE" | json "['data']['accessToken']")
D2=$(account_login "$MOBILE" | json "['data']['accessToken']")
expect "账号全端退出" "$(status POST /app/auth/logout-all "$D1")" "200"
expect "全端退出后其他设备的会话也失效" "$(status GET /app/member/user/get "$D2")" "401"
OK_LOGINS=$(q "SELECT count(*) FROM system_login_logs WHERE username = 'admin' AND login_result = 0")
BAD_LOGINS=$(q "SELECT count(*) FROM system_login_logs WHERE username = 'nobody_here' AND login_result = 1")
[ "${OK_LOGINS:-0}" -gt 0 ] && pass "登录成功写入审计（$OK_LOGINS 条）" || fail "没有成功登录审计"
[ "${BAD_LOGINS:-0}" -gt 0 ] && pass "登录失败写入审计（$BAD_LOGINS 条）" || fail "没有失败登录审计"
A1=$(admin_login admin admin12345 | json "['data']['accessToken']")
A2=$(admin_login admin admin12345 | json "['data']['accessToken']")
expect "管理员全端退出" "$(status POST /admin/system/auth/logout-all "$A1")" "200"
expect "全端退出后其他会话也失效" "$(status GET /admin/system/user/profile/get "$A2")" "401"

echo "[9] 请求体声明式校验必须执行（回归：多模块宿主里 account 的 DTO 注解曾被静默跳过）"
PW_MOBILE="+8613900099003"
PW_ACC=$(account_login "$PW_MOBILE" | json "['data']['accessToken']")
pw_hash() { q "SELECT coalesce(password, '<null>') FROM account_users WHERE mobile = '$PW_MOBILE'"; }
field_code() { python3 -c "import sys,json;d=json.load(sys.stdin);print(next((e.get('code') for e in (d.get('errors') or []) if e.get('field')==sys.argv[1]),''))" "$1" 2>/dev/null; }
BEFORE=$(pw_hash)
r=$(curl -s -w "\n%{http_code}" -X PUT "$U/app/member/user/update-password" -H "$CT" -H "Authorization: Bearer $PW_ACC" -d '{"newPassword":"abc"}')
expect "过短新密码 → 400" "$(echo "$r" | tail -1)" "400"
expect "过短新密码 → VALIDATION_FAILED" "$(echo "$r" | sed '$d' | json "['message']")" "VALIDATION_FAILED"
expect "过短新密码 → newPassword TOO_SHORT" "$(echo "$r" | sed '$d' | field_code newPassword)" "TOO_SHORT"
r=$(curl -s -w "\n%{http_code}" -X PUT "$U/app/member/user/update-password" -H "$CT" -H "Authorization: Bearer $PW_ACC" -d '{"newPassword":""}')
expect "空新密码 → 400" "$(echo "$r" | tail -1)" "400"
expect "空新密码 → newPassword REQUIRED" "$(echo "$r" | sed '$d' | field_code newPassword)" "REQUIRED"
expect "被拒的改密请求没有改动密码" "$(pw_hash)" "$BEFORE"
r=$(curl -s -w "\n%{http_code}" -X POST "$U/app/auth/login-username" -H "$CT" -d "{\"username\":\"e2e_user\",\"password\":\"abc\",\"device\":$DEVICE_JSON}")
expect "用户名登录过短密码 → 400" "$(echo "$r" | tail -1)" "400"
expect "用户名登录过短密码 → password TOO_SHORT" "$(echo "$r" | sed '$d' | field_code password)" "TOO_SHORT"
expect "合法新密码可以设置" "$(status PUT /app/member/user/update-password "$PW_ACC" '{"newPassword":"newPassw0rd!"}')" "200"
[ "$(pw_hash)" != "$BEFORE" ] && pass "合法改密写入了新密码" || fail "合法改密没有生效"

echo "[10] 设备标识：只收客户端生成的小写 UUID v4，服务端不代生成"
DUMMY_REF="0123456789abcdef0123456789abcdef0123456789"
r=$(envelope POST /app/auth/refresh-token "" "{\"refreshToken\":\"$DUMMY_REF\"}")
expect "刷新缺 deviceId → DEVICE_ID_REQUIRED" "$(echo "$r" | json "['message']")" "DEVICE_ID_REQUIRED"
r=$(envelope POST /app/auth/refresh-token "" "{\"refreshToken\":\"$DUMMY_REF\",\"deviceId\":\"e2e-device\"}")
expect "刷新非 UUID deviceId → INVALID_DEVICE_ID" "$(echo "$r" | json "['message']")" "INVALID_DEVICE_ID"
UPPER_DEVICE=$(echo "$ACCOUNT_DEVICE" | tr 'a-f' 'A-F')
r=$(envelope POST /app/auth/refresh-token "" "{\"refreshToken\":\"$DUMMY_REF\",\"deviceId\":\"$UPPER_DEVICE\"}")
expect "刷新大写 UUID → INVALID_DEVICE_ID（不做规范化）" "$(echo "$r" | json "['message']")" "INVALID_DEVICE_ID"

echo
echo "═══ 结果：$PASS passed, $FAIL failed ═══"
[ "$FAIL" = "0" ]
