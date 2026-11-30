import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from urllib.parse import quote
import requests
from app.config import GENERIC_REQUEST_TIMEOUT
from app.models.responses import Subtitle


class OpenSubtitles:
    def __init__(self) -> None:
        self.base_url: str = "https://opensubtitles-v3.strem.io/subtitles"

    def get_subtitles(
        self,
        imdb_id: str,
        type: str,
        lang: str | None = None,
    ) -> list[Subtitle]:
        if not imdb_id:
            raise ValueError("IMDb ID must not be empty")

        url = f"{self.base_url}/{type}/{quote(imdb_id, safe=':')}.json"
        response = requests.get(url, timeout=GENERIC_REQUEST_TIMEOUT)
        response.raise_for_status()

        payload: dict[str, list[dict[str, str]]] = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("subtitles"), list): # type: ignore
            raise ValueError("Unexpected OpenSubtitles response: expected a subtitles list")

        subtitles: list[Subtitle] = []
        for index, item in enumerate(payload["subtitles"]):
            if not isinstance(item, dict): # type: ignore
                raise ValueError(f"Unexpected OpenSubtitles entry at index {index}")

            subtitle_id = item.get("id")
            subtitle_url = item.get("url")
            language = item.get("lang")
            if not all(isinstance(value, str) and value for value in (subtitle_id, subtitle_url, language)):
                raise ValueError(f"OpenSubtitles entry at index {index} is missing id, url, or lang")

            if lang is not None and language != lang:
                continue

            subtitles.append(
                Subtitle(
                    id=subtitle_id or "unknown",
                    url=subtitle_url or "unknown",
                    lang=language or "unknown",
                    label=item.get("subtitleFileName") or item.get("movieReleaseName") or language,
                    subtitleFileName=item.get("subtitleFileName"),
                    synced=None,
                    releaseGroup=item.get("releaseGroup")
                )
            )

        return subtitles

    
if __name__ == "__main__":
    print(OpenSubtitles().get_subtitles("tt7472896:2:5", "series", "eng"))