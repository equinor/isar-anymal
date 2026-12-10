import logging

from robot_interface.models.exceptions.robot_exceptions import (
    RobotCommunicationException,
    RobotException,
    RobotMissionStatusException,
    RobotTaskStatusException,
)
from robot_interface.models.mission.status import MissionStatus, TaskStatus

from isar_anymal.config import settings
from isar_anymal.robot.api.anymal_api.enums import (
    ANYmalMissionStatus,
    ANYmalTaskStatus,
    Outcome,
)
from isar_anymal.robot.api.anymal_api.models import MissionEventDto, TaskSummaryDto
from isar_anymal.robot.api.sse_handler import SSEHandler

logger = logging.getLogger(__name__)


class MissionStatusHandler:
    def __init__(self) -> None:
        self.last_mission_event: MissionEventDto | None = None
        # The robot reports Environment API tasks by label, which ISAR sets to its task ID.
        self.undock_task_label: str = "undock"
        self.mission_status_sse_handler: SSEHandler = SSEHandler()

        self.register_update_mission_event_callback()

    def update_mission_event_callback(self, event: MissionEventDto) -> None:
        self.last_mission_event = event

    def register_update_mission_event_callback(self) -> None:
        url: str = (
            f"{settings.SERVER_URL}/anymal-api/events/mission-progress?anymal={settings.ROBOT_NAME}"
        )
        self.mission_status_sse_handler.activate_sse_listening_thread(
            url=url,
            on_event=self.update_mission_event_callback,
            model_type=MissionEventDto,
        )

    def get_task_status(self, task_id: str) -> TaskStatus:
        task_status: ANYmalTaskStatus | None = None
        task_outcome: Outcome | None = None
        task_summaries: list[TaskSummaryDto] = self._get_anymal_task_summaries()
        for task_summary in task_summaries:
            if task_summary.task_id == task_id:
                task_status = task_summary.status
                task_outcome = task_summary.outcome
            elif task_summary.task_id == self.undock_task_label:
                if (
                    task_summary.status == ANYmalTaskStatus.TS_COMPLETED
                    and task_summary.outcome == Outcome.OC_FAILURE
                ):
                    return TaskStatus.Failed

        return self._anymal_task_summary_to_task_status(task_status, task_outcome)

    def last_mission_was_successful_dock(self) -> bool:
        event: MissionEventDto | None = self.last_mission_event
        if event is None or event.metadata is None:
            return False
        if event.metadata.mission_id != settings.DOCK_MISSION_NAME:
            return False
        try:
            return self.get_mission_status() == MissionStatus.Successful
        except RobotException:
            return False

    def get_mission_status(self, *, stored_mission: bool = False) -> MissionStatus:
        try:
            anymal_mission_status: ANYmalMissionStatus = (
                self._get_anymal_mission_status()
            )
        except RobotCommunicationException:
            return MissionStatus.NotStarted

        if anymal_mission_status == ANYmalMissionStatus.MS_PAUSED:
            return MissionStatus.Paused
        elif anymal_mission_status == ANYmalMissionStatus.MS_RUNNING:
            return MissionStatus.InProgress
        elif anymal_mission_status == ANYmalMissionStatus.MS_NA:
            raise RobotMissionStatusException("Mission status is not available")

        try:
            task_summaries: list[TaskSummaryDto] = self._get_anymal_task_summaries()
            task_statuses = [
                self._anymal_task_summary_to_task_status(task.status, task.outcome)
                for task in task_summaries
            ]
        except RobotTaskStatusException:
            raise RobotMissionStatusException(
                "Received an unsupported task status, and could therefore not calculate mission status"
            )

        if stored_mission and not task_summaries:
            summary = self.last_mission_event.mission_summary
            if anymal_mission_status == ANYmalMissionStatus.MS_COMPLETED:
                if summary.outcome in (
                    Outcome.OC_SUCCESS,
                    Outcome.OC_NORMAL,
                    Outcome.OC_ANOMALY,
                ):
                    return MissionStatus.Successful
                if summary.outcome == Outcome.OC_FAILURE:
                    return MissionStatus.Failed
            error_message = (
                "Cannot determine stored mission status without task summaries: "
                f"status={anymal_mission_status}, outcome={summary.outcome}"
            )
            logger.error(error_message)
            raise RobotMissionStatusException(error_message)

        if all(status == TaskStatus.NotStarted for status in task_statuses):
            return MissionStatus.NotStarted
        if any(
            status in [TaskStatus.InProgress, TaskStatus.NotStarted]
            for status in task_statuses
        ):
            return MissionStatus.InProgress
        if all(status == TaskStatus.Successful for status in task_statuses):
            return MissionStatus.Successful
        if all(status == TaskStatus.Failed for status in task_statuses):
            return MissionStatus.Failed
        if any(status == TaskStatus.Cancelled for status in task_statuses):
            return MissionStatus.Cancelled
        if any(status == TaskStatus.Failed for status in task_statuses):
            # Stored missions have no ISAR tasks to show which part failed.
            return MissionStatus.Failed if stored_mission else MissionStatus.Successful
        raise RobotMissionStatusException("Unhandled mission status detected")

    def _get_anymal_task_summaries(self) -> list[TaskSummaryDto]:
        if self.last_mission_event is None:
            raise RobotCommunicationException(
                "Tried to retrieve task status before the first mission event was received"
            )
        return self.last_mission_event.mission_summary.task_summaries

    def _get_anymal_mission_status(self) -> ANYmalMissionStatus:
        if self.last_mission_event is None:
            raise RobotCommunicationException(
                "Tried to retrieve mission status before the first mission event was received"
            )

        return self.last_mission_event.mission_summary.status

    @staticmethod
    def _anymal_task_summary_to_task_status(
        task_status: ANYmalTaskStatus, task_outcome: Outcome
    ) -> TaskStatus:
        if task_status == ANYmalTaskStatus.TS_NA:
            logger.error(f"Task status is not available: {task_status}")
            raise RobotTaskStatusException("Task status not available")

        if task_status == ANYmalTaskStatus.TS_COMPLETED:
            if (
                task_outcome == Outcome.OC_SUCCESS
                or task_outcome == Outcome.OC_NORMAL
                # Currently treating anomalies as successful outcomes from ISAR perspective
                or task_outcome == Outcome.OC_ANOMALY
            ):
                return TaskStatus.Successful
            elif task_outcome == Outcome.OC_FAILURE:
                return TaskStatus.Failed
            elif task_outcome == Outcome.OC_NA:
                raise RobotTaskStatusException("Task outcome not available")
            else:
                raise RobotTaskStatusException(
                    f"Received an unsupported task outcome: {task_outcome}"
                )
        elif task_status == ANYmalTaskStatus.TS_ONGOING:
            return TaskStatus.InProgress
        elif task_status == ANYmalTaskStatus.TS_UPCOMING:
            return TaskStatus.NotStarted
        elif task_status == ANYmalTaskStatus.TS_PREEMPTED:
            return TaskStatus.Paused

        logger.error(f"Received an unsupported task status: {task_status}")
        raise RobotTaskStatusException("Received an unsupported task status")
