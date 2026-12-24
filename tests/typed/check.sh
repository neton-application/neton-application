#!/usr/bin/env bash
# Build with the application dependency pins and isolate both sides in a temporary, loopback-only cluster.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
neton=$(cd "${1:?provide the Neton framework checkout}" && pwd)
shift
cd "$here/../.."
case $(uname -s)/$(uname -m) in
    Darwin/arm64) target=MacosArm64 ;;
    Linux/x86_64) target=LinuxX64 ;;
    MINGW*/x86_64) target=MingwX64 ;;
    *) echo "Unsupported native host" >&2; exit 2 ;;
esac
wrapper=./gradlew
if [[ $target == MingwX64 ]]; then
    wrapper=./gradlew.bat
    here=$(cygpath -m "$here")
    neton=$(cygpath -m "$neton")
fi
if [[ ${PAYMENT_DEBUG:-0} == 1 ]]; then
    [[ $target != MingwX64 && ${PAYMENT_COST:-0} != 1 ]] || exit 2
elif [[ ${PAYMENT_COST:-0} == 1 ]]; then
    [[ $target != MingwX64 ]] || exit 2
    python3 -B "$here/cost.py" build "$neton" "$@"
else
    "$wrapper" -Pneton.contractDir="$here" -Pneton.database.driver=postgres \
      :downstream-contract:linkDebugExecutable"$target" "$@"
fi

work=$(mktemp -d)
if [[ $target == MingwX64 ]]; then work=$(cygpath -m "$work"); fi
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
options="-h 127.0.0.1 -p $PGPORT"
if [[ $target != MingwX64 ]]; then options+=" -k '$work'"; fi
pg_ctl -D "$work/data" -l "$work/log" -o "$options" -w start
if [[ ${PAYMENT_DEBUG:-0} == 1 ]]; then
    python3 -B "$here/cost.py" debug "$neton" "$@"
elif [[ ${PAYMENT_COST:-0} == 1 ]]; then
    python3 -B "$here/cost.py" run "$neton"
else
    python3 -B "$here/run.py" "$neton"
fi
