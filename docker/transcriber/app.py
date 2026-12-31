"""Small internal API around an offline FunASR ONNX transcription pipeline."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
import subprocess
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Literal, Protocol

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

MEDIA_ROOT = Path(os.getenv("DTK_TRANSCRIBER_MEDIA_ROOT", "/var/lib/dtk/media"))
#: Where extracted keyframes are written. A volume of its own rather than a
#: directory inside MEDIA_ROOT: the media volume is mounted read-only here on
#: purpose (see the compose file), and the component that parses untrusted
#: media should not be able to overwrite the archive it reads.
KEYFRAME_ROOT = Path(os.getenv("DTK_TRANSCRIBER_KEYFRAME_ROOT", "/var/lib/dtk/keyframes"))
MODEL_PATH = Path(os.getenv("DTK_TRANSCRIBER_MODEL_DIR", "/models/funasr"))
TOKEN = os.getenv("DTK_TRANSCRIBER_TOKEN", "")
WORKERS = max(1, int(os.getenv("DTK_TRANSCRIBER_WORKERS", "1")))
QUEUE_SIZE = max(1, int(os.getenv("DTK_TRANSCRIBER_QUEUE", "8")))
JOB_HISTORY_SIZE = max(
    WORKERS + QUEUE_SIZE,
    1,
    int(os.getenv("DTK_TRANSCRIBER_JOB_HISTORY", "64")),
)
THREADS = max(1, int(os.getenv("DTK_TRANSCRIBER_THREADS", "2")))
PROGRESS_LOG_SECONDS = max(5.0, float(os.getenv("DTK_TRANSCRIBER_PROGRESS_LOG_SECONDS", "30")))
#: The worker gives up on a job after this long, so a decode still running past
#: it has no caller left. It is also what stops one file ffmpeg cannot finish
#: from holding a worker until the container restarts.
DECODE_TIMEOUT_SECONDS = max(60, int(os.getenv("DTK_TRANSCRIBER_TIMEOUT_SECONDS", "3600")))
#: Two candidates closer together than this are the same shot: a cut is
#: detected on several adjacent frames, and a periodic tick can land on one that
#: scene detection already chose. One second is short enough to keep a genuinely
#: fast montage and long enough to stop a cut from spending the frame budget.
KEYFRAME_MIN_GAP_MS = 1000
#: Keyframes are for a multimodal model to look at, not for a retina display: a
#: 768-pixel wide JPEG is a fraction of a megabyte and still reads code, slides
#: and charts. The width cap matters because the frame count is bounded and the
#: resolution otherwise is whatever the platform served.
KEYFRAME_MAX_WIDTH = 768
KEYFRAME_JPEG_QUALITY = 4
MODEL_NAME = "paraformer-zh-large-onnx-int8"
NORMALIZER_NAME = "wetext-zh-itn-0.1.8"
VALID_FAILURE_POLICIES = frozenset({"fallback", "fail"})
_policy_value = os.getenv("DTK_TRANSCRIBER_NORMALIZATION_FAILURE_POLICY", "fallback").lower()
POLICY_ERROR = (
    "DTK_TRANSCRIBER_NORMALIZATION_FAILURE_POLICY must be fallback or fail"
    if _policy_value not in VALID_FAILURE_POLICIES
    else ""
)
DEFAULT_FAILURE_POLICY: Literal["fallback", "fail"] = (
    "fail" if _policy_value == "fail" else "fallback"
)
log = logging.getLogger("uvicorn.error.transcriber")
log.setLevel(logging.INFO)


def _safe_error(exc: BaseException) -> str:
    message = str(exc).replace(str(MEDIA_ROOT), "<media-root>")
    message = message.replace(str(KEYFRAME_ROOT), "<keyframe-root>")
    return message.replace(str(MODEL_PATH), "<model-root>")[:300]


ProgressCallback = Callable[[float, float], None]
StageCallback = Callable[[str], None]
SegmentCallback = Callable[[str], None]


class NormalizationFailed(RuntimeError):
    pass


class JobCancelled(Exception):
    """Raised from a progress callback to stop a backend whose job was cancelled."""


class Backend(Protocol):
    def transcribe(
        self,
        path: Path,
        normalize: bool,
        normalization_failure_policy: str,
        progress: ProgressCallback | None = None,
        stage: StageCallback | None = None,
        segment: SegmentCallback | None = None,
    ) -> dict[str, Any]: ...


def _first_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "preds", "value"):
            if key in value:
                return _first_text(value[key])
    if isinstance(value, list | tuple) and value:
        return _first_text(value[0])
    return ""


def _segments(value: Any) -> list[tuple[int, int]]:
    if isinstance(value, dict):
        for key in ("segments", "value", "timestamps"):
            if key in value:
                return _segments(value[key])
        return []
    if not isinstance(value, list | tuple) or not value:
        return []
    if len(value) == 1 and isinstance(value[0], list | tuple | dict):
        nested = _segments(value[0])
        if nested:
            return nested
    found: list[tuple[int, int]] = []
    for item in value:
        if isinstance(item, list | tuple) and len(item) >= 2:
            try:
                start, end = int(item[0]), int(item[1])
            except (TypeError, ValueError):
                continue
            if 0 <= start < end:
                found.append((start, end))
    return found


class FunASRBackend:
    def __init__(self) -> None:
        from funasr_onnx import CT_Transformer, Fsmn_vad, Paraformer
        from imageio_ffmpeg import get_ffmpeg_exe
        from wetext import Normalizer

        # Resolve and execute `-version` during backend startup. A wheel missing
        # its platform binary therefore degrades health immediately instead of
        # failing only after a user submits a transcription.
        self._ffmpeg_exe = get_ffmpeg_exe()
        common = {"device_id": -1, "quantize": True, "intra_op_num_threads": THREADS}
        self._asr = Paraformer(str(MODEL_PATH / "asr"), batch_size=1, **common)
        self._vad = Fsmn_vad(str(MODEL_PATH / "vad"), batch_size=1, **common)
        self._punc = CT_Transformer(str(MODEL_PATH / "punc"), **common)
        self._normalizer = Normalizer(
            lang="zh",
            operator="itn",
            enable_0_to_9=False,
            traditional_to_simple=True,
            full_to_half=False,
        )

    def _decode(self, path: Path) -> Any:
        import numpy as np

        try:
            completed = subprocess.run(
                [
                    self._ffmpeg_exe,
                    "-v",
                    "error",
                    "-nostdin",
                    "-i",
                    str(path),
                    "-map",
                    "0:a:0",
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-f",
                    "f32le",
                    "-",
                ],
                check=False,
                capture_output=True,
                timeout=DECODE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(
                f"ffmpeg timed out after {DECODE_TIMEOUT_SECONDS}s decoding the audio track"
            ) from None
        if completed.returncode != 0:
            detail = completed.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                detail or "ffmpeg could not decode the first audio track"
            )
        return np.frombuffer(completed.stdout, dtype=np.float32).copy()

    def transcribe(
        self,
        path: Path,
        normalize: bool,
        normalization_failure_policy: str,
        progress: ProgressCallback | None = None,
        stage: StageCallback | None = None,
        segment: SegmentCallback | None = None,
    ) -> dict[str, Any]:
        if stage:
            stage("decode")
        audio = self._decode(path)
        duration = len(audio) / 16000.0
        if progress:
            progress(0.0, duration)
        if not len(audio):
            return self._result("", duration, normalize, False, None)

        if stage:
            stage("vad")
        intervals = _segments(self._vad(audio))
        if not intervals:
            return self._result("", duration, normalize, False, None)

        if stage:
            stage("asr")
        parts: list[str] = []
        for start_ms, end_ms in intervals:
            start = max(0, round(start_ms * 16))
            end = min(len(audio), round(end_ms * 16))
            if end <= start:
                continue
            text = _first_text(self._asr(audio[start:end])).strip()
            if text:
                parts.append(text)
                if segment:
                    # This is deliberately the raw, append-only ASR fragment.
                    # Punctuation and ITN run over the whole transcript later,
                    # so callers must treat it as provisional until the job is
                    # done.
                    segment(text)
            if progress:
                progress(min(duration, end_ms / 1000.0), duration)

        raw_text = "".join(parts).strip()
        if raw_text:
            if stage:
                stage("punctuation")
            punctuated = _first_text(self._punc(raw_text)).strip() or raw_text
        else:
            punctuated = ""

        if not normalize or not punctuated:
            return self._result(punctuated, duration, normalize, False, None)
        if stage:
            stage("normalization")
        try:
            normalized = str(self._normalizer.normalize(punctuated)).strip()
        except Exception as exc:
            if normalization_failure_policy == "fail":
                raise NormalizationFailed("NORMALIZATION_FAILED") from exc
            return self._result(
                punctuated, duration, True, False, "NORMALIZATION_FAILED"
            )
        return self._result(normalized, duration, True, True, None)

    @staticmethod
    def _result(
        text: str,
        duration: float,
        requested: bool,
        applied: bool,
        error: str | None,
    ) -> dict[str, Any]:
        return {
            "text": text,
            "duration_ms": round(duration * 1000),
            "normalization_requested": requested,
            "normalization_applied": applied,
            "normalizer": NORMALIZER_NAME if requested else None,
            "normalization_error": error,
        }


class KeyframeRequest(BaseModel):
    """How many frames to keep, and what makes a frame worth keeping.

    Absent from a job request means no keyframes, which is the default: the
    extraction is extra work and extra bytes on a volume, and a caller that does
    not ask for it pays for neither.

    The defaults are the ones the API sends, and
    `tests/unit/test_transcriber_sidecar.py` pins the two together: a sidecar
    whose defaults drifted would extract a different set of frames than the
    document said.
    """

    model_config = ConfigDict(extra="forbid")
    #: The hard ceiling. A three-minute clip with a periodic tick every ten
    #: seconds and a dozen cuts asks for about thirty; a longer one is thinned
    #: rather than refused.
    max_frames: int = Field(default=32, ge=1, le=128)
    #: The fallback tick. Scene detection finds cuts, and a talking-head video
    #: has almost none - without this a slide that changed one line would be
    #: missed, because the scene score stays low.
    interval_ms: int = Field(default=10_000, ge=1_000, le=600_000)
    #: ffmpeg's scene score above which a frame is a change of shot. 0.3 is the
    #: value the ffmpeg documentation uses for its own example; below about 0.1
    #: a pan reads as a cut.
    scene_threshold: float = Field(default=0.30, ge=0.05, le=1.0)


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    download_id: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    )
    path: str = Field(min_length=1, max_length=1024)
    normalize: bool = True
    normalization_failure_policy: Literal["fallback", "fail"] = DEFAULT_FAILURE_POLICY
    model: Literal["paraformer-zh-large-onnx-int8"] = "paraformer-zh-large-onnx-int8"
    keyframes: KeyframeRequest | bool | None = None

    @field_validator("keyframes", mode="after")
    @classmethod
    def _keyframe_shorthand(
        cls, value: KeyframeRequest | bool | None
    ) -> KeyframeRequest | None:
        """`true` asks for the defaults and `false` for none, as the API does.

        The worker always sends the settings it stored, so this is for the one
        caller who reaches the sidecar directly; refusing `true` there would be
        a 422 that explains nothing.
        """
        if value is True:
            return KeyframeRequest()
        if value is False:
            return None
        return value


def _validate_models() -> None:
    for component in ("asr", "vad", "punc"):
        directory = MODEL_PATH / component
        for name in ("model_quant.onnx", "config.yaml"):
            if not (directory / name).is_file():
                raise RuntimeError(f"offline {component} model is missing {name}")


def _ffmpeg_exe() -> str:
    """The ffmpeg binary the image ships, resolved on demand.

    `imageio-ffmpeg` bundles one in its wheel and the image deliberately
    installs no system ffmpeg, so this is the only one the container has.
    Resolved at use rather than at import: the tests import this module in a
    checkout where the wheel is not installed.
    """
    from imageio_ffmpeg import get_ffmpeg_exe

    return get_ffmpeg_exe()


def _keyframe_root_writable() -> bool:
    """Whether the keyframe volume is mounted, for the startup log line.

    A missing mount is the one way to configure this feature wrong, and it
    would otherwise surface as a `keyframes_error` on the first job that asked.
    """
    try:
        KEYFRAME_ROOT.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    return os.access(KEYFRAME_ROOT, os.W_OK)


def _media_file(relative: str) -> Path:
    """Resolve a caller's path inside the media root, or refuse it.

    Normalize, then check the prefix. The first version resolved the path and
    called relative_to, which is just as safe, and CodeQL reported it as path
    injection on the PR that added this file: it recognizes this shape as a
    sanitizer and not that one. Symlinks are resolved before the check, so a
    link inside the root that points out of it is still refused.
    """
    if os.path.isabs(relative) or ".." in Path(relative).parts:
        raise HTTPException(
            status_code=400, detail="path must be relative to the media root"
        )
    root = os.path.realpath(MEDIA_ROOT)
    candidate = os.path.realpath(os.path.join(root, relative))
    if not candidate.startswith(root + os.sep):
        raise HTTPException(
            status_code=400, detail="media path is unavailable or escapes root"
        )
    if not os.path.isfile(candidate):
        raise HTTPException(status_code=400, detail="media path is not a file")
    return Path(candidate)


def _loggable(value: object) -> str:
    """One log line per event, whatever a caller put in a field.

    The ids logged here are pattern-checked by the request model, so this
    changes nothing for a valid request; it exists so that no field taken from
    a request can start a forged line, which is what CodeQL asks of log calls.
    """
    return str(value).replace("\r", " ").replace("\n", " ")


#: `metadata=print` writes one `frame:… pts:… pts_time:…` line per frame that
#: reached it - which, after `select`, is one per selected frame - followed by
#: the `lavfi.scene_score=…` line that selected it.
_PTS_TIME = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")
_DURATION = re.compile(r"Duration:\s*(\d+):(\d\d):(\d\d(?:\.\d+)?)")


def _scene_times_ms(output: str) -> list[int]:
    """The timestamps ffmpeg's scene filter selected, in milliseconds."""
    times: list[int] = []
    for match in _PTS_TIME.finditer(output):
        times.append(round(float(match.group(1)) * 1000))
    return times


def _duration_ms(errors: str) -> int:
    """The clip's length from ffmpeg's own header line, or 0 when it is absent.

    A stream whose length ffmpeg cannot know - an image, a truncated file -
    prints no `Duration:` line. 0 is not a length: the caller falls back to the
    duration the speech decode measured, and without that only scene detection
    can produce frames.
    """
    match = _DURATION.search(errors)
    if match is None:
        return 0
    hours, minutes, seconds = match.groups()
    return round((int(hours) * 3600 + int(minutes) * 60 + float(seconds)) * 1000)


def plan_keyframes(
    scene_times_ms: list[int], duration_ms: int, options: KeyframeRequest
) -> list[int]:
    """Choose which frames to extract, as timestamps in milliseconds.

    Three rules, in the order they were decided:

    1. **Scene changes first.** A frame whose scene score clears the threshold
       is a new shot, and in a knowledge video that is where a slide, a code
       block or a chart changes. The threshold is what makes this a dedupe: a
       frame that looks like the one before it never scores high enough to be
       selected at all.
    2. **A periodic tick underneath.** A talking head has almost no cuts, and a
       slide whose wording changed scores far below any usable threshold, so
       every `interval_ms` a frame is taken regardless.
    3. **One frame per second at most, then the cap.** A cut is detected on
       several adjacent frames and a tick can land on a frame already chosen, so
       candidates closer than `KEYFRAME_MIN_GAP_MS` collapse into the first of
       them. Over `max_frames` the survivors are thinned evenly rather than
       truncated, which keeps the end of the video.
    """
    if duration_ms <= 0 and not scene_times_ms:
        return []
    candidates = set(scene_times_ms)
    if duration_ms > 0:
        candidates.update(range(0, duration_ms, options.interval_ms))
    kept: list[int] = []
    for time_ms in sorted(candidates):
        if time_ms < 0 or (duration_ms > 0 and time_ms >= duration_ms):
            continue
        if kept and time_ms - kept[-1] < KEYFRAME_MIN_GAP_MS:
            continue
        kept.append(time_ms)
    if len(kept) <= options.max_frames:
        return kept
    last = len(kept) - 1
    span = options.max_frames - 1
    if span == 0:
        return [kept[0]]
    return [kept[round(index * last / span)] for index in range(options.max_frames)]


def _keyframe_dir(relative_dir: str) -> Path:
    """The directory a post's frames live in, inside the keyframe root.

    Mirrors the media layout (`<platform>/<author>/<content_id>`) so that a
    frame and the video it came from can be matched by eye, and so that
    re-transcribing a post overwrites its own frames rather than adding a
    second set beside them. Checked against the root the same way a media path
    is: the path arrives from the API, and a prefix check is what CodeQL reads
    as a sanitizer.
    """
    root = os.path.realpath(KEYFRAME_ROOT)
    candidate = os.path.realpath(os.path.join(root, relative_dir))
    if not candidate.startswith(root + os.sep):
        raise RuntimeError("keyframe directory escapes the keyframe root")
    return Path(candidate)


def _run_ffmpeg(
    command: list[str], *, timeout: int, run: Callable[..., Any] = subprocess.run
) -> Any:
    """One bounded ffmpeg call; the failure message names the binary, not the file."""
    try:
        completed = run(command, check=False, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"ffmpeg timed out after {timeout}s extracting keyframes") from None
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(detail or "ffmpeg could not extract a keyframe")
    return completed


def extract_keyframes(
    source: Path,
    relative_dir: str,
    options: KeyframeRequest,
    *,
    ffmpeg: str,
    duration_ms: int = 0,
    run: Callable[..., Any] = subprocess.run,
    check: Callable[[], None] | None = None,
) -> list[dict[str, Any]]:
    """Write a post's keyframes under the keyframe root and describe them.

    Returns `[{time_ms, path}]` with `path` relative to the keyframe root, so
    the caller never sees this container's own mount point. Frames of an
    earlier run are removed first: the set a transcription asked for is the set
    the record describes, and a shorter second run leaving older files behind
    would make the record wrong.

    `check` is called before each frame and is where a cancelled job stops;
    the extraction runs between frames, so a cancel costs at most one.
    """
    detect = _run_ffmpeg(
        [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-i",
            str(source),
            "-an",
            "-sn",
            "-vf",
            f"select='gt(scene,{options.scene_threshold:.3f})',metadata=print:file=-",
            "-f",
            "null",
            "-",
        ],
        timeout=DECODE_TIMEOUT_SECONDS,
        run=run,
    )
    measured = _duration_ms(detect.stderr.decode("utf-8", errors="replace"))
    times = plan_keyframes(
        _scene_times_ms(detect.stdout.decode("utf-8", errors="replace")),
        measured or max(0, duration_ms),
        options,
    )
    destination = _keyframe_dir(relative_dir)
    destination.mkdir(parents=True, exist_ok=True)
    for stale in destination.glob("frame-*.jpg*"):
        stale.unlink(missing_ok=True)
    frames: list[dict[str, Any]] = []
    for index, time_ms in enumerate(times, start=1):
        if check is not None:
            check()
        name = f"frame-{index:03d}.jpg"
        # Written under a temporary name and renamed into place, so a name that
        # exists is a whole JPEG: ffmpeg killed halfway leaves a truncated file,
        # and a reader that found it under the real name would have no way to
        # tell it from a complete one.
        partial = destination / f"{name}.part.jpg"
        _run_ffmpeg(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-ss",
                f"{time_ms / 1000:.3f}",
                "-i",
                str(source),
                "-an",
                "-frames:v",
                "1",
                "-vf",
                f"scale='min({KEYFRAME_MAX_WIDTH},iw)':-2",
                "-q:v",
                str(KEYFRAME_JPEG_QUALITY),
                "-y",
                str(partial),
            ],
            timeout=DECODE_TIMEOUT_SECONDS,
            run=run,
        )
        final = destination / name
        os.replace(partial, final)
        frames.append({"time_ms": time_ms, "path": f"{relative_dir}/{name}"})
    return frames


def create_app(backend: Backend | None = None) -> FastAPI:
    jobs: dict[str, dict[str, Any]] = {}
    terminal_jobs: OrderedDict[str, None] = OrderedDict()
    queue: asyncio.Queue[tuple[JobRequest, Path, dict[str, Any]]] = asyncio.Queue(
        maxsize=QUEUE_SIZE
    )
    state: dict[str, Any] = {"backend": backend, "detail": POLICY_ERROR, "ffmpeg": _ffmpeg_exe}

    def forget_job(job_id: str, expected: dict[str, Any] | None = None) -> None:
        if expected is not None and jobs.get(job_id) is not expected:
            return
        jobs.pop(job_id, None)
        terminal_jobs.pop(job_id, None)

    def remember_terminal(job_id: str, job: dict[str, Any]) -> None:
        # A final result already contains the whole transcript. Keeping its
        # provisional copy doubles the largest field in every retained job.
        job["partial_text"] = ""
        terminal_jobs[job_id] = None
        terminal_jobs.move_to_end(job_id)
        while len(terminal_jobs) > JOB_HISTORY_SIZE:
            expired_id, _ = terminal_jobs.popitem(last=False)
            jobs.pop(expired_id, None)

    async def run_worker() -> None:
        while True:
            request, path, job = await queue.get()
            started = time.monotonic()
            heartbeat: asyncio.Task[None] | None = None

            # The backend runs in a thread that asyncio cannot interrupt, so a
            # cancelled job used to keep its worker until the last segment was
            # recognised - and with one worker, every queued job waited for
            # audio nobody wanted any more. Each callback is a point where the
            # backend can be stopped instead.
            def stop_if_cancelled(target: dict[str, Any]) -> None:
                if target["state"] == "cancelled":
                    raise JobCancelled

            def record_progress(
                processed_seconds: float,
                duration_seconds: float,
                target: dict[str, Any] = job,
            ) -> None:
                stop_if_cancelled(target)
                processed_ms = max(0, round(processed_seconds * 1000))
                duration_ms = max(0, round(duration_seconds * 1000))
                target["processed_ms"] = (
                    min(processed_ms, duration_ms) if duration_ms else processed_ms
                )
                target["media_duration_ms"] = duration_ms or None
                target["progress_percent"] = (
                    round(min(99.9, processed_ms * 100 / duration_ms), 1)
                    if duration_ms
                    else None
                )
                target["progress_revision"] += 1

            def record_stage(
                name: str,
                target: dict[str, Any] = job,
                job_id: str = request.id,
                download_id: str | None = request.download_id,
            ) -> None:
                stop_if_cancelled(target)
                if target.get("stage") == name:
                    return
                target["stage"] = name
                target["progress_revision"] += 1
                log.info(
                    "transcriber.job.stage job_id=%s download_id=%s stage=%s",
                    job_id,
                    download_id or "unknown",
                    name,
                )

            def record_segment(text: str, target: dict[str, Any] = job) -> None:
                stop_if_cancelled(target)
                if not text:
                    return
                target["partial_text"] = f"{target.get('partial_text') or ''}{text}"
                target["progress_revision"] += 1

            async def report_progress(
                target: dict[str, Any] = job,
                job_id: str = request.id,
                download_id: str | None = request.download_id,
                began: float = started,
            ) -> None:
                while True:
                    await asyncio.sleep(PROGRESS_LOG_SECONDS)
                    if target["state"] != "running":
                        return
                    log.info(
                        "transcriber.job.progress job_id=%s download_id=%s stage=%s "
                        "elapsed_ms=%d processed_ms=%s duration_ms=%s progress_percent=%s",
                        job_id,
                        download_id or "unknown",
                        target.get("stage") or "starting",
                        round((time.monotonic() - began) * 1000),
                        target.get("processed_ms") or 0,
                        target.get("media_duration_ms") or "unknown",
                        (
                            target.get("progress_percent")
                            if target.get("progress_percent") is not None
                            else "unknown"
                        ),
                    )

            try:
                if job["state"] == "cancelled":
                    continue
                job["state"] = "running"
                job["started_at"] = datetime.now(UTC).isoformat()
                log.info(
                    "transcriber.job.started job_id=%s download_id=%s normalize=%s "
                    "normalization_failure_policy=%s keyframes=%s",
                    request.id,
                    request.download_id or "unknown",
                    request.normalize,
                    request.normalization_failure_policy,
                    request.keyframes is not None,
                )
                heartbeat = asyncio.create_task(report_progress())
                result = await asyncio.to_thread(
                    state["backend"].transcribe,
                    path,
                    request.normalize,
                    request.normalization_failure_policy,
                    record_progress,
                    record_stage,
                    record_segment,
                )
                if job["state"] != "cancelled":
                    job.update(result)
                    if request.keyframes is not None:
                        record_stage("keyframes")
                        try:
                            job["keyframes"] = await asyncio.to_thread(
                                extract_keyframes,
                                path,
                                str(Path(request.path).parent),
                                request.keyframes,
                                ffmpeg=state["ffmpeg"](),
                                duration_ms=int(result.get("duration_ms") or 0),
                                check=partial(stop_if_cancelled, job),
                            )
                        except JobCancelled:
                            raise
                        except Exception as exc:
                            # A transcript without the frames is still worth
                            # keeping: the text is the answer the job was queued
                            # for, and the caller is told which half is missing
                            # rather than being handed a failed transcription.
                            job["keyframes_error"] = _safe_error(exc)
                            log.warning(
                                "transcriber.job.keyframes_failed job_id=%s download_id=%s "
                                "error_type=%s detail=%s",
                                request.id,
                                request.download_id or "unknown",
                                type(exc).__name__,
                                _safe_error(exc),
                            )
                    job["finished_at"] = datetime.now(UTC).isoformat()
                    job["processed_ms"] = result.get("duration_ms")
                    job["media_duration_ms"] = result.get("duration_ms")
                    job["progress_percent"] = 100.0
                    job["state"] = "done"
                    job["progress_revision"] += 1
                    remember_terminal(request.id, job)
                    if result.get("normalization_error"):
                        log.warning(
                            "transcriber.job.normalization_fallback job_id=%s download_id=%s",
                            request.id,
                            request.download_id or "unknown",
                        )
                    log.info(
                        "transcriber.job.done job_id=%s download_id=%s elapsed_ms=%d "
                        "duration_ms=%s normalization_applied=%s keyframes=%s",
                        request.id,
                        request.download_id or "unknown",
                        round((time.monotonic() - started) * 1000),
                        result.get("duration_ms"),
                        result.get("normalization_applied"),
                        len(job.get("keyframes") or []),
                    )
            except Exception as exc:
                if job["state"] != "cancelled":
                    job["state"] = "failed"
                    job["finished_at"] = datetime.now(UTC).isoformat()
                    # Returned to API callers, so it gets the same scrubbing as the
                    # log line: ffmpeg names the file it could not read.
                    job["error"] = _safe_error(exc)
                    job["progress_revision"] += 1
                    if isinstance(exc, NormalizationFailed):
                        job["normalization_error"] = "NORMALIZATION_FAILED"
                    remember_terminal(request.id, job)
                    log.error(
                        "transcriber.job.failed job_id=%s download_id=%s stage=%s elapsed_ms=%d "
                        "error_type=%s detail=%s",
                        request.id,
                        request.download_id or "unknown",
                        job.get("stage") or "starting",
                        round((time.monotonic() - started) * 1000),
                        type(exc).__name__,
                        _safe_error(exc.__cause__ or exc),
                    )
            finally:
                if heartbeat is not None:
                    heartbeat.cancel()
                    await asyncio.gather(heartbeat, return_exceptions=True)
                if job["state"] == "cancelled":
                    forget_job(request.id, job)
                queue.task_done()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if state["backend"] is None and not state["detail"]:
            try:
                _validate_models()
                log.info(
                    "transcriber.model.loading model=%s threads=%d quantized=true",
                    MODEL_NAME,
                    THREADS,
                )
                state["backend"] = await asyncio.to_thread(FunASRBackend)
                log.info("transcriber.model.ready model=%s", MODEL_NAME)
            except Exception as exc:
                state["detail"] = _safe_error(exc)
                log.error(
                    "transcriber.model.degraded error_type=%s detail=%s",
                    type(exc).__name__,
                    _safe_error(exc),
                )
        workers = [asyncio.create_task(run_worker()) for _ in range(WORKERS)]
        writable = _keyframe_root_writable()
        log.info(
            "transcriber.service.ready model_ready=%s workers=%d queue_capacity=%d "
            "normalization_failure_policy=%s keyframe_root_writable=%s",
            state["backend"] is not None and not state["detail"],
            WORKERS,
            QUEUE_SIZE,
            DEFAULT_FAILURE_POLICY,
            writable,
        )
        if not writable:
            log.warning(
                "transcriber.keyframes.unwritable root=%s detail=%s",
                KEYFRAME_ROOT,
                "a transcription that asks for keyframes will fail to write them",
            )
        try:
            yield
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    app = FastAPI(
        title="DTK Transcriber", docs_url=None, redoc_url=None, lifespan=lifespan
    )

    def authorize(x_transcriber_token: str | None = Header(default=None)) -> None:
        supplied = (x_transcriber_token or "").encode()
        if TOKEN and not hmac.compare_digest(supplied, TOKEN.encode()):
            raise HTTPException(status_code=401, detail="invalid transcriber token")

    @app.get("/health")
    async def health(_: None = Depends(authorize)) -> dict[str, Any]:
        ready = state["backend"] is not None and not state["detail"]
        return {
            "status": "ok" if ready else "degraded",
            "model": MODEL_NAME,
            "normalizer": NORMALIZER_NAME,
            "normalization_failure_policy": DEFAULT_FAILURE_POLICY,
            "workers": WORKERS,
            "queued": queue.qsize(),
            "running": sum(job["state"] == "running" for job in jobs.values()),
            "retained_terminal_jobs": len(terminal_jobs),
            "terminal_job_limit": JOB_HISTORY_SIZE,
            "detail": state["detail"],
        }

    @app.post("/jobs", status_code=202)
    async def submit(
        request: JobRequest, _: None = Depends(authorize)
    ) -> dict[str, Any]:
        if state["backend"] is None or state["detail"]:
            raise HTTPException(
                status_code=503, detail=state["detail"] or "model unavailable"
            )
        existing = jobs.get(request.id)
        if existing is not None:
            return existing
        path = _media_file(request.path)
        job = {
            "id": request.id,
            "download_id": request.download_id,
            "state": "queued",
            "stage": "queued",
            "model": request.model,
            "normalization_requested": request.normalize,
            "normalization_applied": False,
            "normalizer": NORMALIZER_NAME if request.normalize else None,
            "normalization_failure_policy": (
                request.normalization_failure_policy if request.normalize else None
            ),
            "normalization_error": None,
            "keyframes_requested": request.keyframes is not None,
            "keyframes": None,
            "keyframes_error": None,
            "text": None,
            "duration_ms": None,
            "processed_ms": 0,
            "media_duration_ms": None,
            "progress_percent": None,
            "partial_text": "",
            "progress_revision": 0,
            "error": None,
        }
        jobs[request.id] = job
        try:
            queue.put_nowait((request, path, job))
        except asyncio.QueueFull:
            jobs.pop(request.id, None)
            raise HTTPException(
                status_code=429, detail="transcription queue is full"
            ) from None
        log.info(
            "transcriber.job.queued job_id=%s download_id=%s queue_depth=%d normalize=%s",
            _loggable(request.id),
            _loggable(request.download_id or "unknown"),
            queue.qsize(),
            _loggable(request.normalize),
        )
        return job

    @app.get("/jobs/{job_id}")
    async def get_job(job_id: str, _: None = Depends(authorize)) -> dict[str, Any]:
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="no such job")
        return job

    @app.delete("/jobs/{job_id}")
    async def cancel(job_id: str, _: None = Depends(authorize)) -> dict[str, Any]:
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="no such job")
        if job["state"] in ("queued", "running"):
            job["state"] = "cancelled"
            job["progress_revision"] += 1
            remember_terminal(job_id, job)
            log.info(
                "transcriber.job.cancelled job_id=%s download_id=%s",
                _loggable(job_id),
                _loggable(job.get("download_id") or "unknown"),
            )
            return job
        # DELETE doubles as an acknowledgement after the durable API has
        # stored a terminal result. This keeps the normal path near-empty,
        # while the bounded cache still supports worker restart recovery.
        response = dict(job)
        forget_job(job_id)
        return response

    return app


app = create_app()
