"""
Fake SLURM login node: a local SSH server (paramiko) able to inject network failures.

It reproduces the failures observed in production between Antares Web and a SLURM cluster.
Only deterministic scenarios are used:
a RST sent *immediately* after `accept()` gives a random exception on localhost (timing race),
so the RST scenario waits for the client banner first, as it happens over a WAN link.
"""

import collections
import socket
import struct
import threading
import time
import typing as t

import paramiko

SERVER_BANNER = b"SSH-2.0-OpenSSH_9.6\r\n"
HOME_DIR = "/home/john.doe"

#: Scenarios, applied per incoming TCP connection.
OK = "ok"
#: Reset before the server banner: production signature
#: `Error reading SSH protocol banner[Errno 104] Connection reset by peer`.
RST_BEFORE_BANNER = "rst_before_banner"
#: Connection closed (FIN) right after the server banner, during key exchange.
CUT_AFTER_BANNER = "cut_after_banner"
#: Connection closed right after a successful authentication, when opening the channel.
CUT_AFTER_AUTH = "cut_after_auth"

_HOST_KEY = paramiko.RSAKey.generate(2048)
_real_sleep = time.sleep


class _FakeSlurmNode(paramiko.ServerInterface):
    def __init__(self, conn: socket.socket, scenario: str, replies: t.Mapping[str, str]) -> None:
        self.conn = conn
        self.scenario = scenario
        self.replies = replies

    def get_allowed_auths(self, username: str) -> str:
        return "password"

    def check_auth_password(self, username: str, password: str) -> int:
        return paramiko.AUTH_SUCCESSFUL

    def check_channel_request(self, kind: str, chanid: int) -> int:
        if self.scenario == CUT_AFTER_AUTH:
            self.conn.shutdown(socket.SHUT_RDWR)
        return paramiko.OPEN_SUCCEEDED

    def check_channel_exec_request(self, channel: paramiko.Channel, command: bytes) -> bool:
        cmd = command.decode()
        output = next((out for prefix, out in self.replies.items() if cmd.startswith(prefix)), "")

        def reply() -> None:
            _real_sleep(0.01)
            channel.sendall(output.encode())
            channel.send_exit_status(0)
            channel.close()

        threading.Thread(target=reply, daemon=True).start()
        return True


class FakeSshServer:
    """
    Local SSH server answering a few SLURM commands.

    Attributes:
        default: scenario applied when the queue is empty.
        queue: scenarios applied to the next connections, in order.
        accepted: number of TCP connections received.
    """

    def __init__(self, replies: t.Mapping[str, str]) -> None:
        self.replies = {"echo $HOME": HOME_DIR, **replies}
        self.default = OK
        self.queue: t.Deque[str] = collections.deque()
        self.accepted = 0
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(64)
        self.port: int = self._sock.getsockname()[1]
        self._closed = False
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def close(self) -> None:
        self._closed = True
        self._sock.close()

    def _accept_loop(self) -> None:
        while not self._closed:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            self.accepted += 1
            scenario = self.queue.popleft() if self.queue else self.default
            threading.Thread(target=self._handle, args=(conn, scenario), daemon=True).start()

    def _handle(self, conn: socket.socket, scenario: str) -> None:
        try:
            if scenario == RST_BEFORE_BANNER:
                conn.recv(256)  # client banner
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                conn.close()
                return
            if scenario == CUT_AFTER_BANNER:
                conn.sendall(SERVER_BANNER)
                conn.recv(256)  # client banner
                conn.close()
                return
            transport = paramiko.Transport(conn)
            transport.add_server_key(_HOST_KEY)
            transport.start_server(server=_FakeSlurmNode(conn, scenario, self.replies))
            while transport.is_active():
                _real_sleep(0.02)
        except Exception:
            pass  # server-side errors are irrelevant for the tests
