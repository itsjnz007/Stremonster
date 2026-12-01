import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, cast

import requests

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.config import (
    CACHE_DIR,
    LOCAL_URL,
    TUNNEL_URL,
    WHISPER_CPP_BIN,
    WHISPER_CPP_MODEL,
)
from app.core.logger import Logger
from app.core.multithreading import MultiThreading
from app.models.responses import Subtitle, WebResponse
import hashlib
import logging

logger = Logger("subtitles", logging.DEBUG)
WHISPER_SAMPLE_FRACTIONS: tuple[float, ...] = (0.2, 0.4, 0.6, 0.8)
WHISPER_SAMPLE_DURATION_SECONDS = 45
WHISPER_CPP_THREADS = 1
WHISPER_CPP_MAX_WORKERS = 2


@dataclass(frozen=True)
class _AudioSample:
    start_seconds: int
    duration_seconds: int


@dataclass(frozen=True)
class _TimedText:
    text: str
    start: float
    end: float


@dataclass(frozen=True)
class _Alignment:
    delay_seconds: float
    confidence: float
    match_size: int


@dataclass(frozen=True)
class _WhisperSyncCandidate:
    subtitle: Subtitle
    subtitle_text: str
    delay_seconds: float
    sample_count: int
    delay_std: float
    mean_confidence: float
    mean_match_size: float
    cue_count: int


class Subtitles:
    def __init__(self, keep_debug_files: bool = False) -> None:
        self.cache_path = Path(CACHE_DIR) / "subtitles"
        self.audio_cache_path = self.cache_path / "audio_segments"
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
        preferred_langs = "eng,en"
        cmd = [
            mpv_bin,
            media_url + "&ignore_subtitle=1",
            "--no-video",
            "--vo=null",
            "--ytdl=no",
            f"--alang={preferred_langs}",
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
        logger.debug(
            f"Extracting sample audio window at {start_seconds}s "
            f"for {duration_seconds}s into {wav_path}"
        )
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

    def _get_media_duration(self, media_url: str) -> float:
        ffprobe_bin = shutil.which("ffprobe")
        if not ffprobe_bin:
            raise RuntimeError("ffprobe is required to determine the media duration")

        logger.debug(f"Probing media duration with {ffprobe_bin}")
        command = [
            ffprobe_bin,
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=duration",
            "-of",
            "json",
            media_url + "&ignore_audio=1&ignore_subtitle=1",
        ]
        try:
            result = subprocess.run(
                command,
                check=True,
                timeout=60,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as error:
            details = (error.stderr or "").strip()
            raise RuntimeError(f"ffprobe could not determine media duration: {details}") from error
        except subprocess.TimeoutExpired as error:
            raise RuntimeError("ffprobe timed out while determining media duration") from error

        def as_json_object(value: Any) -> dict[str, object] | None:
            return cast(dict[str, object], value) if isinstance(value, dict) else None

        probe_result = as_json_object(json.loads(result.stdout))
        if probe_result is None:
            raise ValueError("ffprobe returned an invalid JSON object")

        def parse_duration(value: object) -> float | None:
            if not isinstance(value, (str, int, float)) or isinstance(value, bool):
                return None
            try:
                duration = float(value)
            except ValueError:
                return None
            return duration if duration > 0 and math.isfinite(duration) else None

        format_info = as_json_object(probe_result.get("format"))
        format_duration = (
            parse_duration(format_info.get("duration"))
            if format_info is not None
            else None
        )
        if format_duration is not None:
            logger.debug(f"ffprobe format duration: {format_duration:.3f}s")
            return format_duration

        streams = probe_result.get("streams")
        stream_durations: list[float] = []
        if isinstance(streams, list):
            for stream in cast(list[object], streams):
                stream_info = as_json_object(stream)
                if stream_info is None:
                    continue
                duration = parse_duration(stream_info.get("duration"))
                if duration is not None:
                    stream_durations.append(duration)
        if stream_durations:
            duration = max(stream_durations)
            logger.debug(
                f"ffprobe stream durations: {stream_durations}; using {duration:.3f}s"
            )
            return duration
        raise ValueError("ffprobe did not report a positive media duration")

    @staticmethod
    def _make_audio_samples(duration_seconds: float) -> list[_AudioSample]:
        if duration_seconds <= 0:
            logger.debug(f"Not creating audio samples for non-positive duration: {duration_seconds}")
            return []

        sample_duration = min(WHISPER_SAMPLE_DURATION_SECONDS, max(1, int(duration_seconds)))
        last_start = max(0, int(duration_seconds) - sample_duration)
        starts = {
            min(last_start, int(duration_seconds * fraction))
            for fraction in WHISPER_SAMPLE_FRACTIONS
        }
        samples = [
            _AudioSample(start, sample_duration)
            for start in sorted(starts)
        ]
        logger.debug(
            f"Media duration {duration_seconds:.3f}s; selected {len(samples)} Whisper "
            f"windows of {sample_duration}s: "
            f"{[sample.start_seconds for sample in samples]}"
        )
        return samples

    def _get_whisper_cpp_paths(self) -> tuple[str, Path]:
        whisper_cli = shutil.which(str(WHISPER_CPP_BIN))
        if not whisper_cli:
            raise FileNotFoundError(
                f"whisper.cpp CLI not found: {WHISPER_CPP_BIN}. "
                "Set WHISPER_CPP_BIN to the whisper-cli executable."
            )
        if not WHISPER_CPP_MODEL.is_file():
            raise FileNotFoundError(
                f"whisper.cpp model not found: {WHISPER_CPP_MODEL}. "
                "Set WHISPER_CPP_MODEL to the ggml model file."
            )
        logger.debug(
            f"Using whisper.cpp CLI {whisper_cli} with model {WHISPER_CPP_MODEL}"
        )
        return whisper_cli, WHISPER_CPP_MODEL

    def _transcribe_sample(
        self,
        media_url: str,
        sample: _AudioSample,
        whisper_cli: str,
        model_path: Path,
        stop_event: threading.Event,
    ) -> list[_TimedText] | None:
        if stop_event.is_set():
            return None

        self.audio_cache_path.mkdir(parents=True, exist_ok=True)
        fd, raw_wav_path = tempfile.mkstemp(
            prefix=f"segment_{sample.start_seconds}_",
            suffix=".wav",
            dir=self.audio_cache_path,
        )
        os.close(fd)
        wav_path = Path(raw_wav_path)
        output_srt = wav_path.with_suffix(".srt")
        try:
            extracted = self._extract_audio_with_mpv(
                media_url,
                wav_path,
                sample.start_seconds,
                sample.duration_seconds,
            )
            if not extracted:
                logger.debug(
                    f"Skipping Whisper sample at {sample.start_seconds}s because MPV "
                    "did not extract audio"
                )
                return None

            command = [
                whisper_cli,
                "-m",
                str(model_path),
                "-f",
                str(wav_path),
                "-l",
                "en",
                "-t",
                str(WHISPER_CPP_THREADS),
                "-osrt",
                "-of",
                str(wav_path.with_suffix("")),
                "-np",
            ]
            logger.debug(
                f"Running whisper.cpp for audio sample at {sample.start_seconds}s "
                f"with output {output_srt}"
            )
            try:
                subprocess.run(
                    command,
                    check=True,
                    timeout=300,
                    capture_output=True,
                    text=True,
                )
            except subprocess.CalledProcessError as error:
                details = (error.stderr or error.stdout or "").strip()
                raise RuntimeError(
                    f"whisper.cpp failed for sample at {sample.start_seconds}s: {details}"
                ) from error
            except subprocess.TimeoutExpired as error:
                raise RuntimeError(
                    f"whisper.cpp timed out for sample at {sample.start_seconds}s"
                ) from error

            if not output_srt.is_file():
                logger.debug(
                    f"whisper.cpp produced no SRT output for sample at {sample.start_seconds}s"
                )
                return None

            local_segments = self._parse_srt_cues(
                output_srt.read_text(encoding="utf-8-sig")
            )
            segments = [
                _TimedText(
                    text=segment.text,
                    start=sample.start_seconds + segment.start,
                    end=sample.start_seconds + segment.end,
                )
                for segment in local_segments
            ]
            if segments:
                logger.debug(
                    f"whisper.cpp sample at {sample.start_seconds}s produced "
                    f"{len(segments)} timed segments:\n"
                    f"{' '.join(segment.text for segment in segments)}"
                )
            else:
                logger.debug(
                    f"whisper.cpp sample at {sample.start_seconds}s produced no timed segments"
                )
            return segments or None
        finally:
            output_srt.unlink(missing_ok=True)
            if not self.keep_debug_files:
                wav_path.unlink(missing_ok=True)

    def _transcribe_media(self, media_url: str) -> list[list[_TimedText]]:
        samples = self._make_audio_samples(self._get_media_duration(media_url))
        if not samples:
            return []

        whisper_cli, model_path = self._get_whisper_cpp_paths()
        logger.debug(
            f"Starting whisper.cpp transcription for {len(samples)} samples "
            f"with up to {min(WHISPER_CPP_MAX_WORKERS, len(samples))} worker processes"
        )
        threadpool = MultiThreading(
            max_workers=min(WHISPER_CPP_MAX_WORKERS, len(samples))
        )
        tasks: list[Callable[[threading.Event], list[_TimedText] | None]] = []
        for sample in samples:
            def transcribe(
                stop_event: threading.Event,
                sample: _AudioSample = sample,
            ) -> list[_TimedText] | None:
                return self._transcribe_sample(
                    media_url,
                    sample,
                    whisper_cli,
                    model_path,
                    stop_event,
                )

            tasks.append(transcribe)
        try:
            transcripts = list(threadpool.get_all(tasks, delay_between=0.1))
            logger.debug(
                f"whisper.cpp returned timed transcripts for "
                f"{len(transcripts)}/{len(samples)} audio samples"
            )
            return transcripts
        finally:
            threadpool.executor.shutdown(wait=True)

    @staticmethod
    def _subtitle_suffix(subtitle_file_name: str | None, subtitle_url: str) -> str | None:
        suffix = Path(subtitle_file_name).suffix.lower() if subtitle_file_name else None
        if not suffix:
            url_suffix_match = re.search(
                r"\.(?:srt|vtt|ass|ssa|sub|smi|sami|ttml|dfxp)(?=$|[?#])",
                subtitle_url,
                re.IGNORECASE,
            )
            suffix = url_suffix_match.group(0).lower() if url_suffix_match else None
        return suffix

    @staticmethod
    def _parse_srt_cues(subtitle_text: str) -> list[_TimedText]:
        timestamp_pattern = re.compile(
            r"(?P<start>\d{1,2}:\d{2}:\d{2}[,.]\d{3})\s*-->\s*"
            r"(?P<end>\d{1,2}:\d{2}:\d{2}[,.]\d{3})"
        )

        def to_seconds(timestamp: str) -> float:
            hours, minutes, seconds = timestamp.replace(",", ".").split(":")
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)

        cues: list[_TimedText] = []
        for block in re.split(r"\r?\n\s*\r?\n", subtitle_text.strip()):
            lines = block.splitlines()
            for index, line in enumerate(lines):
                match = timestamp_pattern.search(line)
                if not match:
                    continue
                text = " ".join(part.strip() for part in lines[index + 1 :] if part.strip())
                if text:
                    cues.append(
                        _TimedText(
                            text=text,
                            start=to_seconds(match.group("start")),
                            end=to_seconds(match.group("end")),
                        )
                    )
                break
        return cues

    @staticmethod
    def _text_with_time_map(chunks: list[_TimedText]) -> tuple[str, list[float]]:
        full_text = ""
        index_map: list[float] = []
        for chunk in chunks:
            normalized = re.sub(r"[^a-z0-9\s]", " ", chunk.text.lower())
            normalized = re.sub(r"\s+", " ", normalized).strip()
            if not normalized:
                continue

            duration = chunk.end - chunk.start
            for index, character in enumerate(normalized):
                timestamp = (
                    chunk.start
                    if len(normalized) == 1
                    else chunk.start + (index / (len(normalized) - 1)) * duration
                )
                full_text += character
                index_map.append(timestamp)
            full_text += " "
            index_map.append(chunk.end)

        return full_text.strip(), index_map

    @staticmethod
    def _format_timestamp(seconds: float) -> str:
        milliseconds = max(0, round(seconds * 1000))
        hours, remainder = divmod(milliseconds, 3_600_000)
        minutes, remainder = divmod(remainder, 60_000)
        seconds_part, millis = divmod(remainder, 1_000)
        return f"{hours:02d}:{minutes:02d}:{seconds_part:02d}.{millis:03d}"

    @classmethod
    def _calculate_alignment(
        cls,
        transcript: list[_TimedText],
        subtitle_cues: list[_TimedText],
    ) -> _Alignment | None:
        if not transcript:
            logger.debug("Skipping alignment: transcript has no words")
            return None

        start_window = transcript[0].start - 120
        end_window = transcript[-1].end + 120
        relevant_cues = [
            cue
            for cue in subtitle_cues
            if cue.end >= start_window and cue.start <= end_window
        ]
        logger.debug(
            f"Matching transcript window {start_window:.2f}-{end_window:.2f}s "
            f"against {len(relevant_cues)}/{len(subtitle_cues)} subtitle cues"
        )
        subtitle_text, subtitle_times = cls._text_with_time_map(relevant_cues)
        transcript_text, transcript_times = cls._text_with_time_map(transcript)
        if not subtitle_text or not transcript_text:
            logger.debug(
                "Skipping alignment because normalized subtitle or transcript text is empty"
            )
            return None

        match = SequenceMatcher(
            None,
            subtitle_text,
            transcript_text,
            autojunk=False,
        ).find_longest_match(0, len(subtitle_text), 0, len(transcript_text))
        if match.size <= 15:
            logger.debug(
                f"Rejecting short text match ({match.size} characters; minimum is 16)"
            )
            return None

        subtitle_start = subtitle_times[match.a]
        subtitle_end = subtitle_times[match.a + match.size - 1]
        transcript_start = transcript_times[match.b]
        transcript_end = transcript_times[match.b + match.size - 1]
        start_delta = transcript_start - subtitle_start
        end_delta = transcript_end - subtitle_end
        delay = (start_delta + end_delta) / 2
        confidence = match.size / len(transcript_text)
        matched_transcript = " ".join(
            word.text.strip()
            for word in transcript
            if word.end >= transcript_start and word.start <= transcript_end
        )
        matched_cues = [
            cue.text
            for cue in relevant_cues
            if cue.end >= subtitle_start and cue.start <= subtitle_end
        ]
        logger.debug(
            "Whisper/subtitle comparison\n"
            f"  Audio timestamp   : {cls._format_timestamp(transcript_start)} - "
            f"{cls._format_timestamp(transcript_end)}\n"
            f"  Whisper extracted : {matched_transcript or '<no word text>'}\n"
            f"  Subtitle timestamp: {cls._format_timestamp(subtitle_start)} - "
            f"{cls._format_timestamp(subtitle_end)}\n"
            f"  Subtitle text     : {' | '.join(matched_cues) or '<no matching cue>'}\n"
            f"  Match             : {match.size} characters, "
            f"confidence={confidence:.3f}; "
            f"start delta={start_delta:+.2f}s, end delta={end_delta:+.2f}s, "
            f"offset={delay:+.2f}s"
        )
        return _Alignment(
            delay_seconds=delay,
            confidence=confidence,
            match_size=match.size,
        )

    @staticmethod
    def _shift_srt_times(subtitle_text: str, delay_seconds: float) -> str:
        timestamp_pattern = re.compile(
            r"(?P<start>\d{1,2}:\d{2}:\d{2}[,.]\d{3})\s*-->\s*"
            r"(?P<end>\d{1,2}:\d{2}:\d{2}[,.]\d{3})"
        )

        def to_milliseconds(timestamp: str) -> int:
            hours, minutes, seconds = timestamp.replace(",", ".").split(":")
            return round(
                (int(hours) * 3600 + int(minutes) * 60 + float(seconds) + delay_seconds)
                * 1000
            )

        def to_timestamp(milliseconds: int, separator: str) -> str:
            milliseconds = max(0, milliseconds)
            hours, remainder = divmod(milliseconds, 3_600_000)
            minutes, remainder = divmod(remainder, 60_000)
            seconds, millis = divmod(remainder, 1_000)
            return (
                f"{hours:02d}:{minutes:02d}:{seconds:02d}"
                f"{separator}{millis:03d}"
            )

        def replace_timestamps(match: re.Match[str]) -> str:
            start_separator = "," if "," in match.group("start") else "."
            end_separator = "," if "," in match.group("end") else "."
            start = to_milliseconds(match.group("start"))
            end = max(start, to_milliseconds(match.group("end")))
            return (
                f"{to_timestamp(start, start_separator)} --> "
                f"{to_timestamp(end, end_separator)}"
            )

        return timestamp_pattern.sub(replace_timestamps, subtitle_text)

    def _evaluate_whisper_candidate(
        self,
        subtitle: Subtitle,
        transcripts: list[list[_TimedText]],
    ) -> _WhisperSyncCandidate | None:
        suffix = self._subtitle_suffix(subtitle.get("subtitleFileName"), subtitle["url"])
        if suffix != ".srt":
            logger.debug(
                f"Skipping subtitle {subtitle.get('id')} ({suffix or 'unknown format'}): "
                "Whisper alignment requires SRT"
            )
            return None

        logger.debug(
            f"Evaluating subtitle candidate {subtitle['id']} "
            f"({subtitle.get('label') or subtitle.get('subtitleFileName')})"
        )
        response = requests.get(subtitle["url"], timeout=30)
        response.raise_for_status()
        subtitle_text = response.text.replace("\r\n", "\n")
        subtitle_cues = self._parse_srt_cues(subtitle_text)
        logger.debug(
            f"Downloaded subtitle candidate {subtitle['id']}: "
            f"{len(subtitle_cues)} parseable cues"
        )
        alignments: list[_Alignment] = []
        for sample_index, transcript in enumerate(transcripts, start=1):
            alignment = self._calculate_alignment(transcript, subtitle_cues)
            if alignment is None:
                logger.debug(
                    f"Candidate {subtitle['id']} did not match audio sample "
                    f"{sample_index}/{len(transcripts)}"
                )
                continue
            logger.debug(
                f"Candidate {subtitle['id']} sample {sample_index}: "
                f"offset={alignment.delay_seconds:+.2f}s, "
                f"confidence={alignment.confidence:.3f}, "
                f"match={alignment.match_size} characters"
            )
            alignments.append(alignment)
        if not alignments:
            logger.debug(f"Candidate {subtitle['id']} had no valid Whisper text matches")
            return None

        delay = statistics.median(alignment.delay_seconds for alignment in alignments)
        delay_std = statistics.pstdev(
            alignment.delay_seconds for alignment in alignments
        )
        mean_confidence = statistics.mean(
            alignment.confidence for alignment in alignments
        )
        mean_match_size = statistics.mean(
            alignment.match_size for alignment in alignments
        )
        logger.debug(
            f"Candidate {subtitle['id']} summary: offsets="
            f"{[round(alignment.delay_seconds, 3) for alignment in alignments]}, "
            f"median={delay:+.3f}s, spread={delay_std:.3f}s, "
            f"mean confidence={mean_confidence:.3f}, "
            f"mean match={mean_match_size:.1f} chars"
        )
        return _WhisperSyncCandidate(
            subtitle=subtitle,
            subtitle_text=subtitle_text,
            delay_seconds=delay,
            sample_count=len(alignments),
            delay_std=delay_std,
            mean_confidence=mean_confidence,
            mean_match_size=mean_match_size,
            cue_count=len(subtitle_cues),
        )

    def sync_subtitles(
        self,
        imdb_id: str,
        response: WebResponse,
        media_type: str,
    ) -> list[Subtitle]:
        if media_type not in {"movie", "series"}: raise ValueError("Media type must be either 'movie' or 'series'")
        if not TUNNEL_URL: raise RuntimeError("TUNNEL_URL is not set. Please set it in the config.")

        stream_url = response["url"] if isinstance(response, dict) else response.url # type: ignore
        subtitles_list = (
            response["subtitles"] if isinstance(response, dict) else response.subtitles # type: ignore
        )
        url_hash = hashlib.sha256(stream_url.encode("utf-8")).hexdigest()[:4]
        logger.debug(
            f"Starting Whisper subtitle sync for {imdb_id}; "
            f"{len(subtitles_list)} candidates, media type={media_type}"
        )

        already_synced: list[Subtitle] = []
        unsynced_subtitles: list[Subtitle] = []
        sync_candidates: list[_WhisperSyncCandidate] = []
        pending_subtitles = [
            subtitle
            for subtitle in subtitles_list
            if not subtitle.get("synced", False)
        ]
        transcripts: list[list[_TimedText]] = []
        if any(
            self._subtitle_suffix(
                subtitle.get("subtitleFileName"),
                subtitle["url"],
            ) == ".srt"
            for subtitle in pending_subtitles
        ):
            local_url = stream_url.replace(TUNNEL_URL, LOCAL_URL) if LOCAL_URL else stream_url
            try:
                transcripts = self._transcribe_media(local_url)
            except (ImportError, OSError, RuntimeError, ValueError, requests.RequestException) as error:
                logger.error(f"Whisper transcription failed; subtitles will remain unsynced: {error}")
            if not transcripts:
                logger.warning("Whisper produced no usable transcripts; subtitles will remain unsynced")
        else:
            logger.debug("No pending SRT subtitles found; skipping Whisper transcription")

        for subtitle in subtitles_list:
            if subtitle.get("synced", False):
                already_synced.append(subtitle)
                continue

            logger.info(f"Syncing subtitles for {imdb_id}")
            if transcripts:
                try:
                    candidate = self._evaluate_whisper_candidate(subtitle, transcripts)
                    if candidate is not None:
                        sync_candidates.append(candidate)
                except (OSError, requests.RequestException, ValueError) as error:
                    logger.error(f"Whisper subtitle alignment failed; leaving it unsynced: {error}")
            if not transcripts or not any(
                candidate.subtitle is subtitle for candidate in sync_candidates
            ):
                unsynced_subtitles.append(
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

        if sync_candidates:
            ranked_candidates = sorted(
                sync_candidates,
                key=lambda candidate: (
                    -candidate.sample_count,
                    candidate.delay_std,
                    -candidate.mean_confidence,
                    -candidate.mean_match_size,
                ),
            )
            logger.debug(
                "Whisper candidate ranking priorities: more matched samples, "
                "lower offset spread, higher mean confidence, then longer text match"
            )
            for rank, candidate in enumerate(ranked_candidates, start=1):
                logger.debug(
                    f"Candidate rank {rank}: id={candidate.subtitle['id']}, "
                    f"label={candidate.subtitle.get('label')!r}, "
                    f"samples={candidate.sample_count}, "
                    f"offset spread={candidate.delay_std:.3f}s, "
                    f"mean confidence={candidate.mean_confidence:.3f}, "
                    f"mean match={candidate.mean_match_size:.1f} chars, "
                    f"cues={candidate.cue_count}"
                )
            best = ranked_candidates[0]
            subtitle = best.subtitle
            output_file = f"{subtitle['lang']}_{subtitle['id']}_{url_hash}.srt"
            output_path = self.cache_path / output_file
            output_path.parent.mkdir(parents=True, exist_ok=True)
            logger.debug(
                f"Applying subtitle timing adjustment: offset={best.delay_seconds:+.3f}s, "
                "stretch=1.000 (stretch is not estimated; offset-only sync), "
                f"sample offsets were summarized across {best.sample_count} matches"
            )
            output_path.write_text(
                self._shift_srt_times(best.subtitle_text, best.delay_seconds),
                encoding="utf-8",
            )
            logger.info(
                f"Selected subtitle {subtitle['id']} as the best Whisper match "
                f"({best.sample_count} samples, {best.delay_std:.2f}s delay spread)"
            )
            logger.debug(
                f"Wrote {best.cue_count} aligned subtitle cues to {output_path}"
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

        if already_synced:
            return [already_synced[0]]
        return unsynced_subtitles
    

if __name__ == "__main__":
    from app.external.opensubtitles import OpenSubtitles
    hsl_url = """https://something.dpdns.org/stream.m3u8?url=https%3A%2F%2Fnorway-canary.bigbang.cymru%2Forigin_movie%2Fmovies%2Ftmdb-1288069-Tenzing-2026-v3%2Findex.m3u8.png%3Fexp%3D1796250600%26sig%3D1acab91c1025a31be221b55ac301839cb5e2ff7eddcb5e8c1a75d2f780629d48&headers=%7B%22referer%22%3A%20%22https%3A%2F%2Fembed.vidrift.net%2F%22%2C%20%22origin%22%3A%20%22https%3A%2F%2Fembed.vidrift.net%22%7D"""
    imdb_id = "tt6262770"
    subtitles = OpenSubtitles().get_subtitles(imdb_id, "movie", lang="eng")
    response: WebResponse = {
        "title": "subtitle alignment test",
        "name": "subtitle alignment test",
        "url": hsl_url,
        "headers": {},
        "subtitles": subtitles,
        "contentType": None,
        "behaviorHints": None,
        "cacheMaxAge": None,
        "staleRevalidate": None,
        "staleError": None,
    }
    from pprint import pprint
    pprint(Subtitles(keep_debug_files=True).sync_subtitles(imdb_id, response, "movie"))