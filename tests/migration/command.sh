#!/usr/bin/env bash
# Run the native deployment CLI against a dedicated, short-lived PostgreSQL cluster.
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
bin=${APP_BIN:-"$root/application/build/bin/macosArm64/debugExecutable/application.kexe"}
bin=$(cd "$(dirname "$bin")" && pwd)/$(basename "$bin")
work=$(mktemp -d)
cleanup() {
    if [[ -f "$work/pg/postmaster.pid" ]]; then
        pg_ctl -D "$work/pg" -m immediate -w stop >/dev/null
    fi
    rm -rf "$work"
}
trap cleanup EXIT
cd "$work"
check() {
    local expected=$1 pattern=$2 result=0
    shift 2
    env -i PATH="$PATH" HOME="$HOME" "$bin" "$@" > output 2>&1 || result=$?
    if [[ $result != "$expected" ]] || ! grep -Eq "$pattern" output; then
        echo "Expected exit $expected and $pattern, got $result" >&2
        cat output >&2
        exit 1
    fi
    echo "PASS ($result) $pattern"
}

check 0 'migrate' list
check 0 'status.*up.*verify' help migrate
check 0 'status.*up.*verify' migrate --help
check 0 '^Neton ' --version
check 64 '^usage: application.kexe migrate <status\|up\|verify>$' migrate
check 64 "^unknown migrate subcommand: 'bad'" migrate bad
check 64 '^Invalid arguments for migrate' migrate up extra
check 64 'database.conf' migrate status

port=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')
initdb -D "$work/pg" -U migrator -A trust -E UTF8 --no-locale >/dev/null
pg_ctl -D "$work/pg" -l "$work/server.log" -o "-h 127.0.0.1 -k $work -p $port" -w start >/dev/null
uri="postgresql://migrator:test@127.0.0.1:$port/postgres"
mkdir config
cat > config/database.conf <<CONF
[default]
driver = "POSTGRESQL"
uri = "postgresql://migrator:test@127.0.0.1:$port/nonexistent"
[migration]
history_table = "neton_schema_history"
CONF
check 4 '^database connect failed:' migrate status
override="--database.default.uri=$uri"
python3 "$root/tests/migration/phase2.py" "$bin" "$uri"
check 1 "^Dry run complete\." migrate up --dry-run "$override"
check 1 '^Summary: 0 executed, [1-9][0-9]* pending, 0 changed, 0 failed$' migrate status "$override"
check 3 '^ABORTED: .*does not exist' migrate verify "$override"
check 1 'STARTUP ABORTED' "$override"
check 0 '^Done\.' migrate up "$override"
check 0 '^All checksums match\.$' migrate verify "$override"
check 0 '^Summary: [0-9]+ executed, 0 pending, 0 changed, 0 failed$' migrate status "$override"
sed "s|/nonexistent|/postgres|" config/database.conf > config/database.test.conf
check 0 '^Nothing to migrate\.' migrate up --env=test
cp config/database.test.conf config/database.conf
check 0 '^Nothing to migrate\.' migrate up
psql "$uri" -X -v ON_ERROR_STOP=1 -c "UPDATE neton_schema_history SET checksum='changed'" >/dev/null
check 3 '^Summary: .* [1-9][0-9]* changed, 0 failed$' migrate status
check 3 '^MISMATCH ' migrate verify
check 3 '^ABORTED: .*checksum' migrate up
psql "$uri" -X -v ON_ERROR_STOP=1 -c 'UPDATE neton_schema_history SET success=false' >/dev/null
check 2 '^ABORTED: .*failed' migrate up
check 2 '^Summary: .* [1-9][0-9]* failed$' migrate status
