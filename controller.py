#!/usr/bin/env python3
"""Users and devices of a YggMesh exit.

An access link is "<public key of this node>:<UUID>". The admin creates one per
user (yggmesh-ctl user add) and the user enters it on all of their nodes. A node
finds this controller by the public key, which gives its Yggdrasil address, and
registers with the UUID; the controller adds the node to the exit and answers
with the exits to use.

  yggmesh-ctl run      the daemon of the container: Yggdrasil-ng and the
                       registration server
  yggmesh-ctl ...      admin commands, see --help; they work on the database
                       only, the daemon notices the change within a second

Registration: POST /v1/register on TCP port 17001 of the node's Yggdrasil
address, JSON both ways:
  {"token": "<UUID>", "public_key": "<64 hex digits>", "name": "<host name>"}
  {"exits": [{"public_key": "..."}], "refresh": 300, "devices": 2, "max_devices": 5}
  {"error": "<code>", "message": "<text>"}
The status is 200 even for a refusal: the client of the routers, uclient-fetch,
does not show the body of anything else. The same JSON in one datagram to UDP
port 17001 is answered with one datagram: the Android app sends it as a packet
through its node, for its own sockets are kept out of its VPN. The node repeats the request every
"refresh" seconds; that keeps its place and tells it about new exits.

Nothing is signed or encrypted here because Yggdrasil does it: the address of the
controller belongs to the key in the link, and Yggdrasil accepts a packet only
from the address of the key that sent it. So a node proves that it owns
"public_key" by sending the request from the address of that key.

Environment: see exit.sh.
"""

import argparse
import asyncio
import contextlib
import ipaddress
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
import uuid

DATA = os.environ.get("YGGMESH_DATA", "/data")
DB_FILE = os.path.join(DATA, "exit.db")
KEY_FILE = os.path.join(DATA, "private_key")
CONF_FILE = "/etc/yggdrasil.toml"

DEV = "ygg0"
ADMIN_PORT = 9001
PORT = 17001
REFRESH = 300  # seconds between two registrations of a node
IDLE = 7 * 86400  # a device not seen for this long gives its place to a new one
DEFAULT_DEVICES = 5

MAX_REQUEST = 4096
MAX_CONNECTIONS = 128
REQUEST_TIMEOUT = 10


class Refused(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def log(message):
    print(message, flush=True)


def fail(message):
    sys.exit(f"Error: {message}")


# --- Keys -------------------------------------------------------------------


def is_hex(text, digits):
    return isinstance(text, str) and re.fullmatch(r"[0-9a-fA-F]{%d}" % digits, text) is not None


def node_address(public_key):
    """The Yggdrasil address (200::/8) of a public key, as Yggdrasil derives it."""
    bits = format(int(public_key, 16) ^ (2**256 - 1), "0256b")
    ones = len(bits) - len(bits.lstrip("1"))
    rest = bits[ones + 1 :][:112].ljust(112, "0")
    return ipaddress.IPv6Address(bytes([2, ones]) + int(rest, 2).to_bytes(14, "big"))


def node_ipv4(public_key):
    """The clearnet address of a node: 100.64.0.0/10 plus the last 22 bits of its
    public key. The nodes derive the same (key_ipv4 in the YggMesh firmware)."""
    return str(ipaddress.IPv4Address("100.64.0.0") + (int(public_key[-6:], 16) & 0x3FFFFF))


def private_key():
    """The key of this node: YGG_PRIV_KEY, or one generated at the first start."""
    key = os.environ.get("YGG_PRIV_KEY", "").strip()
    if key:
        if not is_hex(key, 128):
            fail("YGG_PRIV_KEY must be 128 hex digits")
        return key.lower()
    try:
        with open(KEY_FILE) as f:
            return f.read().strip()
    except FileNotFoundError:
        pass
    conf = subprocess.run(["yggdrasil", "--genconf"], capture_output=True, text=True, check=True).stdout
    key = re.search(r'^private_key = "([0-9a-f]{128})"', conf, re.M).group(1)
    with open(KEY_FILE + ".new", "w") as f:
        f.write(key + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.rename(KEY_FILE + ".new", KEY_FILE)
    return key


def static_users():
    """EXIT_USERS as {address: public key}: nodes allowed without a link."""
    users = {}
    for key in os.environ.get("EXIT_USERS", "").split():
        if not is_hex(key, 64):
            fail(f"EXIT_USERS: '{key}' is not a public key (64 hex digits)")
        key = key.lower()
        other = users.setdefault(node_ipv4(key), key)
        if other != key:
            fail(
                f"EXIT_USERS: the nodes {other} and {key} get the same address {node_ipv4(key)};"
                " only one of them can use this exit (or the other one changes its key)"
            )
    return users


# --- Database ---------------------------------------------------------------


class Store:
    def __init__(self, path=DB_FILE, static=None):
        self.static = static_users() if static is None else static
        self.db = sqlite3.connect(path, timeout=5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        with self.transaction():
            self.db.execute(
                """CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    token TEXT NOT NULL UNIQUE,
                    max_devices INTEGER NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1)"""
            )
            self.db.execute(
                """CREATE TABLE IF NOT EXISTS devices (
                    public_key TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    ipv4 TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    last_seen INTEGER NOT NULL)"""
            )

    @contextlib.contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    def table(self):
        """Who may use the exit, as remote_subnets of Yggdrasil-ng."""
        table = {key: [f"{ipv4}/32"] for ipv4, key in self.static.items()}
        for d in self.db.execute(
            "SELECT public_key, ipv4 FROM devices JOIN users ON users.id = user_id WHERE enabled ORDER BY ipv4"
        ):
            # EXIT_USERS may have got a key with the same address since
            if d["ipv4"] not in self.static:
                table[d["public_key"]] = [f"{d['ipv4']}/32"]
        return table

    def register(self, token, public_key, name, now=None):
        """Registers a device, or renews it. Returns its user, the number of the
        user's devices and whether it is new. Raises Refused."""
        now = int(time.time() if now is None else now)
        with self.transaction():
            device = self.one("SELECT * FROM devices WHERE public_key = ?", public_key)
            user = self.one("SELECT * FROM users WHERE token = ?", token)
            if user is None and device is not None:
                # The link was replaced (user rotate): the devices that are in stay
                user = self.one("SELECT * FROM users WHERE id = ?", device["user_id"])
            if user is None:
                raise Refused("unknown_link", "This access link is not valid, ask the owner of the exit for a new one")
            if not user["enabled"]:
                raise Refused("disabled", "The owner of the exit has disabled this access link")

            new = device is None or device["user_id"] != user["id"]
            if new:
                ipv4 = node_ipv4(public_key)
                taken = self.one("SELECT 1 FROM devices WHERE ipv4 = ? AND public_key != ?", ipv4, public_key)
                if taken or self.static.get(ipv4, public_key) != public_key:
                    raise Refused(
                        "address_taken", "Another node has the same clearnet address, generate a new private key"
                    )
                self.make_room(user, now)
                self.db.execute(
                    "INSERT OR REPLACE INTO devices (public_key, user_id, ipv4, name, last_seen) VALUES (?, ?, ?, ?, ?)",
                    (public_key, user["id"], ipv4, name, now),
                )
            else:
                self.db.execute(
                    "UPDATE devices SET name = ?, last_seen = ? WHERE public_key = ?", (name, now, public_key)
                )
            return user, self.count(user), new

    def count(self, user):
        return self.one("SELECT count(*) FROM devices WHERE user_id = ?", user["id"])[0]

    def make_room(self, user, now):
        """Frees a place for one more device of the user: the ones that have not
        been seen for the longest time go first, but only after IDLE."""
        excess = self.count(user) + 1 - user["max_devices"]
        if excess <= 0:
            return
        idle = self.db.execute(
            "SELECT public_key FROM devices WHERE user_id = ? AND last_seen < ? ORDER BY last_seen LIMIT ?",
            (user["id"], now - IDLE, excess),
        ).fetchall()
        if len(idle) < excess:
            raise Refused("device_limit", f"This access link is in use on {user['max_devices']} devices already")
        self.db.executemany("DELETE FROM devices WHERE public_key = ?", [(d["public_key"],) for d in idle])


# --- Daemon -----------------------------------------------------------------


def toml_list(words):
    for w in words:
        if '"' in w or "\\" in w:
            fail(f"'{w}' must not contain quotes or backslashes")
    return "[" + ", ".join(f'"{w}"' for w in words) + "]"


def yggdrasil_config(key, table):
    lines = [
        f'private_key = "{key}"',
        f"peers = {toml_list(os.environ.get('YGG_PEERS', '').split())}",
        f"listen = {toml_list(os.environ.get('YGG_LISTEN', '').split())}",
        f'admin_listen = "tcp://127.0.0.1:{ADMIN_PORT}"',
        f'if_name = "{DEV}"',
        "multicast_interfaces = []",
        "[tunnel_routing]",
        "enable = true",
        "[tunnel_routing.remote_subnets]",
    ]
    lines += [f'"{k}" = {toml_list(cidrs)}' for k, cidrs in table.items()]
    return "\n".join(lines) + "\n"


async def set_routes(table):
    """Replaces the users of the running Yggdrasil-ng, without a restart."""
    reader, writer = await asyncio.open_connection("127.0.0.1", ADMIN_PORT)
    try:
        request = {"request": "setTunnelRouting", "arguments": {"remote_subnets": table}}
        writer.write(json.dumps(request).encode() + b"\n")
        await writer.drain()
        response = json.loads(await reader.read())
    finally:
        writer.close()
    if response["status"] != "success":
        raise OSError(f"Yggdrasil refused the users: {response.get('error')}")


class BadRequest(Exception):
    pass


async def read_body(reader, headers):
    """Reads the body of an HTTP request. uclient-fetch, the client of the
    routers, always sends it chunked."""
    chunked = headers.get("transfer-encoding", "").lower() == "chunked"
    body = b""
    while True:
        if chunked:
            size = (await reader.readline()).split(b";")[0].strip()
        else:
            size = b"%x" % int(headers["content-length"]) if headers.get("content-length", "").isdecimal() else b""
        if not re.fullmatch(rb"[0-9a-fA-F]{1,8}", size) or len(body) + int(size, 16) > MAX_REQUEST:
            raise BadRequest
        body += await reader.readexactly(int(size, 16))
        if not chunked or int(size, 16) == 0:
            return body
        await reader.readline()


class Daemon:
    def __init__(self, store, key):
        self.store = store
        self.public_key = key[64:]
        self.address = node_address(self.public_key)
        self.applied = store.table()  # what Yggdrasil runs with
        self.apply_lock = asyncio.Lock()
        self.connections = 0

    async def apply(self):
        """Gives the users of the database to Yggdrasil."""
        async with self.apply_lock:
            table = self.store.table()
            if table != self.applied:
                await asyncio.wait_for(set_routes(table), 10)
                self.applied = table

    async def watch(self):
        """Applies what yggmesh-ctl changes in the database."""
        failed = False
        while True:
            await asyncio.sleep(1)
            try:
                await self.apply()
                failed = False
            except (OSError, ValueError, sqlite3.Error) as e:
                if not failed:
                    log(f"Cannot update the users, trying again: {e!r}")
                failed = True

    async def answer(self, body, source):
        """The JSON to answer a registration with, whatever carried it."""
        try:
            return await self.register(body, source)
        except Refused as e:
            return {"error": e.code, "message": str(e)}
        except (OSError, ValueError, sqlite3.Error) as e:
            log(f"Registration failed: {e!r}")
            return {"error": "internal", "message": "The exit has a problem, it will be tried again"}

    async def register(self, body, source):
        try:
            request = json.loads(body)
            token, key = request["token"], request["public_key"]
            name = str(request.get("name") or "")
        except (ValueError, KeyError, TypeError, AttributeError):
            raise Refused("bad_request", "Bad request") from None
        if not isinstance(token, str) or not is_hex(key, 64):
            raise Refused("bad_request", "Bad request")
        key = key.lower()
        if ipaddress.IPv6Address(source) != node_address(key):
            raise Refused("wrong_key", "The request did not come from the node with this public key")
        # It is shown in the terminal of the admin
        name = re.sub(r"[^A-Za-z0-9._ -]", "", name)[:32]

        user, devices, new = self.store.register(token.lower(), key, name)
        # The exit must know the node before the node hears about the exit
        await self.apply()
        if new:
            log(f"New device of {user['name']}: {name or '-'} {key} ({devices} of {user['max_devices']})")
        return {
            "exits": [{"public_key": self.public_key}],
            "refresh": REFRESH,
            "devices": devices,
            "max_devices": user["max_devices"],
        }

    async def respond(self, reader, source):
        """Reads an HTTP request, returns the status and the JSON to answer with."""
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        if head[0].split(" ")[:2] != ["POST", "/v1/register"]:
            return "404 Not Found", {"error": "not_found", "message": "Not found"}
        headers = {k.strip().lower(): v.strip() for k, _, v in (h.partition(":") for h in head[1:])}
        try:
            body = await read_body(reader, headers)
        except (BadRequest, asyncio.IncompleteReadError):
            return "400 Bad Request", {"error": "bad_request", "message": "Bad request"}
        return "200 OK", await self.answer(body, source)

    async def serve_client(self, reader, writer):
        if self.connections >= MAX_CONNECTIONS:
            writer.close()
            return
        self.connections += 1
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                source = writer.get_extra_info("peername")[0]
                status, response = await self.respond(reader, source)
                body = json.dumps(response).encode() + b"\n"
                writer.write(
                    f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body
                )
                await writer.drain()
        except (OSError, TimeoutError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            self.connections -= 1
            writer.close()

    async def serve(self):
        """Listens on the Yggdrasil address only, once Yggdrasil has set it up."""
        while True:
            try:
                server = await asyncio.start_server(self.serve_client, str(self.address), PORT, limit=MAX_REQUEST)
                break
            except OSError:
                await asyncio.sleep(0.5)
        await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: Datagrams(self), local_addr=(str(self.address), PORT)
        )
        log(f"Registration of devices: [{self.address}]:{PORT}")
        async with server:
            await server.serve_forever()


class Datagrams(asyncio.DatagramProtocol):
    """Registrations over UDP: a datagram with the request, one with the answer."""

    def __init__(self, daemon):
        self.daemon = daemon
        self.tasks = set()

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if len(data) > MAX_REQUEST or len(self.tasks) >= MAX_CONNECTIONS:
            return
        task = asyncio.create_task(self.reply(data, addr))
        self.tasks.add(task)  # the loop itself keeps only a weak reference
        task.add_done_callback(self.tasks.discard)

    async def reply(self, data, addr):
        self.transport.sendto(json.dumps(await self.daemon.answer(data, addr[0])).encode(), addr)


async def run_daemon():
    if not os.environ.get("YGG_PEERS") and not os.environ.get("YGG_LISTEN"):
        fail("set YGG_PEERS, YGG_LISTEN or both: the exit has no way into Yggdrasil")
    key = private_key()
    daemon = Daemon(Store(), key)
    with open(CONF_FILE, "w") as f:
        f.write(yggdrasil_config(key, daemon.applied))

    if not os.path.ismount(DATA):
        log(f"Warning: {DATA} is not a volume, the users and the key are lost with the container")
    log(f"Public key of this exit: {daemon.public_key}")
    log(f"Nodes allowed to use it: {len(daemon.applied)}")

    yggdrasil = await asyncio.create_subprocess_exec("yggdrasil", "-c", CONF_FILE)
    stopping = False

    def stop():
        nonlocal stopping
        stopping = True
        with contextlib.suppress(ProcessLookupError):
            yggdrasil.terminate()

    for s in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(s, stop)

    # The container lives as long as all of them do: Docker restarts it
    tasks = [asyncio.create_task(t) for t in (yggdrasil.wait(), daemon.serve(), daemon.watch())]
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    if stopping:
        return 0
    for t in done:
        log(f"Stopped unexpectedly: {t.exception()!r}" if t.exception() else f"Yggdrasil exited: {t.result()}")
    stop()
    await yggdrasil.wait()
    return 1


# --- Admin commands ---------------------------------------------------------


def print_table(header, rows):
    rows = [header] + [[str(c) for c in r] for r in rows]
    widths = [max(len(r[i]) for r in rows) for i in range(len(header))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())


def ago(then):
    seconds = max(0, int(time.time()) - then)
    for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
        if seconds >= size:
            return f"{seconds // size} {unit} ago"
    return "now"


def find_user(store, name):
    user = store.one("SELECT * FROM users WHERE name = ?", name)
    return user or fail(f"no user '{name}'")


def print_link(user):
    print(f"{private_key()[64:]}:{user['token']}")


def user_add(store, args):
    if not re.fullmatch(r"[\w.@-]{1,32}", args.name):
        fail("a name is 1-32 letters, digits and . _ @ -")
    try:
        store.db.execute(
            "INSERT INTO users (name, token, max_devices) VALUES (?, ?, ?)",
            (args.name, str(uuid.uuid4()), args.devices),
        )
    except sqlite3.IntegrityError:
        fail(f"user '{args.name}' exists already")
    print_link(find_user(store, args.name))


def user_list(store, args):
    print_table(
        ["USER", "DEVICES", "STATE"],
        [
            [u["name"], f"{store.count(u)} of {u['max_devices']}", "enabled" if u["enabled"] else "disabled"]
            for u in store.db.execute("SELECT * FROM users ORDER BY name").fetchall()
        ],
    )


def user_link(store, args):
    print_link(find_user(store, args.name))


def user_limit(store, args):
    user = find_user(store, args.name)
    store.db.execute("UPDATE users SET max_devices = ? WHERE id = ?", (args.devices, user["id"]))
    if store.count(user) > args.devices:
        print("The user has more devices than that: they stay, remove them with 'device rm'")


def user_rotate(store, args):
    user = find_user(store, args.name)
    with store.transaction():
        store.db.execute("UPDATE users SET token = ? WHERE id = ?", (str(uuid.uuid4()), user["id"]))
        if args.kick:
            store.db.execute("DELETE FROM devices WHERE user_id = ?", (user["id"],))
    print_link(find_user(store, args.name))


def user_enable(store, args):
    store.db.execute("UPDATE users SET enabled = ? WHERE id = ?", (args.enabled, find_user(store, args.name)["id"]))


def user_rm(store, args):
    store.db.execute("DELETE FROM users WHERE id = ?", (find_user(store, args.name)["id"],))


def device_list(store, args):
    if args.user:
        find_user(store, args.user)
    print_table(
        ["USER", "NAME", "PUBLIC KEY", "ADDRESS", "SEEN"],
        [
            [d["user"], d["name"] or "-", d["public_key"], d["ipv4"], ago(d["last_seen"])]
            for d in store.db.execute(
                "SELECT devices.*, users.name AS user FROM devices JOIN users ON users.id = user_id"
                " WHERE ? IS NULL OR users.name = ? ORDER BY users.name, last_seen DESC",
                (args.user, args.user),
            )
        ],
    )


def device_rm(store, args):
    if not re.fullmatch(r"[0-9a-fA-F]{6,64}", args.key):
        fail("give the public key of the device, or its first digits (6 or more)")
    found = store.db.execute(
        "SELECT public_key FROM devices WHERE public_key LIKE ?", (args.key.lower() + "%",)
    ).fetchall()
    if len(found) != 1:
        fail(f"{len(found)} devices have a public key like this")
    store.db.execute("DELETE FROM devices WHERE public_key = ?", (found[0][0],))


def positive(text):
    if not re.fullmatch(r"[1-9][0-9]{0,4}", text):
        raise argparse.ArgumentTypeError("expected a number from 1")
    return int(text)


def parse_args():
    parser = argparse.ArgumentParser(prog="yggmesh-ctl", description="Users and devices of this YggMesh exit")
    groups = parser.add_subparsers(required=True, metavar="COMMAND")
    groups.add_parser("run", help="the daemon, started by the container").set_defaults(command=None)

    def add(group, name, command, help, **defaults):
        p = group.add_parser(name, help=help, description=help)
        p.set_defaults(command=command, **defaults)
        return p

    user = groups.add_parser("user", help="users and their access links").add_subparsers(
        required=True, metavar="ACTION"
    )
    p = add(user, "add", user_add, "create a user and print the access link")
    p.add_argument("name")
    p.add_argument("--devices", type=positive, default=DEFAULT_DEVICES, help="how many devices (default: %(default)s)")
    add(user, "list", user_list, "list the users")
    add(user, "link", user_link, "print the access link again").add_argument("name")
    p = add(user, "limit", user_limit, "change how many devices a user may have")
    p.add_argument("name")
    p.add_argument("devices", type=positive)
    p = add(user, "rotate", user_rotate, "replace the access link; the devices that are in stay in")
    p.add_argument("name")
    p.add_argument("--kick", action="store_true", help="remove the devices too, all need the new link")
    add(user, "disable", user_enable, "cut a user off, keeping the devices", enabled=0).add_argument("name")
    add(user, "enable", user_enable, "let a disabled user in again", enabled=1).add_argument("name")
    add(user, "rm", user_rm, "delete a user with all devices").add_argument("name")

    device = groups.add_parser("device", help="devices of the users").add_subparsers(required=True, metavar="ACTION")
    add(device, "list", device_list, "list the devices").add_argument("user", nargs="?")
    p = add(device, "rm", device_rm, "free the place of a device; it comes back if it still has a valid link")
    p.add_argument("key", help="public key or its first digits")
    return parser.parse_args()


def main():
    args = parse_args()
    os.umask(0o077)
    os.makedirs(DATA, exist_ok=True)
    if args.command is None:
        sys.exit(asyncio.run(run_daemon()))
    args.command(Store(static={}), args)


if __name__ == "__main__":
    main()
