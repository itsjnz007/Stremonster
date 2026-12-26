import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Optional
from app.models.responses import ExternalWebResponse, Subtitle, WebResponse
from app.sources import torrentio as torrentio_module
from flask import Flask, request, send_from_directory
from flask.wrappers import Response
from werkzeug.exceptions import NotFound
from app.core.logger import Logger
from app.config import (
    CACHE_DIR,
    MANIFEST_CATALOG,
    MANIFEST_MIGRATE,
    MANIFEST_TORRENTS,
    MANIFEST_WEB,
    PROCESSING_STATUS_MAX_AGE_MINUTES,
    STREAM_RESPONSE_TIMEOUT_SECONDS,
    USE_CACHE_UPTO,
)
from app.core.caching import TmdbCache, WebCache, TorrentCache, processing_cache
from app.core.multithreading import MultiThreading
from app.core.proxy import respond_with, Proxy
from app.core.extractors import StreamExtractor
from app.core.catalog import Catalog
from app.core.file_browser import register_file_browser
from app.external.cinemeta import Cinemeta

logger = Logger("server")
app = Flask(__name__)
register_file_browser(app)
UI_DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
thread_pool_torrent = MultiThreading(max_workers=2)
web_stream_executor = ThreadPoolExecutor(max_workers=2)
web_stream_start_lock = threading.Lock()
torrent_stream_executor = ThreadPoolExecutor(max_workers=2)
torrent_stream_start_lock = threading.Lock()
WEB_PENDING_MESSAGE = "Web stream search is still running in the background. Please refresh shortly."
TORRENT_PENDING_MESSAGE = "Torrent search is still running in the background. Please refresh shortly."
cinemeta = Cinemeta()
tmdb_cache = TmdbCache()
web_cache = WebCache()
torrent_cache = TorrentCache()
catalog = Catalog(tmdb_cache)
stream_extractor = StreamExtractor()


# Web-based links addon (fast, no torrents)
@app.route('/web/manifest.json')
def web_manifest() -> Response:
    return respond_with(MANIFEST_WEB)

# Torrent addon (slower but comprehensive)
@app.route('/torrent/manifest.json')
def torrent_manifest() -> Response:
    return respond_with(MANIFEST_TORRENTS)

# TMDB Catalogs addon
@app.route('/catalog/manifest.json')
def catalog_manifest() -> Response:
    return respond_with(MANIFEST_CATALOG)

@app.route('/migrate/manifest.json')
def migrate_catalog() -> Response:
    return respond_with(MANIFEST_MIGRATE)

@app.route('/migrate/stream/<type>/<id>.json')
def get_migrate_stream(type: str, id: str) -> Response:
    return respond_with({'streams': [
        ExternalWebResponse(
            title="Streaming server is migrated\nto Nuvio.tv - Please switch to the\nnew app, stremio support\nis disabled.",
            name="Notice!",
            externalUrl=f"https://nuvio.tv/",
            subtitles=[]
        )
    ]})

@app.route('/catalog/catalog/<media_type>/<catalog_id>.json')
def get_catalog(media_type: str, catalog_id: str) -> Response:
    try:
        result = catalog.get_catalog(catalog_id)
        if result:
            return respond_with(result)
        else:
            logger.warning(f"No catalog found for {catalog_id}")
            return Response("Failed to fetch catalog", status=500)
    except Exception as e:
        logger.error(f"Error fetching catalog {catalog_id}: {e}")
        return Response("Failed to fetch catalog", status=500)

def prefetch_next_episode(id: str):
    if not id or len(id.split(":")) <= 1:
        logger.error(f"Invalid ID for prefetching next episode: {id}")
        return
    
    while processing_cache.get_status(id, 'web', PROCESSING_STATUS_MAX_AGE_MINUTES):
        logger.warning(f"Skipping prefetching next episode for {id} as it's already being processed...")
        return

    next_episode_id = cinemeta.get_next_episode(id)
    if next_episode_id and not web_cache.get(next_episode_id, USE_CACHE_UPTO):
        logger.info(f"Prefetching next episode for series ID {id}: {next_episode_id}")
        processing_cache.start(id, 'web')
        stream_extractor.extract(next_episode_id, "series", seek=2)
        processing_cache.finish(id, 'web', False)
    else:
        logger.warning(f"No next episode found for series ID {id} or item already cached.")

def pending_stream_response(message: str) -> Response:
    return respond_with({'streams': [
        ExternalWebResponse(
            title=message,
            name="Still Searching ;)",
            externalUrl="https://nuvio.tv/",
            subtitles=[]
        )
    ]})

@app.route('/web/stream/<type>/<id>.json')
def get_web_stream(type: str, id: str) -> Response:
    logger.info(f"GET /web/stream/{type}/{id}.json")
    if type not in ('movie', 'series'): 
        return respond_with({'error': 'Invalid type'})

    
    start_time = time.time()
    response_deadline = start_time + STREAM_RESPONSE_TIMEOUT_SECONDS
    user_agent = request.headers.get('User-Agent')

    # Lock to prevent multiple simultaneous processing for the same ID
    while processing_cache.get_status(id, 'web', PROCESSING_STATUS_MAX_AGE_MINUTES):
        remaining = response_deadline - time.time()
        if remaining <= 0:
            break
        time.sleep(min(0.1, remaining))
    if processing_cache.get_status(id, 'web', PROCESSING_STATUS_MAX_AGE_MINUTES):
        logger.info(f"Web stream search still running for {id}; returning pending response.")
        return pending_stream_response(WEB_PENDING_MESSAGE)

    cache = web_cache.get(id, USE_CACHE_UPTO)
    if cache:
        stream_index: Optional[int] = cache.get("current_index")
        stream_group: list[list[WebResponse]] = cache.get("streams", [])
        if not stream_group or stream_index is None or stream_index >= len(stream_group):
            logger.error(f"Cache for {id} is invalid or empty...")
            return respond_with({'streams': []})
        logger.info("Returning cached web result...")
        if not user_agent: formatted_result = {'streams': stream_extractor.build_web_response(id, type, stream_group[stream_index], stream_index, unified=True)}
        else: formatted_result = {'streams': stream_extractor.build_web_response(id, type, stream_group[stream_index], stream_index, unified=True)}
        logger.info(f"Responding with: {formatted_result}")
        return respond_with(formatted_result)

    logger.info("Cache invalid, recalculating...")
    def fetch_streams() -> Optional[list[WebResponse]]:
        streams: Optional[list[WebResponse]] = None
        try:
            streams = stream_extractor.extract(id, type, seek=2, user_agent=user_agent)
            return streams
        except Exception as error:
            logger.error(f"Web stream search failed for {id}: {error}")
            raise
        finally:
            processing_cache.finish(id, 'web', bool(streams))

    with web_stream_start_lock:
        if processing_cache.get_status(id, 'web', PROCESSING_STATUS_MAX_AGE_MINUTES):
            logger.info(f"Web stream search already started for {id}; returning pending response.")
            return pending_stream_response(WEB_PENDING_MESSAGE)
        processing_cache.start(id, 'web')
        try:
            future = web_stream_executor.submit(fetch_streams)
        except Exception:
            processing_cache.finish(id, 'web', False)
            raise

    try:
        streams = future.result(timeout=max(0, response_deadline - time.time()))
    except FuturesTimeoutError:
        if future.done():
            raise
        logger.info(
            f"Web stream search exceeded {STREAM_RESPONSE_TIMEOUT_SECONDS}s for {id}; "
            "returning pending response."
        )
        return pending_stream_response(WEB_PENDING_MESSAGE)

    if streams:
        return respond_with({'streams': streams})

    logger.info(f"Total time taken: {time.time() - start_time:.2f}s")
    return respond_with({'streams': []})

@app.route('/web/subtitles/<type>/<id>.json')
def get_web_subtitles(type: str, id: str) -> Response:
    logger.info(f"GET /web/subtitles/{type}/{id}.json")
    if type not in ('movie', 'series'): return respond_with({'error': 'Invalid type'})

    start_time = time.time()
    time.sleep(1)
    logger.info(f"Checking if processing is ongoing for {id}...")
    while (
        processing_cache.get_status(id, 'web', PROCESSING_STATUS_MAX_AGE_MINUTES)
        and start_time + 120 > time.time()
    ):
        time.sleep(0.1)

    cache = web_cache.get(id, USE_CACHE_UPTO)
    if cache:
        stream_index: Optional[int] = cache.get("current_index")
        stream_group: list[list[WebResponse]] = cache.get("streams", [])
        if not stream_group or stream_index is None or stream_index >= len(stream_group):
            logger.error(f"[SUBTITLE] Cache for {id} is invalid or empty...")
            return respond_with({'streams': []})

        subtitles: list[Subtitle] = []
        seen_subtitle_urls: set[str] = set()
        for item in stream_group[stream_index]:
            for subtitle in item.get('subtitles', []):
                subtitle_url = subtitle['url']
                if subtitle_url not in seen_subtitle_urls:
                    subtitles.append(subtitle)
                    seen_subtitle_urls.add(subtitle_url)

        formatted_result = {'subtitles': subtitles}
        logger.info(f"Responding with: {formatted_result}")
        return respond_with(formatted_result)

    logger.warning(f"No cached subtitles found for {type} with ID {id}. Returning empty list.")
    return respond_with({'subtitles': []})


@app.route('/web/subtitles/<id>/<filename>')
def get_synced_subtitle(id: str, filename: str) -> Response:
    logger.info(f"GET /web/subtitles/{id}/{filename}")

    logger.info(f"Serving synchronized subtitle {filename} for {id}")
    subtitle_directory = (Path(CACHE_DIR) / "subtitles").resolve()
    try:
        resp = send_from_directory(
            str(subtitle_directory),
            filename,
            mimetype="text/plain",
        )

        resp.headers['Access-Control-Allow-Origin'] = '*'
        resp.headers['Access-Control-Allow-Headers'] = '*'

        return resp
    
    except NotFound:
        logger.error(f"Synchronized subtitle not found: {filename} for {id}")
        return Response("Synced subtitle not found", status=404)


@app.route('/torrent/stream/<type>/<id>.json')
def get_torrent_stream(type: str, id: str) -> Response:
    logger.info(f"GET /torrent/stream/{type}/{id}.json")
    if type not in ('movie', 'series'): return respond_with({'error': 'Invalid type'})

    start_time = time.time()
    response_deadline = start_time + STREAM_RESPONSE_TIMEOUT_SECONDS
    user_agent = request.headers.get('User-Agent', '')
    has_browser_token = any(token in user_agent.lower() for token in [
        'chrome', 'firefox', 'safari', 'edg', 'opera', 'msie', 'trident'
    ])

    if has_browser_token: 
        logger.warning("Torrent requested from browser. Ignoring request.")
        return Response("Torrent requested from browser. Ignoring request.", 503)

    def calculate():
        if type == "movie":
            return torrentio_module.get_movie(id, thread_pool_torrent, True)
        else:
            return torrentio_module.get_series(id, thread_pool_torrent, True)

    time.sleep(1)
    while processing_cache.get_status(id, 'torrent', PROCESSING_STATUS_MAX_AGE_MINUTES):
        remaining = response_deadline - time.time()
        if remaining <= 0:
            break
        time.sleep(min(0.1, remaining))
    if processing_cache.get_status(id, 'torrent', PROCESSING_STATUS_MAX_AGE_MINUTES):
        logger.info(f"Torrent stream search still running for {id}; returning pending response.")
        return pending_stream_response(TORRENT_PENDING_MESSAGE)
        
    cache = torrent_cache.get(key=id, upto_mins=USE_CACHE_UPTO)
    if cache:
        logger.info("Returning cached torrent result...")
        return respond_with(cache)

    def fetch_torrents():
        result = None
        try:
            web_wait_deadline = time.time() + 120
            while (
                processing_cache.get_status(id, 'web', PROCESSING_STATUS_MAX_AGE_MINUTES)
                and time.time() < web_wait_deadline
            ):
                time.sleep(0.1)
            result = calculate()
            if result:
                torrent_cache.set(id, {'streams': result})
            return result
        except Exception as error:
            logger.error(f"Torrent stream search failed for {id}: {error}")
            raise
        finally:
            processing_cache.finish(id, 'torrent', bool(result))

    with torrent_stream_start_lock:
        if processing_cache.get_status(id, 'torrent', PROCESSING_STATUS_MAX_AGE_MINUTES):
            logger.info(f"Torrent stream search already started for {id}; returning pending response.")
            return pending_stream_response(TORRENT_PENDING_MESSAGE)
        processing_cache.start(id, 'torrent')
        try:
            future = torrent_stream_executor.submit(fetch_torrents)
        except Exception:
            processing_cache.finish(id, 'torrent', False)
            raise

    try:
        result = future.result(timeout=max(0, response_deadline - time.time()))
    except FuturesTimeoutError:
        if future.done():
            raise
        logger.info(
            f"Torrent stream search exceeded {STREAM_RESPONSE_TIMEOUT_SECONDS}s for {id}; "
            "returning pending response."
        )
        return pending_stream_response(TORRENT_PENDING_MESSAGE)

    if result:
        return respond_with({'streams': result})

    logger.info(f"Total time taken to fetch torrent stream: {time.time() - start_time:.2f} seconds")
    logger.warning(f"No torrent stream found for {type} with ID {id}")
    return respond_with({'streams': []})

        
@app.route('/redirect')
def redirect() -> Response:
    id = request.args.get('id')
    if id and len(id.split(":")) > 1: 
        thread_pool_torrent.run_in_background(lambda _: prefetch_next_episode(id), delay=30)
    return Proxy.redirect()

@app.route('/redirect.m3u8')
def redirect_m3u8() -> Response:
    id = request.args.get('id')
    if id and len(id.split(":")) > 1: 
        thread_pool_torrent.run_in_background(lambda _: prefetch_next_episode(id), delay=30)
    return Proxy.redirect()

@app.route('/redirect.mp4')
def redirect_mp4() -> Response:
    id = request.args.get('id')
    if id and len(id.split(":")) > 1: 
        thread_pool_torrent.run_in_background(lambda _: prefetch_next_episode(id), delay=30)
    return Proxy.redirect()

@app.route('/redirect.srt')
def redirect_srt() -> Response:
    return Proxy.redirect_subtitle()

@app.route("/stream.m3u8")
def proxy_m3u8():
    """Proxy endpoint for M3U8 playlists - ends with .m3u8 for Android compatibility"""
    return Proxy.proxy("application/vnd.apple.mpegurl")

@app.route("/stream.ts")
def proxy_stream_ts():
    """Proxy endpoint for TS segments - ends with .ts for Android compatibility"""
    return Proxy.proxy("video/mp2t")

@app.route("/stream.mp4")
def proxy_stream_mp4():
    return Proxy.proxy("video/mp4")

@app.route("/stream.mkv")
def proxy_stream_mkv():
    return Proxy.proxy("video/webm")

@app.route("/stream.m4s")
def proxy_stream_m4s():
    return Proxy.proxy("video/mp4")

@app.route("/proxy.vtt")
def proxy_vvt():
    return Proxy.proxy("text/vtt")

@app.route("/proxy.srt")
def proxy_srt():
    return Proxy.proxy("text/plain")

@app.route("/proxy")
def proxy() -> Response | tuple[dict[str, str], int]:
    return Proxy.proxy()

@app.route("/nuvioweb/")
def ui_index() -> Response:
    response = send_from_directory(UI_DIST, "index.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response

@app.route("/nuvioweb/manifest.webmanifest")
def ui_manifest() -> Response:
    return send_from_directory(
        UI_DIST,
        "manifest.webmanifest",
        mimetype="application/manifest+json",
    )

@app.route("/nuvioweb/<path:filename>")
def ui_asset(filename: str) -> Response:
    response = send_from_directory(UI_DIST, filename)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response



if __name__ == "__main__":
    if os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
        logger.info("Starting server...")
    
    app.run(host="0.0.0.0", port=8000, debug=True)
