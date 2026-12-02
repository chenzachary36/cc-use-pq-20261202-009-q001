"""核对记者站本机已落盘位置、可读租期和多语种架面。

架面以 ``(简报, 语种)`` 为键：正文行保存标题与正文，提示行（notice）只保存
失效/待译状态，不含受限稿件的标题或详情。投影折算带事实单调守卫——
迟到的低事实版本正文不能覆盖已经同步到的更高事实状态。
"""

from .. import packet
from ..format import ZERO, canonical, fail, fields, hash_of, hidden, ident, number, page, parse
from ..languages import SOURCE_LANG, language


def endpoint(db):
    return db.execute("SELECT * FROM endpoint").fetchone()


def apply(db, at, config, raw):
    code, epoch, key = packet.credential(config)
    value = packet.batch(key, raw, at)
    if value["desk"] != code or value["epoch"] != epoch:
        fail("destination", "投递件与本机登记不相符")
    state = endpoint(db)
    checksum = hash_of(raw)
    if state and (state["code"] != code or epoch < state["epoch"]):
        fail("destination", "不能用其他记者站或较旧代次接管本机")
    if not state or state["epoch"] < epoch:
        if value["from_seq"] != 0:
            fail("bootstrap", "新代次须从完整的起点开始接收")
        db.execute("DELETE FROM endpoint")
        db.execute("DELETE FROM seen")
        db.execute("DELETE FROM shelf")
        db.execute("DELETE FROM packet_receipts")
        db.execute("INSERT INTO endpoint VALUES(?,?,0,?,?,0,0,0)", (code, epoch, ZERO, ZERO))
        state = endpoint(db)
    saved = db.execute("SELECT result FROM packet_receipts WHERE checksum=?", (checksum,)).fetchone()
    if saved:
        return parse(saved["result"])
    if value["serial"] <= state["serial"] or value["at"] < state["refreshed"]:
        fail("packet_order", "不可用迟到批次续期或变更记者台")
    if value["from_seq"] > state["high"] or value["through"] < state["high"]:
        fail("packet_gap", "该件没有覆盖本机已确认的连续位置")
    expected = point(db, value["from_seq"])
    if expected != value["base"]:
        fail("packet_fork", "央站与本机的链路起点不一致")
    high = state["high"]
    for one in value["frames"]:
        number = one["link"]["sequence"]
        proof = hash_of(one["link"])
        if number <= high:
            if point(db, number) != proof:
                fail("packet_fork", "重复范围未保持原确认链")
            continue
        material = one["item"]
        db.execute("INSERT INTO seen VALUES(?,?,?)", (number, proof, canonical(one)))
        if material is not None:
            project(db, material, number)
    until = value["until"] if value["through"] == value["tip"] else 0
    db.execute("UPDATE endpoint SET high=?,head=?,last_packet=?,serial=?,refreshed=?,read_until=? WHERE code=?",
               (value["through"], value["head"], checksum, value["serial"], value["at"], until, code))
    result = packet.acknowledgement(key, code, epoch, at, checksum, value["through"], value["head"], high)
    db.execute("INSERT INTO packet_receipts(checksum,through,packet_at,result,dispatched) VALUES(?,?,?,?,?)",
               (checksum, value["through"], value["at"], canonical(result), canonical(raw)))
    return result


def point(db, value):
    if not value:
        return ZERO
    record = db.execute("SELECT digest FROM seen WHERE seq=?", (value,)).fetchone()
    return record["digest"] if record else None


def key_of(item):
    if item["kind"] in ("show", "hide"):
        return item["story"], SOURCE_LANG
    return item["story"], item["lang"]


def _stale_guard(current, incoming):
    """已有同语种更新的事实状态时，迟到的旧版本不得重新上架。"""
    if current is None:
        return False
    if current["fact"] > incoming["fact"]:
        return True
    if (current["fact"] == incoming["fact"] and current["state"] == "content"
            and current["revision"] > incoming["revision"]):
        return True
    return False


def _row_from_item(item, seq):
    if item["kind"] == "notice":
        return {"story": item["story"], "lang": item["lang"], "session": item["session"],
                "revision": item["revision"], "fact": item["fact"], "event": seq,
                "title": None, "body": None, "released": None, "until": None,
                "state": "notice", "status": item["status"], "alternative": 0}
    if item["kind"] == "show":
        return {"story": item["story"], "lang": SOURCE_LANG, "session": item["session"],
                "revision": item["revision"], "fact": item["revision"], "event": seq,
                "title": item["title"], "body": item["body"], "released": item["released"],
                "until": item["until"], "state": "content", "status": None, "alternative": 0}
    return {"story": item["story"], "lang": item["lang"], "session": item["session"],
            "revision": item["revision"], "fact": item["fact"], "event": seq,
            "title": item["title"], "body": item["body"], "released": item["released"],
            "until": item["until"], "state": "content", "status": None,
            "alternative": int(item["alternative"])}


def transition(current, item, seq):
    """把一个队列条目折算为架面动作：``delete`` / ``upsert`` / ``skip``。"""
    if item is None:
        return "skip", None
    if item["kind"] == "hide":
        return "delete", (item["story"], SOURCE_LANG)
    if item["kind"] == "hide-lang":
        return "delete", (item["story"], item["lang"])
    row = _row_from_item(item, seq)
    if _stale_guard(current, row):
        return "skip", None
    return "upsert", row


def _upsert(db, row):
    db.execute(
        """INSERT INTO shelf(story,lang,session,revision,fact,event,title,body,released,until,
                             state,status,alternative)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(story,lang) DO UPDATE SET session=excluded.session,revision=excluded.revision,
             fact=excluded.fact,event=excluded.event,title=excluded.title,body=excluded.body,
             released=excluded.released,until=excluded.until,state=excluded.state,
             status=excluded.status,alternative=excluded.alternative""",
        (row["story"], row["lang"], row["session"], row["revision"], row["fact"], row["event"],
         row["title"], row["body"], row["released"], row["until"], row["state"], row["status"],
         row["alternative"]),
    )


def project(db, item, seq):
    key = key_of(item)
    current = db.execute("SELECT * FROM shelf WHERE story=? AND lang=?", key).fetchone()
    action, value = transition(dict(current) if current is not None else None, item, seq)
    if action == "delete":
        db.execute("DELETE FROM shelf WHERE story=? AND lang=?", value)
    elif action == "upsert":
        _upsert(db, value)


def fold_expected(expected, item, seq):
    """核验时在内存中重演 project 的折算，expected 为 ``{(story,lang): row}``。"""
    key = key_of(item)
    action, value = transition(expected.get(key), item, seq)
    if action == "delete":
        expected.pop(key, None)
    elif action == "upsert":
        expected[key] = value


def status(db, at):
    current = endpoint(db)
    if not current:
        return {"state": "uninitialised", "readable": False}
    state = "ready" if current["read_until"] > at >= current["refreshed"] - packet.SKEW else "paused"
    return {name: current[name] for name in ("code", "epoch", "high", "head", "serial", "refreshed", "read_until")} | {
        "state": state, "readable": state == "ready",
    }


def check_config(db, config):
    code, epoch, _ = packet.credential(config)
    row = endpoint(db)
    if row and (row["code"] != code or row["epoch"] != epoch):
        fail("destination", "已存记者台与当前配置的代次不同")


def _list_item(row):
    item = {"story": row["story"], "language": row["lang"], "state": row["state"],
            "revision": row["revision"], "fact_revision": row["fact"], "session": row["session"]}
    if row["state"] == "content":
        item.update({"title": row["title"], "released": row["released"],
                     "alternative": bool(row["alternative"])})
    else:
        item["status"] = row["status"]
    return item


def listing(db, at, config, raw):
    check_config(db, config)
    fields(raw, optional=("session", "after", "limit", "lang"))
    state = status(db, at)
    if not state["readable"]:
        fail("read_paused", "请获取最新已完整同步的投递批次")
    cursor, size = page(raw)
    conditions, args = ["story>?"], [cursor]
    if "session" in raw:
        conditions.append("session=?")
        args.append(ident(raw["session"]))
    if "lang" in raw:
        conditions.append("lang=?")
        args.append(language(raw["lang"], "语种"))
    # 正文须在可读窗口内；失效/待译提示作为状态始终列出，且不含标题详情。
    conditions.append("(state='notice' OR (state='content' AND released<=? AND until>?))")
    args.extend([at, at])
    rows = db.execute(
        f"SELECT * FROM shelf WHERE {' AND '.join(conditions)} ORDER BY story,lang LIMIT ?",
        (*args, size + 1),
    ).fetchall()
    return {"items": [_list_item(row) for row in rows[:size]],
            "next": rows[size - 1]["story"] if len(rows) > size else None}


def _content_view(row):
    return {"story": row["story"], "session": row["session"], "language": row["lang"],
            "revision": row["revision"], "fact_revision": row["fact"], "title": row["title"],
            "body": row["body"], "released": row["released"], "until": row["until"],
            "alternative": bool(row["alternative"]), "event": row["event"]}


def _notice_view(row):
    return {"story": row["story"], "available": False, "state": "notice",
            "language": row["lang"], "notice": row["status"],
            "status": "translation_expired" if row["status"] == "expired" else "translation_pending",
            "revision": row["revision"], "fact_revision": row["fact"]}


def view(db, at, config, raw):
    check_config(db, config)
    fields(raw, ("story",), ("lang",))
    if not status(db, at)["readable"]:
        fail("read_paused", "请获取最新已完整同步的投递批次")
    code = ident(raw["story"])
    if "lang" in raw:
        lang = language(raw["lang"], "语种")
        row = db.execute("SELECT * FROM shelf WHERE story=? AND lang=?", (code, lang)).fetchone()
        if row is None:
            hidden()
        if row["state"] == "content" and not (row["released"] <= at < row["until"]):
            hidden()
        return _content_view(row) if row["state"] == "content" else _notice_view(row)
    rows = db.execute("SELECT * FROM shelf WHERE story=?", (code,)).fetchall()
    contents = [row for row in rows
                if row["state"] == "content" and row["released"] <= at < row["until"]]
    if contents:
        # 主用语种（alternative=0）优先；同为备选时取最近同步选中的一条。
        contents.sort(key=lambda row: (row["alternative"], -row["event"], row["lang"]))
        return _content_view(contents[0])
    notices = [row for row in rows if row["state"] == "notice"]
    if notices:
        return _notice_view(sorted(notices, key=lambda row: row["event"])[-1])
    hidden()
