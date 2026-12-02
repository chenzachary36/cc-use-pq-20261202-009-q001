"""本机中心与记者站工作台。"""

import argparse
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import time

from . import courier, files, packet
from .edge.reader import Edge
from .format import Problem, canonical, encode_key, fields, ident, decode_key, number
from .hub.console import COMMANDS, REGISTRY, Hub
from .hub.registry import make
from .storage import EDGE, HUB, Store


def cli():
    parser = argparse.ArgumentParser(description="现场简报安全中继")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo")
    commands.add_parser("demo-multi")
    setup = commands.add_parser("init")
    setup.add_argument("purpose", choices=("hub", "edge"))
    setup.add_argument("database", type=Path)
    secret = commands.add_parser("new-secret")
    secret.add_argument("output", type=Path)
    config = commands.add_parser("new-config")
    config.add_argument("purpose", choices=("actor", "desk"))
    config.add_argument("identity")
    config.add_argument("output", type=Path)
    config.add_argument("--epoch", type=int, default=1)
    sign = commands.add_parser("sign")
    sign.add_argument("configuration", type=Path)
    sign.add_argument("operation", choices=sorted(COMMANDS))
    sign.add_argument("request")
    sign.add_argument("body", type=Path)
    sign.add_argument("output", type=Path)
    hub_options(commands)
    edge_options(commands)
    return parser


def hub_options(commands):
    center = commands.add_parser("hub")
    center.add_argument("--db", type=Path, required=True)
    center.add_argument("--key", type=Path, required=True)
    admin = center.add_subparsers(dest="action", required=True)
    serve = admin.add_parser("serve")
    serve.add_argument("socket", type=Path)
    for mode in ("refresh", "inspect"):
        admin.add_parser(mode)
    for mode in (*REGISTRY, "operate", "dispatch", "confirm", "verify-receipts"):
        sub = admin.add_parser(mode)
        sub.add_argument("input", type=Path)
        if mode in {"operate", "dispatch"}:
            sub.add_argument("--output", type=Path, required=mode == "dispatch")
    for mode in ("courier-dispatch", "courier-confirm"):
        exchange = admin.add_parser(mode)
        exchange.add_argument("folder", type=Path)
        exchange.add_argument("ticket")
    for mode in ("checkpoint", "verify-checkpoint"):
        copy = admin.add_parser(mode)
        copy.add_argument("database", type=Path)
        copy.add_argument("manifest", type=Path)


def edge_options(commands):
    terminal = commands.add_parser("edge")
    terminal.add_argument("--db", type=Path, required=True)
    terminal.add_argument("--config", type=Path, required=True)
    actions = terminal.add_subparsers(dest="action", required=True)
    sync = actions.add_parser("sync")
    sync.add_argument("socket", type=Path)
    sync.add_argument("--limit", type=int, default=packet.MAX_BATCH)
    sync.add_argument("--rounds", type=int, default=5)
    diagnose = actions.add_parser("diagnose")
    diagnose.add_argument("--limit", type=int, default=10)
    for mode in ("status", "inspect"):
        actions.add_parser(mode)
    for mode in ("request", "apply", "recover-ack"):
        cmd = actions.add_parser(mode)
        if mode != "request":
            cmd.add_argument("input")
        else:
            cmd.add_argument("--limit", type=int, default=packet.MAX_BATCH)
        cmd.add_argument("output", type=Path)
    for mode in ("courier-request", "courier-accept"):
        exchange = actions.add_parser(mode)
        exchange.add_argument("folder", type=Path)
        exchange.add_argument("ticket")
        if mode == "courier-request":
            exchange.add_argument("--limit", type=int, default=packet.MAX_BATCH)
    queue = actions.add_parser("list")
    queue.add_argument("--session")
    queue.add_argument("--after")
    queue.add_argument("--lang")
    queue.add_argument("--limit", type=int, default=25)
    read = actions.add_parser("read")
    read.add_argument("story")
    read.add_argument("output", type=Path)
    read.add_argument("--lang")


def handle_hub(args):
    hub = Hub(Store(args.db, HUB), files.bytes_from(args.key, 32))
    if args.action in REGISTRY:
        return hub.manage(args.action, files.load(args.input))
    if args.action == "serve":
        from .transport import Relay
        if not hub.check()["ok"]:
            from .format import fail
            fail("integrity", "中心账本未通过核查")
        with Relay(args.socket, hub) as server:
            server.serve_forever(poll_interval=0.1)
        return {"ok": True}
    if args.action == "refresh":
        return hub.refresh()
    if args.action == "inspect":
        return hub.check()
    if args.action in {"courier-dispatch", "courier-confirm"}:
        method = courier.hub_dispatch if args.action == "courier-dispatch" else courier.hub_accept
        return method(hub, args.folder, args.ticket)
    if args.action == "verify-receipts":
        return hub.verify(files.load(args.input))
    if args.action in {"checkpoint", "verify-checkpoint"}:
        from .hub import checkpoint
        if args.action == "verify-checkpoint":
            return checkpoint.verify(hub, args.database, files.load(args.manifest))
        files.reserve(args.manifest)
        manifest = checkpoint.create(hub, args.database)
        return {"output": str(files.save(args.manifest, manifest))}
    operation = {"operate": hub.operation, "dispatch": hub.send, "confirm": hub.confirm}[args.action]
    output = getattr(args, "output", None)
    if output:
        files.reserve(output)
    result = operation(files.load(args.input))
    return {"output": str(files.save(output, result))} if output else result


def handle_edge(args):
    edge = Edge(Store(args.db, EDGE), files.load(args.config))
    if args.action == "courier-request":
        return courier.edge_prepare(edge, args.folder, args.ticket, args.limit)
    if args.action == "courier-accept":
        return courier.edge_accept(edge, args.folder, args.ticket)
    if args.action == "sync":
        from .edge.sync import catch_up
        from .transport import Client
        return catch_up(edge, Client(args.socket), args.limit, args.rounds)
    if args.action == "status":
        return edge.status()
    if args.action == "diagnose":
        return edge.diagnose({"limit": args.limit})
    if args.action == "inspect":
        return edge.check()
    if args.action == "list":
        preferred = {key: getattr(args, key) for key in ("session", "after", "lang", "limit")
                     if getattr(args, key) is not None}
        return edge.list(preferred)
    files.reserve(args.output)
    if args.action == "request":
        result = edge.request(args.limit)
    elif args.action == "recover-ack":
        result = edge.resume_ack(args.input)
    elif args.action == "read":
        selection = {"story": args.story}
        if args.lang:
            selection["lang"] = args.lang
        result = edge.read(selection)
    else:
        result = edge.apply(files.load(args.input))
    return {"output": str(files.save(args.output, result))}


def run(args):
    if args.command == "demo":
        from .demo import demo
        return demo()
    if args.command == "demo-multi":
        from .demo import demo_multilingual
        return demo_multilingual()
    if args.command == "init":
        store = Store(args.database, HUB if args.purpose == "hub" else EDGE)
        store.initialise()
        return {"database": str(store.path)}
    if args.command == "new-secret":
        return {"output": str(files.save_bytes(args.output, secrets.token_bytes(32)))}
    if args.command == "new-config":
        body = {args.purpose: ident(args.identity), "material": encode_key(secrets.token_bytes(32))}
        if args.purpose == "desk":
            body["epoch"] = number(args.epoch, "代次", 1)
        return {"output": str(files.save(args.output, body))}
    if args.command == "sign":
        config = fields(files.load(args.configuration), ("actor", "material"))
        signed = make(decode_key(config["material"]), ident(config["actor"]), int(time.time()),
                      args.operation, ident(args.request), files.load(args.body))
        return {"output": str(files.save(args.output, signed))}
    return handle_hub(args) if args.command == "hub" else handle_edge(args)


def main(argv=None):
    args = cli().parse_args(argv)
    os.umask(0o077)
    try:
        result = run(args)
        print(canonical(result).decode("utf-8"))
        return 0 if result.get("ok", True) and result.get("valid", True) else 3
    except KeyboardInterrupt:
        return 130
    except Problem as error:
        print(canonical({"code": error.code, "message": str(error)}).decode("utf-8"), file=sys.stderr)
        return 2
    except (ValueError, OSError, sqlite3.Error, RuntimeError) as error:
        print(f"本机交换未完成（{type(error).__name__}）", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
