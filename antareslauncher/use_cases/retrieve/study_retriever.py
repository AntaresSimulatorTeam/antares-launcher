import logging
import typing as t

from datetime import datetime, timedelta

from antareslauncher.data_repo.data_reporter import DataReporter
from antareslauncher.disk_space import is_disk_full_error
from antareslauncher.study_dto import StudyDTO
from antareslauncher.use_cases.retrieve.clean_remote_server import RemoteServerCleaner
from antareslauncher.use_cases.retrieve.download_final_zip import FinalZipDownloader
from antareslauncher.use_cases.retrieve.final_zip_extractor import FinalZipExtractor
from antareslauncher.use_cases.retrieve.log_downloader import LogDownloader
from antareslauncher.use_cases.retrieve.state_updater import StateUpdater

logger = logging.getLogger(__name__)

#: Maximum duration of a series of failed retrievals, before the job is given up.
DEFAULT_MAX_FAILURE_DURATION = timedelta(hours=24)


def _describe(exc: BaseException) -> str:
    """
    Type and message of an exception.

    `str()` is empty for some exceptions (`EOFError`), `repr()` drops the file name of an `OSError`.
    """
    message = str(exc)
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


class StudyRetriever:
    """
    Retrieves the state, the logs and the results of a job.

    A job is not given up on a failure which says nothing about the job itself: unreachable
    cluster, local disk full, results not found yet. Its retrieval is tried again at the next call.
    To avoid following a job forever, such failures must not last more than `max_failure_duration`.
    """

    def __init__(
        self,
        state_updater: StateUpdater,
        logs_downloader: LogDownloader,
        final_zip_downloader: FinalZipDownloader,
        remote_server_cleaner: RemoteServerCleaner,
        zip_extractor: FinalZipExtractor,
        reporter: DataReporter,
        max_failure_duration: timedelta = DEFAULT_MAX_FAILURE_DURATION,
    ):
        self.state_updater = state_updater
        self.logs_downloader = logs_downloader
        self.final_zip_downloader = final_zip_downloader
        self.remote_server_cleaner = remote_server_cleaner
        self.zip_extractor = zip_extractor
        self.reporter = reporter
        self.max_failure_duration = max_failure_duration

    def retrieve(self, study: StudyDTO) -> None:
        if not study.done:
            try:
                failure = self._run_steps(study)
                self._check_failure_duration(study, failure)

            except Exception as e:
                # The exception is not re-raised, but the job is marked as failed.
                # The reason must be visible: `str()` of some exceptions is empty (`EOFError`).
                logger.exception(f'"{study.name}" (JOBID={study.job_id}): unexpected error, the job is given up')
                self._give_up(study, _describe(e))

            finally:
                self.reporter.save_study(study)

    def _run_steps(self, study: StudyDTO) -> str:
        """
        Run the retrieval steps: each one does nothing until the job has reached the right state.

        Returns:
            The reason why the retrieval of the job is failing, an empty string if all is well.
        """
        state_error = self.state_updater.run(study)
        disk_full_error: t.Optional[OSError] = None
        try:
            self.logs_downloader.run(study)
            self.final_zip_downloader.download(study)
            self.remote_server_cleaner.clean(study)
            self.zip_extractor.extract_final_zip(study)
        except OSError as e:
            if not is_disk_full_error(e):
                raise
            # A full disk says nothing about the job, and nothing has been removed from the cluster:
            # the remaining steps are run at the next call.
            logger.error(f'"{study.name}" (JOBID={study.job_id}): local disk full, retrieval postponed: {e}')
            disk_full_error = e

        study.done = study.with_error or (
            study.logs_downloaded
            and bool(study.local_final_zipfile_path)
            and study.remote_server_is_clean
            and study.final_zip_extracted
        )

        if study.done:
            return ""
        if study.finished and disk_full_error is not None:
            return _describe(disk_full_error)
        if isinstance(state_error, Exception):
            return _describe(state_error)
        if study.finished:
            # The job is over: its retrieval should have been completed during this call.
            return (
                "simulation finished, but results not retrieved"
                f" (logs downloaded: {study.logs_downloaded},"
                f" ZIP downloaded: {bool(study.local_final_zipfile_path)},"
                f" ZIP extracted: {study.final_zip_extracted})"
            )
        # The job is pending or running, and its state is known.
        return ""

    def _check_failure_duration(self, study: StudyDTO, failure: str) -> None:
        """Give the job up if its retrieval has been failing for too long."""
        if not failure:
            study.failing_since = None
            return

        now = datetime.now()
        if study.failing_since is None:
            study.failing_since = now
            logger.warning(
                f'"{study.name}" (JOBID={study.job_id}): retrieval is failing, the job is kept'
                f" and tried again until {now + self.max_failure_duration:%Y-%m-%d %H:%M:%S}: {failure}"
            )

        if now - study.failing_since > self.max_failure_duration:
            max_hours = self.max_failure_duration.total_seconds() / 3600
            reason = f"{failure}, failing since {study.failing_since:%Y-%m-%d %H:%M:%S} (limit: {max_hours:g} h)"
            logger.error(f'"{study.name}" (JOBID={study.job_id}): the job is given up: {reason}')
            self._give_up(study, reason)

    @staticmethod
    def _give_up(study: StudyDTO, reason: str) -> None:
        study.with_error = True
        study.done = True
        study.job_state = f"Internal error: {reason}"
