"""Convert ANYmal pose updates to recording samples and persist them during recording."""

import logging
from pathlib import Path

from pydantic import ValidationError
from robot_interface.recording_models import PoseSample, RecordingPose

from isar_anymal.robot.api.anymal_api.server_sent_event_handlers.pose_handler import (
    PoseUpdate,
)

logger = logging.getLogger(__name__)

POSE_LOG_FILENAME = "poses.jsonl"


def pose_update_to_sample(
    update: PoseUpdate, map_name: str | None = None
) -> PoseSample:
    """Convert an asset-frame ANYmal pose update into a recording pose sample."""
    return PoseSample(
        received_at=update.received_at.isoformat(),
        source_timestamp=update.source_timestamp,
        pose=RecordingPose.from_alitra(update.pose),
        map_name=map_name,
    )


def append_pose_sample(directory: Path, sample: PoseSample) -> None:
    """Append one serialized pose sample to the session's durable JSONL log."""
    directory.mkdir(exist_ok=True)
    line = sample.model_dump_json(by_alias=True, exclude_none=True)
    with (directory / POSE_LOG_FILENAME).open("a", encoding="utf-8") as handle:
        handle.write(f"{line}\n")


def load_pose_samples(directory: Path) -> list[PoseSample] | None:
    """Load persisted pose samples for a session, or None when no pose log exists."""
    path = directory / POSE_LOG_FILENAME
    if not path.exists():
        return None
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        logger.warning("Could not read pose log %s; skipping pose samples", path.name)
        return None
    samples: list[PoseSample] = []
    for line in content.splitlines():
        if not line.strip():
            continue
        try:
            samples.append(PoseSample.model_validate_json(line))
        except ValidationError:
            logger.warning("Skipping malformed pose sample line in %s", path.name)
    return samples
