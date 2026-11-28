"""v13.35: O'QITUVCHI — TEST NATIJALARI va O'ZLASHTIRISH.

* Test turi: 'variant' (A/B/C/D — nechta to'g'ri topdi / nechtalik test) yoki 'written' (yozma — ball / maksimal ball).
* Foiz = natija / jami × 100 (1 xona aniqlikda). Kelmagan o'quvchi foizga va o'rtachaga KIRMAYDI.
* O'qituvchi faqat O'Z guruhlari va O'Z o'quvchilarini ko'radi/kiritadi.
* Hisob-kitob (to'lov, ulush, kassa, balans) bilan HECH QANDAY aloqasi yo'q — alohida jadvallar.
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import models, auth
from ..database import get_db
from ..utils import format_group_label, now_timestamp_ms, now_uz
from ..audit import note as audit_note
from .teacher_self import _my_teacher, my_students

router = APIRouter(prefix="/api/teacher/tests", tags=["teacher-tests"])

KINDS = {"variant": "Variantli test", "written": "Yozma ish"}


def pct(score, total):
    if score is None or not total:
        return None
    return round(float(score) * 100.0 / float(total), 1)


def _num(x):
    if x is None:
        return None
    x = float(x)
    return int(x) if x == int(x) else round(x, 2)


def _group_label(db: Session, t: models.Teacher, group_id):
    """group_id None (yoki 0) — guruhsizlar."""
    if not group_id:
        return None, None
    g = db.query(models.Group).filter(models.Group.id == group_id, models.Group.teacher_id == t.id).first()
    if not g:
        raise HTTPException(status_code=404, detail="Guruh topilmadi!")
    return g, format_group_label(g)


def _group_students(db: Session, t: models.Teacher, label):
    """Guruhdagi o'quvchilar (label None — guruhsizlar; guruhi o'chirilgan yorliqli o'quvchilar ham guruhsiz)."""
    labels = {format_group_label(g) for g in db.query(models.Group).filter(models.Group.teacher_id == t.id).all()}
    out = []
    for st, src, gl in my_students(db, t):
        if (label is None and (not gl or gl not in labels)) or (label is not None and gl == label):
            out.append(st)
    out.sort(key=lambda s: (f"{s.last_name} {s.first_name}").lower())
    return out


def _test_out(tt: models.TeacherTest, rows=None, full=False):
    rows = rows if rows is not None else []
    done = [r for r in rows if not r.absent and r.score is not None]
    ps = [pct(r.score, tt.total) for r in done]
    d = {
        "id": tt.id, "group_id": tt.group_id, "group_label": tt.group_label, "kind": tt.kind, "kind_label": KINDS.get(tt.kind, tt.kind),
        "total": tt.total, "title": tt.title, "date": tt.date, "time": tt.time, "subject": tt.subject, "teacher_name": tt.teacher_name,
        "count": len(done), "absent": sum(1 for r in rows if r.absent), "avg": round(sum(ps) / len(ps), 1) if ps else None,
        "best": max(ps) if ps else None, "worst": min(ps) if ps else None,
    }
    if full:
        d["results"] = [{"student_id": r.student_id, "name": r.student_name, "score": _num(r.score), "absent": bool(r.absent),
                         "note": r.note, "guest": bool(r.guest), "pct": None if r.absent else pct(r.score, tt.total)} for r in rows]
    return d


def _my_test(db: Session, t: models.Teacher, tid: int) -> models.TeacherTest:
    tt = db.query(models.TeacherTest).filter(models.TeacherTest.id == tid, models.TeacherTest.teacher_id == t.id).first()
    if not tt:
        raise HTTPException(status_code=404, detail="Test topilmadi!")
    return tt


def _rows(db: Session, tid: int):
    return db.query(models.TeacherTestResult).filter(models.TeacherTestResult.test_id == tid).all()


def _key(gid):
    return gid or 0


@router.get("")
def list_tests(group_id: Optional[int] = None, all: bool = False,
               current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    """Testlar ro'yxati (yangisi birinchi). group_id=0 — guruhsizlar; all=1 — hamma guruhlar."""
    t = _my_teacher(db, current_user)
    q = db.query(models.TeacherTest).filter(models.TeacherTest.teacher_id == t.id)
    if not all:
        q = q.filter(models.TeacherTest.group_id == group_id) if group_id else q.filter(models.TeacherTest.group_id.is_(None), models.TeacherTest.group_label == "Guruhsiz")
    tests = q.order_by(models.TeacherTest.date.desc(), models.TeacherTest.id.desc()).all()
    rows = {}
    if tests:
        for r in db.query(models.TeacherTestResult).filter(models.TeacherTestResult.test_id.in_([x.id for x in tests])).all():
            rows.setdefault(r.test_id, []).append(r)
    return [_test_out(x, rows.get(x.id, [])) for x in tests]


@router.get("/summary")
def tests_summary(current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    """Har bir guruhdagi testlar soni va oxirgi testning sanasi (kafellar uchun)."""
    t = _my_teacher(db, current_user)
    out = {}
    for x in db.query(models.TeacherTest).filter(models.TeacherTest.teacher_id == t.id).all():
        if not x.group_id and x.group_label != "Guruhsiz":
            continue   # guruhi o'chirilgan eski testlar
        k = str(_key(x.group_id))
        o = out.setdefault(k, {"count": 0, "last": None})
        o["count"] += 1
        if not o["last"] or x.date > o["last"]:
            o["last"] = x.date
    return out


@router.get("/roster")
def roster(group_id: Optional[int] = None, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    t = _my_teacher(db, current_user)
    g, label = _group_label(db, t, group_id)
    return {"group_id": g.id if g else None, "group_label": label, "subject": t.subject.name, "teacher_name": t.name,
            "students": [{"id": s.id, "name": f"{s.last_name} {s.first_name}"} for s in _group_students(db, t, label)]}


@router.get("/progress")
def progress(group_id: Optional[int] = None, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    """O'ZLASHTIRISH: guruhning hamma testlari (eskisi birinchi) va har bir o'quvchining har testdagi foizi + o'rtachasi."""
    t = _my_teacher(db, current_user)
    g, label = _group_label(db, t, group_id)
    q = db.query(models.TeacherTest).filter(models.TeacherTest.teacher_id == t.id)
    q = q.filter(models.TeacherTest.group_id == g.id) if g else q.filter(models.TeacherTest.group_id.is_(None), models.TeacherTest.group_label == "Guruhsiz")
    tests = q.order_by(models.TeacherTest.date.asc(), models.TeacherTest.id.asc()).all()
    rows = {}
    if tests:
        for r in db.query(models.TeacherTestResult).filter(models.TeacherTestResult.test_id.in_([x.id for x in tests])).all():
            rows.setdefault(r.test_id, []).append(r)
    current = {s.id: f"{s.last_name} {s.first_name}" for s in _group_students(db, t, label)}
    people = {}   # key -> {...}
    for x in tests:
        for r in rows.get(x.id, []):
            k = r.student_id if r.student_id is not None else "n:" + r.student_name
            p = people.setdefault(k, {"student_id": r.student_id, "name": current.get(r.student_id) or r.student_name, "scores": {}})
            p["scores"][str(x.id)] = {"pct": None if r.absent else pct(r.score, x.total), "score": _num(r.score), "absent": bool(r.absent), "guest": bool(r.guest)}
    for sid, nm in current.items():
        people.setdefault(sid, {"student_id": sid, "name": nm, "scores": {}})
    out = []
    for k, p in people.items():
        vals = [v["pct"] for v in p["scores"].values() if v["pct"] is not None]
        p["avg"] = round(sum(vals) / len(vals), 1) if vals else None
        p["taken"] = len(vals)
        p["missed"] = sum(1 for v in p["scores"].values() if v["absent"])
        p["in_group"] = p["student_id"] in current
        # mehmon — guruhda yo'q va testlarda faqat mehmon sifatida qatnashgan
        p["guest"] = (not p["in_group"]) and bool(p["scores"]) and all(v.get("guest") for v in p["scores"].values())
        # oxirgi ikki natija farqi — o'sish/pasayish
        seq = [p["scores"][str(x.id)]["pct"] for x in tests if str(x.id) in p["scores"] and p["scores"][str(x.id)]["pct"] is not None]
        p["trend"] = round(seq[-1] - seq[-2], 1) if len(seq) >= 2 else None
        out.append(p)
    out.sort(key=lambda p: p["name"].lower())
    return {"group_id": g.id if g else None, "group_label": label, "subject": t.subject.name, "teacher_name": t.name,
            "tests": [_test_out(x, rows.get(x.id, [])) for x in tests], "students": out}


@router.get("/{tid}")
def get_test(tid: int, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    t = _my_teacher(db, current_user)
    tt = _my_test(db, t, tid)
    rows = sorted(_rows(db, tt.id), key=lambda r: r.student_name.lower())
    return _test_out(tt, rows, full=True)


class ResultIn(BaseModel):
    student_id: Optional[int] = None      # None — ro'yxatda yo'q mehmon (faqat ism)
    name: Optional[str] = Field(None, max_length=200)
    guest: bool = False
    score: Optional[float] = None
    absent: bool = False
    note: Optional[str] = Field(None, max_length=200)


class TestIn(BaseModel):
    group_id: Optional[int] = None
    kind: str
    total: int
    title: Optional[str] = Field(None, max_length=160)
    date: Optional[str] = None
    results: list[ResultIn] = Field(default_factory=list)


def _apply(db: Session, t: models.Teacher, tt: models.TeacherTest, data: TestIn, label):
    if data.kind not in KINDS:
        raise HTTPException(status_code=400, detail="Test turini tanlang")
    total = int(data.total or 0)
    if total < 1 or total > 1000:
        raise HTTPException(status_code=400, detail="Test nechtalik ekanini kiriting (1 dan 1000 gacha)")
    allowed = {st.id: f"{st.last_name} {st.first_name}" for st, _, _ in my_students(db, t)}
    old = {}
    for row in (_rows(db, tt.id) if tt.id else []):
        old[("s", row.student_id) if row.student_id is not None else ("n", row.student_name.lower())] = row
    seen, kept = set(), []
    for r in data.results:
        if r.student_id is not None:
            k = ("s", r.student_id)
            if r.student_id not in allowed and k not in old:
                raise HTTPException(status_code=400, detail="Bu o'quvchi sizning ro'yxatingizda emas")
            nm = allowed.get(r.student_id) or old[k].student_name
        else:
            nm = " ".join((r.name or "").split())
            if len(nm) < 2:
                raise HTTPException(status_code=400, detail="Mehmon o'quvchining ism-familiyasini yozing")
            k = ("n", nm.lower())
        if k in seen:
            continue
        seen.add(k)
        score = None
        if not r.absent:
            if r.score is None:
                continue   # natija kiritilmagan — saqlanmaydi
            score = float(r.score)
            if score < 0 or score > total:
                raise HTTPException(status_code=400, detail=f"{nm}: natija 0 dan {total} gacha bo'lishi kerak")
            if data.kind == "variant" and score != int(score):
                raise HTTPException(status_code=400, detail="Variantli testda to'g'ri javoblar soni butun son bo'ladi")
        kept.append((k, r, nm, score))
    if not kept:
        raise HTTPException(status_code=400, detail="Hech bir o'quvchiga natija kiritilmagan")
    tt.kind, tt.total = data.kind, total
    tt.title = (data.title or "").strip() or None
    keep_keys = {k for k, _, _, _ in kept}
    for k, row in old.items():
        if k not in keep_keys:
            db.delete(row)
    for k, r, nm, score in kept:
        row = old.get(k)
        if not row:
            row = models.TeacherTestResult(test_id=tt.id, student_id=r.student_id, student_name=nm)
            db.add(row)
        row.student_name = nm
        row.score, row.absent, row.note = score, bool(r.absent), (r.note or "").strip() or None
        row.guest = bool(r.guest or r.student_id is None)
    return len(kept)


@router.post("")
def create_test(data: TestIn, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    t = _my_teacher(db, current_user)
    g, label = _group_label(db, t, data.group_id)
    now = now_uz()
    date = (data.date or "").strip() or now.date().isoformat()
    if len(date) != 10 or date > now.date().isoformat():
        raise HTTPException(status_code=400, detail="Sana noto'g'ri (kelajak sana bo'lmaydi)")
    tt = models.TeacherTest(teacher_id=t.id, group_id=g.id if g else None, group_label=label or "Guruhsiz", subject=t.subject.name,
                            teacher_name=t.name, kind=data.kind, total=max(1, int(data.total or 1)), date=date, time=now.strftime("%H:%M"),
                            created_at=now_timestamp_ms(), created_by=current_user.username)
    db.add(tt)
    db.flush()
    n = _apply(db, t, tt, data, label)
    db.commit()
    db.refresh(tt)
    audit_note(f"Test natijalarini kiritdi: {label or 'Guruhsiz'}, {KINDS[tt.kind]} ({tt.total} talik), {n} ta o'quvchi",
               cat="stu", entity="test", entity_id=tt.id)
    return _test_out(tt, sorted(_rows(db, tt.id), key=lambda r: r.student_name.lower()), full=True)


@router.put("/{tid}")
def update_test(tid: int, data: TestIn, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    t = _my_teacher(db, current_user)
    tt = _my_test(db, t, tid)
    if data.date:
        if len(data.date) != 10 or data.date > now_uz().date().isoformat():
            raise HTTPException(status_code=400, detail="Sana noto'g'ri (kelajak sana bo'lmaydi)")
        tt.date = data.date
    label = tt.group_label if tt.group_id else None
    n = _apply(db, t, tt, data, label)
    tt.updated_at = now_timestamp_ms()
    db.commit()
    audit_note(f"Test natijalarini tahrirladi: {tt.group_label}, {tt.date}, {n} ta o'quvchi", cat="stu", entity="test", entity_id=tt.id)
    return _test_out(tt, sorted(_rows(db, tt.id), key=lambda r: r.student_name.lower()), full=True)


@router.delete("/{tid}")
def delete_test(tid: int, current_user: models.User = Depends(auth.require_teacher), db: Session = Depends(get_db)):
    t = _my_teacher(db, current_user)
    tt = _my_test(db, t, tid)
    audit_note(f"Testni o'chirdi: {tt.group_label}, {tt.date} ({KINDS.get(tt.kind, tt.kind)}, {tt.total} talik)", cat="stu", entity="test", entity_id=tt.id)
    db.query(models.TeacherTestResult).filter(models.TeacherTestResult.test_id == tt.id).delete()
    db.delete(tt)
    db.commit()
    return {"ok": True}
