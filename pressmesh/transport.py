"""公开最小化的本机中继面，只有已签领取和持久确认操作。"""

import logging
import os
from pathlib import Path
import socket
from socketserver import BaseRequestHandler, ThreadingMixIn, UnixStreamServer
import stat
import struct
from threading import BoundedSemaphore
import time

from .format import Problem, canonical, fail, fields, hash_of, parse

MAX_REQUEST = 8192
MAX_REPLY = 384 * 1024
TIMEOUT = 6
LOGGER = logging.getLogger(__name__)


def path_ready(path):
    location = Path(path).absolute()
    container = location.parent
    if container.is_symlink() or container.resolve() != container:
        fail("socket_directory", "中继目录不能经过符号链接")
    descriptor = container.stat()
    if not stat.S_ISDIR(descriptor.st_mode) or descriptor.st_uid != os.getuid() or descriptor.st_mode & 0o077:
        fail("socket_directory", "本机中继须位于当前系统账户的私有目录内")
    return location


def read_exact(connection, count, deadline):
    data = bytearray()
    while len(data) != count:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            fail("frame_timeout", "超过本机帧等待时间")
        connection.settimeout(remaining)
        part = connection.recv(count - len(data))
        if not part:
            fail("frame_incomplete", "本机中继未收到完整的帧")
        data.extend(part)
    return data


def receive(connection, maximum):
    deadline = time.monotonic() + TIMEOUT
    length = struct.unpack("!I", read_exact(connection, 4, deadline))[0]
    if not 1 <= length <= maximum:
        fail("frame_size", "消息超过本机协议的长度限制")
    return parse(read_exact(connection, length, deadline))


def send(connection, message, maximum):
    payload = canonical(message)
    if not 1 <= len(payload) <= maximum:
        fail("frame_size", "消息超过本机协议的长度限制")
    connection.settimeout(TIMEOUT)
    connection.sendall(struct.pack("!I", len(payload)) + payload)


class Handler(BaseRequestHandler):
    def handle(self):
        reference = None
        try:
            raw = fields(receive(self.request, MAX_REQUEST), ("action", "envelope"))
            reference = hash_of(raw["envelope"])
            operations = {"dispatch": self.server.hub.send, "confirm": self.server.hub.confirm}
            name = raw["action"]
            if not isinstance(name, str) or name not in operations:
                fail("action", "本机中继只接受领取和确认")
            response = {"result": operations[name](raw["envelope"])}
        except Problem as error:
            response = {"failure": {"code": error.code, "message": str(error)}}
        except OSError:
            return
        except Exception as error:
            LOGGER.error("中继内部执行异常：%s", type(error).__name__)
            response = {"failure": {"code": "internal", "message": "中继暂时不可用"}}
        try:
            send(self.request, response | {"reference": reference}, MAX_REPLY)
        except (OSError, Problem):
            return


class Relay(ThreadingMixIn, UnixStreamServer):
    daemon_threads = True
    request_queue_size = 10

    def __init__(self, path, hub):
        self.path = path_ready(path)
        if self.path.exists() or self.path.is_symlink():
            fail("socket_exists", "本机中继位置已占用")
        self.hub = hub
        self.capacity = BoundedSemaphore(8)
        self.identity = None
        super().__init__(str(self.path), Handler, bind_and_activate=False)
        try:
            self.server_bind()
            info = self.path.stat(follow_symlinks=False)
            self.identity = (info.st_dev, info.st_ino)
            os.chmod(self.path, 0o600)
            self.server_activate()
        except BaseException:
            self.server_close()
            raise

    def server_close(self):
        super().server_close()
        if self.identity is not None:
            try:
                info = self.path.stat(follow_symlinks=False)
            except FileNotFoundError:
                return
            if (info.st_dev, info.st_ino) == self.identity:
                self.path.unlink()

    def process_request(self, request, address):
        if not self.capacity.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.capacity.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.capacity.release()


class Client:
    def __init__(self, path):
        self.path = path_ready(path)

    def wire(self, action, envelope):
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            fail("transport", "本机中继尚未开放，可保留已保存的确认")
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            fail("socket_identity", "本机中继端点没有可信的系统账户约束")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connector:
                connector.settimeout(TIMEOUT)
                connector.connect(str(self.path))
                send(connector, {"action": action, "envelope": envelope}, MAX_REQUEST)
                response = receive(connector, MAX_REPLY)
        except OSError:
            fail("transport", "中继连接中断，可保留本机回执后重试")
        fields(response, ("reference",), ("result", "failure"))
        if response["reference"] != hash_of(envelope) or len(response) != 2:
            fail("response", "中继响应不属于当前消息")
        if "failure" in response:
            problem = fields(response["failure"], ("code", "message"))
            fail(problem["code"], problem["message"])
        return response["result"]
