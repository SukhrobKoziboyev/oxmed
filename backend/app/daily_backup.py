"""v13.53: KUNLIK ZAXIRA — har kuni (standart 22:00, Toshkent) bazaning to'liq nusxasi bot orqali Telegram'ga.

* Baza: PostgreSQL — pg_dump (to'liq SQL); dev/sinovda SQLite — iterdump.
* Siqiladi (gzip) va PAROL BILAN SHIFRLANADI (AES-256-CBC, PBKDF2-SHA256, 200 000 marta) — openssl bilan mos:
      openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -md sha256 -in FAYL.enc -out zaxira.sql.gz
  Parol faqat serverdagi .env da (BACKUP_PASSWORD) — Sukhrob o'zi biladi. Parol bo'lmasa zaxira YUBORILMAYDI.
* Kimga: .env → BACKUP_TG_IDS (vergul bilan); bo'lmasa — Telegram bot oynasidagi "Bot orqali guruhga yozish"
  ro'yxatidagi ID'lar (tg_writer_ids). Ular botda bir marta Start bosgan bo'lishi kerak.
* Serverda faqat oxirgi BACKUP_KEEP (standart 3) ta nusxa — BACKUP_DIR (standart /var/backups/oxmed, sayt
  papkasidan TASHQARIDA, 700). Eskisi o'zi o'chadi. BACKUP_KEEP=0 — serverda umuman saqlanmaydi.
* Xato bo'lsa 10 daqiqadan keyin qayta urinadi (3 marta), keyin qabul qiluvchiga "zaxira olinmadi" xabari.
* Qo'lda: botga shaxsiy /zaxira (faqat qabul qiluvchilar) yoki Dasturchi sahifasi → 🛡️ Zaxira → "Hozir yuborish".
"""
import datetime
import gzip
import hashlib
import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path

from sqlalchemy import func

from . import models
from .database import SessionLocal, engine
from .utils import now_uz

log = logging.getLogger("oxmed.backup")
BACKEND = Path(__file__).resolve().parents[1]
STATE_FILE = BACKEND / ".last_backup.json"
ITER = 200000
TG_LIMIT = 48 * 1024 * 1024          # Telegram bot fayl chegarasi 50 MB
_lock = threading.Lock()


# ----------------------------------------------------------------------------- sozlamalar
def cfg() -> dict:
    t = (os.getenv("BACKUP_TIME") or "22:00").strip()
    try:
        hh, mm = [int(x) for x in t.split(":")]
        assert 0 <= hh < 24 and 0 <= mm < 60
    except Exception:  # noqa: BLE001
        hh, mm, t = 22, 0, "22:00"
    try:
        keep = max(0, min(30, int(os.getenv("BACKUP_KEEP", "3"))))
    except ValueError:
        keep = 3
    return {"time": f"{hh:02d}:{mm:02d}", "mins": hh * 60 + mm, "keep": keep,
            "dir": Path(os.getenv("BACKUP_DIR") or "/var/backups/oxmed"),
            "has_password": bool((os.getenv("BACKUP_PASSWORD") or "").strip()),
            "enabled": os.getenv("BACKUP_ENABLED", "1") != "0"}


def recipients(db) -> list:
    env = [x.strip() for x in (os.getenv("BACKUP_TG_IDS") or "").split(",") if x.strip().lstrip("-").isdigit()]
    if env:
        return env
    s = db.query(models.Settings).first()
    v = getattr(s, "tg_writer_ids", None) if s else None
    return [str(x).strip() for x in (v if isinstance(v, list) else []) if str(x).strip().isdigit()]


def _state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:  # noqa: BLE001
        return {}


def _save_state(st: dict) -> None:
    try:
        STATE_FILE.write_text(json.dumps(st, ensure_ascii=False))
        os.chmod(STATE_FILE, 0o600)
    except Exception:  # noqa: BLE001
        log.exception("backup state")


# ----------------------------------------------------------------------------- baza nusxasi
_SYS_DIRS = ["/usr/bin", "/usr/local/bin", "/usr/sbin", "/sbin", "/bin", "/opt/homebrew/bin"]


def _find(name: str) -> str:
    """Xizmat (systemd) PATH'ida tizim papkalari bo'lmasligi mumkin — dasturni o'zimiz qidiramiz."""
    import glob
    import shutil
    p = shutil.which(name)
    if p:
        return p
    for d in _SYS_DIRS + sorted(glob.glob("/usr/lib/postgresql/*/bin"), reverse=True):
        c = os.path.join(d, name)
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return name


def dump_db() -> bytes:
    url = engine.url
    if url.get_backend_name() == "sqlite":
        import sqlite3
        con = sqlite3.connect(url.database)
        try:
            return ("\n".join(con.iterdump()) + "\n-- OXMED sqlite dump complete\n").encode()
        finally:
            con.close()
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join([env.get("PATH", "")] + _SYS_DIRS)
    if url.password:
        env["PGPASSWORD"] = str(url.password)      # parol buyruq qatorida ko'rinmasin
    cmd = [_find("pg_dump"), "--no-owner", "--no-privileges", "-d", url.database]
    if url.host:
        cmd += ["-h", url.host]
    if url.port:
        cmd += ["-p", str(url.port)]
    if url.username:
        cmd += ["-U", url.username]
    errs = []
    for c, e in ((cmd, env), ([_find("runuser"), "-u", "postgres", "--", _find("pg_dump"), "--no-owner", "--no-privileges", url.database], None)):
        if e is None and (not hasattr(os, "geteuid") or os.geteuid() != 0):
            continue
        try:
            r = subprocess.run(c, env=e, capture_output=True, timeout=600)
        except Exception as ex:  # noqa: BLE001
            errs.append(str(ex)[:150])
            continue
        if r.returncode == 0 and b"PostgreSQL database dump complete" in r.stdout[-400:]:
            return r.stdout
        errs.append((r.stderr or b"").decode(errors="ignore").strip()[:150] or f"kod {r.returncode}")
    raise RuntimeError("pg_dump ishlamadi: " + " | ".join(errs))


# ----------------------------------------------------------------------------- shifrlash (openssl bilan mos)
def _kdf(pw: str, salt: bytes):
    k = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, ITER, 48)
    return k[:32], k[32:]


def encrypt(data: bytes, pw: str) -> bytes:
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    salt = os.urandom(8)
    key, iv = _kdf(pw, salt)
    p = padding.PKCS7(128).padder()
    raw = p.update(data) + p.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return b"Salted__" + salt + enc.update(raw) + enc.finalize()


def decrypt(blob: bytes, pw: str) -> bytes:
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    if blob[:8] != b"Salted__":
        raise ValueError("Bu OXMED zaxira fayli emas")
    key, iv = _kdf(pw, blob[8:16])
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    raw = dec.update(blob[16:]) + dec.finalize()
    u = padding.PKCS7(128).unpadder()
    return u.update(raw) + u.finalize()


# ----------------------------------------------------------------------------- tayyorlash va yuborish
def _stats(db) -> dict:
    try:
        return {"students": db.query(func.count(models.Student.id)).scalar() or 0,
                "payments": db.query(func.count(models.Payment.id)).scalar() or 0,
                "sum": int(db.query(func.coalesce(func.sum(models.Payment.amount), 0)).scalar() or 0)}
    except Exception:  # noqa: BLE001
        return {}


def make_backup(db) -> dict:
    pw = (os.getenv("BACKUP_PASSWORD") or "").strip()
    if not pw:
        raise RuntimeError("Zaxira paroli (BACKUP_PASSWORD) serverga kiritilmagan")
    raw = dump_db()
    gz = gzip.compress(raw, compresslevel=9, mtime=0)
    data = encrypt(gz, pw)
    now = now_uz()
    return {"name": f"oxmed_zaxira_{now.strftime('%Y-%m-%d_%H%M%S')}.sql.gz.enc", "data": data,
            "raw": len(raw), "size": len(data), "at": now, "stats": _stats(db)}


def save_local(b: dict, c: dict = None) -> str:
    c = c or cfg()
    if c["keep"] <= 0:
        return "serverda saqlanmadi"
    try:
        c["dir"].mkdir(parents=True, exist_ok=True)
        os.chmod(c["dir"], 0o700)
        p = c["dir"] / b["name"]
        p.write_bytes(b["data"])
        os.chmod(p, 0o600)
        old = sorted(c["dir"].glob("oxmed_zaxira_*.sql.gz.enc"))
        for x in old[:-c["keep"]]:
            x.unlink()
        return f"serverda oxirgi {c['keep']} ta"
    except Exception as e:  # noqa: BLE001
        log.exception("backup save")
        return f"serverga yozilmadi ({str(e)[:60]})"


def _mb(n: int) -> str:
    return f"{n / 1024 / 1024:.1f} MB" if n >= 1024 * 1024 else f"{max(1, n // 1024)} KB"


def send(to: list = None, manual: bool = False) -> str:
    """Zaxira tayyorlab qabul qiluvchilarga yuboradi. Natija matnini qaytaradi (xato bo'lsa — exception)."""
    from . import telegram_bot as tg
    with _lock:
        db = SessionLocal()
        try:
            ids = to or recipients(db)
            if not tg.token():
                raise RuntimeError("Telegram bot tokeni yo'q")
            if not ids:
                raise RuntimeError("Qabul qiluvchi yo'q (BACKUP_TG_IDS yoki bot oynasidagi yozuvchi ID)")
            b = make_backup(db)
        finally:
            db.close()
        if b["size"] > TG_LIMIT:
            raise RuntimeError(f"Fayl juda katta ({_mb(b['size'])}) — Telegram 50 MB gacha qabul qiladi")
        where = save_local(b)
        st = b["stats"]
        cap = (f"🛡️ <b>OXMED zaxirasi</b>{' (qo‘lda)' if manual else ''}\n"
               f"📅 {b['at'].strftime('%d.%m.%Y %H:%M')}\n"
               + (f"👥 O'quvchilar: {st['students']} • 💳 To'lovlar: {st['payments']}\n" if st else "")
               + f"📦 {_mb(b['size'])} (baza {_mb(b['raw'])}) • 🔒 parol bilan qulflangan\n\n"
               "Ochish (Mac Terminal):\n<code>openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -md sha256 "
               f"-in {b['name']} -out zaxira.sql.gz</code>")
        ok, bad = 0, []
        for cid in ids:
            try:
                tg.api("sendDocument", {"chat_id": cid, "caption": cap, "parse_mode": "HTML"},
                       files={"document": (b["name"], b["data"], "application/octet-stream")}, timeout=180)
                ok += 1
            except Exception as e:  # noqa: BLE001
                bad.append(f"{cid}: {str(e)[:80]}")
        if not ok:
            raise RuntimeError("Telegram'ga yuborilmadi — " + "; ".join(bad))
        return f"{_mb(b['size'])} → {ok} kishiga yuborildi; {where}" + (f"; xato: {'; '.join(bad)}" if bad else "")


def _notify_fail(text: str) -> None:
    from . import telegram_bot as tg
    db = SessionLocal()
    try:
        ids = recipients(db)
    finally:
        db.close()
    for cid in ids:
        try:
            tg.api("sendMessage", {"chat_id": cid, "text": f"❌ <b>OXMED zaxirasi olinmadi</b>\n{text}", "parse_mode": "HTML"}, timeout=20)
        except Exception:  # noqa: BLE001
            pass


def tick() -> None:
    """Har 20 soniyada (bot jadvali) chaqiriladi: vaqti kelsa — kuniga bir marta zaxira."""
    c = cfg()
    if not c["enabled"]:
        return
    now = now_uz()
    today = now.strftime("%Y-%m-%d")
    if now.hour * 60 + now.minute < c["mins"]:
        return
    st = _state()
    if st.get("day") == today:
        return
    if st.get("fail_day") == today and time.time() - st.get("try_at", 0) < 600:
        return                       # xatodan keyin 10 daqiqa kutadi
    try:
        res = send()
        st = {"day": today, "result": res, "at": int(time.time() * 1000), "ok": True}
    except Exception as e:  # noqa: BLE001
        log.exception("backup")
        fails = (st.get("fails", 0) + 1) if st.get("fail_day") == today else 1
        st.update({"fail_day": today, "fails": fails, "try_at": time.time(), "result": f"Xato: {str(e)[:200]}",
                   "at": int(time.time() * 1000), "ok": False})
        if fails >= 3:
            st["day"] = today
            _notify_fail(str(e)[:300])
    _save_state(st)


def status() -> dict:
    c = cfg()
    db = SessionLocal()
    try:
        n = len(recipients(db))
    finally:
        db.close()
    files = []
    try:
        files = [{"name": p.name, "size": p.stat().st_size} for p in sorted(c["dir"].glob("oxmed_zaxira_*.sql.gz.enc"))[-10:]]
    except Exception:  # noqa: BLE001
        pass
    st = _state()
    return {"time": c["time"], "keep": c["keep"], "dir": str(c["dir"]), "has_password": c["has_password"],
            "enabled": c["enabled"], "recipients": n, "last": st, "files": files}


def send_async(to: list = None, manual: bool = True, on_done=None) -> None:
    def run():
        try:
            res = send(to, manual=manual)
            st = _state()
            st.update({"result": res, "at": int(time.time() * 1000), "ok": True, "manual": True})
            _save_state(st)
        except Exception as e:  # noqa: BLE001
            res = f"Xato: {str(e)[:200]}"
            st = _state()
            st.update({"result": res, "at": int(time.time() * 1000), "ok": False, "manual": True})
            _save_state(st)
        if on_done:
            try:
                on_done(res)
            except Exception:  # noqa: BLE001
                pass
    threading.Thread(target=run, daemon=True, name="oxmed-backup").start()
