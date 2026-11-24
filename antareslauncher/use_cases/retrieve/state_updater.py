import logging
import typing as t

from antareslauncher.display.display_terminal import DisplayTerminal
from antareslauncher.remote_environnement.remote_environment_with_slurm import (
    GetJobStateError,
    RemoteEnvironmentWithSlurm,
)
from antareslauncher.study_dto import StudyDTO

LOG_NAME = f"{__name__}.RetrieveController"

logger = logging.getLogger(__name__)


class StateUpdater:
    def __init__(
        self,
        env: RemoteEnvironmentWithSlurm,
        display: DisplayTerminal,
    ):
        self._env = env
        self._display = display

    def _show_job_state_message(self, study: StudyDTO) -> None:
        if study.done:
            self._display.show_message(
                f'"{study.name}": (JOBID={study.job_id}): everything is done',
                LOG_NAME,
            )
        elif study.job_id:
            self._display.show_message(
                f'"{study.name}": (JOBID={study.job_id}): {study.job_state}',
                LOG_NAME,
            )
        else:
            self._display.show_error(
                f'"{study.name}": Job was NOT submitted',
                LOG_NAME,
            )

    def run(self, study: StudyDTO) -> t.Optional[Exception]:
        """Gets the job state flags from the environment and update the IStudyDTO flags then save study

        Reading the state of a job changes nothing on the cluster and says nothing about the job:
        whatever the error, the flags are left unchanged and the state is read again at the next call.

        Args:
            study: The study data transfer object

        Returns:
            The error which prevented reading the job state, `None` if the flags are up-to-date.
        """
        error: t.Optional[Exception] = None
        if not study.done and not study.with_error:
            try:
                # set current study job state flags
                if study.job_id:
                    s, f, e = self._env.get_job_state_flags(study)
                else:
                    s, f, e = False, False, False
                study.started = s
                study.finished = f
                study.with_error = e
            except GetJobStateError as exc:
                # We just could not get the job state this time, not an issue we can retry later
                self._display.show_error(
                    f'Failed to retrieve updated status for study {study.name}": {exc}',
                    LOG_NAME,
                )
                error = exc
            except Exception as exc:
                # Unknown error (network, unexpected output...): the job may be fine as well.
                # The state is read every few seconds: the traceback is only logged when the failure starts.
                logger.error(
                    f'Unexpected error while retrieving the status of study "{study.name}"'
                    f" (JOBID={study.job_id}): {type(exc).__name__}: {exc}",
                    exc_info=study.failing_since is None,
                )
                error = exc

        # set current study job state
        if study.with_error:
            study.job_state = "Ended with error"
        elif study.finished:
            study.job_state = "Finished"
        elif study.started:
            study.job_state = "Running"
        else:
            study.job_state = "Pending"

        self._show_job_state_message(study)
        return error

    def run_on_list(self, studies: t.Sequence[StudyDTO]) -> None:
        self._display.show_message("Checking status of the studies:", LOG_NAME)
        for study in sorted(studies, key=lambda x: x.done, reverse=True):
            self.run(study)
