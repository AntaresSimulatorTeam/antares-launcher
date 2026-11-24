import pytest

import argparse

from datetime import timedelta
from pathlib import Path
from unittest import mock

from antareslauncher.main import MainParameters, run_with


@pytest.mark.unit_test
def test_run_with_gives_the_max_failure_duration_to_the_retrieve_controller(tmp_path: Path) -> None:
    """Antares Web calls `run_with` at each polling cycle: this is where the duration is configured."""
    arguments = argparse.Namespace(
        version=False,
        studies_in=str(tmp_path / "STUDIES_IN"),
        log_dir=str(tmp_path / "LOGS"),
        output_dir=str(tmp_path / "OUTPUT"),
        json_ssh_config=None,
        time_limit=3600,
        n_cpu=2,
        xpansion_mode=None,
        post_processing=False,
        other_options=None,
        antares_version="8.8",
        oversubscribe=False,
        run_at=None,
        wait_mode=False,
        wait_time=0,
        job_id_to_kill=None,
        check_queue=False,
    )
    parameters = MainParameters(
        json_dir=tmp_path,
        default_json_db_name="launcher_db.json",
        slurm_script_path="/applis/antares/launchAntares.sh",
        antares_versions_on_remote_server=[],
        default_ssh_dict={"hostname": "slurm-server", "username": "john.doe", "password": "s3cr3T"},
        db_primary_key="name",
        max_failure_duration=timedelta(hours=48),
    )

    with (
        mock.patch("antareslauncher.main.ssh_connection.SshConnection"),
        mock.patch("antareslauncher.main.RemoteEnvironmentWithSlurm"),
        mock.patch("antareslauncher.main.LoggerInitializer"),
        mock.patch("antareslauncher.main.AntaresLauncher"),
        mock.patch("antareslauncher.main.RetrieveController") as retrieve_controller,
    ):
        run_with(arguments, parameters)

    assert retrieve_controller.call_args.kwargs["max_failure_duration"] == timedelta(hours=48)
