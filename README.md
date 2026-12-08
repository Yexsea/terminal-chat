# 💬 Yakishi Terminal Chat

**Encrypted chat that lives in your terminal, with a background service that never misses a message.**

Type `TerminalChat` in any terminal, pick a contact and start talking. Messages are encrypted on your own computer before they leave it, stored locally as encrypted history, and when the chat window is closed a background service still receives messages and shows a Windows notification.

![Python](https://img.shields.io/badge/Python-3776AB?style=flat-square&logo=python&logoColor=white)
![WebSocket](https://img.shields.io/badge/WebSocket-TLS-555555?style=flat-square)
![Cryptography](https://img.shields.io/badge/cryptography-Fernet-8B0000?style=flat-square)
![SQLite](https://img.shields.io/badge/SQLite-003B57?style=flat-square&logo=sqlite&logoColor=white)
![Windows](https://img.shields.io/badge/Windows-0078D6?style=flat-square&logo=windows&logoColor=white)

---

## Highlights

- **Encrypted on your machine**: messages, sender names and colors are encrypted with a key derived from a password you share with your contact; the relay server only ever forwards ciphertext
- **Hardened by design**: slow, salted key derivation, a locked local service, contacts protected by Windows DPAPI, replay protection and terminal-safe output (see *Security*)
- **Always on**: a windowless background service starts with Windows, subscribes to all saved contact rooms, keeps receiving messages even when no chat window is open
- **Desktop notifications** for new messages while the chat window is closed on that room (in-process Windows 10/11 `ToastGeneric` notifications via `pywinrt` with custom app icon, sound toggle, privacy preview mode, and pure Win32 fallback — zero PowerShell/subprocess triggers)
- **Live presence & timestamps**: see whether your peer is currently online in the room and view local timestamps on messages
- **History**: every conversation is saved locally in SQLite, still encrypted, and shown when you reopen the chat
- **Works offline gracefully**: the service reconnects by itself with instant wake-up when you open a chat
- **One-command install**: a setup script installs dependencies, registers the service and puts `TerminalChat` on your PATH

## Architecture

The app is split into three programs that each do one job.

```mermaid
flowchart LR
    subgraph PC_A[Your computer]
        CLI_A[cli.py<br/>chat window] <-->|token-checked JSON lines<br/>localhost:65432| CORE_A[core.py<br/>background service]
        CORE_A --- DB_A[(SQLite<br/>encrypted history)]
        CORE_A -.-> N_A[Windows toast<br/>notifications]
    end
    subgraph PC_B[Friend's computer]
        CORE_B[core.py] <--> CLI_B[cli.py]
    end
    CORE_A <-->|WebSocket over TLS<br/>ciphertext only| R[server.py<br/>relay]
    R <-->|WebSocket over TLS<br/>ciphertext only| CORE_B
```

| Part | Role |
|---|---|
| **`client/cli.py`** | The chat window you type in. Menus for contacts (start chat, delete contact, update password), adding a contact, profile settings, and connection diagnostics. Talks only to the local core service after presenting its secret token. Contacts and their passwords are encrypted with Windows DPAPI. |
| **`client/core.py`** | The background service (runs with `pythonw`, no window). Holds the relay connection, subscribes to saved contact rooms, encrypts/decrypts messages, writes history to SQLite, logs diagnostics to `core.log`, and pops up notifications when a room isn't open. |
| **`client/setup.py`** | Installer: installs dependencies, stops any older running core service cleanly, copies the client to `%LOCALAPPDATA%\Yakishi\Terminal_Chat`, creates the database and launcher (`TerminalChat.bat`), adds the service to Windows startup and registers the folder on your user `PATH`. |
| **`server.py`** | Asyncio WebSocket relay. Forwards each encrypted packet to the other members of the same room and never sees plaintext, names, or keys. Validates rooms/packets, tracks per-room presence, enforces connection/rate limits, and answers HTTP `GET /` health checks (`Yakishi Relay Alive`). |

### How a message travels

1. You and your friend add each other with the **same room password** (minimum 12 characters).
2. `core.py` runs the password through **scrypt** (slow, memory-hard KDF) and derives an **encryption key** and a **room ID**. The password never leaves your computer.
3. `core.py` joins/subscribes to the room on the relay over a TLS-encrypted WebSocket.
4. When you send a message, `core.py` seals your name, color, and text with **Fernet** (AES-128-CBC + HMAC-SHA256) and sends only the ciphertext.
5. The relay broadcasts the packet to other connected peers in that room.
6. Your friend's `core.py` verifies authenticity, freshness (10-minute replay window; warns if system clocks differ by >60s), and deduplication, saves to SQLite, and prints it in chat or shows a Windows notification.

## Getting started (Windows)

### Client

```powershell
cd client
python setup.py
```

Enter a display name when asked (existing `config.json` is preserved on upgrades). After setup, open a **new** terminal and run:

```powershell
TerminalChat
```

- **Rehber**: choose a contact number to chat, `S<no>` to delete, `P<no>` to update password
- **Yeni Kişi / Oda Ekle**: add a contact with a shared password of at least 12 characters (or leave empty to auto-generate one)
- **Ayarlar**: centralized menu for **Profil Ayarları** (name & color), **Kişi Sil**, **Kişi Şifresi Değiştir**, **Bildirim Ayarları** (on/off, privacy preview toggle, sound, test notification), and **Sunucu ve Bağlantı Ayarları** (wake-up, custom relay URL, diagnostics)
- **Çıkış**: close TerminalChat
- **Automatic relay wake-up, keep-alive & mutual version verification**: when `TerminalChat` starts, it verifies client/server protocol compatibility in both directions, wakes the relay if sleeping, and keeps sending lightweight HTTP keep-alive pings while open
- **Inside chat**:
  - `/geri` or `-back`: return to the main menu
  - `/durum`: refresh relay & peer status
  - `/yardim`: list chat commands
  - `/cikis` or `-exit`: close TerminalChat

### Environment Variables (Optional)

You can override client behavior without editing source files:
- `YAKISHI_RELAY`: custom relay WebSocket URL (default `wss://terminal-chat-t08h.onrender.com`)
- `YAKISHI_IPC_PORT`: local IPC port (default `65432`)
- `YAKISHI_APP_DIR`: custom data/config directory
- `YAKISHI_OPEN_TIMEOUT`: WebSocket handshake timeout in seconds (default `45`)
- `YAKISHI_NO_PROXY`: set to `1` to bypass system HTTP proxy settings

### Relay server & Render deployment

```bash
pip install -r requirements.txt
python server.py          # listens on $PORT, default 10000
```

A `render.yaml` blueprint is included for Render:
- **Build Command**: `pip install -r requirements.txt`
- **Start Command**: `python server.py`
- **Health Check Path**: `/`

After deploying, verify the relay is running the latest code by checking:

```bash
curl -i https://<your-service>.onrender.com/
# Expected: HTTP/1.1 200 OK and body "Yakishi Relay Alive (v2.2)"
```

If `GET /` returns `426 Upgrade Required`, Render is running an older/misconfigured server build and needs a fresh manual deploy from `main`.

## Troubleshooting

- Check `%LOCALAPPDATA%\Yakishi\Terminal_Chat\core.log` for WebSocket, TLS, DNS, or clock-skew warnings.
- Make sure both computers have accurate system clocks (Windows *Sync now* / NTP), as Fernet rejects packets whose sender clock is >60 seconds ahead.

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## Project structure

```
├── server.py               # WebSocket relay
├── requirements.txt        # Relay dependency: websockets
├── render.yaml             # Render deployment blueprint
├── tests/
│   └── test_e2e.py         # Relay, E2E encryption, IPC & UTF-8 tests
└── client/
    ├── requirements.txt    # Client dependencies
    ├── setup.py            # Windows installer
    ├── core.py             # Background service: relay, crypto, history, notifications
    └── cli.py              # Terminal UI
```

The interface text is in Turkish.

## Security

| Threat | Protection |
|---|---|
| Someone reads the traffic | TLS on the WebSocket, and every message is end-to-end encrypted with Fernet |
| The relay operator or a spy on the relay | Sees only ciphertext and a room ID; names, colors and text are inside the encryption |
| Guessing the password from the room ID | Room ID and key both come from scrypt (`N=2^15, r=8`), so every guess is slow; passwords must be 12+ characters or generated |
| Forged, altered or replayed messages | Fernet authentication tag, 10-minute freshness window, and duplicate detection in local SQLite |
| Browser/CSRF/remote local access | Local IPC binds exclusively to `127.0.0.1` and requires `ipc.token` (protects against network/browser attacks; files in `%LOCALAPPDATA%` remain accessible to programs running under the same OS user) |
| Stolen contact list | Contacts are encrypted with Windows DPAPI, tied to your Windows account |
| Malicious text in messages | Terminal escape codes, control characters and bidirectional-override characters are removed before printing |
| Flooding | Packet size limits, per-connection rate limits, max connections, and room/peer caps on the relay |

This is a personal project and has not been independently audited. Anyone who knows a room's password can read that room and write in it, so share passwords privately.

## Roadmap

- [ ] Per-device keys and forward secrecy (a Double Ratchet style protocol)
- [ ] Offline delivery: keep encrypted messages on the relay until the recipient comes online
- [ ] Linux and macOS support (startup entry, notifications, app folder)
- [ ] An uninstaller
