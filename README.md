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

Root folders are stored under `app/core/uploads` by default. Change
`FILE_BROWSER_ROOT` in `app/config.py` or set the `FILE_BROWSER_ROOT`
environment variable to use another directory.

Image and first-page PDF thumbnails use Pillow and pypdfium2. First-frame video
thumbnails require the `ffmpeg` executable to be available on `PATH`. Generated
thumbnails are created after upload, reused until the source changes, and stored
in `.cache/file_browser_thumbnails`.

Generate a session secret with
`python -c "import secrets; print(secrets.token_urlsafe(48))"`.
`FILE_BROWSER_SESSION_SECRET` signs browser sessions and must remain stable
across restarts and server workers. Restart the server after changing either
environment value. When entering the admin passcode in the browser, enter the
value only, without `.env` quote marks. Root passcode hashes are stored in the
hidden `.file-browser-passcode` file inside each root folder, and that file is
excluded from listings, downloads, uploads, and file operations. Existing
hashes are migrated from `.cache/file_browser.sqlite3` on the first request;
the legacy database is removed after migration. Incorrect passcodes block
further attempts from the same client IP with an uncapped exponential delay
(10, 20, 40 seconds, and so on). Lockout state is held in memory and resets
when the server restarts; entering a correct passcode resets that IP's delay.
Only root directories that exist on disk and contain a passcode hash appear on
the landing page. Anyone can view root-folder names there. Direct file URLs
are intentionally not passcode-protected, so anyone who knows a file URL can
download it. Users who unlock a root folder can create subfolders within it.
Access remains active while navigating or refreshing; use **Lock folder** to
lock the current root, or return to **My Drive** to lock all roots in the
browser session. Download, rename, and delete controls for files and subfolders
are shown only inside an unlocked root. Folders and multiple selections are
downloaded as individual files, not as an archive; browsers may ask permission
for multiple downloads, and folder structure is not preserved. Selected items
can also be deleted; all selected folders must be empty before a bulk delete
can proceed. Root folders can be renamed or deleted from Home after entering
their own or the admin passcode; only empty root folders can be deleted.
Uploads use sequential 8 MiB chunks, so individual files can exceed the
per-request body-size limit imposed by services such as Cloudflare. There is no
configured total upload-size limit; available disk space and the hosting
provider's connection limits still apply. Incomplete uploads are stored in a
hidden staging directory and expire after 24 hours of inactivity; expired data
is removed during subsequent upload activity.
The Home page's Settings card includes a dark-mode preference saved in the
browser's local storage and applied across file browser pages.
