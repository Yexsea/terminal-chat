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
            print(Fore.RED + "[-] Rehber açılamadı (başka bir kullanıcıya ait veya bozulmuş olabilir).")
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

    def connect_core(self, timeout=15.0):
        dots = ["   ", ".  ", ".. ", "..."]
        i = 0
        started_core = False
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(2.0)
            try:
                sock.connect((IPC_HOST, IPC_PORT))
                with open(TOKEN_PATH, 'r', encoding='utf-8') as f:
                    token = f.read().strip()
                sock.sendall((json.dumps({"type": "hello", "token": token}) + "\n").encode('utf-8'))
                ack = self._read_hello_ok(sock, timeout=3.0)
                if not ack:
                    raise ConnectionRefusedError("Core onay vermedi")
                sock.settimeout(None)
                self.sock = sock
                self.ipc_alive = True
                with self.state_lock:
                    self.relay_connected = bool(ack.get("relay_connected"))
                    self.relay_error = ack.get("relay_error")
                    self.relay_version = ack.get("version")
                    self.relay_url = ack.get("relay_url")
                sys.stdout.write("\r" + " " * 36 + "\r")
                sys.stdout.flush()
                return True
            except (OSError, FileNotFoundError):
                try:
                    sock.close()
                except OSError:
                    pass
                if not started_core:
                    self.start_core_service()
                    started_core = True
                sys.stdout.write(Fore.GREEN + f"\rCore servis aranıyor{dots[i % 4]}")
                sys.stdout.flush()
                i += 1
                time.sleep(0.2)

        sys.stdout.write("\r" + " " * 36 + "\r")
        print(Fore.RED + "[-] Arka plan servisi (core.py) başlatılamadı veya yanıt vermedi.")
        print(Fore.YELLOW + f"    Log dosyası: {LOG_PATH}")
        return False

    def _render_status_line(self):
        with self.state_lock:
            connected = self.relay_connected
            peers = self.peers
            err = self.relay_error
            ver = self.relay_version
        if not connected:
            detail = f" ({err})" if err else ""
            print(Fore.YELLOW + f"[DURUM] Röle sunucusuna bağlanılıyor...{detail}")
        elif peers is None:
            v_str = f" v{ver}" if ver else ""
            print(Fore.GREEN + f"[DURUM] Röle sunucusuna bağlı{v_str}.")
        elif peers > 0:
            print(Fore.GREEN + f"[DURUM] Oda aktif — karşı tarafta {peers} kişi çevrimiçi.")
        else:
            print(Fore.YELLOW + "[DURUM] Oda aktif — karşı tarafın bağlanması bekleniyor...")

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
                                print(Fore.RED + f"[!] {err}")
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
                            self.relay_url = p.get("relay_url") or self.relay_url
                        if self.in_chat:
                            if p.get("just_connected") and not was_connected:
                                print(Fore.GREEN + "[✓] Sunucuya bağlanıldı!")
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
        if connected:
            v = f" (v{ver})" if ver else ""
            return Fore.GREEN + f"● Sunucu Bağlı{v}"
        return Fore.YELLOW + "○ Sunucuya Bağlanıyor..."

    def ensure_relay_awake(self, max_wait=55.0):
        os.system('cls' if os.name == 'nt' else 'clear')
        print(Fore.GREEN + Style.BRIGHT + "=== YAKISHI TERMINAL ===")
        time.sleep(0.15)
        with self.state_lock:
            already = self.relay_connected
        if already:
            print(Fore.GREEN + "[✓] Sunucu açık ve bağlantı hazır!")
            time.sleep(0.7)
            return

        print(Fore.YELLOW + "[...] Sunucu kapalı veya uykuda görünüyor, açılmaya çalışılıyor...")
        with self.state_lock:
            self.wake_message = "Sunucu uyandırılıyor..."
        self.send({"type": "wake_relay"})

        start = time.monotonic()
        last_len = 0
        try:
            while self.ipc_alive and (time.monotonic() - start) < max_wait:
                with self.state_lock:
                    connected = self.relay_connected
                    msg = self.wake_message or "Sunucuya bağlanılıyor..."
                if connected:
                    sys.stdout.write("\r" + " " * max(last_len, 72) + "\r")
                    sys.stdout.flush()
                    print(Fore.GREEN + "[✓] Sunucu açıldı ve bağlantı kuruldu!")
                    time.sleep(0.9)
                    return
                elapsed = int(time.monotonic() - start)
                line = f"[...] {msg} ({elapsed}sn)  [Atla: Ctrl+C]"
                pad = " " * max(0, last_len - len(line))
                sys.stdout.write("\r" + Fore.YELLOW + line + pad)
                sys.stdout.flush()
                last_len = len(line)
                time.sleep(0.25)
        except KeyboardInterrupt:
            sys.stdout.write("\r" + " " * max(last_len, 72) + "\r")
            print(Fore.YELLOW + "[!] Menüye geçiliyor; arka planda bağlanma denemeleri sürecek.")
            time.sleep(0.9)
            return

        sys.stdout.write("\r" + " " * max(last_len, 72) + "\r")
        print(Fore.YELLOW + "[!] Sunucu henüz yanıt vermedi; arka planda bağlanmaya devam edilecek.")
        time.sleep(1.3)

    def main_menu(self):
        os.system('cls' if os.name == 'nt' else 'clear')
        my_color = getattr(Fore, self.config["color"], Fore.GREEN)
        print(Fore.GREEN + Style.BRIGHT + "=== YAKISHI TERMINAL ===")
        print(f"Profil: {my_color}{self.config['username']}{Style.RESET_ALL}  |  {self._relay_badge()}")
        print("-" * 44)
        print("1. Rehber (Sohbet Başlat)")
        print("2. Yeni Kişi / Oda Ekle")
        print("3. Kişi Sil")
        print("4. Ayarlar")
        print("5. Çıkış")

        choice = safe_input("\nSeçim: ")
        if choice is None or choice.strip() == "5":
            self.shutdown_cli()
        choice = choice.strip()
        if choice == "1":
            self.show_contacts()
        elif choice == "2":
            self.add_contact()
        elif choice == "3":
            self.delete_contact_menu()
        elif choice == "4":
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
            time.sleep(1.5)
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
            print(Fore.GREEN + f"[✓] '{target}' silindi.")
            time.sleep(1)

    def diagnostics_view(self):
        self.send({"type": "status"})
        time.sleep(0.15)
        os.system('cls' if os.name == 'nt' else 'clear')
        print(Fore.GREEN + "--- BAĞLANTI DURUMU ---")
        with self.state_lock:
            url = self.relay_url or "?"
            connected = self.relay_connected
            ver = self.relay_version or "alınamadı"
            err = self.relay_error or "yok"
        print(f"Röle Adresi : {url}")
        print(f"Durum       : {Fore.GREEN + 'Bağlı' if connected else Fore.YELLOW + 'Bağlı Değil'}")
        print(f"Sunucu Sürüm: {ver}")
        print(f"Son Hata    : {err}")
        print(f"Kayıtlı Kişi: {len(self.contacts)}")
        print(f"Log Dosyası : {LOG_PATH}")
        ans = safe_input("\nSunucuyu şimdi uyandır/yeniden dene için 'u', geri dönmek için Enter: ")
        if ans and ans.strip().lower() == "u":
            self.ensure_relay_awake(max_wait=25.0)

    def _ensure_contacts_unlocked(self):
        if not self.contacts_locked:
            return True
        print(Fore.RED + "\n[!] Mevcut contacts.dat dosyası açılamadığı için rehber kilitlendi.")
        print(Fore.YELLOW + "    Veri kaybını önlemek için üzerine yazılmıyor.")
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

    def settings_menu(self):
        while self.ipc_alive:
            os.system('cls' if os.name == 'nt' else 'clear')
            my_color = getattr(Fore, self.config["color"], Fore.GREEN)
            notif_text = (Fore.GREEN + "Açık") if self.config.get("notifications", True) else (Fore.YELLOW + "Kapalı")
            current_relay = self.config.get("relay_url") or f"{DEFAULT_RELAY_URL} (varsayılan)"
            print(Fore.GREEN + Style.BRIGHT + "--- AYARLAR ---")
            print(f"Kullanıcı Adı: {my_color}{self.config['username']}{Style.RESET_ALL}")
            print(f"Mesaj Rengi  : {my_color}{self.config['color']}{Style.RESET_ALL}")
            print(f"Sunucu Adresi: {current_relay}")
            print(f"Bildirimler  : {notif_text}{Style.RESET_ALL}")
            print(f"Bağlantı     : {self._relay_badge()}{Style.RESET_ALL}")
            print("-" * 44)
            print("1. Kullanıcı Adı Değiştir")
            print("2. Mesaj Rengi Değiştir")
            print("3. Sunucu Adresi Değiştir")
            print("4. Masaüstü Bildirimleri (Aç / Kapat)")
            print("5. Bağlantı Durumu ve Sunucuyu Uyandır")
            print("6. Ana Menüye Dön")

            choice = safe_input("\nSeçim: ")
            if choice is None or choice.strip() == "6":
                return
            choice = choice.strip()

            if choice == "1":
                raw_name = safe_input(f"Yeni İsim (Mevcut: {self.config['username']}): ")
                if raw_name is not None:
                    new_name = clean(raw_name, 20)
                    if new_name:
                        self.config["username"] = new_name
                        self.save_json(self.config, CONFIG_PATH)
                        print(Fore.GREEN + "[✓] Kullanıcı adı güncellendi.")
                        time.sleep(1)

            elif choice == "2":
                print("Renkler: " + ", ".join(COLORS))
                raw_color = safe_input(f"Yeni Renk (Mevcut: {self.config['color']}): ")
                if raw_color is not None:
                    new_color = raw_color.strip().upper()
                    if new_color in COLORS:
                        self.config["color"] = new_color
                        self.save_json(self.config, CONFIG_PATH)
                        print(Fore.GREEN + "[✓] Renk güncellendi.")
                    else:
                        print(Fore.RED + "Geçersiz renk adı.")
                    time.sleep(1)

            elif choice == "3":
                print(Style.DIM + "Örnek: wss://... veya ws://... (Varsayılana dönmek için 'varsayilan' yaz)")
                raw_url = safe_input("Yeni Sunucu Adresi (Boş=İptal): ")
                if raw_url is not None and raw_url.strip():
                    val = raw_url.strip()
                    if val.lower() in ("varsayilan", "varsayılan", "default"):
                        self.config.pop("relay_url", None)
                        self.save_json(self.config, CONFIG_PATH)
                        self.send({"type": "reload_config"})
                        print(Fore.GREEN + "[✓] Varsayılan sunucu adresine dönüldü.")
                    elif val.startswith(("ws://", "wss://")):
                        self.config["relay_url"] = val
                        self.save_json(self.config, CONFIG_PATH)
                        self.send({"type": "reload_config"})
                        print(Fore.GREEN + "[✓] Sunucu adresi güncellendi, yeniden bağlanılıyor...")
                    else:
                        print(Fore.RED + "Adres 'ws://' veya 'wss://' ile başlamalı.")
                    time.sleep(1.2)

            elif choice == "4":
                self.config["notifications"] = not self.config.get("notifications", True)
                self.save_json(self.config, CONFIG_PATH)
                self.send({"type": "reload_config"})
                durum = "açıldı" if self.config["notifications"] else "kapatıldı"
                print(Fore.GREEN + f"[✓] Masaüstü bildirimleri {durum}.")
                time.sleep(1)

            elif choice == "5":
                self.diagnostics_view()

    def enter_chat(self, name, password):
        os.system('cls' if os.name == 'nt' else 'clear')
        print(Fore.GREEN + f">>> {name} ile sohbet (Komutlar: /geri, /durum, /cikis)\n")
        self.in_chat = True
        with self.state_lock:
            self.peers = None
        if not self.send({"type": "auth", "password": password, "label": name}):
            self.in_chat = False
            print(Fore.RED + "[-] Core servis bağlantısı koptu.")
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
                        print(Fore.RED + "[-] Core servis bağlantısı kesildi.")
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

        print(Fore.YELLOW + "\n[!] Arka plan servisi ile bağlantı kapandı.")


if __name__ == "__main__":
    YakishiCLI().run()
