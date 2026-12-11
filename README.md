# strata-overlay

An always-on-top desktop overlay for the **Strata** local model server
(qwen4-35B-A3B on this machine, `http://127.0.0.1:8080`) — think of it as an
Alt+Z HUD for your LLM: model state, decode speed, GPU load/temp/power,
context fill, all in a small card that floats above your desktop.

![screenshot](docs/screenshot.png)

## What it shows

One poll of Strata's `/metrics` endpoint (override the host with the
`STRATA_URL` env var) drives everything:

**Default view**
- model loaded + state pill (idle / reading / decompressing / decoding / queued / error)
- live decode tok/s (falls back to the last request's rate when idle)
- decode average (session-wide: output tokens ÷ decode ms)
- GPU load % with a **live line graph** (from `history.gpu_util`)
- GPU temp
- context fill as a **donut gauge** + used/max tokens (+ KV resident)
- power in watts (limit in the key line)

**Optional elements** (gear-button settings pane, all off by default, persisted):
phase/queue detail, prefill tok/s, VRAM, CPU load, system RAM, KV cache ·
experts in VRAM, last-request line, tok/s sparkline, PCIe gen/width.

Prefill follows the portal's formula: live rate while busy, else run average
from `totals`, else last request — `(prompt_tokens − reused) / (prompt_ms/1000)`,
which is the honest number when a conversation cache absorbs most of the prompt.

If the server is down the card goes **OFFLINE** and keeps retrying
(0.7 s poll while a request is in flight, 2 s idle).

## Requirements

- GNOME on Wayland (tested on Fedora 45 / GNOME 51, Bazzite)
- `python3` with PyGObject (GTK 3) and `cairo` — stock on Fedora/Bazzite
  (`python3-gi`, `python3-cairo`)
- A running Strata server exposing `/metrics` (or point `STRATA_URL` elsewhere)

## Install

```bash
git clone <this repo> ~/strata-overlay
cd ~/strata-overlay
bash install-hotkey.sh   # registers Alt+Z as a GNOME custom shortcut
```

Press **Alt+Z** anywhere to show/hide the overlay (first press starts it;
later presses toggle instantly). Or run `./toggle` directly.

## Usage

- **Alt+Z** or `./toggle` — show / hide
- **⚙ gear** — settings pane (optional elements, saved to
  `~/.config/strata-overlay/config.json`)
- **drag** — move the card; the position is saved to `config.json` and restored
  on next start (stale/off-screen coordinates fall back to top-right)
- **Esc** — hide
- The window is skip-taskbar/skip-pager and not resizable.

## How the overlay works (the interesting bit)

GNOME Wayland has no layer-shell or always-on-top protocol for normal apps,
so a naive overlay either sits behind everything or steals focus. This one
forces `GDK_BACKEND=x11` (*before* the gi import — GDK fixes the backend at
import time) so the window runs under XWayland and can set EWMH
`_NET_WM_STATE_ABOVE` = real always-on-top. Verified via
`xprop _NET_WM_STATE` on the managed window.

Known limits: no app can draw over a **fullscreen game** on GNOME Wayland
(that's MangoHud/gamescope territory), and the Alt+Z shortcut is dead when an
app grabs the keyboard.

## Uninstall

```bash
# drop the custom shortcut (restore your previous array; install prints it too)
gsettings set org.gnome.settings-daemon.plugins.media-keys custom-keybindings "[]"
# stop the overlay
printf 'quit\n' | python3 -c 'import socket,sys; s=socket.socket(socket.AF_UNIX); s.connect("'"$HOME"'/.local/state/strata-overlay/ctl.sock"); s.sendall(sys.stdin.read().encode())'
# then remove the clone and ~/.config/strata-overlay
```

## License

MIT — see [LICENSE](LICENSE).