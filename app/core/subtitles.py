import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from threading import Thread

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


def prepend_silence_to_wav(audio_path: Path, duration_seconds: int) -> None:
    if duration_seconds < 0:
        raise ValueError("Silence duration cannot be negative")
    if duration_seconds == 0:
        return

    fd, temporary_name = tempfile.mkstemp(
        suffix=audio_path.suffix,
        dir=audio_path.parent,
    )
    os.close(fd)
    temporary_path = Path(temporary_name)
    try:
        with wave.open(str(audio_path), "rb") as source:
            params = source.getparams()
            if params.comptype != "NONE":
                raise ValueError("Only uncompressed PCM WAV files are supported")

            with wave.open(str(temporary_path), "wb") as output:
                output.setnchannels(params.nchannels)
                output.setsampwidth(params.sampwidth)
                output.setframerate(params.framerate)

                remaining_frames = duration_seconds * params.framerate
                while remaining_frames:
                    frame_count = min(remaining_frames, 8192)
                    output.writeframesraw(
                        bytes(frame_count * params.nchannels * params.sampwidth)
                    )
                    remaining_frames -= frame_count

                while audio_frames := source.readframes(8192):
                    output.writeframesraw(audio_frames)

        os.replace(temporary_path, audio_path)
    finally:
        temporary_path.unlink(missing_ok=True)


class Subtitles:
    def __init__(self, keep_debug_files: bool = False) -> None:
        self.cache_path = Path(CACHE_DIR) / "subtitles"
        self.debug_path = self.cache_path / "debug"
        self.keep_debug_files = keep_debug_files

    def _extract_audio_with_mpv(
        self,
        media_url: str,
        wav_path: Path,
        duration_seconds: int,
        start_seconds: int = 0,
        timeout: int = 180,
    ) -> bool:
        mpv_bin = shutil.which("mpv") or "mpv"
        wav_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            mpv_bin,
            media_url + f"&ignore_subtitles=1",
            "--no-video",
            "--vo=null",
            "--ytdl=no",
            "--alang=en,eng",
            f"--start={start_seconds}",
            f"--length={duration_seconds}",
            "--audio-channels=mono",
            "--audio-samplerate=16000",
            "--audio-format=s16",
            "--ao=pcm",
            f"--ao-pcm-file={wav_path}",
            "--ao-pcm-waveheader=yes",
            "--msg-level=all=info",
        ]

        for attempt in range(1, 3):
            logger.info(f"Extracting audio using mpv, attempt {attempt}")
            try:
                process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
                if process.stdout is None:
                    raise RuntimeError("Unable to capture mpv output")

                stdout = process.stdout

                def log_output() -> None:
                    with stdout:
                        for line in stdout:
                            logger.info(f"[mpv] {line.rstrip()}")

                output_thread = Thread(target=log_output, daemon=True)
                output_thread.start()
                try:
                    return_code = process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    output_thread.join()
                    logger.warning(
                        f"mpv audio extraction attempt {attempt}/2 timed out "
                        f"after {timeout} seconds"
                    )
                    if attempt < 2:
                        time.sleep(2)
                    continue
                output_thread.join()

                if return_code != 0:
                    logger.warning(
                        f"mpv audio extraction attempt {attempt}/2 failed "
                        f"(rc={return_code})"
                    )
                    if attempt < 2:
                        time.sleep(2)
                    continue

                if wav_path.exists() and wav_path.stat().st_size > 44:
                    logger.info(f"Saved extracted WAV audio to {wav_path} ({wav_path.stat().st_size} bytes)")
                    return True
            except Exception as e:
                logger.warning(f"mpv audio extraction attempt {attempt}/2 failed: {e}")
                if attempt < 2:
                    time.sleep(2)
        return False

    def _serialize_speech(
        self,
        wav_path: Path,
        max_duration_seconds: int,
    ) -> Path | None:
        ffsubsync_executable = Path(sys.executable).with_name(
            "ffsubsync.exe" if sys.platform == "win32" else "ffsubsync"
        )
        speech_path = wav_path.with_suffix(".npz")
        speech_path.unlink(missing_ok=True)
        serialize_args = [
            str(ffsubsync_executable),
            str(wav_path),
            "--serialize-speech",
            "--max-duration-seconds",
            str(max_duration_seconds),
        ]

        try:
            subprocess.run(
                serialize_args,
                check=True,
                timeout=180,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            logger.error(f"Speech extraction exceeded the 180-second timeout for {wav_path.name}")
            return None
        except subprocess.CalledProcessError as error:
            output = (error.stderr or error.stdout or "").strip()
            logger.error(f"Speech extraction failed for {wav_path.name}: {output}")
            return None
        except OSError as error:
            logger.error(f"Unable to run ffsubsync speech extraction: {error}")
            return None

        if not speech_path.is_file():
            logger.error(
                f"ffsubsync completed without creating serialized speech at {speech_path}"
            )
            return None

        logger.info(f"Serialized speech once to {speech_path}")
        return speech_path

    def _sync(
        self,
        speech_path: Path,
        subtitle_path: Path,
        output_path: Path,
    ) -> float | None:
        start_time = time.time()

        ffsubsync_executable = Path(sys.executable).with_name(
            "ffsubsync.exe" if sys.platform == "win32" else "ffsubsync"
        )
        sync_args = [
            str(ffsubsync_executable),
            str(speech_path),
            "-i",
            str(subtitle_path),
            "-o",
            str(output_path),
            "--skip-sync-on-low-quality",
            # "--gss",
            # "--skip-intro-outro",
        ]

        try:
            result = subprocess.run(
                sync_args,
                check=True,
                timeout=60,
                capture_output=True,
                text=True,
            )
        except subprocess.TimeoutExpired:
            logger.error(f"Subtitle sync exceeded the 60-second timeout for {subtitle_path.name}")
            return None
        except subprocess.CalledProcessError as error:
            output = (error.stderr or error.stdout or "").strip()
            logger.error(f"Sync failed for {subtitle_path.name}: {output}")
            return None
        except OSError as error:
            logger.error(f"Unable to run ffsubsync for {subtitle_path.name}: {error}")
            return None

        output = f"{result.stdout}\n{result.stderr}"
        if "low-quality alignment (" in output.lower():
            logger.warning(
                f"Rejected low-quality sync for {subtitle_path.name}; "
                "keeping this subtitle unsynced"
            )
            return None

        scores = re.findall(
            r"\bscore:\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+))",
            output,
            re.IGNORECASE,
        )
        if not scores:
            logger.error(f"ffsubsync did not report a score for {subtitle_path.name}")
            return None

        score = float(scores[-1])
        logger.info(
            f"Synced {subtitle_path.name} with score {score:.3f} "
            f"in {time.time() - start_time:.2f}s"
        )
        return score

    def sync_subtitles(
        self,
        imdb_id: str,
        response: WebResponse,
        media_type: str,
        start_seconds: int = 5,
    ) -> list[Subtitle]:
        if media_type not in {"movie", "series"}:
            raise ValueError("Media type must be either 'movie' or 'series'")
        if start_seconds < 0:
            raise ValueError("start_seconds cannot be negative")
        if not TUNNEL_URL:
            raise RuntimeError("TUNNEL_URL is not set. Please set it in the config.")

        stream_url = response["url"] if isinstance(response, dict) else response.url # type: ignore
        subtitles_list = (
            response["subtitles"] if isinstance(response, dict) else response.subtitles # type: ignore
        )
        url_hash = hashlib.sha256(stream_url.encode("utf-8")).hexdigest()[:4]
        self.cache_path.mkdir(parents=True, exist_ok=True)
        self.debug_path.mkdir(parents=True, exist_ok=True)
        max_duration_seconds = 10 * 60

        def unsynced_results() -> list[Subtitle]:
            return [
                subtitle
                if subtitle.get("synced", False)
                else Subtitle(
                    id=subtitle.get("id"),
                    lang=subtitle["lang"],
                    url=subtitle.get("url"),
                    label=subtitle["label"],
                    synced=False,
                    subtitleFileName=subtitle.get("subtitleFileName"),
                    releaseGroup="SUB-UNSYNCED",
                )
                for subtitle in subtitles_list
            ]

        if not subtitles_list:
            return []

        if self.keep_debug_files:
            wav_path = self.debug_path / f"{url_hash}.wav"
        else:
            fd, raw_wav = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            wav_path = Path(raw_wav)

        assert TUNNEL_URL and LOCAL_URL
        local_url = stream_url.replace(TUNNEL_URL, LOCAL_URL) + "&ignore_subtitles=1&keep_one_audio=1"
        try:
            extracted = self._extract_audio_with_mpv(
                media_url=local_url,
                wav_path=wav_path,
                duration_seconds=max_duration_seconds,
                start_seconds=start_seconds,
            )
            if not extracted:
                logger.error("Audio extraction failed; skipping subtitle sync")
                return unsynced_results()

            if start_seconds > 0:
                prepend_silence_to_wav(wav_path, start_seconds)
                logger.info(
                    f"Prepended {start_seconds}s of silence to extracted audio"
                )

            ffsubsync_duration_seconds = max_duration_seconds + start_seconds
            speech_path = self._serialize_speech(
                wav_path,
                ffsubsync_duration_seconds,
            )
            if speech_path is None:
                return unsynced_results()

            best_candidate: tuple[float, Subtitle, Path] | None = None
            with tempfile.TemporaryDirectory(
                prefix="subtitle_candidates_", dir=self.cache_path
            ) as temp_dir:
                candidate_dir = Path(temp_dir)
                for index, subtitle in enumerate(subtitles_list):
                    subtitle_file_name = subtitle.get("subtitleFileName")
                    suffix = (
                        Path(subtitle_file_name).suffix.lower()
                        if subtitle_file_name
                        else None
                    )
                    if not suffix:
                        url_suffix_match = re.search(
                            r"\.(?:srt|vtt|ass|ssa|sub|smi|sami|ttml|dfxp)(?=$|[?#])",
                            subtitle["url"],
                            re.IGNORECASE,
                        )
                        suffix = url_suffix_match.group(0).lower() if url_suffix_match else None

                    if suffix not in SUPPORTED_SUBTITLE_SUFFIXES:
                        logger.warning(
                            f"Unable to extract a supported subtitle suffix from "
                            f"{subtitle.get('subtitleFileName') or subtitle['url']!r}; "
                            "discarding subtitle"
                        )
                        continue

                    try:
                        resp = requests.get(subtitle["url"], timeout=30)
                        resp.raise_for_status()
                    except requests.RequestException as error:
                        logger.error(
                            f"Unable to download subtitle {subtitle.get('id')}: {error}"
                        )
                        continue

                    normalized_bytes = resp.text.replace("\r\n", "\n").encode("utf-8")
                    subtitle_path = candidate_dir / f"input_{index}{suffix}"
                    subtitle_path.write_bytes(normalized_bytes)
                    if self.keep_debug_files:
                        debug_sub_path = self.debug_path / (
                            f"{subtitle['lang']}_{subtitle['id']}_{url_hash}{suffix}"
                        )
                        debug_sub_path.write_bytes(normalized_bytes)
                        logger.info(f"Saved downloaded subtitle to {debug_sub_path}")

                    output_path = candidate_dir / f"synced_{index}.srt"
                    score = self._sync(
                        speech_path,
                        subtitle_path,
                        output_path,
                    )
                    if score is None or not output_path.is_file():
                        continue
                    if best_candidate is None or score > best_candidate[0]:
                        best_candidate = (score, subtitle, output_path)

                if best_candidate is None:
                    logger.error("No subtitles could be synchronized; returning unsynced subtitles")
                    return unsynced_results()

                score, subtitle, synced_path = best_candidate
                output_file = f"{subtitle['lang']}_{subtitle['id']}_{url_hash}.srt"
                output_path = self.cache_path / output_file
                shutil.copyfile(synced_path, output_path)
                logger.info(
                    f"Selected subtitle {subtitle.get('id')} with highest score "
                    f"{score:.3f}"
                )

                return [
                    Subtitle(
                        id=output_file,
                        lang=subtitle["lang"],
                        url=f"{TUNNEL_URL}/web/subtitles/{imdb_id.replace(':', '_')}/{output_file}",
                        label=subtitle["label"],
                        synced=True,
                        subtitleFileName=subtitle.get("subtitleFileName"),
                        releaseGroup="SUB-SYNCED",
                    )
                ]
        finally:
            if not self.keep_debug_files:
                wav_path.unlink(missing_ok=True)
                wav_path.with_suffix(".npz").unlink(missing_ok=True)
    

if __name__ == "__main__":
    hsl_url = """https://something.dpdns.org/stream.m3u8?url=https%3A%2F%2Fnorway-canary.bigbang.cymru%2Forigin_movie%2Fmovies%2Ftmdb-1288069-Tenzing-2026-v3%2Findex.m3u8.png%3Fexp%3D1796337000%26sig%3D1e93844ae9338c974c9004b226c4d6203ef09baaa86f6424f42ba4e246090013&headers=%7B%22referer%22%3A%20%22https%3A%2F%2Fembed.vidrift.net%2F%22%2C%20%22origin%22%3A%20%22https%3A%2F%2Fembed.vidrift.net%22%7D"""
    # sub_url = "https://subs5.strem.io/en/download/subencoding-stremio-utf8/src-api/file/1957293089"
    from app.external.opensubtitles import OpenSubtitles

    subs = OpenSubtitles().get_subtitles(
        imdb_id="tt6262770",
        type="movie",
        lang="eng"
        )

    from pprint import pprint
    synced_subs = Subtitles(keep_debug_files=True).sync_subtitles(
        imdb_id="",
        response=WebResponse( # type: ignore
            title="",
            name="",
            url=hsl_url,
            subtitles=subs,
            contentType=None,
            behaviorHints=None,
            cacheMaxAge=None,
            staleRevalidate=None,
            staleError=None
        ),
        media_type="movie"
    )

    pprint(synced_subs)