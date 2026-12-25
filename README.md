# notplayonclouddownloader

A headless Dockerized Python reimplementation of the PlayOn Cloud Downloader. This runs the same protocol, config file, and log format inside a small Linux container so you can leave it running on a server or NAS.

## Setup

There is no login flow in the container—you authenticate once with the official PlayOn Cloud Downloader on Windows or macOS, then copy your `token` and `poc-downloader.cfg` files into the folder you mount at `/appdata`:

- **Windows:** `%LOCALAPPDATA%\PlayOn\PlayOn Cloud Downloader\`
- **macOS:** `~/Library/Application Support/PlayOn Cloud Downloader/`

Both files are required. Recordings will be saved into `/videos`.

## Running

Sample configs live in [`docker/`](docker/):

- [`docker/docker-compose.yml`](docker/docker-compose.yml)
- [`docker/run.sh`](docker/run.sh)

With Docker Compose:

```bash
docker compose pull
docker compose up -d
```

Or interactively with `run.sh`:

```bash
chmod +x run.sh
./run.sh          # runs continuously (polls every 5 minutes)
./run.sh --once   # single pass and exit
```

## Configuration

Download scheduling and history work the same way as the official app via `poc-downloader.cfg` in `/appdata`:

```ini
startHour=2
endHour=7
downloadsEnabled=true
blockSleep=false
rids=
```

PlayOn's defaults download between 2am and 7am local time. Set `startHour=0` and `endHour=24` if you want it running 24/7 (overnight ranges like `22` to `6` work too). Changes to `poc-downloader.cfg` are picked up automatically on the next poll—no container restart needed.

Remember to set `TZ` in your container environment so the download window and log timestamps match your local time instead of UTC.

| Env Var | Default | Notes |
| :--- | :--- | :--- |
| `TZ` | `UTC` | Timezone for `startHour`/`endHour` and `poc-downloader.log` |
| `APPDATA_DIR` | `/appdata` | Location of `token`, `poc-downloader.cfg`, and `poc-downloader.log` |
| `VIDEOS_DIR` | `/videos` | Download destination |

## Notes

- If your `token` is rejected on login, `/appdata/token` will be removed—copy a fresh one over from Windows/macOS and it will pick back up on the next cycle.
- Images are built for `linux/amd64` and `linux/arm64` via GitHub Actions and published to `ghcr.io/scheblein/notplayonclouddownloader`.

## Local Tests

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
```
