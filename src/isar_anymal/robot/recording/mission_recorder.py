"""Driver-owned background sessions with recoverable segments and private uploads."""

import asyncio
import hashlib
import logging
import threading
from datetime import UTC, datetime
from pathlib import Path

from robot_interface.mission_recording import MissionRecorder
from robot_interface.recording_models import PoseSample, RecordingGap
from robot_interface.recording_publisher import RecordingPublisher

from isar_anymal.robot.api.anymal_api.server_sent_event_handlers.pose_handler import (
    PoseHandler,
    PoseUpdate,
)
from isar_anymal.robot.recording.models import (
    CameraEvent,
    Capture,
    CaptureMetadata,
    DriverCameraRecording,
    DriverRecordingSession,
    RecordedSegment,
)
from isar_anymal.robot.recording.pose_collector import (
    append_pose_sample,
    pose_update_to_sample,
)
from isar_anymal.robot.recording.session_finalizer import (
    FINALIZED_MARKER,
    SessionFinalizer,
)

logger = logging.getLogger(__name__)


def timestamp() -> str:
    return datetime.now(UTC).isoformat()


class AnymalMissionRecorder(MissionRecorder):
    """A driver's single background loop owns all metadata and media callbacks."""

    pose_handler: PoseHandler | None = None
    map_name: str | None = None

    def __init__(
        self,
        capture: Capture,
        publisher: RecordingPublisher,
        *,
        directory: Path,
        pose_handler: PoseHandler | None = None,
        map_name: str | None = None,
    ) -> None:
        self.capture = capture
        self.publisher = publisher
        self.directory = directory
        self.pose_handler = pose_handler
        self.map_name = map_name
        self.directory.mkdir(parents=True, exist_ok=True)
        self.sessions: dict[str, DriverRecordingSession] = {}
        self.workers: dict[str, tuple[asyncio.Event, asyncio.Task[None]]] = {}
        self.closing = False
        self.ready = threading.Event()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(
            target=self._run_loop, name="Mission recordings", daemon=True
        )
        self.thread.start()
        if not self.ready.wait(5):
            raise RuntimeError("Recording loop did not start")
        if self.pose_handler is not None:
            self.pose_handler.add_pose_listener(self._on_pose_update)

    def start(self, mission_id: str, mission_name: str) -> None:
        self.loop.call_soon_threadsafe(self._start_session, mission_id, mission_name)

    def stop(self, mission_id: str, interrupted: bool = False) -> None:
        self.loop.call_soon_threadsafe(self._stop_session, mission_id, interrupted)

    def close(self) -> None:
        if self.pose_handler is not None:
            self.pose_handler.remove_pose_listener(self._on_pose_update)
        if not self.thread.is_alive():
            return
        future = asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop)
        try:
            future.result(timeout=20)
        except Exception:  # Bounded recorder shutdown.
            logger.warning("Recording shutdown incomplete; durable segments retained")
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=2)
        if not self.thread.is_alive():
            logger.info("Recording background thread stopped")

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        finalized_catalogs = self._recover_sessions()
        if finalized_catalogs:
            self.loop.create_task(
                asyncio.to_thread(self._prune_finalized_catalogs, finalized_catalogs)
            )
        self.maintenance = self.loop.create_task(self._maintain_sessions())
        self.ready.set()
        try:
            self.loop.run_forever()
        finally:
            tasks = asyncio.all_tasks(self.loop)
            for task in tasks:
                task.cancel()
            self.loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            self.loop.close()

    def _recover_sessions(self) -> list[Path]:
        finalized_catalogs: list[Path] = []
        for path in self.directory.glob("*/session.json"):
            if (path.parent / FINALIZED_MARKER).is_file():
                finalized_catalogs.append(path)
                continue
            session = DriverRecordingSession.model_validate_json(path.read_text())
            logger.info(
                "Recording session recovered mission_id=%s previous_status=%s interrupted=%s",
                session.run_id,
                session.status,
                not bool(session.ended_at),
            )
            if not session.ended_at:
                session.status = "Processing"
                session.ended_at = timestamp()
                session.gaps.append(
                    RecordingGap(
                        at=timestamp(),
                        reason="ISAR restarted; mission continuity unknown",
                    )
                )
                self._persist(session)
            self.sessions[session.run_id] = session
        return finalized_catalogs

    @staticmethod
    def _prune_finalized_catalogs(catalogs: list[Path]) -> None:
        failures = 0
        for path in catalogs:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                failures += 1
        logger.info(
            "Finalized recording catalogs cleaned up: %d", len(catalogs) - failures
        )
        if failures:
            logger.warning(
                "Could not remove %d finalized recording catalogs; will retry on startup",
                failures,
            )

    def _session_directory(self, mission_id: str) -> Path:
        return self.directory / hashlib.sha256(mission_id.encode()).hexdigest()

    def _persist(self, session: DriverRecordingSession) -> None:
        directory = self._session_directory(session.run_id)
        directory.mkdir(exist_ok=True)
        temporary = directory / "session.tmp"
        temporary.write_text(session.model_dump_json(by_alias=True, exclude_none=True))
        temporary.replace(directory / "session.json")

    async def _publish(self, session: DriverRecordingSession) -> None:
        await self.publisher.publish_session(session)

    def _on_pose_update(self, update: PoseUpdate) -> None:
        if self.closing or not self.workers or not self.loop.is_running():
            return
        sample = pose_update_to_sample(update, map_name=self.map_name)
        try:
            self.loop.call_soon_threadsafe(self._record_pose_sample, sample)
        except RuntimeError:
            return

    def _record_pose_sample(self, sample: PoseSample) -> None:
        for run_id in self.workers:
            session = self.sessions.get(run_id)
            if session is not None and session.ended_at is None:
                append_pose_sample(self._session_directory(session.run_id), sample)

    def _record_initial_cached_pose(self, session: DriverRecordingSession) -> None:
        if self.pose_handler is None:
            return
        cached = self.pose_handler.get_cached_pose()
        if cached is None:
            return
        sample = pose_update_to_sample(cached, map_name=self.map_name)
        try:
            append_pose_sample(self._session_directory(session.run_id), sample)
        except OSError:
            logger.warning(
                "Could not write initial pose sample for mission_id=%s; continuing recording",
                session.run_id,
                exc_info=True,
            )

    def _start_session(self, mission_id: str, mission_name: str) -> None:
        if self.closing or mission_id in self.workers:
            return
        if (self._session_directory(mission_id) / FINALIZED_MARKER).is_file():
            return
        existing = self.sessions.get(mission_id)
        if existing and existing.ended_at:
            return
        session = existing or DriverRecordingSession(
            run_id=mission_id,
            mission_name=mission_name,
            status="Starting",
            started_at=timestamp(),
            mission_started_at=timestamp(),
            cameras={},
        )
        self.sessions[mission_id] = session
        self._persist(session)
        self._record_initial_cached_pose(session)
        stop = asyncio.Event()
        task = asyncio.create_task(self._capture_session(session, stop))
        self.workers[mission_id] = (stop, task)
        logger.info("Recording started mission_id=%s", mission_id)

    def _stop_session(self, mission_id: str, interrupted: bool) -> None:
        session = self.sessions.get(mission_id)
        if not session or session.ended_at:
            return
        session.ended_at = timestamp()
        if interrupted:
            session.gaps.append(
                RecordingGap(at=timestamp(), reason="Mission monitoring interrupted")
            )
        self._persist(session)
        if mission_id in self.workers:
            self.workers[mission_id][0].set()
        logger.info(
            "Recording stop requested mission_id=%s interrupted=%s",
            mission_id,
            interrupted,
        )

    async def _capture_session(
        self, session: DriverRecordingSession, stop: asyncio.Event
    ) -> None:
        def open_segment(camera: str, metadata: CaptureMetadata) -> Path:
            recording = session.cameras.setdefault(
                camera,
                DriverCameraRecording(
                    camera_id=camera,
                    key=hashlib.sha256(camera.encode()).hexdigest()[:20],
                    status="Recording",
                ),
            )
            recording.apply_metadata(metadata)
            recording.status = "Recording"
            recording.segments += 1
            recording.recorded_segments.append(
                RecordedSegment(segment_index=recording.segments)
            )
            recording.events.append(CameraEvent(type="started", at=timestamp()))
            logger.debug(
                "Recording segment opened mission_id=%s camera_id=%s segment=%s codec=%s",
                session.run_id,
                camera,
                recording.segments,
                recording.capture_metadata.source_codec,
            )
            session.status = "Recording"
            session.error = None
            self._persist(session)
            return (
                self._session_directory(session.run_id)
                / f"{recording.key}-{recording.segments:05}.mkv"
            )

        def update_camera(camera: str, metadata: CaptureMetadata) -> None:
            recording = session.cameras[camera]
            recording.apply_metadata(metadata)
            if metadata.last_frame_at is None or not recording.recorded_segments:
                return
            segment = recording.recorded_segments[-1]
            if segment.first_frame_at is not None:
                return

            first_frame_at = datetime.fromtimestamp(
                metadata.last_frame_at, UTC
            ).isoformat()
            segment.first_frame_at = first_frame_at
            if recording.first_frame_at is None:
                recording.first_frame_at = first_frame_at
                logger.info(
                    "First recording footage received mission_id=%s camera_id=%s",
                    session.run_id,
                    camera,
                )
            self._persist(session)

        try:
            while not stop.is_set():
                try:
                    await self.capture(stop, open_segment, update_camera)
                except Exception as error:  # Retry capture failures.
                    reason = f"Native receiver failed ({type(error).__name__})"
                    repeated_failure = session.error == reason
                    session.status = "Reconnecting"
                    session.error = reason
                    session.gaps.append(RecordingGap(at=timestamp(), reason=reason))
                    self._persist(session)
                    if not repeated_failure:
                        logger.warning(
                            "Recording capture failed mission_id=%s error_type=%s; reconnecting",
                            session.run_id,
                            type(error).__name__,
                        )
                if not stop.is_set():
                    await asyncio.sleep(2)
            session.status = "Processing"
            session.ended_at = session.ended_at or timestamp()
            self._persist(session)
            await self._finalize(session)
        finally:
            self.workers.pop(session.run_id, None)

    async def _finalize(self, session: DriverRecordingSession) -> None:
        finalizer = SessionFinalizer(self.publisher, self._persist, self._publish)
        directory = self._session_directory(session.run_id)
        await finalizer.finalize_session(session, directory)
        (directory / "session.json").unlink(missing_ok=True)
        self.sessions.pop(session.run_id, None)

    async def _maintain_sessions(self) -> None:
        previous_failures: dict[str, str] = {}
        while True:
            for session in list(self.sessions.values()):
                try:
                    await self._maintain_session(session)
                    previous_failures.pop(session.run_id, None)
                except Exception as error:  # Retry publication and cleanup.
                    error_type = type(error).__name__
                    if previous_failures.get(session.run_id) != error_type:
                        logger.warning(
                            "Recording maintenance will retry mission_id=%s error_type=%s",
                            session.run_id,
                            error_type,
                        )
                    previous_failures[session.run_id] = error_type
            await asyncio.sleep(5)

    async def _maintain_session(self, session: DriverRecordingSession) -> None:
        if (
            session.status in ("Processing", "Failed", "Ready", "Expired")
            and session.ended_at
            and session.run_id not in self.workers
        ):
            await self._finalize(session)
            return
        await self._publish(session)

    async def _shutdown(self) -> None:
        self.closing = True
        active = list(self.workers.items())
        for mission_id, _ in active:
            self._stop_session(mission_id, True)
        if active:
            await asyncio.wait([worker[1][1] for worker in active], timeout=15)
        self.maintenance.cancel()
        await asyncio.gather(self.maintenance, return_exceptions=True)
