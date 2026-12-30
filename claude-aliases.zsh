# Claude Code CLI shortcuts
# Usage:
#   --yolo  => --dangerously-skip-permissions
#   -y      => --dangerously-skip-permissions
#   -t      => --teammate-mode tmux
#   -a      => --agent master
#   cc      => claude (short alias)

# claude 의 셸 스냅샷은 `_` 로 시작하는 함수를 빼므로 헬퍼 이름에 `_` 를 붙이지 않는다
claude_run() {
  local arg pin=1
  local -a args

  # 하위 명령에 --session-id 를 붙이면 tmux 복원이 attach pane 을 없는 세션으로 되살린다
  case "$1" in
    accept-program|agents|attach|auth|auto-mode|doctor|gateway|import|install|logs|mcp|plugin|plugins|purge|respawn|rm|setup-token|stop|kill|ultrareview|update|upgrade) pin=0 ;;
  esac

  for arg in "$@"; do
    case "$arg" in
      --yolo|-y) args+=("--dangerously-skip-permissions") ;;
      -t)        args+=("--teammate-mode" "tmux") ;;
      -a)        args+=("--agent" "master") ;;
      -r|--resume|--resume=*|-c|--continue|--session-id|--session-id=*|--from-pr|--from-pr=*)
                 pin=0; args+=("$arg") ;;
      *)         args+=("$arg") ;;
    esac
  done

  (( pin )) && args=(--session-id "$(uuidgen | tr 'A-Z' 'a-z')" "${args[@]}")
  command claude "${args[@]}"
}

claude() { claude_run "$@" }

# cc = claude 단축
cc() { claude_run "$@" }
