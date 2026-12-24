#!/usr/bin/env bash
# 用 Neton 发布标签和其他兄弟仓库的远端分支头生成 dependencies.lock。
#
# 只认已推送的提交：本地未推送的提交 CI 拿不到，锁进去只会让 CI 检出失败。本地领先远端时给出警告，
# 提醒先推送依赖仓库再更新锁定。用法：在 neton-application 仓库里执行 scripts/ci/update-dependency-lock.sh
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
workspace="$(cd "$here/../../../.." && pwd)"   # projects/ （与 Neton/、privchat/ 同级）
out="$here/dependencies.lock"
tmp="$(mktemp)"
echo "# 由 scripts/ci/update-dependency-lock.sh 生成，勿手改。格式：<仓库> <路径> <提交号>" > "$tmp"
version=$(sed -n 's/^netonVersion=//p' "$here/../../gradle.properties")
[[ "$version" =~ ^[0-9]+[.][0-9]+[.][0-9]+(-[a-z]+[.][0-9]+)?$ ]] || exit 2
trap 'rm -f "$tmp"' EXIT
# 仅刷新框架验收基线，保留业务模块锁及正式发布版本。
if [[ "${1:-}" == --framework-main ]]; then
  dir="$workspace/Neton/neton"
  git -C "$dir" fetch -q --no-tags git@github.com:netonframework/neton.git refs/heads/main
  sha="$(git -C "$dir" rev-parse 'FETCH_HEAD^{commit}')"
  awk -v sha="$sha" '
    $1 == "netonframework/neton" && $2 == "Neton/neton" && NF == 3 {
      sub(/[^[:space:]]+$/, sha)
      found++
    }
    { print }
    END { if (found != 1) exit 1 }
  ' "$out" > "$tmp"
  mv "$tmp" "$out"
  exit 0
fi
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
  if [[ "$path" == Neton/neton ]]; then
    ref="refs/tags/v$version"
  fi
  if [[ -n "${NETON_ACCEPTANCE_LOCK_REF:-}" ]]; then
    case "$path" in
      Neton/neton-application-module-system|Neton/neton-application-module-infra|Neton/neton-application-module-account|Neton/neton-application-module-member|Neton/neton-application-module-finance|Neton/neton-application-module-platform)
        ref="$NETON_ACCEPTANCE_LOCK_REF"
        [[ "$ref" == refs/heads/ci/* ]] || { echo "Acceptance override must be a remote CI branch" >&2; exit 1; }
        ;;
    esac
  fi
  git -C "$dir" fetch -q --no-tags "git@github.com:$repo.git" "$ref"
  sha="$(git -C "$dir" rev-parse "FETCH_HEAD^{commit}")"
  ahead="$(git -C "$dir" rev-list --count "$sha..HEAD")"
  if [ "$ahead" != "0" ]; then echo "warning: $path is $ahead commit(s) ahead of $repo $ref; CI will build $repo $ref" >&2; fi
  printf '%-52s %-52s %s\n' "$repo" "$path" "$sha" >> "$tmp"
done < "$here/dependencies.lock.template"
mv "$tmp" "$out"
echo "wrote $out"
exit 0
