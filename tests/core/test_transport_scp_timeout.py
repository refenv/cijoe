"""
cijoe.put() and cijoe.get() with a target whose scp answers late or stalls,
against an SSH server in this process that runs no shell and plays the other
end of 'scp -t' and 'scp -f'
"""

import socket
import threading
import time

import paramiko
from paramiko.common import AUTH_SUCCESSFUL, OPEN_SUCCEEDED

from cijoe.core.command import Cijoe
from cijoe.core.resources import Config

HOST_KEY = paramiko.RSAKey.generate(1024)

# How long a stalled server waits before it closes the connection; a get() or
# put() that is still running by then has not bounded the stall
STALL = 30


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


def serve(listener, play, done):
    """Accept one connection, and run 'play' with the channel of its scp"""

    conn, _ = listener.accept()
    transport = paramiko.Transport(conn)
    transport.add_server_key(HOST_KEY)
    server = Server()
    transport.start_server(server=server)
    try:
        channel = transport.accept(10)
        assert channel is not None
        server.exec.wait(10)
        play(channel, done)
    except (EOFError, OSError, paramiko.SSHException):
        pass
    finally:
        done.wait(STALL)
        transport.close()


def sink(delay, received):
    """The receiving end of 'scp -t', which answers the request 'delay' seconds
    late and then receives one file"""

    def play(channel, done):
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

    return play


def source(between):
    """The sending end of 'scp -f' of a directory, which stalls inside its
    second file, or, with 'between', after its first file"""

    def play(channel, done):
        channel.recv(1)
        channel.sendall(b"D0755 0 payload\n")
        channel.recv(1)
        channel.sendall(b"C0644 1000 a\n")
        channel.recv(1)
        channel.sendall(b"a" * 1000 + b"\x00")
        channel.recv(1)
        if not between:
            channel.sendall(b"C0644 1000 b\n")
            channel.recv(1)
            channel.sendall(b"b" * 500)
        done.wait(STALL)

    return play


def copy(tmp_path, play, scp_table, get=False):
    """What cijoe.put() of a file, or with 'get' cijoe.get() of a directory,
    returns with a target that 'play' plays, and the seconds it took"""

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    done = threading.Event()
    server = threading.Thread(target=serve, args=(listener, play, done), daemon=True)
    server.start()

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
    assert config.load() == []
    cijoe = Cijoe(config, tmp_path / "output", monitor=False)

    begin = time.time()
    if get:
        ok = cijoe.get("payload", str(tmp_path / "received"))
    else:
        src = tmp_path / "payload"
        src.write_bytes(b"cijoe")
        ok = cijoe.put(str(src), "payload")
    elapsed = time.time() - begin

    done.set()
    server.join(STALL)
    listener.close()
    return ok, elapsed


SCP_1_S = "[cijoe.targets.slow.scp]\nsocket_timeout = 1\n"


def test_the_default_waits_for_an_scp_answer_after_10_s(tmp_path):
    received: list = []
    ok, _ = copy(tmp_path, sink(11, received), "")
    assert ok
    assert received == [b"cijoe"]


def test_the_scp_table_sets_the_wait(tmp_path, caplog):
    received: list = []
    ok, _ = copy(tmp_path, sink(2, received), SCP_1_S)
    assert not ok
    assert received == []
    assert "Timeout waiting for scp response" in caplog.text


def test_a_get_that_stalls_inside_a_file_fails(tmp_path, caplog):
    ok, elapsed = copy(tmp_path, source(between=False), SCP_1_S, get=True)
    assert not ok
    assert elapsed < 10
    assert "socket.timeout" in caplog.text


def test_a_get_that_stalls_between_files_fails(tmp_path, caplog):
    ok, elapsed = copy(tmp_path, source(between=True), SCP_1_S, get=True)
    assert not ok
    assert elapsed < 10
    assert "Timeout waiting for scp response" in caplog.text


def test_the_scp_key_is_a_table(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        '[cijoe.targets.slow]\nscp = 1\n[cijoe.targets.slow.ssh]\nhostname = "a"\n'
    )
    assert Config(path).load() == ["The key cijoe.targets.slow.scp must be a table."]
