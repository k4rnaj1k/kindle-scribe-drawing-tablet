"""KOReader-owned blank surface. Separate from the orientation publisher."""
from __future__ import annotations

import re
import time
import uuid

from .koreader_patch import _change_patch
from .config import KindleConfig

PATCH_PATH = "/mnt/us/koreader/patches/2-tablet-screen.lua"
REQUEST_PATH = "/tmp/koreader-tablet-screen-request"
ACK_PATH = "/tmp/koreader-tablet-screen-active"
READY_PATH = "/tmp/koreader-tablet-screen-ready"
LEASE_SECONDS = 30
RENEW_SECONDS = 5
COMMAND_TIMEOUT = 10

# Poll on KOReader's existing UI thread. A modal consumes local gestures;
# it never exclusively grabs an evdev device or stops firmware services.
LUA_SOURCE = r'''local UIManager = require("ui/uimanager")
local Widget = require("ui/widget/widget")
local Geom = require("ui/geometry")
local Screen = require("device").screen
local BB = require("ffi/blitbuffer")

local patch = "/mnt/us/koreader/patches/2-tablet-screen.lua"
local request = "/tmp/koreader-tablet-screen-request"
local ack = "/tmp/koreader-tablet-screen-active"
local ready = "/tmp/koreader-tablet-screen-ready"
local overlay, token, generation, retired
local Blank = Widget:extend{modal = true, covers_fullscreen = true}

function Blank:paintTo(bb, x, y)
    bb:paintRect(x, y, Screen:getWidth(), Screen:getHeight(), BB.COLOR_WHITE)
end
function Blank:onGesture() return true end
function Blank:onKeyPress() return true end
function Blank:onKeyRelease() return true end
function Blank:onKeyRepeat() return true end

local function read(path)
    local f = io.open(path, "r")
    if not f then return nil end
    local value = f:read("*l")
    f:close()
    return value
end

local function closeOverlay()
    if overlay then
        retired = token
        UIManager:close(overlay, "full")
        overlay, token = nil, nil
    end
    os.remove(ack)
end

local function write(path, value)
    local f = io.open(path, "w")
    if not f then return false end
    local ok = f:write(value, "\n")
    local closed = f:close()
    return ok and closed
end

local function update()
    -- Uninstallation is also a request to restore the reader.
    local installed = io.open(patch, "r")
    if not installed then closeOverlay(); os.remove(ready); return false end
    installed:close()
    local value = read(request) or ""
    local id, instance, expiry = value:match("^([0-9a-f]+) ([0-9a-f]+) (%d+)$")
    local now = tonumber((read("/proc/uptime") or ""):match("^(%d+)%."))
    expiry = tonumber(expiry)
    if not id or #id ~= 32 or instance ~= generation or id == retired
            or not now or not expiry or expiry <= now or expiry > now + 30 then
        closeOverlay()
    else
        if overlay and not UIManager:isWidgetShown(overlay) then
            -- Never reopen a modal that KOReader closed independently.
            retired = token
            overlay, token = nil, nil
            os.remove(ack)
        elseif token ~= id or not overlay then
            closeOverlay()
            overlay = Blank:new{dimen = Geom:new{w = Screen:getWidth(), h = Screen:getHeight()}}
            UIManager:show(overlay, "full")
            token = id
            if not write(ack, token) then closeOverlay(); os.remove(ready); return false end
        elseif overlay.dimen.w ~= Screen:getWidth() or overlay.dimen.h ~= Screen:getHeight() then
            overlay.dimen = Geom:new{w = Screen:getWidth(), h = Screen:getHeight()}
            UIManager:setDirty(overlay, "full")
        end
    end
    return true
end

local function tick()
    local ok, keep_running = pcall(update)
    if not ok or not keep_running then
        -- Do not continue accepting requests after a protocol/UI error.
        os.remove(ready)
        closeOverlay()
        return
    end
    UIManager:scheduleIn(1, tick)
end

-- A fresh random generation is required on EVERY KOReader startup. Even if
-- deleting a stale request fails, that request cannot authorize this process.
-- If randomness or readiness publication fails, remain in the ordinary UI.
os.remove(ready)
os.remove(request)
os.remove(ack)
local random = io.open("/dev/urandom", "rb")
if not random then return end
local bytes = random:read(16)
random:close()
if not bytes or #bytes ~= 16 then return end
generation = bytes:gsub(".", function(c) return string.format("%02x", c:byte()) end)
if not write(ready, generation) then return end
UIManager:scheduleIn(1, tick)
'''

_COMMON = f'''set -eu
patch={PATCH_PATH}
request={REQUEST_PATH}
ack={ACK_PATH}
ready={READY_PATH}
if [ ! -d /mnt/us/koreader ]; then
    echo "KOReader installation not found." >&2; exit 1
fi
'''
_INSTALL = _COMMON + '''mkdir -p "${patch%/*}"
tmp=$(mktemp "${patch%/*}/.tablet-screen.XXXXXX")
trap 'rm -f "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
cat > "$tmp" <<'LUA'
''' + LUA_SOURCE + '''LUA
if [ -e "$patch" ] || [ -L "$patch" ]; then
    if [ -f "$patch" ] && cmp -s "$tmp" "$patch"; then
        echo "Screen patch already installed."; exit 0
    fi
    echo "A different patch already exists at $patch. Refusing to overwrite it." >&2
    exit 1
fi
mv -f "$tmp" "$patch"
echo "Screen patch installed."
'''
_REMOVE = _COMMON + '''rm -f "$patch" "$request" "$ready"
echo "Screen patch removed (if present)."
'''


def change_screen_patch(kindle: KindleConfig, install: bool) -> str:
    return _change_patch(kindle, install, _INSTALL, _REMOVE, "Screen")


def _command(token: str, action: str) -> str:
    # Tokens are generated locally, not supplied by the network or GUI.
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid screen session token")
    header = f"set -eu\nrequest={REQUEST_PATH}\nack={ACK_PATH}\nready={READY_PATH}\ntoken={token}\n"
    uptime = '''read -r uptime rest < /proc/uptime
now=${uptime%%.*}
case "$now" in ''|*[!0-9]*) exit 1;; esac
'''
    read_generation = '''generation=$(cat "$ready" 2>/dev/null) || {
    echo "KOReader screen patch is not ready. Restart KOReader." >&2; exit 1;
}
case "$generation" in ''|*[!0-9a-f]*) exit 1;; esac
[ "${#generation}" -eq 32 ] || exit 1
'''
    write = f'''
tmp=$(mktemp "${{request}}.XXXXXX")
trap 'rm -f "$tmp"' EXIT
printf '%s %s %s\\n' "$token" "$generation" "$((now + {LEASE_SECONDS}))" > "$tmp"
mv -f "$tmp" "$request"
'''
    if action == "start":
        return header + read_generation + uptime + '''if [ -s "$ack" ]; then
    echo "Another KOReader screen session is active." >&2; exit 1
fi
''' + write + '''for i in 1 2 3 4 5; do
    [ "$(cat "$ack" 2>/dev/null || :)" = "$token" ] && exit 0
    sleep 1
done
echo "KOReader screen patch did not acknowledge. Restart KOReader." >&2
exit 1
'''
    if action == "renew":
        return header + read_generation + uptime + '''[ "$(cat "$ack" 2>/dev/null || :)" = "$token" ] || exit 1
read -r owner instance expiry < "$request"
[ "$owner" = "$token" ] || exit 1
[ "$instance" = "$generation" ] || exit 1
[ "$expiry" -gt "$now" ] || exit 1
''' + write
    if action == "stop":
        return header + '''if read -r owner instance expiry < "$request" 2>/dev/null && [ "$owner" = "$token" ]; then
    rm -f "$request"
fi
for i in 1 2 3 4 5; do
    [ "$(cat "$ack" 2>/dev/null || :)" != "$token" ] && exit 0
    sleep 1
done
echo "KOReader has not acknowledged screen restoration." >&2
exit 1
'''
    raise ValueError("Unknown screen command")


class ScreenLease:
    """Owned only by the desktop session controller; never by input workers."""
    def __init__(self):
        self.token = uuid.uuid4().hex

    def _run(self, ssh, action):
        transport = ssh.get_transport()
        if transport is None:
            raise RuntimeError("SSH transport is not connected")
        with transport.open_session(timeout=COMMAND_TIMEOUT) as channel:
            channel.settimeout(COMMAND_TIMEOUT)
            channel.set_combine_stderr(True)
            channel.exec_command(_command(self.token, action))
            # Fixed commands produce only a short diagnostic. Poll for exit to
            # bound the wait even if a server fails to deliver an exit status.
            deadline = time.monotonic() + COMMAND_TIMEOUT
            output = bytearray()
            while True:
                if channel.recv_ready():
                    output.extend(channel.recv(4096))
                if channel.exit_status_ready():
                    while channel.recv_ready():
                        output.extend(channel.recv(4096))
                    if channel.recv_exit_status() != 0:
                        raise RuntimeError(output.decode(errors="replace").strip() or
                                           f"KOReader screen {action} failed")
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"KOReader screen {action} timed out")
                time.sleep(0.05)

    def start(self, ssh):
        self._run(ssh, "start")

    def renew(self, ssh):
        self._run(ssh, "renew")

    def stop(self, ssh):
        self._run(ssh, "stop")
