"""The disk guard.

It exists so an unattended instance degrades instead of dying, which puts two
properties above everything else: it never deletes, and it never pauses the
interactive reads a person is waiting on.
"""

from __future__ import annotations

import pytest

from dtk.ops import capacity


def _volume(path: str, used_percent: float) -> capacity.VolumeUsage:
    total = 1_000_000_000
    used = int(total * used_percent / 100)
    return capacity.VolumeUsage(
        path=path, total_bytes=total, used_bytes=used, free_bytes=total - used
    )


@pytest.mark.parametrize(
    ("used_percent", "expected"),
    [
        (10.0, capacity.CapacityState.OK),
        (79.9, capacity.CapacityState.OK),
        (80.0, capacity.CapacityState.WARN),
        (91.9, capacity.CapacityState.WARN),
        (92.0, capacity.CapacityState.FULL),
        (99.9, capacity.CapacityState.FULL),
    ],
)
def test_thresholds_are_inclusive(
    used_percent: float, expected: capacity.CapacityState, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(capacity, "measure", lambda paths=(): (_volume("/db", used_percent),))
    verdict = capacity.evaluate(warn_percent=80, hard_stop_percent=92)
    assert verdict.state is expected


def test_the_fullest_volume_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Averaging is how a guard reports healthy while Postgres cannot write."""
    monkeypatch.setattr(
        capacity, "measure", lambda paths=(): (_volume("/db", 95.0), _volume("/media", 5.0))
    )
    verdict = capacity.evaluate(warn_percent=80, hard_stop_percent=92)

    assert verdict.state is capacity.CapacityState.FULL
    assert verdict.worst_path == "/db"


def test_only_the_full_state_pauses_writers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(capacity, "measure", lambda paths=(): (_volume("/db", 85.0),))
    assert capacity.evaluate(warn_percent=80, hard_stop_percent=92).paused is False

    monkeypatch.setattr(capacity, "measure", lambda paths=(): (_volume("/db", 95.0),))
    assert capacity.evaluate(warn_percent=80, hard_stop_percent=92).paused is True


def test_nothing_measurable_is_not_an_emergency(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment without these paths must not pause itself forever."""
    monkeypatch.setattr(capacity, "measure", lambda paths=(): ())
    verdict = capacity.evaluate(warn_percent=80, hard_stop_percent=92)

    assert verdict.state is capacity.CapacityState.OK
    assert verdict.paused is False
    assert "no measurable volume" in verdict.detail


def test_a_missing_path_is_skipped_rather_than_counted_as_full() -> None:
    """An instance without the downloader has no media volume; that is normal."""
    assert capacity.measure(("/definitely/not/here",)) == ()


def test_the_real_filesystem_is_readable() -> None:
    """Guards against measuring nothing forever because a path moved."""
    volumes = capacity.measure(("/",))
    assert len(volumes) == 1
    assert volumes[0].total_bytes > 0
    assert 0 <= volumes[0].used_percent <= 100


def test_one_filesystem_mounted_twice_is_counted_once() -> None:
    """Otherwise the worst-volume calculation double counts the same disk."""
    assert len(capacity.measure(("/", "/"))) == 1


def test_the_default_paths_are_the_places_dtk_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """#834: the guard measured /var/lib/dtk, which nothing was mounted at.

    In a container that is the image's own layer - Docker's storage, shared
    with every other image on the host - so it warned about a disk holding
    none of dtk's data, while the real volumes went unmeasured.
    """
    monkeypatch.setenv("DTK_BACKUP_DIR", "/srv/elsewhere/backups")

    assert capacity.default_paths() == (
        "/var/lib/dtk/postgres",
        "/var/lib/dtk/media",
        "/var/lib/dtk/keyframes",
        "/srv/elsewhere/backups",
    )


def test_evaluate_measures_the_default_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, ...]] = []

    def fake(paths: tuple[str, ...] = ()) -> tuple[capacity.VolumeUsage, ...]:
        seen.append(paths)
        return ()

    monkeypatch.setenv("DTK_BACKUP_DIR", "/srv/elsewhere/backups")
    monkeypatch.setattr(capacity, "measure", fake)
    capacity.evaluate(warn_percent=80, hard_stop_percent=92)

    assert seen == [capacity.default_paths()]


def _service_volumes(compose: dict, name: str) -> dict[str, tuple[str, bool]]:
    mounts: dict[str, tuple[str, bool]] = {}
    for entry in compose["services"][name].get("volumes") or []:
        source, target, *mode = entry.split(":")
        mounts[target] = (source, mode == ["ro"])
    return mounts


@pytest.mark.parametrize("service", ["api", "worker"])
def test_compose_mounts_every_measured_volume_where_the_guard_looks(service: str) -> None:
    """The guard and the compose file have to agree, or it measures nothing.

    The database, media and keyframe volumes are read-only: these services only
    measure them. Postgres owns the first, the downloader the second and the
    transcriber the third.
    """
    from pathlib import Path

    import yaml

    source = Path(__file__).parents[2] / "docker" / "compose.yml"
    compose = yaml.safe_load(source.read_text(encoding="utf-8"))
    mounts = _service_volumes(compose, service)
    database = _service_volumes(compose, "postgres")

    assert mounts[capacity.DB_PATH] == ("postgres-data", True)
    assert database["/home/postgres/pgdata/data"][0] == "postgres-data"
    assert mounts[capacity.MEDIA_PATH] == ("media-data", True)
    assert mounts[capacity.KEYFRAMES_PATH] == ("keyframe-data", True)
    environment = compose["services"][service]["environment"]
    assert mounts[environment["DTK_BACKUP_DIR"]] == ("backup-data", False)


def test_a_percentage_outside_the_range_is_refused() -> None:
    """0 would pause a fresh instance; 150 would silently never fire."""
    from dtk.core.config import RUNTIME_SETTINGS

    spec = RUNTIME_SETTINGS["capacity.hard_stop_percent"]
    assert spec.validate is not None
    assert spec.validate(92) == 92
    for bad in (0, 100, 150, -1):
        with pytest.raises(ValueError, match="between"):
            spec.validate(bad)
