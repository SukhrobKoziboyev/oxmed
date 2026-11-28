"""v13.37: TELEGRAM BOT — maktab yo'qlamasi natijasini yopiq guruhga yuboradi.

* Token FAQAT serverdagi .env da: TELEGRAM_BOT_TOKEN=... (hech qayerda chiqarilmaydi, jurnalga yozilmaydi).
* Guruhni ulash: rahbar dasturda "Ulash kodi"ni oladi → guruh egasi `/ulash 123456` yozadi (kod 24 soat, bir marta).
* Har kuni belgilangan vaqtda (Toshkent, tanlangan hafta kunlari) bugungi yo'qlama PDF'i guruhga tashlanadi
  (kechikkanlar va kelmaganlar — dasturdagi PDF bilan bir xil). Yo'qlama umuman qilinmagan kun — yuborilmaydi.
* Guruhda: /holat — hozir nechta keldi/kelmadi/belgilanmagan; /pdf [sana] — PDF; xabar ostidagi tugmalar.
* Bot faqat ULANGAN guruhga javob beradi. Hisob-kitobga hech qanday aloqasi yo'q (faqat o'qiydi).
* Kelajakda FaceID qurilmasi yo'qlamani o'zi belgilasa ham — bot shu ma'lumotdan yuboraveradi.
"""
import datetime
import json
import logging
import os
import random
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from . import models
from .database import SessionLocal
from .utils import now_uz, now_timestamp_ms
from .pdf_mini import attendance_pdf, date_txt

log = logging.getLogger("oxmed.tgbot")
API = (os.getenv("TELEGRAM_API_URL") or "https://api.telegram.org").rstrip("/")
DEFAULT_TIME = "09:00"
DEFAULT_DAYS = [0, 1, 2, 3, 4, 5]          # Dushanba–Shanba
LATE_WINDOW_MIN = 180                       # server o'chib qolgan bo'lsa — vaqtdan 3 soat ichida baribir yuboriladi
UZ_WEEK = ["Dushanba", "Seshanba", "Chorshanba", "Payshanba", "Juma", "Shanba", "Yakshanba"]
_state = {"me": None, "me_at": 0, "last_poll_ok": 0, "last_error": None, "running": False, "pdf_at": {}, "fail": 0,
          "seen": [], "priv_at": {}}   # v13.38: takroriy javoblardan himoya
_lock_fh = None


def token() -> str:
    return (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()


class TgError(Exception):
    pass


def _multipart(fields: dict, files: dict):
    b = uuid.uuid4().hex
    out = bytearray()
    for k, v in fields.items():
        if v is None:
            continue
        out += f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n".encode() + str(v).encode() + b"\r\n"
    for k, (name, data, ctype) in files.items():
        out += (f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{name}\"\r\n"
                f"Content-Type: {ctype}\r\n\r\n").encode() + data + b"\r\n"
    out += f"--{b}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={b}"


def api(method: str, params: dict = None, files: dict = None, timeout: float = 30):
    tok = token()
    if not tok:
        raise TgError("Bot tokeni serverga kiritilmagan")
    url = f"{API}/bot{tok}/{method}"
    if files:
        fields = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in (params or {}).items()}
        body, ctype = _multipart(fields, files)
    else:
        body, ctype = json.dumps(params or {}).encode(), "application/json"
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read().decode() or "{}")
        except Exception:  # noqa: BLE001
            data = {"ok": False, "description": f"HTTP {e.code}"}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise TgError("Telegram bilan aloqa yo'q") from e
    if not data.get("ok"):
        raise TgError(str(data.get("description") or "Telegram xatosi")[:200])
    return data.get("result")


def get_me(force=False):
    if not token():
        return None
    if force or not _state["me"] or time.time() - _state["me_at"] > 600:
        try:
            _state["me"] = api("getMe", timeout=10)
            _state["me_at"] = time.time()
        except TgError as e:
            _state["last_error"] = str(e)
            return None
    return _state["me"]


# ---------------------------------------------------------------------------
# Yo'qlama ma'lumoti (dasturdagi maktab yo'qlamasi bilan bir xil manba)
# ---------------------------------------------------------------------------
def _cls_key(c):
    c = (c or "").strip()
    num = "".join(ch for ch in c if ch.isdigit())
    return (int(num) if num else 99, c.lower())


def attendance_report(db, date: str = None) -> dict:
    from .routers import school_attendance as sa
    date = date or sa._today()
    dl = sa._day_deadline(db, date)
    if sa._normalize_day(db, date, dl):
        db.commit()
    marks = {a.student_id: a for a in db.query(models.SchoolAttendance).filter(models.SchoolAttendance.date == date).all()}
    late, absent = [], []
    counts = {"total": 0, "present": 0, "late": 0, "absent": 0, "none": 0}
    for st in sa._students(db):
        a = marks.get(st.id)
        counts["total"] += 1
        stt = a.status if a else None
        counts[stt or "none"] += 1
        row = {"last_name": st.last_name, "first_name": st.first_name, "class_name": st.class_name or "",
               "time": a.time if a else None, "reason": a.reason if a else None, "late_min": 0}
        if stt == "late":
            row["late_min"] = max(0, sa._mins(a.time) - sa._mins(a.deadline or dl)) if a.time else 0
            late.append(row)
        elif stt == "absent":
            absent.append(row)
    late.sort(key=lambda r: (r["time"] or "", r["last_name"].lower()))
    absent.sort(key=lambda r: (_cls_key(r["class_name"]), r["last_name"].lower(), r["first_name"].lower()))
    return {"date": date, "today": sa._today(), "weekday": UZ_WEEK[datetime.date.fromisoformat(date).weekday()],
            "deadline": dl, "now": now_uz().strftime("%H:%M"), "counts": counts, "late": late, "absent": absent}


def _bar(p: float) -> str:
    n = max(0, min(10, round(p / 10)))
    return "▰" * n + "▱" * (10 - n)


def status_text(rep: dict) -> str:
    c = rep["counts"]
    came = c["present"] + c["late"]
    marked = came + c["absent"]
    pct = round(marked * 100 / c["total"]) if c["total"] else 0
    now = f" · 🕐 Hozir: <b>{rep['now']}</b>" if rep["date"] == rep["today"] else ""
    lines = [f"<b>📋 Yo'qlama — {date_txt(rep['date'])}, {rep['weekday']}</b>",
             f"⏰ Dars boshlanishi: <b>{rep['deadline']}</b>{now}", "",
             f"👥 Jami o'quvchilar: <b>{c['total']}</b>",
             f"✅ Yo'qlamadan o'tdi (keldi): <b>{came}</b>  <i>(vaqtida {c['present']} · kechikib {c['late']})</i>",
             f"❌ Kelmadi: <b>{c['absent']}</b>",
             f"⏳ Hali o'tmagan (belgilanmagan): <b>{c['none']}</b>", "",
             f"{_bar(pct)} {pct}% belgilandi"]
    return "\n".join(lines)


KB = {"inline_keyboard": [[{"text": "🔄 Yangilash", "callback_data": "st"}, {"text": "📄 PDF yuklab olish", "callback_data": "pdf"}],
                          [{"text": "📅 Kechagi PDF", "callback_data": "pdfy"}]]}
KB_PDF = {"inline_keyboard": [[{"text": "📊 Hozirgi holat", "callback_data": "pop"}, {"text": "🔄 Yangi PDF", "callback_data": "pdf"}]]}
def popup_text(rep: dict) -> str:
    """Tugma bosilganda chiqadigan qisqa oyna (Telegram cheklovi — 200 belgi)."""
    c = rep["counts"]
    came = c["present"] + c["late"]
    t = (f"📋 {date_txt(rep['date'])}" + (f", {rep['now']}" if rep["date"] == rep["today"] else "") + "\n"
         f"✅ O'tdi: {came} (kechikib {c['late']})\n❌ Kelmadi: {c['absent']}\n⏳ Hali o'tmagan: {c['none']}\n👥 Jami: {c['total']}")
    return t[:200]


# v13.39: botning o'zida (shaxsiy chatda) yozish maydoni ostidagi doimiy tugmalar
REPLY_KB = {"keyboard": [[{"text": "📊 Hozirgi holat"}], [{"text": "📄 Bugungi PDF"}, {"text": "📅 Kechagi PDF"}]],
            "resize_keyboard": True, "is_persistent": True, "input_field_placeholder": "Tugmani bosing"}
# v13.42: guruhga yozish huquqi bor odam uchun — qo'shimcha tugma
REPLY_KB_W = {**REPLY_KB, "keyboard": REPLY_KB["keyboard"] + [[{"text": "✍️ Guruhga xabar yozish"}]]}


def _is_writer(uid) -> bool:
    return str(uid) in _state.get("writers", set())


def _kb(uid):
    return REPLY_KB_W if _is_writer(uid) else REPLY_KB
CANCEL_KB = {"keyboard": [[{"text": "✖ Bekor qilish"}]], "resize_keyboard": True, "is_persistent": True,
             "input_field_placeholder": "Guruhga yuboriladigan xabar…"}
BTN_ACTIONS = {"📊 Hozirgi holat": "/holat", "📄 Bugungi PDF": "/pdf", "📅 Kechagi PDF": "/pdf kecha",
               "✍️ Guruhga xabar yozish": "/xabar", "✖ Bekor qilish": "/bekor"}
COMPOSE_TTL = 600     # "guruhga xabar" rejimi 10 daqiqa
LINK_PENDING_TTL = 600


def _link(db, s, chat_id: str, title: str):
    s.tg_chat_id, s.tg_chat_title = str(chat_id), (title or "")[:255]
    s.tg_link_code = s.tg_link_exp = None
    if s.tg_enabled is None:
        s.tg_enabled = True
    if not s.tg_send_time:
        s.tg_send_time = DEFAULT_TIME
    db.commit()


def _code_ok(s, arg: str) -> bool:
    code = "".join(ch for ch in (arg or "") if ch.isdigit())
    return bool(s and s.tg_link_code and code and code == s.tg_link_code and (s.tg_link_exp or 0) > now_timestamp_ms())


def _is_member(group_id: str, user_id) -> bool:
    """v13.40: foydalanuvchi ulangan guruhning ADMINImi (egasi yoki admin) — 5 daqiqa eslab qolinadi.
    Bot natijalarni faqat adminlarga ko'rsatadi (oddiy a'zolar va begonalarga — yo'q)."""
    if not user_id:
        return False
    if str(user_id) in _state.get("allow", set()) or str(user_id) in _state.get("writers", set()):   # rahbar ruxsat bergan ID
        return True
    cache = _state.setdefault("members", {})
    k = (group_id, user_id)
    if k in cache and time.time() - cache[k][1] < 300:
        return cache[k][0]
    try:
        st = (api("getChatMember", {"chat_id": group_id, "user_id": user_id}, timeout=10) or {}).get("status")
        ok = st in ("creator", "administrator")
    except TgError:
        ok = False
    cache[k] = (ok, time.time())
    return ok


def cleanup_group(chat_id: str) -> str:
    """v13.43: guruhdagi bot qadagan xabar(lar)ni — avvalgi tugmalar menyusini — qadashdan olib, o'chiradi.
    Faqat BOTNING o'z xabarlari o'chiriladi (boshqa odamlarning xabarlariga tegilmaydi)."""
    me = get_me(force=True) or {}
    n, err = 0, None
    for _ in range(5):
        pm = (api("getChat", {"chat_id": chat_id}, timeout=10) or {}).get("pinned_message")
        if not pm or (pm.get("from") or {}).get("id") != me.get("id"):
            break
        mid = pm["message_id"]
        try:
            api("unpinChatMessage", {"chat_id": chat_id, "message_id": mid})
        except TgError as e:
            err = str(e)
        try:
            api("deleteMessage", {"chat_id": chat_id, "message_id": mid})
            n += 1
        except TgError as e:
            err = str(e)
            break
    if n:
        return f"Guruhdan bot xabari o'chirildi ({n} ta)"
    return f"O'chiriladigan bot xabari topilmadi" + (f" ({err})" if err else "")


def pdf_name(date: str) -> str:
    y, m, d = date.split("-")
    return f"yo'qlama_{d}.{m}.{y}.pdf"


def send_report(db, chat_id: str, date: str = None, auto: bool = False, group: bool = False) -> str:
    """PDF yuboradi. Qaytaradi: natija matni (jurnal/dastur uchun).
    v13.43: GURUHGA (group=True) — faqat PDF faylning o'zi: matnsiz, tugmasiz; yo'qlama qilinmagan kun — hech narsa yuborilmaydi."""
    rep = attendance_report(db, date)
    c = rep["counts"]
    marked = c["present"] + c["late"] + c["absent"]
    if group:
        if not marked:
            return "Yo'qlama qilinmagan — yuborilmadi"
        api("sendDocument", {"chat_id": chat_id},
            files={"document": (pdf_name(rep["date"]), attendance_pdf(rep), "application/pdf")}, timeout=60)
        return f"PDF yuborildi: {len(rep['late'])} kechikkan, {len(rep['absent'])} kelmagan"
    head = f"<b>📋 Yo'qlama — {date_txt(rep['date'])}, {rep['weekday']}</b>\n⏰ Dars boshlanishi: <b>{rep['deadline']}</b>"
    if not marked:
        if auto:
            return "Yo'qlama qilinmagan — yuborilmadi"
        api("sendMessage", {"chat_id": chat_id, "parse_mode": "HTML", "reply_markup": KB,
                            "text": head + "\n\n⏳ Bu kun uchun hali yo'qlama qilinmagan."})
        return "Yo'qlama qilinmagan — xabar yuborildi"
    if not rep["late"] and not rep["absent"]:
        api("sendMessage", {"chat_id": chat_id, "parse_mode": "HTML", "reply_markup": KB_PDF,
                            "text": head + f"\n\n🎉 Bugun kechikkan ham, kelmagan ham yo'q!\n✅ Keldi: <b>{c['present'] + c['late']}</b>"
                                    + (f"\n⏳ Belgilanmagan: <b>{c['none']}</b>" if c["none"] else "")})
        return "Hamma vaqtida — xabar yuborildi"
    cap = (head + f"\n\n🟠 Kechikib kelganlar: <b>{len(rep['late'])}</b>\n🔴 Darsga kelmaganlar: <b>{len(rep['absent'])}</b>"
           + (f"\n⏳ Belgilanmagan: <b>{c['none']}</b>" if c["none"] else ""))
    pdf = attendance_pdf(rep)
    api("sendDocument", {"chat_id": chat_id, "caption": cap, "parse_mode": "HTML", "reply_markup": KB_PDF},
        files={"document": (pdf_name(rep["date"]), pdf, "application/pdf")}, timeout=60)
    return f"PDF yuborildi: {len(rep['late'])} kechikkan, {len(rep['absent'])} kelmagan"


def _settings(db):
    return db.query(models.Settings).first()


def allow_ids(s) -> set:
    v = s.tg_allow_ids if s and isinstance(s.tg_allow_ids, list) else []
    return {str(x).strip() for x in v if str(x).strip().lstrip("-").isdigit()}


def writer_ids(s) -> set:
    v = s.tg_writer_ids if s and isinstance(getattr(s, "tg_writer_ids", None), list) else []
    return {str(x).strip() for x in v if str(x).strip().isdigit()}


def _days(s) -> list:
    d = s.tg_days if s and isinstance(s.tg_days, list) else None
    return [int(x) for x in d if str(x).isdigit() and 0 <= int(x) <= 6] if d is not None else list(DEFAULT_DAYS)


def _mins(t: str) -> int:
    h, m = t.split(":")
    return int(h) * 60 + int(m)


# ---------------------------------------------------------------------------
# Jadval bo'yicha avtomatik yuborish
# ---------------------------------------------------------------------------
def scheduler_tick():
    db = SessionLocal()
    try:
        s = _settings(db)
        if not token() or not s or not s.tg_enabled or not s.tg_chat_id:
            return
        now = now_uz()
        today = now.strftime("%Y-%m-%d")
        if s.tg_last_sent == today or now.weekday() not in _days(s):
            return
        t = s.tg_send_time or DEFAULT_TIME
        diff = _mins(now.strftime("%H:%M")) - _mins(t)
        if diff < 0:
            return
        if diff > LATE_WINDOW_MIN:
            s.tg_last_sent, s.tg_last_result = today, f"{now.strftime('%H:%M')}: vaqti o'tib ketgan (server ishlamagan) — yuborilmadi"
            db.commit()
            return
        try:
            res = send_report(db, s.tg_chat_id, today, auto=True, group=True)
            _state["fail"] = 0
        except TgError as e:
            _state["fail"] += 1
            if _state["fail"] < 5:
                return            # keyingi aylanishda qayta urinadi
            res = f"Xato: {e}"
            _state["fail"] = 0
        s = _settings(db)
        s.tg_last_sent, s.tg_last_result = today, f"{now_uz().strftime('%d.%m.%Y %H:%M')} — {res}"
        db.commit()
    except Exception:  # noqa: BLE001
        log.exception("tg scheduler")
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Guruhdagi buyruqlar va tugmalar
# ---------------------------------------------------------------------------
def _parse_date(arg: str):
    arg = (arg or "").strip().lower()
    today = now_uz().date()
    if not arg or arg in ("bugun", "today"):
        return today.isoformat()
    if arg in ("kecha", "yesterday"):
        return (today - datetime.timedelta(days=1)).isoformat()
    try:
        if "-" in arg and len(arg) == 10:
            d = datetime.date.fromisoformat(arg)
        else:
            parts = [int(x) for x in arg.replace("/", ".").split(".") if x]
            d = datetime.date(parts[2] if len(parts) > 2 else today.year, parts[1], parts[0])
            if parts[2:] and parts[2] < 100:
                d = d.replace(year=2000 + parts[2])
    except (ValueError, IndexError):
        return None
    return d.isoformat() if d <= today else None


def _reply_to(chat_id, reply_id, text, kb=None):
    p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "reply_parameters": {"message_id": reply_id, "allow_sending_without_reply": True}}
    if kb:
        p["reply_markup"] = kb
    api("sendMessage", p)


def _reply(chat_id, text, kb=None):
    p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if kb:
        p["reply_markup"] = kb
    api("sendMessage", p)


def _pdf_allowed(chat_id) -> bool:
    last = _state["pdf_at"].get(chat_id, 0)
    if time.time() - last < 15:
        return False
    _state["pdf_at"][chat_id] = time.time()
    return True


def _seen(key) -> bool:
    """Bir xil yangilanish/xabar ikkinchi marta kelsa — qayta ishlanmaydi."""
    if key in _state["seen"]:
        return True
    _state["seen"].append(key)
    del _state["seen"][:-500]
    return False


def handle_update(u: dict):
    if _seen(("u", u.get("update_id"))):
        return
    m0 = u.get("message") or u.get("edited_message") or {}
    if m0.get("message_id") is not None and _seen(("m", (m0.get("chat") or {}).get("id"), m0.get("message_id"))):
        return
    if "edited_message" in u:
        return            # tahrirlangan xabarga qayta javob berilmaydi
    db = SessionLocal()
    try:
        s = _settings(db)
        linked = (s.tg_chat_id if s else None) or ""
        _state["allow"] = allow_ids(s)
        _state["writers"] = writer_ids(s)
        if "callback_query" in u:
            q = u["callback_query"]
            m = q.get("message") or {}
            cid = str((m.get("chat") or {}).get("id", ""))
            if linked and cid == linked:     # v13.43: guruhda tugmalar yo'q — faqat botning o'zida
                me_ = get_me() or {}
                api("answerCallbackQuery", {"callback_query_id": q["id"], "show_alert": True,
                                            "text": f"Tugmalar endi botning o'zida: @{me_.get('username', '')} ga yozing (faqat adminlar uchun)"})
                return
            if not linked or cid not in (linked, str((q.get("from") or {}).get("id"))) or not _is_member(linked, (q.get("from") or {}).get("id")):
                api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "🔒 Faqat guruh adminlari uchun", "show_alert": True})
                return
            data = q.get("data")
            if data == "st":
                rep = attendance_report(db)
                if m.get("text") is not None:   # holat xabari — joyida yangilanadi
                    try:
                        api("editMessageText", {"chat_id": cid, "message_id": m["message_id"], "text": status_text(rep),
                                                "parse_mode": "HTML", "reply_markup": KB})
                    except TgError as e:
                        if "not modified" not in str(e):
                            raise
                else:
                    _reply(cid, status_text(rep), KB)
                api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "Yangilandi ✅"})
            elif data == "pop":
                api("answerCallbackQuery", {"callback_query_id": q["id"], "text": popup_text(attendance_report(db)), "show_alert": True})
            elif data in ("pdf", "pdfy"):
                if not _pdf_allowed(cid):
                    api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "Biroz kuting…"})
                    return
                api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "PDF tayyorlanmoqda…"})
                d = None if data == "pdf" else (now_uz().date() - datetime.timedelta(days=1)).isoformat()
                send_report(db, cid, d)
            elif data and data.startswith("snd:") and cid != linked:
                uid = str((q.get("from") or {}).get("id"))
                comp = _state.setdefault("compose", {}).pop(uid, None)
                if not _is_writer(uid):
                    api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "🔒 Guruhga yozish huquqingiz yo'q", "show_alert": True})
                    return
                try:
                    mid = int(data[4:])
                except ValueError:
                    mid = 0
                if not comp or comp.get("msg") != mid:
                    api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "Bu xabar allaqachon yuborilgan yoki bekor qilingan", "show_alert": True})
                    return
                api("copyMessage", {"chat_id": linked, "from_chat_id": cid, "message_id": mid})
                api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "✅ Guruhga yuborildi"})
                try:
                    api("editMessageText", {"chat_id": cid, "message_id": m["message_id"], "text": "✅ Guruhga yuborildi"})
                except TgError:
                    pass
                _reply(cid, "Yana nima qilamiz? Pastdagi tugmalarni bosing.", _kb(uid))
            elif data == "cnl" and cid != linked:
                _state.setdefault("compose", {}).pop(str((q.get("from") or {}).get("id")), None)
                api("answerCallbackQuery", {"callback_query_id": q["id"], "text": "Bekor qilindi"})
                try:
                    api("editMessageText", {"chat_id": cid, "message_id": m["message_id"], "text": "✖ Bekor qilindi"})
                except TgError:
                    pass
                _reply(cid, "Bekor qilindi.", _kb((q.get("from") or {}).get("id")))
            else:
                api("answerCallbackQuery", {"callback_query_id": q["id"]})
            return

        m = u.get("message")
        if not m:
            return
        chat = m.get("chat") or {}
        cid = str(chat.get("id", ""))
        if m.get("migrate_to_chat_id") and cid == linked:      # guruh supergroup'ga aylandi
            s.tg_chat_id = str(m["migrate_to_chat_id"])
            db.commit()
            return
        if time.time() - int(m.get("date") or 0) > 180:         # eski (server o'chiq paytdagi) buyruqlar
            return
        uid = str((m.get("from") or {}).get("id", ""))
        private = chat.get("type") == "private"
        # v13.42: shaxsiy chatda "👥 Guruhni tanlash" orqali tanlangan guruh
        if private and m.get("chat_shared"):
            pend = _state.setdefault("link_pending", {}).get(uid)
            if not pend or time.time() - pend > LINK_PENDING_TTL or not (s and s.tg_link_code and (s.tg_link_exp or 0) > now_timestamp_ms()):
                _reply(cid, "❌ Avval ulash kodini yuboring: /ulash 123456", _kb(uid) if linked and _is_member(linked, uid) else {"remove_keyboard": True})
                return
            gid = str(m["chat_shared"].get("chat_id"))
            try:
                ch = api("getChat", {"chat_id": gid}, timeout=10) or {}
                me_ = get_me() or {}
                bst = (api("getChatMember", {"chat_id": gid, "user_id": me_.get("id")}, timeout=10) or {}).get("status")
            except TgError:
                _reply(cid, "❌ Bot bu guruhga kira olmadi. Bot guruhda admin ekanini tekshiring va qaytadan urinib ko'ring.", {"remove_keyboard": True})
                return
            if ch.get("type") not in ("group", "supergroup"):
                _reply(cid, "❌ Bu guruh emas. Maktabning yopiq guruhini tanlang.", {"remove_keyboard": True})
                return
            if bst != "administrator":
                _reply(cid, "❌ Bot bu guruhda admin emas. Guruh sozlamasida botni admin qiling (xabar yozish va qadash huquqi bilan), keyin qaytadan tanlang.",
                       {"remove_keyboard": True})
                return
            _state["link_pending"].pop(uid, None)
            _link(db, s, gid, ch.get("title"))
            _state["allow"] = allow_ids(s)
            _reply(cid, f"✅ <b>«{ch.get('title') or 'Guruh'}» OXMED'ga ulandi!</b>\nHar kuni belgilangan vaqtda u yerga faqat yo'qlama PDF'i tashlanadi.", _kb(uid))
            return
        text = (m.get("text") or "").strip()
        # v13.42: "✍️ Guruhga xabar yozish" rejimida kelgan xabar (matn, rasm, fayl...) — tasdiq so'raladi
        comp = _state.setdefault("compose", {}).get(uid) if private else None
        if comp and time.time() - comp["t"] < COMPOSE_TTL and not text.startswith("/") and text not in BTN_ACTIONS:
            if not linked or not _is_writer(uid):
                _state["compose"].pop(uid, None)
                return
            comp["msg"] = m.get("message_id")
            comp["t"] = time.time()
            _reply_to(cid, m.get("message_id"), f"📨 Shu xabarni <b>«{s.tg_chat_title or 'guruh'}»</b>ga bot nomidan yuboraymi?",
                      {"inline_keyboard": [[{"text": "✅ Ha, yuborish", "callback_data": f"snd:{m.get('message_id')}"},
                                            {"text": "✖ Bekor", "callback_data": "cnl"}]]})
            return
        btn = BTN_ACTIONS.get(text)                   # v13.39: pastdagi doimiy tugma bosildi
        if btn:
            text = btn
        if not text.startswith("/"):
            return
        parts = text.split(maxsplit=1)
        cmd, arg = parts[0].split("@")[0].lower(), (parts[1] if len(parts) > 1 else "")
        me = get_me() or {}
        if "@" in parts[0] and me.get("username") and parts[0].split("@", 1)[1].lower() != me["username"].lower():
            return                                              # boshqa botga yozilgan buyruq

        if cmd == "/ulash":
            if not _code_ok(s, arg):
                if private:
                    _reply(cid, "❌ Kod noto'g'ri yoki muddati o'tgan. OXMED → Sozlamalar → 🤖 Telegram bot bo'limidan yangi kod oling.")
                return
            if private:
                # v13.42: shaxsiy chatdan ulash — Telegram guruhlar ro'yxatini ko'rsatadi, foydalanuvchi tanlaydi
                _state.setdefault("link_pending", {})[uid] = time.time()
                _reply(cid, "✅ Kod to'g'ri.\n\nEndi pastdagi <b>«👥 Guruhni tanlash»</b> tugmasini bosing va maktabning <b>yopiq guruhi</b>ni tanlang "
                            "(bot u guruhda admin bo'lishi kerak).",
                       {"keyboard": [[{"text": "👥 Guruhni tanlash",
                                       "request_chat": {"request_id": 1, "chat_is_channel": False, "bot_is_member": True}}]],
                        "resize_keyboard": True, "one_time_keyboard": True})
                return
            if chat.get("type") not in ("group", "supergroup"):
                return
            _link(db, s, cid, chat.get("title"))      # v13.43: guruhga hech narsa yozilmaydi
            return
        if cmd == "/zaxira" and private:           # v13.53: zaxirani hozir olish — faqat zaxira qabul qiluvchilari
            from . import daily_backup
            if str(uid) in daily_backup.recipients(db):
                _reply(cid, "⏳ Zaxira tayyorlanmoqda… (bir necha soniya)")
                daily_backup.send_async([cid], manual=True,
                                        on_done=lambda r: r.startswith("Xato") and _reply(cid, "❌ " + r))
            return
        if cid != linked:
            if not private:
                return
            # v13.39: shaxsiy chat — faqat ulangan maktab guruhining adminlari (bolalar ma'lumoti begonaga chiqmaydi)
            if not linked or not _is_member(linked, uid):
                if time.time() - _state["priv_at"].get(cid, 0) > 120:     # 2 daqiqada bir marta
                    _state["priv_at"][cid] = time.time()
                    _reply(cid, "👋 Bu OLMOS XATAMOV maktabining yo'qlama boti.\n🔒 U faqat maktab guruhining adminlari uchun ishlaydi.",
                           {"remove_keyboard": True})
                return
            if cmd in ("/start", "/menu", "/help", "/tugmalar"):
                _reply(cid, "👋 <b>OLMOS XATAMOV maktabi — yo'qlama boti</b>\n\nPastdagi tugmalarni bosing:\n"
                            "📊 <b>Hozirgi holat</b> — nechta o'quvchi o'tdi / o'tmadi\n📄 <b>Bugungi PDF</b> — kechikkanlar va kelmaganlar\n"
                            "📅 <b>Kechagi PDF</b> — o'tgan kun natijasi"
                            + ("\n✍️ <b>Guruhga xabar yozish</b> — guruhga bot nomidan xabar, rasm yoki fayl" if _is_writer(uid) else ""), _kb(uid))
                return
            if cmd == "/xabar":
                if not _is_writer(uid):
                    _reply(cid, "🔒 Guruhga bot orqali yozish faqat ruxsat berilgan odam uchun.", _kb(uid))
                    return
                _state.setdefault("compose", {})[uid] = {"t": time.time(), "msg": None}
                _reply(cid, f"✍️ <b>«{s.tg_chat_title or 'guruh'}»</b>ga yuboriladigan xabarni yozing.\n"
                            "Matn, rasm, fayl yoki ovozli xabar bo'lishi mumkin. Yuborishdan oldin tasdiq so'rayman.", CANCEL_KB)
                return
            if cmd == "/bekor":
                _state.setdefault("compose", {}).pop(uid, None)
                _reply(cid, "Bekor qilindi.", _kb(uid))
                return
        if not private:
            return            # v13.43: guruhda bot hech narsaga javob bermaydi — faqat belgilangan vaqtda PDF tashlaydi
        if cmd in ("/start", "/holat", "/help"):
            _reply(cid, status_text(attendance_report(db)), KB)
        elif cmd == "/pdf":
            d = _parse_date(arg)
            if not d:
                _reply(cid, "❌ Sana noto'g'ri. Masalan: /pdf, /pdf kecha, /pdf 17.11")
                return
            if _pdf_allowed(cid):
                send_report(db, cid, d)
    except TgError as e:
        _state["last_error"] = str(e)
    except Exception:  # noqa: BLE001
        log.exception("tg update")
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Ishga tushirish (bitta jarayon)
# ---------------------------------------------------------------------------
def _poll_loop():
    offset = None
    prepared = False
    while True:
        if not token():
            time.sleep(60)
            continue
        if not prepared:
            try:
                api("deleteWebhook", {"drop_pending_updates": False}, timeout=15)
                api("setMyCommands", {"commands": [{"command": "holat", "description": "Hozirgi yo'qlama holati"},
                                                   {"command": "menu", "description": "Tugmalar menyusi"},
                                                   {"command": "pdf", "description": "Yo'qlama PDF (bugun / kecha / 17.11)"}]}, timeout=15)
                prepared = True
            except TgError as e:
                _state["last_error"] = str(e)
                time.sleep(30)
                continue
        try:
            ups = api("getUpdates", {"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]}, timeout=40)
            if not isinstance(ups, list):
                ups = []
            _state["last_poll_ok"] = time.time()
            _state["last_error"] = None
            for u in ups:
                offset = int(u.get("update_id", 0)) + 1
                handle_update(u)
        except TgError as e:
            _state["last_error"] = str(e)
            time.sleep(5 + random.random() * 5)
        except Exception:  # noqa: BLE001 — sikl hech qachon to'xtamasin
            log.exception("tg poll")
            time.sleep(5)


def _sched_loop():
    while True:
        try:
            scheduler_tick()
        except Exception:  # noqa: BLE001
            log.exception("tg sched")
        try:                       # v13.53: kunlik zaxira (22:00) — Telegram'ga
            from . import daily_backup
            daily_backup.tick()
        except Exception:  # noqa: BLE001
            log.exception("backup tick")
        time.sleep(20)


def start_bot():
    global _lock_fh
    if os.getenv("TG_BOT", "1") == "0" or _state["running"]:
        return
    try:
        import fcntl
        _lock_fh = open(Path(__file__).resolve().parents[1] / ".tg_bot.lock", "w")
        fcntl.flock(_lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:  # noqa: BLE001 — boshqa jarayon allaqachon ishlatyapti
        return
    _state["running"] = True
    threading.Thread(target=_poll_loop, daemon=True, name="oxmed-tg-poll").start()
    threading.Thread(target=_sched_loop, daemon=True, name="oxmed-tg-sched").start()


def bot_state() -> dict:
    return {"running": _state["running"], "last_poll_ok": int(_state["last_poll_ok"] * 1000) if _state["last_poll_ok"] else None,
            "last_error": _state["last_error"]}
