"""Yakishi Terminal Chat — background service (core).

Holds the relay connection (WebSocket over TLS), encrypts and decrypts messages,
keeps the encrypted history and shows a notification when a message arrives
while no chat window is open on that room.
"""
import base64
import contextlib
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import secrets
import socket
import sqlite3
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape as xml_escape
import zlib

from cryptography.fernet import Fernet, InvalidToken
from websockets.sync.client import connect


def _default_app_dir():
    return os.environ.get('YAKISHI_APP_DIR') or os.path.join(
        os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'),
        'Yakishi',
        'Terminal_Chat',
    )


APP_DIR = _default_app_dir()
CONFIG_PATH = os.path.join(APP_DIR, 'config.json')
CONTACTS_PATH = os.path.join(APP_DIR, 'contacts.dat')
DB_PATH = os.path.join(APP_DIR, 'history.db')
TOKEN_PATH = os.path.join(APP_DIR, 'ipc.token')
LOG_PATH = os.path.join(APP_DIR, 'core.log')

DEFAULT_RELAY_URL = 'wss://terminal-chat-t08h.onrender.com'
RELAY_URL = os.environ.get('YAKISHI_RELAY', DEFAULT_RELAY_URL)
IPC_HOST = '127.0.0.1'                    # Güvenlik: sadece bu bilgisayara açık
IPC_PORT = int(os.environ.get('YAKISHI_IPC_PORT', 65432))
OPEN_TIMEOUT = float(os.environ.get('YAKISHI_OPEN_TIMEOUT', 45))
KEEPALIVE_INTERVAL = float(os.environ.get('YAKISHI_KEEPALIVE_INTERVAL', 300))
NO_PROXY = os.environ.get('YAKISHI_NO_PROXY', '').strip().lower() in ('1', 'true', 'yes')

KDF_SALT = b'yakishi-terminal-chat/v2'
MESSAGE_TTL = 10 * 60                     # 10 dakikadan eski paketler reddedilir (tekrar oynatma koruması)
HISTORY_LIMIT = 100
MAX_TEXT = 2000
MAX_LINE = 64 * 1024
COLORS = {"RED", "GREEN", "YELLOW", "BLUE", "CYAN", "MAGENTA", "WHITE"}

# Terminal kaçış kodları, kontrol karakterleri ve yön değiştiren Unicode karakterleri
_UNSAFE = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b\[[0-9;?]*[ -/]*[@-~]|[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')


def clean(value, limit=MAX_TEXT):
    if not isinstance(value, str):
        return ''
    return _UNSAFE.sub('', value).strip()[:limit]


TOAST_APP_ID = 'Yakishi.TerminalChat'
PS_FALLBACK_APP_ID = r'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'


def relay_http_url(ws_url):
    parsed = urllib.parse.urlsplit(ws_url)
    scheme = 'https' if parsed.scheme == 'wss' else 'http'
    path = parsed.path or '/'
    return urllib.parse.urlunsplit((scheme, parsed.netloc, path, parsed.query, ''))


def _png_chunk(tag, data):
    chunk = tag + data
    return struct.pack('>I', len(data)) + chunk + struct.pack('>I', zlib.crc32(chunk) & 0xFFFFFFFF)


def _ensure_app_icon(icon_path):
    """Creates a crisp 96x96 PNG terminal badge icon if missing, using stdlib only."""
    if os.path.exists(icon_path):
        return icon_path
    size = 96
    radius = 18
    border = 4

    def _in_rounded_rect(px, py, box_size, r):
        if px < 0 or py < 0 or px >= box_size or py >= box_size:
            return False
        if px < r and py < r:
            return (px - r) ** 2 + (py - r) ** 2 <= r * r
        if px >= box_size - r and py < r:
            return (px - (box_size - 1 - r)) ** 2 + (py - r) ** 2 <= r * r
        if px < r and py >= box_size - r:
            return (px - r) ** 2 + (py - (box_size - 1 - r)) ** 2 <= r * r
        if px >= box_size - r and py >= box_size - r:
            return (px - (box_size - 1 - r)) ** 2 + (py - (box_size - 1 - r)) ** 2 <= r * r
        return True

    def _in_prompt_glyph(px, py):
        # ">" chevron on left
        if 24 <= px <= 46 and 28 <= py <= 64:
            dy = abs(py - 46)
            target_x = 44 - dy
            if abs(px - target_x) <= 3:
                return (52, 211, 153, 255)
        # "_" cursor bar on right
        if 50 <= px <= 72 and 58 <= py <= 64:
            return (236, 253, 245, 255)
        return None

    inner_size = size - 2 * border
    inner_radius = max(1, radius - border)
    rows = []
    for y in range(size):
        row = bytearray([0])  # filter type 0
        for x in range(size):
            if not _in_rounded_rect(x, y, size, radius):
                row.extend((0, 0, 0, 0))
            elif not _in_rounded_rect(x - border, y - border, inner_size, inner_radius):
                row.extend((16, 185, 129, 255))
            else:
                glyph = _in_prompt_glyph(x, y)
                row.extend(glyph if glyph else (15, 23, 42, 255))
        rows.append(bytes(row))

    raw_data = b"".join(rows)
    ihdr = struct.pack('>IIBBBBB', size, size, 8, 6, 0, 0, 0)
    png_bytes = (
        b'\x89PNG\r\n\x1a\n'
        + _png_chunk(b'IHDR', ihdr)
        + _png_chunk(b'IDAT', zlib.compress(raw_data, level=6))
        + _png_chunk(b'IEND', b'')
    )
    os.makedirs(os.path.dirname(icon_path), exist_ok=True)
    tmp_path = icon_path + '.tmp'
    with open(tmp_path, 'wb') as f:
        f.write(png_bytes)
    os.replace(tmp_path, icon_path)
    return icon_path


def _build_toast_xml(title, body, footer, icon_path=None, sound_enabled=True, protocol_enabled=True):
    safe_title = xml_escape(title or "Yakishi Chat")
    safe_body = xml_escape(body or "")
    safe_footer = xml_escape(footer or "")

    image_xml = ""
    if icon_path and os.path.exists(icon_path):
        uri = "file:///" + icon_path.replace("\\", "/").lstrip("/")
        image_xml = f'<image placement="appLogoOverride" hint-crop="circle" src="{xml_escape(uri)}"/>'

    launch_attr = ' launch="yakishi://open" activationType="protocol"' if protocol_enabled else ""
    actions_xml = (
        '<actions><action content="Sohbeti Aç" activationType="protocol" arguments="yakishi://open"/></actions>'
        if protocol_enabled
        else ""
    )
    audio_xml = (
        '<audio src="ms-winsoundevent:Notification.IM"/>'
        if sound_enabled
        else '<audio silent="true"/>'
    )

    return (
        f'<toast{launch_attr} duration="short">'
        f'<visual><binding template="ToastGeneric">'
        f'<text>{safe_title}</text>'
        f'<text>{safe_body}</text>'
        f'<text placement="attribution">{safe_footer}</text>'
        f'{image_xml}'
        f'</binding></visual>'
        f'{actions_xml}'
        f'{audio_xml}'
        f'</toast>'
    )


def derive_session(password):
    """Yavaş ve tuzlu bir anahtar türetme (scrypt) ile şifreleme anahtarı ve oda kimliği üretir.

    Oda kimliği de aynı yavaş türetmeden geldiği için, röleyi izleyen biri parolayı
    hızlıca deneme yanılma ile bulamaz.
    """
    raw = hashlib.scrypt(
        password.encode('utf-8'),
        salt=KDF_SALT,
        n=2 ** 15,
        r=8,
        p=1,
        dklen=64,
        maxmem=64 * 1024 * 1024,
    )
    cipher = Fernet(base64.urlsafe_b64encode(raw[:32]))
    room_id = hashlib.sha256(b'room-id' + raw[32:]).hexdigest()
    return cipher, room_id


def _dpapi_unprotect(data):
    """Decrypts DPAPI-protected bytes on Windows; returns None on failure or non-Windows."""
    if os.name != 'nt':
        return None
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = Blob()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0x01, ctypes.byref(blob_out)
    ):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


class YakishiCore:
    def __init__(self, app_dir=None, relay_url=None, ipc_port=None, keepalive_interval=None, register_os_integration=None):
        self.app_dir = app_dir or _default_app_dir()
        self.config_path = os.path.join(self.app_dir, 'config.json')
        self.contacts_path = os.path.join(self.app_dir, 'contacts.dat')
        self.db_path = os.path.join(self.app_dir, 'history.db')
        self.token_path = os.path.join(self.app_dir, 'ipc.token')
        self.log_path = os.path.join(self.app_dir, 'core.log')
        self.icon_path = os.path.join(self.app_dir, 'icon.png')

        self._explicit_relay_url = relay_url
        self._env_relay_url = os.environ.get('YAKISHI_RELAY')
        self.ipc_port = int(ipc_port if ipc_port is not None else os.environ.get('YAKISHI_IPC_PORT', IPC_PORT))
        self.keepalive_interval = float(keepalive_interval if keepalive_interval is not None else KEEPALIVE_INTERVAL)
        if register_os_integration is None:
            self.register_os_integration = (app_dir is None and os.name == 'nt' and not os.environ.get('YAKISHI_APP_DIR'))
        else:
            self.register_os_integration = bool(register_os_integration)

        os.makedirs(self.app_dir, exist_ok=True)
        self.logger, self._log_handler = self._setup_logger()

        self.state_lock = threading.Lock()
        self._session_cache = {}          # password -> (cipher, room_hash)
        self.rooms_map = {}               # room_hash -> (cipher, label)
        self.active_room = None
        self.room_peers = {}              # room_hash -> peer count
        self.relay_connected = False
        self.relay_error = None
        self.relay_version = None
        self._outdated_warned = False

        cfg = self.load_config_dict()
        self.notifications_enabled = cfg['notifications']
        self.notification_preview = cfg['notification_preview']
        self.notification_sound = cfg['notification_sound']
        self.relay_url = self._resolve_relay_url(cfg.get('relay_url'))

        self.cli_conn = None
        self.cli_lock = threading.Lock()
        self.ws = None
        self.ws_lock = threading.Lock()
        self.db_lock = threading.Lock()
        self.notify_lock = threading.Lock()
        self.reconnect_event = threading.Event()
        self._keepalive_stop = threading.Event()
        self.ipc_server = None
        self.running = True
        self.ipc_token = secrets.token_hex(32)
        self._has_unique_idx = False
        self._last_skew_warn = 0.0
        self._toast_app_id = PS_FALLBACK_APP_ID
        self._protocol_registered = False
        self.init_db()
        if self.register_os_integration:
            self._ensure_toast_registration()

    def _setup_logger(self):
        logger = logging.getLogger(f"yakishi.core.{id(self)}")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = RotatingFileHandler(self.log_path, maxBytes=512 * 1024, backupCount=2, encoding='utf-8')
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        logger.addHandler(handler)
        return logger, handler

    def _close_logger(self):
        if self._log_handler:
            try:
                self.logger.removeHandler(self._log_handler)
                self._log_handler.close()
            except Exception:
                pass
            self._log_handler = None

    # ---------------------------------------------------------------- storage
    def _resolve_relay_url(self, cfg_relay=None):
        if self._explicit_relay_url:
            return self._explicit_relay_url
        if self._env_relay_url:
            return self._env_relay_url
        if isinstance(cfg_relay, str) and cfg_relay.startswith(('ws://', 'wss://')):
            return cfg_relay.strip()
        return DEFAULT_RELAY_URL

    def load_config_dict(self):
        try:
            with open(self.config_path, 'r', encoding='utf-8') as f:
                cfg = json.load(f)
            if not isinstance(cfg, dict):
                cfg = {}
        except Exception:
            cfg = {}
        name = clean(cfg.get('username'), 20) or 'Anonim'
        color = cfg.get('color') if cfg.get('color') in COLORS else 'GREEN'
        notifications = cfg.get('notifications')
        if not isinstance(notifications, bool):
            notifications = True
        notification_preview = cfg.get('notification_preview')
        if not isinstance(notification_preview, bool):
            notification_preview = True
        notification_sound = cfg.get('notification_sound')
        if not isinstance(notification_sound, bool):
            notification_sound = True
        relay_cfg = cfg.get('relay_url')
        if not (isinstance(relay_cfg, str) and relay_cfg.startswith(('ws://', 'wss://'))):
            relay_cfg = None
        return {
            'username': name,
            'color': color,
            'notifications': notifications,
            'notification_preview': notification_preview,
            'notification_sound': notification_sound,
            'relay_url': relay_cfg,
        }

    def load_config(self):
        cfg = self.load_config_dict()
        return cfg['username'], cfg['color']

    def db(self):
        return sqlite3.connect(self.db_path, timeout=10)

    def init_db(self):
        with self.db_lock:
            with contextlib.closing(self.db()) as conn:
                with conn:
                    conn.execute(
                        '''CREATE TABLE IF NOT EXISTS messages
                           (id INTEGER PRIMARY KEY AUTOINCREMENT, room_hash TEXT, sender TEXT,
                            content TEXT, timestamp DATETIME DEFAULT CURRENT_TIMESTAMP)'''
                    )
                    try:
                        conn.execute(
                            'CREATE UNIQUE INDEX IF NOT EXISTS ux_messages ON messages(room_hash, content)'
                        )
                        self._has_unique_idx = True
                    except sqlite3.DatabaseError as exc:
                        self._has_unique_idx = False
                        self.logger.warning("Unique index oluşturulamadı, yedek tekrar kontrolü aktif: %s", exc)

    def store(self, room_hash, token):
        """Şifreli paketi geçmişe yazar. Aynı paket daha önce görüldüyse False döner."""
        with self.db_lock:
            with contextlib.closing(self.db()) as conn:
                with conn:
                    if self._has_unique_idx:
                        cur = conn.execute(
                            'INSERT OR IGNORE INTO messages (room_hash, sender, content) VALUES (?, ?, ?)',
                            (room_hash, '', token),
                        )
                        return cur.rowcount > 0
                    seen = conn.execute(
                        'SELECT 1 FROM messages WHERE room_hash = ? AND content = ?',
                        (room_hash, token),
                    ).fetchone()
                    if seen:
                        return False
                    conn.execute(
                        'INSERT INTO messages (room_hash, sender, content) VALUES (?, ?, ?)',
                        (room_hash, '', token),
                    )
                    return True

    def history(self, room_hash, cipher, limit=HISTORY_LIMIT):
        with self.db_lock:
            with contextlib.closing(self.db()) as conn:
                rows = conn.execute(
                    'SELECT content FROM messages WHERE room_hash = ? ORDER BY id DESC LIMIT ?',
                    (room_hash, int(limit)),
                ).fetchall()
        items = []
        for (token,) in reversed(rows):
            body, _ = self.open_token(cipher, token, ttl=None)
            if body:
                items.append(body)
        return items

    def _get_session(self, password):
        with self.state_lock:
            cached = self._session_cache.get(password)
        if cached:
            return cached
        session = derive_session(password)
        with self.state_lock:
            self._session_cache[password] = session
        return session

    def _load_saved_contacts(self):
        if not os.path.exists(self.contacts_path):
            return {}
        try:
            with open(self.contacts_path, 'rb') as f:
                raw = _dpapi_unprotect(f.read())
            if raw is None:
                return {}
            data = json.loads(raw.decode('utf-8'))
            if isinstance(data, dict):
                return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str) and v}
        except Exception as exc:
            self.logger.warning("Kayıtlı rehber arka planda yüklenemedi: %s", exc)
        return {}

    def sync_saved_contacts(self):
        contacts = self._load_saved_contacts()
        if not contacts:
            return
        new_map = {}
        for label, password in contacts.items():
            cipher, room_hash = self._get_session(password)
            new_map[room_hash] = (cipher, clean(label, 40) or 'Sohbet')
        with self.state_lock:
            # Keep active_room if it wasn't saved (e.g., direct/ephemeral auth)
            if self.active_room and self.active_room in self.rooms_map and self.active_room not in new_map:
                new_map[self.active_room] = self.rooms_map[self.active_room]
            self.rooms_map = new_map
        self.subscribe_all_rooms()

    # ---------------------------------------------------------------- crypto
    def seal(self, cipher, text):
        name, color = self.load_config()
        body = {"sender": name, "color": color, "text": clean(text, MAX_TEXT), "n": secrets.token_hex(8)}
        return cipher.encrypt(json.dumps(body).encode('utf-8')).decode('ascii')

    def open_token(self, cipher, token, ttl=MESSAGE_TTL):
        token_bytes = token.encode('ascii', errors='ignore')
        try:
            data = cipher.decrypt(token_bytes, ttl=ttl)
            body = json.loads(data.decode('utf-8'))
            err = None
        except InvalidToken:
            if ttl is not None:
                try:
                    cipher.decrypt(token_bytes, ttl=None)
                    msg_ts = cipher.extract_timestamp(token_bytes)
                    if msg_ts - time.time() > 60:
                        return None, "clock_skew"
                    return None, "expired"
                except Exception:
                    pass
            return None, "invalid"
        except (ValueError, UnicodeError, AttributeError):
            return None, "invalid"

        if not isinstance(body, dict):
            return None, "invalid"
        text = clean(body.get('text'), MAX_TEXT)
        if not text:
            return None, "invalid"
        color = body.get('color') if body.get('color') in COLORS else 'WHITE'
        try:
            ts = int(cipher.extract_timestamp(token_bytes))
        except Exception:
            ts = int(time.time())
        return {
            "sender": clean(body.get('sender'), 20) or '?',
            "color": color,
            "content": text,
            "ts": ts,
        }, err

    # ---------------------------------------------------------------- notify
    def _ensure_toast_registration(self):
        if os.name != 'nt':
            return
        try:
            _ensure_app_icon(self.icon_path)
        except Exception as exc:
            self.logger.debug("Bildirim ikonu oluşturulamadı: %s", exc)

        try:
            import winreg
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER,
                rf'Software\Classes\AppUserModelId\{TOAST_APP_ID}',
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                winreg.SetValueEx(key, 'DisplayName', 0, winreg.REG_SZ, 'Yakishi Terminal Chat')
                if os.path.exists(self.icon_path):
                    winreg.SetValueEx(key, 'IconUri', 0, winreg.REG_SZ, self.icon_path)
                winreg.SetValueEx(key, 'IconBackgroundColor', 0, winreg.REG_SZ, 'FF0F172A')
            self._toast_app_id = TOAST_APP_ID

            bat_path = os.path.join(self.app_dir, 'TerminalChat.bat')
            if os.path.exists(bat_path):
                launch_cmd = f'cmd.exe /c start "" "{bat_path}"'
            else:
                cli_path = os.path.join(self.app_dir, 'cli.py')
                py_exe = os.path.join(os.path.dirname(os.sys.executable), 'python.exe')
                if not os.path.exists(py_exe):
                    py_exe = os.sys.executable
                launch_cmd = f'cmd.exe /c start "" "{py_exe}" "{cli_path}"'

            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER,
                r'Software\Classes\yakishi',
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                winreg.SetValueEx(key, '', 0, winreg.REG_SZ, 'URL:Yakishi Terminal Chat')
                winreg.SetValueEx(key, 'URL Protocol', 0, winreg.REG_SZ, '')
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER,
                r'Software\Classes\yakishi\shell\open\command',
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                winreg.SetValueEx(key, '', 0, winreg.REG_SZ, launch_cmd)
            self._protocol_registered = True
        except Exception as exc:
            self.logger.debug("Bildirim AppUserModelId kaydı yapılamadı: %s", exc)
            self._toast_app_id = PS_FALLBACK_APP_ID
            self._protocol_registered = False

    def _send_toast_sync(self, sender, content, room_label=None):
        with self.notify_lock:
            try:
                if not os.path.exists(self.icon_path):
                    _ensure_app_icon(self.icon_path)
                title = (
                    f"{room_label} • {sender}"
                    if room_label and room_label.strip().lower() != sender.strip().lower()
                    else sender
                )
                body = content[:160] if self.notification_preview else "Yeni şifrelenmiş mesaj geldi."
                footer = f"Şifreli sohbet • {time.strftime('%H:%M')}"
                toast_xml = _build_toast_xml(
                    title=title,
                    body=body,
                    footer=footer,
                    icon_path=self.icon_path,
                    sound_enabled=self.notification_sound,
                    protocol_enabled=self._protocol_registered,
                )
                xml_b64 = base64.b64encode(toast_xml.encode('utf-8')).decode('ascii')
                app_id = self._toast_app_id.replace("'", "''")
                ps_script = (
                    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\n"
                    "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null\n"
                    f"$xml = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{xml_b64}'))\n"
                    "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
                    "$doc.LoadXml($xml)\n"
                    "$toast = [Windows.UI.Notifications.ToastNotification]::new($doc)\n"
                    "$toast.Group = 'YakishiChat'\n"
                    f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{app_id}').Show($toast)\n"
                )
                encoded_cmd = base64.b64encode(ps_script.encode('utf-16le')).decode('ascii')
                creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
                subprocess.run(
                    ['powershell.exe', '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-EncodedCommand', encoded_cmd],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    creationflags=creationflags,
                )
            except Exception as exc:
                self.logger.debug("Masaüstü bildirimi gösterilemedi: %s", exc)

    def show_notification(self, sender, content, room_label=None, force=False):
        if os.name != 'nt':
            return
        if not force and (not self.notifications_enabled or not self.register_os_integration):
            return
        if force and not self.register_os_integration:
            return
        threading.Thread(
            target=self._send_toast_sync,
            args=(sender, content, room_label),
            daemon=True,
        ).start()

    # ---------------------------------------------------------------- chat window (IPC)
    def send_to_cli(self, data):
        payload = (json.dumps(data) + "\n").encode('utf-8')
        with self.cli_lock:
            if not self.cli_conn:
                return False
            try:
                self.cli_conn.sendall(payload)
                return True
            except OSError:
                self.cli_conn = None
                return False

    def _status_snapshot(self, just_connected=False):
        with self.state_lock:
            room = self.active_room
            peers = self.room_peers.get(room, 0) if room else None
            return {
                "type": "status",
                "connected": self.relay_connected,
                "just_connected": bool(just_connected),
                "peers": peers,
                "relay_error": self.relay_error,
                "relay_url": self.relay_url,
                "version": self.relay_version,
                "room": room[:8] if room else None,
            }

    def open_ipc(self):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            # Windows: başka bir program aynı portu ele geçiremesin
            server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((IPC_HOST, self.ipc_port))   # ikinci bir core burada hata verip kapanır

        # Belirteci port alındıktan hemen sonra, listen() öncesinde atomik yaz.
        tmp_token = self.token_path + '.tmp'
        with open(tmp_token, 'w', encoding='utf-8') as f:
            f.write(self.ipc_token)
        os.replace(tmp_token, self.token_path)

        server.listen(4)
        self.ipc_server = server
        return server

    def serve_ipc(self, server):
        while self.running:
            try:
                conn, _ = server.accept()
            except OSError:
                break
            threading.Thread(target=self.manage_cli, args=(conn,), daemon=True).start()

    def manage_cli(self, conn):
        buffer = b""
        authed = False
        conn.settimeout(10)                   # tanışma 10 sn içinde olmalı
        try:
            while self.running:
                data = conn.recv(4096)
                if not data:
                    break
                buffer += data
                if len(buffer) > MAX_LINE * 2:
                    break
                while b"\n" in buffer:
                    raw_line, buffer = buffer.split(b"\n", 1)
                    try:
                        line = raw_line.decode('utf-8', errors='replace')
                        packet = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(packet, dict):
                        continue

                    if not authed:
                        token = packet.get("token")
                        if packet.get("type") != "hello" or not isinstance(token, str) \
                                or not secrets.compare_digest(token, self.ipc_token):
                            return
                        authed = True
                        conn.settimeout(None)
                        with self.cli_lock:
                            old_conn = self.cli_conn
                            if old_conn and old_conn is not conn:
                                try:
                                    old_conn.sendall(
                                        (json.dumps({
                                            "type": "system",
                                            "content": "Başka bir terminal penceresi bağlandığı için bu pencere kapatıldı.",
                                        }) + "\n").encode('utf-8')
                                    )
                                except OSError:
                                    pass
                                try:
                                    old_conn.close()
                                except OSError:
                                    pass
                            self.cli_conn = conn
                        snap = self._status_snapshot()
                        self.send_to_cli({
                            "type": "hello_ok",
                            "relay_connected": snap["connected"],
                            "relay_error": snap["relay_error"],
                            "relay_url": snap["relay_url"],
                            "version": snap["version"],
                        })
                        continue

                    kind = packet.get("type")
                    if kind == "auth" and isinstance(packet.get("password"), str):
                        label = clean(packet.get("label") or "", 40) or "Sohbet"
                        cipher, room_hash = self._get_session(packet["password"])
                        with self.state_lock:
                            self.rooms_map[room_hash] = (cipher, label)
                            self.active_room = room_hash
                            is_connected = self.relay_connected
                        if is_connected:
                            self.join_room(room_hash, keep_others=True)
                        else:
                            self.reconnect_event.set()
                        for body in self.history(room_hash, cipher):
                            self.send_to_cli({"type": "history", **body})
                        self.send_to_cli(self._status_snapshot())

                    elif kind == "leave_chat":
                        with self.state_lock:
                            self.active_room = None

                    elif kind == "chat":
                        with self.state_lock:
                            room_hash = self.active_room
                            entry = self.rooms_map.get(room_hash) if room_hash else None
                        if not room_hash or not entry:
                            continue
                        cipher, _ = entry
                        text = clean(packet.get("content"), MAX_TEXT)
                        if not text:
                            continue
                        name, color = self.load_config()
                        body_preview = {"sender": name, "color": color, "content": text, "ts": int(time.time())}
                        token = self.seal(cipher, text)
                        if self.relay_send({"type": "msg", "room": room_hash, "payload": token}):
                            self.store(room_hash, token)
                            self.send_to_cli({"type": "sent", "ok": True, **body_preview})
                        else:
                            self.send_to_cli({
                                "type": "sent",
                                "ok": False,
                                "error": "Sunucu bağlantısı yok, mesaj gönderilemedi.",
                                **body_preview,
                            })

                    elif kind == "reload_contacts":
                        threading.Thread(target=self.sync_saved_contacts, daemon=True).start()

                    elif kind == "reload_config":
                        cfg = self.load_config_dict()
                        self.notifications_enabled = cfg['notifications']
                        self.notification_preview = cfg['notification_preview']
                        self.notification_sound = cfg['notification_sound']
                        new_url = self._resolve_relay_url(cfg.get('relay_url'))
                        url_changed = False
                        with self.state_lock:
                            if new_url != self.relay_url:
                                self.relay_url = new_url
                                self.relay_error = None
                                self.relay_version = None
                                url_changed = True
                        if url_changed:
                            self.logger.info("Röle adresi güncellendi: %s", new_url)
                            with self.ws_lock:
                                if self.ws:
                                    try:
                                        self.ws.close()
                                    except Exception:
                                        pass
                            self.reconnect_event.set()
                        self.send_to_cli(self._status_snapshot())

                    elif kind == "test_notification":
                        self.show_notification(
                            "Yakishi",
                            "Masaüstü bildirimleri bu şekilde görünecek.",
                            room_label="Örnek Sohbet",
                            force=True,
                        )
                        self.send_to_cli({"type": "system", "content": "Örnek masaüstü bildirimi gönderildi."})

                    elif kind == "wake_relay":
                        threading.Thread(target=self._handle_wake_relay, daemon=True).start()

                    elif kind == "status":
                        self.send_to_cli(self._status_snapshot())

                    elif kind == "shutdown":
                        self.send_to_cli({"type": "system", "content": "Core servisi kapatılıyor."})
                        self.stop()
                        return
        except (OSError, socket.timeout):
            pass
        finally:
            with self.cli_lock:
                if self.cli_conn is conn:
                    self.cli_conn = None
            try:
                conn.close()
            except OSError:
                pass

    # ---------------------------------------------------------------- relay
    def wake_relay_http(self, timeout=15):
        http_url = relay_http_url(self.relay_url)
        req = urllib.request.Request(http_url, headers={"User-Agent": "YakishiTerminalChat/2.1"})
        bypass_proxy = NO_PROXY or http_url.startswith(("http://127.0.0.1", "http://localhost"))
        try:
            if bypass_proxy:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                resp = opener.open(req, timeout=timeout)
            else:
                resp = urllib.request.urlopen(req, timeout=timeout)
            with resp:
                status = getattr(resp, "status", 200)
                body = resp.read(256).decode("utf-8", errors="ignore").strip()
            self.logger.info("HTTP uyandırma/canlı tutma yanıtı (%s): %s", http_url, status)
            return True, status, body, None
        except urllib.error.HTTPError as exc:
            self.logger.info("HTTP uyandırma yanıtı (%s): HTTP %s", http_url, exc.code)
            return False, exc.code, "", f"HTTP {exc.code}"
        except Exception as exc:
            err_text = f"{type(exc).__name__}: {exc}"
            self.logger.warning("HTTP uyandırma hatası (%s): %s", http_url, err_text)
            return False, None, "", err_text

    def _handle_wake_relay(self):
        with self.state_lock:
            already = self.relay_connected
            ver = self.relay_version
        if already:
            self.send_to_cli({
                "type": "wake_status",
                "state": "connected",
                "message": "Sunucu zaten açık ve bağlı.",
                "version": ver,
            })
            return

        self.send_to_cli({
            "type": "wake_status",
            "state": "waking",
            "message": "Sunucu uyandırılıyor (Render yanıtı bekleniyor)...",
        })
        ok, code, _, err = self.wake_relay_http(timeout=20)
        self.reconnect_event.set()
        if ok:
            msg = "Sunucu HTTP yanıtı verdi, sohbet bağlantısı kuruluyor..."
        elif code:
            msg = f"Sunucu HTTP {code} döndü, WebSocket bağlantısı deneniyor..."
        else:
            msg = f"Sunucuya ulaşılmaya çalışılıyor ({err or 'yanıt bekleniyor'})..."
        self.send_to_cli({
            "type": "wake_status",
            "state": "connecting",
            "http_ok": ok,
            "http_status": code,
            "message": msg,
        })

    def keepalive_loop(self):
        while self.running and not self._keepalive_stop.wait(self.keepalive_interval):
            with self.cli_lock:
                cli_open = self.cli_conn is not None
            if not cli_open:
                continue
            self.wake_relay_http(timeout=15)
            with self.state_lock:
                connected = self.relay_connected
            if not connected:
                self.reconnect_event.set()

    def relay_send(self, packet):
        with self.ws_lock:
            if not self.ws:
                return False
            try:
                self.ws.send(json.dumps(packet))
                return True
            except Exception as exc:
                self.logger.warning("Röle gönderim hatası: %s", exc)
                return False

    def join_room(self, room_hash, keep_others=True):
        if room_hash:
            return self.relay_send({"type": "join", "room": room_hash, "keep_others": keep_others})
        return False

    def subscribe_all_rooms(self):
        with self.state_lock:
            rooms = list(self.rooms_map.keys())
            active = self.active_room
        if rooms:
            self.relay_send({"type": "subscribe", "rooms": rooms})
        if active and active in rooms:
            self.relay_send({"type": "join", "room": active, "keep_others": True})

    def _check_relay_ack(self, ws_ref):
        with self.ws_lock:
            still_same = self.ws is ws_ref
        if not still_same or not self.running:
            return
        with self.state_lock:
            has_ver = self.relay_version is not None
            already_warned = self._outdated_warned
            if not has_ver and not already_warned:
                self._outdated_warned = True
                self.relay_error = "Sunucudan sürüm/oda onayı alınamadı (eski röle sürümü olabilir)."
        if not has_ver and not already_warned:
            self.logger.warning(
                "Röle sunucusundan (%s) 4 saniye içinde ping/oda onayı gelmedi; sunucu eski olabilir.",
                self.relay_url,
            )
            self.send_to_cli({
                "type": "system",
                "content": "Uyarı: Röle sunucusundan onay alınamıyor; sunucuda eski sürüm çalışıyor olabilir.",
            })
            self.send_to_cli(self._status_snapshot())

    def on_packet(self, raw):
        if not isinstance(raw, str) or len(raw) > MAX_LINE:
            return
        try:
            packet = json.loads(raw)
        except ValueError:
            return
        if not isinstance(packet, dict):
            return

        kind = packet.get("type")

        if kind == "pong":
            ver = packet.get("version")
            with self.state_lock:
                self.relay_version = ver if isinstance(ver, str) else "2.1"
                self.relay_error = None
            return

        if kind == "joined":
            room = packet.get("room")
            peers = packet.get("peers")
            ver = packet.get("version")
            send_status = False
            with self.state_lock:
                self.relay_version = ver if isinstance(ver, str) else "2.1"
                self.relay_error = None
                if isinstance(room, str) and isinstance(peers, int):
                    self.room_peers[room] = peers
                send_status = (room == self.active_room)
            if send_status:
                self.send_to_cli(self._status_snapshot())
            return

        if kind == "subscribed":
            rooms_info = packet.get("rooms")
            ver = packet.get("version")
            send_status = False
            with self.state_lock:
                self.relay_version = ver if isinstance(ver, str) else "2.1"
                self.relay_error = None
                if isinstance(rooms_info, dict):
                    for r_id, count in rooms_info.items():
                        if isinstance(r_id, str) and isinstance(count, int):
                            self.room_peers[r_id] = count
                send_status = self.active_room is not None
            if send_status:
                self.send_to_cli(self._status_snapshot())
            return

        if kind == "presence":
            room = packet.get("room")
            peers = packet.get("peers")
            send_status = False
            with self.state_lock:
                if isinstance(room, str) and isinstance(peers, int):
                    self.room_peers[room] = peers
                send_status = (room == self.active_room)
            if send_status:
                self.send_to_cli(self._status_snapshot())
            return

        if kind == "error":
            msg = clean(packet.get("message") or "Sunucu hatası", 120)
            self.logger.warning("Röle hata paketi: %s", msg)
            self.send_to_cli({"type": "system", "content": f"Sunucu uyarısı: {msg}"})
            return

        if kind != "msg":
            return

        token = packet.get("payload")
        if not isinstance(token, str):
            return

        pkt_room = packet.get("room")
        with self.state_lock:
            candidates = []
            if isinstance(pkt_room, str) and pkt_room in self.rooms_map:
                cipher, label = self.rooms_map[pkt_room]
                candidates.append((pkt_room, cipher, label))
            else:
                if self.active_room and self.active_room in self.rooms_map:
                    c, lbl = self.rooms_map[self.active_room]
                    candidates.append((self.active_room, c, lbl))
                for r_id, (c, lbl) in self.rooms_map.items():
                    if r_id != self.active_room:
                        candidates.append((r_id, c, lbl))

        matched_room = None
        matched_label = None
        body = None
        saw_skew = False

        for r_id, cipher, label in candidates:
            parsed, err = self.open_token(cipher, token)
            if parsed:
                matched_room = r_id
                matched_label = label
                body = parsed
                break
            if err == "clock_skew":
                saw_skew = True

        if not body:
            if saw_skew and (time.monotonic() - self._last_skew_warn > 15):
                self._last_skew_warn = time.monotonic()
                self.logger.warning("Saat farkı (>60 sn) nedeniyle gelen şifreli paket reddedildi.")
                self.send_to_cli({
                    "type": "system",
                    "content": "Saat farkı uyarısı: Karşı bilgisayarla sistem saati 60 sn'den fazla farklı olduğu için mesaj reddedildi.",
                })
            return

        if not self.store(matched_room, token):   # store False → daha önce görülmüş (tekrar)
            return

        with self.state_lock:
            viewing_room = (self.active_room == matched_room)

        if viewing_room and self.send_to_cli({"type": "chat", **body}):
            return

        self.show_notification(body['sender'], body['content'], room_label=matched_label)

    def handle_remote(self):
        delay = 2
        while self.running:
            ws_ref = None
            ack_timer = None
            try:
                connect_kwargs = {
                    "open_timeout": OPEN_TIMEOUT,
                    "ping_interval": 25,
                    "ping_timeout": 20,
                    "max_size": MAX_LINE,
                }
                if NO_PROXY or self.relay_url.startswith(("ws://127.0.0.1", "ws://localhost")):
                    connect_kwargs["proxy"] = None

                with connect(self.relay_url, **connect_kwargs) as ws:
                    ws_ref = ws
                    with self.ws_lock:
                        self.ws = ws
                    with self.state_lock:
                        self.relay_connected = True
                        self.relay_error = None
                        self.relay_version = None
                        self._outdated_warned = False
                    delay = 2
                    self.logger.info("Röleye bağlanıldı: %s", self.relay_url)
                    self.relay_send({"type": "ping"})
                    self.subscribe_all_rooms()
                    self.send_to_cli(self._status_snapshot(just_connected=True))

                    ack_timer = threading.Timer(4.0, self._check_relay_ack, args=(ws_ref,))
                    ack_timer.daemon = True
                    ack_timer.start()

                    for raw in ws:
                        if not self.running:
                            break
                        self.on_packet(raw)
            except Exception as exc:
                if self.running:
                    err_text = f"{type(exc).__name__}: {exc}"
                    self.logger.warning("Röle bağlantısı koptu/kurulamadı (%s): %s", self.relay_url, err_text)
                    with self.state_lock:
                        self.relay_error = err_text
            finally:
                if ack_timer:
                    ack_timer.cancel()
                with self.ws_lock:
                    self.ws = None
                with self.state_lock:
                    was_connected = self.relay_connected
                    self.relay_connected = False
                    self.room_peers.clear()
                if was_connected or self.relay_error:
                    self.send_to_cli(self._status_snapshot())

            if not self.running:
                break
            with self.cli_lock:
                cli_open = self.cli_conn is not None
            wait_delay = min(delay, 5) if cli_open else delay
            self.reconnect_event.wait(wait_delay)
            self.reconnect_event.clear()
            max_delay = 5 if cli_open else 60
            delay = min(delay * 2, max_delay)    # TerminalChat açıkken hızlı, kapalıyken giderek seyrek dene

    def stop(self):
        self.running = False
        self._keepalive_stop.set()
        self.reconnect_event.set()
        with self.ws_lock:
            if self.ws:
                try:
                    self.ws.close()
                except Exception:
                    pass
                self.ws = None
        if self.ipc_server:
            try:
                self.ipc_server.close()
            except OSError:
                pass
            self.ipc_server = None
        with self.cli_lock:
            if self.cli_conn:
                try:
                    self.cli_conn.close()
                except OSError:
                    pass
                self.cli_conn = None
        self._close_logger()

    def start(self):
        server = self.open_ipc()
        self.logger.info("YakishiCore başlatıldı (IPC=%s:%d, relay=%s)", IPC_HOST, self.ipc_port, self.relay_url)
        threading.Thread(target=self.sync_saved_contacts, daemon=True).start()
        threading.Thread(target=self.handle_remote, daemon=True).start()
        threading.Thread(target=self.keepalive_loop, daemon=True).start()
        try:
            self.serve_ipc(server)
        finally:
            self.stop()


if __name__ == "__main__":
    try:
        YakishiCore().start()
    except Exception:
        os.makedirs(APP_DIR, exist_ok=True)
        import traceback
        try:
            with open(LOG_PATH, 'a', encoding='utf-8') as f:
                f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] [FATAL] Core başlatılamadı:\n")
                traceback.print_exc(file=f)
        except Exception:
            pass
        raise
