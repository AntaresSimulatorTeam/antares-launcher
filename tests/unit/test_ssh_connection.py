import pytest

import errno
import io
import logging
import shutil
import time

from pathlib import Path, PurePosixPath
from typing import List
from unittest.mock import ANY, Mock, call, patch

import paramiko

from paramiko.sftp_attr import SFTPAttributes

from antareslauncher.remote_environnement.ssh_connection import (
    ConnectionFailedException,
    DownloadMonitor,
    SshConnection,
)

LOGGER = DownloadMonitor.__module__


@pytest.mark.unit_test
class TestDownloadMinotor:
    def test_download_monitor__null_size(self, caplog):
        monitor = DownloadMonitor(0)
        with caplog.at_level(level=logging.INFO, logger=LOGGER):
            monitor(0, 0)
        assert not caplog.text

    def test_download_monitor__nominal(self, caplog):
        """Simulate the downloading of two files"""
        sizes = 1000, 1256  # two different sizes
        total_size = sum(sizes)
        monitor = DownloadMonitor(total_size, msg="Downloading 'foo'")
        with caplog.at_level(level=logging.INFO, logger=LOGGER):
            for size in sizes:
                monitor.accumulate()
                for transferred in range(250, size + 1, 250):
                    monitor(transferred, 0)
                    time.sleep(0.01)
        assert caplog.messages == [
            "Downloading 'foo'    ETA: 0s [11%]",
            "Downloading 'foo'    ETA: 0s [22%]",
            "Downloading 'foo'    ETA: 0s [33%]",
            "Downloading 'foo'    ETA: 0s [44%]",
            "Downloading 'foo'    ETA: 0s [55%]",
            "Downloading 'foo'    ETA: 0s [66%]",
            "Downloading 'foo'    ETA: 0s [78%]",
            "Downloading 'foo'    ETA: 0s [89%]",
            "Downloading 'foo'    ETA: 0s [100%]",
        ]


@pytest.mark.unit_test
class TestSshConnection:
    @pytest.fixture(name="ssh_mock")
    def fixture_ssh_mock(self):
        """Mocked SSH Client"""
        ssh_mock = Mock(spec=paramiko.SSHClient)
        ssh_mock.connect.return_value = Mock()
        # result for `SshConnection.initialize_home_dir`
        ssh_mock.exec_command.return_value = (
            io.BytesIO(b""),
            io.BytesIO(b"/home/user"),
            io.BytesIO(b""),
        )
        return ssh_mock

    @pytest.fixture(name="remote_attrs")
    def fixture_remote_attrs(self, tmp_path) -> List[SFTPAttributes]:
        # Yes I know, this is a little stupid to create temporary files,
        # but it's an efficient way to get the file stats...
        remote_files = [
            ("foo.txt", 1024 * 2),
            ("bar.zip", 1024 * 50),
            ("foobar.log", 1024 * 5),
        ]
        remote_attrs = []
        for filename, size in remote_files:
            remote_path = tmp_path.joinpath(filename)
            remote_path.write_bytes(b"a" * size)
            remote_attrs.append(SFTPAttributes.from_stat(remote_path.stat(), filename))
        return remote_attrs

    def test_download_files(self, remote_attrs, ssh_mock, caplog):
        sftp = Mock(spec=paramiko.sftp_client.SFTPClient)
        sftp.listdir_attr.return_value = remote_attrs
        ssh_mock.open_sftp.return_value = sftp

        with patch("paramiko.SSHClient", return_value=ssh_mock):
            config = {
                "hostname": "slurm-server",
                "username": "john.doe",
                "password": "s3cr3T",
            }
            connection = SshConnection(config)
            src_dir = PurePosixPath("/workspace")
            dst_dir = Path("/path/to/study")
            with caplog.at_level(level=logging.ERROR, logger=LOGGER):
                actual = connection.download_files(src_dir, dst_dir, "*.txt", "*.zip")

        # ensure that no error is reported
        assert not caplog.text, caplog.text
        assert actual == [
            Path("/path/to/study/foo.txt"),
            Path("/path/to/study/bar.zip"),
        ]
        assert sftp.get.mock_calls == [
            # We use str(Path("...")) because Path could be a WindowsPath which use "/" instead of "\"
            call("/workspace/foo.txt", str(Path("/path/to/study/foo.txt")), ANY),
            call("/workspace/bar.zip", str(Path("/path/to/study/bar.zip")), ANY),
        ]
        assert sftp.remove.mock_calls == [
            call("/workspace/foo.txt"),
            call("/workspace/bar.zip"),
        ]

    @pytest.mark.parametrize(
        "exception",
        [
            TimeoutError("an error occurs"),
            paramiko.SSHException("an error occurs"),
            ConnectionFailedException("hostname", 21, "an error occurs"),
        ],
    )
    def test_download_files__timeout(self, remote_attrs, ssh_mock, exception, caplog):
        sftp = Mock(spec=paramiko.sftp_client.SFTPClient)
        sftp.listdir_attr.return_value = remote_attrs
        sftp.get.side_effect = exception
        ssh_mock.open_sftp.return_value = sftp

        with patch("paramiko.SSHClient", return_value=ssh_mock):
            config = {
                "hostname": "slurm-server",
                "username": "john.doe",
                "password": "s3cr3T",
            }
            connection = SshConnection(config)
            src_dir = PurePosixPath("/workspace")
            dst_dir = Path("/path/to/study")
            with caplog.at_level(level=logging.ERROR, logger=LOGGER):
                actual = connection.download_files(src_dir, dst_dir, "*.txt", "*.zip")

        # ensure that no error is reported
        assert "an error occurs" in caplog.text, caplog.text
        assert not actual
        assert sftp.get.mock_calls == [
            # We use str(Path("...")) because Path could be a WindowsPath which use "/" instead of "\"
            call("/workspace/foo.txt", str(Path("/path/to/study/foo.txt")), ANY),
        ]
        assert sftp.remove.mock_calls == []

    def test_download_files__not_enough_space(self, remote_attrs, ssh_mock, tmp_path):
        """
        Disk almost full: nothing is downloaded and the remote files are kept.
        Otherwise, a retried download would transfer gigabytes at every polling cycle to fail again.
        """
        sftp = Mock(spec=paramiko.sftp_client.SFTPClient)
        sftp.listdir_attr.return_value = remote_attrs
        ssh_mock.open_sftp.return_value = sftp
        dst_dir = tmp_path / "output"
        dst_dir.mkdir()
        # "foo.txt" (2 KiB) + "bar.zip" (50 KiB) are requested
        almost_full = shutil.disk_usage(dst_dir)._replace(free=1024 * 51)

        with patch("paramiko.SSHClient", return_value=ssh_mock), patch("shutil.disk_usage", return_value=almost_full):
            config = {
                "hostname": "slurm-server",
                "username": "john.doe",
                "password": "s3cr3T",
            }
            connection = SshConnection(config)
            with pytest.raises(OSError) as ctx:
                connection.download_files(PurePosixPath("/workspace"), dst_dir, "*.txt", "*.zip")

        assert ctx.value.errno == errno.ENOSPC
        assert sftp.get.mock_calls == []
        assert sftp.remove.mock_calls == []

    def test_download_files__space_of_a_previous_attempt_is_reused(self, remote_attrs, ssh_mock, tmp_path):
        """A partial file left by a failed download is overwritten: its size counts as available."""
        sftp = Mock(spec=paramiko.sftp_client.SFTPClient)
        sftp.listdir_attr.return_value = remote_attrs
        ssh_mock.open_sftp.return_value = sftp
        dst_dir = tmp_path / "output"
        dst_dir.mkdir()
        dst_dir.joinpath("bar.zip").write_bytes(b"a" * 1024 * 40)
        # 52 KiB are requested: 20 KiB are free, and 40 KiB are freed by overwriting the partial file
        almost_full = shutil.disk_usage(dst_dir)._replace(free=1024 * 20)

        with patch("paramiko.SSHClient", return_value=ssh_mock), patch("shutil.disk_usage", return_value=almost_full):
            config = {
                "hostname": "slurm-server",
                "username": "john.doe",
                "password": "s3cr3T",
            }
            connection = SshConnection(config)
            actual = connection.download_files(PurePosixPath("/workspace"), dst_dir, "*.txt", "*.zip")

        assert actual == [dst_dir / "foo.txt", dst_dir / "bar.zip"]

    def test_download_files__unknown_disk_size(self, remote_attrs, ssh_mock, tmp_path):
        """Some filesystems do not report their size: the files must be downloaded anyway."""
        sftp = Mock(spec=paramiko.sftp_client.SFTPClient)
        sftp.listdir_attr.return_value = remote_attrs
        ssh_mock.open_sftp.return_value = sftp
        dst_dir = tmp_path / "output"
        dst_dir.mkdir()
        unknown = shutil.disk_usage(dst_dir)._replace(total=0, used=0, free=0)

        with patch("paramiko.SSHClient", return_value=ssh_mock), patch("shutil.disk_usage", return_value=unknown):
            config = {
                "hostname": "slurm-server",
                "username": "john.doe",
                "password": "s3cr3T",
            }
            connection = SshConnection(config)
            actual = connection.download_files(PurePosixPath("/workspace"), dst_dir, "*.txt", "*.zip")

        assert actual == [dst_dir / "foo.txt", dst_dir / "bar.zip"]
