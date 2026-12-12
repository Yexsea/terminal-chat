# 💬 Yakishi Terminal Chat

**Encrypted chat that lives in your terminal, with a background service that never misses a message.**

**🌐 Language / Dil:** [🇬🇧 English](#-english) · [🇹🇷 Türkçe](#-türkçe)

[![CI](https://github.com/Yexsea/terminal-chat/actions/workflows/ci.yml/badge.svg)](https://github.com/Yexsea/terminal-chat/actions/workflows/ci.yml)
[![License: All Rights Reserved](https://img.shields.io/badge/License-All%20Rights%20Reserved-red.svg)](LICENSE)
![Python](https://img.shields.io/badge/Python-3776AB?style=flat-square&logo=python&logoColor=white)
![WebSocket](https://img.shields.io/badge/WebSocket-TLS-555555?style=flat-square)
![Cryptography](https://img.shields.io/badge/cryptography-Fernet-8B0000?style=flat-square)
![SQLite](https://img.shields.io/badge/SQLite-003B57?style=flat-square&logo=sqlite&logoColor=white)
![Windows](https://img.shields.io/badge/Windows-0078D6?style=flat-square&logo=windows&logoColor=white)

---

## 🇬🇧 English

Type `TerminalChat` in any terminal, pick a contact and start talking. Messages are encrypted on your own computer before they leave it, stored locally as encrypted history, and when the chat window is closed a background service still receives messages and shows a Windows notification.

### Highlights

- **Encrypted on your machine**: messages, sender names and colors are encrypted with a key derived from a password you share with your contact; the relay server only ever forwards ciphertext
- **Hardened by design**: slow, salted key derivation, a locked local service, contacts protected by Windows DPAPI, replay protection and terminal-safe output (see *Security*)
- **Always on**: a windowless background service starts with Windows, subscribes to all saved contact rooms, keeps receiving messages even when no chat window is open
- **Desktop notifications** for new messages while the chat window is closed on that room (in-process Windows 10/11 `ToastGeneric` notifications via `pywinrt` with custom app icon, sound toggle, privacy preview mode, and pure Win32 fallback — zero PowerShell/subprocess triggers)
- **Live presence & timestamps**: see whether your peer is currently online in the room and view local timestamps on messages
- **History**: every conversation is saved locally in SQLite, still encrypted, and shown when you reopen the chat
- **Works offline gracefully**: the service reconnects by itself with instant wake-up when you open a chat
- **One-command install**: a setup script installs dependencies, registers the service and puts `TerminalChat` on your PATH

### Architecture

The app is split into three programs that each do one job.

```mermaid
flowchart LR
    subgraph PC_A["Your computer"]
        CLI_A["cli.py<br/>chat window"] <-->|"token-checked JSON lines<br/>localhost:65432"| CORE_A["core.py<br/>background service"]
        CORE_A --- DB_A[("SQLite<br/>encrypted history")]
        CORE_A -.-> N_A["Windows toast<br/>notifications"]
    end
    subgraph PC_B["Friend's computer"]
        CORE_B["core.py"] <--> CLI_B["cli.py"]
    end
    CORE_A <-->|"WebSocket over TLS<br/>ciphertext only"| R["server.py<br/>relay"]
    R <-->|"WebSocket over TLS<br/>ciphertext only"| CORE_B
```

| Part | Role |
|---|---|
| **`client/cli.py`** | The chat window you type in. Menus for contacts (start chat, delete contact, update password), adding a contact, profile settings, and connection diagnostics. Talks only to the local core service after presenting its secret token. Contacts and their passwords are encrypted with Windows DPAPI. |
| **`client/core.py`** | The background service (runs with `pythonw`, no window). Holds the relay connection, subscribes to saved contact rooms, encrypts/decrypts messages, writes history to SQLite, logs diagnostics to `core.log`, and pops up notifications when a room isn't open. |
| **`client/setup.py`** | Installer: installs dependencies, stops any older running core service cleanly, copies the client to `%LOCALAPPDATA%\Yakishi\Terminal_Chat`, creates the database and launcher (`TerminalChat.bat`), adds the service to Windows startup and registers the folder on your user `PATH`. |
| **`server.py`** | Asyncio WebSocket relay. Forwards each encrypted packet to the other members of the same room and never sees plaintext, names, or keys. Validates rooms/packets, tracks per-room presence, enforces connection/rate limits, and answers HTTP `GET /` health checks (`Yakishi Relay Alive`). |

#### How a message travels

1. You and your friend add each other with the **same room password** (minimum 12 characters).
2. `core.py` runs the password through **scrypt** (slow, memory-hard KDF) and derives an **encryption key** and a **room ID**. The password never leaves your computer.
3. `core.py` joins/subscribes to the room on the relay over a TLS-encrypted WebSocket.
4. When you send a message, `core.py` seals your name, color, and text with **Fernet** (AES-128-CBC + HMAC-SHA256) and sends only the ciphertext.
5. The relay broadcasts the packet to other connected peers in that room.
6. Your friend's `core.py` verifies authenticity, freshness (10-minute replay window; warns if system clocks differ by >60s), and deduplication, saves to SQLite, and prints it in chat or shows a Windows notification.

### Getting started (Windows)

#### Client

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

#### Environment Variables (Optional)

You can override client behavior without editing source files:
- `YAKISHI_RELAY`: custom relay WebSocket URL (default `wss://terminal-chat-t08h.onrender.com`)
- `YAKISHI_IPC_PORT`: local IPC port (default `65432`)
- `YAKISHI_APP_DIR`: custom data/config directory
- `YAKISHI_OPEN_TIMEOUT`: WebSocket handshake timeout in seconds (default `45`)
- `YAKISHI_NO_PROXY`: set to `1` to bypass system HTTP proxy settings

#### Relay server & Render deployment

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

### Troubleshooting

- Check `%LOCALAPPDATA%\Yakishi\Terminal_Chat\core.log` for WebSocket, TLS, DNS, or clock-skew warnings.
- Make sure both computers have accurate system clocks (Windows *Sync now* / NTP), as Fernet rejects packets whose sender clock is >60 seconds ahead.

### Running Tests

```bash
python -m unittest discover -s tests -v
```

### Project structure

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

### Security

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

### Roadmap

- [ ] Per-device keys and forward secrecy (a Double Ratchet style protocol)
- [ ] Offline delivery: keep encrypted messages on the relay until the recipient comes online
- [ ] Linux and macOS support (startup entry, notifications, app folder)
- [ ] An uninstaller

### License

**Copyright (c) 2026 Yakishi (Yexsea). All Rights Reserved.**  
Source code is publicly visible solely for portfolio review and may not be copied, modified, redistributed, or used without written permission. See [LICENSE](LICENSE) for full terms.

---

## 🇹🇷 Türkçe

**Terminalinizde yaşayan uçtan uca şifreli sohbet uygulaması ve hiçbir mesajı kaçırmayan arka plan servisi.**

Herhangi bir terminale `TerminalChat` yazın, rehberinizden bir kişi seçin ve hemen konuşmaya başlayın. Mesajlarınız bilgisayarınızdan çıkmadan önce şifrelenir, yerel geçmişte şifreli olarak saklanır ve sohbet penceresi kapalıyken bile arka plan servisi mesajları almaya devam ederek Windows bildirimi gösterir.

### Öne Çıkan Özellikler

- **Cihazınızda uçtan uca şifreleme**: mesaj içeriği, gönderen adı ve renk bilgisi karşı tarafla paylaştığınız paroladan türetilen anahtarla şifrelenir; relay sunucusu yalnızca şifreli paketleri (ciphertext) iletir
- **Tasarımdan itibaren sıkılaştırılmış güvenlik**: tuzlanmış yavaş anahtar türetme (`scrypt`), kimlik doğrulamalı yerel IPC servisi, Windows DPAPI korumalı kişi rehberi, tekrar oynatma (replay) koruması ve terminal kaçış kodu temizliği (*Güvenlik* tablosuna bakın)
- **Her zaman aktif arka plan servisi**: penceresiz arka plan servisi (`pythonw`) Windows açılışında başlar, kayıtlı tüm odalara abone olur ve hiçbir terminal açık değilken bile mesajları kaçırmaz
- **Yerel masaüstü bildirimleri**: sohbet penceresi kapalıyken veya başka bir odadayken gelen mesajlar için süreç içi (in-process) Windows 10/11 `ToastGeneric` bildirimleri (`pywinrt` + özel uygulama ikonu, ses açma/kapama, gizlilik önizleme modu ve saf Win32 yedeği — PowerShell veya alt süreç tetiklemesi yoktur)
- **Canlı çevrimiçi durumu ve zaman damgaları**: karşı tarafın odada aktif olup olmadığını anlık görün ve mesajları yerel saat damgalarıyla takip edin
- **Şifreli yerel geçmiş**: tüm yazışmalar yerel SQLite veritabanında şifreli biçimde saklanır ve sohbeti tekrar açtığınızda yüklenir
- **Çevrimdışı kesintilere dayanıklı**: bağlantı koptuğunda servis kendiliğinden yeniden bağlanır; sohbet açıldığında uyuyan relay sunucusunu anında uyandırır
- **Tek komutla kurulum**: kurulum betiği bağımlılıkları yükler, arka plan servisini kaydeder ve `TerminalChat` komutunu kullanıcı `PATH` ortam değişkenine ekler

### Mimari

Uygulama her biri tek bir görev üstlenen bileşenlere ayrılmıştır:

| Bileşen | Görevi |
|---|---|
| **`client/cli.py`** | Yazıştığınız terminal arayüzü. Kişi rehberi (sohbet başlatma, kişi silme, şifre güncelleme), yeni kişi/oda ekleme, profil ve bildirim ayarları ile bağlantı tanılama menülerini barındırır. Gizli `ipc.token` anahtarını doğruladıktan sonra yalnızca yerel `core.py` servisiyle konuşur. Kişi listesi ve oda şifreleri Windows DPAPI ile korunur. |
| **`client/core.py`** | Penceresiz arka plan servisi (`pythonw` ile çalışır). Relay bağlantısını açık tutar, kayıtlı kişi odalarına abone olur, mesajları şifreler/çözer, şifreli geçmişi SQLite'a yazar, tanı kayıtlarını `core.log` dosyasına işler ve oda açık değilken Windows bildirimi gösterir. |
| **`client/setup.py`** | Kurulum aracı: bağımlılıkları yükler, çalışan eski `core` servisini temizce durdurur, istemci dosyalarını `%LOCALAPPDATA%\Yakishi\Terminal_Chat` dizinine kopyalar, veritabanını ve `TerminalChat.bat` başlatıcısını oluşturur, servisi Windows başlangıcına ekler ve klasörü kullanıcı `PATH` değişkenine tanımlar. |
| **`server.py`** | `asyncio` tabanlı WebSocket relay sunucusu. Şifreli paketleri aynı odadaki diğer istemcilere iletir; düz metni, kullanıcı adlarını veya şifreleme anahtarlarını asla görmez. Oda/paket formatını doğrular, oda bazlı çevrimiçi sayısını takip eder, hız ve bağlantı sınırlarını uygular ve HTTP `GET /` sağlık kontrollerine (`Yakishi Relay Alive`) yanıt verir. |

#### Mesaj Şifreleme Akışı

1. Siz ve arkadaşınız birbirinizi **aynı oda parolasıyla** (en az 12 karakter) eklersiniz.
2. `core.py`, parolayı **scrypt** (bellek-yoğun, yavaş anahtar türetme fonksiyonu) üzerinden geçirerek bir **şifreleme anahtarı** ve **oda kimliği (room ID)** türetir. Parola bilgisayarınızdan asla dışarı çıkmaz.
3. `core.py`, TLS şifreli WebSocket üzerinden relay sunucusundaki odaya abone olur.
4. Mesaj gönderdiğinizde `core.py`; kullanıcı adınızı, renginizi ve metni **Fernet** (`AES-128-CBC + HMAC-SHA256`) ile mühürler ve sunucuya yalnızca şifreli metni gönderir.
5. Relay sunucusu paketi aynı odadaki diğer bağlı istemcilere yayınlar.
6. Alıcının `core.py` servisi imza bütünlüğünü, tazeliği (10 dakikalık tekrar oynatma penceresi; sistem saatleri >60 sn farklıysa uyarır) ve tekilliği doğrular; SQLite geçmişine kaydeder ve açık sohbet ekranına yazar ya da masaüstü bildirimi gösterir.

### Windows Kurulum ve Kullanım

#### İstemci Kurulumu

```powershell
cd client
python setup.py
```

İstendiğinde görünen adınızı girin (güncellemelerde mevcut `config.json` korunur). Kurulum tamamlandıktan sonra **yeni** bir terminal açıp şu komutu çalıştırın:

```powershell
TerminalChat
```

- **Rehber**: sohbet başlatmak için kişi numarasını girin; silmek için `S<no>`, oda şifresini güncellemek için `P<no>` yazın
- **Yeni Kişi / Oda Ekle**: en az 12 karakterlik ortak parola ile kişi ekleyin (veya otomatik güçlü parola üretmek için boş bırakın)
- **Ayarlar**: **Profil Ayarları** (isim ve renk), **Kişi Sil**, **Kişi Şifresi Değiştir**, **Bildirim Ayarları** (açık/kapalı, gizlilik önizleme modu, bildirim sesi, test bildirimi) ve **Sunucu ve Bağlantı Ayarları** (sunucu uyandırma, özel relay adresi, bağlantı tanılama) için merkezi menü
- **Çıkış**: TerminalChat arayüzünü kapatır
- **Otomatik sunucu uyandırma, keep-alive ve karşılıklı sürüm doğrulama**: `TerminalChat` açıldığında istemci ve sunucu protokol uyumluluğunu çift yönlü doğrular, uyuyan relay sunucusunu uyandırır ve açık kaldığı sürece hafif HTTP keep-alive istekleri gönderir
- **Sohbet içi komutlar**:
  - `/geri` veya `-back`: ana menüye döner
  - `/durum`: relay ve karşı tarafın çevrimiçi durumunu yeniler
  - `/yardim`: sohbet komutlarını listeler
  - `/cikis` veya `-exit`: TerminalChat'ten çıkar

#### Ortam Değişkenleri (İsteğe Bağlı)

Kaynak kodunu değiştirmeden istemci davranışını özelleştirebilirsiniz:
- `YAKISHI_RELAY`: özel WebSocket relay adresi (varsayılan: `wss://terminal-chat-t08h.onrender.com`)
- `YAKISHI_IPC_PORT`: yerel IPC portu (varsayılan: `65432`)
- `YAKISHI_APP_DIR`: özel veri ve yapılandırma dizini
- `YAKISHI_OPEN_TIMEOUT`: WebSocket el sıkışma zaman aşımı süresi, saniye (varsayılan: `45`)
- `YAKISHI_NO_PROXY`: sistem HTTP vekil sunucu (proxy) ayarlarını devre dışı bırakmak için `1` yapın

#### Relay Sunucusu ve Render Kurulumu

```bash
pip install -r requirements.txt
python server.py          # $PORT üzerinde dinler, varsayılan 10000
```

Render dağıtımı için depoda hazır `render.yaml` şablonu bulunur:
- **Build Command**: `pip install -r requirements.txt`
- **Start Command**: `python server.py`
- **Health Check Path**: `/`

Dağıtımdan sonra sunucunun güncel sürümle çalıştığını doğrulamak için:

```bash
curl -i https://<servis-adresiniz>.onrender.com/
# Beklenen yanıt: HTTP/1.1 200 OK ve gövdede "Yakishi Relay Alive (v2.2)"
```

`GET /` isteği `426 Upgrade Required` döndürüyorsa Render eski bir sunucu derlemesini çalıştırıyordur; `main` dalından yeni bir manuel dağıtım (manual deploy) başlatın.

### Sorun Giderme ve Testler

- WebSocket, TLS, DNS veya sistem saati kayması uyarıları için `%LOCALAPPDATA%\Yakishi\Terminal_Chat\core.log` dosyasını inceleyin.
- Fernet, gönderici saati alıcıdan 60 saniyeden fazla ileride olan paketleri reddettiği için her iki bilgisayarın sistem saatinin doğru olduğundan (Windows *Şimdi eşitle* / NTP) emin olun.

Test paketini çalıştırmak için:

```bash
python -m unittest discover -s tests -v
```

### Güvenlik Tablosu

| Tehdit | Koruma Mekanizması |
|---|---|
| Ağ trafiğinin dinlenmesi | WebSocket üzerinde TLS ve her mesajda uçtan uca Fernet (`AES-128-CBC + HMAC-SHA256`) şifrelemesi |
| Relay sunucusu işletmecisi veya sunucu üzerindeki dinleyici | Yalnızca şifreli paketleri ve karma (hash) oda kimliğini görür; kullanıcı adları, renkler ve metin şifreli yükün içindedir |
| Oda kimliğinden parola tahmin etme (brute-force) | Oda kimliği ve anahtar `scrypt` (`N=2^15, r=8`) ile türetilir; her deneme yüksek hesaplama maliyeti gerektirir ve parolalar en az 12 karakterdir |
| Sahte, değiştirilmiş veya tekrar gönderilen mesajlar | Fernet HMAC doğrulama etiketi, 10 dakikalık tazelik penceresi ve yerel SQLite üzerinde tekillik (deduplication) kontrolü |
| Tarayıcı / CSRF / yerel ağdan yetkisiz IPC erişimi | Yerel IPC yalnızca `127.0.0.1` adresini dinler ve `ipc.token` doğrulaması zorunludur |
| Kişi rehberi dosyasının çalınması | Kişiler ve oda şifreleri Windows kullanıcı hesabınıza bağlı **Windows DPAPI** ile şifrelenir |
| Mesaj içinde zararlı terminal kontrol dizileri | Ekrana yazdırmadan önce ANSI kaçış kodları, kontrol karakterleri ve çift yönlü Unicode yönlendirme karakterleri temizlenir |
| Servis dışı bırakma / paket taşkını (flooding) | Paket boyutu sınırı (64 KB), bağlantı başına hız sınırı, maksimum eşzamanlı bağlantı ve oda/istemci limitleri |

> Bu proje kişisel bir çalışmadır ve bağımsız bir kriptografik denetimden geçmemiştir. Bir odanın parolasını bilen herkes o odayı okuyabilir ve mesaj gönderebilir; oda parolalarını güvenli kanallardan paylaşın.

### Lisans

**Copyright (c) 2026 Yakishi (Yexsea). Tüm Hakları Saklıdır (All Rights Reserved).**  
Bu depodaki kaynak kodları yalnızca portföy incelemesi amacıyla görünür durumdadır; yazılı izin olmaksızın kopyalanamaz, değiştirilemez, yeniden dağıtılamaz veya kullanılamaz. Tam koşullar için [LICENSE](LICENSE) dosyasına bakın.
