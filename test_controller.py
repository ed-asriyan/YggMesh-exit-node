import asyncio
import tempfile
import unittest
from pathlib import Path

import controller
from controller import IDLE, BadRequest, Refused, Store, node_address, node_ipv4, read_body


def key(n):
    return f"{n:064x}"


class Keys(unittest.TestCase):
    def test_address(self):
        # Printed by yggdrasil -a for these keys
        for public_key, address in ADDRESSES.items():
            self.assertEqual(str(node_address(public_key)), address)

    def test_ipv4(self):
        self.assertEqual(node_ipv4("0" * 64), "100.64.0.0")
        self.assertEqual(node_ipv4("f" * 64), "100.127.255.255")
        self.assertEqual(node_ipv4("a" * 58 + "c10203"), "100.65.2.3")


ADDRESSES = {
    "8fe79443c0959cd8d05abf49185447a893ead116188807bdd67845846d4f23df": "200:e030:d778:7ed4:c64e:5f4a:816d:cf57",
    "47e96ebe1de2dc62e81deb85055354db7006f8dbd4859c77aba699489c287910": "201:e05a:4507:8874:8e74:5f88:51eb:eab2",
    "eb8ae5e14d8d5af53b485e57c9097c35437a3c0d4bacb3ea33bddfc83b3a04de": "200:28ea:343d:64e5:4a15:896f:4350:6ded",
    "018c437eb7e15b6401b022066a681a45bba5c31efb52c84e16278dedfb390f7e": "207:73bc:8148:1ea4:9bfe:4fdd:f995:97e5",
}


class Registration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "exit.db")
        self.store = Store(self.path, static={})
        self.addCleanup(self.store.db.close)
        for name, devices in (("ann", 2), ("bob", 1)):
            self.store.db.execute(
                "INSERT INTO users (name, token, max_devices) VALUES (?, ?, ?)", (name, f"token-{name}", devices)
            )

    def register(self, user, n, now=0):
        _, devices, new = self.store.register(f"token-{user}", key(n), "node", now)
        return devices, new

    def refused(self, code, *args):
        before = self.store.table()
        with self.assertRaises(Refused) as e:
            self.register(*args)
        self.assertEqual(e.exception.code, code)
        self.assertEqual(self.store.table(), before)

    def test_limit(self):
        self.assertEqual(self.register("ann", 1), (1, True))
        self.assertEqual(self.register("ann", 2), (2, True))
        self.assertEqual(self.register("ann", 1), (2, False))
        self.refused("device_limit", "ann", 3)
        self.assertEqual(self.register("bob", 3), (1, True))
        self.assertEqual(self.store.table(), {key(n): [f"100.64.0.{n}/32"] for n in (1, 2, 3)})

    def test_idle_device_gives_its_place(self):
        self.register("ann", 1, now=0)
        self.register("ann", 2, now=100)
        self.refused("device_limit", "ann", 3, IDLE)
        self.assertEqual(self.register("ann", 3, IDLE + 1), (2, True))
        self.assertEqual(set(self.store.table()), {key(2), key(3)})

    def test_lowered_limit(self):
        self.register("ann", 1, now=0)
        self.register("ann", 2, now=IDLE)
        self.store.db.execute("UPDATE users SET max_devices = 1 WHERE name = 'ann'")
        # The devices stay and are renewed; a new one needs two places
        self.assertEqual(self.register("ann", 2, IDLE), (2, False))
        self.refused("device_limit", "ann", 3, IDLE + 1)
        self.assertEqual(self.register("ann", 3, 2 * IDLE + 1), (1, True))

    def test_unknown_and_disabled(self):
        self.refused("unknown_link", "nobody", 1)
        self.register("ann", 1)
        self.store.db.execute("UPDATE users SET enabled = 0 WHERE name = 'ann'")
        self.assertEqual(self.store.table(), {})
        self.refused("disabled", "ann", 1)
        self.store.db.execute("UPDATE users SET enabled = 1 WHERE name = 'ann'")
        self.assertEqual(set(self.store.table()), {key(1)})

    def test_replaced_link_keeps_the_devices(self):
        self.register("ann", 1)
        self.store.db.execute("UPDATE users SET token = 'new' WHERE name = 'ann'")
        self.assertEqual(self.register("ann", 1), (1, False))
        self.refused("unknown_link", "ann", 2)

    def test_device_moves_to_another_user(self):
        self.register("ann", 1)
        self.assertEqual(self.register("bob", 1), (1, True))
        self.assertEqual(self.register("ann", 2), (1, True))
        self.refused("device_limit", "bob", 2)

    def test_same_address(self):
        self.register("ann", 1)
        self.refused("address_taken", "ann", 1 + (1 << 22))

    def test_static_users(self):
        static = {node_ipv4(key(1)): key(1)}
        self.register("ann", 1 + (1 << 22))
        store = Store(self.path, static=static)
        self.addCleanup(store.db.close)
        self.assertEqual(store.table(), {key(1): ["100.64.0.1/32"]})
        with self.assertRaises(Refused):
            store.register("token-ann", key(1 + (2 << 22)), "")

    def test_deleted_user(self):
        self.register("ann", 1)
        self.store.db.execute("DELETE FROM users WHERE name = 'ann'")
        self.assertEqual(self.store.table(), {})


class Body(unittest.TestCase):
    def read(self, data, **headers):
        async def run():
            reader = asyncio.StreamReader()
            reader.feed_data(data)
            reader.feed_eof()
            return await read_body(reader, {k.replace("_", "-"): v for k, v in headers.items()})

        return asyncio.run(run())

    def test_length(self):
        self.assertEqual(self.read(b'{"a":1}rest', content_length="7"), b'{"a":1}')

    def test_chunked(self):
        # What uclient-fetch of OpenWrt 25.12 sends
        self.assertEqual(self.read(b'1D\r\n{"token":"t","name":"node-x"}\r\n0\r\n\r\n', transfer_encoding="chunked"),
                         b'{"token":"t","name":"node-x"}')
        self.assertEqual(self.read(b"2\r\nab\r\n1;x=y\r\nc\r\n0\r\n\r\n", transfer_encoding="chunked"), b"abc")

    def test_bad(self):
        for data, headers in (
            (b"", {}),
            (b"", {"content_length": "-1"}),
            (b"a" * 5000, {"content_length": "5000"}),
            (b"zz\r\n", {"transfer_encoding": "chunked"}),
            (b"ffffffff\r\n", {"transfer_encoding": "chunked"}),
            ((b"800\r\n" + b"a" * 0x800 + b"\r\n") * 3, {"transfer_encoding": "chunked"}),
        ):
            with self.subTest(headers=headers, data=data[:10]), self.assertRaises(BadRequest):
                self.read(data, **headers)


class Config(unittest.TestCase):
    def test_no_users(self):
        import tomllib

        conf = tomllib.loads(controller.yggdrasil_config("ab" * 64, {}))
        self.assertEqual(conf["tunnel_routing"], {"enable": True, "remote_subnets": {}})
        conf = tomllib.loads(controller.yggdrasil_config("ab" * 64, {key(1): ["100.64.0.1/32"]}))
        self.assertEqual(conf["tunnel_routing"]["remote_subnets"], {key(1): ["100.64.0.1/32"]})


if __name__ == "__main__":
    unittest.main()
