#!/bin/bash
# SPDX-FileCopyrightText: 2026 kirijin <avel.ronin@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later
set -euo pipefail
[[ -n "${MARK_DAWN_DEBUG:-}" ]] && set -x

# ============================================================================
# mark-dawn — Universal Document → Markdown/DOCX Pipeline
# Linux container edition (podman/docker)
# macOS delegates to the native launcher installed by install-macos*.sh
# ============================================================================

# --- macOS guard: delegate to native launcher if installed --------------------
if [[ "$(uname -s)" == "Darwin" ]]; then
    # Check for macOS-native launcher installed by the macOS installer
    for candidate in \
        "$HOME/.local/bin/mark-dawn" \
        "/opt/mark-dawn/bin/mark-dawn" \
        "/usr/local/bin/mark-dawn"; do
        if [[ -x "$candidate" ]] && [[ "$(basename "$(readlink "$candidate" 2>/dev/null || echo "$candidate")")" != "mark-dawn.sh" ]]; then
            exec "$candidate" "$@"
        fi
    done
    echo "ERROR: mark-dawn is a native macOS tool on this platform."
    echo "Install it with:"
    echo "  curl -fsSL https://raw.githubusercontent.com/kirijin/mark-dawn/main/install.sh | bash"
    echo ""
    echo "This script ($0) is the Linux container launcher."
    exit 1
fi

IMAGE="${MARK_DAWN_IMAGE:-docker.io/kirijin/mark-dawn:latest}"
DATA_DIR="${MARK_DAWN_DATA_DIR:-${HOME}/Documents}"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/mark-dawn"
CONFIG_FILE="$CONFIG_DIR/config"
LOG_DIR="$DATA_DIR/.logs"
LOG_FILE="$LOG_DIR/mark-dawn.log"

mkdir -p "$LOG_DIR" "$CONFIG_DIR"

# Legacy values support only shell quoting/escapes and the HOME variable; no eval.
parse_legacy_value() {
    local raw=$value result='' quote='' char next rest i=0 closed=0
    if [[ ${raw:0:1} == '"' || ${raw:0:1} == "'" ]]; then
        quote=${raw:0:1}
        i=1
    fi
    while [[ $i -lt ${#raw} ]]; do
        char=${raw:i:1}
        if [[ -n $quote && $char == "$quote" ]]; then
            closed=1
            i=$((i + 1))
            break
        fi
        if [[ $quote != "'" && $char == \\ ]]; then
            next=${raw:i+1:1}
            if [[ -z $next ]]; then
                printf 'Invalid legacy config value for %s; migrate to a literal value.\n' "$key" >&2
                return 1
            fi
            if [[ -z $quote || $next == '"' || $next == '$' || $next == '`' || $next == \\ ]]; then
                result+=$next
                i=$((i + 2))
                continue
            fi
        fi
        if [[ $quote != "'" && $char == '$' ]]; then
            rest=${raw:i}
            if [[ $rest == "\${HOME}"* ]]; then
                result+=$HOME
                i=$((i + 7))
                continue
            elif [[ $rest == "\$HOME"* && ! ${rest:5:1} =~ [a-zA-Z0-9_] ]]; then
                result+=$HOME
                i=$((i + 5))
                continue
            fi
        fi
        result+=$char
        i=$((i + 1))
    done
    if [[ -n $quote && ( $closed == 0 || $i -ne ${#raw} ) ]]; then
        printf 'Invalid legacy config value for %s; migrate to a literal value.\n' "$key" >&2
        return 1
    fi
    value=$result
}

# Config is data, never shell code. V2 values use percent encoding.
read_config() {
    local line key value version=1
    [[ -f "$CONFIG_FILE" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        if [[ "$line" == '# mark-dawn config v2' ]]; then version=2; continue; fi
        case "$line" in
            image=*|data_dir=*|langs=*) ;;
            *) continue ;;
        esac
        key=${line%%=*}
        value=${line#*=}
        if [[ $version == 2 ]]; then
            if [[ ( "$value" == \"*\" || "$value" == \'*\' ) && ${#value} -ge 2 ]]; then
                value=${value:1:${#value}-2}
            fi
            value=${value//%0A/$'\n'}
            value=${value//%0D/$'\r'}
            value=${value//%22/\"}
            value=${value//%24/\$}
            value=${value//%60/\`}
            value=${value//%5C/\\}
            value=${value//%25/%}
        else
            parse_legacy_value || return 1
        fi
        case "$key" in
            image) image=$value ;;
            data_dir) data_dir=$value ;;
            langs) langs=$value ;;
        esac
    done < "$CONFIG_FILE"
}

write_config_value() {
    local value=$2
    value=${value//%/%25}
    value=${value//\"/%22}
    value=${value//\$/%24}
    value=${value//\`/%60}
    value=${value//\\/%5C}
    value=${value//$'\n'/%0A}
    value=${value//$'\r'/%0D}
    printf '%s="%s"\n' "$1" "$value"
}

# --- Config helpers ----------------------------------------------------------
load_config() {
    read_config
    IMAGE="${MARK_DAWN_IMAGE:-${image:-$IMAGE}}"
    DATA_DIR="${MARK_DAWN_DATA_DIR:-${data_dir:-$DATA_DIR}}"
    LANGS="${MARK_DAWN_LANGS:-${langs:-eng+rus+fra+deu+chi_sim+jpn}}"
}

save_config() {
    {
        printf '%s\n' '# mark-dawn config v2'
        write_config_value image "$IMAGE"
        write_config_value data_dir "$DATA_DIR"
        write_config_value langs "$LANGS"
    } > "$CONFIG_FILE"
    chmod 600 "$CONFIG_FILE"
}

log() { echo "[$(date '+%H:%M:%S')] $*" | tee -a "$LOG_FILE"; }
err() { echo "$*" >&2; }

# --- Runtime detection -------------------------------------------------------
detect_runtime() {
    if command -v podman &>/dev/null; then
        echo podman
    elif command -v docker &>/dev/null; then
        echo docker
    else
        err "Error: neither podman nor docker found"
        err "Install with: sudo dnf install podman  # Fedora"
        err "             sudo apt install podman   # Debian/Ubuntu"
        exit 1
    fi
}

# --- Container helpers -------------------------------------------------------
RUNTIME=$(detect_runtime)
volume_args() {
    VOLUMES=(-v "$DATA_DIR/Inbox:/data/Inbox:Z" -v "$DATA_DIR/Research:/data/Research:Z" -v "$DATA_DIR/Inbox_Failed:/data/Inbox_Failed:Z")
}

# The pipeline reads these inside the container; without them watcher/convert
# fall back to $HOME/Documents (root) which is not volume-mounted.
container_env() {
    CONTAINER_ENV=(-e MARK_DAWN_INBOX_DIR=/data/Inbox -e MARK_DAWN_OUT_DIR=/data/Research -e MARK_DAWN_FAILED_DIR=/data/Inbox_Failed -e "MARK_DAWN_MAX_PAGES=${MARK_DAWN_MAX_PAGES:-50}")
    CONTAINER_ENV+=(-e "MARK_DAWN_STATE_FILE=/data/Research/.mark-dawn-processed/state.json")
}

# Forward README-documented optional toggles into the container when set on
# the host. Path-based settings (plugin dirs) need mounts and are skipped.
OPTIONAL_ENV_VARS=(MARK_DAWN_MAX_DIM MARK_DAWN_DESKEW MARK_DAWN_RTL MARK_DAWN_XY_CUT \
                   MARK_DAWN_SCRIPT_FIX MARK_DAWN_MAX_INPUT_MB MARK_DAWN_WORKERS \
                   MARK_DAWN_STATUS_PORT MARK_DAWN_KEEP_RAW MARK_DAWN_CONVERT_TIMEOUT \
                   MARK_DAWN_LLM_URL MARK_DAWN_LLM_CLEANUP MARK_DAWN_PLUGINS)

forward_optional_env() {
    local var
    for var in "${OPTIONAL_ENV_VARS[@]}"; do
        if [[ -n "${!var:-}" ]]; then
            CONTAINER_ENV+=(-e "$var=${!var}")
        fi
    done
}

pull_image() {
    if ! $RUNTIME pull "$IMAGE" 2>/dev/null; then
        if $RUNTIME image exists "$IMAGE" 2>/dev/null; then
            log "Using cached image"
        else
            err "Error: could not pull $IMAGE and no local copy exists"
            err "Check your network connection and the MARK_DAWN_IMAGE setting."
            exit 1
        fi
    fi
}

ensure_dirs() {
    mkdir -p "$DATA_DIR/Inbox" "$DATA_DIR/Research" "$DATA_DIR/Inbox_Failed" \
             "$DATA_DIR/Inbox/2md" "$DATA_DIR/Inbox/2docx"
}

# --- Commands -----------------------------------------------------------------
cmd_start() {
    ensure_dirs
    # Don't double-start: neither a manual container nor the systemd service.
    # `ps -a` catches a stopped/stale container too (plain `ps` only lists
    # running ones, and `run --name` would then fail on the name conflict).
    if $RUNTIME ps -a --filter name=^mark-dawn$ --format "{{.Names}}" 2>/dev/null | grep -qx "mark-dawn"; then
        if $RUNTIME ps --filter name=^mark-dawn$ --format "{{.Names}}" 2>/dev/null | grep -qx "mark-dawn"; then
            log "Watcher already running"
            exit 0
        fi
        log "Removing stale mark-dawn container (exists but not running)"
        $RUNTIME rm mark-dawn 2>/dev/null || true
    fi
    if command -v systemctl &>/dev/null && systemctl --user is-active --quiet mark-dawn.service 2>/dev/null; then
        log "Watcher already running as the mark-dawn systemd service"
        exit 0
    fi
    pull_image
    local target="${1:-watcher}"

    log "Starting mark-dawn ($target)..."
    volume_args
    container_env
    forward_optional_env
    $RUNTIME run -d --name mark-dawn --restart unless-stopped \
        --security-opt label=disable \
        --userns=keep-id:uid=999,gid=999 \
        "${VOLUMES[@]}" \
        "${CONTAINER_ENV[@]}" \
        -e "MARK_DAWN_LANGS=$LANGS" \
        "$IMAGE" "$target"
    log "✅ Watcher started"
    echo "   Inbox:    $DATA_DIR/Inbox"
    echo "   Research: $DATA_DIR/Research"
    echo "   Logs:     $RUNTIME logs -f mark-dawn"
}

cmd_stop() {
    log "Stopping mark-dawn..."
    if command -v systemctl &>/dev/null && systemctl --user is-active --quiet mark-dawn.service 2>/dev/null; then
        systemctl --user stop mark-dawn.service
    fi
    $RUNTIME stop mark-dawn 2>/dev/null || true
    $RUNTIME rm mark-dawn 2>/dev/null || true
    log "✅ Stopped"
}

cmd_restart() {
    cmd_stop
    sleep 2
    cmd_start "$@"
}

cmd_convert() {
    [[ $# -eq 0 ]] && { echo "Usage: $0 convert FILE [--docx] [--langs LANGS]"; exit 1; }
    local file_path; file_path="$(realpath "$1")"
    [[ ! -f "$file_path" ]] && { err "Error: file not found: $1"; exit 1; }
    shift
    local extra=()
    for a in "$@"; do extra+=("$a"); done

    log "Converting: $(basename "$file_path")"
    ensure_dirs 2>/dev/null || true
    pull_image 2>/dev/null || true
    volume_args
    container_env
    forward_optional_env
    $RUNTIME run --rm --security-opt label=disable --userns=keep-id:uid=999,gid=999 \
        "${VOLUMES[@]}" \
        "${CONTAINER_ENV[@]}" \
        -v "$(dirname "$file_path"):/input:Z" \
        -e "MARK_DAWN_LANGS=$LANGS" \
        "$IMAGE" convert "/input/$(basename "$file_path")" "${extra[@]}"
}

cmd_logs() {
    $RUNTIME logs -f mark-dawn
}

cmd_status() {
    echo "Runtime:  $RUNTIME"
    echo "Image:    $IMAGE"
    echo "Data:     $DATA_DIR"
    echo "Config:   $CONFIG_FILE"
    echo "Log:      $LOG_FILE"
    echo "State:    $DATA_DIR/Research/.mark-dawn-processed/state.json"
    echo "Languages: $LANGS"
    echo ""
    $RUNTIME ps --filter name=mark-dawn --format "table {{.Names}}\t{{.Status}}\t{{.Image}}"
    echo ""
    echo "Inbox contents (newest first):"
    list_or_empty "$DATA_DIR/Inbox"
    echo "Research contents (newest first):"
    list_or_empty "$DATA_DIR/Research"
}

list_or_empty() {
    local d="$1"
    if [[ -d "$d" ]] && [[ -n "$(ls -A "$d" 2>/dev/null)" ]]; then
        ls -1t "$d" | head -5
    else
        echo "  (empty)"
    fi
}

cmd_update() {
    log "Updating mark-dawn image..."
    $RUNTIME pull "$IMAGE"
    cmd_restart
    log "✅ Updated to latest image"
}

# systemd performs its own quoting, percent specifier and dollar expansion.
systemd_quote() {
    local value=$1
    [[ "$value" != *$'\n'* && "$value" != *$'\r'* ]] || { err "Newlines are not supported in systemd service values"; return 1; }
    value=${value//\\/\\\\}
    value=${value//\"/\\\"}
    value=${value//%/%%}
    if [[ ${2:-exec} == exec ]]; then value=${value//\$/\$\$}; fi
    printf '"%s"' "$value"
}

cmd_install_systemd() {
    ensure_dirs
    local systemd_image systemd_langs systemd_max systemd_inbox systemd_research systemd_failed systemd_runtime
    systemd_image=$(systemd_quote "$IMAGE")
    systemd_langs=$(systemd_quote "MARK_DAWN_LANGS=$LANGS" environment)
    systemd_max=$(systemd_quote "MARK_DAWN_MAX_PAGES=${MARK_DAWN_MAX_PAGES:-50}" environment)
    systemd_inbox=$(systemd_quote "$DATA_DIR/Inbox:/data/Inbox:Z")
    systemd_research=$(systemd_quote "$DATA_DIR/Research:/data/Research:Z")
    systemd_failed=$(systemd_quote "$DATA_DIR/Inbox_Failed:/data/Inbox_Failed:Z")
    systemd_runtime=$(systemd_quote "$(command -v "$RUNTIME")")
    # Forward the optional toggles that are set on the host into the unit, so
    # a service install matches what `mark-dawn start` would run.
    local optional_env_lines="" optional_e_flags="" opt_var
    for opt_var in "${OPTIONAL_ENV_VARS[@]}"; do
        if [[ -n "${!opt_var:-}" ]]; then
            optional_env_lines+="Environment=$opt_var=$(systemd_quote "${!opt_var}" environment)"$'\n'
            optional_e_flags+="-e $opt_var "
        fi
    done
    local unit="$HOME/.config/systemd/user/mark-dawn.service"
    mkdir -p "$(dirname "$unit")"
    # Foreground `podman run --rm` so systemd tracks the watcher process
    # directly (no -d, which would make systemd think the unit exited).
    # Same container name as `start` — the running checks in cmd_start/
    # cmd_stop prevent a manual container and the service from doubling up.
    cat > "$unit" <<EOF
[Unit]
Description=mark-dawn Document Converter
After=local-fs.target

[Service]
Type=simple
Restart=always
RestartSec=10
Environment=$systemd_langs
Environment=MARK_DAWN_INBOX_DIR=/data/Inbox
Environment=MARK_DAWN_OUT_DIR=/data/Research
Environment=MARK_DAWN_FAILED_DIR=/data/Inbox_Failed
Environment=$systemd_max
${optional_env_lines}
Environment=MARK_DAWN_STATE_FILE=/data/Research/.mark-dawn-processed/state.json
ExecStart=$systemd_runtime run --rm --name mark-dawn --security-opt label=disable --userns=keep-id:uid=999,gid=999 \
    -v $systemd_inbox -v $systemd_research -v $systemd_failed -e MARK_DAWN_LANGS -e MARK_DAWN_INBOX_DIR -e MARK_DAWN_OUT_DIR -e MARK_DAWN_FAILED_DIR -e MARK_DAWN_MAX_PAGES -e MARK_DAWN_STATE_FILE ${optional_e_flags}$systemd_image watcher
ExecStop=$systemd_runtime stop -t 10 mark-dawn

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable --now mark-dawn.service
    log "✅ Service installed and started"
    echo "   Status: systemctl --user status mark-dawn"
}

cmd_uninstall() {
    cmd_stop
    systemctl --user disable --now mark-dawn.service 2>/dev/null || true
    rm -f "$HOME/.config/systemd/user/mark-dawn.service"
    systemctl --user daemon-reload
    log "✅ Uninstalled"
}

cmd_config() {
    case "${1:-show}" in
        show)
            echo "Current config:"
            echo "  image:    $IMAGE"
            echo "  data_dir: $DATA_DIR"
            echo "  langs:    $LANGS"
            echo "  runtime:  $RUNTIME"
            echo "  config:   $CONFIG_FILE"
            ;;
        set)
            shift
            while [[ $# -gt 0 ]]; do
                case "$1" in
                    --image) IMAGE="$2"; shift 2;;
                    --data-dir) DATA_DIR="$2"; shift 2;;
                    --langs) LANGS="$2"; shift 2;;
                    *) err "Unknown config key: $1"; exit 1;;
                esac
            done
            save_config
            log "✅ Config saved"
            cmd_config show
            ;;
        *) err "Usage: $0 config {show|set [--image X] [--data-dir X] [--langs X]}"; exit 1;;
    esac
}

cmd_menu() {
    while true; do
        echo ""
        echo "╔══════════════════════════════════════╗"
        echo "║         mark-dawn — menu             ║"
        echo "╠══════════════════════════════════════╣"
        echo "║  1) Start watcher                    ║"
        echo "║  2) Stop watcher                     ║"
        echo "║  3) Restart watcher                  ║"
        echo "║  4) Convert a file                   ║"
        echo "║  5) View logs                        ║"
        echo "║  6) Status                           ║"
        echo "║  7) Update image                     ║"
        echo "║  8) Install systemd service          ║"
        echo "║  9) Uninstall                        ║"
        echo "║  c) Config                           ║"
        echo "║  q) Quit                             ║"
        echo "╚══════════════════════════════════════╝"
        read -rp "Choose [1-9/c/q]: " ch
        case "$ch" in
            1) cmd_start;;
            2) cmd_stop;;
            3) cmd_restart;;
            4) read -rp "File path: " fp; cmd_convert "$fp";;
            5) cmd_logs;;
            6) cmd_status;;
            7) cmd_update;;
            8) cmd_install_systemd;;
            9) cmd_uninstall;;
            c) cmd_config show;;
            q) echo "Bye."; exit 0;;
            *) echo "Invalid choice";;
        esac
    done
}

# --- Main --------------------------------------------------------------------
load_config

case "${1:-}" in
    start)      shift; cmd_start "$@";;
    stop)       cmd_stop;;
    restart)    shift; cmd_restart "$@";;
    convert)    shift; cmd_convert "$@";;
    logs)       cmd_logs;;
    status)     cmd_status;;
    update)     cmd_update;;
    install-systemd) cmd_install_systemd;;
    uninstall)  cmd_uninstall;;
    config)     shift; cmd_config "$@";;
    menu|--menu|-i) cmd_menu;;
    help|--help|-h|"")
        cat <<EOF
mark-dawn — Universal Document → Markdown/DOCX Pipeline (Linux)

Usage: $0 {command} [options]

Commands:
  start               Start background watcher
  stop                Stop background watcher
  restart             Restart watcher
  convert FILE [--docx]  Convert single file (optionally to docx)
  logs                Follow container logs
  status              Show container and directory status
  update              Pull latest image and restart
  install-systemd     Install as systemd user service
  uninstall           Remove container and systemd service
  config {show|set}   View or change configuration
  menu                Interactive numbered menu
  help                Show this help

Supported formats:
  PDF, DjVu, TIFF, JPEG, PNG, BMP, WebP → markdown (OCR via RapidOCR)
  DOCX, XLSX, PPTX, HTML, CSV, RTF       → markdown (via markitdown)
  --docx flag converts markdown → DOCX  (needs pandoc in image)
  --docx is also auto-detected for files in Inbox/2docx/

Directories:
  ~/Documents/Inbox        - Drop files for auto-conversion to markdown
  ~/Documents/Inbox/2md    - Alternative inbox (same output: markdown)
  ~/Documents/Inbox/2docx  - Files here auto-convert to DOCX
  ~/Documents/Research     - Converted files appear here
  ~/Documents/Inbox_Failed - Failed conversions

Environment:
  MARK_DAWN_IMAGE       Docker image (default: $IMAGE)
  MARK_DAWN_DATA_DIR    Data directory (default: $DATA_DIR)
  MARK_DAWN_LANGS       OCR languages (default: $LANGS)

Config: $CONFIG_FILE

Examples:
  $0 menu
  $0 start
  $0 convert ~/doc.pdf
  $0 convert ~/scan.djvu --docx
EOF
        ;;
esac
