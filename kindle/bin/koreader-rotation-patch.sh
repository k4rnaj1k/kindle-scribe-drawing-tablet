#!/usr/bin/env bash
# Install the KOReader orientation publisher over SSH.
set -euo pipefail

usage() {
    cat <<'HELP'
Usage: koreader-rotation-patch.sh [OPTIONS] HOST

Install a small KOReader Lua user patch that publishes its current logical
screen orientation (0, 90, 180 or 270 degrees) to /tmp/koreader-rotation
on the Kindle. The file is updated at startup and on orientation changes.

HOST is the Kindle IP address, hostname or SSH host alias. KOReader must
be running with its SSH server enabled. Restart KOReader after installing
or removing the patch, then start its SSH server again.

Options:
  -p, --port PORT       SSH port (default: 2222).
  -u, --user USER       SSH username (default: root).
  -i, --identity FILE   SSH private key file (optional; otherwise use
                        normal OpenSSH authentication).
  -f, --force           Replace a differing existing patch at the same path.
  -s, --status          Show installation status and last published angle.
  -r, --remove          Remove the patch and its published orientation file.
  -h, --help            Show this help and exit.
  --                    End option parsing.

Default action: install. Reinstalling identical content is harmless.
--status and --remove are mutually exclusive; --force is install-only.
SSH host keys are verified by OpenSSH; unknown hosts require confirmation.

Examples:
  koreader-rotation-patch.sh 192.168.1.8
  koreader-rotation-patch.sh -i ~/.ssh/kindle_scribe 192.168.1.8
  koreader-rotation-patch.sh --status 192.168.1.8
  koreader-rotation-patch.sh --remove 192.168.1.8
HELP
}

fail() {
    printf 'Error: %s\n' "$*" >&2
    printf 'Use --help for usage.\n' >&2
    exit 2
}

port=2222
user=root
identity=''
host=''
action=install
force=0

set_action() {
    if [[ "$action" != install && "$action" != "$1" ]]; then
        fail '--status and --remove cannot be combined.'
    fi
    action=$1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        -p|--port|-u|--user|-i|--identity)
            [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || fail "Missing value for $1."
            case "$1" in
                -p|--port) port=$2 ;;
                -u|--user) user=$2 ;;
                -i|--identity) identity=$2 ;;
            esac
            shift 2 ;;
        -f|--force) force=1; shift ;;
        -s|--status) set_action status; shift ;;
        -r|--remove) set_action remove; shift ;;
        --)
            shift
            while [[ $# -gt 0 ]]; do
                [[ -z "$host" ]] || fail 'Specify exactly one host.'
                host=$1
                shift
            done ;;
        -*) fail "Unknown option: $1" ;;
        *)
            [[ -z "$host" ]] || fail 'Specify exactly one host.'
            host=$1
            shift ;;
    esac
done

[[ -n "$host" && "$host" != -* && "$host" != *[[:space:]]* && "$host" != *@* ]] || fail 'Specify a valid host (use --user for the username).'
[[ "$port" =~ ^[0-9]{1,5}$ ]] && (( 10#$port >= 1 && 10#$port <= 65535 )) || fail 'SSH port must be between 1 and 65535.'
[[ -n "$user" && "$user" != -* && "$user" != *[[:space:]]* ]] || fail 'Invalid SSH username.'
[[ "$action" == install || "$force" == 0 ]] || fail '--force is only valid for installation.'
if [[ -n "$identity" ]]; then
    [[ -f "$identity" && -r "$identity" ]] || fail "Cannot read SSH identity file: $identity"
fi
command -v ssh >/dev/null 2>&1 || fail 'OpenSSH client (ssh) is required.'

ssh_args=(-T -p "$port" -l "$user" -o StrictHostKeyChecking=ask)
if [[ -n "$identity" ]]; then
    ssh_args+=(-i "$identity" -o IdentitiesOnly=yes)
fi

# Only fixed paths and validated local flags are used in remote shell commands.
remote_common='set -eu
patch=/mnt/us/koreader/patches/2-tablet-rotation.lua
state=/tmp/koreader-rotation
if [ ! -d /mnt/us/koreader ]; then
    printf "KOReader installation not found at /mnt/us/koreader.\n" >&2
    exit 1
fi
'

case "$action" in
    install)
        remote_install="$remote_common"'mkdir -p "${patch%/*}"
tmp=$(mktemp "${patch%/*}/.tablet-rotation.XXXXXX")
trap '\''rm -f "$tmp"'\'' EXIT
trap '\''exit 1'\'' HUP INT TERM
cat > "$tmp"
if [ -e "$patch" ] || [ -L "$patch" ]; then
    if [ -f "$patch" ] && cmp -s "$tmp" "$patch"; then
        printf "Already installed: %s\n" "$patch"
        exit 0
    fi
    if [ "$force" != 1 ]; then
        printf "A different patch already exists: %s\nUse --force to replace it.\n" "$patch" >&2
        exit 1
    fi
fi
if [ -d "$patch" ]; then
    printf "Refusing to replace a directory: %s\n" "$patch" >&2
    exit 1
fi
mv -f "$tmp" "$patch"
printf "Installed: %s\n" "$patch"
'
        ssh "${ssh_args[@]}" -- "$host" "force=$force
$remote_install" <<'LUA'
local Screen = require("device").screen

local function publishRotation()
    local mode = Screen:getRotationMode()

    if type(mode) ~= "number" then
        return
    end

    local file = io.open("/tmp/koreader-rotation", "w")
    if file then
        file:write(tostring(mode * 90), "\n")
        file:close()
    end
end

local original = Screen.setRotationMode

function Screen:setRotationMode(...)
    local result = original(self, ...)
    publishRotation()
    return result
end

publishRotation()
LUA
        printf 'Restart KOReader, then restart its SSH server to load the patch.\n'
        ;;
    status)
        ssh "${ssh_args[@]}" -- "$host" "$remote_common"'
if [ -f "$patch" ]; then
    printf "Patch installed: %s\n" "$patch"
else
    printf "Patch not installed: %s\n" "$patch"
fi
if [ -f "$state" ]; then
    printf "Last published angle (degrees): "
    cat "$state"
else
    printf "No orientation has been published yet.\n"
fi
' </dev/null
        ;;
    remove)
        ssh "${ssh_args[@]}" -- "$host" "$remote_common"'
rm -f "$patch" "$state"
printf "Removed patch and orientation file (if present).\n"
' </dev/null
        printf 'Restart KOReader to unload the patch. Until then it may recreate the orientation file.\n'
        ;;
esac
