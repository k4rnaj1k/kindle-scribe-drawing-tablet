"""Install/remove the standalone KOReader orientation publisher over SSH."""
from __future__ import annotations

import paramiko

from .config import KindleConfig
from .connector import ssh_connect_kwargs

PATCH_PATH = "/mnt/us/koreader/patches/2-tablet-rotation.lua"
STATE_PATH = "/tmp/koreader-rotation"
LUA_SOURCE = r'''local Screen = require("device").screen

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
'''

_COMMON = f"""set -eu
patch={PATCH_PATH}
state={STATE_PATH}
if [ ! -d /mnt/us/koreader ]; then
    echo "KOReader installation not found at /mnt/us/koreader." >&2
    exit 1
fi
"""

_INSTALL = _COMMON + """mkdir -p "${patch%/*}"
tmp=$(mktemp "${patch%/*}/.tablet-rotation.XXXXXX")
trap 'rm -f "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
cat > "$tmp" <<'LUA'
""" + LUA_SOURCE + """LUA
if [ -e "$patch" ] || [ -L "$patch" ]; then
    if [ -f "$patch" ] && cmp -s "$tmp" "$patch"; then
        echo "Rotation patch already installed."
        exit 0
    fi
    echo "A different patch already exists at $patch. Refusing to overwrite it." >&2
    exit 1
fi
mv -f "$tmp" "$patch"
echo "Rotation patch installed."
"""

_REMOVE = _COMMON + """rm -f "$patch" "$state"
echo "Rotation patch removed (if present)."
"""


def change_rotation_patch(kindle: KindleConfig, install: bool) -> str:
    return _change_patch(kindle, install, _INSTALL, _REMOVE, "Rotation")


def _change_patch(kindle: KindleConfig, install: bool, install_command: str,
                  remove_command: str, label: str) -> str:
    """One short-lived SSH command; never start or stop a drawing session.

    Like the standalone OpenSSH installer, require a known, trusted host key.
    A verified OpenSSH connection can populate ~/.ssh/known_hosts first.
    """
    if not kindle.host or not kindle.username or not 1 <= kindle.port <= 65535:
        raise ValueError("Enter a Kindle host, username and valid SSH port.")
    client = paramiko.SSHClient()
    try:
        client.load_system_host_keys()
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        kwargs = ssh_connect_kwargs(kindle)
        kwargs.update(banner_timeout=10, auth_timeout=10, channel_timeout=10)
        client.connect(**kwargs)
        transport = client.get_transport()
        if transport is None:
            raise RuntimeError("SSH transport is not connected.")
        with transport.open_session(timeout=10) as channel:
            channel.settimeout(10)
            channel.set_combine_stderr(True)
            channel.exec_command(install_command if install else remove_command)
            # The fixed commands have tiny output. Drain it before collecting
            # exit status, so stderr and SSH flow control cannot deadlock us.
            with channel.makefile("rb") as output:
                message = output.read().decode("utf-8", errors="replace").strip()
            status = channel.recv_exit_status()
            if status != 0:
                raise RuntimeError(message or f"Remote command failed (exit {status}).")
            return message or f"{label} patch {'installed' if install else 'removed'}."
    finally:
        client.close()
