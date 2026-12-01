import contextlib
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from alitra import Frame, Orientation, Pose, Position, Transform
from robot_interface.models.exceptions.robot_exceptions import RobotTelemetryException

from isar_anymal.config import settings
from isar_anymal.robot.api.anymal_api.models import PoseValueDto, StateEventDto
from isar_anymal.robot.api.anymal_api.server_sent_event_handlers.utilities import (
    import_transform_from_map_file,
)
from isar_anymal.robot.api.sse_handler import SSEHandler

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PoseUpdate:
    pose: Pose
    received_at: datetime
    source_timestamp: str | None = None


def parse_anymal_timestamp(raw: str | None) -> str | None:
    """Convert an ANYmal nanosecond or ISO-8601 timestamp string to UTC ISO-8601."""
    if not raw:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    if stripped.isdigit():
        try:
            return datetime.fromtimestamp(int(stripped) / 1e9, tz=UTC).isoformat()
        except OverflowError, OSError, ValueError:
            return None
    try:
        parsed = datetime.fromisoformat(stripped)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC).isoformat()
    return parsed.astimezone(UTC).isoformat()


class PoseHandler:
    def __init__(self):
        self.pose: Pose | None = None
        self.timestamp: str | None = None
        self.pose_sse_handler: SSEHandler = SSEHandler()
        self.transform: Transform = import_transform_from_map_file()
        self._pose_lock: threading.Lock = threading.Lock()
        self._latest_update: PoseUpdate | None = None
        self._pose_listeners: list[Callable[[PoseUpdate], None]] = []
        self._pose_listeners_lock: threading.Lock = threading.Lock()

        self.register_update_pose_callback()

    def add_pose_listener(self, listener: Callable[[PoseUpdate], None]) -> None:
        with self._pose_listeners_lock:
            if listener not in self._pose_listeners:
                self._pose_listeners.append(listener)

    def remove_pose_listener(self, listener: Callable[[PoseUpdate], None]) -> None:
        with self._pose_listeners_lock, contextlib.suppress(ValueError):
            self._pose_listeners.remove(listener)

    def get_cached_pose(self) -> PoseUpdate | None:
        with self._pose_lock:
            return self._latest_update

    def set_pose(self, pose_value: PoseValueDto) -> None:
        """Set the ANYmal pose

        :param pose_value: The pose value received from the callback is expected to be of type
        PoseValueDto.
        """
        try:
            pose = Pose(
                position=Position(
                    x=pose_value.position.x,
                    y=pose_value.position.y,
                    z=pose_value.position.z,
                    frame=Frame("robot"),
                ),
                orientation=Orientation(
                    x=pose_value.orientation.qx,
                    y=pose_value.orientation.qy,
                    z=pose_value.orientation.qz,
                    w=pose_value.orientation.qw,
                    frame=Frame("robot"),
                ),
                frame=Frame("robot"),
            )
        except (AttributeError, TypeError) as e:
            raise RobotTelemetryException("Could not get robot pose") from e

        if pose.orientation == Orientation(x=0, y=0, z=0, w=0, frame=Frame("robot")):
            # Avoid zero norm
            pose.orientation.w = 1

        self.pose = self.transform.transform_pose(
            pose, from_=Frame("robot"), to_=Frame("asset")
        )

    def set_timestamp(self, timestamp: str) -> None:
        """Set the ANYmal battery timestamp

        :param timestamp: Timestamp for the event given in nanoseconds since epoch
        """
        self.timestamp = timestamp

    def _notify_pose_listeners(self, update: PoseUpdate) -> None:
        with self._pose_listeners_lock:
            listeners = list(self._pose_listeners)
        for listener in listeners:
            try:
                listener(update)
            except Exception:
                logger.warning("Pose listener raised an unexpected error")

    def update_pose_callback(self, event: StateEventDto) -> None:
        # State events are not guaranteed to contain a pose
        if event.pose is None or event.pose.pose is None:
            logger.debug(f"Ignoring state event without pose: {event}")
            return
        try:
            self.set_pose(event.pose.pose.value)
            self.set_timestamp(event.timestamp)
        except RobotTelemetryException, Exception:
            logger.exception(f"Failed to update ANYmal pose from event: {event}")
            return
        if self.pose is None:
            return
        update = PoseUpdate(
            pose=self.pose,
            received_at=datetime.now(UTC),
            source_timestamp=parse_anymal_timestamp(
                event.pose.timestamp or event.timestamp
            ),
        )
        with self._pose_lock:
            self._latest_update = update
        self._notify_pose_listeners(update)

    def register_update_pose_callback(self) -> None:
        url: str = (
            f"{settings.SERVER_URL}/anymal-api/events/state?anymal={settings.ROBOT_NAME}"
        )
        self.pose_sse_handler.activate_sse_listening_thread(
            url=url,
            on_event=self.update_pose_callback,
            model_type=StateEventDto,
        )
