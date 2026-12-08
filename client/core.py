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
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape as xml_escape
import zlib

from cryptography.fernet import Fernet, InvalidToken
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

try:
    from winrt.windows.data.xml.dom import XmlDocument as _WinRTXmlDocument
    from winrt.windows.ui.notifications import (
        ToastNotification as _WinRTToastNotification,
        ToastNotificationManager as _WinRTToastManager,
    )
except Exception:                         # PyWinRT yoksa yerel Win32 yedeği kullanılır
    _WinRTXmlDocument = None
    _WinRTToastNotification = None
    _WinRTToastManager = None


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

CLIENT_VERSION = "2.2"
PROTOCOL_VERSION = 2
MIN_SERVER_VERSION = "2.1"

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


def parse_version(value):
    if not isinstance(value, str):
        return None
    text = value.strip().lstrip("vV")
    if not text:
        return None
    nums = []
    for part in text.split("."):
        if not part.isdigit():
            return None
        nums.append(int(part))
    return tuple(nums)


TOAST_APP_ID = 'Yakishi.TerminalChat'


def relay_http_url(ws_url):
    parsed = urllib.parse.urlsplit(ws_url)
    scheme = 'https' if parsed.scheme == 'wss' else 'http'
    path = parsed.path or '/'
    return urllib.parse.urlunsplit((scheme, parsed.netloc, path, parsed.query, ''))


def _png_chunk(tag, data):
    chunk = tag + data
    return struct.pack('>I', len(data)) + chunk + struct.pack('>I', zlib.crc32(chunk) & 0xFFFFFFFF)


def _render_badge_pixels(size=96, bgra=False):
    """Renders rounded emerald-bordered terminal badge pixels ('>_') in RGBA or BGRA."""
    radius = max(4, size * 18 // 96)
    border = max(2, size * 4 // 96)
    inner_size = size - 2 * border
    inner_radius = max(1, radius - border)

    def _in_rect(px, py, box_size, r):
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

    def _pack(rgba):
        if bgra:
            return (rgba[2], rgba[1], rgba[0], rgba[3])
        return rgba

    c_clear = (0, 0, 0, 0)
    c_border = _pack((16, 185, 129, 255))
    c_bg = _pack((15, 23, 42, 255))
    c_prompt = _pack((52, 211, 153, 255))
    c_cursor = _pack((236, 253, 245, 255))

    rows = []
    for y in range(size):
        row = bytearray()
        ny = y * 96 / size
        for x in range(size):
            nx = x * 96 / size
            if not _in_rect(x, y, size, radius):
                row.extend(c_clear)
            elif not _in_rect(x - border, y - border, inner_size, inner_radius):
                row.extend(c_border)
            elif 24 <= nx <= 46 and 28 <= ny <= 64 and abs(nx - (44 - abs(ny - 46))) <= 3.2:
                row.extend(c_prompt)
            elif 50 <= nx <= 72 and 58 <= ny <= 64:
                row.extend(c_cursor)
            else:
                row.extend(c_bg)
        rows.append(bytes(row))
    return rows


def _ensure_app_icon(icon_path):
    """Creates a crisp 96x96 PNG terminal badge icon if missing, using stdlib only."""
    if os.path.exists(icon_path):
        return icon_path
    size = 96
    raw_data = b"".join(b"\x00" + row for row in _render_badge_pixels(size=size, bgra=False))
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


def _create_badge_hicon(size=64):
    """Creates a 64-bit-safe Windows HICON for the Win32 balloon notification fallback."""
    if os.name != 'nt':
        return None
    import ctypes
    from ctypes import wintypes

    class BITMAPV5HEADER(ctypes.Structure):
        _fields_ = [
            ('bV5Size', wintypes.DWORD),
            ('bV5Width', wintypes.LONG),
            ('bV5Height', wintypes.LONG),
            ('bV5Planes', wintypes.WORD),
            ('bV5BitCount', wintypes.WORD),
            ('bV5Compression', wintypes.DWORD),
            ('bV5SizeImage', wintypes.DWORD),
            ('bV5XPelsPerMeter', wintypes.LONG),
            ('bV5YPelsPerMeter', wintypes.LONG),
            ('bV5ClrUsed', wintypes.DWORD),
            ('bV5ClrImportant', wintypes.DWORD),
            ('bV5RedMask', wintypes.DWORD),
            ('bV5GreenMask', wintypes.DWORD),
            ('bV5BlueMask', wintypes.DWORD),
            ('bV5AlphaMask', wintypes.DWORD),
            ('bV5CSType', wintypes.DWORD),
            ('bV5Endpoints', ctypes.c_byte * 36),
            ('bV5GammaRed', wintypes.DWORD),
            ('bV5GammaGreen', wintypes.DWORD),
            ('bV5GammaBlue', wintypes.DWORD),
            ('bV5Intent', wintypes.DWORD),
            ('bV5ProfileData', wintypes.DWORD),
            ('bV5ProfileSize', wintypes.DWORD),
            ('bV5Reserved', wintypes.DWORD),
        ]

    class ICONINFO(ctypes.Structure):
        _fields_ = [
            ('fIcon', wintypes.BOOL),
            ('xHotspot', wintypes.DWORD),
            ('yHotspot', wintypes.DWORD),
            ('hbmMask', wintypes.HBITMAP),
            ('hbmColor', wintypes.HBITMAP),
        ]

    gdi32 = ctypes.windll.gdi32
    user32 = ctypes.windll.user32
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC, ctypes.POINTER(BITMAPV5HEADER), wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT, ctypes.c_void_p]
    gdi32.CreateBitmap.restype = wintypes.HBITMAP
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    user32.CreateIconIndirect.argtypes = [ctypes.POINTER(ICONINFO)]
    user32.CreateIconIndirect.restype = wintypes.HICON

    hdr = BITMAPV5HEADER()
    hdr.bV5Size = ctypes.sizeof(BITMAPV5HEADER)
    hdr.bV5Width = size
    hdr.bV5Height = -size
    hdr.bV5Planes = 1
    hdr.bV5BitCount = 32
    hdr.bV5Compression = 3  # BI_BITFIELDS
    hdr.bV5RedMask = 0x00FF0000
    hdr.bV5GreenMask = 0x0000FF00
    hdr.bV5BlueMask = 0x000000FF
    hdr.bV5AlphaMask = 0xFF000000

    bits = ctypes.c_void_p()
    hdc = user32.GetDC(None)
    hbm_color = gdi32.CreateDIBSection(hdc, ctypes.byref(hdr), 0, ctypes.byref(bits), None, 0)
    user32.ReleaseDC(None, hdc)
    if not hbm_color or not bits.value:
        return None
    hbm_mask = gdi32.CreateBitmap(size, size, 1, 1, None)
    try:
        pixel_bytes = b"".join(_render_badge_pixels(size=size, bgra=True))
        ctypes.memmove(bits.value, pixel_bytes, len(pixel_bytes))
        ii = ICONINFO(True, 0, 0, hbm_mask, hbm_color)
        return user32.CreateIconIndirect(ctypes.byref(ii))
    finally:
        gdi32.DeleteObject(hbm_color)
        if hbm_mask:
            gdi32.DeleteObject(hbm_mask)


def _build_toast_xml(title, body, footer, icon_path=None, sound_enabled=True):
    safe_title = xml_escape(title or "Yakishi Chat")
    safe_body = xml_escape(body or "")
    safe_footer = xml_escape(footer or "")

    image_xml = ""
    if icon_path and os.path.exists(icon_path):
        uri = "file:///" + icon_path.replace("\\", "/").lstrip("/")
        image_xml = f'<image placement="appLogoOverride" hint-crop="circle" src="{xml_escape(uri)}"/>'

    audio_xml = (
        '<audio src="ms-winsoundevent:Notification.IM"/>'
        if sound_enabled
        else '<audio silent="true"/>'
    )

    return (
        '<toast duration="short">'
        '<visual><binding template="ToastGeneric">'
        f'<text>{safe_title}</text>'
        f'<text>{safe_body}</text>'
        f'<text placement="attribution">{safe_footer}</text>'
        f'{image_xml}'
        '</binding></visual>'
        f'{audio_xml}'
        '</toast>'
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
        self.version_status = "pending"
        self.version_message = None
        self._version_blocked = False
        self._mismatch_notified = False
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
        self._toast_app_id = TOAST_APP_ID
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
    def _delete_legacy_protocol_key(self):
        if os.name != 'nt':
            return
        try:
            import winreg
            for subkey in (
                r'Software\Classes\yakishi\shell\open\command',
                r'Software\Classes\yakishi\shell\open',
                r'Software\Classes\yakishi\shell',
                r'Software\Classes\yakishi',
            ):
                try:
                    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
        except Exception:
            pass

    def _ensure_toast_registration(self):
        if os.name != 'nt':
            return
        self._delete_legacy_protocol_key()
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
        except Exception as exc:
            self.logger.debug("Bildirim AppUserModelId kaydı yapılamadı: %s", exc)

    def _show_winrt_toast(self, toast_xml):
        if not _WinRTToastManager or not _WinRTXmlDocument or not _WinRTToastNotification:
            return False
        doc = _WinRTXmlDocument()
        doc.load_xml(toast_xml)
        toast = _WinRTToastNotification(doc)
        toast.group = "YakishiChat"
        if hasattr(type(_WinRTToastManager), "create_toast_notifier"):
            notifier = _WinRTToastManager.create_toast_notifier(self._toast_app_id)
        else:
            notifier = _WinRTToastManager.create_toast_notifier_with_id(self._toast_app_id)
        notifier.show(toast)
        return True

    def _show_win32_balloon_fallback(self, title, body, sound_enabled):
        if os.name != 'nt':
            return
        import ctypes
        from ctypes import wintypes

        WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

        class GUID(ctypes.Structure):
            _fields_ = [
                ('Data1', wintypes.DWORD),
                ('Data2', wintypes.WORD),
                ('Data3', wintypes.WORD),
                ('Data4', ctypes.c_ubyte * 8),
            ]

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ('style', wintypes.UINT),
                ('lpfnWndProc', WNDPROC),
                ('cbClsExtra', ctypes.c_int),
                ('cbWndExtra', ctypes.c_int),
                ('hInstance', wintypes.HINSTANCE),
                ('hIcon', wintypes.HICON),
                ('hCursor', wintypes.HANDLE),
                ('hbrBackground', wintypes.HBRUSH),
                ('lpszMenuName', wintypes.LPCWSTR),
                ('lpszClassName', wintypes.LPCWSTR),
            ]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [
                ('cbSize', wintypes.DWORD),
                ('hWnd', wintypes.HWND),
                ('uID', wintypes.UINT),
                ('uFlags', wintypes.UINT),
                ('uCallbackMessage', wintypes.UINT),
                ('hIcon', wintypes.HICON),
                ('szTip', wintypes.WCHAR * 128),
                ('dwState', wintypes.DWORD),
                ('dwStateMask', wintypes.DWORD),
                ('szInfo', wintypes.WCHAR * 256),
                ('uTimeoutOrVersion', wintypes.UINT),
                ('szInfoTitle', wintypes.WCHAR * 64),
                ('dwInfoFlags', wintypes.DWORD),
                ('guidItem', GUID),
                ('hBalloonIcon', wintypes.HICON),
            ]

        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        kernel32 = ctypes.windll.kernel32

        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        user32.RegisterClassW.restype = wintypes.ATOM
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        user32.UnregisterClassW.restype = wintypes.BOOL
        user32.DestroyIcon.argtypes = [wintypes.HICON]
        user32.DestroyIcon.restype = wintypes.BOOL
        shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL

        def _wnd_proc(hwnd, msg, wparam, lparam):
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        wnd_proc_cb = WNDPROC(_wnd_proc)
        hinst = kernel32.GetModuleHandleW(None)
        class_name = f"YakishiNotify_{secrets.token_hex(4)}"
        wc = WNDCLASSW()
        wc.lpfnWndProc = wnd_proc_cb
        wc.hInstance = hinst
        wc.lpszClassName = class_name

        atom = user32.RegisterClassW(ctypes.byref(wc))
        if not atom:
            return
        hwnd = user32.CreateWindowExW(0, class_name, "YakishiChat", 0, 0, 0, 0, 0, None, None, hinst, None)
        if not hwnd:
            user32.UnregisterClassW(class_name, hinst)
            return

        hicon = _create_badge_hicon(64)
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = 0x00000002 | 0x00000004 | 0x00000010  # NIF_ICON | NIF_TIP | NIF_INFO
        nid.hIcon = hicon
        nid.szTip = "Yakishi Terminal Chat"
        nid.szInfoTitle = (title or "Yakishi Chat")[:63]
        nid.szInfo = (body or "")[:255]
        flags = 0x00000004 | 0x00000020  # NIIF_USER | NIIF_LARGE_ICON
        if not sound_enabled:
            flags |= 0x00000010          # NIIF_NOSOUND
        nid.dwInfoFlags = flags
        nid.hBalloonIcon = hicon

        try:
            shell32.Shell_NotifyIconW(0x00000000, ctypes.byref(nid))  # NIM_ADD
            time.sleep(4.0)
            shell32.Shell_NotifyIconW(0x00000002, ctypes.byref(nid))  # NIM_DELETE
        finally:
            user32.DestroyWindow(hwnd)
            user32.UnregisterClassW(class_name, hinst)
            if hicon:
                user32.DestroyIcon(hicon)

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
                )
                if not self._show_winrt_toast(toast_xml):
                    self._show_win32_balloon_fallback(title, body, self.notification_sound)
            except Exception as exc:
                self.logger.debug("WinRT bildirimi başarısız, Win32 yedeği deneniyor: %s", exc)
                try:
                    self._show_win32_balloon_fallback(title, body, self.notification_sound)
                except Exception as fallback_exc:
                    self.logger.debug("Masaüstü bildirimi gösterilemedi: %s", fallback_exc)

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
                "client_version": CLIENT_VERSION,
                "core_version": CLIENT_VERSION,
                "version_status": self.version_status,
                "version_message": self.version_message,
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
                            "core_version": CLIENT_VERSION,
                            "client_version": CLIENT_VERSION,
                            "version_status": snap["version_status"],
                            "version_message": snap["version_message"],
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
                                self.version_status = "pending"
                                self.version_message = None
                                self._version_blocked = False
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
                        with self.state_lock:
                            self._version_blocked = False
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
            return self.relay_send({
                "type": "join",
                "room": room_hash,
                "keep_others": keep_others,
                "client_version": CLIENT_VERSION,
                "protocol": PROTOCOL_VERSION,
            })
        return False

    def subscribe_all_rooms(self):
        with self.state_lock:
            rooms = list(self.rooms_map.keys())
            active = self.active_room
        if rooms:
            self.relay_send({
                "type": "subscribe",
                "rooms": rooms,
                "client_version": CLIENT_VERSION,
                "protocol": PROTOCOL_VERSION,
            })
        if active and active in rooms:
            self.relay_send({
                "type": "join",
                "room": active,
                "keep_others": True,
                "client_version": CLIENT_VERSION,
                "protocol": PROTOCOL_VERSION,
            })

    def _evaluate_server_version(self, server_ver, min_client_ver=None, server_compatible=True, server_msg=None, protocol=None):
        srv_tuple = parse_version(server_ver)
        cli_tuple = parse_version(CLIENT_VERSION) or (2, 2)
        min_srv_tuple = parse_version(MIN_SERVER_VERSION) or (2, 1)
        min_cli_tuple = parse_version(min_client_ver) if min_client_ver else None

        if (
            not server_compatible
            or (protocol is not None and protocol != PROTOCOL_VERSION)
            or srv_tuple is None
            or srv_tuple < min_srv_tuple
            or (min_cli_tuple is not None and cli_tuple < min_cli_tuple)
        ):
            status = "incompatible"
            msg = server_msg or f"Sürüm uyumsuzluğu: Kurulu sürüm v{CLIENT_VERSION}, sunucu sürümü v{server_ver or '?'}."
        elif srv_tuple == cli_tuple:
            status = "verified"
            msg = f"Sürüm doğrulandı (v{CLIENT_VERSION})."
        elif srv_tuple < cli_tuple:
            status = "server_older"
            msg = f"Kurulu sürüm v{CLIENT_VERSION}, sunucu sürümü v{server_ver}. Tam uyum için sunucuyu güncelleyin."
        else:
            status = "client_older"
            msg = f"Sunucu v{server_ver} çalışıyor, kurulu sürüm v{CLIENT_VERSION}. Uygulamayı güncellemeniz önerilir."

        should_notify = False
        with self.state_lock:
            self.relay_version = server_ver if isinstance(server_ver, str) else self.relay_version
            self.version_status = status
            self.version_message = msg
            self._version_blocked = (status == "incompatible")
            if status == "incompatible":
                self.relay_error = msg
            elif self.relay_error and "uyumsuz" in self.relay_error.lower():
                self.relay_error = None
            if status != "verified" and not self._mismatch_notified:
                self._mismatch_notified = True
                should_notify = True

        self.send_to_cli(self._status_snapshot())
        if status == "incompatible":
            self.logger.warning("Sürüm uyumsuzluğu tespit edildi: %s", msg)
            if should_notify:
                self.send_to_cli({"type": "system", "content": msg})
            with self.ws_lock:
                if self.ws:
                    try:
                        self.ws.close()
                    except Exception:
                        pass
        elif should_notify:
            self.logger.info("Sürüm bilgisi: %s", msg)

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
                self.version_status = "incompatible"
                self.version_message = "Sunucu sürümü doğrulanamadı (eski veya uyumsuz sunucu)."
                self.relay_error = self.version_message
        if not has_ver and not already_warned:
            self.logger.warning(
                "Röle sunucusundan (%s) 4 saniye içinde ping/sürüm onayı gelmedi; sunucu eski olabilir.",
                self.relay_url,
            )
            self.send_to_cli({
                "type": "system",
                "content": "Uyarı: Sunucu sürümü doğrulanamadı; sunucuda eski sürüm çalışıyor olabilir.",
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

        if kind == "version_check":
            self._evaluate_server_version(
                packet.get("server_version"),
                min_client_ver=packet.get("min_client_version"),
                server_compatible=bool(packet.get("compatible", True)),
                server_msg=packet.get("message"),
                protocol=packet.get("protocol"),
            )
            return

        if kind == "pong":
            ver = packet.get("version")
            with self.state_lock:
                pending = (self.version_status == "pending")
            if pending:
                self._evaluate_server_version(
                    ver if isinstance(ver, str) else "2.1",
                    min_client_ver=packet.get("min_client_version"),
                    protocol=packet.get("protocol"),
                )
            else:
                with self.state_lock:
                    self.relay_version = ver if isinstance(ver, str) else self.relay_version
                    self.relay_error = None
            return

        if kind == "joined":
            room = packet.get("room")
            peers = packet.get("peers")
            ver = packet.get("version")
            send_status = False
            with self.state_lock:
                pending = (self.version_status == "pending")
                self.relay_version = ver if isinstance(ver, str) else (self.relay_version or "2.1")
                self.relay_error = None
                if isinstance(room, str) and isinstance(peers, int):
                    self.room_peers[room] = peers
                send_status = (room == self.active_room)
            if pending:
                self._evaluate_server_version(
                    self.relay_version,
                    min_client_ver=packet.get("min_client_version"),
                    protocol=packet.get("protocol"),
                )
            elif send_status:
                self.send_to_cli(self._status_snapshot())
            return

        if kind == "subscribed":
            rooms_info = packet.get("rooms")
            ver = packet.get("version")
            send_status = False
            with self.state_lock:
                pending = (self.version_status == "pending")
                self.relay_version = ver if isinstance(ver, str) else (self.relay_version or "2.1")
                self.relay_error = None
                if isinstance(rooms_info, dict):
                    for r_id, count in rooms_info.items():
                        if isinstance(r_id, str) and isinstance(count, int):
                            self.room_peers[r_id] = count
                send_status = self.active_room is not None
            if pending:
                self._evaluate_server_version(
                    self.relay_version,
                    min_client_ver=packet.get("min_client_version"),
                    protocol=packet.get("protocol"),
                )
            elif send_status:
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
                        self.version_status = "pending"
                        self.version_message = None
                        self._version_blocked = False
                        self._mismatch_notified = False
                        self._outdated_warned = False
                    delay = 2
                    self.logger.info("Röleye bağlanıldı: %s", self.relay_url)
                    self.relay_send({
                        "type": "verify_version",
                        "client_version": CLIENT_VERSION,
                        "protocol": PROTOCOL_VERSION,
                    })
                    self.relay_send({
                        "type": "ping",
                        "client_version": CLIENT_VERSION,
                        "protocol": PROTOCOL_VERSION,
                    })
                    self.subscribe_all_rooms()
                    self.send_to_cli(self._status_snapshot(just_connected=True))

                    ack_timer = threading.Timer(4.0, self._check_relay_ack, args=(ws_ref,))
                    ack_timer.daemon = True
                    ack_timer.start()

                    for raw in ws:
                        if not self.running:
                            break
                        self.on_packet(raw)
            except ConnectionClosed as exc:
                rcvd_code = exc.rcvd.code if getattr(exc, 'rcvd', None) else None
                if self.running:
                    err_text = f"ConnectionClosed ({rcvd_code})" if rcvd_code else f"{type(exc).__name__}: {exc}"
                    self.logger.warning("Röle bağlantısı kapandı (%s): %s", self.relay_url, err_text)
                    with self.state_lock:
                        if rcvd_code == 4000:
                            self._version_blocked = True
                            self.version_status = "incompatible"
                        if not self.relay_error:
                            self.relay_error = err_text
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
                    blocked = self._version_blocked
                if was_connected or self.relay_error:
                    self.send_to_cli(self._status_snapshot())

            if not self.running:
                break
            if blocked:
                self.reconnect_event.wait(300)
                self.reconnect_event.clear()
                continue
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
