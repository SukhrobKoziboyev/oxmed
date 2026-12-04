"""v13.57: O'QUVCHI — GURUH A'ZOLIGI (bir o'quvchi bitta o'qituvchining BIR NECHTA guruhida).

* Asosiy guruh — avvalgidek: asosiy o'quvchida students.group_label, biriktirilganda student_teachers.group_label.
* Qo'shimcha guruhlar — student_group_extras (student_id, teacher_id, group_id).
* Guruh yorlig'i (label) o'qituvchi ichida yagona (kun + vaqt), shuning uchun a'zolik yorliq bo'yicha solishtiriladi.
* "Guruhsiz" — o'qituvchida bironta (mavjud) guruhi yo'q o'quvchi.
* Arxivdagi guruh: a'zolari saqlanadi, faol ro'yxatlarda (Guruhlarim, yo'qlama, testlar, to'lov formasi) ko'rinmaydi.

Hisob-kitobga (to'lov, ulush, kassa, balans) HECH QANDAY aloqasi yo'q — faqat guruh yorliqlari.
"""
from typing import Dict, List, Optional

from sqlalchemy.orm import Session

from . import models
from .utils import format_group_label, now_timestamp_ms


def teacher_groups(db: Session, t: models.Teacher, archived: Optional[bool] = None) -> List[models.Group]:
    q = db.query(models.Group).filter(models.Group.teacher_id == t.id)
    if archived is True:
        q = q.filter(models.Group.archived_at.isnot(None))
    elif archived is False:
        q = q.filter(models.Group.archived_at.is_(None))
    return q.order_by(models.Group.start_time, models.Group.id).all()


def _extras(db: Session, t: models.Teacher) -> Dict[int, List[models.StudentGroupExtra]]:
    out: Dict[int, List[models.StudentGroupExtra]] = {}
    for e in db.query(models.StudentGroupExtra).filter(models.StudentGroupExtra.teacher_id == t.id).order_by(models.StudentGroupExtra.id).all():
        out.setdefault(e.student_id, []).append(e)
    return out


def student_labels(db: Session, t: models.Teacher, entries=None) -> Dict[int, List[str]]:
    """{student_id: [guruh yorliqlari]} — asosiy + qo'shimcha; faqat mavjud guruhlar (arxivdagilar ham)."""
    from .routers.teacher_self import my_students
    entries = entries if entries is not None else my_students(db, t)
    by_id = {g.id: g for g in teacher_groups(db, t)}
    valid = {format_group_label(g) for g in by_id.values()}
    ex = _extras(db, t)
    out: Dict[int, List[str]] = {}
    for st, _src, gl in entries:
        labs = []
        if gl and gl in valid:
            labs.append(gl)
        for e in ex.get(st.id, []):
            g = by_id.get(e.group_id)
            if g:
                lb = format_group_label(g)
                if lb not in labs:
                    labs.append(lb)
        out[st.id] = labs
    return out


def group_members(db: Session, t: models.Teacher, label: Optional[str]) -> List[models.Student]:
    """Guruhdagi o'quvchilar (label None — guruhsizlar)."""
    from .routers.teacher_self import my_students
    entries = my_students(db, t)
    labs = student_labels(db, t, entries)
    if label is None:
        out = [st for st, _s, _g in entries if not labs.get(st.id)]
    else:
        out = [st for st, _s, _g in entries if label in labs.get(st.id, [])]
    out.sort(key=lambda s: (f"{s.last_name} {s.first_name}").lower())
    return out


# ---------------------------------------------------------------- o'zgartirish
def _primary_label(db: Session, t: models.Teacher, st: models.Student, src: str):
    if src == "own":
        return st.group_label
    if src == "link":
        link = db.query(models.StudentTeacher).filter(models.StudentTeacher.student_id == st.id,
                                                      models.StudentTeacher.teacher_id == t.id).first()
        return link.group_label if link else None
    return None


def _set_primary(db: Session, t: models.Teacher, st: models.Student, src: str, label, by: str):
    from .routers.teacher_self import _set_student_group
    _set_student_group(db, t, st, src, label, by)


def add_to_group(db: Session, t: models.Teacher, st: models.Student, src: str, g: models.Group, by: str) -> bool:
    """O'quvchini guruhga QO'SHISH (boshqa guruhlaridan chiqmaydi). False — allaqachon shu guruhda."""
    label = format_group_label(g)
    valid = {format_group_label(x) for x in teacher_groups(db, t)}
    prim = _primary_label(db, t, st, src)
    if prim == label:
        return False
    if db.query(models.StudentGroupExtra).filter(models.StudentGroupExtra.student_id == st.id,
                                                 models.StudentGroupExtra.group_id == g.id).first():
        return False
    if not prim or prim not in valid:
        _set_primary(db, t, st, src, label, by)          # asosiy guruhi yo'q — shu guruh asosiy bo'ladi
    else:
        db.add(models.StudentGroupExtra(student_id=st.id, teacher_id=t.id, group_id=g.id, added_by=by, added_at=now_timestamp_ms()))
    db.flush()
    return True


def remove_from_group(db: Session, t: models.Teacher, st: models.Student, src: str, g: models.Group) -> bool:
    """O'quvchini FAQAT SHU guruhdan chiqarish (boshqa guruhlarida qoladi). Asosiy guruhdan chiqsa —
    qo'shimchalaridan biri asosiyga o'tadi; hech qaysi qolmasa — guruhsiz."""
    label = format_group_label(g)
    prim = _primary_label(db, t, st, src)
    if prim == label:
        ex = (db.query(models.StudentGroupExtra).filter(models.StudentGroupExtra.student_id == st.id,
                                                        models.StudentGroupExtra.teacher_id == t.id)
              .order_by(models.StudentGroupExtra.id).all())
        by_id = {x.id: x for x in teacher_groups(db, t)}
        nxt = None
        for e in ex:
            if e.group_id in by_id:
                nxt = e
                break
        _set_primary(db, t, st, src, format_group_label(by_id[nxt.group_id]) if nxt else None, "")
        if nxt:
            db.delete(nxt)
        db.flush()
        return True
    e = db.query(models.StudentGroupExtra).filter(models.StudentGroupExtra.student_id == st.id,
                                                  models.StudentGroupExtra.group_id == g.id).first()
    if e:
        db.delete(e)
        db.flush()
        return True
    return False


def drop_all(db: Session, t: models.Teacher, st: models.Student):
    """O'quvchi o'qituvchi ro'yxatidan chiqqanda — qo'shimcha guruhlari ham olib tashlanadi."""
    db.query(models.StudentGroupExtra).filter(models.StudentGroupExtra.student_id == st.id,
                                              models.StudentGroupExtra.teacher_id == t.id).delete(synchronize_session=False)
