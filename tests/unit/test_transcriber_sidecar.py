"""The transcriber sidecar stays offline, bounded, idempotent and path-safe."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from docker.transcriber import app as sidecar
from fastapi.testclient import TestClient
from pydantic import ValidationError


class FakeBackend:
    def __init__(self) -> None:
        self.normalize: bool | None = None
        self.failure_policy: str | None = None

    def transcribe(
        self,
        path: Path,
        normalize: bool,
        failure_policy: str,
        progress=None,
        stage=None,
        segment=None,
    ):
        self.normalize = normalize
        self.failure_policy = failure_policy
        if stage is not None:
            stage("asr")
        if progress is not None:
            progress(0.5, 1.234)
        if segment is not None:
            segment("text from ")
            segment(path.name)
        return {
            "text": f"text from {path.name}",
            "duration_ms": 1234,
            "normalization_requested": normalize,
            "normalization_applied": normalize,
            "normalizer": sidecar.NORMALIZER_NAME if normalize else None,
            "normalization_error": None,
        }


def test_runtime_dependencies_pin_portable_onnx_pipeline():
    requirements = (
        Path(__file__).parents[2] / "docker" / "transcriber" / "requirements.txt"
    ).read_text(encoding="utf-8")
    assert "funasr-onnx==0.4.3" in requirements
    assert "imageio-ffmpeg==0.6.0" in requirements
    assert "onnxruntime==1.23.2" in requirements
    assert "wetext==0.1.8" in requirements


def test_runtime_image_uses_the_bundled_ffmpeg_wheel():
    dockerfile = (Path(__file__).parents[2] / "docker" / "Dockerfile.transcriber").read_text(
        encoding="utf-8"
    )
    assert "--only-binary=imageio-ffmpeg" in dockerfile
    assert "apt-get install --no-install-recommends -y ffmpeg" not in dockerfile


def test_compose_healthcheck_rejects_a_degraded_model_backend():
    compose = (Path(__file__).parents[2] / "docker" / "compose.yml").read_text(encoding="utf-8")
    transcriber = compose.split("\n  transcriber:\n", 1)[1].split("\nnetworks:\n", 1)[0]

    assert 'health.get("status") != "ok"' in transcriber
    assert "raise SystemExit(1)" in transcriber


def test_decode_invokes_the_resolved_ffmpeg_binary(monkeypatch, tmp_path):
    media = tmp_path / "video.mp4"
    media.write_bytes(b"video")
    backend = sidecar.FunASRBackend.__new__(sidecar.FunASRBackend)
    backend._ffmpeg_exe = "/opt/imageio/ffmpeg"
    calls = []
    decoded = [0.25, -0.25]
    fake_numpy = SimpleNamespace(
        float32="float32",
        frombuffer=lambda payload, dtype: SimpleNamespace(copy=lambda: decoded),
    )
    monkeypatch.setitem(sys.modules, "numpy", fake_numpy)

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=b"pcm",
            stderr=b"",
        )

    monkeypatch.setattr(sidecar.subprocess, "run", run)

    audio = backend._decode(media)

    assert calls[0][0][0] == "/opt/imageio/ffmpeg"
    assert calls[0][0][1:] == [
        "-v",
        "error",
        "-nostdin",
        "-i",
        str(media),
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "f32le",
        "-",
    ]
    assert calls[0][1] == {
        "check": False,
        "capture_output": True,
        "timeout": sidecar.DECODE_TIMEOUT_SECONDS,
    }
    assert audio == decoded


def _done(client: TestClient, job_id: str) -> dict[str, object]:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        body = client.get(f"/jobs/{job_id}").json()
        if body["state"] not in ("queued", "running"):
            return body
        time.sleep(0.01)
    raise AssertionError("fake transcription did not settle")


def test_normalization_defaults_to_enabled_with_fallback():
    base = {"id": "a" * 32, "path": "post/video.mp4"}
    request = sidecar.JobRequest(**base)
    assert request.normalize is True
    assert request.normalization_failure_policy == "fallback"


def test_health_reports_degraded_when_the_models_are_unavailable(monkeypatch):
    def missing_models():
        raise RuntimeError("offline asr model is missing model_quant.onnx")

    monkeypatch.setattr(sidecar, "_validate_models", missing_models)
    app = sidecar.create_app()

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
    assert "missing model_quant.onnx" in response.json()["detail"]


def test_invalid_normalization_failure_policy_is_rejected():
    with pytest.raises(ValueError):
        sidecar.JobRequest(
            id="a" * 32,
            path="post/video.mp4",
            normalization_failure_policy="ignore",
        )


def test_unsupported_model_is_rejected():
    with pytest.raises(ValueError):
        sidecar.JobRequest(id="a" * 32, path="post/video.mp4", model="unsupported-model")


def test_fun_asr_pipeline_normalizes_after_punctuation():
    backend = sidecar.FunASRBackend.__new__(sidecar.FunASRBackend)
    backend._decode = lambda _path: [0.0] * 16000
    backend._vad = lambda _audio: [[[0, 1000]]]
    backend._asr = lambda _audio: ["\u9a8c\u8bc1\u7801\u4e94\u516d\u4e03\u516b"]
    backend._punc = lambda text: [f"{text}\u3002"]
    backend._normalizer = SimpleNamespace(
        normalize=lambda text: text.replace("\u4e94\u516d\u4e03\u516b", "5678")
    )

    result = backend.transcribe(Path("video.mp4"), True, "fallback")

    assert result["text"] == "\u9a8c\u8bc1\u78015678\u3002"
    assert result["normalization_applied"] is True


@pytest.mark.parametrize(
    ("policy", "state", "text"),
    [
        ("fallback", "done", "\u9a8c\u8bc1\u7801\u4e94\u516d\u4e03\u516b\u3002"),
        ("fail", "failed", None),
    ],
)
def test_normalization_failure_policy_controls_job_result(
    tmp_path, monkeypatch, policy, state, text
):
    class PolicyBackend(FakeBackend):
        def transcribe(
            self,
            path: Path,
            normalize: bool,
            failure_policy: str,
            progress=None,
            stage=None,
            segment=None,
        ):
            if failure_policy == "fail":
                raise sidecar.NormalizationFailed("NORMALIZATION_FAILED")
            return {
                "text": "\u9a8c\u8bc1\u7801\u4e94\u516d\u4e03\u516b\u3002",
                "duration_ms": 1000,
                "normalization_requested": True,
                "normalization_applied": False,
                "normalizer": sidecar.NORMALIZER_NAME,
                "normalization_error": "NORMALIZATION_FAILED",
            }

    media = tmp_path / "post"
    media.mkdir()
    (media / "video.mp4").write_bytes(b"video")
    monkeypatch.setattr(sidecar, "MEDIA_ROOT", tmp_path)
    app = sidecar.create_app(PolicyBackend())
    with TestClient(app) as client:
        response = client.post(
            "/jobs",
            json={
                "id": ("c" if policy == "fallback" else "d") * 32,
                "path": "post/video.mp4",
                "normalization_failure_policy": policy,
            },
        )
        result = _done(client, response.json()["id"])
    assert result["state"] == state
    assert result["text"] == text
    assert result["normalization_error"] == "NORMALIZATION_FAILED"


def test_submit_is_idempotent_and_returns_whole_text(tmp_path, monkeypatch, caplog):
    media = tmp_path / "douyin" / "author" / "post"
    media.mkdir(parents=True)
    (media / "video-transcription.mp4").write_bytes(b"video")
    monkeypatch.setattr(sidecar, "MEDIA_ROOT", tmp_path)
    backend = FakeBackend()
    app = sidecar.create_app(backend)
    job_id = "a" * 32
    payload = {
        "id": job_id,
        "download_id": "8afe9635-9deb-4590-b76a-46a18c38bf7b",
        "path": "douyin/author/post/video-transcription.mp4",
        "normalize": True,
        "model": sidecar.MODEL_NAME,
    }
    with (
        caplog.at_level(logging.INFO, logger="uvicorn.error.transcriber"),
        TestClient(app) as client,
    ):
        assert client.post("/jobs", json=payload).status_code == 202
        assert client.post("/jobs", json=payload).status_code == 202
        result = _done(client, job_id)
    assert result["text"] == "text from video-transcription.mp4"
    assert result["duration_ms"] == 1234
    assert result["normalization_applied"] is True
    assert result["partial_text"] == ""
    assert backend.normalize is True
    assert backend.failure_policy == "fallback"
    assert "segments" not in result
    assert "transcriber.job.queued" in caplog.text
    assert "transcriber.job.done" in caplog.text
    assert job_id in caplog.text
    assert "download_id=8afe9635-9deb-4590-b76a-46a18c38bf7b" in caplog.text
    assert "video-transcription.mp4" not in caplog.text
    assert "text from" not in caplog.text


def test_running_job_logs_elapsed_and_media_progress(tmp_path, monkeypatch, caplog):
    class SlowBackend(FakeBackend):
        def transcribe(
            self,
            path: Path,
            normalize: bool,
            failure_policy: str,
            progress=None,
            stage=None,
            segment=None,
        ):
            if progress is not None:
                progress(0.5, 1.0)
            time.sleep(0.08)
            return super().transcribe(path, normalize, failure_policy, progress, stage, segment)

    media = tmp_path / "post"
    media.mkdir()
    (media / "video.mp4").write_bytes(b"video")
    monkeypatch.setattr(sidecar, "MEDIA_ROOT", tmp_path)
    monkeypatch.setattr(sidecar, "PROGRESS_LOG_SECONDS", 0.02)
    app = sidecar.create_app(SlowBackend())
    job_id = "b" * 32
    with (
        caplog.at_level(logging.INFO, logger="uvicorn.error.transcriber"),
        TestClient(app) as client,
    ):
        assert (
            client.post(
                "/jobs",
                json={
                    "id": job_id,
                    "download_id": "8afe9635-9deb-4590-b76a-46a18c38bf7b",
                    "path": "post/video.mp4",
                    "model": sidecar.MODEL_NAME,
                },
            ).status_code
            == 202
        )
        result = _done(client, job_id)
    assert result["state"] == "done"
    started_at = datetime.fromisoformat(result["started_at"])
    finished_at = datetime.fromisoformat(result["finished_at"])
    assert started_at.tzinfo == UTC
    assert finished_at.tzinfo == UTC
    assert (finished_at - started_at).total_seconds() >= 0.07
    assert "transcriber.job.progress" in caplog.text
    assert "processed_ms=500" in caplog.text
    assert "progress_percent=50.0" in caplog.text
    assert "download_id=8afe9635-9deb-4590-b76a-46a18c38bf7b" in caplog.text
    assert "video.mp4" not in caplog.text


def test_running_job_exposes_provisional_text_without_logging_it(tmp_path, monkeypatch, caplog):
    class PartialBackend(FakeBackend):
        def transcribe(
            self,
            path: Path,
            normalize: bool,
            failure_policy: str,
            progress=None,
            stage=None,
            segment=None,
        ):
            if stage is not None:
                stage("asr")
            if segment is not None:
                segment("temporary words")
            if progress is not None:
                progress(0.5, 1.0)
            time.sleep(0.08)
            return {
                "text": "Final words.",
                "duration_ms": 1000,
                "normalization_requested": normalize,
                "normalization_applied": normalize,
                "normalizer": sidecar.NORMALIZER_NAME if normalize else None,
                "normalization_error": None,
            }

    media = tmp_path / "post"
    media.mkdir()
    (media / "video.mp4").write_bytes(b"video")
    monkeypatch.setattr(sidecar, "MEDIA_ROOT", tmp_path)
    app = sidecar.create_app(PartialBackend())
    job_id = "e" * 32
    with (
        caplog.at_level(logging.INFO, logger="uvicorn.error.transcriber"),
        TestClient(app) as client,
    ):
        response = client.post(
            "/jobs",
            json={"id": job_id, "path": "post/video.mp4", "model": sidecar.MODEL_NAME},
        )
        assert response.status_code == 202
        deadline = time.monotonic() + 1
        running = None
        while time.monotonic() < deadline:
            candidate = client.get(f"/jobs/{job_id}").json()
            if candidate["state"] == "running" and candidate["partial_text"]:
                running = candidate
                break
            time.sleep(0.005)
        assert running is not None
        assert running["partial_text"] == "temporary words"
        assert running["progress_revision"] > 0
        result = _done(client, job_id)

    assert result["text"] == "Final words."
    assert result["partial_text"] == ""
    assert "temporary words" not in caplog.text


def test_terminal_job_history_is_bounded(tmp_path, monkeypatch):
    class FirstFailsBackend(FakeBackend):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def transcribe(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("expected failure")
            return super().transcribe(*args, **kwargs)

    media = tmp_path / "post"
    media.mkdir()
    (media / "video.mp4").write_bytes(b"video")
    monkeypatch.setattr(sidecar, "MEDIA_ROOT", tmp_path)
    monkeypatch.setattr(sidecar, "JOB_HISTORY_SIZE", 2)
    app = sidecar.create_app(FirstFailsBackend())

    job_ids = [f"{index:032x}" for index in range(1, 4)]
    with TestClient(app) as client:
        states = []
        for job_id in job_ids:
            response = client.post(
                "/jobs",
                json={"id": job_id, "path": "post/video.mp4", "model": sidecar.MODEL_NAME},
            )
            assert response.status_code == 202
            states.append(_done(client, job_id)["state"])

        assert states == ["failed", "done", "done"]
        assert client.get(f"/jobs/{job_ids[0]}").status_code == 404
        assert client.get(f"/jobs/{job_ids[1]}").status_code == 200
        assert client.get(f"/jobs/{job_ids[2]}").status_code == 200
        health = client.get("/health").json()
        assert health["retained_terminal_jobs"] == 2
        assert health["terminal_job_limit"] == 2


def test_terminal_delete_acknowledges_and_discards_result(tmp_path, monkeypatch):
    media = tmp_path / "post"
    media.mkdir()
    (media / "video.mp4").write_bytes(b"video")
    monkeypatch.setattr(sidecar, "MEDIA_ROOT", tmp_path)
    app = sidecar.create_app(FakeBackend())
    job_id = "f" * 32

    with TestClient(app) as client:
        assert (
            client.post(
                "/jobs",
                json={"id": job_id, "path": "post/video.mp4", "model": sidecar.MODEL_NAME},
            ).status_code
            == 202
        )
        assert _done(client, job_id)["state"] == "done"
        assert client.delete(f"/jobs/{job_id}").status_code == 200
        assert client.get(f"/jobs/{job_id}").status_code == 404


def test_rejects_absolute_parent_and_symlink_escape(tmp_path, monkeypatch):
    outside = tmp_path.parent / "outside-video.mp4"
    outside.write_bytes(b"video")
    (tmp_path / "escape.mp4").symlink_to(outside)
    monkeypatch.setattr(sidecar, "MEDIA_ROOT", tmp_path)
    app = sidecar.create_app(FakeBackend())
    with TestClient(app) as client:
        for index, path in enumerate((str(outside), "../outside-video.mp4", "escape.mp4")):
            response = client.post(
                "/jobs",
                json={"id": f"{index + 1:032x}", "path": path, "model": sidecar.MODEL_NAME},
            )
            assert response.status_code == 400


def _media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    media = tmp_path / "post"
    media.mkdir()
    (media / "video.mp4").write_bytes(b"video")
    monkeypatch.setattr(sidecar, "MEDIA_ROOT", tmp_path)


def test_cancelling_a_running_job_stops_the_backend_at_its_next_segment(tmp_path, monkeypatch):
    """A cancelled job gives its worker back instead of finishing the audio first.

    `asyncio.to_thread` cannot interrupt the backend, so the progress callbacks
    are the only place a cancellation can land. With one worker - the default -
    a cancel that only flipped a flag left every queued job waiting behind an
    hour of audio nobody wanted any more.
    """
    started = threading.Event()
    release = threading.Event()
    processed: list[int] = []

    class LongBackend(FakeBackend):
        def transcribe(
            self, path, normalize, failure_policy, progress=None, stage=None, segment=None
        ):
            started.set()
            release.wait(2)
            for index in range(100):
                progress(index / 100, 1.0)
                processed.append(index)
            return super().transcribe(path, normalize, failure_policy)

    _media(tmp_path, monkeypatch)
    job_id = "c" * 32
    with TestClient(sidecar.create_app(LongBackend())) as client:
        body = {"id": job_id, "path": "post/video.mp4", "model": sidecar.MODEL_NAME}
        assert client.post("/jobs", json=body).status_code == 202
        assert started.wait(2)
        assert client.delete(f"/jobs/{job_id}").json()["state"] == "cancelled"
        release.set()
        deadline = time.monotonic() + 2
        while client.get(f"/jobs/{job_id}").status_code != 404:
            assert time.monotonic() < deadline, "the cancelled job was never released"
            time.sleep(0.01)

    assert processed == []


def test_a_failed_job_does_not_report_the_container_media_path(tmp_path, monkeypatch):
    """ffmpeg names the file it could not read, and that text reaches API callers."""

    class CorruptBackend(FakeBackend):
        def transcribe(self, path, *args, **kwargs):
            raise RuntimeError(f"{path}: Invalid data found when processing input")

    _media(tmp_path, monkeypatch)
    job_id = "d" * 32
    with TestClient(sidecar.create_app(CorruptBackend())) as client:
        body = {"id": job_id, "path": "post/video.mp4", "model": sidecar.MODEL_NAME}
        assert client.post("/jobs", json=body).status_code == 202
        result = _done(client, job_id)

    assert result["state"] == "failed"
    assert str(tmp_path) not in result["error"]
    assert result["error"].startswith("<media-root>/post/video.mp4")


def test_a_decode_that_hangs_is_bounded(monkeypatch, tmp_path):
    """One wedged ffmpeg would otherwise hold the only worker until a restart."""
    backend = sidecar.FunASRBackend.__new__(sidecar.FunASRBackend)
    backend._ffmpeg_exe = "/opt/imageio/ffmpeg"
    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace())

    def run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(sidecar.subprocess, "run", run)

    with pytest.raises(RuntimeError, match="timed out"):
        backend._decode(tmp_path / "video.mp4")


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 401),
        ({"X-Transcriber-Token": "wrong"}, 401),
        # Not ASCII: hmac.compare_digest raises TypeError on such a str, which
        # would be a 500 rather than the refusal it is. Bytes, because the test
        # client will not encode a non-ASCII str header itself.
        ({"X-Transcriber-Token": b"s\xe9cret"}, 401),
        ({"X-Transcriber-Token": "secret"}, 200),
    ],
)
def test_a_configured_token_is_required(monkeypatch, headers, status):
    monkeypatch.setattr(sidecar, "TOKEN", "secret")
    with TestClient(sidecar.create_app(FakeBackend())) as client:
        assert client.get("/health", headers=headers).status_code == status


def test_a_missing_file_inside_the_root_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(sidecar, "MEDIA_ROOT", tmp_path)
    with TestClient(sidecar.create_app(FakeBackend())) as client:
        response = client.post(
            "/jobs",
            json={"id": "9" * 32, "path": "post/missing.mp4", "model": sidecar.MODEL_NAME},
        )
    assert response.status_code == 400


def test_a_logged_field_cannot_start_a_new_line():
    assert sidecar._loggable("abc\r\nforged=1") == "abc  forged=1"


def _ffmpeg(
    command: list[str], *, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr=stderr)


def test_the_sidecar_and_the_api_agree_on_the_keyframe_defaults():
    """Two surfaces describe these defaults; a drift would make the document lie."""
    from dtk.api.routes.schemas import KeyframesRequest
    from dtk.services.transcriptions import KEYFRAME_DEFAULTS

    defaults = sidecar.KeyframeRequest().model_dump()

    assert defaults == KeyframesRequest().model_dump()
    assert defaults == KEYFRAME_DEFAULTS


def test_an_unknown_keyframe_setting_is_rejected():
    with pytest.raises(ValidationError):
        sidecar.KeyframeRequest(bitrate="high")


def test_keyframes_true_and_false_are_the_shorthand_for_defaults_and_off():
    base = {"id": "a" * 32, "path": "post/video.mp4", "model": sidecar.MODEL_NAME}

    assert sidecar.JobRequest(**base).keyframes is None
    assert sidecar.JobRequest(**base, keyframes=False).keyframes is None
    assert sidecar.JobRequest(**base, keyframes=True).keyframes == sidecar.KeyframeRequest()
    assert sidecar.JobRequest(**base, keyframes={"max_frames": 4}).keyframes == (
        sidecar.KeyframeRequest(max_frames=4)
    )


def test_a_keyframe_setting_outside_its_bounds_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(sidecar, "KEYFRAME_ROOT", tmp_path / "keyframes")
    with TestClient(sidecar.create_app(FakeBackend())) as client:
        response = client.post(
            "/jobs",
            json={
                "id": "c" * 32,
                "path": "post/video.mp4",
                "model": sidecar.MODEL_NAME,
                "keyframes": {"max_frames": 0},
            },
        )
    assert response.status_code == 422


def test_scene_times_are_read_from_ffmpeg_metadata_output():
    output = (
        "frame:0    pts:0       pts_time:0\n"
        "lavfi.scene_score=0.000000\n"
        "frame:96   pts:2457    pts_time:2.457\n"
        "lavfi.scene_score=0.412000\n"
    )
    assert sidecar._scene_times_ms(output) == [0, 2457]


def test_the_clip_length_is_read_from_ffmpeg_itself():
    header = "  Duration: 00:01:03.50, start: 0.000000, bitrate: 1234 kb/s\n"
    assert sidecar._duration_ms(header) == 63_500
    # A stream whose length ffmpeg cannot know prints no header; 0 is "unknown",
    # not a length, and the caller falls back to what the speech decode measured.
    assert sidecar._duration_ms("Input #0, mov,mp4,m4a,3gp,3g2,mj2\n") == 0


def test_plan_keyframes_keeps_scene_changes_and_the_periodic_tick():
    options = sidecar.KeyframeRequest(max_frames=32, interval_ms=10_000)

    times = sidecar.plan_keyframes([2_500], 31_000, options)

    assert times == [0, 2_500, 10_000, 20_000, 30_000]


def test_plan_keyframes_collapses_candidates_within_a_second():
    """A cut is detected on several adjacent frames; the first of them wins."""
    options = sidecar.KeyframeRequest(max_frames=32, interval_ms=1_000)

    times = sidecar.plan_keyframes([2_000, 2_040, 2_080, 4_000], 5_000, options)

    assert times == [0, 1_000, 2_000, 3_000, 4_000]


def test_plan_keyframes_thins_evenly_to_the_cap_and_keeps_the_end():
    options = sidecar.KeyframeRequest(max_frames=4, interval_ms=1_000)

    times = sidecar.plan_keyframes([], 10_000, options)

    assert times == [0, 3_000, 6_000, 9_000]


def test_plan_keyframes_keeps_only_the_first_frame_when_the_cap_is_one():
    options = sidecar.KeyframeRequest(max_frames=1, interval_ms=1_000)

    assert sidecar.plan_keyframes([], 5_000, options) == [0]


def test_plan_keyframes_drops_a_scene_timestamp_past_the_end():
    options = sidecar.KeyframeRequest(max_frames=32, interval_ms=10_000)

    assert sidecar.plan_keyframes([9_000], 5_000, options) == [0]


def test_plan_keyframes_returns_nothing_when_there_is_no_length_and_no_cut():
    assert sidecar.plan_keyframes([], 0, sidecar.KeyframeRequest()) == []


def test_plan_keyframes_still_uses_a_cut_when_the_length_is_unknown():
    assert sidecar.plan_keyframes([2_500], 0, sidecar.KeyframeRequest()) == [2_500]


def test_extract_keyframes_writes_each_frame_through_a_partial_name(tmp_path, monkeypatch):
    monkeypatch.setattr(sidecar, "KEYFRAME_ROOT", tmp_path / "keyframes")
    media = tmp_path / "video.mp4"
    media.write_bytes(b"video")
    directory = tmp_path / "keyframes" / "douyin" / "author" / "post"
    directory.mkdir(parents=True)
    stale = directory / "frame-009.jpg"
    stale.write_bytes(b"an earlier, longer run")
    calls: list[list[str]] = []

    def run(command, **kwargs):
        calls.append(command)
        if "null" in command:
            return _ffmpeg(
                command,
                stdout=b"frame:96 pts:2457 pts_time:2.457\nlavfi.scene_score=0.412000\n",
                stderr=b"  Duration: 00:00:20.00, start: 0.000000, bitrate: 1 kb/s\n",
            )
        Path(command[-1]).write_bytes(b"\xff\xd8\xff")
        return _ffmpeg(command)

    frames = sidecar.extract_keyframes(
        media,
        "douyin/author/post",
        sidecar.KeyframeRequest(max_frames=4, interval_ms=10_000),
        ffmpeg="/opt/imageio/ffmpeg",
        run=run,
    )

    assert frames == [
        {"time_ms": 0, "path": "douyin/author/post/frame-001.jpg"},
        {"time_ms": 2_457, "path": "douyin/author/post/frame-002.jpg"},
        {"time_ms": 10_000, "path": "douyin/author/post/frame-003.jpg"},
    ]
    assert not stale.exists()
    assert sorted(entry.name for entry in directory.iterdir()) == [
        "frame-001.jpg",
        "frame-002.jpg",
        "frame-003.jpg",
    ]
    # The scan runs once, then one decode per chosen frame, all through the
    # binary the image ships.
    assert [command[0] for command in calls] == ["/opt/imageio/ffmpeg"] * 4
    assert calls[0][-1] == "-"
    assert "select='gt(scene,0.300)'" in calls[0][calls[0].index("-vf") + 1]
    assert calls[1][-1].endswith("frame-001.jpg.part.jpg")
    assert "-ss" in calls[1] and calls[1][calls[1].index("-ss") + 1] == "0.000"


def test_extract_keyframes_stops_between_frames_when_the_job_is_cancelled(tmp_path, monkeypatch):
    monkeypatch.setattr(sidecar, "KEYFRAME_ROOT", tmp_path / "keyframes")
    media = tmp_path / "video.mp4"
    media.write_bytes(b"video")
    extracted: list[str] = []

    def run(command, **kwargs):
        if "null" in command:
            return _ffmpeg(
                command,
                stderr=b"  Duration: 00:00:30.00, start: 0.000000, bitrate: 1 kb/s\n",
            )
        extracted.append(command[-1])
        Path(command[-1]).write_bytes(b"\xff\xd8\xff")
        return _ffmpeg(command)

    def check() -> None:
        if len(extracted) >= 1:
            raise sidecar.JobCancelled()

    with pytest.raises(sidecar.JobCancelled):
        sidecar.extract_keyframes(
            media,
            "douyin/author/post",
            sidecar.KeyframeRequest(max_frames=32, interval_ms=10_000),
            ffmpeg="/opt/imageio/ffmpeg",
            run=run,
            check=check,
        )
    assert len(extracted) == 1


def test_a_keyframe_directory_outside_the_root_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(sidecar, "KEYFRAME_ROOT", tmp_path / "keyframes")

    with pytest.raises(RuntimeError, match="escapes the keyframe root"):
        sidecar._keyframe_dir("../elsewhere")


def test_a_failing_ffmpeg_surfaces_as_a_keyframe_error(tmp_path):
    media = tmp_path / "video.mp4"
    media.write_bytes(b"video")

    def run(command, **kwargs):
        if "null" in command:
            return _ffmpeg(
                command,
                stderr=b"  Duration: 00:00:05.00, start: 0.000000, bitrate: 1 kb/s\n",
            )
        return _ffmpeg(command, stderr=b"Error opening output file\n", returncode=1)

    with pytest.raises(RuntimeError, match="Error opening output file"):
        sidecar.extract_keyframes(
            media,
            "douyin/author/post",
            sidecar.KeyframeRequest(interval_ms=10_000),
            ffmpeg="/opt/imageio/ffmpeg",
            run=run,
        )


def test_a_keyframe_error_never_reports_the_container_keyframe_path(tmp_path, monkeypatch):
    monkeypatch.setattr(sidecar, "KEYFRAME_ROOT", tmp_path / "keyframes")
    exc = RuntimeError(f"cannot write {tmp_path / 'keyframes' / 'douyin' / 'frame-001.jpg'}")

    assert str(tmp_path) not in sidecar._safe_error(exc)
    assert "<keyframe-root>" in sidecar._safe_error(exc)


def test_a_job_that_asks_for_keyframes_returns_them_with_the_transcript(tmp_path, monkeypatch):
    media = tmp_path / "douyin" / "author" / "post"
    media.mkdir(parents=True)
    (media / "video.mp4").write_bytes(b"video")
    monkeypatch.setattr(sidecar, "MEDIA_ROOT", tmp_path)
    monkeypatch.setattr(sidecar, "KEYFRAME_ROOT", tmp_path / "keyframes")
    monkeypatch.setattr(sidecar, "_ffmpeg_exe", lambda: "/opt/imageio/ffmpeg")
    asked: dict[str, object] = {}

    def fake_extract(source, relative_dir, options, **kwargs):
        asked["source"] = source
        asked["relative_dir"] = relative_dir
        asked["options"] = options
        asked["duration_ms"] = kwargs["duration_ms"]
        return [{"time_ms": 0, "path": "douyin/author/post/frame-001.jpg"}]

    monkeypatch.setattr(sidecar, "extract_keyframes", fake_extract)
    app = sidecar.create_app(FakeBackend())
    job_id = "b" * 32
    payload = {
        "id": job_id,
        "path": "douyin/author/post/video.mp4",
        "model": sidecar.MODEL_NAME,
        "keyframes": {"max_frames": 4},
    }

    with TestClient(app) as client:
        assert client.post("/jobs", json=payload).status_code == 202
        result = _done(client, job_id)

    assert result["text"] == "text from video.mp4"
    assert result["keyframes_requested"] is True
    assert result["keyframes"] == [{"time_ms": 0, "path": "douyin/author/post/frame-001.jpg"}]
    assert result["keyframes_error"] is None
    assert asked["relative_dir"] == "douyin/author/post"
    assert asked["options"].max_frames == 4
    # The frames sit beside the post's own directory, so the transcript's
    # measured length is what the periodic tick counts against.
    assert asked["duration_ms"] == 1234


def test_a_keyframe_failure_keeps_the_transcript_and_reports_the_error(tmp_path, monkeypatch):
    media = tmp_path / "media" / "douyin" / "author" / "post"
    media.mkdir(parents=True)
    (media / "video.mp4").write_bytes(b"video")
    monkeypatch.setattr(sidecar, "MEDIA_ROOT", tmp_path / "media")
    monkeypatch.setattr(sidecar, "KEYFRAME_ROOT", tmp_path / "keyframes")
    monkeypatch.setattr(sidecar, "_ffmpeg_exe", lambda: "/opt/imageio/ffmpeg")

    def fake_extract(source, relative_dir, options, **kwargs):
        raise RuntimeError(f"cannot write {tmp_path / 'keyframes' / 'douyin' / 'x.jpg'}")

    monkeypatch.setattr(sidecar, "extract_keyframes", fake_extract)
    app = sidecar.create_app(FakeBackend())
    job_id = "d" * 32
    payload = {
        "id": job_id,
        "path": "douyin/author/post/video.mp4",
        "model": sidecar.MODEL_NAME,
        "keyframes": True,
    }

    with TestClient(app) as client:
        assert client.post("/jobs", json=payload).status_code == 202
        result = _done(client, job_id)

    assert result["state"] == "done"
    assert result["text"] == "text from video.mp4"
    assert result["keyframes"] is None
    assert "<keyframe-root>" in result["keyframes_error"]
    assert str(tmp_path) not in result["keyframes_error"]


def test_a_job_that_asks_for_no_keyframes_extracts_none(tmp_path, monkeypatch):
    media = tmp_path / "douyin" / "author" / "post"
    media.mkdir(parents=True)
    (media / "video.mp4").write_bytes(b"video")
    monkeypatch.setattr(sidecar, "MEDIA_ROOT", tmp_path)
    monkeypatch.setattr(sidecar, "KEYFRAME_ROOT", tmp_path / "keyframes")

    def refuse(*args, **kwargs):
        raise AssertionError("keyframes were extracted for a job that did not ask")

    monkeypatch.setattr(sidecar, "extract_keyframes", refuse)
    app = sidecar.create_app(FakeBackend())
    job_id = "e" * 32

    with TestClient(app) as client:
        assert (
            client.post(
                "/jobs",
                json={
                    "id": job_id,
                    "path": "douyin/author/post/video.mp4",
                    "model": sidecar.MODEL_NAME,
                },
            ).status_code
            == 202
        )
        result = _done(client, job_id)

    assert result["text"] == "text from video.mp4"
    assert result["keyframes_requested"] is False
    assert result["keyframes"] is None
    assert result["keyframes_error"] is None
