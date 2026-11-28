"""YANGI BO'LIM: O'qituvchining shaxsiy kabineti (mobil "profil" ko'rinishi).

O'qituvchi rahbar bergan login/parol bilan kirganda shu endpointlar orqali
o'zining: hozir olishi kerak bo'lgan summasini, nechta o'quvchisi borligini,
nechtasi shu oy to'lov qilgan/qilmaganini ko'radi. Login/parolni o'zgartirish
uchun umumiy /api/auth/change-my-credentials ishlatiladi (u current_user'ga
bog'liq, rol qanday bo'lishidan qat'iy nazar ishlaydi)."""
import re
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import or_, and_
from sqlalchemy.orm import Session

from .. import models, schemas, auth
from ..database import get_db
from ..utils import current_uz_month_name, format_group_label, now_timestamp_ms, clean_staff_phone, in_current_window
from ..student_links import find_duplicates
from .. import ledger
from ..audit import note as audit_note

router = APIRouter(prefix="/api/teacher", tags=["teacher-self"])


def my_students(db: Session, teacher: models.Teacher):
    """[(student, source, group_label)] — source: 'own' (asosiy), 'link' (ro'yxatimga qo'shilgan), 'pay' (to'lovdan ulush)."""
    out, seen = [], set()
    # v12.5: arxivdagi (markazdan ketgan) o'quvchilar hech qaysi o'qituvchida chiqmaydi
    for st in db.query(models.Student).filter(models.Student.type == "repetitor", models.Student.teacher_name == teacher.name,
                                              models.Student.subject_name == teacher.subject.name,
                                              models.Student.archived_at.is_(None)).all():
        seen.add(st.id); out.append((st, "own", st.group_label))
    for link, st in (db.query(models.StudentTeacher, models.Student).join(models.Student, models.Student.id == models.StudentTeacher.student_id)
                     .filter(models.StudentTeacher.teacher_id == teacher.id, models.Student.archived_at.is_(None)).all()):
        if st.id not in seen:
            seen.add(st.id); out.append((st, "link", link.group_label))
    for st in (db.query(models.Student).join(models.Payment, models.Payment.student_id == models.Student.id)
               .join(models.PaymentAllocation, models.PaymentAllocation.payment_id == models.Payment.id)
               .filter(models.PaymentAllocation.teacher_id == teacher.id, models.Student.archived_at.is_(None),
                       # v12.5: arxivdan qaytgan o'quvchi — faqat qaytgandan keyingi to'lovlar bo'yicha
                       or_(models.Student.returned_at.is_(None), models.Payment.timestamp >= models.Student.returned_at))
               .distinct().all()):
        if st.id not in seen:
            seen.add(st.id); out.append((st, "pay", None))
    return out


def teacher_payments(db: Session, teacher: models.Teacher, st: models.Student, source: str):
    """O'quvchining SHU o'qituvchiga tegishli to'lovlari: [(payment, ulush)].
    Ulush ajratilgan to'lov — shu o'qituvchiniki; asosiy o'quvchida ulushsiz (umuman bo'linmagan) to'lov ham hisobga olinadi."""
    full = f"{st.first_name} {st.last_name}"
    pays = db.query(models.Payment).filter(or_(models.Payment.student_id == st.id,
                                               and_(models.Payment.student_id.is_(None), models.Payment.student_name == full))).all()
    res = []
    for p in pays:
        allocs = db.query(models.PaymentAllocation).filter(models.PaymentAllocation.payment_id == p.id).all()
        if st.returned_at and int(p.timestamp) < int(st.returned_at):
            continue   # v12.5: arxivga ketishdan oldingi to'lovlar — yangi davrga kirmaydi
        mine = sum(int(a.amount) for a in allocs if a.teacher_id == teacher.id)
        if mine > 0 or (source == "own" and not allocs):
            res.append((p, mine))
    return res


@router.get("/dashboard", response_model=schemas.TeacherDashboardOut)
def teacher_dashboard(
    current_user: models.User = Depends(auth.require_teacher),
    db: Session = Depends(get_db),
):
    teacher = db.query(models.Teacher).filter(models.Teacher.id == current_user.teacher_id).first()
    if not teacher:
        raise HTTPException(status_code=404, detail="O'qituvchi topilmadi!")

    _perms = auth.user_perms(db, current_user)   # v13.13: rahbar ochib bergan menyular
    if teacher.is_staff or not teacher.subject:
        # v8.4: xodim kabineti - o'quvchilar yo'q, faqat oylik hisobi
        ledger.ensure_staff_accruals(db, teacher)
        accrued, paid_out, returned, owed = ledger.teacher_totals(db, teacher.id)
        return schemas.TeacherDashboardOut(
            teacher_name=teacher.name, subject_name=teacher.position or "Xodim", percent=None,
            students_count=0, paid_count=0, unpaid_count=0,
            total_allocated=accrued, total_paid_out=paid_out, total_returned=returned, owed=owed,
            current_month=current_uz_month_name(), students=[],
            is_staff=True, can_expenses="exp" in _perms, perms=sorted(_perms), shares_total=ledger.split_totals(db, teacher.id)[0],
            salary_total=ledger.split_totals(db, teacher.id)[1], position=teacher.position, monthly_salary=int(teacher.monthly_salary or 0),
            phone=teacher.phone,
        )

    percent = teacher.percent_override if teacher.percent_override is not None else teacher.subject.repetitor_percent
    current_month = current_uz_month_name()

    # v7.6: hisob-kitob yagona manbadan (app/ledger.py)
    ledger.ensure_staff_accruals(db, teacher)   # v13.13: qo'shimcha (adminlik) oylik bo'lsa
    allocated_sum, payouts_sum, returned_sum, owed = ledger.teacher_totals(db, teacher.id)
    shares_sum, salary_sum = ledger.split_totals(db, teacher.id)

    # v10.9: o'qituvchining o'quvchilari = asosiy (o'zi/rahbar biriktirgan) + o'z ro'yxatiga qo'shganlari
    #        + rahbar/admin to'lovidan unga ulush ajratilgan o'quvchilar. To'lov holati — faqat SHU
    #        o'qituvchiga tegishli to'lovlar (ulush ajratilgani) bo'yicha.
    entries = my_students(db, teacher)
    students_out = []
    paid_count = 0
    for st, source, glabel in entries:
        pays = teacher_payments(db, teacher, st, source)
        # v13.11: kabinetda faqat joriy davr (o'tgan yilning shu oylari aralashmaydi)
        pays = [(p, sh) for p, sh in pays if in_current_window(p.month, p.year)]
        # v11.7: o'qituvchiga o'quvchining to'liq to'lov summasi BERILMAYDI — faqat rahbar unga ajratgan ulush.
        #        Oy kaliti bor = shu oy to'langan (ulush 0 bo'lsa ham — masalan hali bo'linmagan to'lov).
        months = {}
        for p, share in pays:
            months[p.month] = months.get(p.month, 0) + int(share or 0)
        paid_this_month = current_month in months
        if paid_this_month:
            paid_count += 1
        students_out.append(schemas.TeacherDashboardStudentOut(
            id=st.id, first_name=st.first_name, last_name=st.last_name, phone=st.phone,
            group_label=glabel, paid_this_month=paid_this_month,
            total_paid=sum(int(share or 0) for _, share in pays),
            paid_months=months, month_paid=months.get(current_month, 0), added_by=st.added_by,
            payments=[{"month": p.month, "share": int(share or 0),
                       "date_str": schemas.PaymentOut.from_orm(p).date_str or ""}
                      for p, share in sorted(pays, key=lambda x: x[0].timestamp or 0, reverse=True)],
            source=source, class_name=st.class_name, phone2=st.phone2,
        ))
    students = entries

    return schemas.TeacherDashboardOut(
        teacher_name=teacher.name,
        subject_name=teacher.subject.name,
        percent=percent,
        students_count=len(students),
        paid_count=paid_count,
        unpaid_count=len(students) - paid_count,
        total_allocated=allocated_sum,
        total_paid_out=payouts_sum,
        total_returned=returned_sum,
        owed=owed,
        current_month=current_month,
        students=students_out,
        phone=teacher.phone,
        can_expenses="exp" in _perms, perms=sorted(_perms),
        shares_total=shares_sum, salary_total=salary_sum,
        position=teacher.position, monthly_salary=int(teacher.monthly_salary) if teacher.monthly_salary else None,
    )


class MyPhoneIn(BaseModel):
    phone: Optional[str] = Field(None, max_length=32)


@router.put("/phone")
def set_my_phone(data: MyPhoneIn, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    """v11.17: o'qituvchi/xodim o'z telefonini kiritadi — rahbarda ham shu raqam ko'rinadi, avans/oylik SMS'i shunga boradi."""
    t = db.query(models.Teacher).filter(models.Teacher.id == current_user.teacher_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Topilmadi!")
    try:
        old = t.phone
        t.phone = clean_staff_phone(data.phone)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.commit()
    audit_note(f"O'z telefon raqamini o'zgartirdi: {old or '—'} → {t.phone or '—'}", cat="staff", entity="teacher", entity_id=t.id)
    return {"ok": True, "phone": t.phone}


@router.get("/ledger", response_model=schemas.TeacherLedgerOut)
def my_ledger(
    current_user: models.User = Depends(auth.require_teacher),
    db: Session = Depends(get_db),
):
    """v7.6: o'qituvchi o'z hisob varag'ini ko'radi (faqat o'zinikini)."""
    teacher = db.query(models.Teacher).filter(models.Teacher.id == current_user.teacher_id).first()
    if not teacher:
        raise HTTPException(status_code=404, detail="O'qituvchi topilmadi!")
    ledger.ensure_staff_accruals(db, teacher)
    # v11.7: o'qituvchi faqat o'z ulushini ko'radi — o'quvchi qancha to'lagani yozilmaydi
    return ledger.teacher_ledger(db, teacher, hide_payment_amount=True)


@router.get("/months")
def my_months(
    ym: Optional[str] = None,
    current_user: models.User = Depends(auth.require_teacher),
    db: Session = Depends(get_db),
):
    """v13.48: o'qituvchi/xodim — tanlangan OY uchun qancha olishi kerak (faqat o'zinikini, faqat o'qish).
    Hisob /api/salary/months bilan aynan bir xil (ledger.month_breakdown)."""
    from ..utils import now_uz
    teacher = db.query(models.Teacher).filter(models.Teacher.id == current_user.teacher_id).first()
    if not teacher:
        raise HTTPException(status_code=404, detail="O'qituvchi topilmadi!")
    now = now_uz()
    cur = f"{now.year:04d}-{now.month:02d}"
    if ym and not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", ym):
        raise HTTPException(status_code=400, detail="Oy noto'g'ri")
    ym = ym or cur
    ledger.ensure_staff_accruals(db, teacher)
    per = ledger.month_breakdown(db, [teacher.id]).get(teacher.id, {})
    sy = now.year if now.month >= 9 else now.year - 1
    months = {cur, *ledger._periods(f"{sy:04d}-09", f"{sy + 1:04d}-08")}
    months.update(k for k, v in per.items() if any(v.values()))
    c = per.get(ym) or {"shares": 0, "salary": 0, "given": 0, "returned": 0}
    before = sum(v["shares"] + v["salary"] - v["given"] + v["returned"] for k, v in per.items() if k < ym)
    total = sum(v["shares"] + v["salary"] - v["given"] + v["returned"] for v in per.values())
    return {"ym": ym, "label": ledger.period_label(ym), "current": cur,
            "months": [{"ym": m, "label": ledger.period_label(m)} for m in sorted(months, reverse=True)],
            "me": dict(c, earned=c["shares"] + c["salary"], balance=c["shares"] + c["salary"] - c["given"] + c["returned"],
                       before=before, total=total)}


# =====================================================================
# v10.4: O'QITUVCHI O'ZI — guruhlarini va o'quvchilarini qo'shadi
#   * faqat fan o'qituvchisi (xodim — farrosh, zam direktor... — emas);
#   * qo'shilgan o'quvchi oddiy repetitor o'quvchi: Jami o'quvchilar, to'lov kiritish,
#     ulush hisobi — hammasi avvalgidek ishlaydi; added_by = o'qituvchi logini;
#   * o'qituvchi faqat o'z o'quvchilari va guruhlarini ko'radi.
# =====================================================================
_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _my_teacher(db: Session, user: models.User) -> models.Teacher:
    t = db.query(models.Teacher).filter(models.Teacher.id == user.teacher_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="O'qituvchi topilmadi!")
    if t.is_staff or not t.subject:
        raise HTTPException(status_code=403, detail="Bu bo'lim faqat fan o'qituvchilari uchun")
    return t


def _group_out(g: models.Group) -> dict:
    return {"id": g.id, "day_type": g.day_type, "start_time": g.start_time, "end_time": g.end_time, "label": format_group_label(g)}


class MyGroupIn(BaseModel):
    day_type: str
    start: str
    end: str


@router.get("/groups")
def my_groups(current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    t = _my_teacher(db, current_user)
    groups = db.query(models.Group).filter(models.Group.teacher_id == t.id).order_by(models.Group.start_time).all()
    counts = {}
    for st, src, gl in my_students(db, t):
        counts[gl] = counts.get(gl, 0) + 1
    return [{**_group_out(g), "students": counts.get(format_group_label(g), 0)} for g in groups]


@router.post("/groups")
def add_my_group(data: MyGroupIn, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    t = _my_teacher(db, current_user)
    a, b = _validate_group(data)
    if db.query(models.Group).filter(models.Group.teacher_id == t.id, models.Group.day_type == data.day_type,
                                     models.Group.start_time == a, models.Group.end_time == b).first():
        raise HTTPException(status_code=400, detail="Bunday guruh allaqachon bor!")
    g = models.Group(teacher_id=t.id, day_type=data.day_type, start_time=a, end_time=b)
    db.add(g)
    db.commit()
    db.refresh(g)
    audit_note(f"Guruh qo'shdi: {format_group_label(g)}", cat="stu", entity="group", entity_id=g.id)
    return {**_group_out(g), "students": 0}


def _validate_group(data: "MyGroupIn"):
    if data.day_type not in ("toq", "juft", "harkuni"):
        raise HTTPException(status_code=400, detail="Kunlarni tanlang!")
    a, b = (data.start or "").strip(), (data.end or "").strip()
    if not _TIME.match(a) or not _TIME.match(b):
        raise HTTPException(status_code=400, detail="Vaqtni to'g'ri kiriting (masalan 14:00)")
    a, b = a.zfill(5), b.zfill(5)
    if a >= b:
        raise HTTPException(status_code=400, detail="Tugash vaqti boshlanishidan keyin bo'lishi kerak!")
    return a, b


def _my_group(db: Session, t: models.Teacher, gid: int) -> models.Group:
    g = db.query(models.Group).filter(models.Group.id == gid, models.Group.teacher_id == t.id).first()
    if not g:
        raise HTTPException(status_code=404, detail="Guruh topilmadi!")
    return g


def _set_student_group(db: Session, t: models.Teacher, st: models.Student, source: str, label, by: str):
    """v13.35: o'quvchining SHU o'qituvchidagi guruhini o'zgartirish (faqat guruh yorlig'i — to'lov/ulush tegilmaydi).
    own — students.group_label; link — student_teachers.group_label; pay — (guruh berilsa) biriktirish yozuvi yaratiladi."""
    if source == "own":
        st.group_label = label
    elif source == "link":
        link = db.query(models.StudentTeacher).filter(models.StudentTeacher.student_id == st.id,
                                                      models.StudentTeacher.teacher_id == t.id).first()
        if link:
            link.group_label = label
    elif label:
        db.add(models.StudentTeacher(student_id=st.id, teacher_id=t.id, group_label=label, added_by=by, added_at=now_timestamp_ms()))


def _relabel(db: Session, t: models.Teacher, old: str, new):
    """Guruh nomi (kun/vaqt) o'zgarsa yoki guruh tozalansa — shu o'qituvchining shu yorliqli o'quvchilari."""
    n = 0
    for st, src, gl in my_students(db, t):
        if gl == old:
            _set_student_group(db, t, st, src, new, "")
            n += 1
    return n


@router.put("/groups/{gid}")
def edit_my_group(gid: int, data: MyGroupIn, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    """v13.35: guruh kunlari/vaqtini tahrirlash — o'quvchilar shu guruhda qoladi."""
    t = _my_teacher(db, current_user)
    g = _my_group(db, t, gid)
    a, b = _validate_group(data)
    if db.query(models.Group).filter(models.Group.teacher_id == t.id, models.Group.id != g.id, models.Group.day_type == data.day_type,
                                     models.Group.start_time == a, models.Group.end_time == b).first():
        raise HTTPException(status_code=400, detail="Bunday guruh allaqachon bor!")
    old = format_group_label(g)
    g.day_type, g.start_time, g.end_time = data.day_type, a, b
    new = format_group_label(g)
    n = _relabel(db, t, old, new) if old != new else 0
    db.commit()
    audit_note(f"Guruhni tahrirladi: {old} → {new}" + (f" ({n} ta o'quvchi)" if n else ""), cat="stu", entity="group", entity_id=g.id)
    return {**_group_out(g), "students": n}


@router.post("/groups/{gid}/clear")
def clear_my_group(gid: int, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    """v13.35: guruhni tozalash — hamma o'quvchilari "Guruhsiz"ga o'tadi (bazadan o'chmaydi)."""
    t = _my_teacher(db, current_user)
    g = _my_group(db, t, gid)
    label = format_group_label(g)
    n = _relabel(db, t, label, None)
    db.commit()
    audit_note(f"Guruhni tozaladi: {label} — {n} ta o'quvchi guruhsizga o'tdi", cat="stu", entity="group", entity_id=g.id)
    return {"ok": True, "moved": n}


@router.delete("/groups/{gid}")
def delete_my_group(gid: int, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    """v13.35: guruhni o'chirish — o'quvchilari bo'lsa "Guruhsiz"ga o'tadi (o'quvchilar o'chmaydi)."""
    t = _my_teacher(db, current_user)
    g = _my_group(db, t, gid)
    label = format_group_label(g)
    n = _relabel(db, t, label, None)
    audit_note(f"Guruhni o'chirdi: {label}" + (f" ({n} ta o'quvchi guruhsizga o'tdi)" if n else ""), cat="stu", entity="group", entity_id=g.id)
    db.delete(g)
    db.commit()
    return {"ok": True, "moved": n}


class MoveIn(BaseModel):
    student_ids: list[int] = Field(default_factory=list)
    group_id: Optional[int] = None   # None — guruhsiz (guruhdan chiqarish)


@router.post("/students/move")
def move_my_students(data: MoveIn, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    """v13.35: tanlangan o'quvchilarni boshqa guruhga o'tkazish (eski guruhida qolmaydi) yoki guruhdan chiqarish."""
    t = _my_teacher(db, current_user)
    label = format_group_label(_my_group(db, t, data.group_id)) if data.group_id else None
    want = set(data.student_ids or [])
    if not want:
        raise HTTPException(status_code=400, detail="O'quvchi tanlanmagan")
    names = []
    for st, src, gl in my_students(db, t):
        if st.id in want:
            if gl != label:
                _set_student_group(db, t, st, src, label, current_user.username)
            names.append(f"{st.last_name} {st.first_name}")
    if len(names) != len(want):
        raise HTTPException(status_code=400, detail="Ba'zi o'quvchilar sizning ro'yxatingizda emas")
    db.commit()
    audit_note((f"{len(names)} ta o'quvchini \"{label}\" guruhiga o'tkazdi" if label else f"{len(names)} ta o'quvchini guruhdan chiqardi (guruhsiz)")
               + ": " + ", ".join(names[:8]) + (" ..." if len(names) > 8 else ""), cat="stu", entity="group", entity_id=data.group_id)
    return {"ok": True, "moved": len(names), "group_label": label}


class RemoveIn(BaseModel):
    student_ids: list[int] = Field(default_factory=list)


@router.post("/students/remove")
def remove_my_students(data: RemoveIn, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    """v13.35: o'quvchini O'Z RO'YXATIMDAN olib tashlash (bazadan o'chmaydi, to'lovlari/ulushlari tegilmaydi).
    Sizga to'lovdan ulush ajratilgan o'quvchi ro'yxatdan chiqmaydi (hisob-kitob uchun) — faqat guruhsiz qoladi."""
    t = _my_teacher(db, current_user)
    want = set(data.student_ids or [])
    if not want:
        raise HTTPException(status_code=400, detail="O'quvchi tanlanmagan")
    removed, kept = [], []
    for st, src, gl in my_students(db, t):
        if st.id not in want:
            continue
        nm = f"{st.last_name} {st.first_name}"
        has_share = db.query(models.PaymentAllocation).join(models.Payment, models.Payment.id == models.PaymentAllocation.payment_id) \
            .filter(models.PaymentAllocation.teacher_id == t.id, models.Payment.student_id == st.id).first() is not None
        if has_share:
            _set_student_group(db, t, st, src, None, "")
            kept.append(nm)
            continue
        if src == "link":
            db.query(models.StudentTeacher).filter(models.StudentTeacher.student_id == st.id, models.StudentTeacher.teacher_id == t.id).delete()
        elif src == "own":
            st.teacher_name = st.subject_name = st.group_label = None
        removed.append(nm)
    db.commit()
    if removed:
        audit_note(f"{len(removed)} ta o'quvchini o'z ro'yxatidan chiqardi (bazada qoldi): " + ", ".join(removed[:8]) + (" ..." if len(removed) > 8 else ""),
                   cat="stu", entity="student")
    return {"ok": True, "removed": removed, "kept": kept}


class MyStudentIn(BaseModel):
    first_name: str = Field("", max_length=128)
    last_name: str = Field("", max_length=128)
    phone: str = Field("", max_length=32)
    phone2: Optional[str] = Field(None, max_length=32)
    group_id: Optional[int] = None
    link_student_id: Optional[int] = None   # v10.9: bazadagi o'quvchini ro'yxatimga biriktirish
    force_new: bool = False                 # v10.9: bir xil ismli bor, lekin bu boshqa bola


def _digits(x: str) -> str:
    return re.sub(r"\D", "", x or "")[-9:]


@router.post("/students")
def add_my_student(data: MyStudentIn, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    t = _my_teacher(db, current_user)
    group = None
    if data.group_id:
        group = db.query(models.Group).filter(models.Group.id == data.group_id, models.Group.teacher_id == t.id).first()
        if not group:
            raise HTTPException(status_code=400, detail="Guruh topilmadi!")
    glabel = format_group_label(group) if group else None
    mine = {st.id for st, _, _ in my_students(db, t)}

    # 1) bazadagi o'quvchini o'z ro'yxatimga qo'shish (yangi o'quvchi YARATILMAYDI)
    if data.link_student_id:
        st = db.query(models.Student).filter(models.Student.id == data.link_student_id).first()
        if not st:
            raise HTTPException(status_code=404, detail="O'quvchi topilmadi!")
        if st.id in mine:
            raise HTTPException(status_code=400, detail="Bu o'quvchi allaqachon sizning ro'yxatingizda!")
        if st.archived_at is not None:
            raise HTTPException(status_code=400, detail="Bu o'quvchi arxivda (markazdan ketgan). Admin yoki rahbar arxivdan qaytarsin.")
        db.add(models.StudentTeacher(student_id=st.id, teacher_id=t.id, group_label=glabel,
                                     added_by=current_user.username, added_at=now_timestamp_ms()))
        db.commit()
        audit_note(f"Bazadagi o'quvchini o'z ro'yxatiga qo'shdi: {st.last_name} {st.first_name}" + (f" ({glabel})" if glabel else ""),
                   cat="stu", entity="student", entity_id=st.id)
        return {"id": st.id, "first_name": st.first_name, "last_name": st.last_name, "phone": st.phone, "group_label": glabel, "linked": True}

    fn, ln, ph = " ".join(data.first_name.split()), " ".join(data.last_name.split()), data.phone.strip()
    if not fn or not ln:
        raise HTTPException(status_code=400, detail="Ism va familiyani kiriting!")
    if len(_digits(ph)) < 9:
        raise HTTPException(status_code=400, detail="Telefon raqamini to'liq kiriting (9 ta raqam)")
    # 2) bir xil ism-familiyali o'quvchi bazada bormi — avval so'raymiz
    dups = find_duplicates(db, fn, ln, ph)
    for d in dups:
        d["in_my_list"] = d["id"] in mine
    if any(d["in_my_list"] and d["exact_same"] for d in dups):
        raise HTTPException(status_code=400, detail="Bu o'quvchi allaqachon sizning ro'yxatingizda!")
    if any(d["exact_same"] and d.get("archived") for d in dups):
        raise HTTPException(status_code=400, detail="Bu o'quvchi arxivda (markazdan ketgan). Admin yoki rahbar arxivdan qaytarsin, keyin ro'yxatingizga qo'shasiz.")
    blocked = any(d["exact_same"] for d in dups)  # v11.8: ism va telefon bir xil — faqat biriktirish mumkin
    if dups and (blocked or not data.force_new):
        raise HTTPException(status_code=409, detail={"code": "duplicate_student", "matches": dups, "blocked": blocked})
    st = models.Student(first_name=fn, last_name=ln, phone=ph, phone2=(data.phone2 or "").strip() or None, type="repetitor",
                        subject_name=t.subject.name, teacher_name=t.name, group_label=glabel, added_by=current_user.username)
    db.add(st)
    db.commit()
    db.refresh(st)
    audit_note(f"O'quvchi qo'shdi: {st.last_name} {st.first_name} (repetitor, {t.subject.name}" + (f", {glabel}" if glabel else "") + f"), tel {st.phone}",
               cat="stu", entity="student", entity_id=st.id,
               details={"Ism": st.first_name, "Familiya": st.last_name, "Telefon": st.phone, "Fan": t.subject.name, "Guruh": glabel or "Guruhsiz"})
    return {"id": st.id, "first_name": st.first_name, "last_name": st.last_name, "phone": st.phone, "group_label": st.group_label}


@router.delete("/students/{sid}/link")
def remove_my_link(sid: int, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    """v10.9: o'z ro'yxatimga qo'shgan o'quvchini ro'yxatimdan chiqarish (bazadan O'CHMAYDI)."""
    t = _my_teacher(db, current_user)
    link = db.query(models.StudentTeacher).filter(models.StudentTeacher.student_id == sid, models.StudentTeacher.teacher_id == t.id).first()
    if not link:
        raise HTTPException(status_code=400, detail="Bu o'quvchini faqat rahbar yoki admin o'zgartira oladi")
    _st = db.query(models.Student).filter(models.Student.id == sid).first()
    audit_note(f"O'quvchini o'z ro'yxatidan chiqardi: {(_st.last_name + ' ' + _st.first_name) if _st else sid} (bazada qoldi)",
               cat="stu", entity="student", entity_id=sid)
    db.delete(link)
    db.commit()
    return {"ok": True}



# =====================================================================
# v13.47: O'QUVCHI QIDIRISH (o'qituvchi "O'quvchi qo'shish" oynasi) — ism yoki familiyaning bir qismini yozadi,
# bazadagi o'quvchilar chiqadi, bosilsa — guruhiga biriktiriladi. Telefon to'liq ko'rsatilmaydi (yashirilgan).
# =====================================================================
@router.get("/student-search")
def search_students(q: str = "", current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    from ..student_links import canon
    t = _my_teacher(db, current_user)
    words = [canon(w) for w in (q or "").split() if canon(w)]
    if not words or sum(len(w) for w in words) < 2:
        return {"items": []}
    mine = {st.id for st, _, _ in my_students(db, t)}
    out = []
    for st in db.query(models.Student).filter(models.Student.archived_at.is_(None)).all():
        toks = [canon(st.first_name), canon(st.last_name)]
        if all(any(tok.startswith(w) or (len(w) >= 3 and w in tok) for tok in toks) for w in words):
            d = re.sub(r"\D", "", st.phone or "")[-9:]
            score = sum(1 for w in words for tok in toks if tok.startswith(w))
            out.append((score, {
                "id": st.id, "name": f"{st.last_name} {st.first_name}",
                "phone_masked": f"+998 {d[:2]} *** ** {d[-2:]}" if len(d) == 9 else "",
                "where": (f"maktab, {st.class_name}" if st.type == "school" else
                          ("repetitor" + (f" • {st.subject_name} — {st.teacher_name}" if st.teacher_name else ""))),
                "in_my_list": st.id in mine,
            }))
    out.sort(key=lambda x: (-x[0], x[1]["name"].lower()))
    return {"items": [o for _, o in out[:15]], "total": len(out)}
