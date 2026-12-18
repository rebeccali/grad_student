#!/usr/bin/env bash
# Idempotently install and load the local.grad-student.bib-push LaunchAgent for the current user.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEMPLATE_PATH="${SCRIPT_DIR}/local.grad-student.bib-push.plist.template"
PUSH_SCRIPT_SRC="${SCRIPT_DIR}/push-bib.sh"

LABEL="local.grad-student.bib-push"
BIB_PATH="${GRAD_STUDENT_BIB_SOURCE:-}"
REMOTE_SPEC="${GRAD_STUDENT_BIB_REMOTE:-}"
LOG_PATH="${GRAD_STUDENT_BIB_LOG:-$HOME/Library/Logs/grad_student-bib-push.log}"
NO_LOAD=0

usage() {
  cat <<'EOF'
Install and load the local.grad-student.bib-push LaunchAgent for the current user.

Usage:
  install-laptop.sh --bib /path/to/zotero_lib.bib --remote user@host:/path/to/reading/zotero_lib.bib [options]

Options:
  --bib <path>       Local Better BibTeX auto-exported .bib file (read-only)
  --remote <spec>    Destination in user@host:/.../reading/zotero_lib.bib form
  --log <path>       Log file path (default: ~/Library/Logs/grad_student-bib-push.log)
  --no-load          Install files without loading via launchctl
  -h, --help         Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bib)
      BIB_PATH="${2:-}"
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
    --no-load)
      NO_LOAD=1
      shift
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

if [[ -z "$BIB_PATH" || -z "$REMOTE_SPEC" ]]; then
  echo "Error: both --bib and --remote are required." >&2
  usage >&2
  exit 2
fi

# Expand leading ~ if passed unexpanded.
BIB_PATH="${BIB_PATH/#\~/$HOME}"
LOG_PATH="${LOG_PATH/#\~/$HOME}"

if [[ "$BIB_PATH" != /* ]]; then
  echo "Error: --bib must be an absolute path: ${BIB_PATH}" >&2
  exit 2
fi

if [[ ! -f "$BIB_PATH" ]]; then
  echo "Error: .bib file does not exist: ${BIB_PATH}" >&2
  exit 2
fi

# Allow only literal path characters, including when scp uses a remote shell.
REMOTE_PATTERN="^[a-zA-Z0-9_][a-zA-Z0-9_.-]*@[a-zA-Z0-9][a-zA-Z0-9.-]*:/([a-zA-Z0-9_.-]+/)*reading/zotero_lib[.]bib$"
if [[ ! "$REMOTE_SPEC" =~ $REMOTE_PATTERN || "${REMOTE_SPEC#*:}" == *..* ]]; then
  echo "Error: --remote must use user@host:/absolute/path ending in /reading/zotero_lib.bib, with no spaces, quotes, shell metacharacters or double dots" >&2
  exit 2
fi

SUPPORT_DIR="$HOME/Library/Application Support/grad_student"
INSTALLED_SCRIPT="${SUPPORT_DIR}/push-bib.sh"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
INSTALLED_PLIST="${LAUNCH_AGENTS_DIR}/${LABEL}.plist"

mkdir -p "$SUPPORT_DIR" "$LAUNCH_AGENTS_DIR" "$(dirname "$LOG_PATH")"

# Install push script atomically.
TMP_SCRIPT="$(mktemp "${SUPPORT_DIR}/.push-bib.XXXXXX")"
cp "$PUSH_SCRIPT_SRC" "$TMP_SCRIPT"
chmod 755 "$TMP_SCRIPT"
mv -f "$TMP_SCRIPT" "$INSTALLED_SCRIPT"

# Render LaunchAgent plist atomically with proper XML escaping.
TMP_PLIST="$(mktemp "${LAUNCH_AGENTS_DIR}/.${LABEL}.plist.XXXXXX")"
/usr/bin/python3 - "$TEMPLATE_PATH" "$TMP_PLIST" "$INSTALLED_SCRIPT" "$BIB_PATH" "$REMOTE_SPEC" "$LOG_PATH" <<'PY'
import sys
from pathlib import Path
from xml.sax.saxutils import escape

template_path, out_path, script_path, bib_path, remote_spec, log_path = sys.argv[1:7]
content = Path(template_path).read_text(encoding="utf-8")
replacements = {
    "__SCRIPT_PATH__": escape(script_path),
    "__BIB_PATH__": escape(bib_path),
    "__REMOTE_TARGET__": escape(remote_spec),
    "__LOG_PATH__": escape(log_path),
}
for token, value in replacements.items():
    content = content.replace(token, value)
Path(out_path).write_text(content, encoding="utf-8")
PY

if command -v plutil >/dev/null 2>&1; then
  plutil -lint "$TMP_PLIST" >/dev/null
fi
chmod 644 "$TMP_PLIST"
mv -f "$TMP_PLIST" "$INSTALLED_PLIST"

echo "Installed push script: ${INSTALLED_SCRIPT}"
echo "Installed LaunchAgent: ${INSTALLED_PLIST}"

if [[ "$NO_LOAD" -eq 1 ]]; then
  echo "Skipping launchctl load (--no-load)."
  exit 0
fi

UID_NUM="$(id -u)"
launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
launchctl bootout "gui/${UID_NUM}" "$INSTALLED_PLIST" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "$INSTALLED_PLIST"

echo "Loaded LaunchAgent ${LABEL} in gui/${UID_NUM}."
echo "Logs: ${LOG_PATH}"
