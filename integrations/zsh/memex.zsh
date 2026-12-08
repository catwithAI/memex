# memex.zsh — lightweight, non-blocking zsh integration for memex.
#
# Reports every executed command to the local memex daemon over its Unix
# domain socket as a single NDJSON event. See docs/design.md §4/§5.
#
# Guarantees:
#   * never blocks the prompt: the send happens in a disowned background job
#   * never prints: all sender output is redirected, failures are ignored
#   * never forks on the hot path except for the detached sender itself
#     (git detection is pure zsh file reads, JSON escaping is pure zsh)
#
# Configuration (set before sourcing, or edit your ~/.zshrc):
#   MEMEX_DATA_DIR=<dir>   default: $HOME/.memex
#   MEMEX_SOCK=<path>      default: $MEMEX_DATA_DIR/memex.sock
#   MEMEX_DISABLED=1       disable capture entirely
#
# Install: add `source /path/to/memex.zsh` to ~/.zshrc (or run install.sh).

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

zmodload zsh/datetime 2>/dev/null

autoload -Uz add-zsh-hook 2>/dev/null

typeset -g MEMEX_DATA_DIR=${MEMEX_DATA_DIR:-$HOME/.memex}
typeset -g MEMEX_SOCK=${MEMEX_SOCK:-$MEMEX_DATA_DIR/memex.sock}

typeset -gi __memex_disabled=0
case ${MEMEX_DISABLED:-0} in
  (1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]|[Oo][Nn]) __memex_disabled=1 ;;
esac

# Pick a sender once, so the hooks never have to look anything up.
typeset -g __memex_sender=
if (( $+commands[python3] )); then
  __memex_sender=python3
elif (( $+commands[nc] )); then
  __memex_sender=nc
elif (( $+commands[socat] )); then
  __memex_sender=socat
fi

typeset -gi __memex_have_cmd=0
typeset -g __memex_cmd= __memex_start= __memex_cwd=
typeset -g __memex_repo= __memex_branch=

# ---------------------------------------------------------------------------
# JSON escaping (pure zsh, safe for quotes / newlines / backslashes / UTF-8)
#
# Result is left in REPLY. Control characters below 0x20 and DEL are emitted
# as \u00XX; UTF-8 bytes are passed through untouched (valid JSON strings).
# ---------------------------------------------------------------------------
__memex_esc() {
  local s=$1
  s=${s//\\/\\\\}
  s=${s//\"/\\\"}
  s=${s//$'\n'/\\n}
  s=${s//$'\r'/\\r}
  s=${s//$'\t'/\\t}
  s=${s//$'\b'/\\b}
  s=${s//$'\f'/\\f}
  if [[ $s == *[[:cntrl:]]* ]]; then
    local out= c code i
    for (( i = 1; i <= ${#s}; i++ )); do
      c=${s[i]}
      if [[ $c == [[:cntrl:]] ]]; then
        printf -v code '%d' "'$c"
        printf -v c '\\u%04x' "$code"
      fi
      out+=$c
    done
    s=$out
  fi
  REPLY=$s
}

# ---------------------------------------------------------------------------
# Git detection (pure zsh: walk up to the toplevel, read .git/HEAD)
#
# Sets __memex_git_repo (basename of toplevel) and __memex_git_branch.
# Works for normal repos, worktrees/submodules (.git file with `gitdir: ...`),
# detached HEADs (short sha) and unborn branches. No subprocesses.
# ---------------------------------------------------------------------------
__memex_git_info() {
  local d=$1 repo= gitdir= line= head=
  __memex_git_repo= __memex_git_branch=

  while [[ -n $d ]]; do
    if [[ -d $d/.git ]]; then
      repo=$d gitdir=$d/.git
      break
    elif [[ -f $d/.git ]]; then
      line=
      IFS= read -r line < "$d/.git" 2>/dev/null || line=
      line=${line%$'\r'}
      if [[ $line == gitdir:* ]]; then
        gitdir=${line#gitdir:}
        while [[ $gitdir == [[:space:]]* ]]; do gitdir=${gitdir#[[:space:]]}; done
        while [[ $gitdir == *[[:space:]] ]]; do gitdir=${gitdir%[[:space:]]}; done
        [[ $gitdir == /* ]] || gitdir=$d/$gitdir
        repo=$d
        break
      fi
    fi
    [[ $d == / || $d == . ]] && break
    d=${d:h}
  done

  (( ${#repo} )) || return 0
  __memex_git_repo=${repo:t}

  if [[ -r $gitdir/HEAD ]]; then
    head=
    IFS= read -r head < "$gitdir/HEAD" 2>/dev/null || head=
    head=${head%$'\r'}
    if [[ $head == 'ref: '* ]]; then
      head=${head#ref: }
      head=${head#refs/heads/}
      __memex_git_branch=$head
    elif [[ -n $head ]]; then
      # Detached HEAD: short sha is the most useful thing we can show.
      __memex_git_branch=${head[1,7]}
    fi
  fi
  return 0
}

# ---------------------------------------------------------------------------
# Sender: write one NDJSON line in a detached, fully redirected background job.
# ---------------------------------------------------------------------------
__memex_send() {
  [[ -n $__memex_sender ]] || return 0
  local sock=${MEMEX_SOCK:-$MEMEX_DATA_DIR/memex.sock}
  [[ -S $sock ]] || return 0
  local payload=$1

  case $__memex_sender in
    (python3)
      ( command python3 -c 'import socket,sys
data=sys.stdin.buffer.read()
try:
    data=data.decode("utf-8","replace").encode("utf-8")
except Exception:
    pass
s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
s.settimeout(0.05)
try:
    s.connect(sys.argv[1])
    s.sendall(data)
    s.close()
except Exception:
    pass' "$sock" <<< "$payload" ) >/dev/null 2>&1 &!
      ;;
    (nc)
      ( print -r -- "$payload" | command nc -U -w 1 "$sock" ) >/dev/null 2>&1 &!
      ;;
    (socat)
      ( print -r -- "$payload" | command socat -T 1 -t 1 - UNIX-CONNECT:"$sock" ) >/dev/null 2>&1 &!
      ;;
  esac
  return 0
}

# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------
__memex_preexec() {
  (( __memex_disabled )) && return 0

  local raw=${1-}
  [[ -n $raw ]] || raw=${3-}
  [[ -n $raw ]] || raw=${2-}

  # Ignore empty / whitespace-only command lines.
  if [[ -z ${raw//[[:space:]]/} ]]; then
    __memex_have_cmd=0
    return 0
  fi

  __memex_have_cmd=1
  __memex_cmd=$raw
  __memex_cwd=$PWD
  if [[ -n ${EPOCHREALTIME-} ]]; then
    __memex_start=$EPOCHREALTIME
  else
    __memex_start=$(command date +%s).0
  fi
  __memex_git_info "$PWD"
  __memex_repo=$__memex_git_repo
  __memex_branch=$__memex_git_branch
  return 0
}

__memex_precmd() {
  local exit_code=$?
  (( __memex_disabled )) && return 0
  (( __memex_have_cmd )) || return 0
  __memex_have_cmd=0

  local cmd=$__memex_cmd cwd=$__memex_cwd
  local repo=$__memex_repo branch=$__memex_branch start=$__memex_start

  local now=${EPOCHREALTIME-}
  local dur=0 ts=0
  if [[ -n $now && -n $start ]]; then
    now=${now//,/.} start=${start//,/.}
    printf -v dur '%.0f' $(( (now - start) * 1000 ))
    (( dur >= 0 )) || dur=0
  fi
  if [[ -n $now ]]; then
    printf -v ts '%.0f' $(( now * 1000 ))
  elif [[ -n ${EPOCHSECONDS-} ]]; then
    ts=$(( EPOCHSECONDS * 1000 ))
  fi

  local ctx=${repo:-${cwd:t}}
  local text="${cmd} [cwd=${cwd} branch=${branch} exit=${exit_code}]"

  __memex_esc "$cmd";    local ecmd=$REPLY
  __memex_esc "$cwd";    local ecwd=$REPLY
  __memex_esc "$repo";   local erepo=$REPLY
  __memex_esc "$branch"; local ebranch=$REPLY
  __memex_esc "$ctx";    local ectx=$REPLY
  __memex_esc "$text";   local etext=$REPLY

  local json
  json='{"ts":'$ts',"source":"terminal","event_type":"cmd_exec","app":"zsh","context_key":"'$ectx'","text_content":"'$etext'","payload":{"command":"'$ecmd'","cwd":"'$ecwd'","git_repo":"'$erepo'","git_branch":"'$ebranch'","exit_code":'$exit_code',"duration_ms":'$dur'}}'

  __memex_send "$json"
  return 0
}

# Register (idempotent across re-sourcing).
add-zsh-hook -d preexec __memex_preexec 2>/dev/null
add-zsh-hook -d precmd  __memex_precmd  2>/dev/null
add-zsh-hook preexec __memex_preexec
add-zsh-hook precmd  __memex_precmd