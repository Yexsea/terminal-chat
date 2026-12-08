"""Yakishi Terminal Chat — Windows installer."""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import winreg


REQUIRED_PACKAGES = ["colorama>=0.4.6", "cryptography>=42", "websockets>=15"]
OPTIONAL_WINDOWS_PACKAGES = [
    "winrt-Windows.UI.Notifications>=3.0",
    "winrt-Windows.Data.Xml.Dom>=3.0",
]

APP_DIR = os.environ.get('YAKISHI_APP_DIR') or os.path.join(
    os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'),
    'Yakishi',
    'Terminal_Chat',
)
IPC_HOST = '127.0.0.1'
IPC_PORT = int(os.environ.get('YAKISHI_IPC_PORT', 65432))


def install_requirements():
    print("Sistem kütüphaneleri kontrol ediliyor...")
    for package in REQUIRED_PACKAGES:
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", package, "--quiet"])
        except Exception:
            print(f"HATA: '{package}' kurulamadı. İnternet bağlantını ve Python pip kurulumunu kontrol et.")
            sys.exit(1)

    if os.name == 'nt':
        for package in OPTIONAL_WINDOWS_PACKAGES:
            try:
                subprocess.check_call([sys.executable, "-m", "pip", "install", package, "--quiet"])
            except Exception:
                print(f"Not: '{package}' kurulamadı; yerleşik Windows bildirim yedeği kullanılacak.")


def resolve_pythonw():
    candidate = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if os.path.exists(candidate):
        return candidate
    return sys.executable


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


def stop_existing_core():
    token_path = os.path.join(APP_DIR, 'ipc.token')
    if os.path.exists(token_path):
        try:
            with open(token_path, 'r', encoding='utf-8') as f:
                token = f.read().strip()
            if token:
                with socket.create_connection((IPC_HOST, IPC_PORT), timeout=1.5) as sock:
                    sock.sendall((json.dumps({"type": "hello", "token": token}) + "\n").encode('utf-8'))
                    sock.sendall((json.dumps({"type": "shutdown"}) + "\n").encode('utf-8'))
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and _port_is_open(IPC_PORT):
                    time.sleep(0.05)
        except OSError:
            pass

    if _port_is_open(IPC_PORT):
        _kill_stale_core_on_port(IPC_PORT)


def _broadcast_env_change():
    try:
        import ctypes
        HWND_BROADCAST = 0xFFFF
        WM_SETTINGCHANGE = 0x001A
        SMTO_ABORTIFHUNG = 0x0002
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment", SMTO_ABORTIFHUNG, 2000, None
        )
    except Exception:
        pass


def setup_environment(Fore, Style):
    os.makedirs(APP_DIR, exist_ok=True)
    stop_existing_core()

    current_dir = os.path.dirname(os.path.abspath(__file__))
    for file_name in ["cli.py", "core.py"]:
        src = os.path.join(current_dir, file_name)
        dst = os.path.join(APP_DIR, file_name)
        if os.path.exists(src):
            shutil.copy2(src, dst)

    conn = sqlite3.connect(os.path.join(APP_DIR, 'history.db'))
    try:
        conn.execute(
            '''CREATE TABLE IF NOT EXISTS messages
               (id INTEGER PRIMARY KEY AUTOINCREMENT, room_hash TEXT, sender TEXT,
                content TEXT, timestamp DATETIME DEFAULT CURRENT_TIMESTAMP)'''
        )
        try:
            conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS ux_messages ON messages(room_hash, content)')
        except sqlite3.DatabaseError:
            pass
        conn.commit()
    finally:
        conn.close()

    config_path = os.path.join(APP_DIR, 'config.json')
    existing_cfg = {}
    if os.path.exists(config_path):
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    existing_cfg = loaded
        except Exception:
            existing_cfg = {}

    default_name = existing_cfg.get("username") or "Anonim"
    default_color = existing_cfg.get("color") or "GREEN"

    print(Fore.GREEN + "--- YAKISHI AĞI KURULUMU ---")
    prompt = (
        f"Kullanıcı Adın (Mevcut: {default_name}, değiştirmemek için Enter): "
        if existing_cfg
        else "Kullanıcı Adın: "
    )
    entered = input(Fore.GREEN + prompt + Style.RESET_ALL).strip()[:20]
    username = entered or default_name
    existing_cfg.update({"username": username, "color": default_color})
    with open(config_path, 'w', encoding='utf-8') as f:
        json.dump(existing_cfg, f, indent=4)


def register_background_service(Fore):
    try:
        pythonw_path = resolve_pythonw()
        core_script = os.path.join(APP_DIR, "core.py")
        run_command = f'"{pythonw_path}" "{core_script}"'

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r'Software\Microsoft\Windows\CurrentVersion\Run',
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.SetValueEx(key, 'YakishiCore', 0, winreg.REG_SZ, run_command)
        print(Fore.GREEN + "Yakishi Core arka plan servisi başlangıca eklendi.")

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen([pythonw_path, core_script], creationflags=creationflags)
        print(Fore.GREEN + "Arka plan servisi başlatıldı.")
    except Exception as e:
        print(Fore.RED + f"Servis kaydı başarısız: {e}")


def create_launcher(Fore):
    bat_path = os.path.join(APP_DIR, 'TerminalChat.bat')
    with open(bat_path, 'w', encoding='utf-8') as f:
        f.write("@echo off\n")
        f.write("chcp 65001 >nul\n")
        f.write(f'"{sys.executable}" "%~dp0cli.py" %*\n')

    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            r'Environment',
            0,
            winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE,
        ) as key:
            try:
                current_path, reg_type = winreg.QueryValueEx(key, 'PATH')
            except FileNotFoundError:
                current_path, reg_type = "", winreg.REG_EXPAND_SZ

            parts = [p.strip() for p in current_path.split(';') if p.strip()]
            norm_target = os.path.normcase(os.path.normpath(APP_DIR))
            already = any(os.path.normcase(os.path.normpath(p)) == norm_target for p in parts)
            if not already:
                parts.append(APP_DIR)
                new_path = ';'.join(parts)
                winreg.SetValueEx(
                    key,
                    'PATH',
                    0,
                    reg_type if reg_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) else winreg.REG_EXPAND_SZ,
                    new_path,
                )
                _broadcast_env_change()
        print(Fore.GREEN + "TerminalChat komutu kullanıcı PATH'ine eklendi.")
    except Exception as exc:
        print(Fore.YELLOW + f"PATH güncellenemedi ({exc}). Yine de '{bat_path}' ile çalıştırabilirsin.")


def main():
    install_requirements()
    from colorama import init, Fore, Style

    init(autoreset=True)
    os.system('cls' if os.name == 'nt' else 'clear')
    setup_environment(Fore, Style)
    create_launcher(Fore)
    register_background_service(Fore)
    print(Fore.GREEN + "\nKurulum tamamlandı. Yeni bir terminal açıp 'TerminalChat' yazarak girebilirsin.")


if __name__ == "__main__":
    main()
