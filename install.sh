#!/usr/bin/env bash
# ai-jail を ~/.local/bin/ai-jail へシンボリックリンクとして配置する．
# シェル設定ファイルは変更しない．
set -euo pipefail

readonly REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
readonly SOURCE_PATH="${REPO_DIR}/bin/ai-jail"
readonly CONFIG_PATH="${REPO_DIR}/profiles/cli_paths.json"
readonly BIN_DIR="${HOME}/.local/bin"
readonly LINK_PATH="${BIN_DIR}/ai-jail"
# 本体は PATH を信用せず，この2つを絶対パスで使う．
readonly PYTHON_PATH="/usr/bin/python3"
readonly GIT_PATH="/usr/bin/git"
readonly EXIT_USAGE=2

fail() {
  echo "install.sh: $1" >&2
  exit 1
}

showUsage() {
  cat <<USAGE
使い方: ./install.sh [--lock | --unlock]

  引数なし   ${LINK_PATH} にシンボリックリンクを作成する
  --lock     本体と設定ファイルに chflags uchg を付け，改ざんを抑止する
  --unlock   chflags uchg を外す（更新や git pull の前に実行する）
USAGE
}

checkRequirements() {
  [[ "$(uname -s)" == "Darwin" ]] || fail "macOS 専用です．"
  [[ -x /usr/bin/sandbox-exec ]] || fail "/usr/bin/sandbox-exec が見つかりません．"
  "${PYTHON_PATH}" -I -c "" 2>/dev/null || fail "${PYTHON_PATH} を実行できません．xcode-select --install を実行してください．"
  "${GIT_PATH}" --version >/dev/null 2>&1 || fail "${GIT_PATH} を実行できません．"
  [[ -x "${SOURCE_PATH}" ]] || fail "実行ファイルが見つかりません: ${SOURCE_PATH}"
}

# 既存のファイルや別の場所を指すリンクは上書きしない．
createLink() {
  if [[ -L "${LINK_PATH}" ]]; then
    [[ "$(readlink "${LINK_PATH}")" == "${SOURCE_PATH}" ]] || fail "別の場所を指すリンクが既にあります: ${LINK_PATH}"
    echo "配置済みです: ${LINK_PATH}"
    return
  fi
  [[ ! -e "${LINK_PATH}" ]] || fail "同名のファイルが既にあります: ${LINK_PATH}"
  mkdir -p "${BIN_DIR}"
  ln -s "${SOURCE_PATH}" "${LINK_PATH}"
  echo "配置しました: ${LINK_PATH} -> ${SOURCE_PATH}"
}

showNextSteps() {
  cat <<'NEXT'

~/.zshrc は変更していません．隔離内で agy にログインできることを確認してから，
既存の agyy エイリアスを次の行に置き換えてください（--allow-read の理由は README.md を参照）．
  alias agyy='ai-jail --allow-read ~/Projects/gh-ci-bootstrap -- agy --dangerously-skip-permissions'
NEXT
}

setLock() {
  chflags "$1" "${SOURCE_PATH}" "${CONFIG_PATH}"
  echo "chflags $1 を適用しました．"
}

main() {
  case "${1:-}" in
    "") checkRequirements; createLink; showNextSteps ;;
    --lock) setLock uchg ;;
    --unlock) setLock nouchg ;;
    -h | --help) showUsage ;;
    *) showUsage >&2; exit "${EXIT_USAGE}" ;;
  esac
}

main "$@"
