"""v13.37: TELEGRAM BOT sozlamalari (faqat rahbar) va yo'qlama PDF'ini serverdan yuklab olish."""
import random
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import models, auth, telegram_bot as tg
from ..database import get_db
from ..utils import now_timestamp_ms, now_uz
from ..audit import note as audit_note

router = APIRouter(prefix="/api/tg-bot", tags=["telegram-bot"])
_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
LINK_TTL_MS = 24 * 3600 * 1000   # v13.38: guruh egasi keyinroq onlayn bo'lishi mumkin


def _s(db: Session) -> models.Settings:
    s = db.query(models.Settings).first()
    if not s:
        raise HTTPException(status_code=500, detail="Sozlamalar topilmadi")
    return s


def _out(s: models.Settings) -> dict:
    me = tg.get_me()
    code_ok = bool(s.tg_link_code and (s.tg_link_exp or 0) > now_timestamp_ms())
    return {
        "configured": bool(tg.token()),
        "bot": {"username": me.get("username"), "name": me.get("first_name")} if me else None,
        "linked": {"chat_id": s.tg_chat_id, "title": s.tg_chat_title} if s.tg_chat_id else None,
        "enabled": bool(s.tg_enabled), "time": s.tg_send_time or tg.DEFAULT_TIME, "days": tg._days(s),
        "last_sent": s.tg_last_sent, "last_result": s.tg_last_result,
        "link_code": s.tg_link_code if code_ok else None, "link_exp": int(s.tg_link_exp) if code_ok else None,
        "state": tg.bot_state(), "now": now_uz().strftime("%H:%M"),
        "allow_ids": sorted(tg.allow_ids(s), key=lambda x: int(x)),
        "writer_ids": sorted(tg.writer_ids(s), key=lambda x: int(x)),
    }


@router.get("/status")
def status(current_user: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    return _out(_s(db))


class SettingsIn(BaseModel):
    enabled: Optional[bool] = None
    time: Optional[str] = None
    days: Optional[list[int]] = None
    allow_ids: Optional[list[str]] = None
    writer_ids: Optional[list[str]] = None


@router.put("/settings")
def save_settings(data: SettingsIn, current_user: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    s = _s(db)
    ch = []
    if data.time is not None:
        if not _TIME.match(data.time):
            raise HTTPException(status_code=400, detail="Vaqt noto'g'ri (masalan 09:00)")
        if data.time != (s.tg_send_time or tg.DEFAULT_TIME):
            ch.append(f"vaqt {s.tg_send_time or tg.DEFAULT_TIME} → {data.time}")
            # vaqt keyinroqqa surilsa — bugun yana yuborilishi mumkin bo'lsin
            if s.tg_last_sent == now_uz().strftime("%Y-%m-%d") and data.time > now_uz().strftime("%H:%M"):
                s.tg_last_sent = None
        s.tg_send_time = data.time
    if data.days is not None:
        days = sorted({int(d) for d in data.days if 0 <= int(d) <= 6})
        s.tg_days = days
        ch.append("kunlar: " + ", ".join(tg.UZ_WEEK[d][:3] for d in days))
    if data.allow_ids is not None:
        ids = []
        for x in data.allow_ids:
            x = re.sub(r"\s", "", str(x))
            if not re.match(r"^\d{5,15}$", x):
                raise HTTPException(status_code=400, detail=f"Telegram ID noto'g'ri: {x[:20]} (faqat raqamlar)")
            if x not in ids:
                ids.append(x)
        if len(ids) > 30:
            raise HTTPException(status_code=400, detail="Ko'pi bilan 30 ta ID")
        old = tg.allow_ids(s)
        s.tg_allow_ids = ids
        tg._state["allow"] = set(ids)
        added, removed = set(ids) - old, old - set(ids)
        if added:
            ch.append("ruxsat berildi: " + ", ".join(sorted(added)))
        if removed:
            ch.append("ruxsat olindi: " + ", ".join(sorted(removed)))
    if data.writer_ids is not None:
        ids = []
        for x in data.writer_ids:
            x = re.sub(r"\s", "", str(x))
            if not re.match(r"^\d{5,15}$", x):
                raise HTTPException(status_code=400, detail=f"Telegram ID noto'g'ri: {x[:20]} (faqat raqamlar)")
            if x not in ids:
                ids.append(x)
        if len(ids) > 10:
            raise HTTPException(status_code=400, detail="Ko'pi bilan 10 ta ID")
        old = tg.writer_ids(s)
        s.tg_writer_ids = ids
        tg._state["writers"] = set(ids)
        if set(ids) - old:
            ch.append("guruhga yozish huquqi berildi: " + ", ".join(sorted(set(ids) - old)))
        if old - set(ids):
            ch.append("guruhga yozish huquqi olindi: " + ", ".join(sorted(old - set(ids))))
    if data.enabled is not None:
        if data.enabled and not s.tg_chat_id:
            raise HTTPException(status_code=400, detail="Avval guruhni ulang")
        s.tg_enabled = data.enabled
        ch.append("yoqildi" if data.enabled else "o'chirildi")
    db.commit()
    if ch:
        audit_note("Telegram bot sozlamasi: " + "; ".join(ch), cat="att")
    return _out(s)


@router.post("/link-code")
def link_code(current_user: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    if not tg.token():
        raise HTTPException(status_code=400, detail="Bot tokeni serverga hali kiritilmagan")
    s = _s(db)
    s.tg_link_code = f"{random.SystemRandom().randint(0, 999999):06d}"
    s.tg_link_exp = now_timestamp_ms() + LINK_TTL_MS
    db.commit()
    return _out(s)


@router.post("/unlink")
def unlink(current_user: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    s = _s(db)
    old = s.tg_chat_title or s.tg_chat_id
    s.tg_chat_id = s.tg_chat_title = None
    s.tg_enabled = False
    db.commit()
    audit_note(f"Telegram guruhini uzdi: {old or '—'}", cat="att")
    return _out(s)


@router.post("/cleanup")
def cleanup(current_user: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    """v13.43: guruhdagi bot qadagan eski tugmalar menyusini o'chirish (faqat botning o'z xabari)."""
    s = _s(db)
    if not s.tg_chat_id:
        raise HTTPException(status_code=400, detail="Avval guruhni ulang")
    try:
        res = tg.cleanup_group(s.tg_chat_id)
    except tg.TgError as e:
        raise HTTPException(status_code=502, detail=f"Telegram: {e}")
    audit_note(f"Telegram guruhidan bot xabarini o'chirdi: {res}", cat="att")
    return {"ok": True, "result": res}


class SendIn(BaseModel):
    date: Optional[str] = None


@router.post("/send-now")
def send_now(data: SendIn, current_user: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    s = _s(db)
    if not s.tg_chat_id:
        raise HTTPException(status_code=400, detail="Avval guruhni ulang")
    d = data.date or now_uz().strftime("%Y-%m-%d")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", d) or d > now_uz().strftime("%Y-%m-%d"):
        raise HTTPException(status_code=400, detail="Sana noto'g'ri")
    try:
        res = tg.send_report(db, s.tg_chat_id, d, group=True)
    except tg.TgError as e:
        raise HTTPException(status_code=502, detail=f"Telegram: {e}")
    audit_note(f"Yo'qlamani Telegram guruhiga qo'lda yubordi ({d}): {res}", cat="att")
    return {"ok": True, "result": res}


@router.get("/pdf")
def pdf(date: Optional[str] = None, current_user: models.User = Depends(auth.require_attendance), db: Session = Depends(get_db)):
    """Bot yuboradigan PDF'ning o'zi (dasturdan ham yuklab olish mumkin)."""
    d = date or now_uz().strftime("%Y-%m-%d")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
        raise HTTPException(status_code=400, detail="Sana noto'g'ri")
    from ..pdf_mini import attendance_pdf
    data = attendance_pdf(tg.attendance_report(db, d))
    return Response(content=data, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="yoqlama_{d}.pdf"'})
