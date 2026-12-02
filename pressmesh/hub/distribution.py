"""把当前授权投影为记者站专属的有序变更。

投影键为 ``(简报, 语种)``：原文线沿用历史的无语种 ``show``/``hide`` 载荷
（隐含 ``zh``），译稿线使用 ``translation`` 内容帧与 ``notice`` 状态帧。

每个分站按事前登记的主用语种与备选语种策略收敛到一个阅读视图：

1. 主用语种是原文时，直接投影当前生效事实；
2. 主用语种存在与当前生效事实一致、已到刊发时刻且对本站受众获准的译稿时，投影该译稿；
3. 否则为该语种投影 ``notice``（旧正文曾在架为 expired，从未齐备为 pending）；
4. 仅当分站事前允许备选语种、且某备选语种存在同事实获准译稿（原文也算一个语种）时，
   投影第一可用的备选正文，并在译稿帧上标记 ``alternative``；
5. 事实更正或授权消失后，旧键按语种发出 hide/hide-lang，迟到的旧内容不会由新截面重新发出。
"""

from ..format import canonical, hash_of, parse
from ..languages import SOURCE_LANG
from . import editorial


def subscription_groups(db, node, at):
    """本场次内订阅有效、场次开放且事实线已有生效版本的简报。"""
    return db.execute(
        """SELECT s.code AS story, s.session AS session, s.live AS fact,
                  v.title AS title, v.body AS body, v.embargo AS released,
                  v.audiences AS fact_audiences, p.ends AS until
           FROM subscriptions p
           JOIN sessions e ON e.code=p.session
           JOIN stories s ON s.session=e.code
           JOIN revisions v ON v.story=s.code AND v.revision=s.live
           WHERE p.desk=? AND p.starts<=? AND p.ends>? AND p.withdrawn IS NULL
             AND e.state='open' AND s.state='live'
           ORDER BY s.code""",
        (node["code"], at, at),
    ).fetchall()


def source_payload(group):
    return {"kind": "show", "story": group["story"], "revision": group["fact"],
            "session": group["session"], "title": group["title"], "body": group["body"],
            "released": group["released"], "until": group["until"]}


def translation_for_fact(db, story, lang, fact, at, audience):
    """该语种对应指定事实版本、已批准且到点、并对本站受众获准的最新译稿。"""
    rows = db.execute(
        """SELECT * FROM translations
           WHERE story=? AND lang=? AND fact_revision=? AND state='approved' AND embargo<=?
           ORDER BY revision DESC""",
        (story, lang, fact, at),
    ).fetchall()
    for row in rows:
        if audience in parse(row["audiences"]):
            return row
    return None


def translation_payload(group, row, alternative, alt_of=None):
    payload = {"kind": "translation", "story": group["story"], "lang": row["lang"],
               "revision": row["revision"], "fact": row["fact_revision"],
               "session": group["session"], "title": row["title"], "body": row["body"],
               "released": row["embargo"], "until": group["until"],
               "alternative": bool(alternative)}
    if alt_of is not None:
        payload["alt_of"] = alt_of
    return payload


def notice_payload(group, lang, fact, old):
    """失效提示只含标识与状态，绝不含标题或正文。"""
    if old is not None and not old["visible"]:
        # 已有提示时保持 expired/pending 语义与原旧版本号，只随事实版本前进。
        return {"kind": "notice", "story": group["story"], "lang": lang,
                "revision": old["revision"], "fact": fact, "session": group["session"],
                "status": old["status"] or "pending"}
    status = "expired" if old is not None and old["visible"] else "pending"
    previous = old["revision"] if old is not None else 0
    return {"kind": "notice", "story": group["story"], "lang": lang,
            "revision": previous, "fact": fact, "session": group["session"], "status": status}


def append_event(db, at, node, payload):
    code, epoch = node["code"], node["epoch"]
    stream = db.execute("SELECT * FROM channels WHERE desk=? AND epoch=?", (code, epoch)).fetchone()
    sequence = stream["tip"] + 1
    packet = {"sequence": sequence, "previous": stream["head"], "content": hash_of(payload)}
    checksum = hash_of(packet)
    db.execute("INSERT INTO queue VALUES(?,?,?,?,?)", (code, epoch, sequence, checksum,
                                                        canonical({"link": packet, "item": payload})))
    db.execute("UPDATE channels SET tip=?,head=? WHERE desk=? AND epoch=?", (sequence, checksum, code, epoch))
    return sequence


def _content_matches(old, payload):
    if old is None or not old["visible"] or old["status"] is not None:
        return False
    if payload["kind"] == "show":
        return (old["lang"] == SOURCE_LANG and old["revision"] == payload["revision"]
                and old["fact_revision"] == payload["revision"] and old["until"] == payload["until"]
                and not old["alternative"])
    return (old["lang"] == payload["lang"] and old["revision"] == payload["revision"]
            and old["fact_revision"] == payload["fact"] and old["until"] == payload["until"]
            and bool(old["alternative"]) == payload["alternative"])


def _notice_matches(old, payload):
    return (old is not None and not old["visible"] and old["status"] == payload["status"]
            and old["fact_revision"] == payload["fact"] and old["revision"] == payload["revision"])


def _projection_values(payload):
    if payload["kind"] == "show":
        return (payload["revision"], payload["revision"], 1, None, 0, payload["until"])
    if payload["kind"] == "translation":
        return (payload["revision"], payload["fact"], 1, None, int(payload["alternative"]), payload["until"])
    if payload["kind"] == "notice":
        return (payload["revision"], payload["fact"], 0, payload["status"], 0, None)
    return (payload["revision"], payload.get("fact", payload["revision"]), 0, None, 0, None)


def diff(db, at, node):
    code = node["code"]
    saved = {(row["story"], row["lang"]): row
             for row in db.execute("SELECT * FROM projection WHERE desk=?", (code,))}
    plans = []          # (rank, key, payload, projection values)
    wanted = set()      # 本轮仍应存在的投影键

    def plan_content(key, payload):
        wanted.add(key)
        if not _content_matches(saved.get(key), payload):
            plans.append((1, key, payload, _projection_values(payload)))

    def plan_signal(key, payload):
        wanted.add(key)
        if payload["kind"] == "notice" and _notice_matches(saved.get(key), payload):
            return
        if payload["kind"] != "notice" and _content_matches(saved.get(key), payload):
            return
        plans.append((0, key, payload, _projection_values(payload)))

    if node["active"]:
        alts = parse(node["alt_langs"])
        policy = node["lang"]
        for group in subscription_groups(db, node, at):
            story, fact = group["story"], group["fact"]
            source_allowed = node["audience"] in parse(group["fact_audiences"])
            if policy == SOURCE_LANG:
                if source_allowed:
                    plan_content((story, SOURCE_LANG), source_payload(group))
                continue
            primary = translation_for_fact(db, story, policy, fact, at, node["audience"])
            if primary is not None:
                plan_content((story, policy), translation_payload(group, primary, False))
            else:
                plan_signal((story, policy), notice_payload(group, policy, fact, saved.get((story, policy))))
                for alt in alts:
                    if alt == policy:
                        continue
                    if alt == SOURCE_LANG:
                        if source_allowed:
                            plan_content((story, SOURCE_LANG), source_payload(group))
                            break
                    else:
                        candidate = translation_for_fact(db, story, alt, fact, at, node["audience"])
                        if candidate is not None:
                            plan_content((story, alt),
                                          translation_payload(group, candidate, True, policy))
                            break

    for key, old in saved.items():
        if key in wanted:
            continue
        # 已为移除态（hide/hide-lang 落账后 visible=0 且无提示状态）则不重复撤回；
        # 仍在架正文或尚未清除的失效提示才需要发出撤回/清除帧。
        if not old["visible"] and old["status"] is None:
            continue
        story, lang = key
        if lang == SOURCE_LANG:
            payload = {"kind": "hide", "story": story, "revision": old["revision"]}
        else:
            payload = {"kind": "hide-lang", "story": story, "lang": lang,
                       "revision": old["revision"], "fact": old["fact_revision"]}
        plans.append((0, key, payload, _projection_values(payload)))

    # 同一简报内先办理失效/撤回信号，再上架新正文，保证批内顺序符合阅读状态迁移。
    plans.sort(key=lambda item: (item[0], item[1][0], item[1][1]))
    updates = 0
    for _, key, payload, values in plans:
        position = append_event(db, at, node, payload)
        db.execute(
            """INSERT INTO projection(desk,story,lang,revision,fact_revision,visible,status,
                                        alternative,event,until)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(desk,story,lang) DO UPDATE SET revision=excluded.revision,
                 fact_revision=excluded.fact_revision,visible=excluded.visible,
                 status=excluded.status,alternative=excluded.alternative,
                 event=excluded.event,until=excluded.until""",
            (code, key[0], key[1], values[0], values[1], values[2], values[3],
             values[4], position, values[5]),
        )
        updates += 1
    return updates


def advance(db, at, audit, desk=None):
    activated = editorial.activate(db, at, audit)
    total = 0
    query, args = ("SELECT * FROM desks ORDER BY code", ()) if desk is None else \
        ("SELECT * FROM desks WHERE code=?", (desk,))
    for row in db.execute(query, args):
        count = diff(db, at, row)
        if count:
            total += count
            audit.append(db, at, "scheduler", "stream_advanced", row["code"],
                         {"events": count, "epoch": row["epoch"]})
    return {"revisions": activated, "events": total}


def visible_event(db, node, item, sequence):
    """新投递截面中，只有投影仍指向该序号的正文才保留明文；历史正文降为链路承诺。"""
    if item["kind"] in {"hide", "hide-lang", "notice"}:
        return item
    lang = item.get("lang", SOURCE_LANG)
    latest = db.execute(
        "SELECT visible,event FROM projection WHERE desk=? AND story=? AND lang=?",
        (node["code"], item["story"], lang),
    ).fetchone()
    if latest and latest["visible"] and latest["event"] == sequence:
        return item
    return None
