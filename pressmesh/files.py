"""以独占文件交换配置、认证请求与投递包。"""

import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from .format import canonical, fail, parse

MAX_FILE = 1024 * 1024


def opened(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    file = os.fdopen(fd, "rb")
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077):
        file.close()
        fail("permissions", "输入须为当前系统账户独占的普通文件")
    return file


def bytes_from(path, limit=MAX_FILE):
    with opened(path) as handle:
        value = handle.read(limit + 1)
    if len(value) > limit:
        fail("file_size", "本机交换文件超出允许大小")
    return value


def load(path):
    return parse(bytes_from(path))


def reserve(path):
    target = Path(path).absolute()
    if target.exists() or target.is_symlink():
        fail("file_exists", "已有相同名称的本机输出")
    return target


def finalise(temporary, target):
    try:
        os.link(temporary, target, follow_symlinks=False)
    except FileExistsError:
        fail("file_exists", "已有同名文件，未覆盖")
    fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save_bytes(path, data):
    target = reserve(path)
    local = None
    try:
        with NamedTemporaryFile(dir=target.parent, prefix=".pressmesh-", delete=False) as staging:
            local = Path(staging.name)
            staging.write(data)
            staging.flush()
            os.fsync(staging.fileno())
        finalise(local, target)
    finally:
        if local is not None:
            local.unlink(missing_ok=True)
    return target


def save(path, value):
    return save_bytes(path, canonical(value) + b"\n")
