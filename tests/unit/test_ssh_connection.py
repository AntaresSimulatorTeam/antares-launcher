import pytest

import io
import logging
import socket
import time

from pathlib import Path, PurePosixPath
from typing import List
from unittest.mock import ANY, Mock, call, patch

import paramiko

from paramiko.sftp_attr import SFTPAttributes

from antareslauncher.remote_environnement.ssh_connection import (
    ConnectionFailedException,
    DownloadMonitor,
    InvalidConfigError,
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


@pytest.mark.unit_test
class TestConnectionRetry:
    CONFIG = {"hostname": "h", "username": "u", "password": "p", "connection_attempts": 3}

    def _conn(self, side_effect):
        client = Mock(spec=paramiko.SSHClient)
        client.exec_command.return_value = (io.BytesIO(b""), io.BytesIO(b"/home/u"), io.BytesIO(b""))
        with patch("paramiko.SSHClient", return_value=client):
            conn = SshConnection(self.CONFIG)
        client.connect.side_effect = side_effect
        return conn, client

    def test_retry_then_success(self):
        conn, client = self._conn([socket.timeout("t"), None])
        with patch("paramiko.SSHClient", return_value=client), patch("time.sleep") as sleep:
            assert conn.test_connection()
        assert conn.attempts_made == 2
        assert sleep.call_count == 1

    def test_gives_up_with_cause(self):
        conn, client = self._conn(socket.timeout("boom"))
        with patch("paramiko.SSHClient", return_value=client), patch("time.sleep"):
            assert not conn.test_connection()
        assert conn.attempts_made == 3
        assert "boom" in repr(conn.last_error)

    def test_auth_failure_not_retried(self):
        conn, client = self._conn(paramiko.AuthenticationException("no"))
        with patch("paramiko.SSHClient", return_value=client), patch("time.sleep") as sleep:
            assert not conn.test_connection()
        assert conn.attempts_made == 1
        sleep.assert_not_called()

    def test_unloadable_key(self, tmp_path):
        key = tmp_path / "notakey"
        key.write_text("nope")
        with pytest.raises(InvalidConfigError, match="notakey"):
            SshConnection({**self.CONFIG, "private_key_file": str(key)})

    @pytest.mark.parametrize("kind", ["ed25519", "rsa", "ecdsa"])
    def test_load_encrypted_key(self, kind, tmp_path):
        from cryptography.hazmat.primitives import serialization as ser
        from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

        priv = {
            "ed25519": ed25519.Ed25519PrivateKey.generate,
            "rsa": lambda: rsa.generate_private_key(65537, 2048),
            "ecdsa": lambda: ec.generate_private_key(ec.SECP256R1()),
        }[kind]()
        key = tmp_path / "k"
        key.write_bytes(
            priv.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.OpenSSH, ser.BestAvailableEncryption(b"pw"))
        )
        cls = {"ed25519": paramiko.Ed25519Key, "rsa": paramiko.RSAKey, "ecdsa": paramiko.ECDSAKey}[kind]
        client = Mock(spec=paramiko.SSHClient)
        client.exec_command.return_value = (io.BytesIO(b""), io.BytesIO(b"/home/u"), io.BytesIO(b""))
        with patch("paramiko.SSHClient", return_value=client):
            conn = SshConnection({**self.CONFIG, "private_key_file": str(key), "key_password": "pw"})
        assert isinstance(conn.private_key, cls)
