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
OPTIONAL_PACKAGES = ["winotify"]

APP_DIR = os.environ.get('YAKISHI_APP_DIR') or os.path.join(
    os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'),
    'Yakishi',
    'Terminal_Chat',
)
IPC_HOST = '127.0.0.1'
IPC_PORT = int(os.environ.get('YAKISHI_IPC_PORT', 65432))


def install_requirements():
    print("[*] Sistem kütüphaneleri kontrol ediliyor...")
    for package in REQUIRED_PACKAGES:
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", package, "--quiet"])
        except Exception:
            print(f"[-] HATA: '{package}' kurulamadı. İnternet bağlantını ve Python pip kurulumunu kontrol et.")
            sys.exit(1)

    for package in OPTIONAL_PACKAGES:
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", package, "--quiet"])
        except Exception:
            print(f"[!] Not: İsteğe bağlı '{package}' kurulamadı; masaüstü bildirimleri olmadan devam ediliyor.")


def resolve_pythonw():
    candidate = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if os.path.exists(candidate):
        return candidate
    return sys.executable


def stop_existing_core():
    token_path = os.path.join(APP_DIR, 'ipc.token')
    if not os.path.exists(token_path):
        return
    try:
        with open(token_path, 'r', encoding='utf-8') as f:
            token = f.read().strip()
        if not token:
            return
        with socket.create_connection((IPC_HOST, IPC_PORT), timeout=1.5) as sock:
            sock.sendall((json.dumps({"type": "hello", "token": token}) + "\n").encode('utf-8'))
            sock.sendall((json.dumps({"type": "shutdown"}) + "\n").encode('utf-8'))
        time.sleep(0.5)
    except OSError:
        pass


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
        print(Fore.GREEN + "[+] Yakishi Core arka plan servisi başlangıca eklendi.")

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen([pythonw_path, core_script], creationflags=creationflags)
        print(Fore.GREEN + "[+] Arka plan servisi başlatıldı.")
    except Exception as e:
        print(Fore.RED + f"[-] Servis kaydı başarısız: {e}")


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
        print(Fore.GREEN + "[+] TerminalChat komutu kullanıcı PATH'ine eklendi.")
    except Exception as exc:
        print(Fore.YELLOW + f"[!] PATH güncellenemedi ({exc}). Yine de '{bat_path}' ile çalıştırabilirsin.")


def main():
    install_requirements()
    from colorama import init, Fore, Style

    init(autoreset=True)
    os.system('cls' if os.name == 'nt' else 'clear')
    setup_environment(Fore, Style)
    create_launcher(Fore)
    register_background_service(Fore)
    print(Fore.GREEN + "\n[✓] Kurulum Tamamlandı! Yeni bir terminal açıp 'TerminalChat' yazarak girebilirsin.")


if __name__ == "__main__":
    main()
