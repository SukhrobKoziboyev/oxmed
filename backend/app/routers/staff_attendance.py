"""v13.48: O'QITUVCHI VA XODIMLAR YO'QLAMASI — kim, qaysi kuni, soat nechida keldi (va ketdi).

Kim belgilaydi: rahbar, admin va rahbar 🔑 Ruxsat orqali "O'qituvchilar yo'qlamasi"ni (perm 'tatt') ochib bergan odam.
Kelish vaqti (kimga qanday):
  1) rahbar shu odamga alohida vaqt qo'ygan bo'lsa (teachers.att_time) — o'sha;
  2) o'qituvchining bugun darsi bo'lsa — birinchi darsining boshlanish vaqti;
  3) aks holda — umumiy vaqt (settings.staff_att_deadline, standart 08:00).
Kelgan vaqti ≤ kelish vaqti — VAQTIDA, keyin — KECHIKDI. "Kelmadi" — sabab ixtiyoriy. "Ketdi" — ketgan vaqti.
O'tgan kun — faqat oxirgi 3 kun (vaqt qo'lda), eskisi faqat ko'rish. Hisob-kitobga hech qanday aloqasi yo'q.
"""
import datetime
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import models, auth
from ..database import get_db
from ..utils import now_uz, now_timestamp_ms
from ..student_links import who_label
from ..audit import note as audit_note

router = APIRouter(prefix="/api/staff-att", tags=["staff-attendance"])

DEFAULT_DEADLINE = "08:00"
EDIT_DAYS = 3
UZ_WEEK = ["Dushanba", "Seshanba", "Chorshanba", "Payshanba", "Juma", "Shanba", "Yakshanba"]
WEEKDAYS = {"toq": {0, 2, 4}, "juft": {1, 3, 5}, "harkuni": {0, 1, 2, 3, 4, 5}}
_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_req = auth.require_perm("tatt")


def _today() -> str:
    return now_uz().strftime("%Y-%m-%d")


def _date(s: Optional[str]) -> str:
    s = (s or "").strip()[:10] or _today()
    try:
        datetime.date.fromisoformat(s)
    except ValueError:
        raise HTTPException(status_code=400, detail="Sana noto'g'ri!")
    if s > _today():
        raise HTTPException(status_code=400, detail="Kelajakdagi kun uchun yo'qlama qilib bo'lmaydi!")
    return s


def _can_edit(date: str) -> bool:
    return date >= (now_uz().date() - datetime.timedelta(days=EDIT_DAYS)).isoformat()


def _mins(t: str) -> int:
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def _general(db: Session) -> str:
    st = db.query(models.Settings).first()
    d = getattr(st, "staff_att_deadline", None) if st else None
    return d if d and _TIME.match(d) else DEFAULT_DEADLINE


def _people(db: Session):
    return db.query(models.Teacher).order_by(models.Teacher.is_staff, models.Teacher.name).all()


def _groups_by_teacher(db: Session) -> dict:
    out = {}
    for g in db.query(models.Group).all():
        out.setdefault(g.teacher_id, []).append(g)
    return out


def _expected(t: models.Teacher, date: str, groups: dict, general: str):
    """(kelish vaqti, manba, bugungi darslar)."""
    wd = datetime.date.fromisoformat(date).weekday()
    lessons = sorted([g for g in groups.get(t.id, []) if wd in WEEKDAYS.get(g.day_type, set())], key=lambda g: g.start_time)
    les = [f"{g.start_time}–{g.end_time}" for g in lessons]
    if t.att_time and _TIME.match(t.att_time):
        return t.att_time, "own", les
    if lessons and _TIME.match(lessons[0].start_time or ""):
        return lessons[0].start_time, "lesson", les
    return general, "general", les


def _status(t: Optional[str], dl: str) -> str:
    return "present" if t and t <= dl else "late"


def _row(t: models.Teacher, a, exp, who: dict, db: Session) -> dict:
    dl, src, les = exp
    d = {"id": t.id, "name": t.name, "is_staff": bool(t.is_staff),
         "role": (t.position or "Xodim") if t.is_staff else (t.subject.name if t.subject else "O'qituvchi"),
         "phone": t.phone, "expected": dl, "source": src, "lessons": les, "own_time": t.att_time,
         "status": None, "time": None, "left_time": None, "reason": None, "late_min": 0, "by": None,
         "edited": False, "edited_by": None, "edited_at": None, "orig_status": None, "orig_time": None}
    if a:
        if a.marked_by not in who:
            who[a.marked_by] = who_label(db, a.marked_by)
        d.update({"status": a.status, "time": a.time, "left_time": a.left_time, "reason": a.reason, "by": who[a.marked_by],
                  "expected": a.deadline or dl,
                  "late_min": max(0, _mins(a.time) - _mins(a.deadline)) if a.status == "late" and a.time and a.deadline else 0})
        if a.edited_at:
            if a.edited_by not in who:
                who[a.edited_by] = who_label(db, a.edited_by)
            d.update({"edited": True, "edited_by": who[a.edited_by], "edited_at": int(a.edited_at),
                      "orig_status": a.orig_status, "orig_time": a.orig_time})
    return d


def _renorm_today(db: Session, only_ids=None) -> int:
    """Kelish vaqti o'zgarsa — bugungi yozuvlar yangi vaqt bo'yicha qayta hisoblanadi."""
    date, groups, gen, n = _today(), _groups_by_teacher(db), _general(db), 0
    q = db.query(models.StaffAttendance).filter(models.StaffAttendance.date == date)
    if only_ids is not None:
        q = q.filter(models.StaffAttendance.teacher_id.in_(only_ids))
    tmap = {t.id: t for t in db.query(models.Teacher).all()}
    for a in q.all():
        t = tmap.get(a.teacher_id)
        if not t:
            continue
        dl = _expected(t, date, groups, gen)[0]
        st = _status(a.time, dl) if a.status in ("present", "late") else a.status
        if a.deadline != dl or a.status != st:
            a.deadline, a.status = dl, st
            n += 1
    return n


@router.get("/day")
def day(date: Optional[str] = None, current_user: models.User = Depends(_req), db: Session = Depends(get_db)):
    date = _date(date)
    marks = {a.teacher_id: a for a in db.query(models.StaffAttendance).filter(models.StaffAttendance.date == date).all()}
    groups, gen, who = _groups_by_teacher(db), _general(db), {}
    rows = [_row(t, marks.get(t.id), _expected(t, date, groups, gen), who, db) for t in _people(db)]
    counts = {"total": len(rows), "present": 0, "late": 0, "absent": 0, "none": 0, "left": 0}
    for r in rows:
        counts[r["status"] or "none"] += 1
        if r["left_time"]:
            counts["left"] += 1
    return {"date": date, "today": _today(), "weekday": UZ_WEEK[datetime.date.fromisoformat(date).weekday()],
            "general": gen, "now": now_uz().strftime("%H:%M"), "can_edit": _can_edit(date), "edit_days": EDIT_DAYS,
            "is_rahbar": current_user.role == "Markaz rahbari", "people": rows, "counts": counts}


class MarkIn(BaseModel):
    teacher_id: int
    status: str                       # 'came' | 'absent' | 'left' | 'unleft' | 'clear'
    date: Optional[str] = None
    time: Optional[str] = None
    reason: Optional[str] = Field(None, max_length=200)


@router.post("/mark")
def mark(data: MarkIn, current_user: models.User = Depends(_req), db: Session = Depends(get_db)):
    date = _date(data.date)
    if not _can_edit(date):
        raise HTTPException(status_code=403, detail=f"{EDIT_DAYS} kundan eski yo'qlamani o'zgartirib bo'lmaydi!")
    t = db.query(models.Teacher).filter(models.Teacher.id == data.teacher_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="O'qituvchi/xodim topilmadi!")
    a = (db.query(models.StaffAttendance).filter(models.StaffAttendance.teacher_id == t.id, models.StaffAttendance.date == date)
         .with_for_update().first())
    groups, gen = _groups_by_teacher(db), _general(db)
    exp = _expected(t, date, groups, gen)
    now_hm = now_uz().strftime("%H:%M")
    tm = (data.time or "").strip()
    if tm and not _TIME.match(tm):
        raise HTTPException(status_code=400, detail="Vaqt noto'g'ri (masalan 08:15)")
    if tm and date == _today() and tm > now_hm:
        raise HTTPException(status_code=400, detail="Vaqt hozirgi vaqtdan keyin bo'lishi mumkin emas!")
    if not tm and data.status in ("came", "left"):
        if date != _today():
            raise HTTPException(status_code=400, detail="O'tgan kun uchun vaqtni kiriting!")
        tm = now_hm
    now = now_timestamp_ms()

    if data.status == "clear":
        if a:
            audit_note(f"Xodim yo'qlamasi belgisini olib tashladi: {t.name} ({date})", cat="att", entity="teacher", entity_id=t.id)
            db.delete(a)
            db.commit()
        return {"ok": True, "row": _row(t, None, exp, {}, db)}

    if data.status in ("left", "unleft"):
        if not a or a.status not in ("present", "late"):
            raise HTTPException(status_code=400, detail="Avval «Keldi» deb belgilang!")
        if data.status == "left":
            if tm < (a.time or "00:00"):
                raise HTTPException(status_code=400, detail="Ketgan vaqti kelgan vaqtidan oldin bo'lishi mumkin emas!")
            if a.left_time and a.left_time != tm:
                a.edited_at, a.edited_by = now, current_user.username
            a.left_time = tm
            audit_note(f"Xodim yo'qlamasi: {t.name} — ketdi {tm} ({date})", cat="att", entity="teacher", entity_id=t.id)
        else:
            a.left_time = None
        db.commit()
        db.refresh(a)
        return {"ok": True, "row": _row(t, a, exp, {}, db)}

    if data.status not in ("came", "absent"):
        raise HTTPException(status_code=400, detail="Holat noto'g'ri!")
    dl = exp[0]
    reason = " ".join((data.reason or "").split()) or None
    if data.status == "came":
        status, left = _status(tm, dl), (a.left_time if a else None)
        if left and left < tm:
            left = None
    else:
        tm, status, left = None, "absent", None
    if not a:
        a = models.StaffAttendance(teacher_id=t.id, date=date)
        db.add(a)
        a.marked_by, a.marked_at = current_user.username, now
        if data.status == "came" and (data.time or "").strip() and date == _today():
            a.edited_at, a.edited_by = now, current_user.username   # bugun vaqt qo'lda yozildi — "tahrirlangan"
    elif (a.status, a.time) != (status, tm) or (a.reason or None) != reason:
        if not a.orig_status:
            a.orig_status, a.orig_time = a.status, a.time
        a.edited_at, a.edited_by = now, current_user.username
    a.status, a.time, a.reason, a.deadline, a.left_time = status, tm, reason, dl, left
    audit_note(f"Xodim yo'qlamasi: {t.name} — " + ({"present": f"keldi {tm}", "late": f"kechikib keldi {tm} (kelish vaqti {dl})",
                                                    "absent": "kelmadi"}[status]) + (f", sabab: {reason}" if reason else "") + f" ({date})",
               cat="att", entity="teacher", entity_id=t.id)
    db.commit()
    db.refresh(a)
    return {"ok": True, "row": _row(t, a, exp, {}, db)}


class SettingsIn(BaseModel):
    general: Optional[str] = None


@router.put("/settings")
def set_settings(data: SettingsIn, current_user: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    if not _TIME.match(data.general or ""):
        raise HTTPException(status_code=400, detail="Vaqt noto'g'ri (masalan 08:00)")
    st = db.query(models.Settings).first()
    old = _general(db)
    st.staff_att_deadline = data.general
    db.flush()
    n = _renorm_today(db)
    audit_note(f"O'qituvchi/xodimlar umumiy kelish vaqtini o'zgartirdi: {old} → {data.general}" + (f" ({n} ta qayta hisoblandi)" if n else ""), cat="att")
    db.commit()
    return {"general": data.general, "recalculated": n}


class PersonTimeIn(BaseModel):
    teacher_id: int
    time: Optional[str] = None       # bo'sh — umumiy/dars vaqti


@router.put("/person-time")
def person_time(data: PersonTimeIn, current_user: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    t = db.query(models.Teacher).filter(models.Teacher.id == data.teacher_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Topilmadi!")
    tm = (data.time or "").strip() or None
    if tm and not _TIME.match(tm):
        raise HTTPException(status_code=400, detail="Vaqt noto'g'ri (masalan 09:00)")
    old = t.att_time
    t.att_time = tm
    db.flush()
    n = _renorm_today(db, [t.id])
    audit_note(f"{t.name} uchun kelish vaqti: {old or 'umumiy'} → {tm or 'umumiy / dars vaqti'}", cat="att", entity="teacher", entity_id=t.id)
    db.commit()
    return {"ok": True, "time": tm, "recalculated": n}


@router.get("/stats")
def stats(month: Optional[str] = None, current_user: models.User = Depends(_req), db: Session = Depends(get_db)):
    month = (month or _today())[:7]
    if not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", month):
        raise HTTPException(status_code=400, detail="Oy noto'g'ri")
    rows = db.query(models.StaffAttendance).filter(models.StaffAttendance.date.like(month + "-%")).all()
    per, days = {}, set()
    for a in rows:
        days.add(a.date)
        r = per.setdefault(a.teacher_id, {"present": 0, "late": 0, "absent": 0, "excused": 0, "late_min": 0, "work_min": 0, "times": []})
        r[a.status] += 1
        if a.status == "absent" and a.reason:
            r["excused"] += 1
        if a.status == "late" and a.time and a.deadline:
            r["late_min"] += max(0, _mins(a.time) - _mins(a.deadline))
        if a.time and a.status in ("present", "late"):
            r["times"].append(_mins(a.time))
            if a.left_time:
                r["work_min"] += max(0, _mins(a.left_time) - _mins(a.time))
    out = []
    for t in _people(db):
        r = per.get(t.id)
        if not r:
            r = {"present": 0, "late": 0, "absent": 0, "excused": 0, "late_min": 0, "work_min": 0, "times": []}
        n = r["present"] + r["late"] + r["absent"]
        avg = round(sum(r["times"]) / len(r["times"])) if r["times"] else None
        r = {k: v for k, v in r.items() if k != "times"}
        r.update({"id": t.id, "name": t.name, "is_staff": bool(t.is_staff),
                  "role": (t.position or "Xodim") if t.is_staff else (t.subject.name if t.subject else "O'qituvchi"),
                  "total": n, "avg_time": f"{avg // 60:02d}:{avg % 60:02d}" if avg is not None else None,
                  "percent": round((r["present"] + r["late"]) * 100 / n) if n else None})
        out.append(r)
    out.sort(key=lambda r: (r["total"] == 0, -(r["absent"] * 2 + r["late"]), r["name"]))
    tot = {k: sum(r[k] for r in out) for k in ("present", "late", "absent")}
    return {"month": month, "today": _today(), "days": len(days), "people": out, **tot}


@router.get("/person/{teacher_id}")
def person_days(teacher_id: int, month: Optional[str] = None, current_user: models.User = Depends(_req), db: Session = Depends(get_db)):
    t = db.query(models.Teacher).filter(models.Teacher.id == teacher_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Topilmadi!")
    q = db.query(models.StaffAttendance).filter(models.StaffAttendance.teacher_id == t.id)
    if month and month != "all":
        q = q.filter(models.StaffAttendance.date.like(month[:7] + "-%"))
    who, items = {}, []
    for a in q.order_by(models.StaffAttendance.date.desc()).all():
        if a.marked_by not in who:
            who[a.marked_by] = who_label(db, a.marked_by)
        items.append({"date": a.date, "weekday": UZ_WEEK[datetime.date.fromisoformat(a.date).weekday()], "status": a.status,
                      "time": a.time, "left_time": a.left_time, "deadline": a.deadline, "reason": a.reason, "by": who[a.marked_by],
                      "edited": bool(a.edited_at),
                      "late_min": max(0, _mins(a.time) - _mins(a.deadline)) if a.status == "late" and a.time and a.deadline else 0,
                      "work_min": max(0, _mins(a.left_time) - _mins(a.time)) if a.time and a.left_time else 0})
    c = {k: sum(1 for i in items if i["status"] == k) for k in ("present", "late", "absent")}
    n = len(items)
    return {"person": {"id": t.id, "name": t.name, "phone": t.phone, "own_time": t.att_time,
                       "role": (t.position or "Xodim") if t.is_staff else (t.subject.name if t.subject else "O'qituvchi")},
            "items": items, **c, "excused": sum(1 for i in items if i["status"] == "absent" and i["reason"]),
            "late_min": sum(i["late_min"] for i in items),
            "percent": round((c["present"] + c["late"]) * 100 / n) if n else None}
