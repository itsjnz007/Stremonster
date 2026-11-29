import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import re
import tempfile, requests, subprocess
from app.config import CACHE_DIR, TUNNEL_URL, LOCAL_URL
import time
from app.core.logger import Logger
from app.models.responses import WebResponse, Subtitle

logger = Logger("subtitles")
SUPPORTED_SUBTITLE_SUFFIXES: frozenset[str] = frozenset(
    {".srt", ".vtt", ".ass", ".ssa", ".sub", ".smi", ".sami", ".ttml", ".dfxp"}
)


class Subtitles:
    def __init__(self) -> None:
        self.cache_path = Path(CACHE_DIR) / "subtitles"

    def _sync(
        self,
        m3u8_url: str,
        subtitle_url: str,
        subtitle_file_name: str | None = None,
        output_srt: str = "synced.srt",
    ) -> bool:

        start_time = time.time()

        suffix = Path(subtitle_file_name).suffix.lower() if subtitle_file_name else None
        if not suffix:
            url_suffix_match = re.search(
                r"\.(?:srt|vtt|ass|ssa|sub|smi|sami|ttml|dfxp)(?=$|[?#])",
                subtitle_url,
                re.IGNORECASE,
            )
            suffix = url_suffix_match.group(0).lower() if url_suffix_match else None

        if suffix not in SUPPORTED_SUBTITLE_SUFFIXES:
            logger.warning(
                f"Unable to extract a supported subtitle suffix from "
                f"{subtitle_file_name or subtitle_url!r}; discarding subtitle"
            )
            return False

        logger.info(f"Syncing subtitle, input suffix {suffix}")

        output_file = self.cache_path / output_srt
        output_file.parent.mkdir(parents=True, exist_ok=True)

        with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp_sub:
            resp = requests.get(subtitle_url, timeout=30)
            resp.raise_for_status()
            tmp_sub.write(resp.text.replace("\r\n", "\n").encode("utf-8"))
            tmp_sub.flush()

            ffsubsync_executable = Path(sys.executable).with_name(
                "ffsubsync.exe" if sys.platform == "win32" else "ffsubsync"
            )
            assert TUNNEL_URL and LOCAL_URL
            try:
                subprocess.run(
                    [
                        str(ffsubsync_executable),
                        m3u8_url.replace(TUNNEL_URL, LOCAL_URL),
                        "-i",
                        tmp_sub.name,
                        "-o",
                        str(output_file),
                        "--start-seconds",
                        f"{5*60}",
                        "--max-duration-seconds",
                        f"{10*60}",
                        # "--split-penalty",
                        # "7",
                        # "--vad",
                        # "webrtc",
                        "--reference-stream",
                        "0:a:0",
                    ],
                    check=True,
                    timeout=500,
                )
                logger.info(f"Response time: {time.time() - start_time}")
                return True
            except subprocess.TimeoutExpired:
                logger.error(f"Subtitle sync exceeded the 300-second timeout for {output_file.name}")
                return False
            except Exception as e:
                logger.error(f"Sync error: {e}")
                return False
        return False

    def sync_subtitles(
        self,
        imdb_id: str,
        response: WebResponse,
        media_type: str,
    ) -> list[Subtitle]:
        if media_type not in {"movie", "series"}:
            raise ValueError("Media type must be either 'movie' or 'series'")
        if not TUNNEL_URL:
            raise RuntimeError("TUNNEL_URL is not set. Please set it in the config.")

        synced_subtitles: list[Subtitle] = []
        for subtitle in response["subtitles"]:
            if subtitle.get("synced", False):
                synced_subtitles.append(subtitle)
                continue

            logger.info(f"Syncing subtitles for {imdb_id}")
            output_file = f"{subtitle.get("lang")}_{subtitle.get("id")}.srt"
            synced_file = self._sync(
                response["url"],
                subtitle["url"],
                subtitle.get("subtitleFileName"),
                output_file,
            )
            if synced_file:
                synced_subtitles.append(
                    Subtitle(
                        id=output_file,
                        lang=subtitle["lang"],
                        url=f"{TUNNEL_URL}/web/subtitles/{imdb_id.replace(":", "_")}/{output_file}",
                        label=subtitle["label"],
                        synced=True,
                        subtitleFileName=subtitle.get("subtitleFileName")
                    )
                )

        return synced_subtitles
    

if __name__ == "__main__":
    hsl_url = """https://something.dpdns.org/stream.m3u8?url=https%3A%2F%2Fcdn.milkyway.cymru%2Fproxy%3Fu%3DAUuKM-EN3sRtlFSydF1xH9s60oDdqkew2pciS-VIBDIzUIUuOG1OUmgCKrLGMdtvq-KP5ik3jVJjgbgyrKOnKnMNHr-jm7LEqfttuWYC_ReSvgaUztOV__70W7qRQ2e7Fgk5HMHf7Fi4M-Mp7au990UrFfwAJex-CMwzwz3c0tM&headers=%7B%22referer%22%3A%20%22https%3A%2F%2Fembed.vidrift.net%2F%22%2C%20%22origin%22%3A%20%22https%3A%2F%2Fembed.vidrift.net%22%7D&bitrate_kbs=625&id=tt7472896:2:5&id=tt7472896:2:5"""
    sub_url = "https://subs5.strem.io/en/download/subencoding-stremio-utf8/src-api/file/1956490947"

    Subtitles().sync_subtitles(
        imdb_id="",
        response=WebResponse( # type: ignore
            title="",
            name="",
            url=hsl_url,
            subtitles=[
                Subtitle(
                    id="1234",
                    lang="eng",
                    url=sub_url,
                    label="label",
                    synced=False,
                    subtitleFileName="file.srt"
                )
            ],
            contentType=None,
            behaviorHints=None,
            cacheMaxAge=None,
            staleRevalidate=None,
            staleError=None
        ),
        media_type="movie"
    )