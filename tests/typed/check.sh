#!/usr/bin/env bash
# Build with the application dependency pins and isolate both sides in a temporary, loopback-only cluster.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
neton=$(cd "${1:?provide the Neton framework checkout}" && pwd)
shift
cd "$here/../.."
./gradlew -Pneton.contractDir="$here" -Pneton.database.driver=postgres \
  :downstream-contract:linkDebugExecutableMacosArm64 "$@"

work=$(mktemp -d)
export PGHOST=127.0.0.1 PGUSER=neton_gate PGPASSWORD=local-fixture
PGPORT=$(python3 -c 'import socket
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    print(s.getsockname()[1])')
export PGPORT
cleanup() {
    if [[ -f "$work/data/postmaster.pid" ]]; then
        pg_ctl -D "$work/data" -m fast -w stop || return 1
    fi
    rm -rf -- "$work"
}
trap cleanup EXIT
initdb -U "$PGUSER" -D "$work/data" -A trust -E UTF8 --locale=C
pg_ctl -D "$work/data" -l "$work/log" -o "-h 127.0.0.1 -p $PGPORT -k $work" -w start
python3 -B "$here/run.py" "$neton"
