"""End-to-end and unit tests for Yakishi Terminal Chat."""
import ast
import asyncio
import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect as ws_connect

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLIENT_DIR = os.path.join(ROOT_DIR, "client")
for p in (ROOT_DIR, CLIENT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import core  # noqa: E402
import server  # noqa: E402


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RelayHarness:
    """Runs server.py on an ephemeral localhost port inside a background thread."""

    def __init__(self):
        self.port = _free_port()
        self.state = server.RelayState()
        self.loop = None
        self.ws_server = None
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        asyncio.run(self._serve())

    async def _serve(self):
        self.loop = asyncio.get_running_loop()
        self.ws_server = await server.create_server("127.0.0.1", self.port, state=self.state)
        self.ready.set()
        try:
            await self.ws_server.serve_forever()
        except asyncio.CancelledError:
            pass

    def start(self):
        self.thread.start()
        if not self.ready.wait(timeout=5):
            raise RuntimeError("Relay test server did not start in time")
        return f"ws://127.0.0.1:{self.port}"

    def stop(self):
        if self.loop and self.ws_server:
            def _close():
                self.ws_server.close()
                for task in asyncio.all_tasks(self.loop):
                    task.cancel()

            self.loop.call_soon_threadsafe(_close)
            self.thread.join(timeout=3)


class MockIPCClient:
    """Minimal authenticated IPC client simulating cli.py against a YakishiCore instance."""

    def __init__(self, port, token_path):
        self.port = port
        self.token_path = token_path
        self.sock = None
        self._buf = b""
        self.packets = []
        self._cond = threading.Condition()
        self._running = True
        self._thread = None

    def connect(self, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if os.path.exists(self.token_path):
                try:
                    with open(self.token_path, "r", encoding="utf-8") as f:
                        token = f.read().strip()
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.connect(("127.0.0.1", self.port))
                    sock.sendall((json.dumps({"type": "hello", "token": token}) + "\n").encode("utf-8"))
                    self.sock = sock
                    self._thread = threading.Thread(target=self._reader, daemon=True)
                    self._thread.start()
                    hello_ok = self.wait_for(lambda p: p.get("type") == "hello_ok", timeout=3.0)
                    if hello_ok:
                        return hello_ok
                except OSError:
                    pass
            time.sleep(0.05)
        raise TimeoutError("Could not connect to YakishiCore IPC")

    def _reader(self):
        while self._running:
            try:
                chunk = self.sock.recv(4096)
                if not chunk:
                    break
                self._buf += chunk
                while b"\n" in self._buf:
                    raw_line, self._buf = self._buf.split(b"\n", 1)
                    pkt = json.loads(raw_line.decode("utf-8"))
                    with self._cond:
                        self.packets.append(pkt)
                        self._cond.notify_all()
            except Exception:
                break

    def send(self, packet):
        self.sock.sendall((json.dumps(packet) + "\n").encode("utf-8"))

    def wait_for(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                for idx, pkt in enumerate(self.packets):
                    if predicate(pkt):
                        return self.packets.pop(idx)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=remaining)

    def close(self):
        self._running = False
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        if self._thread:
            self._thread.join(timeout=2)


class TestTerminalChatE2E(unittest.TestCase):
    def setUp(self):
        self.relay = RelayHarness()
        self.relay_url = self.relay.start()
        self.tmp_dirs = []
        self.cores = []
        self.clients = []

    def tearDown(self):
        for cli in self.clients:
            cli.close()
        for c in self.cores:
            c.stop()
        self.relay.stop()
        for td in self.tmp_dirs:
            td.cleanup()

    def _spawn_core(self, username="User", relay_url=None, keepalive_interval=None, use_explicit_relay=True):
        td = tempfile.TemporaryDirectory()
        self.tmp_dirs.append(td)
        with open(os.path.join(td.name, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"username": username, "color": "CYAN", "notifications": False}, f)
        port = _free_port()
        target_relay = self.relay_url if (relay_url is None and use_explicit_relay) else relay_url
        instance = core.YakishiCore(
            app_dir=td.name,
            relay_url=target_relay,
            ipc_port=port,
            keepalive_interval=keepalive_interval,
        )
        self.cores.append(instance)
        t = threading.Thread(target=instance.start, daemon=True)
        t.start()
        cli = MockIPCClient(port, instance.token_path)
        self.clients.append(cli)
        ack = cli.connect()
        return instance, cli, t, ack

    def test_setup_does_not_import_colorama_at_top_level(self):
        setup_path = os.path.join(CLIENT_DIR, "setup.py")
        with open(setup_path, "r", encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename=setup_path)
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name, "colorama")
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual(node.module, "colorama")

    def test_relay_health_check_max_size_and_room_regex(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.relay.port, timeout=3)
        conn.request("GET", "/")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertIn("Yakishi Relay Alive", body)

        # ROOM_ID must reject trailing newline
        self.assertIsNone(server.ROOM_ID.match("a" * 64 + "\n"))
        self.assertIsNotNone(server.ROOM_ID.match("a" * 64))

        # Oversized frame (> 64 KB) must be rejected with 1009
        with ws_connect(self.relay_url, proxy=None) as ws:
            ws.send("x" * (70 * 1024))
            with self.assertRaises(ConnectionClosed) as ctx:
                ws.recv(timeout=3)
            self.assertEqual(ctx.exception.code, 1009)

    def test_two_clients_bidirectional_presence_history_and_dedup(self):
        core_a, cli_a, _, _ = self._spawn_core("Alice")
        core_b, cli_b, _, _ = self._spawn_core("Bob")

        # Wait until both cores establish WebSocket connection to local relay
        cli_a.wait_for(lambda p: p.get("type") == "status" and p.get("connected"), timeout=5)
        cli_b.wait_for(lambda p: p.get("type") == "status" and p.get("connected"), timeout=5)

        secret = "super-secret-shared-password-123"
        cli_a.send({"type": "auth", "password": secret, "label": "Bob"})
        status_a0 = cli_a.wait_for(lambda p: p.get("type") == "status" and p.get("peers") == 0, timeout=5)
        self.assertIsNotNone(status_a0)

        cli_b.send({"type": "auth", "password": secret, "label": "Alice"})
        status_b1 = cli_b.wait_for(lambda p: p.get("type") == "status" and p.get("peers") == 1, timeout=5)
        status_a1 = cli_a.wait_for(lambda p: p.get("type") == "status" and p.get("peers") == 1, timeout=5)
        self.assertIsNotNone(status_b1)
        self.assertIsNotNone(status_a1)

        # Alice -> Bob
        cli_a.send({"type": "chat", "content": "Merhaba Bob! Türkçe test: çğıİöşü"})
        sent_a = cli_a.wait_for(lambda p: p.get("type") == "sent" and p.get("ok") is True, timeout=5)
        recv_b = cli_b.wait_for(lambda p: p.get("type") == "chat", timeout=5)
        self.assertIsNotNone(sent_a)
        self.assertIsNotNone(recv_b)
        self.assertEqual(recv_b["sender"], "Alice")
        self.assertEqual(recv_b["content"], "Merhaba Bob! Türkçe test: çğıİöşü")
        self.assertGreater(recv_b.get("ts", 0), 0)

        # Bob -> Alice
        cli_b.send({"type": "chat", "content": "Selam Alice, aldım!"})
        recv_a = cli_a.wait_for(lambda p: p.get("type") == "chat", timeout=5)
        self.assertIsNotNone(recv_a)
        self.assertEqual(recv_a["sender"], "Bob")
        self.assertEqual(recv_a["content"], "Selam Alice, aldım!")

        # History replay on re-auth
        cli_a.send({"type": "auth", "password": secret, "label": "Bob"})
        hist_1 = cli_a.wait_for(lambda p: p.get("type") == "history", timeout=5)
        hist_2 = cli_a.wait_for(lambda p: p.get("type") == "history", timeout=5)
        self.assertIsNotNone(hist_1)
        self.assertIsNotNone(hist_2)
        self.assertEqual({hist_1["sender"], hist_2["sender"]}, {"Alice", "Bob"})

        # Replay deduplication
        cipher, room_hash = core.derive_session(secret)
        dup_token = core_a.seal(cipher, "Tekrar testi")
        self.assertTrue(core_a.store(room_hash, dup_token))
        self.assertFalse(core_a.store(room_hash, dup_token))

    def test_multi_room_background_delivery_and_utf8_ipc_boundary(self):
        core_a, cli_a, _, _ = self._spawn_core("Alice")
        core_b, cli_b, _, _ = self._spawn_core("Bob")
        cli_a.wait_for(lambda p: p.get("type") == "status" and p.get("connected"), timeout=5)
        cli_b.wait_for(lambda p: p.get("type") == "status" and p.get("connected"), timeout=5)

        room1_pw = "room-one-password-123456"
        room2_pw = "room-two-password-123456"

        # Alice registers Room 2 first, then switches active chat to Room 1
        cli_a.send({"type": "auth", "password": room2_pw, "label": "Room2"})
        self.assertIsNotNone(cli_a.wait_for(lambda p: p.get("type") == "status" and p.get("room"), timeout=5))
        cli_a.send({"type": "auth", "password": room1_pw, "label": "Room1"})
        self.assertIsNotNone(cli_a.wait_for(lambda p: p.get("type") == "status" and p.get("room"), timeout=5))

        # Bob joins Room 2 and sends a message while Alice is viewing Room 1
        cli_b.send({"type": "auth", "password": room2_pw, "label": "Room2"})
        self.assertIsNotNone(cli_b.wait_for(lambda p: p.get("type") == "status" and p.get("peers") == 1, timeout=5))

        # Use multi-byte Turkish chars near/beyond 4096-byte boundary across history/IPC
        long_tr = ("çğıİöşü " * 240).strip()[:1900]
        cli_b.send({"type": "chat", "content": long_tr})
        self.assertIsNotNone(cli_b.wait_for(lambda p: p.get("type") == "sent" and p.get("ok"), timeout=5))

        # Alice must store Room 2 message in SQLite even while viewing Room 1
        _, r2_hash = core.derive_session(room2_pw)
        r2_cipher, _ = core.derive_session(room2_pw)
        deadline = time.monotonic() + 5
        stored = []
        while time.monotonic() < deadline:
            stored = core_a.history(r2_hash, r2_cipher)
            if stored:
                break
            time.sleep(0.05)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["content"], long_tr)

        # Verify large UTF-8 history replay over IPC arrives intact
        cli_a.send({"type": "auth", "password": room2_pw, "label": "Room2"})
        hist = cli_a.wait_for(lambda p: p.get("type") == "history", timeout=5)
        self.assertIsNotNone(hist)
        self.assertEqual(hist["content"], long_tr)

    def test_clock_skew_diagnostic_and_clean_shutdown(self):
        core_a, cli_a, thread_a, _ = self._spawn_core("Alice")
        cli_a.wait_for(lambda p: p.get("type") == "status" and p.get("connected"), timeout=5)

        pw = "clock-skew-test-password-123"
        cli_a.send({"type": "auth", "password": pw, "label": "SkewRoom"})
        self.assertIsNotNone(cli_a.wait_for(lambda p: p.get("type") == "status" and p.get("room"), timeout=5))

        cipher, room_hash = core.derive_session(pw)
        future_token = cipher.encrypt_at_time(
            json.dumps({"sender": "Bob", "color": "RED", "text": "Gelecekten selam", "n": "1"}).encode("utf-8"),
            current_time=int(time.time()) + 120,
        ).decode("ascii")

        # Inject directly via relay from a raw WebSocket client
        with ws_connect(self.relay_url, proxy=None) as raw_ws:
            raw_ws.send(json.dumps({"type": "join", "room": room_hash}))
            raw_ws.recv(timeout=3)
            raw_ws.send(json.dumps({"type": "msg", "room": room_hash, "payload": future_token}))

        skew_notice = cli_a.wait_for(
            lambda p: p.get("type") == "system" and "Saat farkı" in p.get("content", ""),
            timeout=5,
        )
        self.assertIsNotNone(skew_notice)

        # Clean IPC shutdown must terminate YakishiCore thread and free its port
        ipc_port = core_a.ipc_port
        cli_a.send({"type": "shutdown"})
        thread_a.join(timeout=4)
        self.assertFalse(thread_a.is_alive())
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", ipc_port))

    def test_wake_relay_http_and_keepalive_loop(self):
        # Test HTTP wake_relay when initially offline, then connecting once relay starts
        offline_port = _free_port()
        offline_url = f"ws://127.0.0.1:{offline_port}"
        core_a, cli_a, _, _ = self._spawn_core("Alice", relay_url=offline_url)
        cli_a.send({"type": "wake_relay"})
        waking = cli_a.wait_for(lambda p: p.get("type") == "wake_status" and p.get("state") == "waking", timeout=4)
        connecting = cli_a.wait_for(lambda p: p.get("type") == "wake_status" and p.get("state") == "connecting", timeout=4)
        self.assertIsNotNone(waking)
        self.assertIsNotNone(connecting)
        self.assertFalse(connecting["http_ok"])

        # Now test live wake_relay_http + keepalive_loop against active RelayHarness
        core_b, cli_b, _, _ = self._spawn_core("Bob", keepalive_interval=0.25)
        cli_b.wait_for(lambda p: p.get("type") == "status" and p.get("connected"), timeout=5)

        calls = []
        orig_wake = core_b.wake_relay_http

        def _spy_wake(timeout=15):
            res = orig_wake(timeout=timeout)
            calls.append(res)
            return res

        core_b.wake_relay_http = _spy_wake
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and len(calls) < 2:
            time.sleep(0.05)

        self.assertGreaterEqual(len(calls), 2)
        self.assertTrue(all(c[0] is True and c[1] == 200 for c in calls))

        # Already-connected wake_relay should report connected immediately
        cli_b.send({"type": "wake_relay"})
        already = cli_b.wait_for(lambda p: p.get("type") == "wake_status" and p.get("state") == "connected", timeout=4)
        self.assertIsNotNone(already)

    def test_reload_config_updates_notifications_and_relay_url(self):
        dead_port = _free_port()
        td = tempfile.TemporaryDirectory()
        self.tmp_dirs.append(td)
        cfg_path = os.path.join(td.name, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump({"username": "Alice", "color": "GREEN", "notifications": True, "relay_url": f"ws://127.0.0.1:{dead_port}"}, f)

        old_env_relay = os.environ.pop("YAKISHI_RELAY", None)
        try:
            port = _free_port()
            instance = core.YakishiCore(app_dir=td.name, relay_url=None, ipc_port=port)
            self.cores.append(instance)
            t = threading.Thread(target=instance.start, daemon=True)
            t.start()
            cli = MockIPCClient(port, instance.token_path)
            self.clients.append(cli)
            cli.connect()

            self.assertTrue(instance.notifications_enabled)
            self.assertTrue(instance.notification_preview)
            self.assertTrue(instance.notification_sound)
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "username": "Alice",
                    "color": "GREEN",
                    "notifications": False,
                    "notification_preview": False,
                    "notification_sound": False,
                    "relay_url": self.relay_url,
                }, f)
            cli.send({"type": "reload_config"})

            connected_status = cli.wait_for(lambda p: p.get("type") == "status" and p.get("connected") is True, timeout=6)
            self.assertIsNotNone(connected_status)
            self.assertFalse(instance.notifications_enabled)
            self.assertFalse(instance.notification_preview)
            self.assertFalse(instance.notification_sound)
            self.assertEqual(instance.relay_url, self.relay_url)
        finally:
            if old_env_relay is not None:
                os.environ["YAKISHI_RELAY"] = old_env_relay

    def test_toast_icon_xml_hicon_and_no_subprocess_in_core(self):
        # Verify core.py never imports subprocess or launches powershell
        core_path = os.path.join(CLIENT_DIR, "core.py")
        with open(core_path, "r", encoding="utf-8") as f:
            core_src = f.read()
        self.assertNotIn("powershell", core_src.lower())
        core_tree = ast.parse(core_src, filename=core_path)
        for node in ast.walk(core_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name, "subprocess")
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual(node.module, "subprocess")

        td = tempfile.TemporaryDirectory()
        self.tmp_dirs.append(td)
        icon_path = os.path.join(td.name, "icon.png")
        core._ensure_app_icon(icon_path)
        self.assertTrue(os.path.exists(icon_path))
        with open(icon_path, "rb") as f:
            png = f.read()
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(len(png), 200)

        xml_rich = core._build_toast_xml(
            title='Oda & <"Arkadaş">',
            body="Merhaba çğıİöşü <script>&test",
            footer="Şifreli sohbet • 14:15",
            icon_path=icon_path,
            sound_enabled=True,
        )
        root = ET.fromstring(xml_rich)
        self.assertEqual(root.attrib.get("duration"), "short")
        self.assertIn("ToastGeneric", xml_rich)
        self.assertIn("appLogoOverride", xml_rich)
        self.assertIn("ms-winsoundevent:Notification.IM", xml_rich)

        xml_silent = core._build_toast_xml(
            title="Emre",
            body="Yeni şifreli mesaj geldi.",
            footer="Şifreli sohbet • 14:16",
            icon_path=None,
            sound_enabled=False,
        )
        ET.fromstring(xml_silent)
        self.assertIn('silent="true"', xml_silent)

        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            hicon = core._create_badge_hicon(64)
            self.assertTrue(bool(hicon))
            user32 = ctypes.windll.user32
            user32.DestroyIcon.argtypes = [wintypes.HICON]
            user32.DestroyIcon.restype = wintypes.BOOL
            self.assertTrue(bool(user32.DestroyIcon(hicon)))

    def test_mutual_version_verification(self):
        # 1. HTTP GET /version returns JSON metadata
        conn = http.client.HTTPConnection("127.0.0.1", self.relay.port, timeout=3)
        conn.request("GET", "/version")
        resp = conn.getresponse()
        ver_info = json.loads(resp.read().decode("utf-8"))
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertEqual(ver_info["server_version"], server.SERVER_VERSION)
        self.assertEqual(ver_info["protocol"], server.PROTOCOL_VERSION)

        # 2. Local YakishiCore (v2.2) <-> local server.py (v2.2) reaches version_status == "verified"
        core_a, cli_a, _, ack = self._spawn_core("Alice")
        self.assertEqual(ack.get("core_version"), core.CLIENT_VERSION)
        if ack.get("version_status") == "verified":
            cli_a.send({"type": "status"})
        verified_status = cli_a.wait_for(
            lambda p: p.get("type") == "status" and p.get("version_status") == "verified",
            timeout=5,
        )
        self.assertIsNotNone(verified_status)
        self.assertEqual(verified_status.get("version"), server.SERVER_VERSION)

        # 3. Server rejects incompatible older client with version_check + close code 4000
        with ws_connect(self.relay_url, proxy=None) as old_ws:
            old_ws.send(json.dumps({
                "type": "verify_version",
                "client_version": "1.0",
                "protocol": server.PROTOCOL_VERSION,
            }))
            reply = json.loads(old_ws.recv(timeout=3))
            self.assertEqual(reply["type"], "version_check")
            self.assertFalse(reply["compatible"])
            with self.assertRaises(ConnectionClosed) as ctx:
                old_ws.recv(timeout=3)
            self.assertIsNotNone(ctx.exception.rcvd)
            self.assertEqual(ctx.exception.rcvd.code, 4000)

        # 4. Client evaluates older server ("2.1") as server_older, and ("1.0") as incompatible
        core_a._evaluate_server_version("2.1", min_client_ver="2.1", protocol=2)
        self.assertEqual(core_a.version_status, "server_older")
        core_a._evaluate_server_version("1.0", min_client_ver="1.0", protocol=2)
        self.assertEqual(core_a.version_status, "incompatible")


if __name__ == "__main__":
    unittest.main()
