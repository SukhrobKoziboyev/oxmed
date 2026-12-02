import os
from fastapi import FastAPI
from sqlalchemy import text
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from .database import Base, engine, SessionLocal
from . import models, auth
from .routers import auth as auth_router
from .routers import settings as settings_router
from .routers import subjects as subjects_router
from .routers import teachers as teachers_router
from .routers import students as students_router
from .routers import payments as payments_router
from .routers import recycle as recycle_router
from .routers import backup as backup_router
from .routers import salary as salary_router
from .routers import teacher_self as teacher_self_router
from .routers import teacher_tests as teacher_tests_router
from .routers import tg_bot as tg_bot_router
from .routers import prospects as prospects_router
from .routers import webauthn_auth as webauthn_router
from .routers import staff as staff_router
from .routers import dues as dues_router
from .routers import push as push_router
from .routers import sms as sms_router
from .routers import expenses as expenses_router
from .routers import bt_columns as bt_columns_router
from .routers import attendance as attendance_router
from .routers import school_attendance as school_att_router
from .routers import chat as chat_router
from .routers import ai as ai_router   # v13.14: ovozli yordamchi (Gemini)
from .routers import audit as audit_router   # v13.15: oxirgi amallar
from .routers import cash as cash_router   # v13.25: bugungi tushum, "to'lovni oldim"
from .routers import dev as dev_router   # v13.26: DASTURCHI (yashirin) — SMS hisobini to'ldirish
from .routers import student_portal as student_portal_router   # v13.56: O'QUVCHI KABINETI

app = FastAPI(
    title="O'quv Markaz Boshqaruv Tizimi API",
    description="O'quv markaz uchun o'quvchi, to'lov, o'qituvchi va guruhlarni boshqarish backend API'si.",
    version="1.0.0",
    # v8.8: API hujjatlari (/docs) tashqariga ochiq bo'lmasin
    docs_url="/api/docs" if os.getenv("ENABLE_DOCS") == "1" else None,
    redoc_url=None,
    openapi_url="/api/openapi.json" if os.getenv("ENABLE_DOCS") == "1" else None,
)

# v8.8: boshqa saytlar API'ga brauzer orqali murojaat qila olmasin (o'z sayti — bir xil manba, CORS kerak emas)
cors_origins = os.getenv("CORS_ORIGINS", "https://oxmed.uz,https://www.oxmed.uz")
origins = [o.strip() for o in cors_origins.split(",")] if cors_origins != "*" else ["*"]

# v8.7: API javoblarini siqib yuborish (telefon internetida 5-8 marta tezroq)
app.add_middleware(GZipMiddleware, minimum_size=800)
# v8.8: xavfsizlik (< > taqiqi, sarlavhalar)
# v13.15: oxirgi amallar jurnali (har bir o'zgarish yoziladi)
from .audit import AuditMiddleware  # noqa: E402
app.add_middleware(AuditMiddleware)
from .security import SecurityMiddleware  # noqa: E402
app.add_middleware(SecurityMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router.router)
app.include_router(settings_router.router)
app.include_router(subjects_router.router)
app.include_router(teachers_router.router)
app.include_router(students_router.router)
app.include_router(payments_router.router)
app.include_router(recycle_router.router)
app.include_router(backup_router.router)
app.include_router(salary_router.router)
app.include_router(teacher_self_router.router)
app.include_router(teacher_tests_router.router)
app.include_router(tg_bot_router.router)
app.include_router(prospects_router.router)
from .routers import staff_attendance as staff_att_router   # v13.48
app.include_router(staff_att_router.router)
from .routers import tasks as tasks_router   # v13.49
app.include_router(tasks_router.router)
app.include_router(webauthn_router.router)
app.include_router(staff_router.router)
app.include_router(dues_router.router)
app.include_router(push_router.router)
app.include_router(sms_router.router)
app.include_router(expenses_router.router)
app.include_router(bt_columns_router.router)
app.include_router(attendance_router.router)
app.include_router(school_att_router.router)
app.include_router(chat_router.router)
app.include_router(ai_router.router)
app.include_router(audit_router.router)
app.include_router(cash_router.router)
app.include_router(dev_router.router)
app.include_router(student_portal_router.admin_router)
app.include_router(student_portal_router.router)


@app.on_event("startup")
def on_startup():
    Base.metadata.create_all(bind=engine)
    _run_light_migrations()
    _seed_initial_data()
    # v9.1: yangi versiya yuklansa — hammaga avtomatik bildirishnoma
    from .routers.push import start_update_watcher
    start_update_watcher()
    # v13.37: Telegram bot (yo'qlama PDF'i guruhga) — token bo'lmasa ishlamaydi
    from .telegram_bot import start_bot
    start_bot()


def _run_light_migrations():
    """YANGI: v5 -> v6 yangilanishida eski (allaqachon ishlab turgan) bazaga
    yangi ustunlarni qo'shib qo'yadi. Base.metadata.create_all faqat yo'q
    JADVALLARNI yaratadi, mavjud jadvalga yangi USTUN qo'shmaydi - shuning
    uchun bu yerda xavfsiz (IF NOT EXISTS) ALTER TABLE buyruqlari ishlatiladi.
    Bularning barchasi idempotent - qayta ishga tushirilsa ham xato bermaydi."""
    statements = [
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS teacher_id INTEGER REFERENCES teachers(id) ON DELETE CASCADE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS password_enc TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_seen BIGINT",
        "ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS reply_to_id INTEGER REFERENCES chat_messages(id) ON DELETE SET NULL",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_data TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_v BIGINT",
        "ALTER TABLE chat_threads ADD COLUMN IF NOT EXISTS pinned_msg_id INTEGER",
        "ALTER TABLE chat_threads ADD COLUMN IF NOT EXISTS rev BIGINT",
        "ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS edited_at BIGINT",
        "ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS forwarded_from VARCHAR(100)",
        "ALTER TABLE subjects ADD COLUMN IF NOT EXISTS repetitor_percent INTEGER",
        "ALTER TABLE subjects ADD COLUMN IF NOT EXISTS school_percent INTEGER",
        "ALTER TABLE teachers ADD COLUMN IF NOT EXISTS percent_override INTEGER",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS method VARCHAR(16) NOT NULL DEFAULT 'naxt'",
        # v7.6: o'qituvchi pulni qaytarganini qayd etish uchun (eski yozuvlar 'payout' bo'lib qoladi)
        "ALTER TABLE teacher_payouts ADD COLUMN IF NOT EXISTS kind VARCHAR(16) NOT NULL DEFAULT 'payout'",
        # v8.4: xodimlar (o'quvchisi yo'q hodimlar) va ularning oyligi
        "ALTER TABLE teachers ALTER COLUMN subject_id DROP NOT NULL",
        "ALTER TABLE teachers ADD COLUMN IF NOT EXISTS is_staff BOOLEAN NOT NULL DEFAULT FALSE",
        # v11.16: xodim/o'qituvchi telefoni, avans/oylik turi va oyi, xodimga SMS kaliti
        "ALTER TABLE teachers ADD COLUMN IF NOT EXISTS phone VARCHAR(32)",
        "ALTER TABLE teacher_payouts ADD COLUMN IF NOT EXISTS ptype VARCHAR(16)",
        "ALTER TABLE teacher_payouts ADD COLUMN IF NOT EXISTS month VARCHAR(16)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS sms_to_staff BOOLEAN NOT NULL DEFAULT TRUE",
        "ALTER TABLE teachers ADD COLUMN IF NOT EXISTS position VARCHAR(128)",
        "ALTER TABLE teachers ADD COLUMN IF NOT EXISTS monthly_salary BIGINT",
        "ALTER TABLE teachers ADD COLUMN IF NOT EXISTS salary_start VARCHAR(7)",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_salary_accrual_month ON salary_accruals (teacher_id, period) WHERE kind = 'monthly'",
        # v8.5: o'quvchi qarzi - har o'quvchi+oy uchun bitta yozuv
        # v13.11: oyning yili — qarz har o'quvchi+oy+YIL uchun bitta (eski indeks almashtiriladi)
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS year INTEGER",
        "ALTER TABLE student_dues ADD COLUMN IF NOT EXISTS year INTEGER",
        "CREATE INDEX IF NOT EXISTS ix_payments_year ON payments (year)",
        "DROP INDEX IF EXISTS ux_student_due_month",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_student_due_month_year ON student_dues (student_id, month, year)",
        # v13.11: arxiv turi — 'left' (markazdan ketdi) | 'graduated' (bitirdi)
        "ALTER TABLE students ADD COLUMN IF NOT EXISTS archive_kind VARCHAR(16)",
        # v13.12: xodimga xarajat kiritish ruxsati (masalan bozorchi)
        "ALTER TABLE teachers ADD COLUMN IF NOT EXISTS can_expenses BOOLEAN NOT NULL DEFAULT FALSE",
        # v13.13: bitta login — rahbar ochib bergan menyular (ruxsatlar)
        "ALTER TABLE teachers ADD COLUMN IF NOT EXISTS perms JSON",
        # v13.15: oxirgi amallar — rahbar qaysigacha ko'rgan (qizil belgi uchun)
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS audit_seen_id INTEGER",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS acts_teacher_id INTEGER",
        # v13.56: o'quvchi kabineti — login qaysi o'quvchiga tegishli
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS student_id INTEGER REFERENCES students(id) ON DELETE CASCADE",
        # v13.57: guruh arxivi
        "ALTER TABLE groups ADD COLUMN IF NOT EXISTS archived_at BIGINT",
        "ALTER TABLE groups ADD COLUMN IF NOT EXISTS archived_by VARCHAR(64)",
        "UPDATE students SET archive_kind = 'left' WHERE archived_at IS NOT NULL AND archive_kind IS NULL",
        # v8.6: o'quvchining qo'shimcha telefon raqami
        "ALTER TABLE students ADD COLUMN IF NOT EXISTS phone2 VARCHAR(32)",
        # v12.5: o'quvchilar arxivi (markazdan ketganlar)
        "ALTER TABLE students ADD COLUMN IF NOT EXISTS archived_at BIGINT",
        "ALTER TABLE students ADD COLUMN IF NOT EXISTS archived_by VARCHAR(64)",
        "ALTER TABLE students ADD COLUMN IF NOT EXISTS archive_reason VARCHAR(200)",
        "ALTER TABLE students ADD COLUMN IF NOT EXISTS returned_at BIGINT",
        # v12.6: maktab yo'qlamasi — rahbar belgilagan kelish vaqti
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS att_deadline VARCHAR(5)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS staff_att_deadline VARCHAR(5)",   # v13.48
        "ALTER TABLE teachers ADD COLUMN IF NOT EXISTS att_time VARCHAR(5)",            # v13.48
        "ALTER TABLE cash_handovers ADD COLUMN IF NOT EXISTS for_date VARCHAR(10)",      # v13.52
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS tg_chat_id VARCHAR(32)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS tg_chat_title VARCHAR(255)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS tg_enabled BOOLEAN",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS tg_send_time VARCHAR(5)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS tg_days JSONB",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS tg_last_sent VARCHAR(10)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS tg_last_result TEXT",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS tg_link_code VARCHAR(12)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS tg_link_exp BIGINT",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS tg_allow_ids JSONB",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS tg_writer_ids JSONB",
        # v13.17: yo'qlama — tahrirlangan belgisi
        "ALTER TABLE school_attendance ADD COLUMN IF NOT EXISTS edited_at BIGINT",
        "ALTER TABLE school_attendance ADD COLUMN IF NOT EXISTS edited_by VARCHAR(64)",
        "ALTER TABLE school_attendance ADD COLUMN IF NOT EXISTS orig_status VARCHAR(16)",
        "ALTER TABLE school_attendance ADD COLUMN IF NOT EXISTS orig_time VARCHAR(5)",
        # v8.9: SMS (Eskiz.uz) sozlamalari
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS sms_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS sms_to_parent BOOLEAN NOT NULL DEFAULT TRUE",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS sms_to_rahbar BOOLEAN NOT NULL DEFAULT TRUE",
        # v9.0: ommaviy SMS
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS sms_template_reminder TEXT",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS sms_template_overdue TEXT",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS sms_template_announce TEXT",
        # v9.7: eski standart SMS matnlarini Eskiz'da tasdiqlanadigan yangisiga almashtirish (qo'lda o'zgartirilganlariga tegmaydi)
        "UPDATE settings SET sms_template_parent = $t${ism} {familiya}, {oy} oyi uchun {summa} so'm to'lov qabul qilindi. Sana: {sana}. Rahmat! OLMOS XATAMOV maktabi$t$ WHERE sms_template_parent = $o${ism} {familiya}, {oy} oyi uchun {summa} so'm to'lov qabul qilindi. To'lov sanasi: {sana}. Rahmat! - O'quv Markaz$o$",
        "UPDATE settings SET sms_template_rahbar = $t$Yangi to'lov: {ism} {familiya}, {summa} so'm, {oy} oyi. {sana} {vaqt}. OLMOS XATAMOV maktabi$t$ WHERE sms_template_rahbar = $o$To'lov qabul qilindi: {ism} {familiya}, {fan}/{sinf}, {summa} so'm, {oy} oyi. Sana: {sana} {vaqt}$o$",
        "ALTER TABLE sms_logs ADD COLUMN IF NOT EXISTS batch_id INTEGER",
        "ALTER TABLE sms_logs ADD COLUMN IF NOT EXISTS student_id INTEGER",
        # v13.26: DASTURCHI — SMS hisobini to'ldirish sozlamalari
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS topup_min INTEGER",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS topup_fee INTEGER",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS topup_card VARCHAR(40)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS topup_card_name VARCHAR(80)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS topup_telegram VARCHAR(64)",
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS feature_flags JSONB",
    ]
    with engine.begin() as conn:
        for stmt in statements:
            try:
                conn.execute(text(stmt))
            except Exception as e:  # noqa: BLE001
                print(f"[migration] o'tkazib yuborildi ({e})")
    _backfill_years()


def _backfill_years():
    """v13.11: yili yo'q eski to'lov va qarzlarga yil qo'yiladi (kiritilgan vaqtiga ko'ra, utils.auto_year qoidasi).
    Faqat year IS NULL qatorlar — summa/ulush/oy o'zgarmaydi. Qayta ishga tushsa hech narsa qilmaydi."""
    from .utils import auto_year, parse_uz_datetime
    with engine.begin() as conn:
        rows = conn.execute(text("SELECT id, month, timestamp FROM payments WHERE year IS NULL")).fetchall()
        for pid, month, ts in rows:
            try:
                conn.execute(text("UPDATE payments SET year = :y WHERE id = :i"), {"y": auto_year(month, ts), "i": pid})
            except ValueError:
                pass
        rows = conn.execute(text("SELECT id, month, updated_at FROM student_dues WHERE year IS NULL")).fetchall()
        for did, month, upd in rows:
            ts = None
            try:
                ts = int(parse_uz_datetime(upd).timestamp() * 1000)
            except Exception:  # noqa: BLE001
                ts = None
            try:
                conn.execute(text("UPDATE student_dues SET year = :y WHERE id = :i"), {"y": auto_year(month, ts), "i": did})
            except ValueError:
                pass


def _seed_initial_data():
    db = SessionLocal()
    try:
        if db.query(models.User).count() == 0:
            rahbar_username = os.getenv("INITIAL_RAHBAR_USERNAME", "rahbar")
            rahbar_password = os.getenv("INITIAL_RAHBAR_PASSWORD", "rahbar123")
            admin_username = os.getenv("INITIAL_ADMIN_USERNAME", "admin")
            admin_password = os.getenv("INITIAL_ADMIN_PASSWORD", "admin123")

            db.add(models.User(
                username=rahbar_username,
                password_hash=auth.hash_password(rahbar_password),
                password_enc=auth.encrypt_pw(rahbar_password),
                role="Markaz rahbari",
            ))
            db.add(models.User(
                username=admin_username,
                password_hash=auth.hash_password(admin_password),
                password_enc=auth.encrypt_pw(admin_password),
                role="Administrator",
            ))
            print(f"[seed] Boshlang'ich foydalanuvchilar yaratildi: {rahbar_username} / {admin_username}")

        if db.query(models.Settings).count() == 0:
            secret_password = os.getenv("INITIAL_SECRET_PASSWORD", "maxfiy2026")
            db.add(models.Settings(
                id=1,
                secret_password_hash=auth.hash_password(secret_password),
            ))
            print("[seed] Sozlamalar (maxfiy parol) yaratildi.")

        db.commit()
    finally:
        db.close()


@app.get("/api/health")
def health():
    return {"status": "ok"}
