"""多语种简报的语种代码与分站备选策略。

原文语种固定为 ``zh``：现有 ``stories``/``revisions`` 事实修订就是原文事实线，
不另建译稿行。其余语种一律在 ``translations`` 中绑定某次已批准的事实版本。
"""

import re

from .format import fail

SOURCE_LANG = "zh"
MAX_ALT_LANGS = 8

# 2 至 8 位小写字母，可选 ``-`` 加 2 至 8 位字母数字地区段（如 zh-cn、pt-br）。
LANG_RE = re.compile(r"[a-z]{2,8}(?:-[a-z0-9]{2,8})?\Z", re.ASCII)

LANGUAGE_LABELS = {
    "zh": "原文",
    "en": "英语",
    "fr": "法语",
    "ja": "日语",
    "es": "西班牙语",
    "de": "德语",
    "ru": "俄语",
    "ar": "阿拉伯语",
    "pt": "葡萄牙语",
    "ko": "韩语",
    "it": "意大利语",
    "hi": "印地语",
}


def language(value, title="语种"):
    if not isinstance(value, str) or LANG_RE.fullmatch(value) is None:
        fail("language", title + "须为 2 至 8 位小写语种代码")
    return value


def language_list(value, title="备选语种"):
    if not isinstance(value, list) or not 0 <= len(value) <= MAX_ALT_LANGS:
        fail("languages", title + "须为至多 %d 个语种代码的列表" % MAX_ALT_LANGS)
    result = [language(item, title) for item in value]
    if len(set(result)) != len(result):
        fail("languages", title + "不得重复")
    return result


def label(code):
    return LANGUAGE_LABELS.get(code, code)
