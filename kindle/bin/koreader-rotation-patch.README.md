# KOReader Rotation Patch

`koreader-rotation-patch.sh` installs a small Lua user patch on a Kindle running KOReader. It exposes KOReader's current logical screen orientation as a plain-text file over SSH, including when KOReader rotates its screen in software without changing the Linux framebuffer rotation value.

The script embeds the Lua source and transfers it over SSH. No separate Lua download, compiler, Kindle firmware modification, or desktop application rebuild is required.

## Requirements

- A jailbroken Kindle with KOReader installed at `/mnt/us/koreader` and support for `2-` user patches.
- KOReader running with its SSH server enabled (normally port `2222`).
- A computer with Bash and an OpenSSH client (`ssh`), such as macOS or Linux.
- Working SSH authentication and permission to write to the KOReader patches directory and `/tmp` on the Kindle.

The embedded Lua patch was manually verified on a first-generation Kindle Scribe running firmware 5.16.6.1. Compatibility with other KOReader releases and devices has not been established. This installer is intended for the standard Kindle KOReader installation path.

## Install

Save the shell script locally, then make it executable:

```sh
chmod +x koreader-rotation-patch.sh
```

Start KOReader's SSH server on the Kindle, then run the installer from your computer, substituting the Kindle's IP address:

```sh
./koreader-rotation-patch.sh 192.168.1.8
```

For SSH key authentication, specify your private key:

```sh
./koreader-rotation-patch.sh -i ~/.ssh/kindle_scribe 192.168.1.8
```

Once installation succeeds, completely exit and reopen KOReader so it loads the user patch. Start its SSH server again. Merely restarting the SSH server does not reload Lua user patches.

## Check orientation

```sh
./koreader-rotation-patch.sh --status 192.168.1.8
```

Example output after restarting KOReader:

```text
Patch installed: /mnt/us/koreader/patches/2-tablet-rotation.lua
Last published angle (degrees): 270
```

Rotate the screen using KOReader, then run the command again. The published number should change immediately. You can also query the file directly:

```sh
ssh -p 2222 root@192.168.1.8 'cat /tmp/koreader-rotation'
```

Add `-i ~/.ssh/kindle_scribe` to either command if a specific private key is needed.

## Options

```text
Usage: koreader-rotation-patch.sh [OPTIONS] HOST
```

`HOST` is the Kindle's IP address, hostname, or SSH host alias. Options can appear before or after the host. Options that take values use a separate argument.

| Short | Long | Description |
| --- | --- | --- |
| `-p PORT` | `--port PORT` | SSH port; defaults to `2222`. |
| `-u USER` | `--user USER` | SSH username; defaults to `root`. |
| `-i FILE` | `--identity FILE` | Local SSH private key. If omitted, OpenSSH uses its usual authentication configuration. |
| `-f` | `--force` | Replace a different existing patch at the installation path. Install only. |
| `-s` | `--status` | Report patch presence and the last published angle without changing remote files. |
| `-r` | `--remove` | Remove the named patch and its output file, if present. |
| `-h` | `--help` | Display usage and exit. No SSH connection is made. |
| `--` | | End option parsing. |

The default action is installation. `--status` and `--remove` cannot be combined. Running the installer again with identical content leaves the existing patch unchanged. If different content is present at the installation path, the installer refuses to replace it unless `--force` is supplied.

For example, using a nonstandard SSH port:

```sh
./koreader-rotation-patch.sh --port 2223 --user root 192.168.1.8
```

## Remove

```sh
./koreader-rotation-patch.sh --remove 192.168.1.8
```

This removes the file at the installation path and the last published orientation file. Restart KOReader to unload the in-memory hook. Until then, a subsequent rotation may recreate the output file. If necessary, run removal once more after the restart to clear that stale file. Removal is safe to repeat, but will delete any custom patch occupying this exact filename, so back up custom edits first.

## File interface

| Path on the Kindle | Purpose |
| --- | --- |
| `/mnt/us/koreader/patches/2-tablet-rotation.lua` | Installed KOReader user patch; loaded at startup. |
| `/tmp/koreader-rotation` | Latest logical orientation as an integer in degrees followed by a newline. |

The patch wraps KOReader's existing `Screen:setRotationMode()` method, lets the original method perform the rotation, then reads `Screen:getRotationMode()` and publishes the result multiplied by 90. It also publishes once when loaded. It does not run a polling loop or launch a background process.

The expected values are `0`, `90`, `180`, and `270`. On the reference device, `0` and `270` were verified for portrait and one landscape orientation. The other angles have not yet been verified on that device.

This interface exposes KOReader's **logical display orientation**, not accelerometer data or the Linux framebuffer's rotation. The output is a snapshot, not an event log. It may be missing before the patch is loaded, temporarily empty during an update, or stale after KOReader exits. A consumer should accept only valid values and handle missing or invalid content gracefully.

### Integration with Kindle Tablet

The existing Kindle Tablet desktop application monitors `/tmp/tablet-rotation`, which is a different file and protocol. This patch intentionally publishes to `/tmp/koreader-rotation` instead. It does not alter the existing rotation protocol, rotate desktop pen coordinates by itself, or modify the desktop application. A future integration can consume this independent orientation source and convert KOReader's angle to the desktop calibration convention.

## Security

Use public-key authentication and disable KOReader's passwordless access. The installer does not change SSH authentication settings or store credentials. OpenSSH verifies the server host key using `StrictHostKeyChecking=ask`; verify the fingerprint before accepting a new host. Do not ignore an unexpected host-key change. A password or private-key passphrase, if requested, is entered through OpenSSH, not passed as a script argument.

The script requires write access only to the patch directory and its temporary output file; the Lua code does not edit Amazon firmware or KOReader's source code.

## Troubleshooting

- **Connection refused or timeout:** Make sure KOReader's SSH server is running, the IP and port are correct, and the Kindle is reachable.
- **Authentication failed:** Check the SSH username and authorized key. Test the connection with OpenSSH directly.
- **KOReader installation not found:** This script expects `/mnt/us/koreader`; verify that the SSH server belongs to the intended Kindle and that KOReader is installed there.
- **A different patch already exists:** Inspect or back up the existing file before using `--force`.
- **Patch installed but no orientation published:** Fully restart KOReader and its SSH server, check that user patches are enabled, and inspect KOReader's logs for Lua errors.
- **Orientation remains unchanged:** Rotate KOReader's displayed screen, not just the physical device. Verify that the patch is loaded and that the output changes with the display.
- **Drawing still uses portrait mode:** Expected until the desktop application's orientation handling is integrated with this file.
