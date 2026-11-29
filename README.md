# Kindle Scribe tablet

This is genuinely slop resulting of me screaming at multiple LLMs. I am sure it can be improved a lot. It is a buggy mess right now.
Any contributions are welcome.

Roadmap:
- [ ] fix buttons on tablet
- [ ] add support for eraser events

The way this works:
1. reads via ssh data from kindle's pen input
2. transforms that input into events

Tested on MacOS at the moment

How to use:
1. Launch ssh server in Koreader
2. `./deploy.sh kindle-ip`
3. `source .venv/bin/activate`
4. `kindle-tablet --host kindle-ip`

## Desktop GUI (macOS & Windows)

A graphical app is available so you don't have to use the command line.
It provides a window with Start / Stop controls, connection settings, and a live log.

### Run without building (any platform)

```bash
pip install -e ".[all]"   # installs dependencies + optional system-tray support
kindle-tablet-ui           # launch the GUI
```

Or directly:

```bash
python -m kindle_tablet.gui
```

### KOReader rotation publisher

With KOReader's SSH server running, enter its SSH connection settings in the
GUI while disconnected. Click **Install rotation patch** or **Remove rotation
patch** in the Connection section. Restart KOReader and start its SSH server
again after either operation. Installation is idempotent and refuses to
replace differing content at the patch path; removal requires confirmation.

These buttons use a short-lived SSH connection and require the Kindle's
verified host key in your OpenSSH `~/.ssh/known_hosts` file (connect with
OpenSSH and verify the fingerprint first). They use the same credentials as
the GUI's drawing connection. No shell installer or native Kindle binaries
are required. The patch publishes the logical angle to
`/tmp/koreader-rotation`. Connect in SSH mode with **Clear Kindle screen**
unchecked to follow KOReader's current orientation automatically. All four
angles are supported, with the KOReader angle reversed to match the native
coordinate convention. Drawing remains aspect-ratio preserving and centered
in the configured screen region. Initial orientation is read before pen
streaming; subsequent changes are checked once per second on the same SSH
connection. Lift the pen before rotating to avoid a discontinuous stroke.

The orientation source is chosen when connecting. If the KOReader patch or
its state file is absent, the original `/tmp/tablet-rotation` source is used.
Native tablet-ui takes precedence when its process is detected, when legacy
clear-screen mode is requested, or when TCP mode is selected. The KOReader
screen patch described below keeps KOReader rotation available during drawing. Reconnect after changing
which publisher you use. A stale KOReader state file can persist until reboot
or patch removal; if using another UI, prefer native tablet mode. Physical
rotation direction should be verified on the device.

### KOReader blank drawing screen

Install **Install screen patch** (or use **Remove screen patch**) in the same
Connection section, independently of the rotation publisher. Restart KOReader
and its SSH server after installing or removing either patch. With the screen
patch installed, connect in SSH mode with **Clear Kindle screen on connect**
checked (the checkbox still selects the KOReader overlay when available). The native KUAL tablet extension, if deployed, still takes precedence.
Without the screen patch, the original firmware-based fallback remains.

The screen patch (`2-tablet-screen.lua`) displays a full-screen modal within
KOReader. It consumes local gestures and ordinary key events, but does not
exclusively grab the Linux digitizer. The desktop still streams its raw events.
No Amazon framework or Pillow services are stopped or restarted on this path.
If the rotation publisher is also installed, the desktop follows its live angle.
Lift the pen before rotating to avoid a discontinuous stroke.

Disconnect removes the session's screen request and waits for KOReader to
acknowledge closing the modal. KOReader schedules a full redraw of the prior
interface. The desktop renews a 30-second lease every five seconds over SSH;
each KOReader launch publishes a fresh random instance ID, and requests for
previous instances are never accepted. Lease deadlines use device uptime,
not the wall clock. If the connection is lost, the overlay expires when KOReader is next awake
and processing its scheduled tasks. A failed acknowledgement ends the session
rather than falling back to stopping Amazon services. This is a single-host
session protocol, not a multi-client arbitration service. For manual recovery
while SSH is accessible, remove `/tmp/koreader-tablet-screen-request`. The next
heartbeat will fail and KOReader will close the overlay. Device suspension or
an unresponsive KOReader may delay restoration. The native hardware behavior
and E Ink redraw still require physical validation.


### macOS — build a `.app` bundle

**Prerequisites:** Python 3.9+, Xcode command-line tools (`xcode-select --install`)

```bash
bash packaging/macos/build.sh
```

Output: `dist/Kindle Tablet.app` — double-click to launch, or drag to `/Applications`.

> **First launch blocked by Gatekeeper?**  Right-click → Open → Open, or run:
> ```bash
> xattr -dr com.apple.quarantine "dist/Kindle Tablet.app"
> ```

Optional — wrap in a DMG for distribution:

```bash
brew install create-dmg
create-dmg \
  --volname "Kindle Tablet" \
  --window-size 540 380 \
  --icon "Kindle Tablet.app" 160 190 \
  --app-drop-link 380 190 \
  "dist/Kindle Tablet.dmg" \
  "dist/Kindle Tablet.app"
```

### Windows — build a `.exe`

**Prerequisites:** Python 3.9+ (from python.org), pip

```bat
packaging\windows\build.bat
```

Output: `dist\KindleTablet\KindleTablet.exe` — the whole folder must be kept together.
To make a portable ZIP:

```powershell
Compress-Archive dist\KindleTablet dist\KindleTablet.zip
```

> Requires [vmulti-bin](https://github.com/X9VoiD/vmulti-bin) for pen input injection.

## On windows (CLI):
Requires [vmulti-bin](https://github.com/X9VoiD/vmulti-bin) to be installed(gotta check if possible without it).

## Building notes (Kindle firmware):
```
make docker-image
docker build --target toolchain -t kindle-toolchain .
docker run --privileged --name sdk-builder -u builder kindle-toolchain /bin/sh -c "cd ~/kindle-sdk && ./gen-sdk.sh kindlehf"
docker commit sdk-builder kindle-sdk-final
```
