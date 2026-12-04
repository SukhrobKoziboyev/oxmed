"""v13.25 → v13.52: OLINMAGAN TUSHUM va "TO'LOVNI OLDIM" (rahbar).

v13.52 (Sukhrob / rahbar): rahbar pulni o'sha kuni ololmasa — ertaga, indinga, o'ziga qulay kuni oladi.
Shuning uchun tushum endi kun oxirida 0 bo'lib QOLMAYDI:
  * "Olinmagan tushum" = rahbar hali "oldim" demagan HAMMA to'lovlar (bugungi + oldingi kunlar), kun bo'yicha.
  * Rahbar istalgan kunni alohida tasdiqlaydi ("27-noyabr — oldim") yoki hammasini birdan.
  * Qaysi to'lov olingani aniq yoziladi (cash_handover_items, bir to'lov — bir marta).
  * Eski (v13.25) tasdiqlar: o'sha kuni, upto_id gacha bo'lgan to'lovlar — olingan deb hisoblanadi.
  * Qachondan sanaladi: birinchi tasdiq kunidan (hech qachon tasdiq bo'lmagan bo'lsa — bugundan).

MUHIM: bu faqat belgi. To'lovlar, ulushlar, kassa, o'qituvchi balansi — HECH NARSA o'zgarmaydi.
"""
import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models, auth
from ..database import get_db
from ..student_links import who_label
from ..utils import now_uz, now_timestamp_ms, UZ_TZ

router = APIRouter(prefix="/api/cash", tags=["cash"])
METHODS = ("naxt", "click", "terminal")


def _day_start(d: datetime.date) -> int:
    return int(datetime.datetime(d.year, d.month, d.day, tzinfo=UZ_TZ).timestamp() * 1000)


def _day_of(ts: int) -> str:
    return datetime.datetime.fromtimestamp((ts or 0) / 1000, UZ_TZ).strftime("%Y-%m-%d")


def _ensure_items(db: Session) -> None:
    """Eski (v13.25) tasdiqlarga — aniq to'lovlar ro'yxatini bir marta yozib qo'yadi:
    tasdiq kuni (Toshkent) sanasidagi, upto_id gacha bo'lgan to'lovlar."""
    olds = (db.query(models.CashHandover)
            .filter(~db.query(models.CashHandoverItem.id)
                    .filter(models.CashHandoverItem.handover_id == models.CashHandover.id).exists())
            .order_by(models.CashHandover.id).all())
    if not olds:
        return
    taken = {pid for (pid,) in db.query(models.CashHandoverItem.payment_id).all()}
    for h in olds:
        d = datetime.datetime.fromtimestamp(h.at / 1000, UZ_TZ).date()
        a = _day_start(d)
        rows = (db.query(models.Payment.id)
                .filter(models.Payment.timestamp >= a, models.Payment.timestamp < a + 86400000,
                        models.Payment.id <= int(h.upto_id or 0)).all())
        for (pid,) in rows:
            if pid not in taken:
                db.add(models.CashHandoverItem(handover_id=h.id, payment_id=pid))
                taken.add(pid)
        if not h.for_date:
            h.for_date = d.strftime("%Y-%m-%d")
    db.commit()


def _since(db: Session) -> int:
    """Qachondan sanaladi: birinchi tasdiq kuni boshidan; tasdiq bo'lmagan bo'lsa — bugundan."""
    first = db.query(func.min(models.CashHandover.at)).scalar()
    d = datetime.datetime.fromtimestamp(first / 1000, UZ_TZ).date() if first else now_uz().date()
    return _day_start(d)


def _pending(db: Session):
    _ensure_items(db)
    taken = db.query(models.CashHandoverItem.payment_id)
    return (db.query(models.Payment)
            .filter(models.Payment.timestamp >= _since(db), ~models.Payment.id.in_(taken))
            .order_by(models.Payment.timestamp.desc(), models.Payment.id.desc()).all())


def _totals(rows) -> dict:
    t = {"all": 0, "count": len(rows)}
    for m in METHODS:
        t[m] = 0
        t[m + "_count"] = 0
    for p in rows:
        m = p.method if p.method in METHODS else "naxt"
        t[m] += int(p.amount)
        t[m + "_count"] += 1
        t["all"] += int(p.amount)
    return t


@router.get("/today")
def today(current_user: models.User = Depends(auth.require_staff), db: Session = Depends(get_db)):
    rows = _pending(db)
    who = {}

    def wl(u):
        if u not in who:
            who[u] = who_label(db, u) if u else ""
        return who[u]

    today_s = now_uz().strftime("%Y-%m-%d")
    items, by_day = [], {}
    for p in rows:
        day = _day_of(p.timestamp)
        it = {"id": p.id, "date": day, "student": p.student_name, "type": p.student_type, "class_name": p.class_name or "",
              "subject": p.subject_name or "", "teacher": p.teacher_name or "", "month": p.month, "year": p.year,
              "amount": int(p.amount), "method": p.method if p.method in METHODS else "naxt",
              "time": datetime.datetime.fromtimestamp(p.timestamp / 1000, UZ_TZ).strftime("%H:%M"),
              "by": wl(p.added_by)}
        items.append(it)
        by_day.setdefault(day, []).append(p)
    days = [{"date": d, "today": d == today_s, "totals": _totals(by_day[d]), "ids": [p.id for p in by_day[d]]}
            for d in sorted(by_day, reverse=True)]
    hand = db.query(models.CashHandover).order_by(models.CashHandover.id.desc()).limit(8).all()
    return {
        "date": today_s,
        "items": items,
        "days": days,
        "totals": _totals(rows),
        "today_totals": _totals(by_day.get(today_s, [])),
        "upto_id": max([p.id for p in rows] or [0]),
        "handovers": [{"at": int(h.at), "date": _day_of(h.at),
                       "time": datetime.datetime.fromtimestamp(h.at / 1000, UZ_TZ).strftime("%H:%M"),
                       "for_date": h.for_date or _day_of(h.at),
                       "by": wl(h.by_user), "total": int(h.total), "naxt": int(h.naxt), "click": int(h.click),
                       "terminal": int(h.terminal), "count": int(h.count)} for h in hand],
        "can_confirm": current_user.role == "Markaz rahbari",
    }


class HandoverIn(BaseModel):
    date: Optional[str] = None        # 'YYYY-MM-DD' — shu kun; bo'sh — hamma olinmaganlar
    ids: Optional[List[int]] = None   # ekranda ko'rilgan to'lovlar (shulardan ortig'i olinmaydi)
    upto_id: Optional[int] = None     # eski (v13.25) ilova uchun: bugungi, shu id gacha


@router.post("/handover")
def handover(data: HandoverIn, current_user: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    """Rahbar: "Oldim" — tanlangan kun (yoki hammasi) dagi, ekranda ko'rilgan to'lovlar olingan deb belgilanadi."""
    rows = _pending(db)
    date = (data.date or "").strip() or None
    if data.ids is None and data.upto_id is not None and date is None:
        date = now_uz().strftime("%Y-%m-%d")
        rows = [p for p in rows if p.id <= int(data.upto_id)]
    if date:
        try:
            datetime.date.fromisoformat(date)
        except ValueError:
            raise HTTPException(status_code=400, detail="Sana noto'g'ri")
        rows = [p for p in rows if _day_of(p.timestamp) == date]
    if data.ids is not None:
        want = {int(i) for i in data.ids}
        rows = [p for p in rows if p.id in want]
    if not rows:
        raise HTTPException(status_code=400, detail="Olinmagan to'lov yo'q (allaqachon olingan bo'lishi mumkin)")
    t = _totals(rows)
    h = models.CashHandover(at=now_timestamp_ms(), by_user=current_user.username, upto_id=max(p.id for p in rows),
                            total=t["all"], naxt=t["naxt"], click=t["click"], terminal=t["terminal"], count=t["count"],
                            for_date=date or "all")
    db.add(h)
    db.flush()
    for p in rows:
        db.add(models.CashHandoverItem(handover_id=h.id, payment_id=p.id))
    from ..audit import note as _an

    def fm(v):
        return f"{v:,}".replace(",", " ")
    if date:
        d = datetime.date.fromisoformat(date)
        what = f"{d.day:02d}.{d.month:02d}.{d.year} kungi to'lovni oldi"
    else:
        what = "Barcha olinmagan to'lovlarni oldi"
    _an(f"{what}: {fm(t['all'])} so'm ({t['count']} ta) — naqd {fm(t['naxt'])}, click {fm(t['click'])}, terminal {fm(t['terminal'])}",
        cat="pay")
    try:
        db.commit()
    except IntegrityError:   # ikki marta bosilsa — ikkinchisi o'tmaydi
        db.rollback()
        raise HTTPException(status_code=409, detail="Bu to'lovlar allaqachon olingan")
    return {"ok": True, "totals": t, "date": date}
