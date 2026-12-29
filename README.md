# PeriPage A6 Bridge

Emulates a network (IPP + mDNS) printer and forwards print jobs to a PeriPage A6
thermal printer over USB. Includes a small PySide6 desktop UI for the thermal
settings (density, feed, label mode, dithering, brightness/contrast, test page).
This was created with the help of [Freecode](https://freecode.sh/?ref=Fj2pvvMouVz4)

## Requirements

- Python 3.10+
- Pillow, pyusb, PySide6, poppler-utils (`pdftoppm`)

```bash
python3 -m pip install -r requirements.txt
```

## Desktop UI (recommended)

```bash
python3 peripage_ui.py
# or
python3 peripage_bridge.py --ui
```

The UI runs the IPP/mDNS server in-process, shows the connected USB printer
(model, VID:PID, bus/address, serial) and the active thermal settings. Settings
are saved automatically to `~/.config/peripage-bridge/config.json`. Useful
flags: `--backend`, `--port`, `--config`, `--no-mdns`, `--dry-run FILE`.

## Direct print web UI

While the bridge/server is running, open the bridge's HTTP address in a browser:

```text
http://<host>:8631/
```

It shows the connected printer and its active settings, and lets you print
directly without CUPS: drop an image/SVG/PDF/text file (with copies), compose
text labels with a live preview (font size, bold, border, invert, center), edit
the thermal settings, print a test page, feed a custom distance (0–300 mm) or
reset the USB printer.
The same API is available as JSON endpoints (`/api/status`, `/api/settings`,
`/api/print`, `/api/test`, `/api/feed`, `/api/reset`).

SVG is rendered to raster via cairosvg, rsvg-convert, Inkscape or ImageMagick
(whichever is installed, rendered at 2× printer width and flattened on white).

## Headless server

```bash
python3 peripage_bridge.py --backend usb
```

Add it in CUPS (replace the IP shown in the UI/log):

```bash
lpadmin -p PeriPage_A6 -E -v ipp://<host>:8631/ipp/print -m everywhere
```

If your CUPS installation's `universal` filter crashes on IPP Everywhere queues
(a known CUPS packaging issue on some distros), use a raw queue instead:

```bash
lpadmin -p PeriPage_A6 -E -v ipp://<host>:8631/ipp/print -m raw
```

The bridge itself renders PDF, SVG, images, PWG raster, URF and plain text to
the 384-dot / 203 dpi thermal head.

## Paper feed

- **Feed after every print**: toggle in the thermal settings; when disabled the
  trailing `ESC J` feed is omitted from print jobs. The after-print distance is
  0–300 mm (long feeds are chained in 255-dot `ESC J` commands).
- **Manual feed**: the "Feed paper" action uses its own persisted distance
  (0–300 mm, default 10 mm) and always feeds, even when automatic feed is off.
  It is available in the web UI, the PySide UI and `POST /api/feed {"mm": 25}`.

## USB lockups

Every job starts with `10 FF FE 01` + `1B 40` + 12 zero bytes and ends with the
end marker `10 FF FE 45` (matching the vendor Windows driver); after printing
and the optional `ESC J` feed, the printer replies `0xAA` on the status
endpoint when it is idle again.

The A6 wedges if a new job's start command reaches it while the previous job is
still printing or feeding (the start command resets density and stops the paper
motor). Two measures prevent that:

- Raster data is paced at ~1 KB per 40 ms (~25 KB/s), close to what the head can
  consume, instead of being pushed at full USB speed.
- The bridge waits for the printer to finish (the `0xAA` end-of-job reply, or
  an estimated print time if the firmware does not report it) before the next
  job may start and before the job is marked complete.

The device is opened without re-sending USB `SET_CONFIGURATION`: doing that on
every job makes the A6 silently ignore all following commands until the port is
reset or power-cycled (the actual cause of the "locks up after feed/print"
behaviour). `SET_CONFIGURATION` is only sent when the device has no active
configuration yet.

If a USB write fails, the bridge clears the endpoint halt and attempts a USB
port reset automatically so the printer re-enumerates for the next job. You can
also trigger a reset manually with the **Reset USB** button (web UI, PySide UI,
or `POST /api/reset`); this requires the `usb` backend. If a USB reset does
not help, replug the printer's USB cable or power-cycle it.

## Notes

- Protocol: 384 dots, 203 dpi, USB VID `0x09c5` PID `0x0200`, bulk OUT `0x02`.
- Test without hardware: `python3 peripage_ui.py --dry-run /tmp/out.bin --no-mdns`
  (or `python3 peripage_bridge.py --dry-run /tmp/out.bin`).
- `--info` lists detected USB printer devices.
- `windowsDriver/` is reference material and is excluded via `.gitignore`.
