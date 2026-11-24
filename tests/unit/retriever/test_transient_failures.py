"""
Transient infrastructure failures must not abandon a job.

Context: in production, jobs were abandoned by Antares Web (state `Internal error`) although
they kept running on SLURM:

- network resets between AW and the cluster: a cut right after the SSH banner raises an
  `EOFError` that escapes the SSH retry logic (empty error message);
- local disk full (`[Errno 28] No space left on device`) while retrieving results.

These tests reproduce both situations with the real code. They describe the expected behaviour:
the job stays in its current state and is retried at the next polling cycle.

The last sections are guardrails for that change: retrying must be bounded in time (no zombie
jobs), permanent errors must still fail the job, and an outage must not open more connections.
"""

import pytest

import errno
import logging
import shutil
import time
import typing as t
import zipfile

from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from unittest import mock

import paramiko

from antareslauncher.data_repo.data_repo_tinydb import DataRepoTinydb
from antareslauncher.data_repo.data_reporter import DataReporter
from antareslauncher.display.display_terminal import DisplayTerminal
from antareslauncher.remote_environnement.remote_environment_with_slurm import (
    GetJobStateError,
    RemoteEnvironmentWithSlurm,
)
from antareslauncher.remote_environnement.ssh_connection import SshConnection
from antareslauncher.study_dto import StudyDTO
from antareslauncher.use_cases.retrieve.clean_remote_server import RemoteServerCleaner
from antareslauncher.use_cases.retrieve.download_final_zip import FinalZipDownloader
from antareslauncher.use_cases.retrieve.final_zip_extractor import FinalZipExtractor
from antareslauncher.use_cases.retrieve.log_downloader import LogDownloader
from antareslauncher.use_cases.retrieve.state_updater import StateUpdater
from antareslauncher.use_cases.retrieve.study_retriever import StudyRetriever
from tests.unit import fake_ssh_server as fake

JOB_NAME = "11111111-2222-4333-8444-555555555555"
SCONTROL_PENDING = f"JobId=905 JobName={JOB_NAME}\n   JobState=PENDING Reason=Priority\n"

_real_sleep = time.sleep


@pytest.fixture(autouse=True)
def isolated_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Some tests use relative study paths: never write in the repository."""
    monkeypatch.chdir(tmp_path)


@pytest.fixture(name="fast_retries")
def fast_retries_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the number of retries, skip the 5-second delays."""
    monkeypatch.setattr(time, "sleep", lambda seconds: _real_sleep(min(seconds, 0.001)))


@pytest.fixture(name="ssh_server")
def ssh_server_fixture() -> t.Iterator[fake.FakeSshServer]:
    server = fake.FakeSshServer(replies={"scontrol show job": SCONTROL_PENDING})
    yield server
    server.close()


@pytest.fixture(name="connection")
def connection_fixture(ssh_server: fake.FakeSshServer, fast_retries: None) -> SshConnection:
    return SshConnection(
        config={"hostname": "127.0.0.1", "port": ssh_server.port, "username": "john.doe", "password": "x"}
    )


@pytest.fixture(name="retriever")
def retriever_fixture(connection: SshConnection) -> StudyRetriever:
    # The remote environment checks the remote directory and script with SFTP at init: not needed here.
    with (
        mock.patch.object(RemoteEnvironmentWithSlurm, "_initialise_remote_path"),
        mock.patch.object(RemoteEnvironmentWithSlurm, "_check_remote_script"),
    ):
        env = RemoteEnvironmentWithSlurm(connection, mock.Mock(), retry_attempts=5, retry_delay=0)
    env.remote_base_path = f"{fake.HOME_DIR}/REMOTE_root_antaresweb"
    display = mock.Mock(spec=DisplayTerminal)
    return StudyRetriever(
        StateUpdater(env, display),
        LogDownloader(env, display),
        FinalZipDownloader(env, display),
        RemoteServerCleaner(env, display),
        FinalZipExtractor(display),
        mock.Mock(spec=DataReporter),
    )


@pytest.fixture(name="pending_job")
def pending_job_fixture(tmp_path: Path) -> StudyDTO:
    return StudyDTO(path=str(tmp_path / JOB_NAME), job_id=905, job_log_dir=str(tmp_path / "LOGS"))


# ---------------------------------------------------------------------------
# Cause n°1: network cuts while polling the job state
# ---------------------------------------------------------------------------


class TestNetworkCutsWhilePolling:
    @pytest.mark.unit_test
    @pytest.mark.parametrize(
        "scenario",
        [
            # Already handled today: guards against regressions.
            fake.OK,
            fake.RST_BEFORE_BANNER,
            # Abandon the job today (EOFError, empty message): the production bug.
            fake.CUT_AFTER_BANNER,
            fake.CUT_AFTER_AUTH,
        ],
    )
    def test_network_cut_keeps_the_job_pending(
        self,
        retriever: StudyRetriever,
        ssh_server: fake.FakeSshServer,
        pending_job: StudyDTO,
        scenario: str,
    ) -> None:
        ssh_server.default = scenario

        retriever.retrieve(pending_job)

        assert not pending_job.with_error, f"job abandoned: {pending_job.job_state!r}"
        assert pending_job.job_state == "Pending"

    @pytest.mark.unit_test
    def test_production_burst_keeps_the_job_pending(
        self,
        retriever: StudyRetriever,
        ssh_server: fake.FakeSshServer,
        pending_job: StudyDTO,
    ) -> None:
        """Sequence seen in production: handled resets, then one cut after the banner."""
        ssh_server.queue.extend([fake.RST_BEFORE_BANNER] * 9 + [fake.CUT_AFTER_BANNER])

        retriever.retrieve(pending_job)

        assert not pending_job.with_error, f"job abandoned: {pending_job.job_state!r}"
        assert pending_job.job_state == "Pending"

    @pytest.mark.unit_test
    def test_job_is_polled_again_after_the_cut(
        self,
        retriever: StudyRetriever,
        ssh_server: fake.FakeSshServer,
        pending_job: StudyDTO,
    ) -> None:
        """After a cut, the next polling cycle must work normally."""
        ssh_server.queue.append(fake.CUT_AFTER_BANNER)
        retriever.retrieve(pending_job)

        retriever.retrieve(pending_job)

        assert not pending_job.with_error
        assert pending_job.job_state == "Pending"


class TestNetworkCutsOutsidePolling:
    """The same cuts must be handled wherever they happen: file transfers, command in progress."""

    @pytest.mark.unit_test
    @pytest.mark.parametrize(
        "operation",
        [
            # Live logs of a running job, results of a finished job.
            lambda c, tmp: c.download_files(PurePosixPath(fake.HOME_DIR), tmp, "*.txt"),
            lambda c, tmp: c.download_file(f"{fake.HOME_DIR}/job.txt", str(tmp / "job.txt")),
            lambda c, tmp: c.upload_file(str(tmp / "study.zip"), f"{fake.HOME_DIR}/study.zip"),
            # Checks made at each polling cycle, when the remote environment is initialised.
            lambda c, tmp: c.make_dir(f"{fake.HOME_DIR}/REMOTE_root_antaresweb"),
            lambda c, tmp: c.check_file_not_empty(f"{fake.HOME_DIR}/launch_antares.sh"),
            lambda c, tmp: c.remove_file(f"{fake.HOME_DIR}/study.zip"),
        ],
        ids=["download_files", "download_file", "upload_file", "make_dir", "check_file_not_empty", "remove_file"],
    )
    def test_cut_while_opening_sftp_is_reported_as_a_failure(
        self,
        connection: SshConnection,
        ssh_server: fake.FakeSshServer,
        tmp_path: Path,
        operation: t.Callable[[SshConnection, Path], t.Any],
    ) -> None:
        ssh_server.default = fake.CUT_AFTER_AUTH

        result = operation(connection, tmp_path)  # must not raise `EOFError`

        assert not result  # `False` or no file

    @pytest.mark.unit_test
    def test_reset_while_running_a_command_is_retried(self, connection: SshConnection) -> None:
        """A reset received once connected (random on localhost, hence simulated here)."""
        reset = ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")

        with mock.patch.object(paramiko.SSHClient, "exec_command", side_effect=reset) as exec_command:
            output, error = connection.execute_command("scontrol show job 905")

        assert output is None
        assert "SSH connection failed" in error
        assert exec_command.call_count == 6  # first attempt + 5 retries


# ---------------------------------------------------------------------------
# Unexpected errors: retried and logged, never silently swallowed
# ---------------------------------------------------------------------------


class TestUnexpectedErrors:
    @pytest.mark.unit_test
    def test_unexpected_error_while_polling_keeps_the_job(self, caplog: pytest.LogCaptureFixture) -> None:
        env = mock.Mock(spec=RemoteEnvironmentWithSlurm)
        env.get_job_state_flags.side_effect = RuntimeError("boom")
        study = StudyDTO(path=JOB_NAME, job_id=905)

        with caplog.at_level(logging.ERROR):
            StateUpdater(env, mock.Mock(spec=DisplayTerminal)).run(study)

        assert not study.with_error
        assert study.job_state == "Pending"
        assert any(r.exc_info and r.exc_info[0] is RuntimeError for r in caplog.records), "error not logged"

    @pytest.mark.unit_test
    def test_abandon_reason_is_logged_and_kept(self, caplog: pytest.LogCaptureFixture) -> None:
        """When a job is abandoned anyway, the exception type must be visible (logs and job state)."""
        state_updater = mock.Mock(spec=StateUpdater)
        state_updater.run.side_effect = EOFError()
        retriever = StudyRetriever(
            state_updater,
            mock.Mock(spec=LogDownloader),
            mock.Mock(spec=FinalZipDownloader),
            mock.Mock(spec=RemoteServerCleaner),
            mock.Mock(spec=FinalZipExtractor),
            mock.Mock(spec=DataReporter),
        )
        study = StudyDTO(path=JOB_NAME, job_id=905)

        with caplog.at_level(logging.ERROR):
            retriever.retrieve(study)

        assert "EOFError" in study.job_state
        assert any(r.exc_info and r.exc_info[0] is EOFError for r in caplog.records), "error not logged"

    @pytest.mark.unit_test
    def test_abandon_reason_names_the_missing_file(self, tmp_path: Path) -> None:
        """Jobs were abandoned in production on `[Errno 2] No such file`: the file was not named."""
        study = _finished_study(tmp_path)
        env = mock.Mock(spec=RemoteEnvironmentWithSlurm)
        env.get_job_state_flags.return_value = (True, True, False)
        env.download_logs.side_effect = FileNotFoundError(errno.ENOENT, "No such file or directory", "/data/LOGS")

        _mocked_retriever(env).retrieve(study)

        assert study.with_error
        assert "FileNotFoundError" in study.job_state
        assert "/data/LOGS" in study.job_state


# ---------------------------------------------------------------------------
# Cause n°2: local disk full while retrieving the results
# ---------------------------------------------------------------------------


def _mocked_display() -> mock.Mock:
    display = mock.Mock(spec=DisplayTerminal)
    display.generate_progress_bar.side_effect = lambda iterable, **_: iterable
    return display


def _finished_study(tmp_path: Path) -> StudyDTO:
    output_dir = tmp_path / "OUTPUT"
    output_dir.mkdir()
    return StudyDTO(
        path=str(tmp_path / JOB_NAME),
        job_id=905,
        started=True,
        finished=True,
        job_log_dir=str(tmp_path / "LOGS"),
        output_dir=str(output_dir),
    )


def _downloaded_zip(study: StudyDTO) -> Path:
    """Result ZIP of a whole study, as downloaded from the cluster."""
    zip_path = Path(study.output_dir) / f"finished_{study.name}_{study.job_id}.zip"
    with zipfile.ZipFile(zip_path, mode="w") as zf:
        zf.writestr(f"{study.name}/input/study.antares", data=b"[antares]\n")
        zf.writestr(f"{study.name}/output/20261117-1600eco/simulation.log", data=b"OK" * 4096)
    study.local_final_zipfile_path = str(zip_path)
    return zip_path


class TestDiskFull:
    @pytest.mark.unit_test
    def test_disk_full_while_downloading_logs_keeps_the_running_job(self, tmp_path: Path) -> None:
        """
        The logs of a running job are downloaded at each cycle. The job itself is fine on the
        cluster: a full disk must neither abandon it nor consume its failure budget.
        """
        study = StudyDTO(path=str(tmp_path / JOB_NAME), job_id=905, job_log_dir=str(tmp_path / "LOGS"))
        env = mock.Mock(spec=RemoteEnvironmentWithSlurm)
        env.get_job_state_flags.return_value = (True, False, False)
        env.download_logs.side_effect = OSError(errno.ENOSPC, "No space left on device")

        _mocked_retriever(env).retrieve(study)

        assert not study.with_error, f"job abandoned: {study.job_state!r}"
        assert study.job_state == "Running"
        assert study.failing_since is None

    @pytest.mark.unit_test
    def test_disk_full_during_download_keeps_the_job(self, tmp_path: Path) -> None:
        study = _finished_study(tmp_path)
        env = mock.Mock(spec=RemoteEnvironmentWithSlurm)
        env.get_job_state_flags.return_value = (True, True, False)
        env.download_logs.return_value = []
        env.download_final_zip.side_effect = OSError(errno.ENOSPC, "No space left on device")
        display = mock.Mock(spec=DisplayTerminal)
        retriever = StudyRetriever(
            StateUpdater(env, display),
            LogDownloader(env, display),
            FinalZipDownloader(env, display),
            RemoteServerCleaner(env, display),
            FinalZipExtractor(display),
            mock.Mock(spec=DataReporter),
        )

        retriever.retrieve(study)

        assert not study.with_error, f"job abandoned: {study.job_state!r}"
        assert not study.done
        assert not study.local_final_zipfile_path  # will be downloaded at the next cycle
        env.clean_remote_server.assert_not_called()  # the remote ZIP must be kept

    @pytest.mark.unit_test
    def test_disk_full_during_extraction_keeps_the_job(self, tmp_path: Path) -> None:
        study = _finished_study(tmp_path)
        zip_path = _downloaded_zip(study)
        disk_full = OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(zipfile.ZipFile, "extract", side_effect=disk_full):
            FinalZipExtractor(_mocked_display()).extract_final_zip(study)

        assert not study.with_error, "job abandoned on a full disk"
        assert not study.final_zip_extracted  # will be extracted at the next cycle
        assert zip_path.exists()

    @pytest.mark.unit_test
    def test_not_enough_space_to_extract_keeps_the_job_and_writes_nothing(self, tmp_path: Path) -> None:
        """Without this check, a retried extraction would fill the disk again at every polling cycle."""
        study = _finished_study(tmp_path)
        _downloaded_zip(study)  # about 8 KiB once extracted
        almost_full = shutil.disk_usage(tmp_path)._replace(free=1024)

        with (
            mock.patch("shutil.disk_usage", return_value=almost_full),
            mock.patch.object(zipfile.ZipFile, "extract") as extract,
        ):
            FinalZipExtractor(_mocked_display()).extract_final_zip(study)

        extract.assert_not_called()
        assert not study.with_error, "job abandoned on a full disk"
        assert not study.final_zip_extracted


# ---------------------------------------------------------------------------
# Guardrail n°1: retrying is bounded in time (no zombie jobs)
# ---------------------------------------------------------------------------

MAX_FAILURE_DURATION = timedelta(hours=24)


def _mocked_retriever(env: mock.Mock, **kwargs: t.Any) -> StudyRetriever:
    display = _mocked_display()
    return StudyRetriever(
        StateUpdater(env, display),
        LogDownloader(env, display),
        FinalZipDownloader(env, display),
        RemoteServerCleaner(env, display),
        FinalZipExtractor(display),
        mock.Mock(spec=DataReporter),
        **kwargs,
    )


def _unreachable_env() -> mock.Mock:
    env = mock.Mock(spec=RemoteEnvironmentWithSlurm)
    env.get_job_state_flags.side_effect = EOFError()
    return env


class TestFailureBudget:
    @pytest.mark.unit_test
    def test_first_failure_is_recorded(self) -> None:
        study = StudyDTO(path=JOB_NAME, job_id=905)
        before = datetime.now()

        _mocked_retriever(_unreachable_env()).retrieve(study)

        assert not study.with_error
        assert study.failing_since is not None
        assert before <= study.failing_since <= datetime.now()

    @pytest.mark.unit_test
    def test_failure_within_the_budget_keeps_the_job(self) -> None:
        failing_since = datetime.now() - MAX_FAILURE_DURATION + timedelta(hours=1)
        study = StudyDTO(path=JOB_NAME, job_id=905, failing_since=failing_since)

        _mocked_retriever(_unreachable_env()).retrieve(study)

        assert not study.with_error
        assert study.failing_since == failing_since  # the start of the failure is kept

    @pytest.mark.unit_test
    def test_failure_beyond_the_budget_fails_the_job(self, caplog: pytest.LogCaptureFixture) -> None:
        study = StudyDTO(
            path=JOB_NAME, job_id=905, failing_since=datetime.now() - MAX_FAILURE_DURATION - timedelta(hours=1)
        )

        with caplog.at_level(logging.ERROR):
            _mocked_retriever(_unreachable_env()).retrieve(study)

        assert study.with_error
        assert study.job_state.startswith("Internal error")
        assert "EOFError" in study.job_state  # the last error is visible to the user
        assert any(r.levelno >= logging.ERROR for r in caplog.records), "abandon not logged"

    @pytest.mark.unit_test
    def test_unreachable_cluster_starts_the_budget(self) -> None:
        """Once correction n°1 is done, a network storm ends with a `GetJobStateError` at each cycle."""
        env = mock.Mock(spec=RemoteEnvironmentWithSlurm)
        env.get_job_state_flags.side_effect = GetJobStateError(905, JOB_NAME, "SSH connection failed")
        study = StudyDTO(path=JOB_NAME, job_id=905)

        _mocked_retriever(env).retrieve(study)

        assert not study.with_error
        assert study.failing_since is not None

    @pytest.mark.unit_test
    @pytest.mark.parametrize(
        "elapsed, abandoned",
        [(timedelta(hours=1), False), (MAX_FAILURE_DURATION + timedelta(hours=1), True)],
    )
    def test_unreachable_cluster_fails_the_job_after_the_budget(self, elapsed: timedelta, abandoned: bool) -> None:
        env = mock.Mock(spec=RemoteEnvironmentWithSlurm)
        env.get_job_state_flags.side_effect = GetJobStateError(905, JOB_NAME, "SSH connection failed")
        study = StudyDTO(path=JOB_NAME, job_id=905, failing_since=datetime.now() - elapsed)

        _mocked_retriever(env).retrieve(study)

        assert study.with_error is abandoned
        assert ("SSH connection failed" in study.job_state) is abandoned

    @pytest.mark.unit_test
    def test_success_resets_the_budget(self) -> None:
        env = mock.Mock(spec=RemoteEnvironmentWithSlurm)
        env.get_job_state_flags.return_value = (False, False, False)
        study = StudyDTO(path=JOB_NAME, job_id=905, failing_since=datetime.now() - timedelta(hours=23))

        _mocked_retriever(env).retrieve(study)

        assert not study.with_error
        assert study.failing_since is None

    @pytest.mark.unit_test
    def test_disk_full_beyond_the_budget_fails_the_job(self, tmp_path: Path) -> None:
        study = _finished_study(tmp_path)
        study.failing_since = datetime.now() - MAX_FAILURE_DURATION - timedelta(hours=1)
        env = mock.Mock(spec=RemoteEnvironmentWithSlurm)
        env.get_job_state_flags.return_value = (True, True, False)
        env.download_logs.return_value = []
        env.download_final_zip.side_effect = OSError(errno.ENOSPC, "No space left on device")

        _mocked_retriever(env).retrieve(study)

        assert study.with_error
        assert "No space left on device" in study.job_state

    @pytest.mark.unit_test
    @pytest.mark.parametrize(
        "elapsed, abandoned",
        [(timedelta(hours=1), False), (MAX_FAILURE_DURATION + timedelta(hours=1), True)],
    )
    def test_results_never_found_fail_the_job_after_the_budget(
        self, tmp_path: Path, elapsed: timedelta, abandoned: bool
    ) -> None:
        """A finished job whose result ZIP never appears is polled forever today (zombie)."""
        study = _finished_study(tmp_path)
        study.failing_since = datetime.now() - elapsed
        env = mock.Mock(spec=RemoteEnvironmentWithSlurm)
        env.get_job_state_flags.return_value = (True, True, False)
        env.download_logs.return_value = []
        env.download_final_zip.return_value = None  # no ZIP on the cluster

        _mocked_retriever(env).retrieve(study)

        assert study.with_error is abandoned
        assert study.done is abandoned

    @pytest.mark.unit_test
    def test_budget_is_configurable(self) -> None:
        study = StudyDTO(path=JOB_NAME, job_id=905, failing_since=datetime.now() - timedelta(hours=2))

        _mocked_retriever(_unreachable_env(), max_failure_duration=timedelta(hours=1)).retrieve(study)

        assert study.with_error

    @pytest.mark.unit_test
    def test_failure_start_survives_a_restart(self, tmp_path: Path) -> None:
        """The start of the failure is saved in the TinyDB workspace, like the other job data."""
        failing_since = datetime(2026, 11, 17, 17, 47, 50)
        repo = DataRepoTinydb(tmp_path / "studies.json", db_primary_key="name")
        repo.save_study(StudyDTO(path=JOB_NAME, job_id=905, failing_since=failing_since))

        reloaded = DataRepoTinydb(tmp_path / "studies.json", db_primary_key="name").get_list_of_studies()

        assert reloaded[0].failing_since == failing_since


# ---------------------------------------------------------------------------
# Guardrail n°2: permanent errors still fail the job
# ---------------------------------------------------------------------------


class TestPermanentErrorsStillFail:
    @pytest.mark.unit_test
    def test_job_failed_on_slurm(self) -> None:
        env = mock.Mock(spec=RemoteEnvironmentWithSlurm)
        env.get_job_state_flags.return_value = (True, True, True)  # FAILED, TIMEOUT, CANCELLED...
        study = StudyDTO(path=JOB_NAME, job_id=905)

        _mocked_retriever(env).retrieve(study)

        assert study.with_error
        assert study.job_state == "Ended with error"

    @pytest.mark.unit_test
    def test_corrupted_result_zip(self, tmp_path: Path) -> None:
        study = _finished_study(tmp_path)
        zip_path = Path(study.output_dir) / f"finished_{study.name}_{study.job_id}.zip"
        zip_path.write_bytes(b"this is not a zip file")
        study.local_final_zipfile_path = str(zip_path)

        FinalZipExtractor(mock.Mock(spec=DisplayTerminal)).extract_final_zip(study)

        assert study.with_error

    @pytest.mark.unit_test
    def test_result_zip_missing_locally(self, tmp_path: Path) -> None:
        study = _finished_study(tmp_path)
        study.local_final_zipfile_path = str(Path(study.output_dir) / "missing.zip")

        FinalZipExtractor(mock.Mock(spec=DisplayTerminal)).extract_final_zip(study)

        assert study.with_error


# ---------------------------------------------------------------------------
# Guardrail n°3: an outage does not open more connections
# ---------------------------------------------------------------------------

#: Connections opened for one job during one polling cycle when every connection is reset
#: (measured before correction): 1 for `echo $HOME` when the connection object is created, then
#: `scontrol` tried 6 times by `_exec_command` (first attempt + 5 retries), for each of the
#: 5 attempts of `_execute_with_retry`. Normal cycle: 2.
MAX_CONNECTIONS_PER_JOB_AND_CYCLE = 1 + 6 * 5


class TestNoExtraLoad:
    @pytest.mark.unit_test
    @pytest.mark.parametrize("scenario", [fake.RST_BEFORE_BANNER, fake.CUT_AFTER_BANNER, fake.CUT_AFTER_AUTH])
    def test_outage_does_not_open_more_connections(
        self,
        retriever: StudyRetriever,
        ssh_server: fake.FakeSshServer,
        pending_job: StudyDTO,
        scenario: str,
    ) -> None:
        ssh_server.default = scenario

        retriever.retrieve(pending_job)

        assert ssh_server.accepted <= MAX_CONNECTIONS_PER_JOB_AND_CYCLE

    @pytest.mark.unit_test
    def test_normal_cycle_is_unchanged(
        self, retriever: StudyRetriever, ssh_server: fake.FakeSshServer, pending_job: StudyDTO
    ) -> None:
        retriever.retrieve(pending_job)

        assert ssh_server.accepted == 2
