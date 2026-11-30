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
    def __init__(self, keep_debug_files: bool = False) -> None:
        self.cache_path = Path(CACHE_DIR) / "subtitles"
        self.debug_path = self.cache_path / "debug"
        self.keep_debug_files = keep_debug_files

    def _extract_audio_with_mpv(
        self,
        media_url: str,
        wav_path: Path,
        start_seconds: int,
        duration_seconds: int,
        timeout: int = 180,
    ) -> bool:
        mpv_bin = shutil.which("mpv") or "mpv"
        wav_path.parent.mkdir(parents=True, exist_ok=True)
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
                    logger.info(f"Saved extracted WAV audio to {wav_path} ({wav_path.stat().st_size} bytes)")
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
        # start_seconds = 0 # 2 * 60
        max_duration_seconds = 10 * 60

        ffsubsync_executable = Path(sys.executable).with_name(
            "ffsubsync.exe" if sys.platform == "win32" else "ffsubsync"
        )

        self.debug_path.mkdir(parents=True, exist_ok=True)
        stem = Path(output_srt).stem

        if self.keep_debug_files:
            wav_path = self.debug_path / f"{stem}.wav"
            debug_sub_path: Path | None = self.debug_path / f"{stem}{suffix}"
        else:
            fd, raw_wav = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            wav_path = Path(raw_wav)
            debug_sub_path = None

        try:
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp_sub:
                resp = requests.get(subtitle_url, timeout=30)
                resp.raise_for_status()
                normalized_bytes = resp.text.replace("\r\n", "\n").encode("utf-8")
                tmp_sub.write(normalized_bytes)
                tmp_sub.flush()

                if debug_sub_path is not None:
                    debug_sub_path.write_bytes(normalized_bytes)
                    logger.info(f"Saved downloaded subtitle to {debug_sub_path}")

                # extracted = self._extract_audio_with_mpv(
                #     media_url=local_url,
                #     wav_path=wav_path,
                #     start_seconds=start_seconds,
                #     duration_seconds=max_duration_seconds,
                # )
                extracted = None

                if extracted:
                    sync_args = [
                        str(ffsubsync_executable),
                        str(wav_path),
                        "-i",
                        tmp_sub.name,
                        "-o",
                        str(output_file),
                        "--max-duration-seconds",
                        f"{max_duration_seconds}",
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
                        "--vad",
                        "webrtc",
                        "--max-offset-seconds",
                        "60",
                        "--max-duration-seconds",
                        f"{max_duration_seconds}",
                        "--segment-count",
                        "8",
                        "--parallel-workers",
                        "4",
                        "--skip-intro-outro",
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
            if not self.keep_debug_files:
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

        stream_url = response["url"] if isinstance(response, dict) else response.url # type: ignore
        subtitles_list = (
            response["subtitles"] if isinstance(response, dict) else response.subtitles # type: ignore
        )
        url_hash = hashlib.sha256(stream_url.encode("utf-8")).hexdigest()[:4]

        synced_subtitles: list[Subtitle] = []
        for subtitle in subtitles_list:
            if subtitle.get("synced", False):
                synced_subtitles.append(subtitle)
                continue

            logger.info(f"Syncing subtitles for {imdb_id}")
            lang = subtitle.get("lang")
            sub_id = subtitle.get("id")
            output_file = f"{lang}_{sub_id}_{url_hash}.srt"
            synced_file = self._sync(
                stream_url,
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
                        releaseGroup="SUB-SYNCED"
                    )
                )
            else:
                synced_subtitles.append(
                    Subtitle(
                        id=subtitle.get("id"),
                        lang=subtitle["lang"],
                        url=subtitle.get("url"),
                        label=subtitle["label"],
                        synced=False,
                        subtitleFileName=subtitle.get("subtitleFileName"),
                        releaseGroup="SUB-UNSYNCED"
                    )
                )

        return synced_subtitles
    

if __name__ == "__main__":
    hsl_url = """https://something.dpdns.org/stream.m3u8?url=https%3A%2F%2Fcdn.milkyway.cymru%2Fproxy%3Fu%3DoyU3f0hFDw_GS1KxmOvf_PU5VDI78fNHPYX9lvkepUJNeCb88SEto9G3WXJi02vP8zDGvlGKHfLg-oL0HfHXiWFNWozxCr1TGrSqGYZ70FLNS78bMb5r12OahQg1O-7SW6E087DVKH_RYToM83loaO4N6i1rf7eDw7DXeAyvVr4&headers=%7B%22referer%22%3A%20%22https%3A%2F%2Fembed.vidrift.net%2F%22%2C%20%22origin%22%3A%20%22https%3A%2F%2Fembed.vidrift.net%22%7D&bitrate_kbs=375"""
    sub_url = "https://subs5.strem.io/en/download/subencoding-stremio-utf8/src-api/file/1956559157"

    Subtitles(keep_debug_files=True).sync_subtitles(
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
                    subtitleFileName="file.srt",
                    releaseGroup=None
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