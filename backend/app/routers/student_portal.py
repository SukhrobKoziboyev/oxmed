"""v13.56: O'QUVCHI KABINETI.

* Login/parolni RAHBAR yoki ADMIN (yoki "O'quvchilar" ruxsati bor xodim) beradi: Jami o'quvchilar → o'quvchi kartasi →
  "🔑 Kabinetga kirish" (admin_router: /api/students/{id}/login).
* O'quvchi (role "O'quvchi", users.student_id) FAQAT o'zining ma'lumotini ko'radi (router: /api/student/...):
  bosh sahifa, yo'qlama (maktab + guruh darslari), test natijalari (fanlar bo'yicha), to'lovlar va qarz, dars jadvali.
  Boshqa o'quvchilarning ismi, o'qituvchilarning ulushi, markaz kassasi — HECH QAYERDA yo'q.
  Testda faqat umumiy ko'rsatkich (guruh o'rtachasi, nechanchi o'rin) — boshqalarning ismi chiqmaydi.
* Faqat O'QISH. O'quvchi hech narsani o'zgartira olmaydi (faqat o'z login/paroli — /api/auth/change-my-credentials).
* Hisob-kitob (to'lov, ulush, kassa, balans) bilan HECH QANDAY aloqasi yo'q.
"""
import datetime
import re
import secrets
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import or_, and_
from sqlalchemy.orm import Session

from .. import models, auth
from ..database import get_db
from ..student_links import student_teachers, who_label
from ..utils import (UZ_MONTHS, UZ_TZ, now_uz, ts_to_uz_datestring, utc_naive_to_uz_string, auto_year,
                     format_group_label, in_current_window)
from ..audit import note as audit_note

admin_router = APIRouter(prefix="/api/students", tags=["student-login"])
router = APIRouter(prefix="/api/student", tags=["student-portal"])

UZ_WEEK = ["Dushanba", "Seshanba", "Chorshanba", "Payshanba", "Juma", "Shanba", "Yakshanba"]
DAY_NUMS = {"toq": [0, 2, 4], "juft": [1, 3, 5], "harkuni": [0, 1, 2, 3, 4, 5]}
DAY_TXT = {"toq": "Dushanba, Chorshanba, Juma", "juft": "Seshanba, Payshanba, Shanba", "harkuni": "Har kuni (Du–Sha)"}
UNEXCUSED = {"sababsiz", "sababi aytilmagan", ""}


# ============================================================ yordamchilar
_LAT = str.maketrans({"ʻ": "", "ʼ": "", "'": "", "`": "", "‘": "", "’": "", "ʹ": ""})
_CYR = {"а": "a", "б": "b", "в": "v", "г": "g", "ғ": "g", "д": "d", "е": "e", "ё": "yo", "ж": "j", "з": "z", "и": "i",
        "й": "y", "к": "k", "қ": "q", "л": "l", "м": "m", "н": "n", "о": "o", "ў": "o", "п": "p", "р": "r", "с": "s",
        "т": "t", "у": "u", "ф": "f", "х": "x", "ҳ": "h", "ц": "s", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "", "ь": "",
        "ы": "i", "э": "e", "ю": "yu", "я": "ya"}


def _slug(x: str) -> str:
    x = (x or "").lower().translate(_LAT)
    x = "".join(_CYR.get(c, c) for c in x)
    return re.sub(r"[^a-z0-9]", "", x)


def suggest_login(db: Session, st: models.Student) -> str:
    base = (_slug(st.last_name) or "oquvchi")[:14]
    f = _slug(st.first_name)
    if f:
        base = f"{base}.{f[:10]}"
    if len(base) < 4:
        base = (base + "0000")[:4]
    name, i = base, 1
    while db.query(models.User).filter(models.User.username == name).first():
        i += 1
        name = f"{base}{i}"
    return name


def suggest_password() -> str:
    return "".join(secrets.choice("0123456789") for _ in range(6))


def _student_user(db: Session, sid: int) -> Optional[models.User]:
    return db.query(models.User).filter(models.User.role == auth.ROLE_STUDENT, models.User.student_id == sid).first()


def _st(db: Session, sid: int) -> models.Student:
    st = db.query(models.Student).filter(models.Student.id == sid).first()
    if not st:
        raise HTTPException(status_code=404, detail="O'quvchi topilmadi!")
    return st


def _me(db: Session, user: models.User) -> models.Student:
    return _st(db, user.student_id)


def _payments(db: Session, st: models.Student):
    full = f"{st.first_name} {st.last_name}"
    return (db.query(models.Payment).filter(or_(models.Payment.student_id == st.id,
            and_(models.Payment.student_id.is_(None), models.Payment.student_name == full, models.Payment.student_phone == st.phone)))
            .order_by(models.Payment.timestamp.desc(), models.Payment.id.desc()).all())


def _ym(p):
    return (p.year or (auto_year(p.month, p.timestamp) if p.month in UZ_MONTHS else 0), p.month)


def _ym_sort(y, m):
    return (y or 0) * 100 + (UZ_MONTHS.index(m) + 1 if m in UZ_MONTHS else 0)


def _masked(ph: str) -> str:
    d = re.sub(r"\D", "", ph or "")[-9:]
    return f"+998 {d[:2]} {d[2:5]} {d[5:7]} {d[7:9]}" if len(d) == 9 else (ph or "")


# ============================================================ ADMIN: login berish
class LoginIn(BaseModel):
    username: Optional[str] = None
    password: Optional[str] = None


def _login_out(db: Session, st: models.Student, u: Optional[models.User]) -> dict:
    return {"student_id": st.id, "exists": bool(u), "username": u.username if u else None,
            "password": auth.decrypt_pw(getattr(u, "password_enc", None)) if u else None,
            "last_seen": int(u.last_seen) if u and u.last_seen else None,
            "suggest_username": None if u else suggest_login(db, st),
            "suggest_password": None if u else suggest_password(),
            "archived": st.archived_at is not None}


@admin_router.get("/{student_id}/login")
def get_login(student_id: int, current_user: models.User = Depends(auth.require_perm("students")), db: Session = Depends(get_db)):
    st = _st(db, student_id)
    return _login_out(db, st, _student_user(db, st.id))


@admin_router.post("/{student_id}/login")
def set_login(student_id: int, data: LoginIn, current_user: models.User = Depends(auth.require_perm("students")),
              db: Session = Depends(get_db)):
    """Yangi login berish yoki mavjudini o'zgartirish (login va/yoki parol)."""
    st = _st(db, student_id)
    if st.archived_at is not None:
        raise HTTPException(status_code=400, detail="Bu o'quvchi arxivda — avval arxivdan qaytaring.")
    username = (data.username or "").strip()
    password = (data.password or "").strip()
    u = _student_user(db, st.id)
    if username:
        if len(username) < 4:
            raise HTTPException(status_code=400, detail="Login kamida 4 ta belgidan iborat bo'lishi kerak!")
        if len(username) > 64 or not re.fullmatch(r"[A-Za-z0-9._\-]+", username):
            raise HTTPException(status_code=400, detail="Loginda faqat lotin harflari, raqam, nuqta, chiziqcha bo'lsin.")
        q = db.query(models.User).filter(models.User.username == username)
        if u:
            q = q.filter(models.User.id != u.id)
        if q.first() or auth.is_dev_login(username):
            raise HTTPException(status_code=400, detail="Bu login band! Boshqasini yozing.")
    if password and len(password) < 6:
        raise HTTPException(status_code=400, detail="Parol kamida 6 ta belgidan iborat bo'lishi kerak!")
    name = f"{st.last_name} {st.first_name}"
    if not u:
        if not username or not password:
            raise HTTPException(status_code=400, detail="Login va parolni kiriting!")
        u = models.User(username=username, password_hash="", role=auth.ROLE_STUDENT, student_id=st.id)
        auth.set_password(u, password)
        db.add(u)
        audit_note(f"O'quvchiga kabinet logini berdi: {name} — login \"{username}\"", cat="stu", entity="student", entity_id=st.id)
    else:
        if not username and not password:
            raise HTTPException(status_code=400, detail="Yangi login yoki parolni kiriting!")
        old = u.username
        if username and username != u.username:
            u.username = username
        if password:
            auth.set_password(u, password)
        audit_note(f"O'quvchi kabineti login/parolini o'zgartirdi: {name} — "
                   + ", ".join(x for x in ((f"login \"{old}\" → \"{u.username}\"" if old != u.username else ""),
                                           ("parol yangilandi" if password else "")) if x),
                   cat="stu", entity="student", entity_id=st.id)
    db.commit()
    return _login_out(db, st, u)


@admin_router.delete("/{student_id}/login")
def delete_login(student_id: int, current_user: models.User = Depends(auth.require_perm("students")), db: Session = Depends(get_db)):
    """Kabinetga kirishni yopish (login o'chadi; o'quvchi ma'lumotlari — to'lov, yo'qlama, test — o'zgarmaydi)."""
    st = _st(db, student_id)
    u = _student_user(db, st.id)
    if not u:
        raise HTTPException(status_code=404, detail="Bu o'quvchida login yo'q.")
    try:
        db.query(models.PushSubscription).filter(models.PushSubscription.user_id == u.id).delete()
    except Exception:  # noqa: BLE001
        pass
    try:
        db.query(models.WebAuthnCredential).filter(models.WebAuthnCredential.user_id == u.id).delete()
    except Exception:  # noqa: BLE001
        pass
    db.delete(u)
    audit_note(f"O'quvchi kabinetiga kirishni yopdi: {st.last_name} {st.first_name} (login \"{u.username}\")",
               cat="stu", entity="student", entity_id=st.id)
    db.commit()
    return {"ok": True}


@admin_router.get("/logins/summary")
def logins_summary(current_user: models.User = Depends(auth.require_perm("students")), db: Session = Depends(get_db)):
    """Kimda kabinet logini bor — Jami o'quvchilar ro'yxatidagi belgi uchun: {student_id: last_seen|0}."""
    rows = db.query(models.User.student_id, models.User.last_seen).filter(models.User.role == auth.ROLE_STUDENT,
                                                                          models.User.student_id.isnot(None)).all()
    return {"logins": {str(sid): int(ls or 0) for sid, ls in rows}}


# ============================================================ O'QUVCHI: dars jadvali / o'qituvchilar
def _schedule(db: Session, st: models.Student) -> list:
    """O'quvchi qaysi fanlarda, kimda, qaysi kunlari, soat nechada o'qiydi."""
    entries = {}
    teachers = {t["id"]: t for t in student_teachers(db, st)}
    # guruh yorlig'i: asosiy — students.group_label, biriktirilgan — student_teachers.group_label
    groups_lbl = {}
    if st.teacher_name and st.subject_name:
        for t in db.query(models.Teacher).filter(models.Teacher.name == st.teacher_name).all():
            if t.subject and t.subject.name == st.subject_name:
                groups_lbl[t.id] = st.group_label
    for link in db.query(models.StudentTeacher).filter(models.StudentTeacher.student_id == st.id).all():
        if link.group_label and not groups_lbl.get(link.teacher_id):
            groups_lbl[link.teacher_id] = link.group_label
    from ..group_members import student_labels   # v13.57: bir o'quvchi — o'qituvchining bir nechta guruhida
    for tid, t in teachers.items():
        tt = db.query(models.Teacher).filter(models.Teacher.id == tid).first()
        labs = []
        if tt and tt.subject:
            try:
                labs = student_labels(db, tt).get(st.id, [])
            except Exception:  # noqa: BLE001
                labs = []
        if not labs and groups_lbl.get(tid):
            labs = [groups_lbl[tid]]
        gs = {format_group_label(gg): gg for gg in db.query(models.Group).filter(models.Group.teacher_id == tid).all()}
        made = False
        for lbl in labs:
            g = gs.get(lbl)
            if g is not None and g.archived_at is not None:
                continue   # tugagan (arxivdagi) guruh jadvalda ko'rinmaydi
            entries[(tid, lbl)] = {"teacher": t["name"], "subject": t["subject"], "group": lbl,
                                   "day_type": g.day_type if g else None, "days": DAY_NUMS.get(g.day_type, []) if g else [],
                                   "days_text": DAY_TXT.get(g.day_type, "") if g else "",
                                   "start": g.start_time if g else None, "end": g.end_time if g else None}
            made = True
        if not made:
            entries[(tid, None)] = {"teacher": t["name"], "subject": t["subject"], "group": None, "day_type": None, "days": [],
                                    "days_text": "", "start": None, "end": None}
    return sorted(entries.values(), key=lambda e: (e["subject"] or "", e["teacher"] or "", e["start"] or ""))


def _today_lessons(sched: list) -> list:
    wd = now_uz().weekday()
    return sorted([e for e in sched if wd in (e["days"] or [])], key=lambda e: e["start"] or "")


# ============================================================ O'QUVCHI: yo'qlama
def _excused(reason) -> bool:
    r = (reason or "").strip().lower()
    return bool(r) and r not in UNEXCUSED


def _attendance_items(db: Session, st: models.Student) -> list:
    items = []
    # 1) maktab yo'qlamasi (eshik oldida, maktab o'quvchilari)
    for a in db.query(models.SchoolAttendance).filter(models.SchoolAttendance.student_id == st.id).all():
        late = 0
        if a.status == "late" and a.time and a.deadline:
            try:
                h1, m1 = map(int, a.time.split(":"))
                h2, m2 = map(int, a.deadline.split(":"))
                late = max(0, (h1 * 60 + m1) - (h2 * 60 + m2))
            except ValueError:
                late = 0
        items.append({"date": a.date, "kind": "school", "status": a.status, "time": a.time, "deadline": a.deadline,
                      "late_min": late, "reason": a.reason or "", "title": "Maktabga kelish", "subject": "", "teacher": ""})
    # 2) guruh darslari yo'qlamasi (o'qituvchi/rahbar belgilagan)
    rows = (db.query(models.AttendanceMark, models.AttendanceSession)
            .join(models.AttendanceSession, models.AttendanceSession.id == models.AttendanceMark.session_id)
            .filter(models.AttendanceMark.student_id == st.id).all())
    tcache = {}
    for m, s in rows:
        if s.teacher_id not in tcache:
            t = db.query(models.Teacher).filter(models.Teacher.id == s.teacher_id).first() if s.teacher_id else None
            tcache[s.teacher_id] = (t.name if t else "", (t.subject.name if t and t.subject else ""))
        tn, sn = tcache[s.teacher_id]
        items.append({"date": s.date, "kind": "group", "status": "present" if m.status == "present" else "absent",
                      "time": None, "deadline": None, "late_min": 0, "reason": m.reason or "",
                      "title": (sn + " darsi") if sn else "Dars", "subject": sn, "teacher": tn, "group": s.group_label})
    for i in items:
        try:
            i["weekday"] = UZ_WEEK[datetime.date.fromisoformat(i["date"]).weekday()]
        except ValueError:
            i["weekday"] = ""
        i["excused"] = i["status"] == "absent" and _excused(i["reason"])
    items.sort(key=lambda i: (i["date"], 0 if i["kind"] == "school" else 1), reverse=True)
    return items


def _att_sum(items: list) -> dict:
    n = len(items)
    came = sum(1 for i in items if i["status"] in ("present", "late"))
    late = sum(1 for i in items if i["status"] == "late")
    absent = sum(1 for i in items if i["status"] == "absent")
    exc = sum(1 for i in items if i["excused"])
    return {"total": n, "came": came, "on_time": came - late, "late": late, "absent": absent, "excused": exc,
            "unexcused": absent - exc, "late_min": sum(i["late_min"] for i in items),
            "percent": round(came * 100 / n) if n else None}


def _streak(items: list) -> int:
    """Ketma-ket necha marta keldi (oxirgi kunlardan boshlab)."""
    k = 0
    for i in items:   # yangi → eski
        if i["status"] in ("present", "late"):
            k += 1
        else:
            break
    return k


# ============================================================ O'QUVCHI: testlar
def _pct(score, total):
    if score is None or not total:
        return None
    return round(float(score) * 100.0 / float(total), 1)


def _num(x):
    if x is None:
        return None
    x = float(x)
    return int(x) if x == int(x) else round(x, 2)


def _tests(db: Session, st: models.Student) -> list:
    rows = (db.query(models.TeacherTestResult, models.TeacherTest)
            .join(models.TeacherTest, models.TeacherTest.id == models.TeacherTestResult.test_id)
            .filter(models.TeacherTestResult.student_id == st.id).all())
    if not rows:
        return []
    tids = [t.id for _, t in rows]
    allres = {}
    for r in db.query(models.TeacherTestResult).filter(models.TeacherTestResult.test_id.in_(tids)).all():
        allres.setdefault(r.test_id, []).append(r)
    out = []
    for r, t in rows:
        mine = None if r.absent else _pct(r.score, t.total)
        ps = [_pct(x.score, t.total) for x in allres.get(t.id, []) if not x.absent and x.score is not None]
        ps = [p for p in ps if p is not None]
        rank = (1 + sum(1 for p in ps if p > mine)) if mine is not None else None
        out.append({"id": t.id, "subject": t.subject or "Boshqa", "teacher": t.teacher_name or "", "kind": t.kind,
                    "kind_text": "Variantli test" if t.kind == "variant" else "Yozma ish", "total": t.total,
                    "title": t.title or "", "date": t.date, "time": t.time or "", "group": t.group_label or "",
                    "score": _num(r.score), "absent": bool(r.absent), "pct": mine, "note": r.note or "",
                    "group_avg": round(sum(ps) / len(ps), 1) if ps else None, "group_max": max(ps) if ps else None,
                    "participants": len(ps), "rank": rank, "guest": bool(r.guest)})
    out.sort(key=lambda x: (x["date"], x["time"]), reverse=True)
    return out


def _subjects(db: Session, tests: list, sched: list) -> list:
    """Fan kafellari: tizimdagi fanlar (+ testi bor boshqa fanlar). Har birida test soni, o'rtacha, oxirgisi."""
    names = [s.name for s in db.query(models.Subject).order_by(models.Subject.id).all()]
    for t in tests:
        if t["subject"] not in names:
            names.append(t["subject"])
    mine = {e["subject"] for e in sched if e["subject"]}
    out = []
    for n in names:
        ts = [t for t in tests if t["subject"] == n]
        ps = [t["pct"] for t in ts if t["pct"] is not None]
        out.append({"name": n, "count": len(ts), "avg": round(sum(ps) / len(ps), 1) if ps else None,
                    "last": ts[0]["pct"] if ts else None, "last_date": ts[0]["date"] if ts else None,
                    "studying": n in mine})
    out.sort(key=lambda s: (0 if s["count"] else (1 if s["studying"] else 2), s["name"].lower()))
    return out


# ============================================================ O'QUVCHI: to'lovlar
def _payments_out(db: Session, st: models.Student) -> dict:
    pays = _payments(db, st)
    plist, by_month = [], {}
    for p in pays:
        y, m = _ym(p)
        dt = datetime.datetime.fromtimestamp(p.timestamp / 1000, UZ_TZ)
        plist.append({"id": p.id, "month": m, "year": y, "label": f"{m} {y}" if y else m, "amount": int(p.amount),
                      "method": p.method if p.method in ("naxt", "click", "terminal") else "naxt",
                      "date": dt.strftime("%Y-%m-%d"), "date_str": dt.strftime("%d.%m.%Y"), "time": dt.strftime("%H:%M"),
                      "subject": p.subject_name or "", "teacher": p.teacher_name or ""})
        k = (y, m)
        by_month.setdefault(k, {"month": m, "year": y, "label": f"{m} {y}" if y else m, "paid": 0, "count": 0,
                                "due": None, "debt": 0, "sort": _ym_sort(y, m)})
        by_month[k]["paid"] += int(p.amount)
        by_month[k]["count"] += 1
    for d in db.query(models.StudentDue).filter(models.StudentDue.student_id == st.id).all():
        y = d.year or (auto_year(d.month) if d.month in UZ_MONTHS else 0)
        k = (y, d.month)
        by_month.setdefault(k, {"month": d.month, "year": y, "label": f"{d.month} {y}" if y else d.month, "paid": 0,
                                "count": 0, "due": None, "debt": 0, "sort": _ym_sort(y, d.month)})
        by_month[k]["due"] = int(d.due_amount)
        by_month[k]["debt"] = max(0, int(d.due_amount) - by_month[k]["paid"])
    months = sorted(by_month.values(), key=lambda x: x["sort"], reverse=True)
    now = now_uz()
    cur_m = UZ_MONTHS[now.month - 1]
    cur_y = auto_year(cur_m)
    cur = by_month.get((cur_y, cur_m))
    return {"payments": plist, "months": months, "total": sum(p["amount"] for p in plist), "count": len(plist),
            "debt": sum(m["debt"] for m in months),
            "current": {"month": cur_m, "year": cur_y, "label": f"{cur_m} {cur_y}", "paid": cur["paid"] if cur else 0,
                        "debt": cur["debt"] if cur else 0, "is_paid": bool(cur and cur["paid"] > 0)},
            "last": plist[0] if plist else None}


# ============================================================ O'QUVCHI API
def _profile(db: Session, st: models.Student, user: models.User) -> dict:
    return {"id": st.id, "first_name": st.first_name, "last_name": st.last_name,
            "full_name": f"{st.last_name} {st.first_name}", "type": st.type,
            "type_text": "Maktab o'quvchisi" if st.type == "school" else "Repetitor (kurs) o'quvchisi",
            "class_name": st.class_name or "", "phone": _masked(st.phone), "phone2": _masked(st.phone2) if st.phone2 else "",
            "added_at": utc_naive_to_uz_string(st.added_at)[:10], "username": user.username}


@router.get("/me")
def me(current_user: models.User = Depends(auth.require_student), db: Session = Depends(get_db)):
    st = _me(db, current_user)
    try:   # rahbar/admin "oxirgi marta kirgan" ni ko'rsin
        u = db.query(models.User).filter(models.User.id == current_user.id).first()
        if u:
            u.last_seen = int(now_uz().timestamp() * 1000)
            db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
    sched = _schedule(db, st)
    att = _attendance_items(db, st)
    month = now_uz().strftime("%Y-%m")
    att_m = [i for i in att if i["date"].startswith(month)]
    tests = _tests(db, st)
    ps = [t["pct"] for t in tests if t["pct"] is not None]
    pay = _payments_out(db, st)
    today = now_uz().strftime("%Y-%m-%d")
    today_att = [i for i in att if i["date"] == today]
    return {
        "profile": _profile(db, st, current_user),
        "today": {"date": today, "weekday": UZ_WEEK[now_uz().weekday()], "lessons": _today_lessons(sched),
                  "attendance": today_att},
        "schedule": sched,
        "attendance": {"month": _att_sum(att_m), "all": _att_sum(att), "streak": _streak(att),
                       "last": att[:5]},
        "tests": {"count": len(tests), "avg": round(sum(ps) / len(ps), 1) if ps else None,
                  "best": max(ps) if ps else None, "last": tests[0] if tests else None,
                  "recent": [{"subject": t["subject"], "pct": t["pct"], "date": t["date"]} for t in tests[:10]][::-1]},
        "payments": {"total": pay["total"], "count": pay["count"], "debt": pay["debt"], "current": pay["current"],
                     "last": pay["last"]},
    }


@router.get("/attendance")
def attendance(month: Optional[str] = None, current_user: models.User = Depends(auth.require_student),
               db: Session = Depends(get_db)):
    st = _me(db, current_user)
    items = _attendance_items(db, st)
    months = sorted({i["date"][:7] for i in items}, reverse=True)
    cur = now_uz().strftime("%Y-%m")
    if cur not in months:
        months.insert(0, cur)
    sel = items if (month or "") == "all" else [i for i in items if i["date"].startswith((month or cur)[:7])]
    return {"month": month or cur, "months": months, "items": sel, "summary": _att_sum(sel),
            "all": _att_sum(items), "streak": _streak(items), "type": st.type}


@router.get("/tests")
def tests(current_user: models.User = Depends(auth.require_student), db: Session = Depends(get_db)):
    st = _me(db, current_user)
    t = _tests(db, st)
    ps = [x["pct"] for x in t if x["pct"] is not None]
    return {"tests": t, "subjects": _subjects(db, t, _schedule(db, st)), "count": len(t),
            "avg": round(sum(ps) / len(ps), 1) if ps else None}


@router.get("/payments")
def payments(current_user: models.User = Depends(auth.require_student), db: Session = Depends(get_db)):
    return _payments_out(db, _me(db, current_user))


@router.get("/schedule")
def schedule(current_user: models.User = Depends(auth.require_student), db: Session = Depends(get_db)):
    st = _me(db, current_user)
    s = _schedule(db, st)
    week = []
    for d in range(6):
        week.append({"day": d, "name": UZ_WEEK[d],
                     "lessons": sorted([e for e in s if d in (e["days"] or [])], key=lambda e: e["start"] or "")})
    return {"schedule": s, "week": week, "today": now_uz().weekday()}
