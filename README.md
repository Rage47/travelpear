# TravelPear

TravelPear is a small local web app for spoofing GPS location on iOS devices using [`pymobiledevice3`](https://github.com/doronz88/pymobiledevice3).

It provides a browser-based map UI (Leaflet + OpenStreetMap) for:
- connecting to a detected iOS device (USB / network)
- teleporting the device location to a selected point
- nudging location with a joystick / WASD controls
- adding GPS jitter
- building and playing back routes (including GPX import)
- saving bookmarks, recents, and routes locally

## Requirements

- Python 3.10+
- An iOS device with Developer Mode enabled
- `pymobiledevice3` dependencies for your platform (e.g. usbmuxd/libimobiledevice stack as required by your OS)

## Install

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## Run

```bash
python src/main.py
```

Then open `http://127.0.0.1:54321` (the app will open a browser by default).

### CLI options

```bash
python src/main.py --help
```

Supported options:
- `--no-browser` — do not open a browser automatically
- `--port PORT` — listen on a specific port
- `--wifihost HOST` — connect to a device over Wi-Fi by host
- `--udid UDID` — target a specific device UDID

## Notes

- Local state (bookmarks/recents/routes) is stored in `~/.travelpear/state.json`.
- For iOS 17+, TravelPear uses an RSD tunnel via `pymobiledevice3`.
- Use responsibly and only on devices you own/have permission to test.

## License

MIT. See [LICENSE](LICENSE).

<!-- NETWORK:START -->
---

### Part of the [funkaey.com Project Network](https://www.funkaey.com/projects)

[TravelPear](https://github.com/Rage47/travelpear) · [FlipEye](https://flipeye.vercel.app) · [Nature's Pen](https://www.naturespen.com) · [NaturesPen DACH Lint](https://www.naturespen.com/ci-compliance) · [ChangePoints](https://cpweb-ebon.vercel.app) · [Chompy](https://chompy.de) · [WeeklyMark](https://store.funkaey.com)
<!-- NETWORK:END -->
