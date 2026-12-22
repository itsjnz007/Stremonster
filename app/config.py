from dotenv import load_dotenv
import os
from pathlib import Path

load_dotenv()

TMDB_API_KEY = os.getenv("TMDB_API_KEY")
TUNNEL_URL = os.getenv("TUNNEL_URL")
LOCAL_URL = os.getenv("LOCAL_URL")
FILE_BROWSER_ADMIN_PASSCODE = os.getenv("FILE_BROWSER_ADMIN_PASSCODE")
FILE_BROWSER_SESSION_SECRET = os.getenv("FILE_BROWSER_SESSION_SECRET")
FILE_BROWSER_ROOT = Path(
    os.getenv(
        "FILE_BROWSER_ROOT",
        str(Path(__file__).resolve().parent / ".uploads"),
    )
)

CACHE_DIR = ".cache"
WHISPER_CPP_DIR = Path(
    os.getenv("WHISPER_CPP_DIR", str(Path(__file__).resolve().parents[1] / "whisper.cpp"))
)
WHISPER_CPP_BIN = Path(
    os.getenv("WHISPER_CPP_BIN", str(WHISPER_CPP_DIR / "build/bin/whisper-cli"))
)
WHISPER_CPP_MODEL = Path(
    os.getenv("WHISPER_CPP_MODEL", str(WHISPER_CPP_DIR / "models/ggml-tiny.en.bin"))
)

MANIFEST_WEB: dict[str, object] = {
    'id': 'org.jnz.stremonster.web',
    'version': '1.0.2',
    'name': 'Stremonster - Web',
    'description': 'Fast streaming addon with web-based links (no torrents)',
    'types': ['movie', 'series'],
    'catalogs': [],
    'resources': ["stream", "subtitles"]
}

MANIFEST_TORRENTS: dict[str, object] = {
    'id': 'org.jnz.stremonster.torrents',
    'version': '1.0.2',
    'name': 'Stremonster - Torrents',
    'description': 'Torrent streams with speed testing (slower but more sources)',
    'types': ['movie', 'series'],
    'catalogs': [],
    'resources': ["stream"]
}

MANIFEST_MIGRATE: dict[str, object] = {
    'id': 'org.jnz.stremonster.migrate',
    'version': '1.0.2',
    'name': 'Stremonster - Migrate',
    'description': 'Migration addon for updating catalog data',
    'types': ['movie', 'series'],
    'catalogs': [],
    'resources': ["stream"]
}

CATALOG_BUILDER: dict[str, dict[str, dict[str, str]]] = {
    "global": {
        "movie": {
            "top_rated": "https://api.themoviedb.org/3/movie/top_rated",
            "now_playing": "https://api.themoviedb.org/3/movie/now_playing"
        },
        "series": {
            "top_rated": "https://api.themoviedb.org/3/tv/top_rated",
        }
    },
    "tamil": {
        "movie": {
            "popular": "https://api.themoviedb.org/3/discover/movie?with_original_language=ta&sort_by=popularity.desc",
        }
    },
    "malayalam": {
        "movie": {
            "popular": "https://api.themoviedb.org/3/discover/movie?with_original_language=ml&sort_by=popularity.desc",
        }
    },
}

def get_catalog_metadata(catalog_builder: dict[str, dict[str, dict[str, str]]] = CATALOG_BUILDER) -> list[dict[str, object]]:
    metadata: list[dict[str, object]] = []
    for region, types in catalog_builder.items():
        for media_type, categories in types.items():
            for category, url in categories.items():
                catalog_id = f"{region}_{media_type}_{category}"
                metadata.append({
                    "id": catalog_id,
                    "name": f"{category.replace('_', ' ').title()} ({region.title()})",
                    "type": media_type,
                    "description": f"TMDB {media_type} for {region} region, category: {category}",
                    "extra": {
                        "tmdb_url": url
                    }
                })
    return metadata

MANIFEST_CATALOG: dict[str, object] = {
    "id": "org.tmdb.regional.catalogs",
    "version": "1.0.0",
    "name": "Stremonster - Catalogs",
    "description": "Movies and series from TMDB in multiple languages (India, Tamil, Malayalam, Hindi)",
    "resources": ["catalog"],
    "types": ["movie", "series"],
    "catalogs": get_catalog_metadata()
}

USE_CACHE_UPTO: int = 60*3 # in hours
GENERIC_REQUEST_TIMEOUT = 15 # in seconds
MIN_VIDEO_LENGTH_SECONDS = 60*5 # in seconds
STREAM_RESPONSE_TIMEOUT_SECONDS = 50 # in seconds
PROCESSING_STATUS_MAX_AGE_MINUTES = 2

if __name__ == "__main__":
    from pprint import pprint
    pprint(MANIFEST_CATALOG)