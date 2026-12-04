"""v13.47: YANGI O'QUVCHILAR (sinov darslari).

Yangi bola yozilib ketadi — u haqiqatan keladimi, yo'qmi, noma'lum. Shuning uchun u avval shu ro'yxatga
tushadi (asosiy bazaga — Jami o'quvchilar, o'qituvchi ro'yxati, to'lov, yo'qlama — KIRMAYDI).
Har kelgan darsi belgilanadi ("✓ Bugun keldi"). Keyin:
  * "Asosiy o'quvchilarga qo'shish" — oddiy o'quvchi yaratiladi (bir xil ism/telefon tekshiruvi bilan);
  * "Arxivga" — kelmadi; arxivdan qaytarish mumkin.
HECH QACHON O'CHIRILMAYDI. Hisob-kitobga aloqasi yo'q.
"""
import datetime
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import models, schemas, auth
from ..database import get_db
from ..utils import format_group_label, now_timestamp_ms, now_uz, ts_to_uz_datestring
from ..student_links import find_duplicates, who_label
from ..audit import note as audit_note

router = APIRouter(prefix="/api/prospects", tags=["prospects"])
_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _digits(x) -> str:
    return re.sub(r"\D", "", x or "")


def _clean_phone(x: Optional[str], required: bool) -> Optional[str]:
    d = _digits(x)
    if d.startswith("998") and len(d) == 12:
        d = d[3:]
    if not d:
        if required:
            raise HTTPException(status_code=400, detail="Telefon raqamini kiriting!")
        return None
    if len(d) != 9:
        raise HTTPException(status_code=400, detail="Telefon raqami 9 ta raqam bo'lsin (masalan 90 123 45 67)")
    return d


def _out(db: Session, p: models.Prospect, who: dict) -> dict:
    def w(u):
        if u and u not in who:
            who[u] = who_label(db, u)
        return who.get(u, "") if u else ""
    visits = p.visits if isinstance(p.visits, list) else []
    return {
        "id": p.id, "first_name": p.first_name, "last_name": p.last_name, "phone": p.phone, "phone2": p.phone2,
        "type": p.type, "class_name": p.class_name, "teacher_id": p.teacher_id, "group_id": p.group_id,
        "teacher_name": p.teacher_name, "subject_name": p.subject_name, "group_label": p.group_label,
        "come_date": p.come_date, "come_time": p.come_time, "note": p.note,
        "visits": sorted([{"date": v.get("date"), "by": w(v.get("by"))} for v in visits if isinstance(v, dict)], key=lambda v: v["date"] or ""),
        "status": p.status, "archive_reason": p.archive_reason, "student_id": p.student_id,
        "created_at": int(p.created_at), "created_str": ts_to_uz_datestring(p.created_at), "created_by": w(p.created_by),
        "decided_at": int(p.decided_at) if p.decided_at else None, "decided_str": ts_to_uz_datestring(p.decided_at) if p.decided_at else None,
        "decided_by": w(p.decided_by),
    }


def _get(db: Session, pid: int) -> models.Prospect:
    p = db.query(models.Prospect).filter(models.Prospect.id == pid).first()
    if not p:
        raise HTTPException(status_code=404, detail="Topilmadi!")
    return p


def _apply_place(db: Session, p: models.Prospect, type_: Optional[str], class_name: Optional[str], teacher_id: Optional[int], group_id: Optional[int]):
    """Qayerga keladi (hammasi ixtiyoriy): maktab sinfi yoki repetitor o'qituvchi/guruhi."""
    p.type = type_ if type_ in ("school", "repetitor") else None
    p.class_name = ((class_name or "").strip()[:16] or None) if p.type == "school" else None
    p.teacher_id = p.group_id = None
    p.teacher_name = p.subject_name = p.group_label = None
    if p.type == "repetitor" and teacher_id:
        t = db.query(models.Teacher).filter(models.Teacher.id == teacher_id).first()
        if not t or t.is_staff or not t.subject:
            raise HTTPException(status_code=400, detail="O'qituvchi topilmadi!")
        p.teacher_id, p.teacher_name, p.subject_name = t.id, t.name, t.subject.name
        if group_id:
            g = db.query(models.Group).filter(models.Group.id == group_id).first()
            if not g or g.teacher_id != t.id:
                raise HTTPException(status_code=400, detail="Guruh topilmadi yoki bu o'qituvchiga tegishli emas!")
            p.group_id, p.group_label = g.id, format_group_label(g)


class ProspectIn(BaseModel):
    first_name: str = Field("", max_length=128)
    last_name: str = Field("", max_length=128)
    phone: str = Field("", max_length=32)
    phone2: Optional[str] = Field(None, max_length=32)
    type: Optional[str] = None
    class_name: Optional[str] = None
    teacher_id: Optional[int] = None
    group_id: Optional[int] = None
    come_date: Optional[str] = None
    come_time: Optional[str] = None
    note: Optional[str] = Field(None, max_length=300)
    allow_duplicate: bool = False


def _validate(db: Session, data: ProspectIn, p: models.Prospect, exclude_id: Optional[int] = None):
    fn, ln = " ".join((data.first_name or "").split()), " ".join((data.last_name or "").split())
    if not fn or not ln:
        raise HTTPException(status_code=400, detail="Ism va familiyani kiriting!")
    phone = _clean_phone(data.phone, True)
    phone2 = _clean_phone(data.phone2, False)
    if data.come_date and not _DATE.match(data.come_date):
        raise HTTPException(status_code=400, detail="Sana noto'g'ri")
    if data.come_time and not _TIME.match(data.come_time):
        raise HTTPException(status_code=400, detail="Vaqt noto'g'ri (masalan 14:00)")
    # asosiy bazada bormi / boshqa yangi o'quvchi sifatida yozilganmi
    if not data.allow_duplicate:
        dups = [d for d in find_duplicates(db, fn, ln, phone) if d["match"] != "sibling"]
        if dups:
            raise HTTPException(status_code=409, detail={"code": "in_students", "matches": dups,
                                                         "message": "Shunday o'quvchi asosiy bazada bor"})
        q = db.query(models.Prospect).filter(models.Prospect.status == "new", models.Prospect.phone == phone)
        if exclude_id:
            q = q.filter(models.Prospect.id != exclude_id)
        same = [x for x in q.all() if x.first_name.lower() == fn.lower() and x.last_name.lower() == ln.lower()]
        if same:
            raise HTTPException(status_code=409, detail={"code": "in_prospects", "id": same[0].id,
                                                         "message": "Bu bola yangi o'quvchilar ro'yxatida allaqachon bor"})
    p.first_name, p.last_name, p.phone, p.phone2 = fn, ln, phone, phone2
    _apply_place(db, p, data.type, data.class_name, data.teacher_id, data.group_id)
    p.come_date = data.come_date or None
    p.come_time = data.come_time or None
    p.note = (data.note or "").strip() or None


def _where(p) -> str:
    if p.type == "school":
        return f"maktab, {p.class_name or 'sinfsiz'}"
    if p.type == "repetitor":
        return "repetitor" + (f", {p.subject_name} — {p.teacher_name}" if p.teacher_name else "") + (f", {p.group_label}" if p.group_label else "")
    return "turi aniqlanmagan"


@router.get("")
def list_prospects(status: Optional[str] = None, current_user: models.User = Depends(auth.require_perm('students')), db: Session = Depends(get_db)):
    q = db.query(models.Prospect)
    if status in ("new", "enrolled", "archived"):
        q = q.filter(models.Prospect.status == status)
    who = {}
    items = [_out(db, p, who) for p in q.order_by(models.Prospect.id.desc()).all()]
    counts = {"new": 0, "enrolled": 0, "archived": 0}
    for st, in db.query(models.Prospect.status).all():
        counts[st] = counts.get(st, 0) + 1
    return {"items": items, "counts": counts, "today": now_uz().strftime("%Y-%m-%d")}


@router.post("")
def create_prospect(data: ProspectIn, current_user: models.User = Depends(auth.require_perm('students')), db: Session = Depends(get_db)):
    p = models.Prospect(created_at=now_timestamp_ms(), created_by=current_user.username, status="new", visits=[])
    _validate(db, data, p)
    db.add(p)
    db.commit()
    db.refresh(p)
    audit_note(f"Yangi o'quvchi yozildi (sinov): {p.last_name} {p.first_name}, tel {p.phone} ({_where(p)})"
               + (f", kelishi {p.come_date} {p.come_time or ''}" if p.come_date else ""), cat="stu", entity="prospect", entity_id=p.id)
    return _out(db, p, {})


@router.put("/{pid}")
def edit_prospect(pid: int, data: ProspectIn, current_user: models.User = Depends(auth.require_perm('students')), db: Session = Depends(get_db)):
    p = _get(db, pid)
    if p.status != "new":
        raise HTTPException(status_code=400, detail="Faqat kutilayotgan yangi o'quvchini tahrirlash mumkin")
    _validate(db, data, p, exclude_id=p.id)
    db.commit()
    audit_note(f"Yangi o'quvchini tahrirladi: {p.last_name} {p.first_name} ({_where(p)})", cat="stu", entity="prospect", entity_id=p.id)
    return _out(db, p, {})


class VisitIn(BaseModel):
    date: Optional[str] = None


@router.post("/{pid}/visit")
def toggle_visit(pid: int, data: VisitIn, current_user: models.User = Depends(auth.require_perm('students')), db: Session = Depends(get_db)):
    """Shu kuni darsga keldi / belgini olib tashlash (bir kunga bitta belgi)."""
    p = _get(db, pid)
    if p.status != "new":
        raise HTTPException(status_code=400, detail="Bu o'quvchi endi kutilayotganlar ro'yxatida emas")
    today = now_uz().strftime("%Y-%m-%d")
    d = (data.date or today)[:10]
    if not _DATE.match(d) or d > today:
        raise HTTPException(status_code=400, detail="Sana noto'g'ri (kelajak bo'lmaydi)")
    vs = [v for v in (p.visits or []) if isinstance(v, dict)]
    if any(v.get("date") == d for v in vs):
        vs = [v for v in vs if v.get("date") != d]
        added = False
    else:
        vs.append({"date": d, "by": current_user.username})
        added = True
    p.visits = vs
    db.commit()
    audit_note(f"Yangi o'quvchi {p.last_name} {p.first_name}: {d} — " + ("darsga keldi" if added else "kelgan belgisi olib tashlandi")
               + f" (jami {len(vs)} dars)", cat="stu", entity="prospect", entity_id=p.id)
    return _out(db, p, {})


class EnrollIn(BaseModel):
    type: str
    class_name: Optional[str] = None
    teacher_id: Optional[int] = None
    group_id: Optional[int] = None
    allow_duplicate: bool = False


@router.post("/{pid}/enroll")
def enroll(pid: int, data: EnrollIn, current_user: models.User = Depends(auth.require_perm('students')), db: Session = Depends(get_db)):
    """Asosiy o'quvchilarga qo'shish — oddiy "O'quvchi qo'shish" bilan aynan bir xil tekshiruvlar (takror, arxiv)."""
    p = _get(db, pid)
    if p.status != "new":
        raise HTTPException(status_code=400, detail="Bu o'quvchi allaqachon qo'shilgan yoki arxivda")
    from .students import create_student
    st = create_student(schemas.StudentIn(first_name=p.first_name, last_name=p.last_name, phone=p.phone, phone2=p.phone2,
                                          type=data.type, class_name=data.class_name, teacher_id=data.teacher_id, group_id=data.group_id,
                                          allow_duplicate=data.allow_duplicate), current_user, db)
    p = _get(db, pid)
    p.status, p.student_id = "enrolled", st.id
    p.decided_at, p.decided_by = now_timestamp_ms(), current_user.username
    db.commit()
    audit_note(f"Yangi o'quvchi asosiy bazaga qo'shildi: {p.last_name} {p.first_name} ({len(p.visits or [])} ta sinov darsiga kelgan)",
               cat="stu", entity="student", entity_id=st.id)
    return {"ok": True, "student_id": st.id, "prospect": _out(db, p, {})}


class ArchiveIn(BaseModel):
    reason: Optional[str] = Field(None, max_length=200)


@router.post("/{pid}/archive")
def archive(pid: int, data: ArchiveIn, current_user: models.User = Depends(auth.require_perm('students')), db: Session = Depends(get_db)):
    p = _get(db, pid)
    if p.status != "new":
        raise HTTPException(status_code=400, detail="Faqat kutilayotgan o'quvchini arxivga o'tkazish mumkin")
    p.status, p.archive_reason = "archived", (data.reason or "").strip() or None
    p.decided_at, p.decided_by = now_timestamp_ms(), current_user.username
    db.commit()
    audit_note(f"Yangi o'quvchi arxivga: {p.last_name} {p.first_name}" + (f" — {p.archive_reason}" if p.archive_reason else ""),
               cat="stu", entity="prospect", entity_id=p.id)
    return _out(db, p, {})


@router.post("/{pid}/restore")
def restore(pid: int, current_user: models.User = Depends(auth.require_perm('students')), db: Session = Depends(get_db)):
    p = _get(db, pid)
    if p.status != "archived":
        raise HTTPException(status_code=400, detail="Faqat arxivdagini qaytarish mumkin")
    p.status, p.archive_reason, p.decided_at, p.decided_by = "new", None, None, None
    db.commit()
    audit_note(f"Yangi o'quvchi arxivdan qaytarildi: {p.last_name} {p.first_name}", cat="stu", entity="prospect", entity_id=p.id)
    return _out(db, p, {})
