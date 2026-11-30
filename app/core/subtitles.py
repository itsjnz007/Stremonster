import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.config import CACHE_DIR, LOCAL_URL, TUNNEL_URL
from app.core.logger import Logger
from app.models.responses import Subtitle, WebResponse
import hashlib

logger = Logger("subtitles")
SUPPORTED_SUBTITLE_SUFFIXES: frozenset[str] = frozenset(
    {".srt", ".vtt", ".ass", ".ssa", ".sub", ".smi", ".sami", ".ttml", ".dfxp"}
)


class Subtitles:
    def __init__(self) -> None:
        self.cache_path = Path(CACHE_DIR) / "subtitles"

    def _extract_audio_with_mpv(
        self,
        media_url: str,
        wav_path: Path,
        start_seconds: int = 300,
        duration_seconds: int = 600,
        timeout: int = 180,
    ) -> bool:
        mpv_bin = shutil.which("mpv") or "mpv"
        cmd = [
            mpv_bin,
            media_url,
            "--no-video",
            "--vo=null",
            "--ytdl=no",
            f"--start={start_seconds}",
            f"--length={duration_seconds}",
            "--audio-channels=mono",
            "--audio-samplerate=16000",
            "--audio-format=s16",
            "--ao=pcm",
            f"--ao-pcm-file={wav_path}",
            "--ao-pcm-waveheader=yes",
            "--msg-level=all=warn",
        ]
        for attempt in range(1, 3):
            logger.info(f"Extracting audio using mpv, attempt {attempt}")
            try:
                subprocess.run(
                    cmd,
                    check=True,
                    timeout=timeout,
                    capture_output=True,
                    text=True,
                )
                if wav_path.exists() and wav_path.stat().st_size > 44:
                    return True
            except subprocess.CalledProcessError as e:
                err = (e.stderr or e.stdout or "").strip()
                logger.warning(
                    f"mpv audio extraction attempt {attempt}/2 failed (rc={e.returncode}): {err}"
                )
                if attempt < 2:
                    time.sleep(2)
            except Exception as e:
                logger.warning(f"mpv audio extraction attempt {attempt}/2 failed: {e}")
                if attempt < 2:
                    time.sleep(2)
        return False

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

        logger.info(f"Identified input suffix {suffix}")

        output_file = self.cache_path / output_srt
        output_file.parent.mkdir(parents=True, exist_ok=True)

        assert TUNNEL_URL and LOCAL_URL
        local_url = m3u8_url.replace(TUNNEL_URL, LOCAL_URL)
        start_seconds = 5 * 60
        max_duration_seconds = 10 * 60

        ffsubsync_executable = Path(sys.executable).with_name(
            "ffsubsync.exe" if sys.platform == "win32" else "ffsubsync"
        )

        fd, raw_wav = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        wav_path = Path(raw_wav)

        try:
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp_sub:
                resp = requests.get(subtitle_url, timeout=30)
                resp.raise_for_status()
                tmp_sub.write(resp.text.replace("\r\n", "\n").encode("utf-8"))
                tmp_sub.flush()

                extracted = self._extract_audio_with_mpv(
                    media_url=local_url,
                    wav_path=wav_path,
                    start_seconds=start_seconds,
                    duration_seconds=max_duration_seconds,
                )

                if extracted:
                    sync_args = [
                        str(ffsubsync_executable),
                        str(wav_path),
                        "-i",
                        tmp_sub.name,
                        "-o",
                        str(output_file),
                    ]
                else:
                    logger.info("Falling back to direct stream reference in ffsubsync")
                    sync_args = [
                        str(ffsubsync_executable),
                        local_url,
                        "-i",
                        tmp_sub.name,
                        "-o",
                        str(output_file),
                        "--start-seconds",
                        f"{start_seconds}",
                        "--max-duration-seconds",
                        f"{max_duration_seconds}",
                        "--reference-stream",
                        "0:a:0",
                    ]

                try:
                    subprocess.run(sync_args, check=True, timeout=500)
                    logger.info(f"Response time: {time.time() - start_time}")
                    return True
                except subprocess.TimeoutExpired:
                    logger.error(
                        f"Subtitle sync exceeded the 500-second timeout for {output_file.name}"
                    )
                    return False
                except Exception as e:
                    logger.error(f"Sync error: {e}")
                    return False
        finally:
            wav_path.unlink(missing_ok=True)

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
            lang = subtitle.get("lang")
            sub_id = subtitle.get("id")
            output_file = f"{lang}_{sub_id}_{hashlib.sha256(response["url"].encode("utf-8")).hexdigest()[:4]}.srt"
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
                        url=f"{TUNNEL_URL}/web/subtitles/{imdb_id.replace(':', '_')}/{output_file}",
                        label=subtitle["label"],
                        synced=True,
                        subtitleFileName=subtitle.get("subtitleFileName"),
                    )
                )

        return synced_subtitles
    

if __name__ == "__main__":
    hsl_url = """https://something.dpdns.org/stream.m3u8?url=https%3A%2F%2Fcdn.milkyway.cymru%2Fproxy%3Fu%3DqlYhUfcBHCy8eMpeSx3LhnXdNKvNAOMh3eaItd0WTzs_VcZhbdBmJ6iMSbFbcfUXMEJWwDGqQKxmD77ZmKw5u1erAvcopxIZ474zjW_RskhPkWvE_SF0L8wJ3515_PmLXkUBaipCXPVVPF6o2dYhYYOoeKj4adhsaMLI8RZ-bjFrzLgTh0NPrsZTicZt4Z0JVIA3YbbaMNiRVqHmr6OvbeRQIFuX31Y-fph3R80tddQB1kfPmr8hXZuSDuyXNeQL58z6jPP8CYTz80ZSuQ7Rv340uGmTYG_N_zakWXZw8zLkqafma0UMIhrJbg&headers=%7B%22referer%22%3A%22https%3A%2F%2Fembed.vidrift.net%2F%22%2C%22origin%22%3A%22https%3A%2F%2Fembed.vidrift.net%22%7D&id=tt7472896%3A2%3A5&bitrate_kbs=625&index=0%3A0"""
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