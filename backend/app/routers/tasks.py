"""v13.49: 📌 TOPSHIRIQLAR — rahbar xodimlariga (admin, o'qituvchi, xodim) ish beradi.

Oqim:  rahbar beradi (kimga, nima, qachongacha, muhimligi)  →  xodim ko'radi (✓✓ ko'rdi)
       →  "✅ Bajardim" (izoh ixtiyoriy)  yoki  "✗ Bajara olmadim" (sabab ixtiyoriy; bo'sh — SABABSIZ)
       →  rahbar tekshiradi: "Qabul qilish" yoki "↩️ Qaytarish" (izoh bilan) — qaytarilsa yana bajarilishi kerak.
Har bir qadam: tarix (history) + bildirishnoma (task_events) + Web Push (ilova yopiq bo'lsa ham).
Hech narsa o'chirilmaydi — faqat "bekor qilindi". Hisob-kitobga hech qanday aloqasi yo'q.
"""
import datetime
import json
import re
import uuid
from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import models, auth
from ..database import get_db, SessionLocal
from ..utils import now_uz, now_timestamp_ms
from ..audit import note as audit_note

router = APIRouter(prefix="/api/tasks", tags=["tasks"])

BOSS = "Markaz rahbari"
ASSIGNABLE = ("Administrator", "O'qituvchi")
PRIORITIES = ("normal", "high", "urgent")
_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
UZ_MON = ["yanvar", "fevral", "mart", "aprel", "may", "iyun", "iyul", "avgust", "sentabr", "oktabr", "noyabr", "dekabr"]


def _user_ok(me: models.User):
    if me.role == BOSS or me.role in ASSIGNABLE:
        return me
    raise HTTPException(status_code=403, detail="Sizda ruxsat yo'q!")


def require_tasks(current_user: models.User = Depends(auth.get_current_user)) -> models.User:
    return _user_ok(current_user)


def _label(db: Session, u: models.User) -> dict:
    """Kimligi: ism + lavozim/fan (rahbar oynasida ko'rinadi)."""
    if u.role == "Administrator":
        return {"name": "Administrator", "role": f"Admin • {u.username}", "kind": "admin"}
    t = db.query(models.Teacher).filter(models.Teacher.id == u.teacher_id).first() if u.teacher_id else None
    if t:
        if t.is_staff:
            return {"name": t.name, "role": t.position or "Xodim", "kind": "staff"}
        return {"name": t.name, "role": (t.subject.name + " o'qituvchisi") if t.subject else "O'qituvchi", "kind": "teacher"}
    return {"name": u.username, "role": u.role, "kind": "other"}


def _due_txt(t: models.Task) -> str:
    if not t.due_date:
        return ""
    try:
        d = datetime.date.fromisoformat(t.due_date)
        return f"{d.day}-{UZ_MON[d.month - 1]}" + (f", {t.due_time} gacha" if t.due_time else " gacha")
    except ValueError:
        return t.due_date


def _overdue(t: models.Task, now=None) -> bool:
    if t.status != "open" or not t.due_date:
        return False
    now = now or now_uz()
    cur = now.strftime("%Y-%m-%d"), now.strftime("%H:%M")
    return (t.due_date, t.due_time or "23:59") < cur


def _out(t: models.Task, now=None) -> dict:
    return {"id": t.id, "batch": t.batch, "title": t.title, "description": t.description or "", "priority": t.priority,
            "assignee_id": t.assignee_id, "assignee_name": t.assignee_name, "due_date": t.due_date, "due_time": t.due_time,
            "due_txt": _due_txt(t), "status": t.status, "overdue": _overdue(t, now),
            "done_note": t.done_note, "fail_reason": t.fail_reason, "boss_note": t.boss_note, "returned_count": t.returned_count or 0,
            "created_by": t.created_by, "created_at": int(t.created_at), "updated_at": int(t.updated_at),
            "seen_at": int(t.seen_at) if t.seen_at else None, "done_at": int(t.done_at) if t.done_at else None,
            "decided_at": int(t.decided_at) if t.decided_at else None, "history": t.history or []}


def _hist(t: models.Task, me: models.User, who: str, action: str, note: Optional[str] = None):
    h = list(t.history or [])
    h.append({"at": now_timestamp_ms(), "by": me.username, "who": who, "action": action, "note": note})
    t.history = h


def _push_users(uids: List[int], title: str, body: str, task_id: int):
    """Web Push (orqada) — ilova yopiq bo'lsa ham telefonda chiqadi."""
    db = SessionLocal()
    try:
        from .push import get_vapid, VAPID_SUBJECT
        from py_vapid import Vapid02
        from pywebpush import webpush, WebPushException
        subs = db.query(models.PushSubscription).filter(models.PushSubscription.user_id.in_(uids)).all()
        if not subs:
            return
        vapid = Vapid02.from_pem(get_vapid()["private_pem"].encode())
        claims = {"sub": VAPID_SUBJECT if VAPID_SUBJECT.startswith(("mailto:", "https://")) else "https://oxmed.uz"}
        payload = json.dumps({"kind": "task", "task": task_id, "title": title, "body": body[:160], "tag": f"task-{task_id}", "url": "/?task=" + str(task_id)})
        for s in subs:
            try:
                webpush(subscription_info={"endpoint": s.endpoint, "keys": {"p256dh": s.p256dh, "auth": s.auth}},
                        data=payload, vapid_private_key=vapid, vapid_claims=dict(claims),
                        ttl=3 * 24 * 3600, headers={"Urgency": "high"}, timeout=10)
            except WebPushException as e:
                if getattr(e.response, "status_code", None) in (404, 410):
                    db.delete(s)
            except Exception:  # noqa: BLE001
                pass
        db.commit()
    except Exception:  # noqa: BLE001
        pass
    finally:
        db.close()


def _notify(db: Session, bg: BackgroundTasks, t: models.Task, uids: List[int], kind: str, text: str, push_title: str):
    now = now_timestamp_ms()
    uids = [u for u in dict.fromkeys(uids) if u]
    for u in uids:
        db.add(models.TaskEvent(task_id=t.id, user_id=u, kind=kind, text=text[:300], at=now, read=False))
    if uids and bg is not None:
        bg.add_task(_push_users, uids, push_title, text, t.id)


def _bosses(db: Session) -> List[int]:
    return [u.id for u in db.query(models.User).filter(models.User.role == BOSS).all()]


def _get(db: Session, tid: int, me: models.User) -> models.Task:
    t = db.query(models.Task).filter(models.Task.id == tid).with_for_update().first()
    if not t or (me.role != BOSS and t.assignee_id != me.id):
        raise HTTPException(status_code=404, detail="Topshiriq topilmadi!")
    return t


def _my_name(db: Session, me: models.User) -> str:
    return "Rahbar" if me.role == BOSS else _label(db, me)["name"]


# ---------------------------------------------------------------- ro'yxatlar
@router.get("/assignees")
def assignees(me: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    out = []
    for u in db.query(models.User).filter(models.User.role.in_(ASSIGNABLE)).all():
        lb = _label(db, u)
        open_n = db.query(models.Task).filter(models.Task.assignee_id == u.id, models.Task.status.in_(("open", "submitted"))).count()
        out.append({"id": u.id, **lb, "open": open_n})
    order = {"admin": 0, "teacher": 1, "staff": 2, "other": 3}
    out.sort(key=lambda x: (order.get(x["kind"], 9), x["name"].lower()))
    return out


@router.get("")
def list_tasks(me: models.User = Depends(require_tasks), db: Session = Depends(get_db)):
    q = db.query(models.Task)
    if me.role != BOSS:
        q = q.filter(models.Task.assignee_id == me.id)
    now = now_uz()
    items = [_out(t, now) for t in q.order_by(models.Task.id.desc()).limit(1000).all()]
    c = {"open": 0, "submitted": 0, "accepted": 0, "failed": 0, "canceled": 0, "overdue": 0}
    for i in items:
        c[i["status"]] = c.get(i["status"], 0) + 1
        if i["overdue"]:
            c["overdue"] += 1
    return {"items": items, "counts": c, "is_boss": me.role == BOSS, "now": now.strftime("%Y-%m-%d %H:%M"), "today": now.strftime("%Y-%m-%d")}


@router.get("/events")
def events(after: int = 0, me: models.User = Depends(require_tasks), db: Session = Depends(get_db)):
    """Bildirishnomalar: `after` dan keyingilari (ilova ovoz/vibratsiya bilan ko'rsatadi) + o'qilmaganlar soni + belgi soni."""
    if me.role != BOSS:   # ⏰ muddatga 1 soatdan kam qolganda — bir marta eslatma
        now = now_uz()
        today, hm = now.strftime("%Y-%m-%d"), now.strftime("%H:%M")
        soon = (now + datetime.timedelta(hours=1)).strftime("%H:%M") if now.hour < 23 else "23:59"
        for t in db.query(models.Task).filter(models.Task.assignee_id == me.id, models.Task.status == "open",
                                              models.Task.due_date == today, models.Task.due_time.isnot(None)).all():
            if hm <= t.due_time <= soon and not db.query(models.TaskEvent).filter(
                    models.TaskEvent.task_id == t.id, models.TaskEvent.user_id == me.id, models.TaskEvent.kind == "reminder",
                    models.TaskEvent.at > (t.updated_at or 0)).first():
                db.add(models.TaskEvent(task_id=t.id, user_id=me.id, kind="reminder", text=f"⏰ Muddat yaqin ({t.due_time} gacha): {t.title}"[:300],
                                        at=now_timestamp_ms(), read=False))
        db.commit()
    q = db.query(models.TaskEvent).filter(models.TaskEvent.user_id == me.id)
    if after >= 0:
        new = q.filter(models.TaskEvent.id > after).order_by(models.TaskEvent.id).limit(30).all()
    else:   # ilova endi ochildi — o'qilmagan oxirgi 5 tasi
        new = list(reversed(q.filter(models.TaskEvent.read.is_(False)).order_by(models.TaskEvent.id.desc()).limit(5).all()))
    unread = q.filter(models.TaskEvent.read.is_(False)).count()
    last = db.query(models.TaskEvent.id).filter(models.TaskEvent.user_id == me.id).order_by(models.TaskEvent.id.desc()).first()
    if me.role == BOSS:
        badge = db.query(models.Task).filter(models.Task.status.in_(("submitted", "failed")), models.Task.decided_at.is_(None)).count()
    else:
        badge = db.query(models.Task).filter(models.Task.assignee_id == me.id, models.Task.status == "open").count()
    return {"events": [{"id": e.id, "task_id": e.task_id, "kind": e.kind, "text": e.text, "at": int(e.at)} for e in new],
            "unread": unread, "badge": badge, "last_id": last[0] if last else 0}


@router.post("/events/read")
def events_read(me: models.User = Depends(require_tasks), db: Session = Depends(get_db)):
    db.query(models.TaskEvent).filter(models.TaskEvent.user_id == me.id, models.TaskEvent.read.is_(False)).update({"read": True})
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- rahbar: berish / tahrirlash
class TaskIn(BaseModel):
    title: str = Field(..., max_length=160)
    description: Optional[str] = Field(None, max_length=2000)
    assignee_ids: List[int] = []
    due_date: Optional[str] = None
    due_time: Optional[str] = None
    priority: str = "normal"


def _clean(data: TaskIn):
    title = " ".join((data.title or "").split())
    if len(title) < 2:
        raise HTTPException(status_code=400, detail="Topshiriq nomini yozing!")
    desc = (data.description or "").strip() or None
    if data.priority not in PRIORITIES:
        raise HTTPException(status_code=400, detail="Muhimlik darajasi noto'g'ri!")
    dd = (data.due_date or "").strip() or None
    dt = (data.due_time or "").strip() or None
    if dd:
        try:
            datetime.date.fromisoformat(dd)
        except ValueError:
            raise HTTPException(status_code=400, detail="Sana noto'g'ri!")
    if dt and not _TIME.match(dt):
        raise HTTPException(status_code=400, detail="Vaqt noto'g'ri (masalan 18:00)")
    if dt and not dd:
        dd = now_uz().strftime("%Y-%m-%d")
    if dd:
        now = now_uz()
        if (dd, dt or "23:59") < (now.strftime("%Y-%m-%d"), now.strftime("%H:%M")):
            raise HTTPException(status_code=400, detail="Muddat o'tib ketgan vaqt bo'lishi mumkin emas!")
    return title, desc, dd, dt


@router.post("")
def create(data: TaskIn, bg: BackgroundTasks, me: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    title, desc, dd, dt = _clean(data)
    ids = list(dict.fromkeys(int(x) for x in data.assignee_ids))
    if not ids:
        raise HTTPException(status_code=400, detail="Kimga berilishini tanlang!")
    if len(ids) > 100:
        raise HTTPException(status_code=400, detail="Juda ko'p odam tanlandi")
    users = db.query(models.User).filter(models.User.id.in_(ids), models.User.role.in_(ASSIGNABLE)).all()
    if len(users) != len(ids):
        raise HTTPException(status_code=400, detail="Tanlangan odamlardan biri topilmadi!")
    now, batch = now_timestamp_ms(), (uuid.uuid4().hex[:12] if len(users) > 1 else None)
    made = []
    for u in users:
        t = models.Task(batch=batch, title=title, description=desc, priority=data.priority, assignee_id=u.id,
                        assignee_name=_label(db, u)["name"], due_date=dd, due_time=dt, status="open",
                        created_by=me.username, created_at=now, updated_at=now, returned_count=0, history=[])
        _hist(t, me, "Rahbar", "created")
        db.add(t)
        db.flush()
        pr = {"urgent": "🔥 SHOSHILINCH: ", "high": "❗ Muhim: "}.get(data.priority, "")
        _notify(db, bg, t, [u.id], "new", f"{pr}{title}" + (f" — {_due_txt(t)}" if dd else ""), "📌 Yangi topshiriq")
        made.append(t)
    audit_note(f"Topshiriq berdi: «{title}» — " + ", ".join(t.assignee_name for t in made) + (f" ({_due_txt(made[0])})" if dd else ""), cat="other")
    db.commit()
    return {"ok": True, "items": [_out(t) for t in made]}


@router.put("/{tid}")
def edit(tid: int, data: TaskIn, bg: BackgroundTasks, me: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    t = _get(db, tid, me)
    if t.status in ("accepted", "canceled"):
        raise HTTPException(status_code=400, detail="Yopilgan topshiriqni o'zgartirib bo'lmaydi")
    old_due = (t.due_date, t.due_time)
    # muddat o'zgarmagan bo'lsa (allaqachon o'tib ketgan bo'lsa ham) — tekshirmaymiz
    if (data.due_date or None, data.due_time or None) == old_due:
        title = " ".join((data.title or "").split())
        if len(title) < 2:
            raise HTTPException(status_code=400, detail="Topshiriq nomini yozing!")
        if data.priority not in PRIORITIES:
            raise HTTPException(status_code=400, detail="Muhimlik darajasi noto'g'ri!")
        desc, dd, dt = (data.description or "").strip() or None, old_due[0], old_due[1]
    else:
        title, desc, dd, dt = _clean(data)
    t.title, t.description, t.priority, t.due_date, t.due_time = title, desc, data.priority, dd, dt
    t.updated_at = now_timestamp_ms()
    _hist(t, me, "Rahbar", "edited")
    _notify(db, bg, t, [t.assignee_id], "edit", f"✏️ O'zgartirildi: {title}" + (f" — {_due_txt(t)}" if dd else ""), "📌 Topshiriq o'zgardi")
    db.commit()
    return _out(t)


class NoteIn(BaseModel):
    note: Optional[str] = Field(None, max_length=500)


def _note(x: Optional[str]) -> Optional[str]:
    return " ".join((x or "").split()) or None


@router.post("/{tid}/accept")
def accept(tid: int, data: NoteIn, bg: BackgroundTasks, me: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    t = _get(db, tid, me)
    if t.status not in ("submitted", "failed"):
        raise HTTPException(status_code=400, detail="Bu topshiriq hali bajarilmagan")
    now, n = now_timestamp_ms(), _note(data.note)
    was_failed = t.status == "failed"
    if was_failed:
        t.decided_at, t.boss_note, t.updated_at = now, n, now   # bajarilmaganini "ko'rdim" — holat failed qoladi
        _hist(t, me, "Rahbar", "acknowledged", n)
        _notify(db, bg, t, [t.assignee_id], "accepted", f"👁 Rahbar ko'rdi: {t.title}" + (f" — {n}" if n else ""), "📌 Topshiriq")
    else:
        t.status, t.decided_at, t.boss_note, t.updated_at = "accepted", now, n, now
        _hist(t, me, "Rahbar", "accepted", n)
        _notify(db, bg, t, [t.assignee_id], "accepted", f"✅ Qabul qilindi: {t.title}" + (f" — {n}" if n else ""), "✅ Topshiriq qabul qilindi")
        audit_note(f"Topshiriqni qabul qildi: «{t.title}» — {t.assignee_name}", cat="other")
    db.commit()
    return _out(t)


@router.post("/{tid}/return")
def return_task(tid: int, data: NoteIn, bg: BackgroundTasks, me: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    t = _get(db, tid, me)
    if t.status not in ("submitted", "failed", "accepted"):
        raise HTTPException(status_code=400, detail="Faqat bajarilgan (yoki bajarilmagan) topshiriqni qaytarish mumkin")
    now, n = now_timestamp_ms(), _note(data.note)
    t.status, t.boss_note, t.updated_at, t.decided_at, t.seen_at = "open", n, now, None, None
    t.returned_count = (t.returned_count or 0) + 1
    _hist(t, me, "Rahbar", "returned", n)
    _notify(db, bg, t, [t.assignee_id], "returned", f"↩️ Qaytarildi: {t.title}" + (f" — {n}" if n else " — qayta bajaring"), "↩️ Topshiriq qaytarildi")
    audit_note(f"Topshiriqni qaytardi: «{t.title}» — {t.assignee_name}" + (f" ({n})" if n else ""), cat="other")
    db.commit()
    return _out(t)


@router.post("/{tid}/cancel")
def cancel(tid: int, data: NoteIn, bg: BackgroundTasks, me: models.User = Depends(auth.require_rahbar), db: Session = Depends(get_db)):
    t = _get(db, tid, me)
    if t.status in ("accepted", "canceled"):
        raise HTTPException(status_code=400, detail="Bu topshiriq allaqachon yopilgan")
    now, n = now_timestamp_ms(), _note(data.note)
    t.status, t.boss_note, t.updated_at, t.decided_at = "canceled", n, now, now
    _hist(t, me, "Rahbar", "canceled", n)
    _notify(db, bg, t, [t.assignee_id], "canceled", f"🚫 Bekor qilindi: {t.title}" + (f" — {n}" if n else ""), "📌 Topshiriq bekor qilindi")
    audit_note(f"Topshiriqni bekor qildi: «{t.title}» — {t.assignee_name}", cat="other")
    db.commit()
    return _out(t)


# ---------------------------------------------------------------- xodim: ko'rdi / bajardi / bajara olmadi
@router.post("/{tid}/seen")
def seen(tid: int, me: models.User = Depends(require_tasks), db: Session = Depends(get_db)):
    t = _get(db, tid, me)
    if t.assignee_id == me.id and not t.seen_at and t.status == "open":
        t.seen_at = now_timestamp_ms()
        db.commit()
    return _out(t)


@router.post("/{tid}/done")
def done(tid: int, data: NoteIn, bg: BackgroundTasks, me: models.User = Depends(require_tasks), db: Session = Depends(get_db)):
    t = _get(db, tid, me)
    if t.assignee_id != me.id:
        raise HTTPException(status_code=403, detail="Bu topshiriq sizga berilmagan")
    if t.status != "open":
        raise HTTPException(status_code=400, detail="Bu topshiriq ochiq emas")
    now, n = now_timestamp_ms(), _note(data.note)
    late = _overdue(t)
    t.status, t.done_note, t.fail_reason, t.done_at, t.updated_at = "submitted", n, None, now, now
    t.seen_at = t.seen_at or now
    who = _my_name(db, me)
    _hist(t, me, who, "done", n)
    _notify(db, bg, t, _bosses(db), "submitted", f"✅ {who} bajardi: {t.title}" + (" (muddatdan keyin)" if late else "") + (f" — {n}" if n else ""), "✅ Topshiriq bajarildi")
    audit_note(f"Topshiriqni bajardi: «{t.title}»" + (f" — {n}" if n else ""), cat="other")
    db.commit()
    return _out(t)


@router.post("/{tid}/fail")
def fail(tid: int, data: NoteIn, bg: BackgroundTasks, me: models.User = Depends(require_tasks), db: Session = Depends(get_db)):
    t = _get(db, tid, me)
    if t.assignee_id != me.id:
        raise HTTPException(status_code=403, detail="Bu topshiriq sizga berilmagan")
    if t.status != "open":
        raise HTTPException(status_code=400, detail="Bu topshiriq ochiq emas")
    now, n = now_timestamp_ms(), _note(data.note)
    t.status, t.fail_reason, t.done_note, t.done_at, t.updated_at = "failed", n, None, now, now
    t.seen_at = t.seen_at or now
    who = _my_name(db, me)
    _hist(t, me, who, "failed", n)
    _notify(db, bg, t, _bosses(db), "failed", f"✗ {who} bajara olmadi: {t.title} — " + (n or "sababsiz"), "✗ Topshiriq bajarilmadi")
    audit_note(f"Topshiriqni bajara olmadi: «{t.title}» — {n or 'sababsiz'}", cat="other")
    db.commit()
    return _out(t)
