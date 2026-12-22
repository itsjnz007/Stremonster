import sys
import os
import json
import threading, copy
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))


from datetime import datetime, timezone
from typing import Any, ClassVar
from app.models.responses import Subtitle, WebResponse
from app.config import CACHE_DIR
from app.core.logger import Logger
from app.core.multithreading import MultiThreading
import logging

threadpool = MultiThreading(1)

logger = Logger('caching', logging.INFO)

class Caching:
    _write_lock: ClassVar[threading.Lock] = threading.Lock()
    cache: ClassVar[dict[str, Any]]
    cache_path: ClassVar[Path]

    def __init__(self):
        self.cache_dir = Path(CACHE_DIR)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._initialize_cache()

    def _initialize_cache(self) -> None:
        if not hasattr(self.__class__, 'cache'):
            raise AttributeError('Subclass must define `cache` attribute')

        cache = getattr(self.__class__, 'cache', None)
        if cache is None:
            self.__class__.cache = {}
            return

        if not cache:
            self.__class__.cache = self._load_from_disk()

    def _get_cache(self) -> dict[str, Any]:
        if not hasattr(self.__class__, 'cache'):
            raise AttributeError('Subclass must define `cache` attribute')
        return self.__class__.cache

    def _get_cache_path(self) -> Path:
        if not hasattr(self.__class__, 'cache_path'):
            raise AttributeError('Subclass must define `cache_path` attribute')
        return self.__class__.cache_path

    def _load_from_disk(self) -> dict[str, Any]:
        """Load cache from JSON file if it exists."""
        path = self._get_cache_path()
        try:
            if path.exists():
                with open(path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    return data
        except Exception as e:
            logger.error(f"Error loading cache from disk: {e}")
        return {}

    def _save_to_disk(self, path: Path, data: dict[str, Any]):
        """Save cache to JSON file."""
        tmp_path = path.with_suffix(".tmp")
        try:
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, default=str)
            os.replace(tmp_path, path)
        except Exception as e:
            print(f"Error saving cache to disk: {e}")

    def set(self, key: str, value: Any) -> None:
        cache = self._get_cache()
        timestamp = datetime.now(timezone.utc).isoformat()
        cache[key] = {"value": copy.deepcopy(value), "ts": timestamp}
        self._save_to_disk(self._get_cache_path(), cache)

    def get(self, key: str, upto_mins: int = 0) -> Any | None:
        entry = self._get_cache().get(key)
        if entry is None:
            return None

        now = datetime.now(timezone.utc)
        try:
            ts_dt = datetime.fromisoformat(entry['ts'])
            if ts_dt.tzinfo is None:
                ts_dt = ts_dt.replace(tzinfo=timezone.utc)
            if upto_mins > 0 and (now - ts_dt).total_seconds() / 60.0 > upto_mins:
                return None
            return entry['value']
        except Exception as e:
            logger.error(f"Error getting cache for key '{key}', error: \n{e}")
            return None

    def remove(self, key: str) -> None:
        """Removes an item from the cache and updates the disk file."""
        cache = self._get_cache()
        if key in cache:
            del cache[key]
            self._save_to_disk(self._get_cache_path(), cache)
            logger.info(f"Key '{key}' removed from cache.")
        else:
            logger.warning(f"Attempted to remove non-existent key: '{key}'")

class TmdbCache(Caching):
    cache_path: ClassVar[Path] = Path(CACHE_DIR) / "tmdb.json"
    cache: ClassVar[dict[str, Any]] = {}

class WebCache(Caching):
    cache_path: ClassVar[Path] = Path(CACHE_DIR) / "web_results.json"
    cache: ClassVar[dict[str, Any]] = {}

    def set(self, key: str, value: list[WebResponse], seek_state: int = 0) -> None:
        if seek_state < 1:
            raise ValueError("seek_state must be >= 1 when setting a WebResponse")
        """Set a WebResponse for a given key."""
        with self._write_lock:
            cache = self._get_cache()
            timestamp = datetime.now(timezone.utc).isoformat()
            cache[key] = {"value": {"current_index": 0, "seek_state": seek_state, "streams": copy.deepcopy([value])}, "ts": timestamp}
            self._save_to_disk(self._get_cache_path(), cache)

    def extend(self, key: str, web_responses: list[WebResponse], seek_state: int) -> None:
        """Append a WebResponse to the list of streams for a given key."""
        with self._write_lock:
            cache = self._get_cache()
            timestamp = datetime.now(timezone.utc).isoformat()
            if key not in cache:
                cache[key] = {"value": {"current_index": 0, "seek_state": seek_state, "streams": []}, "ts": timestamp}

            cache[key]["value"]["seek_state"] = copy.deepcopy(seek_state)
            if web_responses: cache[key]["value"]["streams"].extend(copy.deepcopy([web_responses]))
            else: logger.warning(f"Attempted to extend cache for key '{key}' with empty web_responses list.")
            cache[key]["ts"] = timestamp  # Update timestamp on append
            self._save_to_disk(self._get_cache_path(), cache)

    def update(self, key: str, stream_url: str, subtitles: list[Subtitle]) -> bool:
        with self._write_lock:
            cache = self._get_cache()
            entry = cache.get(key)
            if entry is None:
                logger.warning(f"Cannot update subtitles: no web cache entry for key '{key}'.")
                return False

            updated = False
            for stream_group in entry["value"].get("streams", []):
                for stream_response in stream_group:
                    if stream_response["url"] == stream_url:
                        stream_response["subtitles"] = copy.deepcopy(subtitles)
                        updated = True

            if not updated:
                logger.warning(f"Cannot update subtitles: stream URL not found in cache for key '{key}'.")
                return False

            entry["ts"] = datetime.now(timezone.utc).isoformat()
            self._save_to_disk(self._get_cache_path(), cache)
            return True
    
    def switch_source(self, key: str) -> bool:
        """Switch to the next source in the list for a given key."""
        from app.core.extractors import StreamExtractor

        stream_extractor = StreamExtractor()
        type = "series" if len(key.split(":"))>1 else "movie"
        if not processing_cache.get_status(key, 'web'):
            logger.info(f"Recalculating streams for key: '{key}' in background...")
            threadpool.run_in_background(lambda _: stream_extractor.extract(key, type, seek=1))
        else: 
            logger.warning(f"Skipping recalculation for key: '{key}' as it's already being processed...")
        with self._write_lock:
            cache = self._get_cache()
            if key not in cache or not cache[key]["value"]["streams"]:
                logger.warning(f"No streams available to switch for key: '{key}'")
                return False

            current_index = cache[key]["value"]["current_index"]
            total_streams = len(cache[key]["value"]["streams"])
            new_index = (current_index + 1) % total_streams
            cache[key]["value"]["current_index"] = new_index
            cache[key]["ts"] = datetime.now(timezone.utc).isoformat()  # Update timestamp on switch
            self._save_to_disk(self._get_cache_path(), cache)
            logger.info(f"Switching source for key: '{key}' to index: '{new_index}'")
            if current_index == new_index: return False
            return True

class TorrentCache(Caching):
    cache_path: ClassVar[Path] = Path(CACHE_DIR) / "torrent_results.json"
    cache: ClassVar[dict[str, Any]] = {}

class TvdbCache(Caching):
    cache_path: ClassVar[Path] = Path(CACHE_DIR) / "tvdb.json"
    cache: ClassVar[dict[str, Any]] = {}

class CatalogCache(Caching):
    cache_path: ClassVar[Path] = Path(CACHE_DIR) / "catalog.json"
    cache: ClassVar[dict[str, Any]] = {}

class IgnoreSourceCache(Caching):
    cache_path: ClassVar[Path] = Path(CACHE_DIR) / "ignore_source.json"
    cache: ClassVar[dict[str, Any]] = {}


class ProcessingCache(Caching):
    """Track processing status for web/torrent requests per ID.

    Stored format per key:
    {
        "web": {"processing": bool, "completed": bool, "has_results": bool},
        "torrent": {"processing": bool, "completed": bool, "has_results": bool},
        "ts": "..."
    }
    """
    cache_path: ClassVar[Path] = Path(CACHE_DIR) / "processing.json"
    cache: ClassVar[dict[str, Any]] = {}

    def start(self, key: str, kind: str) -> None:
        kind = kind.lower()
        if kind not in ("web", "torrent"):
            raise ValueError("kind must be 'web' or 'torrent'")
        with self._write_lock:
            cache = self._get_cache()
            timestamp = datetime.now(timezone.utc).isoformat()
            entry = cache.get(key, {})
            entry.setdefault("web", {"processing": False, "completed": False, "has_results": False})
            entry.setdefault("torrent", {"processing": False, "completed": False, "has_results": False})
            entry[kind]["processing"] = True
            entry[kind]["completed"] = False
            entry[kind]["has_results"] = False
            entry["ts"] = timestamp
            cache[key] = entry
            # self._save_to_disk(self._get_cache_path(), cache)

    def finish(self, key: str, kind: str, has_results: bool) -> None:
        kind = kind.lower()
        if kind not in ("web", "torrent"):
            raise ValueError("kind must be 'web' or 'torrent'")
        with self._write_lock:
            cache = self._get_cache()
            timestamp = datetime.now(timezone.utc).isoformat()
            entry = cache.get(key, {})
            entry.setdefault("web", {"processing": False, "has_results": False})
            entry.setdefault("torrent", {"processing": False, "has_results": False})
            entry[kind]["processing"] = False
            entry[kind]["has_results"] = bool(has_results)
            entry["ts"] = timestamp
            cache[key] = entry
            # self._save_to_disk(self._get_cache_path(), cache)

    def get_status(self, key: str, kind: str, upto_mins: int = 0) -> bool:
        cache_entry = self._get_cache().get(key, {})
        entry = cache_entry.get(kind, {}).get('processing', False)
        if not entry:
            return False
        if upto_mins > 0:
            now = datetime.now(timezone.utc)
            try:
                ts_dt = datetime.fromisoformat(cache_entry['ts'])
                if ts_dt.tzinfo is None:
                    ts_dt = ts_dt.replace(tzinfo=timezone.utc)
                if (now - ts_dt).total_seconds() / 60.0 > upto_mins:
                    return False
            except (KeyError, TypeError, ValueError) as error:
                logger.error(f"Error getting processing status for key '{key}', error: \n{error}")
                return False
        return copy.deepcopy(entry)


processing_cache = ProcessingCache()

if __name__ == "__main__":
    web_cache = WebCache()
    tmdb_cache = TmdbCache()
    # web_cache.set('1234', {'1234': '1234'})
    tmdb_cache.set('4567', {'4567': '4567'})
    print(web_cache.get('1234'))
    print(tmdb_cache.get('4567'))