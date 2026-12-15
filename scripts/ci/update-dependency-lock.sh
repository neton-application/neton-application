#!/usr/bin/env bash
# 用本机兄弟仓库「远端分支头」的提交号生成 dependencies.lock。
#
# 只认已推送的提交：本地未推送的提交 CI 拿不到，锁进去只会让 CI 检出失败。本地领先远端时给出警告，
# 提醒先推送依赖仓库再更新锁定。用法：在 neton-application 仓库里执行 scripts/ci/update-dependency-lock.sh
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
workspace="$(cd "$here/../../../.." && pwd)"   # projects/ （与 Neton/、privchat/ 同级）
out="$here/dependencies.lock"
tmp="$(mktemp)"
echo "# 由 scripts/ci/update-dependency-lock.sh 生成，勿手改。格式：<仓库> <路径> <提交号>" > "$tmp"
warn=0
while read -r repo path; do
  [[ -z "${repo:-}" || "$repo" == \#* ]] && continue
  dir="$workspace/$path"
  # CI checks out the suite under Neton/. Locally use the distribution's actual siblings.
  if [[ "$path" == Neton/neton-application-* ]]; then
    dir="$here/../../../${path##*/}"
  fi
  [ -d "$dir/.git" ] || { echo "missing checkout: $dir" >&2; exit 1; }
  branch="$(git -C "$dir" rev-parse --abbrev-ref HEAD)"
  ref="refs/heads/$branch"
  # A CI validation branch can pin a published framework candidate before it lands on main.
  if [[ "$path" == Neton/neton && -n "${NETON_FRAMEWORK_LOCK_REF:-}" ]]; then
    ref="$NETON_FRAMEWORK_LOCK_REF"
    [[ "$ref" == refs/heads/ci/* ]] || { echo "Framework override must be a remote CI branch" >&2; exit 1; }
  fi
  if [[ -n "${NETON_ACCEPTANCE_LOCK_REF:-}" ]]; then
    case "$path" in
      Neton/neton-application-module-system|Neton/neton-application-module-infra|Neton/neton-application-module-account|Neton/neton-application-module-member|Neton/neton-application-module-payment|Neton/neton-application-module-platform)
        ref="$NETON_ACCEPTANCE_LOCK_REF"
        [[ "$ref" == refs/heads/ci/* ]] || { echo "Acceptance override must be a remote CI branch" >&2; exit 1; }
        ;;
    esac
  fi
  git -C "$dir" fetch -q origin "$ref"
  sha="$(git -C "$dir" rev-parse FETCH_HEAD)"
  ahead="$(git -C "$dir" rev-list --count "$sha..HEAD")"
  if [ "$ahead" != "0" ]; then echo "warning: $path is $ahead commit(s) ahead of origin/$ref; CI will build origin/$ref" >&2; warn=1; fi
  printf '%-52s %-52s %s\n' "$repo" "$path" "$sha" >> "$tmp"
done < "$here/dependencies.lock.template"
mv "$tmp" "$out"
echo "wrote $out"
exit 0
