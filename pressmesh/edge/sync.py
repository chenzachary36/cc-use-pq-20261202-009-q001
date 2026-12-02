"""通过正常领取入口继续，可靠补交已保存的收件确认。"""

from ..format import fail, fields, hash_of, number


def confirm_saved(edge, client):
    pending = edge.unsent_ack()
    if not pending:
        return None
    result = client.wire("confirm", pending)
    fields(result, ("desk", "epoch", "through", "advanced"))
    original = pending["value"]
    if ((result["desk"], result["epoch"]) != (edge.code, edge.epoch)
            or number(result["through"], "确认位置", maximum=2**63 - 1) < original["through"]):
        fail("response", "中心没有确认本机保留的可核出站范围")
    edge.mark_confirmed(original["packet"])
    return result


def once(edge, client, limit):
    for _ in range(64):
        if confirm_saved(edge, client) is None:
            break
    else:
        if edge.unsent_ack() is not None:
            fail("ack_backlog", "还有未补交的回执，请继续同步")
    reply = client.wire("dispatch", edge.request(limit))
    receipt = edge.apply(reply)
    if receipt["value"]["packet"] != hash_of(reply):
        fail("response", "本机签收未绑定当前投递件")
    result = confirm_saved(edge, client)
    if result is None:
        fail("response", "没有发现新落盘的确认记录")
    status = edge.status()
    return {"through": result["through"], "local": status, "caught_up": reply["value"]["through"] == reply["value"]["tip"]}


def catch_up(edge, client, limit, rounds):
    number(rounds, "领取轮数", 1, 32)
    outcome = None
    for count in range(1, rounds + 1):
        outcome = once(edge, client, limit)
        if outcome["caught_up"]:
            break
    return outcome | {"rounds": count}
