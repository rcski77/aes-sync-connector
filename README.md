# AES Sync Connector

Bridges AES Scheduler (EventScheduler.exe) to a live tournament director dashboard by connecting to its real-time sync protocol on port 17471. Delivers score updates in ~2 seconds instead of the 3-minute polling interval.

## How It Works

```
EventScheduler.exe (port 17471)
        │
        ▼
  Relay Sync.exe           ← Python — handles encrypted AES protocol
        │ subprocess
        ▼
  AESBridge.exe            ← C# — deserializes proprietary binary format
        │
        ├── score entered → POST /api/ingest/delta    (immediate)
        └── on connect / every 3 min → POST /api/ingest/snapshot
```

On connect, AES pushes a full tournament snapshot. Every subsequent score entry fires a delta within ~2 seconds. The monitor reconnects automatically if the connection drops.

## Requirements

- Windows (runs alongside AES Scheduler on the tournament laptop)
- Python 3.9+ on PATH
- .NET Framework 4.8 (pre-installed on Windows 10/11)
- AES Scheduler (EventScheduler.exe) — required at build time

## Build

```bat
build.bat
```

Builds everything in one step:
1. Compiles `AESBridge.exe` (.NET 4.8)
2. Bundles `Relay Sync.exe` with PyInstaller
3. Assembles `dist\Relay Sync\` with the layout below

Each build puts the template at `dist\Relay Sync\app\aes_config.ini.example`, never as a live config. Before deploying, add your real config next to `Relay Sync.exe`: `aes_config.ini`, or the `connector-config-<eventId>.ini` downloaded from the dashboard.

> **Note:** Requires Python 3.9+ and .NET SDK on PATH. `build.bat` will look for `dotnet` on PATH first, then fall back to `C:\Program Files\dotnet\dotnet.exe`.

## Release

Every push to `main` runs `.github/workflows/release.yml` on a GitHub-hosted Windows runner: it builds
the same files as `build.bat` and publishes `aes-sync-connector.zip` as a GitHub release. The tournament
director dashboard's CI bakes the latest release into its image, and directors download it from the
event's Settings screen (director PIN required, since the zip includes `EventScheduler_Release.exe`).
They also generate the per-event key and config file there.

## Deploy

Copy the contents of `dist\` to the tournament laptop:

```
Relay Sync\
├── Relay Sync.exe
├── README.txt                ← director-facing setup steps (monitor\README.txt)
├── aes_config.ini            ← your real config (or the dashboard's connector-config-<eventId>.ini)
├── app\                      ← AESBridge.exe, EventScheduler_Release.exe, aes_config.ini.example
└── data\                     ← created at first run: scheduler_file.bin, tournament_data.json, ...
```

The release zip (`aes-sync-connector.zip`) has this same layout inside a top-level `Relay Sync\` folder, so
unzipping never scatters files. Double-click `Relay Sync.exe` to run. No Python installation required on the target machine.

## Configuration

Edit `aes_config.ini` — no rebuild needed after changes, just restart the exe.

The dashboard can generate a per-event config with its own ingest API key —
download it and drop it into the same folder as `Relay Sync.exe`. If no
`aes_config.ini` is present, the monitor will automatically pick up a
`connector-config-<eventId>.ini` file instead (fill in your AES host/port/
password and bridge exe path the first time). Keep only one config file in
the folder at a time.

```ini
[aes]
host     = 127.0.0.1        ; AES Scheduler host (127.0.0.1 if running on same machine)
port     = 17471
password = your_aes_password

[bridge]
exe = app\AESBridge.exe     ; relative to Relay Sync.exe; optional (see below)

[dashboard]
endpoint   = https://your-dashboard.com/api/ingest
ingest_key = your_api_key
timeout    = 30

; Cloudflare Access service token (optional — only needed if tunnel is Access-protected)
cf_client_id     =
cf_client_secret =
```

### Where the bridge is found

`Relay Sync.exe` logs which one it used at startup. In order: the `[bridge] exe` setting (relative to the exe
folder), `app\AESBridge.exe`, `AESBridge.exe` next to the exe (an old flat folder), then the dev build path
(`..\bridge\bin\Release\net48\AESBridge.exe`, when run from source). So an old flat folder, and an old
downloaded `.ini` saying `exe = AESBridge.exe` inside the new layout, both keep working.

Working files go to `data\` (created on start). Old flat folders may have these next to the exe; they are ignored.

## Cloudflare Tunnel Setup

If your dashboard is behind a Cloudflare tunnel, two settings are required in the Cloudflare dashboard:

1. **Security → Bots** — disable **Bot Fight Mode**
2. **Security → WAF → Custom Rules** — add a rule:
   - Match: `URI Path starts with /api/ingest/`
   - Action: Skip
   - Components to skip: **All managed rules** + **Browser Integrity Check**

The ingest endpoints are protected by the bearer token in `aes_config.ini`, so disabling Cloudflare bot checks on those paths is safe.

## Dashboard API

The monitor posts to two endpoints. Auth: `Authorization: Bearer <ingest_key>`.

| Endpoint | Trigger | Payload |
|---|---|---|
| `POST /api/ingest/delta` | Every score entry with set scores | Single match result (with `observedAt`, when the connector read it from AES) |
| `POST /api/ingest/snapshot` | On connect, then every 3 minutes | Full tournament state |
| `POST /api/ingest/hosting` | Every 10 seconds | Relay hosting state (no file contents); answers with the Host in Relay switch |

**Relay hosting (read-only).** With the event's Host in Relay switch on and exactly one `.vsf` of that event
next to the config file, Relay Sync runs without AES: it parses the file through the bridge (`--vsf`) and posts
snapshots from it instead of connecting to the Scheduler. Turning the switch off or removing the file goes back
to the AES sync. While hosting it also publishes to AES's results site, applies the dashboard's changes as versions,
pulls VolleyStation's finished results and runs AES's Synchronize Data (rosters and jersey numbers from AES
registration). See `monitor/CLAUDE.md`, "Relay hosting".

See `CLAUDE.md` for full payload schemas.

## Development

```
aes-sync-connector\
├── monitor\
│   ├── aes_monitor.py       ← production monitor
│   ├── aes_test.py          ← one-shot connection test
│   ├── aes_sync_probe.py    ← protocol debugger
│   └── aes_config.ini       ← local dev config (not committed)
├── bridge\
│   ├── AESBridge.cs         ← C# bridge source
│   ├── AESBridge.csproj
│   └── EventScheduler.exe   ← AES dependency (required for build)
├── build.bat                ← builds dist\
└── requirements.txt
```

Run the monitor directly during development:

```bat
cd monitor
python aes_monitor.py
```

From source, the config is read from `monitor\` and the working files go to `monitor\data\` (gitignored).

Use `aes_test.py` to verify AES connectivity before running the full monitor.
