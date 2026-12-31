"""Watching the disk, so an unattended instance degrades instead of dying.

Everything added around the content archive - archiving on every parse, and
later scheduled collection and downloaded media - shares one property the rest
of this system did not have: it writes unboundedly, without anyone asking it to,
for as long as the instance is running. That is exactly the thing a self-hoster
leaves overnight.

The guard is deliberately NOT a retention policy. Nothing here deletes anything.
It measures, it warns, and past a threshold it stops the writers that nobody is
waiting on - background collection and new download jobs - while leaving
interactive reads untouched. Turning a full disk into "my API is down" would be
a worse outage than the one being prevented, and deleting a user's archive to
free space would be worse than either: the archive exists precisely to outlive
the platform.

What "full" means is measured on the filesystem, not inferred from row counts.
``shutil.disk_usage`` on the database, media and backup volumes is the only
number that accounts for WAL, indexes, chunk overhead, other containers and
whatever else shares the volume - none of which a SUM over table sizes can see.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from dtk.core.logging import get_logger

log = get_logger(__name__)

#: Where to measure, as the API and worker see it: Postgres's own data volume,
#: mounted read-only into both for this and nothing else, the media volume the
#: downloader writes to, and the keyframe volume the transcriber writes to. A
#: path that does not exist is skipped rather than treated as full - an
#: instance without the downloader has no media volume, and a compose file of
#: the operator's own may not mount the database.
#:
#: The database path used to be ``/var/lib/dtk``, which nothing is mounted at
#: (#834). In a container that is the image's own layer, so the guard measured
#: Docker's storage - shared with every other image on the host - and warned,
#: and could have paused downloads, over a disk holding none of dtk's data.
DB_PATH: Final = "/var/lib/dtk/postgres"
MEDIA_PATH: Final = "/var/lib/dtk/media"
#: Frames extracted by the transcriber (#908). A volume of its own rather than
#: a directory inside the media archive, because the transcriber cannot write
#: there, and measured here for the same reason the media volume is: it grows
#: with every transcription that asked for frames, with nobody watching.
KEYFRAMES_PATH: Final = "/var/lib/dtk/keyframes"


def default_paths() -> tuple[str, ...]:
    """Every volume this instance writes to: database, media, keyframes, backups.

    The backup directory is read per call, from DTK_BACKUP_DIR, for the reason
    :func:`dtk.ops.backup.default_backup_dir` gives. An install without Docker
    has only that one, and it is on the disk that install writes to.
    """
    from dtk.ops.backup import default_backup_dir

    return (DB_PATH, MEDIA_PATH, KEYFRAMES_PATH, str(default_backup_dir()))


class CapacityState(StrEnum):
    """How much room is left, as three states rather than a percentage.

    Three, because there are exactly three behaviours: carry on, tell someone,
    and stop the writers nobody is waiting on.
    """

    OK = "ok"
    WARN = "warn"
    #: Background writers pause. Interactive reads never do.
    FULL = "full"


@dataclass(frozen=True, slots=True)
class VolumeUsage:
    path: str
    total_bytes: int
    used_bytes: int
    free_bytes: int

    @property
    def used_percent(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return round(self.used_bytes / self.total_bytes * 100, 1)


@dataclass(frozen=True, slots=True)
class CapacityReport:
    state: CapacityState
    volumes: tuple[VolumeUsage, ...]
    #: Which volume drove the verdict, for the message an operator reads.
    worst_path: str | None = None
    worst_percent: float = 0.0
    detail: str = ""

    @property
    def paused(self) -> bool:
        """Whether background writers should stand down this tick."""
        return self.state is CapacityState.FULL

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "paused": self.paused,
            "worst_path": self.worst_path,
            "worst_percent": self.worst_percent,
            "detail": self.detail,
            "volumes": [
                {
                    "path": volume.path,
                    "total_bytes": volume.total_bytes,
                    "used_bytes": volume.used_bytes,
                    "free_bytes": volume.free_bytes,
                    "used_percent": volume.used_percent,
                }
                for volume in self.volumes
            ],
        }


def measure(paths: tuple[str, ...] | None = None) -> tuple[VolumeUsage, ...]:
    """Free space per volume, skipping paths this deployment does not have.

    Two paths on the same filesystem report the same numbers, which is correct:
    they are competing for the same space, and pretending otherwise is how a
    guard passes while the disk fills.
    """
    seen: dict[tuple[int, int], VolumeUsage] = {}
    for raw in default_paths() if paths is None else paths:
        path = Path(raw)
        if not path.exists():
            continue
        try:
            usage = shutil.disk_usage(path)
            stat = path.stat()
        except OSError as exc:
            log.warning("ops.capacity.unreadable", path=raw, error=str(exc))
            continue
        # Deduplicate by device, so one filesystem mounted at two paths is not
        # counted twice in the worst-volume calculation.
        key = (stat.st_dev, usage.total)
        if key not in seen:
            seen[key] = VolumeUsage(
                path=raw, total_bytes=usage.total, used_bytes=usage.used, free_bytes=usage.free
            )
    return tuple(seen.values())


def evaluate(
    *,
    warn_percent: float,
    hard_stop_percent: float,
    paths: tuple[str, ...] | None = None,
) -> CapacityReport:
    """Decide the state from the fullest volume this instance can see.

    The fullest, not the average: the disk that fills first is the one that
    breaks things, and averaging it against an empty second volume is how a
    guard reports healthy while Postgres is failing to write.
    """
    volumes = measure(default_paths() if paths is None else paths)
    if not volumes:
        # Nothing measurable - a test environment, or a path layout this
        # deployment does not use. Not an emergency, and not a licence to claim
        # everything is fine either.
        return CapacityReport(state=CapacityState.OK, volumes=(), detail="no measurable volume")

    worst = max(volumes, key=lambda volume: volume.used_percent)
    if worst.used_percent >= hard_stop_percent:
        state = CapacityState.FULL
    elif worst.used_percent >= warn_percent:
        state = CapacityState.WARN
    else:
        state = CapacityState.OK
    return CapacityReport(
        state=state,
        volumes=volumes,
        worst_path=worst.path,
        worst_percent=worst.used_percent,
        detail=f"{worst.path} is {worst.used_percent}% full",
    )


__all__ = [
    "DB_PATH",
    "MEDIA_PATH",
    "CapacityReport",
    "CapacityState",
    "VolumeUsage",
    "default_paths",
    "evaluate",
    "measure",
]
