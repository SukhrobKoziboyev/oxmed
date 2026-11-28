import os
import datetime
from typing import Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from jose import jwt, JWTError
from passlib.context import CryptContext
from sqlalchemy.orm import Session

from .database import get_db
from . import models

_DEFAULT_SECRET = "insecure-dev-secret-change-me"


def _load_jwt_secret() -> str:
    """v8.8: .env da JWT_SECRET bo'lmasa (yoki standart qiymat bo'lsa) — hamma biladigan
    kalit bilan soxta token yasash mumkin edi. Endi serverda tasodifiy kalit bir marta
    yaratilib, backend/jwt_secret.key faylida saqlanadi."""
    env = os.getenv("JWT_SECRET")
    if env and env != _DEFAULT_SECRET and len(env) >= 16:
        return env
    import secrets
    from pathlib import Path
    path = Path(os.getenv("JWT_SECRET_FILE", str(Path(__file__).resolve().parents[1] / "jwt_secret.key")))
    try:
        if not path.exists():
            tmp = path.with_suffix(".tmp")
            tmp.write_text(secrets.token_urlsafe(48))
            os.chmod(tmp, 0o600)
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass
            finally:
                tmp.unlink(missing_ok=True)
        val = path.read_text().strip()
        if len(val) >= 32:
            return val
    except OSError:
        pass
    return secrets.token_urlsafe(48)  # fayl yozib bo'lmasa ham standart kalit ishlatilmaydi


JWT_SECRET = _load_jwt_secret()
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = int(os.getenv("JWT_EXPIRE_HOURS", "12"))

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
bearer_scheme = HTTPBearer()


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    return pwd_context.verify(password, password_hash)


# ---------- v12.8: parolning shifrlangan nusxasi (rahbar ko'rishi uchun) ----------
def _load_pw_key() -> bytes:
    import base64, secrets
    from pathlib import Path
    path = Path(os.getenv("PW_SECRET_FILE", str(Path(__file__).resolve().parents[1] / "pw_secret.key")))
    try:
        if not path.exists():
            tmp = path.with_suffix(".tmp")
            tmp.write_text(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())
            os.chmod(tmp, 0o600)
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass
            finally:
                tmp.unlink(missing_ok=True)
        key = base64.urlsafe_b64decode(path.read_text().strip())
        if len(key) == 32:
            return key
    except (OSError, ValueError):
        pass
    return b""


_PW_KEY = _load_pw_key()


def encrypt_pw(password: str) -> Optional[str]:
    if not _PW_KEY or not password:
        return None
    import base64, secrets
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = secrets.token_bytes(12)
    ct = AESGCM(_PW_KEY).encrypt(nonce, password.encode("utf-8"), b"oxmed-pw")
    return "v1:" + base64.urlsafe_b64encode(nonce + ct).decode()


def decrypt_pw(token: Optional[str]) -> Optional[str]:
    if not token or not _PW_KEY or not token.startswith("v1:"):
        return None
    try:
        import base64
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        raw = base64.urlsafe_b64decode(token[3:])
        return AESGCM(_PW_KEY).decrypt(raw[:12], raw[12:], b"oxmed-pw").decode("utf-8")
    except Exception:  # noqa: BLE001
        return None


def set_password(user, password: str) -> None:
    """Parolni o'rnatish — xesh (kirish uchun) + shifrlangan nusxa (rahbar ko'rishi uchun)."""
    user.password_hash = hash_password(password)
    user.password_enc = encrypt_pw(password)


def create_access_token(username: str, role: str) -> str:
    expire = datetime.datetime.utcnow() + datetime.timedelta(hours=JWT_EXPIRE_HOURS)
    payload = {"sub": username, "role": role, "exp": expire}
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> dict:
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token yaroqsiz yoki muddati tugagan. Qaytadan tizimga kiring.",
        )


# ---------- v13.26: DASTURCHI (yashirin) ----------
# Maxfiy login/parol SERVERDAGI .env da (DEV_LOGIN, DEV_PASSWORD_HASH). Bazada YO'Q —
# shuning uchun foydalanuvchilar ro'yxatida, chatda, "Oxirgi amallar"da hech qachon ko'rinmaydi.
ROLE_DEV = "Dasturchi"
DEV_LOGIN = (os.getenv("DEV_LOGIN") or "").strip()
DEV_PASSWORD_HASH = (os.getenv("DEV_PASSWORD_HASH") or "").strip()


def is_dev_login(username: str) -> bool:
    return bool(DEV_LOGIN) and (username or "").strip() == DEV_LOGIN


def dev_login_ok(username: str, password: str) -> bool:
    if not is_dev_login(username) or not DEV_PASSWORD_HASH:
        return False
    try:
        return verify_password(password or "", DEV_PASSWORD_HASH)
    except Exception:  # noqa: BLE001
        return False


def _dev_user() -> "models.User":
    """Bazaga YOZILMAYDIGAN vaqtinchalik dasturchi 'foydalanuvchi' obyekti."""
    u = models.User(username=DEV_LOGIN, role=ROLE_DEV)
    u.id = -1
    u.teacher_id = None
    return u


# v13.56: O'QUVCHI KABINETI. O'quvchi FAQAT o'z sahifasi API'sidan foydalanadi — boshqa hamma joy 403
# (to'lovlar, o'quvchilar ro'yxati, o'qituvchilar, sozlamalar ... hech biri ochilmaydi).
ROLE_STUDENT = "O'quvchi"
STUDENT_ALLOWED = ("/api/student/", "/api/auth/my-credentials", "/api/auth/change-my-credentials",
                   "/api/push/", "/api/weather", "/api/webauthn/", "/api/health")


def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> models.User:
    payload = decode_access_token(credentials.credentials)
    username: Optional[str] = payload.get("sub")
    # Dasturchi tokeni — bazada qidirilmaydi (bazada yo'q)
    if payload.get("role") == ROLE_DEV and is_dev_login(username or ""):
        return _dev_user()
    user = db.query(models.User).filter(models.User.username == username).first()
    if not user:
        raise HTTPException(status_code=401, detail="Foydalanuvchi topilmadi.")
    if user.role == ROLE_STUDENT:
        path = request.url.path
        if not any(path == a or path.startswith(a) for a in STUDENT_ALLOWED):
            raise HTTPException(status_code=403, detail="Sizda ruxsat yo'q!")
    return user


def require_dev(current_user: models.User = Depends(get_current_user)) -> models.User:
    if current_user.role != ROLE_DEV:
        raise HTTPException(status_code=404, detail="Not found")  # borligini ham bildirmaymiz
    return current_user


def require_rahbar(current_user: models.User = Depends(get_current_user)) -> models.User:
    if current_user.role != "Markaz rahbari":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Faqat Markaz rahbari bu amalni bajara oladi!",
        )
    return current_user


def require_staff(current_user: models.User = Depends(get_current_user)) -> models.User:
    """Rahbar YOKI Administrator - 'Hodimlar oyligi' kabi ikkalasi ham
    ko'ra oladigan (lekin faqat rahbar o'zgartira oladigan) joylarda ishlatiladi."""
    if current_user.role not in ("Markaz rahbari", "Administrator"):
        raise HTTPException(status_code=403, detail="Sizda ruxsat yo'q!")
    return current_user


ROLE_ATT = "Yo'qlamachi"


# v13.13: BITTA LOGIN — RUXSATLAR. Rahbar o'qituvchi/xodimga menyularni ochib beradi (teachers.perms).
PERM_KEYS = ("pay", "hist", "bt", "students", "att", "tatt", "sms", "exp")   # v13.48: tatt — o'qituvchilar yo'qlamasi


def user_perms(db: Session, user: models.User) -> set:
    if user.role in ("Markaz rahbari", "Administrator"):
        return set(PERM_KEYS)
    if user.role == ROLE_ATT:
        return {"att"}
    if user.role == "O'qituvchi" and user.teacher_id:
        t = db.query(models.Teacher).filter(models.Teacher.id == user.teacher_id).first()
        if t:
            p = {k for k in (t.perms or []) if k in PERM_KEYS}
            if t.can_expenses:
                p.add("exp")
            return p
    return set()


def require_perm(*keys):
    """Rahbar, admin yoki shu menyulardan biri ochib berilgan foydalanuvchi."""
    def dep(current_user: models.User = Depends(get_current_user), db: Session = Depends(get_db)) -> models.User:
        if user_perms(db, current_user) & set(keys):
            return current_user
        raise HTTPException(status_code=403, detail="Sizda ruxsat yo'q!")
    return dep


def require_attendance(current_user: models.User = Depends(get_current_user), db: Session = Depends(get_db)) -> models.User:
    """v12.8: maktab yo'qlamasi — rahbar, admin, yo'qlamachi; v13.13: + yo'qlama ochib berilgan o'qituvchi/xodim."""
    if "att" in user_perms(db, current_user):
        return current_user
    raise HTTPException(status_code=403, detail="Sizda ruxsat yo'q!")


def require_expense_user(current_user: models.User = Depends(get_current_user),
                         db: Session = Depends(get_db)) -> models.User:
    """v13.12: xarajatlar — rahbar, admin YOKI rahbar ruxsat bergan xodim (masalan bozorchi)."""
    if "exp" in user_perms(db, current_user):
        return current_user
    raise HTTPException(status_code=403, detail="Sizda ruxsat yo'q!")


def teacher_proxy(user: models.User) -> models.User:
    """v13.44: rahbar o'z o'qituvchi kabinetida — bazaga YOZILMAYDIGAN vaqtinchalik nusxa (rol O'qituvchi,
    teacher_id = rahbar tanlagan o'qituvchi yozuvi). Haqiqiy foydalanuvchi o'zgarmaydi."""
    return models.User(id=user.id, username=user.username, password_hash=user.password_hash or "",
                       role="O'qituvchi", teacher_id=user.acts_teacher_id)


def require_student(current_user: models.User = Depends(get_current_user), db: Session = Depends(get_db)) -> models.User:
    """v13.56: faqat o'quvchi (o'z kabineti). O'quvchi arxivga tushgan (ketgan/bitirgan) bo'lsa — kirish yopiladi."""
    if current_user.role != ROLE_STUDENT or not current_user.student_id:
        raise HTTPException(status_code=403, detail="Faqat o'quvchilar uchun!")
    st = db.query(models.Student).filter(models.Student.id == current_user.student_id).first()
    if not st or st.archived_at is not None:
        raise HTTPException(status_code=403, detail="Kabinetingiz yopilgan. Markaz bilan bog'laning.")
    return current_user


def require_teacher(current_user: models.User = Depends(get_current_user)) -> models.User:
    """YANGI: O'qituvchining shaxsiy kabineti uchun - faqat 'O'qituvchi'
    roli bilan kirgan va teacher_id biriktirilgan foydalanuvchilarga ruxsat.
    v13.44: rahbar o'zini o'qituvchi yozuviga bog'lagan bo'lsa — o'sha o'qituvchi sifatida."""
    if current_user.role == "Markaz rahbari" and getattr(current_user, "acts_teacher_id", None):
        return teacher_proxy(current_user)
    if current_user.role != "O'qituvchi" or not current_user.teacher_id:
        raise HTTPException(status_code=403, detail="Faqat o'qituvchilar uchun!")
    return current_user
