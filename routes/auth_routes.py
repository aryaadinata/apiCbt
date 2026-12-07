import os
import threading
import time
from collections import defaultdict
from typing import Optional
from fastapi import APIRouter, HTTPException, Depends, Header, Request
from pydantic import BaseModel
from database import get_db, get_system_settings, record_student_presence
from auth import (
    verify_credentials_with_siak,
    create_access_token,
    decode_access_token,
    get_current_user,
    get_trusted_client_ip,
)

router = APIRouter(prefix="/api/cbt/auth", tags=["Auth"])

_CBT_ALLOW_EMERGENCY_ADMIN = os.environ.get("CBT_ALLOW_EMERGENCY_ADMIN", "false").strip().lower() in ("1", "true", "yes")
_CBT_EMERGENCY_ADMIN_PASSWORD = os.environ.get("CBT_EMERGENCY_ADMIN_PASSWORD", "").strip()

_rate_lock = threading.Lock()
_failed_hits: dict[str, list[float]] = defaultdict(list)
_CBT_MAX_LOGIN_ATTEMPTS = int(os.environ.get("CBT_LOGIN_RATE_LIMIT_MAX", "10"))
_CBT_RATE_WINDOW = int(os.environ.get("CBT_LOGIN_RATE_LIMIT_WINDOW", "300"))


def _check_cbt_rate_limit(client_ip: str, username: str):
    now = time.time()
    cutoff = now - _CBT_RATE_WINDOW
    key = f"{client_ip}:{username.lower()}"
    with _rate_lock:
        _failed_hits[key] = [t for t in _failed_hits[key] if t > cutoff]
        if len(_failed_hits[key]) >= _CBT_MAX_LOGIN_ATTEMPTS:
            retry_after = max(1, int(_CBT_RATE_WINDOW - (now - _failed_hits[key][0])))
            raise HTTPException(
                status_code=429,
                detail=f"Terlalu banyak percobaan login gagal. Coba lagi dalam {retry_after} detik.",
            )


def _record_cbt_failure(client_ip: str, username: str):
    now = time.time()
    key = f"{client_ip}:{username.lower()}"
    with _rate_lock:
        _failed_hits[key].append(now)


def _clear_cbt_failures(client_ip: str, username: str):
    key = f"{client_ip}:{username.lower()}"
    with _rate_lock:
        _failed_hits.pop(key, None)


def _extract_client_device_browser(request: Request) -> tuple[str, str]:
    ua = (request.headers.get("user-agent") or "").lower()
    if "dart" in ua or "flutter" in ua:
        return "HP Android (Aplikasi SIAK)", "SIAK Mobile App"
    if "android" in ua:
        device = "HP Android"
    elif "iphone" in ua:
        device = "iPhone (iOS)"
    elif "ipad" in ua:
        device = "iPad (iPadOS)"
    elif "windows" in ua:
        device = "Laptop/PC (Windows)"
    elif "macintosh" in ua or "mac os" in ua:
        device = "MacBook/iMac (macOS)"
    elif "cros" in ua:
        device = "Chromebook (ChromeOS)"
    elif "linux" in ua:
        device = "Komputer (Linux)"
    else:
        device = "Perangkat Web"

    if "edg/" in ua or "edge/" in ua:
        browser = "Microsoft Edge"
    elif "opr/" in ua or "opera" in ua:
        browser = "Opera"
    elif "chrome/" in ua:
        browser = "Google Chrome"
    elif "firefox/" in ua:
        browser = "Mozilla Firefox"
    elif "safari/" in ua:
        browser = "Apple Safari"
    else:
        browser = "Browser Web"
    return device, browser


class LoginRequest(BaseModel):
    username: str
    password: str
    login_mode: Optional[str] = "auto"  # "exam_card" (0 hit SIAK) | "auto" | "siak"


def _authenticate_local_student(
    clean_username: str,
    clean_password: str,
    is_maintenance: bool,
    maintenance_msg: str,
    strict_exam_card_login: bool = True,
):
    """
    Verifikasi kredensial siswa langsung ke database lokal db_cbt (cbt_synced_students)
    TANPA menghubungi server SIAK (beban server SIAK = 0%).
    Password universal (123456/cbt123/cbt2026) & bypass NISN/NIK telah ditutup demi integritas ujian.
    """
    student = None
    db = get_db()
    cursor = db.cursor()
    try:
        cursor.execute("""
            SELECT id, nis, nisn, nik, name, class_id, class_name, grade, major_code, gender, photo, exam_password
            FROM cbt_synced_students
            WHERE LOWER(nisn) = LOWER(?)
               OR LOWER(nis) = LOWER(?)
               OR LOWER(nik) = LOWER(?)
               OR CAST(id AS TEXT) = ?
            LIMIT 1
        """, (clean_username, clean_username, clean_username, clean_username))
        student = cursor.fetchone()
    except Exception as db_err:
        print(f"[AUTH] Error query cbt_synced_students: {db_err}")
    finally:
        db.close()

    if not student:
        return None

    if is_maintenance:
        raise HTTPException(status_code=503, detail=maintenance_msg)

    stu_dict = dict(student)
    valid_passwords = set()

    # 1) Password acak resmi Kartu Login Peserta Ujian (6 digit angka + 1 karakter unik)
    exam_pwd = str(stu_dict.get("exam_password") or "").strip()
    if exam_pwd:
        valid_passwords.add(exam_pwd)

    # 2) Jika Mode Ketat dimatikan secara eksplisit oleh Admin (mis. simulasi/latihan),
    #    izinkan fallback NIS hanya jika exam_password belum dicetak.
    #    Password universal (123456/cbt123/cbt2026) dan NIK/NISN tidak pernah diizinkan lagi.
    if not strict_exam_card_login and not exam_pwd:
        nis_val = str(stu_dict.get("nis") or "").strip()
        if nis_val:
            valid_passwords.add(nis_val)

    if clean_password in valid_passwords:
        token_payload = {
            "id": stu_dict["id"],
            "sub": str(stu_dict["id"]),
            "name": stu_dict["name"],
            "role": "student",
            "username": stu_dict.get("nisn") or stu_dict.get("nis") or clean_username,
            "student_id": stu_dict["id"],
            "teacher_id": None,
            "class_name": stu_dict.get("class_name"),
            "grade": stu_dict.get("grade"),
            "nis": stu_dict.get("nis"),
            "nisn": stu_dict.get("nisn"),
            "login_source": "exam_card"
        }
        cbt_token = create_access_token(token_payload)
        return {
            "success": True,
            "token": cbt_token,
            "user": token_payload,
            "message": "Login berhasil menggunakan Kredensial Kartu Login Peserta Ujian (Server CBT Mandiri)."
        }

    return None


@router.post("/login")
async def login(req: LoginRequest, request: Request):
    if not req.username or not req.password:
        raise HTTPException(status_code=400, detail="Username dan kata sandi wajib diisi.")

    clean_username = req.username.strip()
    clean_password = req.password.strip()
    client_ip = get_trusted_client_ip(request)
    _check_cbt_rate_limit(client_ip, clean_username)

    mode = (req.login_mode or "auto").strip().lower()
    sys_settings = get_system_settings(include_secrets=False)
    is_maintenance = bool(sys_settings.get("maintenance_mode"))
    maintenance_msg = sys_settings.get("maintenance_message") or "Sistem CBT sedang dalam pemeliharaan. Hanya Administrator yang dapat masuk."
    allow_dual_login = bool(sys_settings.get("allow_dual_login", 1))
    strict_exam_card_login = bool(sys_settings.get("strict_exam_card_login", 1))

    # -------------------------------------------------------------------------
    # 0. JALUR ISOLASI PENUH (MODE KARTU UJIAN / MOBILE DIRECT CBT)
    #    Cek langsung ke db_cbt lokal TANPA menyentuh server SIAK sama sekali!
    # -------------------------------------------------------------------------
    if mode == "exam_card":
        local_result = _authenticate_local_student(
            clean_username,
            clean_password,
            is_maintenance,
            maintenance_msg,
            strict_exam_card_login=strict_exam_card_login,
        )
        if local_result:
            _clear_cbt_failures(client_ip, clean_username)
            dev_info, brw_info = _extract_client_device_browser(request)
            record_student_presence(
                local_result["user"].get("student_id") or local_result["user"].get("id"),
                ip_address=client_ip,
                device_info=dev_info,
                browser_info=brw_info,
                is_login=True,
            )
            return local_result
        if not allow_dual_login:
            _record_cbt_failure(client_ip, clean_username)
            raise HTTPException(
                status_code=401,
                detail="NISN atau kata sandi Kartu Ujian tidak cocok."
            )

    # -------------------------------------------------------------------------
    # 1. JALUR UTAMA: Verifikasi langsung ke Akun SIAK (Port 5000)
    #    Jika siswa/guru/admin login dengan password akun SIAK resmi
    # -------------------------------------------------------------------------
    siak_response = None
    if mode != "exam_card_only":
        try:
            siak_response = await verify_credentials_with_siak(clean_username, clean_password)
        except Exception as e:
            print(f"[AUTH] Peringatan: Tidak dapat menghubungi server SIAK: {e}")

    token = (siak_response.get("access_token") or siak_response.get("token")) if siak_response else None

    if siak_response and token:
        siak_user = siak_response.get("user", {})
        user_role = (siak_user.get("role") or "student").lower()
        if is_maintenance and user_role not in ("admin", "superadmin", "administrator"):
            raise HTTPException(status_code=503, detail=maintenance_msg)
        teacher_num_id = siak_user.get("id") if user_role == "teacher" else None
        if user_role == "teacher" and str(siak_user.get("teacher_id")).isdigit():
            teacher_num_id = int(siak_user.get("teacher_id"))

        raw_siak_sid = siak_user.get("student_id") or siak_user.get("studentId")
        resolved_student_id = siak_user.get("id") if user_role in ("student", "siswa") else None
        if raw_siak_sid is not None and str(raw_siak_sid).strip().isdigit():
            resolved_student_id = int(str(raw_siak_sid).strip())

        token_payload = {
            "id": siak_user.get("id"),
            "sub": str(siak_user.get("id")),
            "name": siak_user.get("name"),
            "role": user_role,
            "username": clean_username,
            "student_id": resolved_student_id,
            "teacher_id": teacher_num_id,
            "teacher_uuid": siak_user.get("teacher_id"),
            "nip": siak_user.get("nip") or (clean_username if user_role == "teacher" else None),
            "nik": siak_user.get("nik"),
            "class_name": siak_user.get("class") or siak_user.get("class_name"),
            "grade": siak_user.get("grade"),
            "nis": siak_user.get("nis"),
            "nisn": siak_user.get("nisn"),
            "login_source": "siak_account"
        }
        cbt_token = create_access_token(token_payload)
        _clear_cbt_failures(client_ip, clean_username)
        if user_role in ("student", "siswa"):
            dev_info, brw_info = _extract_client_device_browser(request)
            record_student_presence(
                token_payload.get("student_id") or token_payload.get("id"),
                ip_address=client_ip,
                device_info=dev_info,
                browser_info=brw_info,
                is_login=True,
            )
        return {
            "success": True,
            "token": cbt_token,
            "user": token_payload,
            "message": "Login berhasil menggunakan Akun SIAK."
        }

    # -------------------------------------------------------------------------
    # 2. JALUR DUA: Kredensial Kartu Login Peserta Ujian (CBT Lokal)
    # -------------------------------------------------------------------------
    if allow_dual_login and mode != "exam_card":
        local_result = _authenticate_local_student(
            clean_username,
            clean_password,
            is_maintenance,
            maintenance_msg,
            strict_exam_card_login=strict_exam_card_login,
        )
        if local_result:
            _clear_cbt_failures(client_ip, clean_username)
            dev_info, brw_info = _extract_client_device_browser(request)
            record_student_presence(
                local_result["user"].get("student_id") or local_result["user"].get("id"),
                ip_address=client_ip,
                device_info=dev_info,
                browser_info=brw_info,
                is_login=True,
            )
            return local_result

    # -------------------------------------------------------------------------
    # 3. JALUR TIGA: Fallback Darurat Admin (HANYA jika diaktifkan eksplisit via env)
    # -------------------------------------------------------------------------
    if (
        _CBT_ALLOW_EMERGENCY_ADMIN
        and _CBT_EMERGENCY_ADMIN_PASSWORD
        and clean_username.lower() in ("admin", "superadmin", "administrator")
        and clean_password == _CBT_EMERGENCY_ADMIN_PASSWORD
    ):
        token_payload = {
            "id": 1,
            "sub": "1",
            "name": "Administrator CBT",
            "role": "admin",
            "username": clean_username,
            "student_id": None,
            "teacher_id": None,
            "class_name": None,
            "grade": None,
            "nis": None,
            "nisn": None,
            "login_source": "emergency_admin"
        }
        cbt_token = create_access_token(token_payload)
        _clear_cbt_failures(client_ip, clean_username)
        return {
            "success": True,
            "token": cbt_token,
            "user": token_payload,
            "message": "Login berhasil (Akun Darurat Administrator CBT)."
        }

    _record_cbt_failure(client_ip, clean_username)
    raise HTTPException(
        status_code=401,
        detail="Username atau kata sandi tidak valid. Siswa dapat login menggunakan Akun SIAK atau Password acak pada Kartu Login Peserta Ujian."
    )


@router.post("/sso-exchange")
async def sso_exchange(request: Request, authorization: Optional[str] = Header(default=None)):
    """
    Menukar JWT sesi SIAK aktif menjadi JWT sesi CBT secara lokal menggunakan db_cbt
    TANPA memanggil server SIAK port 5000 sama sekali.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Token SSO tidak ditemukan.")

    raw_token = authorization.split(" ", 1)[1].strip()
    payload = decode_access_token(raw_token)
    if not payload:
        raise HTTPException(status_code=401, detail="Token SSO tidak valid atau kedaluwarsa.")

    sys_settings = get_system_settings(include_secrets=False)
    is_maintenance = bool(sys_settings.get("maintenance_mode"))
    maintenance_msg = sys_settings.get("maintenance_message") or "Sistem CBT sedang dalam pemeliharaan."

    role = str(payload.get("role") or "student").strip().lower()
    if is_maintenance and role not in ("admin", "superadmin", "administrator"):
        raise HTTPException(status_code=503, detail=maintenance_msg)

    raw_uid = payload.get("user_id") or payload.get("id") or payload.get("sub")
    if role in ("student", "siswa"):
        db = get_db()
        cursor = db.cursor()
        try:
            cursor.execute("""
                SELECT id, nis, nisn, nik, name, class_id, class_name, grade
                FROM cbt_synced_students
                WHERE CAST(id AS TEXT) = ?
                   OR LOWER(nisn) = LOWER(?)
                   OR LOWER(nis) = LOWER(?)
                LIMIT 1
            """, (
                str(raw_uid or ""),
                str(payload.get("nisn") or ""),
                str(payload.get("nis") or ""),
            ))
            row = cursor.fetchone()
        finally:
            db.close()

        if not row:
            raise HTTPException(
                status_code=404,
                detail="Data siswa belum tersinkronisasi di server CBT. Hubungi Proktor/Admin CBT untuk Sinkron Data."
            )
        stu = dict(row)
        token_payload = {
            "id": stu["id"],
            "sub": str(stu["id"]),
            "name": stu["name"],
            "role": "student",
            "username": stu.get("nisn") or stu.get("nis") or str(stu["id"]),
            "student_id": stu["id"],
            "teacher_id": None,
            "class_name": stu.get("class_name"),
            "grade": stu.get("grade"),
            "nis": stu.get("nis"),
            "nisn": stu.get("nisn"),
            "login_source": "sso_local_cbt"
        }
        dev_info, brw_info = _extract_client_device_browser(request)
        record_student_presence(
            stu["id"],
            ip_address=get_trusted_client_ip(request),
            device_info=dev_info,
            browser_info=brw_info,
            is_login=True,
        )
        return {
            "success": True,
            "token": create_access_token(token_payload),
            "user": token_payload,
            "message": "SSO lokal ke server CBT berhasil tanpa membebani server SIAK."
        }

    token_payload = {
        "id": raw_uid,
        "sub": str(raw_uid or ""),
        "name": payload.get("name") or "Pengguna CBT",
        "role": role,
        "username": payload.get("username") or str(raw_uid or ""),
        "teacher_id": int(raw_uid) if str(raw_uid or "").isdigit() else None,
        "login_source": "sso_local_cbt"
    }
    return {
        "success": True,
        "token": create_access_token(token_payload),
        "user": token_payload,
        "message": "SSO lokal ke server CBT berhasil."
    }


@router.get("/me")
async def get_me(user: dict = Depends(get_current_user)):
    return {
        "success": True,
        "user": user
    }
