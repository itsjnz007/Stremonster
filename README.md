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
TUNNEL_URL=http://localhost:8000 (or your domain name)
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


Then start Stremonster:

```sh
python run.py
```

Starting `run.py` builds the UI and serves it at `http://localhost:8000/`. The
existing Stremio addon and streaming endpoints remain available on the same
server.
