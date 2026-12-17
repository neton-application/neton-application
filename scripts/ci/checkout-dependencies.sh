#!/usr/bin/env bash
# 按 dependencies.lock 把兄弟仓库检出到工作区（CI 用）。每个仓库精确到提交号，构建可复现。
# 私有仓库通过 NETON_CI_TOKEN 访问。用法：checkout-dependencies.sh <工作区根目录>
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
workspace="${1:?usage: checkout-dependencies.sh <workspace-root>}"
token="${NETON_CI_TOKEN:-}"
unset NETON_CI_TOKEN
profile="${2:-full}"
case "$profile" in full|websocket-acceptance) ;; *) echo "Unknown checkout profile: $profile" >&2; exit 2;; esac
while read -r repo path sha; do
  [[ -z "${repo:-}" || "$repo" == \#* ]] && continue
  sha="${sha%$'\r'}"
  [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || { echo "Invalid locked revision for $repo" >&2; exit 2; }
  if [[ "$profile" == websocket-acceptance ]]; then
    case "$path" in Neton/neton-application-module-cs|Neton/neton-application-module-pulse|privchat/privchat-service-client) continue;; esac
  fi
  url="https://github.com/$repo.git"
  dest="$workspace/$path"
  mkdir -p "$dest"
  git -C "$dest" init -q
  if [[ "$repo" == neton-application/neton-application-module-cs && -n "$token" ]]; then
    # Keep the scoped credential out of URLs, git config files and command arguments.
    auth=$(printf 'x-access-token:%s' "$token" | base64 | tr -d '\r\n')
    GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.https://github.com/.extraheader \
      GIT_CONFIG_VALUE_0="Authorization: Basic $auth" \
      git -C "$dest" fetch -q --depth 1 "$url" "$sha"
    unset auth
  else
    git -C "$dest" fetch -q --depth 1 "$url" "$sha"
  fi
  git -C "$dest" checkout -q FETCH_HEAD
  echo "checked out $repo@${sha:0:12} -> $path"
done < "$here/dependencies.lock"
