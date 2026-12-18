#!/usr/bin/env bash
# Atomically copy a local Better BibTeX .bib file to a remote host over SSH/SCP.
# Never modifies the source .bib file; quietly logs and exits 0 if the host is unreachable.

set -euo pipefail

SOURCE_PATH="${GRAD_STUDENT_BIB_SOURCE:-}"
REMOTE_SPEC="${GRAD_STUDENT_BIB_REMOTE:-}"
LOG_PATH="${GRAD_STUDENT_BIB_LOG:-$HOME/Library/Logs/grad_student-bib-push.log}"

usage() {
  cat <<'EOF'
Usage: push-bib.sh --source <local.bib> --remote <user@host:/abs/dest.bib> [--log <logfile>]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --source)
      SOURCE_PATH="${2:-}"
      shift 2
      ;;
    --remote)
      REMOTE_SPEC="${2:-}"
      shift 2
      ;;
    --log)
      LOG_PATH="${2:-}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

log_msg() {
  local level="$1"
  shift
  local ts
  ts="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  mkdir -p "$(dirname "$LOG_PATH")"
  printf '[%s] %s: %s\n' "$ts" "$level" "$*" >> "$LOG_PATH"
}

if [[ -z "$SOURCE_PATH" || -z "$REMOTE_SPEC" ]]; then
  echo "Error: --source and --remote are required." >&2
  usage >&2
  exit 2
fi

# Allow only literal path characters, including when scp uses a remote shell.
REMOTE_PATTERN="^[a-zA-Z0-9_][a-zA-Z0-9_.-]*@[a-zA-Z0-9][a-zA-Z0-9.-]*:/([a-zA-Z0-9_.-]+/)*reading/zotero_lib[.]bib$"
if [[ ! "$REMOTE_SPEC" =~ $REMOTE_PATTERN || "${REMOTE_SPEC#*:}" == *..* ]]; then
  log_msg "ERROR" "remote must use user@host:/absolute/path ending in /reading/zotero_lib.bib, with no spaces, quotes, shell metacharacters or double dots"
  exit 2
fi

if [[ ! -f "$SOURCE_PATH" || ! -r "$SOURCE_PATH" ]]; then
  log_msg "WARN" "source .bib missing or unreadable: ${SOURCE_PATH}"
  exit 0
fi

if [[ ! -s "$SOURCE_PATH" ]]; then
  log_msg "WARN" "source .bib is empty (mid-export?); skipping push"
  exit 0
fi

REMOTE_TARGET="${REMOTE_SPEC%%:*}"
REMOTE_PATH="${REMOTE_SPEC#*:}"
REMOTE_DIR="$(dirname "$REMOTE_PATH")"
REMOTE_BASE="$(basename "$REMOTE_PATH")"

REMOTE_TMP="${REMOTE_DIR}/.${REMOTE_BASE}.tmp.$$.$(date +%s)"

SSH_OPTS=(
  -o BatchMode=yes
  -o ConnectTimeout=10
  -o ServerAliveInterval=5
  -o ServerAliveCountMax=2
)

if ! /usr/bin/scp -q "${SSH_OPTS[@]}" -- "$SOURCE_PATH" "${REMOTE_TARGET}:${REMOTE_TMP}" 2>/dev/null; then
  log_msg "WARN" "could not copy .bib to ${REMOTE_TARGET} (host unreachable or SSH failed); will retry later"
  exit 0
fi

if ! /usr/bin/ssh "${SSH_OPTS[@]}" "$REMOTE_TARGET" "chmod 600 '${REMOTE_TMP}' && mv -f '${REMOTE_TMP}' '${REMOTE_PATH}'" 2>/dev/null; then
  /usr/bin/ssh "${SSH_OPTS[@]}" "$REMOTE_TARGET" "rm -f '${REMOTE_TMP}'" 2>/dev/null || true
  log_msg "WARN" "copied temp file to ${REMOTE_TARGET} but atomic mv failed; will retry later"
  exit 0
fi

BYTE_COUNT="$(wc -c < "$SOURCE_PATH" | tr -d ' ')"
log_msg "OK" "pushed .bib (${BYTE_COUNT} bytes) to ${REMOTE_TARGET}:${REMOTE_PATH}"
