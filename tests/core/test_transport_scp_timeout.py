"""
cijoe.put() to a target whose scp answers late, against an SSH server in this
process that runs no shell and plays the receiving end of 'scp -t'
"""

import socket
import threading
import time

import paramiko
from paramiko.common import AUTH_SUCCESSFUL, OPEN_SUCCEEDED

from cijoe.core.command import Cijoe
from cijoe.core.resources import Config

HOST_KEY = paramiko.RSAKey.generate(1024)


class Server(paramiko.ServerInterface):
    def __init__(self):
        self.exec = threading.Event()

    def check_channel_request(self, kind, chanid):
        return OPEN_SUCCEEDED

    def get_allowed_auths(self, username):
        return "password"

    def check_auth_password(self, username, password):
        return AUTH_SUCCESSFUL

    def check_channel_exec_request(self, channel, command):
        self.exec.set()
        return True


def scp_sink(listener, delay, received):
    """Accept one connection, and receive one file over 'scp -t', answering
    the request 'delay' seconds late"""

    conn, _ = listener.accept()
    transport = paramiko.Transport(conn)
    transport.add_server_key(HOST_KEY)
    server = Server()
    transport.start_server(server=server)
    try:
        channel = transport.accept(10)
        assert channel is not None
        server.exec.wait(10)
        time.sleep(delay)
        channel.sendall(b"\x00")
        header = channel.recv(512)
        if not header:
            return
        size = int(header.split()[1])
        channel.sendall(b"\x00")
        data = b""
        while len(data) < size + 1:
            data += channel.recv(size + 1 - len(data))
        received.append(data[:size])
        channel.sendall(b"\x00")
        channel.send_exit_status(0)
        channel.close()
    except (EOFError, OSError, paramiko.SSHException):
        pass
    finally:
        time.sleep(0.2)
        transport.close()


def put(tmp_path, delay, scp_table=""):
    """Whether cijoe.put() of a file succeeds to a target whose scp answers
    'delay' seconds late, and what the target received"""

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    received: list = []
    sink = threading.Thread(
        target=scp_sink, args=(listener, delay, received), daemon=True
    )
    sink.start()

    path = tmp_path / "config.toml"
    path.write_text(
        "[cijoe.targets.slow.ssh]\n"
        'hostname = "127.0.0.1"\n'
        f"port = {port}\n"
        'username = "cijoe"\n'
        'password = "cijoe"\n'
        "look_for_keys = false\n"
        "allow_agent = false\n" + scp_table
    )
    config = Config(path)
    errors = config.load()
    assert errors == []
    cijoe = Cijoe(config, tmp_path / "output", monitor=False)

    src = tmp_path / "payload"
    src.write_bytes(b"cijoe")
    ok = cijoe.put(str(src), "payload")
    sink.join(30)
    listener.close()
    return ok, received


def test_the_default_waits_for_an_scp_answer_after_10_s(tmp_path):
    ok, received = put(tmp_path, delay=11)
    assert ok
    assert received == [b"cijoe"]


def test_the_scp_table_sets_the_wait(tmp_path, caplog):
    scp = "[cijoe.targets.slow.scp]\nsocket_timeout = 1\n"
    ok, received = put(tmp_path, delay=2, scp_table=scp)
    assert not ok
    assert received == []
    assert "Timeout waiting for scp response" in caplog.text


def test_the_scp_key_is_a_table(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        '[cijoe.targets.slow]\nscp = 1\n[cijoe.targets.slow.ssh]\nhostname = "a"\n'
    )
    assert Config(path).load() == ["The key cijoe.targets.slow.scp must be a table."]
