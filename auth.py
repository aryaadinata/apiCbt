import os
import jwt
from datetime import datetime, timedelta
from fastapi import HTTPException, Security, Depends, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from starlette.middleware.base import BaseHTTPMiddleware
import httpx

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except Exception:
    pass

_DEFAULT_INSECURE_SECRET = "nextsiak-secret-key-oauth2-jwt-token-auth"
SECRET_KEY = os.environ.get("JWT_SECRET_KEY", _DEFAULT_INSECURE_SECRET)
ALGORITHM = "HS256"
SIAK_API_URL = os.environ.get("SIAK_API_URL", "http://127.0.0.1:5000")
APP_ENV = os.environ.get("ENV", os.environ.get("APP_ENV", "development")).strip().lower()
TRUSTED_PROXY_IPS = {
    ip.strip()
    for ip in os.environ.get("TRUSTED_PROXY_IPS", "127.0.0.1,::1").split(",")
    if ip.strip()
}

if SECRET_KEY == _DEFAULT_INSECURE_SECRET:
    if APP_ENV in ("production", "prod"):
        raise RuntimeError(
            "[SECURITY ERROR] JWT_SECRET_KEY bawaan tidak boleh digunakan di mode produksi! "
            "Set JWT_SECRET_KEY acak yang kuat di environment / apiCbt/.env."
        )
    print("[SECURITY WARNING] apiCbt masih menggunakan JWT_SECRET_KEY bawaan. Segera set JWT_SECRET_KEY acak di apiCbt/.env!")

ADMIN_ROLES = {"admin", "superadmin", "administrator", "staff"}
TEACHER_OR_ADMIN_ROLES = ADMIN_ROLES | {"teacher", "guru"}
STUDENT_ROLES = {"student", "siswa"}

security = HTTPBearer(auto_error=False)


def get_cbt_cors_config() -> dict:
    """
    Konfigurasi CORS aman berbasis env (menghindari wildcard '*' + allow_credentials=True).
    """
    raw_origins = os.environ.get("CORS_ALLOWED_ORIGINS", "").strip()
    if raw_origins:
        origins = [o.strip().rstrip("/") for o in raw_origins.split(",") if o.strip() and o.strip() != "*"]
        return {
            "allow_origins": origins,
            "allow_origin_regex": None,
            "allow_credentials": True,
            "allow_methods": ["*"],
            "allow_headers": ["*"],
        }
    return {
        "allow_origins": [],
        "allow_origin_regex": r"^https?://(localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|172\.(1[6-9]|2\d|3[0-1])\.\d+\.\d+)(:\d+)?$",
        "allow_credentials": True,
        "allow_methods": ["*"],
        "allow_headers": ["*"],
    }


def get_trusted_client_ip(request: Request) -> str:
    """
    Mengambil IP klien secara aman: hanya mempercayai header X-Forwarded-For / X-Real-IP
    bila permintaan berasal dari reverse proxy tepercaya (mis. Nginx di 127.0.0.1).
    """
    peer_ip = request.client.host if request.client else "unknown"
    if peer_ip in TRUSTED_PROXY_IPS:
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip:
            return real_ip
        forwarded = (request.headers.get("x-forwarded-for") or "").strip()
        if forwarded:
            return forwarded.split(",")[0].strip()
    return peer_ip


def create_access_token(data: dict, expires_delta: timedelta = None) -> str:
    to_encode = data.copy()
    expire = datetime.utcnow() + (expires_delta or timedelta(hours=12))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict:
    try:
        return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        return None


async def get_current_user(credentials: HTTPAuthorizationCredentials = Security(security)):
    if not credentials:
        raise HTTPException(status_code=401, detail="Token autentikasi tidak ditemukan.")

    payload = decode_access_token(credentials.credentials)
    if not payload:
        raise HTTPException(status_code=401, detail="Sesi telah kedaluwarsa atau token tidak valid.")

    return payload


async def require_teacher_or_admin(current_user: dict = Depends(get_current_user)):
    role = str(current_user.get("role") or "").strip().lower()
    if role not in TEACHER_OR_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Akses ditolak. Fitur ini hanya untuk Guru, Pengawas, atau Administrator.")
    return current_user


async def require_admin(current_user: dict = Depends(get_current_user)):
    role = str(current_user.get("role") or "").strip().lower()
    if role not in ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Akses ditolak. Fitur ini khusus untuk Administrator CBT.")
    return current_user


_CBT_PUBLIC_EXACT = {
    "/",
    "/api/cbt/auth/login",
    "/api/cbt/auth/sso-exchange",
    "/api/cbt/sync/school-profile",
    "/api/cbt/student/exam-events",
    "/docs",
    "/redoc",
    "/openapi.json",
}


class CbtRBACMiddleware(BaseHTTPMiddleware):
    """
    Middleware kontrol peran terpusat (defense-in-depth) untuk seluruh endpoint apiCbt:
    - Menolak akses anonim (401) pada endpoint non-publik.
    - Mengisolasi ketat akun siswa (role student/siswa) agar HANYA bisa mengakses
      /api/cbt/auth/me dan /api/cbt/student/* (mencegah kebocoran kunci jawaban,
      password kartu ujian peserta lain, maupun pembukaan kunci anti-cheat mandiri).
    - Mengunci endpoint pengaturan & backup/restore khusus untuk Admin/Staff.
    """

    async def dispatch(self, request: Request, call_next):
        method = request.method.upper()
        path = request.url.path.rstrip("/") or "/"

        if method == "OPTIONS":
            return await call_next(request)

        if path.startswith("/static/") or path in _CBT_PUBLIC_EXACT:
            return await call_next(request)

        if method == "GET" and path == "/api/cbt/settings":
            return await call_next(request)

        if not path.startswith("/api/cbt/"):
            return await call_next(request)

        auth_header = request.headers.get("authorization") or ""
        raw_token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
        if not raw_token:
            raw_token = (request.cookies.get("cbt_token") or "").strip()

        payload = decode_access_token(raw_token) if raw_token else None
        if not payload:
            return JSONResponse(
                {"detail": "Autentikasi CBT diperlukan. Token tidak ditemukan atau sudah kedaluwarsa."},
                status_code=401,
            )

        role = str(payload.get("role") or "").strip().lower()

        # 1. Siswa HANYA boleh mengakses /api/cbt/auth/me dan /api/cbt/student/*
        if role in STUDENT_ROLES or role not in TEACHER_OR_ADMIN_ROLES:
            if path == "/api/cbt/auth/me" or path.startswith("/api/cbt/student/"):
                return await call_next(request)
            return JSONResponse(
                {"detail": "Akses ditolak. Akun peserta ujian tidak berwenang mengakses endpoint administrasi/pengawas CBT."},
                status_code=403,
            )

        # 2. Pengaturan sistem (tulis) & Backup/Restore khusus Admin/Staff
        if path.startswith("/api/cbt/settings/backup") or (path == "/api/cbt/settings" and method != "GET"):
            if role not in ADMIN_ROLES:
                return JSONResponse(
                    {"detail": "Akses ditolak. Hanya Administrator yang berwenang mengelola pengaturan & cadangan CBT."},
                    status_code=403,
                )

        return await call_next(request)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Menambahkan header keamanan HTTP standar pada seluruh respons apiCbt."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if APP_ENV == "production" or request.url.scheme == "https":
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response


async def verify_credentials_with_siak(identifier: str, password: str):
    """
    Memverifikasi password langsung ke server SIAK (Port 5000 / URL dari pengaturan sistem)
    sehingga CBT tidak perlu menyimpan password siswa atau guru sama sekali.
    """
    from database import get_system_settings
    settings = get_system_settings(include_secrets=False)
    siak_url = (settings.get("siak_api_url") or SIAK_API_URL).rstrip("/")

    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            res = await client.post(
                f"{siak_url}/api/auth/login",
                json={
                    "identifier": identifier,
                    "password": password,
                    "user_type": "all"
                }
            )
            if res.status_code == 200:
                return res.json()
            return None
    except Exception as e:
        print(f"Gagal menghubungi server SIAK ({siak_url}): {e}")
        return None
