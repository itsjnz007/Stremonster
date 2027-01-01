# Stremonster
Stremio web scraper addon.

Python version 3.13

## Run

Install the Python dependencies and the UI dependencies once:

```sh
pip install -r requirements.txt
cd app/ui
npm ci
cd ../..
```

Create or update a `.env` file in the repository root before starting the
server:

```env
TMDB_API_KEY=your-tmdb-api-key
TUNNEL_URL=http://localhost:8000
LOCAL_URL=http://localhost:8000

FILE_BROWSER_ADMIN_PASSCODE=choose-a-strong-admin-passcode
FILE_BROWSER_SESSION_SECRET=paste-a-generated-random-secret-here
FILE_BROWSER_ROOT=/absolute/path/to/file-browser-root
```

`TMDB_API_KEY`, `TUNNEL_URL`, and `LOCAL_URL` are used by the application.
Set `TUNNEL_URL` to the public URL when exposing the server through a tunnel,
and set `LOCAL_URL` to the URL used for local access. The file browser values
are required to create protected folders and maintain browser sessions.
`FILE_BROWSER_ROOT` is optional; if omitted, it defaults to
`app/.uploads`.

Optional Whisper configuration can also be added:

```env
WHISPER_CPP_DIR=/absolute/path/to/whisper.cpp
WHISPER_CPP_BIN=/absolute/path/to/whisper-cli
WHISPER_CPP_MODEL=/absolute/path/to/model.bin
```

If a `.env` file already exists, update the values in that file rather than
creating a duplicate. `.env` is ignored by Git. Restart the server after
changing environment values.

Then start Stremonster:

```sh
python run.py
```

Starting `run.py` builds the UI and serves it at `http://localhost:8000/`. The
existing Stremio addon and streaming endpoints remain available on the same
server.

## File browser

The file browser at `/files/` lists root folders and lets an administrator
create protected folders. Set these values in `.env` before using it:

```env
FILE_BROWSER_ADMIN_PASSCODE=choose-a-strong-admin-passcode
FILE_BROWSER_SESSION_SECRET=paste-a-generated-random-secret-here
```

On mobile, file browser navigation moves to a horizontally scrollable bottom
bar. The file browser can also be installed as a portrait-mode PWA from the
browser's install or add-to-home-screen option.

Root folders are stored under `app/.uploads` by default. Change
`FILE_BROWSER_ROOT` in `app/config.py` or set the `FILE_BROWSER_ROOT`
environment variable to use another directory.

Image and first-page PDF thumbnails use Pillow and pypdfium2. First-frame video
thumbnails require the `ffmpeg` executable to be available on `PATH`. Generated
thumbnails are created after upload, reused until the source changes, and stored
in `.cache/file_browser_thumbnails`.
