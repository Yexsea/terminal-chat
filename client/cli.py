"""Yakishi Terminal Chat — chat window (CLI)."""
from datetime import datetime
import getpass
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time

from colorama import Fore, Style, init

init(autoreset=True)


def _default_app_dir():
    return os.environ.get('YAKISHI_APP_DIR') or os.path.join(
        os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'),
        'Yakishi',
        'Terminal_Chat',
    )


APP_DIR = _default_app_dir()
CONFIG_PATH = os.path.join(APP_DIR, 'config.json')
CONTACTS_PATH = os.path.join(APP_DIR, 'contacts.dat')        # DPAPI ile şifreli
OLD_CONTACTS_PATH = os.path.join(APP_DIR, 'contacts.json')   # eski sürüm (düz metin)
TOKEN_PATH = os.path.join(APP_DIR, 'ipc.token')
LOG_PATH = os.path.join(APP_DIR, 'core.log')
IPC_HOST = '127.0.0.1'
IPC_PORT = int(os.environ.get('YAKISHI_IPC_PORT', 65432))
DEFAULT_RELAY_URL = 'wss://terminal-chat-t08h.onrender.com'
CLIENT_VERSION = "2.2"
MIN_PASSWORD = 12
COLORS = ["RED", "GREEN", "YELLOW", "BLUE", "CYAN", "MAGENTA", "WHITE"]

_UNSAFE = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b\[[0-9;?]*[ -/]*[@-~]|[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')


def clean(value, limit=2000):
    """Karşı taraftan gelen metindeki terminal kaçış kodlarını ve kontrol karakterlerini atar."""
    if not isinstance(value, str):
        return ''
    return _UNSAFE.sub('', value).strip()[:limit]


def safe_input(prompt=""):
    try:
        return input(prompt)
    except EOFError:
        return None


def safe_getpass(prompt=""):
    try:
        return getpass.getpass(prompt)
    except (EOFError, KeyboardInterrupt):
        return None


def format_ts(ts):
    if isinstance(ts, (int, float)) and ts > 0:
        try:
            return datetime.fromtimestamp(ts).strftime("%H:%M")
        except Exception:
            pass
    return "--:--"


def _port_is_open(ipc_port):
    try:
        with socket.create_connection((IPC_HOST, ipc_port), timeout=0.5):
            return True
    except OSError:
        return False


def _kill_stale_core_on_port(ipc_port):
    if os.name != 'nt':
        return False
    creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    try:
        out = subprocess.check_output(
            ['netstat', '-ano', '-p', 'tcp'],
            text=True,
            errors='ignore',
            creationflags=creationflags,
        )
    except Exception:
        return False

    targets = {f"127.0.0.1:{ipc_port}", f"0.0.0.0:{ipc_port}"}
    pids = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == 'TCP' and parts[1] in targets and parts[3].upper() == 'LISTENING':
            if parts[4].isdigit():
                pid = int(parts[4])
                if pid != os.getpid():
                    pids.add(pid)

    killed = False
    for pid in pids:
        try:
            tl = subprocess.check_output(
                ['tasklist', '/FI', f'PID eq {pid}', '/FO', 'CSV', '/NH'],
                text=True,
                errors='ignore',
                creationflags=creationflags,
            )
            first = tl.strip().splitlines()[0] if tl.strip() else ''
            image_name = first.split(',')[0].strip('"').lower()
            if image_name.startswith('python'):
                subprocess.run(
                    ['taskkill', '/PID', str(pid), '/F'],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                )
                killed = True
        except Exception:
            pass

    if killed:
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and _port_is_open(ipc_port):
            time.sleep(0.05)
    return killed


# ---------------------------------------------------------------- Windows DPAPI
# Rehberdeki ortak şifreler, Windows'un kullanıcı hesabına bağlı şifrelemesiyle saklanır.
# Başka bir kullanıcı ya da bilgisayar dosyayı açamaz.
def _dpapi(data, protect):
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = Blob()
    CRYPTPROTECT_UI_FORBIDDEN = 0x01
    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(blob_in), "Yakishi Terminal Chat", None, None, None,
            CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out),
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None,
            CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out),
        )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def load_contacts():
    if os.path.exists(CONTACTS_PATH):
        try:
            with open(CONTACTS_PATH, 'rb') as f:
                data = json.loads(_dpapi(f.read(), protect=False).decode('utf-8'))
            if isinstance(data, dict):
                return data, False
        except Exception:
            print(Fore.RED + "Rehber açılamadı (başka bir kullanıcıya ait veya bozulmuş olabilir).")
            return {}, True
    # Eski sürümden kalan düz metin rehberi şifreli hale getir
    if os.path.exists(OLD_CONTACTS_PATH):
        try:
            with open(OLD_CONTACTS_PATH, 'r', encoding='utf-8') as f:
                contacts = json.load(f)
            if isinstance(contacts, dict):
                save_contacts(contacts)
                os.remove(OLD_CONTACTS_PATH)
                return contacts, False
        except Exception:
            return {}, True
    return {}, False


def save_contacts(contacts):
    os.makedirs(APP_DIR, exist_ok=True)
    data = _dpapi(json.dumps(contacts).encode('utf-8'), protect=True)
    tmp = CONTACTS_PATH + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(data)
    os.replace(tmp, CONTACTS_PATH)


class YakishiCLI:
    def __init__(self):
        self.sock = None
        self.send_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.ipc_alive = False
        self.relay_connected = False
        self.relay_error = None
        self.relay_version = None
        self.version_status = "pending"
        self.version_message = None
        self.relay_url = None
        self.peers = None
        self.in_chat = False
        self.wake_message = ""

        self.config = self.load_json(CONFIG_PATH)
        self.config["username"] = clean(self.config.get("username", ""), 20) or "Anonim"
        if self.config.get("color") not in COLORS:
            self.config["color"] = "GREEN"
        if not isinstance(self.config.get("notifications"), bool):
            self.config["notifications"] = True
        if not isinstance(self.config.get("notification_preview"), bool):
            self.config["notification_preview"] = True
        if not isinstance(self.config.get("notification_sound"), bool):
            self.config["notification_sound"] = True
        self.contacts, self.contacts_locked = load_contacts()

    def load_json(self, path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def save_json(self, data, path):
        os.makedirs(APP_DIR, exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=4)

    def send(self, packet):
        payload = (json.dumps(packet) + "\n").encode('utf-8')
        with self.send_lock:
            if not self.sock:
                return False
            try:
                self.sock.sendall(payload)
                return True
            except OSError:
                self.ipc_alive = False
                return False

    def _resolve_core_script(self):
        installed = os.path.join(APP_DIR, "core.py")
        if os.path.exists(installed):
            return installed
        local = os.path.join(os.path.dirname(os.path.abspath(__file__)), "core.py")
        return local if os.path.exists(local) else installed

    def _resolve_pythonw(self):
        py_dir = os.path.dirname(sys.executable)
        candidate = os.path.join(py_dir, "pythonw.exe")
        if os.name == 'nt' and os.path.exists(candidate):
            return candidate
        return sys.executable

    def start_core_service(self):
        try:
            core_script = self._resolve_core_script()
            if not os.path.exists(core_script):
                return False
            pythonw_path = self._resolve_pythonw()
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen([pythonw_path, core_script], creationflags=creationflags)
            return True
        except Exception:
            return False

    def _read_hello_ok(self, sock, timeout=3.0):
        sock.settimeout(timeout)
        buf = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                return None
            buf += chunk
            while b"\n" in buf:
                raw_line, buf = buf.split(b"\n", 1)
                try:
                    pkt = json.loads(raw_line.decode('utf-8', errors='replace'))
                except ValueError:
                    continue
                if isinstance(pkt, dict) and pkt.get("type") == "hello_ok":
                    return pkt

    def connect_core(self, timeout=18.0):
        dots = ["   ", ".  ", ".. ", "..."]
        i = 0
        started_core = False
        restarted_mismatch = False
        handshake_failures = 0
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(2.0)
            port_connected = False
            try:
                sock.connect((IPC_HOST, IPC_PORT))
                port_connected = True
                with open(TOKEN_PATH, 'r', encoding='utf-8') as f:
                    token = f.read().strip()
                sock.sendall((json.dumps({"type": "hello", "token": token}) + "\n").encode('utf-8'))
                ack = self._read_hello_ok(sock, timeout=3.0)
                if not ack:
                    raise ConnectionRefusedError("Core onay vermedi")
                if not restarted_mismatch and ack.get("core_version") != CLIENT_VERSION:
                    restarted_mismatch = True
                    sys.stdout.write("\r" + Fore.YELLOW + "Arka plan servisi güncel sürümle yenileniyor...")
                    sys.stdout.flush()
                    try:
                        sock.sendall((json.dumps({"type": "shutdown"}) + "\n").encode('utf-8'))
                    except OSError:
                        pass
                    try:
                        sock.close()
                    except OSError:
                        pass
                    wait_end = time.monotonic() + 1.0
                    while time.monotonic() < wait_end and _port_is_open(IPC_PORT):
                        time.sleep(0.05)
                    if _port_is_open(IPC_PORT):
                        _kill_stale_core_on_port(IPC_PORT)
                    self.start_core_service()
                    started_core = True
                    time.sleep(0.2)
                    continue
                sock.settimeout(None)
                self.sock = sock
                self.ipc_alive = True
                with self.state_lock:
                    self.relay_connected = bool(ack.get("relay_connected"))
                    self.relay_error = ack.get("relay_error")
                    self.relay_version = ack.get("version")
                    self.version_status = ack.get("version_status") or "pending"
                    self.version_message = ack.get("version_message")
                    self.relay_url = ack.get("relay_url")
                sys.stdout.write("\r" + " " * 48 + "\r")
                sys.stdout.flush()
                return True
            except (OSError, FileNotFoundError):
                try:
                    sock.close()
                except OSError:
                    pass
                if port_connected:
                    handshake_failures += 1
                    if handshake_failures >= 2:
                        sys.stdout.write("\r" + Fore.YELLOW + "Eski arka plan servisi yenileniyor...      ")
                        sys.stdout.flush()
                        _kill_stale_core_on_port(IPC_PORT)
                        time.sleep(0.3)
                        self.start_core_service()
                        started_core = True
                        handshake_failures = 0
                else:
                    handshake_failures = 0
                    if not started_core:
                        self.start_core_service()
                        started_core = True
                sys.stdout.write(Fore.GREEN + f"\rCore servis aranıyor{dots[i % 4]}")
                sys.stdout.flush()
                i += 1
                time.sleep(0.2)

        sys.stdout.write("\r" + " " * 42 + "\r")
        print(Fore.RED + "Arka plan servisi (core.py) başlatılamadı veya yanıt vermedi.")
        print(Fore.YELLOW + f"Log dosyası: {LOG_PATH}")
        return False

    def _render_status_line(self):
        with self.state_lock:
            connected = self.relay_connected
            peers = self.peers
            err = self.relay_error
        if not connected:
            detail = f" ({err})" if err else ""
            print(Fore.YELLOW + f"Sunucuya bağlanılıyor...{detail}")
        elif peers is None:
            print(Fore.GREEN + "Sunucuya bağlanıldı.")
        elif peers > 0:
            print(Fore.GREEN + "Sunucuya bağlanıldı — karşı taraf çevrimiçi.")
        else:
            print(Fore.YELLOW + "Sunucuya bağlanıldı — karşı taraf bekleniyor.")

    def _print_message(self, p, prefix=""):
        sender = clean(p.get("sender"), 20)
        content = clean(p.get("content"))
        color_name = p.get("color") if p.get("color") in COLORS else "WHITE"
        color = getattr(Fore, color_name, Fore.WHITE)
        ts_str = format_ts(p.get("ts"))
        print(f"{Style.DIM}[{ts_str}]{Style.RESET_ALL} {color}{Style.BRIGHT}{prefix}{sender}: {Style.NORMAL}{content}")

    def listen(self):
        buffer = b""
        while self.ipc_alive:
            try:
                data = self.sock.recv(4096)
                if not data:
                    break
                buffer += data
                while b"\n" in buffer:
                    raw_line, buffer = buffer.split(b"\n", 1)
                    try:
                        p = json.loads(raw_line.decode('utf-8', errors='replace'))
                    except ValueError:
                        continue
                    if not isinstance(p, dict):
                        continue

                    kind = p.get("type")
                    if kind == "history":
                        if self.in_chat:
                            self._print_message(p, prefix="[GEÇMİŞ] ")
                    elif kind == "chat":
                        if self.in_chat:
                            self._print_message(p)
                    elif kind == "sent":
                        if self.in_chat:
                            if p.get("ok"):
                                self._print_message(p)
                            else:
                                err = clean(p.get("error") or "Gönderilemedi.", 120)
                                print(Fore.RED + err)
                    elif kind == "wake_status":
                        msg = clean(p.get("message") or "", 120)
                        if msg:
                            with self.state_lock:
                                self.wake_message = msg
                    elif kind == "status":
                        was_connected = False
                        with self.state_lock:
                            was_connected = self.relay_connected
                            self.relay_connected = bool(p.get("connected"))
                            self.peers = p.get("peers")
                            self.relay_error = p.get("relay_error")
                            self.relay_version = p.get("version") or self.relay_version
                            self.version_status = p.get("version_status") or self.version_status
                            if "version_message" in p:
                                self.version_message = p.get("version_message")
                            self.relay_url = p.get("relay_url") or self.relay_url
                        if self.in_chat:
                            if p.get("just_connected") and not was_connected:
                                print(Fore.GREEN + "Sunucuya bağlanıldı.")
                            self._render_status_line()
                    elif kind == "system":
                        msg = clean(p.get("content"))
                        if msg:
                            print(Fore.CYAN + f"[SİSTEM] {msg}")
            except OSError:
                break
            except Exception:
                continue

        self.ipc_alive = False

    def _relay_badge(self):
        with self.state_lock:
            connected = self.relay_connected
            ver = self.relay_version
            v_status = self.version_status
        if v_status == "incompatible":
            return Fore.RED + "Sürüm uyumsuz"
        if connected:
            if v_status == "verified":
                return Fore.GREEN + f"Sunucuya bağlanıldı (v{CLIENT_VERSION})"
            if v_status in ("server_older", "client_older") and ver:
                return Fore.YELLOW + f"Sunucuya bağlanıldı (Kurulu v{CLIENT_VERSION} / Sunucu v{ver})"
            return Fore.GREEN + "Sunucuya bağlanıldı"
        return Fore.YELLOW + "Sunucuya bağlanılıyor..."

    def _print_connected_with_version(self):
        wait_ver_end = time.monotonic() + 1.5
        while self.ipc_alive and time.monotonic() < wait_ver_end:
            with self.state_lock:
                if self.version_status != "pending":
                    break
            time.sleep(0.05)

        with self.state_lock:
            v_status = self.version_status
            v_msg = self.version_message

        if v_status == "verified":
            print(Fore.GREEN + f"Sunucuya bağlanıldı (Sürüm doğrulandı: v{CLIENT_VERSION}).")
            time.sleep(0.7)
        elif v_status in ("server_older", "client_older"):
            print(Fore.GREEN + "Sunucuya bağlanıldı.")
            if v_msg:
                print(Fore.YELLOW + f"Sürüm uyarısı: {v_msg}")
            time.sleep(1.5)
        elif v_status == "incompatible":
            print(Fore.RED + f"Sürüm doğrulaması başarısız: {v_msg or 'Sürüm uyumsuz.'}")
            time.sleep(2.0)
        else:
            print(Fore.GREEN + "Sunucuya bağlanıldı.")
            time.sleep(0.6)

    def ensure_relay_awake(self, max_wait=55.0):
        os.system('cls' if os.name == 'nt' else 'clear')
        print(Fore.GREEN + Style.BRIGHT + "=== YAKISHI TERMINAL ===")
        time.sleep(0.15)
        with self.state_lock:
            already = self.relay_connected
            v_status = self.version_status
            v_msg = self.version_message
        if v_status == "incompatible":
            print(Fore.RED + f"Sürüm doğrulaması başarısız: {v_msg or 'Sürüm uyumsuz.'}")
            time.sleep(2.0)
            return
        if already:
            self._print_connected_with_version()
            return

        print(Fore.YELLOW + "Sunucu açılıyor...")
        with self.state_lock:
            self.wake_message = "Sunucuya bağlanılıyor..."
        self.send({"type": "wake_relay"})

        start = time.monotonic()
        last_len = 0
        try:
            while self.ipc_alive and (time.monotonic() - start) < max_wait:
                with self.state_lock:
                    connected = self.relay_connected
                    v_status = self.version_status
                    v_msg = self.version_message
                    msg = self.wake_message or "Sunucuya bağlanılıyor..."
                if v_status == "incompatible":
                    sys.stdout.write("\r" + " " * max(last_len, 72) + "\r")
                    sys.stdout.flush()
                    print(Fore.RED + f"Sürüm doğrulaması başarısız: {v_msg or 'Sürüm uyumsuz.'}")
                    time.sleep(2.0)
                    return
                if connected:
                    sys.stdout.write("\r" + " " * max(last_len, 72) + "\r")
                    sys.stdout.flush()
                    self._print_connected_with_version()
                    return
                elapsed = int(time.monotonic() - start)
                line = f"{msg} ({elapsed} sn)  [Atla: Ctrl+C]"
                pad = " " * max(0, last_len - len(line))
                sys.stdout.write("\r" + Fore.YELLOW + line + pad)
                sys.stdout.flush()
                last_len = len(line)
                time.sleep(0.25)
        except KeyboardInterrupt:
            sys.stdout.write("\r" + " " * max(last_len, 72) + "\r")
            print(Fore.YELLOW + "Menüye geçiliyor; arka planda bağlantı denemeleri sürecek.")
            time.sleep(0.8)
            return

        sys.stdout.write("\r" + " " * max(last_len, 72) + "\r")
        print(Fore.YELLOW + "Sunucu henüz yanıt vermedi; arka planda bağlanmaya devam edilecek.")
        time.sleep(1.2)

    def main_menu(self):
        os.system('cls' if os.name == 'nt' else 'clear')
        my_color = getattr(Fore, self.config["color"], Fore.GREEN)
        print(Fore.GREEN + Style.BRIGHT + "=== YAKISHI TERMINAL ===")
        print(f"Profil: {my_color}{self.config['username']}{Style.RESET_ALL}  |  {self._relay_badge()}")
        print("-" * 44)
        print("1. Rehber (Sohbet Başlat)")
        print("2. Yeni Kişi / Oda Ekle")
        print("3. Ayarlar")
        print("4. Çıkış")

        choice = safe_input("\nSeçim: ")
        if choice is None or choice.strip() == "4":
            self.shutdown_cli()
        choice = choice.strip()
        if choice == "1":
            self.show_contacts()
        elif choice == "2":
            self.add_contact()
        elif choice == "3":
            self.settings_menu()

    def delete_contact_menu(self):
        os.system('cls' if os.name == 'nt' else 'clear')
        print(Fore.GREEN + "--- KİŞİ SİL ---")
        if self.contacts_locked:
            print(Fore.RED + "Rehber dosyası kilitli (farklı Windows kullanıcısı veya bozuk dosya).")
            safe_input("\nGeri dönmek için Enter...")
            return
        if not self.contacts:
            print(Fore.YELLOW + "Silinecek kayıtlı kişi yok.")
            time.sleep(1.2)
            return

        names = list(self.contacts.keys())
        for idx, name in enumerate(names, 1):
            print(f"{idx}. {name}")

        choice = safe_input("\nSilmek istediğin kişi numarası (Enter=İptal): ")
        if not choice or not choice.strip().isdigit():
            return
        idx = int(choice.strip())
        if not (1 <= idx <= len(names)):
            return
        target = names[idx - 1]
        confirm = safe_input(Fore.YELLOW + f"'{target}' kişisini silmek istediğine emin misin? (e/h): ")
        if confirm and confirm.strip().lower() in ("e", "evet"):
            del self.contacts[target]
            save_contacts(self.contacts)
            self.send({"type": "reload_contacts"})
            print(Fore.GREEN + f"'{target}' silindi.")
            time.sleep(1)

    def change_contact_password_menu(self):
        os.system('cls' if os.name == 'nt' else 'clear')
        print(Fore.GREEN + "--- KİŞİ ŞİFRESİ DEĞİŞTİR ---")
        if self.contacts_locked:
            print(Fore.RED + "Rehber dosyası kilitli.")
            safe_input("\nGeri dönmek için Enter...")
            return
        if not self.contacts:
            print(Fore.YELLOW + "Kayıtlı kişi yok.")
            time.sleep(1.2)
            return

        names = list(self.contacts.keys())
        for idx, name in enumerate(names, 1):
            print(f"{idx}. {name}")

        choice = safe_input("\nŞifresini değiştirmek istediğin kişi numarası (Enter=İptal): ")
        if not choice or not choice.strip().isdigit():
            return
        idx = int(choice.strip())
        if not (1 <= idx <= len(names)):
            return
        target = names[idx - 1]
        pw = self._prompt_password()
        if pw:
            self.contacts[target] = pw
            save_contacts(self.contacts)
            self.send({"type": "reload_contacts"})
            print(Fore.GREEN + f"'{target}' için ortak şifre güncellendi.")
            time.sleep(1)

    def _ensure_contacts_unlocked(self):
        if not self.contacts_locked:
            return True
        print(Fore.RED + "\nMevcut contacts.dat dosyası açılamadığı için rehber kilitlendi.")
        print(Fore.YELLOW + "Veri kaybını önlemek için üzerine yazılmıyor.")
        ans = safe_input("Mevcut dosyayı yedekleyip (.bak) sıfır rehber açmak ister misin? (evet/hayır): ")
        if ans and ans.strip().lower() in ("evet", "e"):
            try:
                if os.path.exists(CONTACTS_PATH):
                    os.replace(CONTACTS_PATH, CONTACTS_PATH + ".bak")
                self.contacts_locked = False
                self.contacts = {}
                return True
            except OSError as exc:
                print(Fore.RED + f"Yedekleme başarısız: {exc}")
                time.sleep(2)
        return False

    def show_contacts(self):
        while True:
            os.system('cls' if os.name == 'nt' else 'clear')
            print(Fore.GREEN + "--- REHBER ---")
            if self.contacts_locked:
                print(Fore.RED + "Rehber dosyası kilitli (farklı Windows kullanıcısı veya bozuk dosya).")
                safe_input("\nGeri dönmek için Enter...")
                return
            if not self.contacts:
                print(Fore.YELLOW + "Henüz kimse ekli değil.")
                time.sleep(1.5)
                return

            names = list(self.contacts.keys())
            for idx, name in enumerate(names, 1):
                print(f"{idx}. {name}")
            print(Style.DIM + "\nİpucu: Sohbet için numara, silmek için S<no>, şifre değiştirmek için P<no> yaz.")

            choice = safe_input("\nSeçim (Numara / S<no> / P<no> / Enter=Geri): ")
            if choice is None:
                return
            raw = choice.strip()
            if not raw:
                return

            if raw.isdigit() and 1 <= int(raw) <= len(names):
                contact_name = names[int(raw) - 1]
                self.enter_chat(contact_name, self.contacts[contact_name])
                return

            upper = raw.upper()
            if upper.startswith("S") and upper[1:].isdigit():
                idx = int(upper[1:])
                if 1 <= idx <= len(names):
                    target = names[idx - 1]
                    confirm = safe_input(Fore.YELLOW + f"'{target}' kişisini silmek istediğine emin misin? (e/h): ")
                    if confirm and confirm.strip().lower() in ("e", "evet"):
                        del self.contacts[target]
                        save_contacts(self.contacts)
                        self.send({"type": "reload_contacts"})
                        print(Fore.GREEN + "Kişi silindi.")
                        time.sleep(1)
                    continue

            if upper.startswith("P") and upper[1:].isdigit():
                idx = int(upper[1:])
                if 1 <= idx <= len(names):
                    target = names[idx - 1]
                    pw = self._prompt_password()
                    if pw:
                        self.contacts[target] = pw
                        save_contacts(self.contacts)
                        self.send({"type": "reload_contacts"})
                        print(Fore.GREEN + "Ortak şifre güncellendi.")
                        time.sleep(1)
                    continue

    def _prompt_password(self):
        print(f"Ortak şifre en az {MIN_PASSWORD} karakter olmalı.")
        print("Boş bırakırsan senin için güçlü bir şifre üretirim; onu arkadaşına başka bir yoldan ilet.")
        password = safe_getpass("Ortak Şifre (yazarken görünmez): ")
        if password is None:
            return None
        password = password.strip()
        if not password:
            password = secrets.token_urlsafe(18)
            print(Fore.YELLOW + f"\nÜretilen şifre: {password}")
            print(Fore.YELLOW + "Arkadaşın da bu kişiyi aynı şifreyle eklemeli.")
            safe_input("Devam etmek için Enter...")
            return password
        if len(password) < MIN_PASSWORD:
            print(Fore.RED + f"Şifre çok kısa. En az {MIN_PASSWORD} karakter olmalı.")
            time.sleep(2)
            return None
        return password

    def add_contact(self):
        if not self._ensure_contacts_unlocked():
            return
        print(Fore.GREEN + "\n--- YENİ KİŞİ ---")
        raw_name = safe_input("Kişi/Oda Adı: ")
        if raw_name is None:
            return
        name = clean(raw_name, 40)
        if not name:
            return
        if name in self.contacts:
            confirm = safe_input(Fore.YELLOW + f"'{name}' zaten kayıtlı. Şifresi güncellensin mi? (e/h): ")
            if not confirm or confirm.strip().lower() not in ("e", "evet"):
                return
        password = self._prompt_password()
        if not password:
            return
        self.contacts[name] = password
        save_contacts(self.contacts)
        self.send({"type": "reload_contacts"})
        print(Fore.GREEN + "Kişi eklendi!")
        time.sleep(1)

    def _profile_settings_submenu(self):
        while self.ipc_alive:
            os.system('cls' if os.name == 'nt' else 'clear')
            my_color = getattr(Fore, self.config["color"], Fore.GREEN)
            print(Fore.GREEN + Style.BRIGHT + "--- PROFİL AYARLARI ---")
            print(f"Kullanıcı Adı: {my_color}{self.config['username']}{Style.RESET_ALL}")
            print(f"Mesaj Rengi  : {my_color}{self.config['color']}{Style.RESET_ALL}")
            print("-" * 44)
            print("1. Kullanıcı Adı Değiştir")
            print("2. Mesaj Rengi Değiştir")
            print("3. Geri Dön")

            choice = safe_input("\nSeçim: ")
            if choice is None or choice.strip() == "3":
                return
            choice = choice.strip()
            if choice == "1":
                raw_name = safe_input(f"Yeni İsim (Mevcut: {self.config['username']}): ")
                if raw_name is not None:
                    new_name = clean(raw_name, 20)
                    if new_name:
                        self.config["username"] = new_name
                        self.save_json(self.config, CONFIG_PATH)
                        print(Fore.GREEN + "Kullanıcı adı güncellendi.")
                        time.sleep(1)
            elif choice == "2":
                print("Renkler: " + ", ".join(COLORS))
                raw_color = safe_input(f"Yeni Renk (Mevcut: {self.config['color']}): ")
                if raw_color is not None:
                    new_color = raw_color.strip().upper()
                    if new_color in COLORS:
                        self.config["color"] = new_color
                        self.save_json(self.config, CONFIG_PATH)
                        print(Fore.GREEN + "Mesaj rengi güncellendi.")
                    else:
                        print(Fore.RED + "Geçersiz renk adı.")
                    time.sleep(1)

    def _notification_settings_submenu(self):
        while self.ipc_alive:
            os.system('cls' if os.name == 'nt' else 'clear')
            enabled = self.config.get("notifications", True)
            preview = self.config.get("notification_preview", True)
            sound = self.config.get("notification_sound", True)
            print(Fore.GREEN + Style.BRIGHT + "--- BİLDİRİM AYARLARI ---")
            print(f"Masaüstü Bildirimleri: {(Fore.GREEN + 'Açık') if enabled else (Fore.YELLOW + 'Kapalı')}{Style.RESET_ALL}")
            print(f"Mesaj Önizlemesi     : {(Fore.GREEN + 'Açık (içerik görünür)') if preview else (Fore.YELLOW + 'Gizli')}{Style.RESET_ALL}")
            print(f"Bildirim Sesi        : {(Fore.GREEN + 'Açık') if sound else (Fore.YELLOW + 'Sessiz')}{Style.RESET_ALL}")
            print("-" * 44)
            print("1. Bildirimleri Aç / Kapat")
            print("2. Mesaj Önizlemesini Aç / Gizle")
            print("3. Bildirim Sesini Aç / Kapat")
            print("4. Test Bildirimi Gönder")
            print("5. Geri Dön")

            choice = safe_input("\nSeçim: ")
            if choice is None or choice.strip() == "5":
                return
            choice = choice.strip()
            if choice == "1":
                self.config["notifications"] = not enabled
                self.save_json(self.config, CONFIG_PATH)
                self.send({"type": "reload_config"})
                print(Fore.GREEN + f"Masaüstü bildirimleri {'açıldı' if self.config['notifications'] else 'kapatıldı'}.")
                time.sleep(0.9)
            elif choice == "2":
                self.config["notification_preview"] = not preview
                self.save_json(self.config, CONFIG_PATH)
                self.send({"type": "reload_config"})
                print(Fore.GREEN + f"Mesaj önizlemesi {'açıldı' if self.config['notification_preview'] else 'gizlendi'}.")
                time.sleep(0.9)
            elif choice == "3":
                self.config["notification_sound"] = not sound
                self.save_json(self.config, CONFIG_PATH)
                self.send({"type": "reload_config"})
                print(Fore.GREEN + f"Bildirim sesi {'açıldı' if self.config['notification_sound'] else 'sessize alındı'}.")
                time.sleep(0.9)
            elif choice == "4":
                self.send({"type": "test_notification"})
                print(Fore.GREEN + "Test bildirimi gönderildi.")
                time.sleep(1.2)

    def _server_settings_submenu(self):
        while self.ipc_alive:
            self.send({"type": "status"})
            time.sleep(0.15)
            os.system('cls' if os.name == 'nt' else 'clear')
            with self.state_lock:
                url = self.relay_url or self.config.get("relay_url") or DEFAULT_RELAY_URL
                connected = self.relay_connected
                ver = self.relay_version or "alınamadı"
                v_status = self.version_status
                v_msg = self.version_message
                err = self.relay_error or "yok"
            if v_status == "verified":
                compat_text = Fore.GREEN + "Doğrulandı (tam uyumlu)"
            elif v_status == "incompatible":
                compat_text = Fore.RED + (v_msg or "Uyumsuz")
            elif v_status in ("server_older", "client_older"):
                compat_text = Fore.YELLOW + (v_msg or "Sürüm farkı var")
            else:
                compat_text = Fore.YELLOW + "Bekleniyor"

            print(Fore.GREEN + Style.BRIGHT + "--- SUNUCU VE BAĞLANTI ---")
            print(f"Röle Adresi : {url}")
            print(f"Durum       : {Fore.GREEN + 'Sunucuya bağlanıldı' if connected else Fore.YELLOW + 'Bağlı değil'}{Style.RESET_ALL}")
            print(f"Kurulu Sürüm: v{CLIENT_VERSION}")
            print(f"Sunucu Sürüm: {('v' + ver) if ver != 'alınamadı' else ver}")
            print(f"Sürüm Uyumu : {compat_text}{Style.RESET_ALL}")
            print(f"Son Hata    : {err}")
            print(f"Kayıtlı Kişi: {len(self.contacts)}")
            print(f"Log Dosyası : {LOG_PATH}")
            print("-" * 44)
            print("1. Sunucuyu Uyandır / Yeniden Bağlan")
            print("2. Sunucu Adresini Değiştir")
            print("3. Geri Dön")

            choice = safe_input("\nSeçim: ")
            if choice is None or choice.strip() == "3":
                return
            choice = choice.strip()
            if choice == "1":
                self.ensure_relay_awake(max_wait=30.0)
            elif choice == "2":
                print(Style.DIM + "Örnek: wss://... veya ws://... (Varsayılana dönmek için 'varsayilan' yaz)")
                raw_url = safe_input("Yeni Sunucu Adresi (Boş=İptal): ")
                if raw_url is not None and raw_url.strip():
                    val = raw_url.strip()
                    if val.lower() in ("varsayilan", "varsayılan", "default"):
                        self.config.pop("relay_url", None)
                        self.save_json(self.config, CONFIG_PATH)
                        self.send({"type": "reload_config"})
                        print(Fore.GREEN + "Varsayılan sunucu adresine dönüldü.")
                    elif val.startswith(("ws://", "wss://")):
                        self.config["relay_url"] = val
                        self.save_json(self.config, CONFIG_PATH)
                        self.send({"type": "reload_config"})
                        print(Fore.GREEN + "Sunucu adresi güncellendi, yeniden bağlanılıyor...")
                    else:
                        print(Fore.RED + "Adres 'ws://' veya 'wss://' ile başlamalı.")
                    time.sleep(1.2)

    def settings_menu(self):
        while self.ipc_alive:
            os.system('cls' if os.name == 'nt' else 'clear')
            my_color = getattr(Fore, self.config["color"], Fore.GREEN)
            notif_text = (Fore.GREEN + "Açık") if self.config.get("notifications", True) else (Fore.YELLOW + "Kapalı")
            current_relay = self.config.get("relay_url") or DEFAULT_RELAY_URL
            print(Fore.GREEN + Style.BRIGHT + "--- AYARLAR ---")
            print(f"Kullanıcı : {my_color}{self.config['username']} ({self.config['color']}){Style.RESET_ALL}")
            print(f"Bildirim  : {notif_text}{Style.RESET_ALL}")
            print(f"Sunucu    : {current_relay}")
            print("-" * 44)
            print("1. Profil Ayarları (İsim ve Renk)")
            print("2. Kişi Sil")
            print("3. Kişi Şifresi Değiştir")
            print("4. Bildirim Ayarları")
            print("5. Sunucu ve Bağlantı Ayarları")
            print("6. Ana Menüye Dön")

            choice = safe_input("\nSeçim: ")
            if choice is None or choice.strip() == "6":
                return
            choice = choice.strip()

            if choice == "1":
                self._profile_settings_submenu()
            elif choice == "2":
                self.delete_contact_menu()
            elif choice == "3":
                self.change_contact_password_menu()
            elif choice == "4":
                self._notification_settings_submenu()
            elif choice == "5":
                self._server_settings_submenu()

    def enter_chat(self, name, password):
        os.system('cls' if os.name == 'nt' else 'clear')
        print(Fore.GREEN + f">>> {name} ile sohbet (Komutlar: /geri, /durum, /cikis)\n")
        self.in_chat = True
        with self.state_lock:
            self.peers = None
        if not self.send({"type": "auth", "password": password, "label": name}):
            self.in_chat = False
            print(Fore.RED + "Core servis bağlantısı koptu.")
            time.sleep(1.5)
            return

        try:
            while self.ipc_alive:
                try:
                    msg = safe_input()
                except KeyboardInterrupt:
                    self.shutdown_cli()

                if msg is None:
                    self.send({"type": "leave_chat"})
                    break

                cmd = msg.strip().lower()
                if cmd in ("/geri", "-back"):
                    self.send({"type": "leave_chat"})
                    break
                if cmd in ("/cikis", "-exit"):
                    self.shutdown_cli()
                if cmd == "/durum":
                    self.send({"type": "status"})
                    continue
                if cmd == "/yardim":
                    print(Fore.CYAN + "[KOMUTLAR] /geri (menüye dön), /durum (bağlantı bilgisi), /cikis (kapat)")
                    continue

                cleaned = clean(msg)
                if cleaned:
                    sys.stdout.write("\033[F\033[K")
                    sys.stdout.flush()
                    if not self.send({"type": "chat", "content": cleaned}):
                        print(Fore.RED + "Core servis bağlantısı kesildi.")
                        break
        finally:
            self.in_chat = False

    def shutdown_cli(self):
        self.ipc_alive = False
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass
        sys.exit(0)

    def run(self):
        if not self.connect_core():
            sys.exit(1)

        threading.Thread(target=self.listen, daemon=True).start()
        self.ensure_relay_awake()

        while self.ipc_alive:
            try:
                self.main_menu()
            except KeyboardInterrupt:
                self.shutdown_cli()

        print(Fore.YELLOW + "\nArka plan servisi ile bağlantı kapandı.")


if __name__ == "__main__":
    YakishiCLI().run()
