"""私有中继文件的值、签章及严格输入边界。"""

import base64
import binascii
import hashlib
import hmac
import json
import re

NAME = re.compile(r"[a-z][a-z0-9_-]{2,55}\Z", re.ASCII)
HEX = re.compile(r"[a-f0-9]{64}\Z", re.ASCII)
ZERO = "0" * 64
MAX_TIME = 4_102_444_800
MAX_SEQ = 2**63 - 1
AUDIENCES = frozenset({"press", "guests", "desk"})


class Problem(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def fail(code, message):
    raise Problem(code, message)


def hidden():
    fail("not_visible", "没有可访问的业务记录")


def fields(value, required=(), optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() or not value.keys() <= set(required) | set(optional):
        fail("fields", "业务字段与协议不符")
    return value


def ident(value, title="编号"):
    if not isinstance(value, str) or NAME.fullmatch(value) is None:
        fail("identifier", title + "须为 3 至 56 位小写标识")
    return value


def digest(value):
    if not isinstance(value, str) or HEX.fullmatch(value) is None:
        fail("digest", "摘要须为小写 SHA-256")
    return value


def number(value, title="数值", minimum=0, maximum=MAX_TIME):
    if type(value) is not int or not minimum <= value <= maximum:
        fail("number", title + "超出允许范围")
    return value


def choose(value, allowed, title="选项"):
    if not isinstance(value, str) or value not in allowed:
        fail("choice", title + "无效")
    return value


def text(value, title="内容", maximum=240):
    if not isinstance(value, str):
        fail("text", title + "须为文本")
    value = value.strip()
    if not 1 <= len(value) <= maximum or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        fail("text", title + "为空、过长或包含控制字符")
    try:
        value.encode("utf-8")
    except UnicodeError:
        fail("text", title + "须为 UTF-8")
    return value


def audience_list(value, label="接收组"):
    if not isinstance(value, list) or not 1 <= len(value) <= len(AUDIENCES):
        fail("audiences", label + "必须包含有效受众")
    result = sorted(choose(item, AUDIENCES, label) for item in value)
    if len(set(result)) != len(result):
        fail("audiences", label + "不得重复")
    return result


def boolean(value):
    if type(value) is not bool:
        fail("boolean", "需要布尔值")
    return value


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def parse(raw):
    def pairs(items):
        result = {}
        for key, val in items:
            if key in result:
                fail("json", "重复字段")
            result[key] = val
        return result

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs)
        canonical(value)
        return value
    except (UnicodeError, ValueError, RecursionError):
        fail("json", "交换文件须为严格的 UTF-8 JSON")


def hash_of(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def sign(key, purpose, body):
    prefix = b"pressmesh/" + purpose.encode("ascii") + b"/v1\0"
    return hmac.digest(key, prefix + canonical(body), "sha256").hex()


def match(expected, supplied):
    return hmac.compare_digest(expected, digest(supplied))


def encode_key(key):
    return base64.b64encode(key).decode("ascii")


def decode_key(value):
    if not isinstance(value, str) or len(value) != 44:
        fail("key", "认证材料须为 32 字节的 Base64")
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        fail("key", "认证材料编码无效")
    if len(data) != 32 or encode_key(data) != value:
        fail("key", "认证材料不符合约定")
    return data


def page(raw, default=25, cap=65):
    return ident(raw["after"]) if "after" in raw else "", number(raw.get("limit", default), "页长", 1, cap)
