import asyncio
import random
import json
import threading
import time
from typing import Optional, List
from datetime import datetime
from fastapi import APIRouter, HTTPException, Depends, Request, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from psycopg2.extras import execute_values
from database import get_db, get_system_settings, record_student_presence
from auth import get_current_user, decode_access_token, get_trusted_client_ip
from realtime_events import subscribe, unsubscribe, get_state_version

router = APIRouter(prefix="/api/cbt/student", tags=["Student Exam"])

# =========================================================================
# CACHE RAM BERKECEPATAN TINGGI (Terikat State Version SSE + TTL Singkat)
# Menghilangkan ribuan query berulang untuk data ujian/soal/kunci yang sama.
# =========================================================================
_cache_lock = threading.Lock()
_catalog_cache: dict = {"version": -1, "ts": 0.0, "exams": [], "subjects_by_exam": {}}
_exam_meta_cache: dict = {}
_bank_questions_cache: dict = {}
_grading_key_cache: dict = {}

_CATALOG_TTL = 5.0
_EXAM_META_TTL = 5.0
_QUESTIONS_TTL = 15.0
_presence_last_write: dict[int, float] = {}
_PRESENCE_THROTTLE_SECONDS = 30.0


def _get_cached_active_catalog(cursor) -> tuple[list[dict], dict[int, list[dict]]]:
    ver = get_state_version().get("version", 0)
    now = time.monotonic()
    with _cache_lock:
        if _catalog_cache["version"] == ver and (now - _catalog_cache["ts"]) < _CATALOG_TTL:
            return _catalog_cache["exams"], _catalog_cache["subjects_by_exam"]

    cursor.execute("""
        SELECT e.*, b.title as bank_title, b.total_questions,
               b.show_score as bank_show_score, b.show_explanation as bank_show_explanation
        FROM cbt_exams e
        LEFT JOIN cbt_question_banks b ON e.bank_id = b.id
        WHERE e.status = 'active'
        ORDER BY e.id DESC
    """)
    exams = []
    exam_ids = []
    for row in cursor.fetchall():
        item = dict(row)
        try:
            item["_parsed_target_classes"] = json.loads(item["target_classes"])
        except Exception:
            item["_parsed_target_classes"] = []
        exams.append(item)
        exam_ids.append(item["id"])

    subjects_by_exam: dict[int, list[dict]] = {}
    if exam_ids:
        placeholders = ",".join(["%s"] * len(exam_ids))
        cursor.execute(f"""
            SELECT s.*, b.title as bank_title, b.total_questions as actual_questions,
                   b.show_score as bank_show_score, b.show_explanation as bank_show_explanation
            FROM cbt_exam_subjects s
            LEFT JOIN cbt_question_banks b ON s.bank_id = b.id
            WHERE s.exam_id IN ({placeholders})
            ORDER BY s.id ASC
        """, tuple(exam_ids))
        for r in cursor.fetchall():
            sd = dict(r)
            try:
                sd["_parsed_target_classes"] = json.loads(sd.get("target_classes") or "[]")
            except Exception:
                sd["_parsed_target_classes"] = []
            subjects_by_exam.setdefault(sd["exam_id"], []).append(sd)

    with _cache_lock:
        _catalog_cache["version"] = ver
        _catalog_cache["ts"] = now
        _catalog_cache["exams"] = exams
        _catalog_cache["subjects_by_exam"] = subjects_by_exam

    return exams, subjects_by_exam


def _get_cached_exam_meta(cursor, exam_id: int) -> tuple[Optional[dict], list[dict]]:
    ver = get_state_version().get("version", 0)
    now = time.monotonic()
    key = (exam_id, ver)
    with _cache_lock:
        entry = _exam_meta_cache.get(key)
        if entry and (now - entry["ts"]) < _EXAM_META_TTL:
            return entry["exam"], entry["subjects"]

    cursor.execute("SELECT * FROM cbt_exams WHERE id = %s AND status = 'active'", (exam_id,))
    row = cursor.fetchone()
    exam = dict(row) if row else None
    subjects: list[dict] = []
    if exam:
        cursor.execute("SELECT * FROM cbt_exam_subjects WHERE exam_id = %s ORDER BY id ASC", (exam_id,))
        subjects = [dict(s) for s in cursor.fetchall()]

    if exam:
        with _cache_lock:
            if len(_exam_meta_cache) > 128:
                _exam_meta_cache.clear()
            _exam_meta_cache[key] = {"ts": now, "exam": exam, "subjects": subjects}

    return exam, subjects


def _get_cached_bank_questions(cursor, bank_ids: list[int]) -> tuple[Optional[dict], list[dict]]:
    if not bank_ids:
        return None, []
    key = tuple(bank_ids)
    now = time.monotonic()
    with _cache_lock:
        entry = _bank_questions_cache.get(key)
        if entry and (now - entry["ts"]) < _QUESTIONS_TTL:
            return entry["bank_info"], entry["questions"]

    cursor.execute("SELECT * FROM cbt_question_banks WHERE id = %s", (bank_ids[0],))
    b_r = cursor.fetchone()
    bank_info = dict(b_r) if b_r else None

    placeholders = ",".join(["%s"] * len(bank_ids))
    cursor.execute(f"""
        SELECT id, question_number, question_type, content, image_url, audio_url, points, options,
               COALESCE(lock_order, 0) as lock_order,
               COALESCE(randomize_options_mode, 'default') as randomize_options_mode,
               COALESCE(difficulty, 'sedang') as difficulty,
               COALESCE(layout, 'vertical') as layout,
               COALESCE(is_required, 0) as is_required
        FROM cbt_questions
        WHERE bank_id IN ({placeholders})
        ORDER BY bank_id, question_number ASC
    """, tuple(bank_ids))

    parsed_qs = []
    for row in cursor.fetchall():
        q = dict(row)
        q["question_text"] = q.get("content") or ""
        try:
            q["_parsed_options"] = json.loads(q["options"])
        except Exception:
            q["_parsed_options"] = []
        parsed_qs.append(q)

    with _cache_lock:
        if len(_bank_questions_cache) > 128:
            _bank_questions_cache.clear()
        _bank_questions_cache[key] = {"ts": now, "bank_info": bank_info, "questions": parsed_qs}

    return bank_info, parsed_qs


def _get_cached_grading_key(cursor, bank_id: Optional[int]) -> tuple[Optional[dict], dict[int, dict]]:
    if not bank_id:
        return None, {}
    now = time.monotonic()
    with _cache_lock:
        entry = _grading_key_cache.get(bank_id)
        if entry and (now - entry["ts"]) < _QUESTIONS_TTL:
            return entry["bank_info"], entry["keys"]

    cursor.execute("SELECT * FROM cbt_question_banks WHERE id = %s", (bank_id,))
    b_r = cursor.fetchone()
    bank_info = dict(b_r) if b_r else None

    cursor.execute("SELECT id, correct_answer, points FROM cbt_questions WHERE bank_id = %s", (bank_id,))
    keys = {
        row["id"]: {"correct": (row["correct_answer"] or "").strip().upper(), "points": row["points"] or 1.0}
        for row in cursor.fetchall()
    }

    with _cache_lock:
        if len(_grading_key_cache) > 128:
            _grading_key_cache.clear()
        _grading_key_cache[bank_id] = {"ts": now, "bank_info": bank_info, "keys": keys}

    return bank_info, keys

class StartExamRequest(BaseModel):
    exam_id: int
    subject_id: Optional[int] = None
    token: str
    device_id: Optional[str] = None
    device_info: Optional[str] = None
    browser_info: Optional[str] = None
    client_integrity: Optional[dict] = None

class SaveAnswerRequest(BaseModel):
    session_id: int
    question_id: int
    student_answer: str # 'A', 'B', etc.
    is_doubtful: bool = False

class ReportViolationRequest(BaseModel):
    session_id: int
    violation_type: str # 'tab_switch', 'window_blur', 'fullscreen_exit'
    details: Optional[str] = None

class UnlockWithCodeRequest(BaseModel):
    session_id: int
    unlock_code: str
    details: Optional[str] = None

class HeartbeatRequest(BaseModel):
    session_id: int
    remaining_seconds: int
    ping_ms: Optional[int] = None
    connection_quality: Optional[str] = None
    device_info: Optional[str] = None
    browser_info: Optional[str] = None

def parse_user_agent(ua_string: str) -> dict:
    if not ua_string:
        return {"device": "Laptop (Windows)", "browser": "Google Chrome"}
    ua = ua_string.lower()
    
    # OS / Device
    if "android" in ua:
        if "tablet" in ua or "sm-t" in ua:
            device = "Tablet (Android)"
        else:
            device = "Smartphone (Android)"
    elif "iphone" in ua:
        device = "iPhone (iOS)"
    elif "ipad" in ua:
        device = "iPad (iPadOS)"
    elif "windows nt 10.0" in ua or "windows nt 11.0" in ua or "windows" in ua:
        device = "Laptop/PC (Windows)"
    elif "macintosh" in ua or "mac os" in ua:
        device = "MacBook/iMac (macOS)"
    elif "linux" in ua:
        device = "Komputer (Linux)"
    elif "cros" in ua:
        device = "Chromebook (ChromeOS)"
    else:
        device = "Laptop/PC (Windows)"

    # Browser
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
        browser = "Google Chrome"

    return {"device": device, "browser": browser}


_BLOCKED_BROWSER_TOKENS = (
    "ucbrowser", "ubrowser", "ucweb",
    "opr/", "opera", "opios", "opt/",
    "puffin", "kiwi",
    "samsungbrowser", "miuibrowser", "heytapbrowser", "vivobrowser", "oppobrowser",
    "yabrowser", "duckduckgo", "coc_coc", "qqbrowser", "mqqbrowser", "baiduboxapp",
    "maxthon", "dolphin", "sogou", "whale/", "vivaldi",
    "fban", "fbav", "instagram", "line/", "tiktok", "bytedance",
    "; wv)", "version/4.0 chrome/",
    "headlesschrome", "phantomjs", "selenium", "playwright",
)

_BLOCKED_CH_BRANDS = (
    "opera", "ucbrowser", "uc browser", "samsung", "vivaldi",
    "yandex", "kiwi", "headless", "brave", "duckduckgo",
)


def _validate_client_browser_and_integrity(request: Request, req: StartExamRequest, sys_settings: dict):
    """
    Validasi sisi server (Opsi 2: SIAK Mobile App + Browser Resmi yang mendukung Anti-Cheat):
    - Mengizinkan aplikasi resmi SIAK Mobile (Android/iOS Flutter)
    - Untuk browser web, hanya mengizinkan Chrome, Edge, Firefox, atau Safari resmi
    - Memblokir UC Browser, Opera/Mini, Kiwi, WebView (; wv)), in-app browser, bot/WebDriver,
      serta browser modifikasi yang membajak API anti-cheat.
    """
    if not bool(sys_settings.get("anticheat_enabled", 1)):
        return

    strict_browser = bool(sys_settings.get("anticheat_strict_browser", 1))
    require_mobile_app = bool(sys_settings.get("anticheat_require_mobile_app", 0))
    if not strict_browser and not require_mobile_app:
        return

    x_client = (request.headers.get("x-cbt-client") or "").strip().lower()
    ua_raw = request.headers.get("user-agent") or ""
    ua = ua_raw.lower()
    sec_ch_ua = (request.headers.get("sec-ch-ua") or "").lower()
    browser_info_l = (req.browser_info or "").strip().lower()

    # 1. Identifikasi Aplikasi Resmi SIAK Mobile (selalu diizinkan)
    is_siak_mobile = (
        x_client == "siak_mobile"
        or browser_info_l in ("cendekia cbt mobile app", "siak mobile app")
        or ("dart/" in ua and "mobile" in browser_info_l)
    )
    if is_siak_mobile:
        return

    # 2. Kebijakan opsional: wajib aplikasi SIAK Mobile untuk HP/Tablet
    is_mobile_ua = any(tok in ua for tok in ("android", "iphone", "ipad", "ipod", "mobile"))
    if require_mobile_app and is_mobile_ua:
        raise HTTPException(
            status_code=403,
            detail="Ujian pada perangkat HP/Tablet wajib menggunakan aplikasi resmi SIAK Mobile. Silakan buka ujian melalui aplikasi SIAK Mobile.",
        )

    if not strict_browser:
        return

    # 3. Validasi integritas runtime yang dikirim klien web
    integrity = req.client_integrity if isinstance(req.client_integrity, dict) else {}
    if integrity.get("webdriver") is True:
        raise HTTPException(
            status_code=403,
            detail="Browser otomasi/bot (WebDriver) tidak diizinkan untuk mengerjakan ujian.",
        )
    if integrity.get("tampered") is True:
        raise HTTPException(
            status_code=403,
            detail="Terdeteksi modifikasi browser atau ekstensi yang mengganggu sistem anti-kecurangan. Gunakan browser resmi tanpa ekstensi bypass.",
        )
    if integrity.get("is_webview") is True:
        raise HTTPException(
            status_code=403,
            detail="Browser WebView / aplikasi pembuka tautan tidak resmi tidak diizinkan. Gunakan Google Chrome, Microsoft Edge, Mozilla Firefox, Safari resmi, atau aplikasi SIAK Mobile.",
        )
    if integrity.get("missing_apis") is True:
        raise HTTPException(
            status_code=403,
            detail="Browser Anda tidak mendukung fitur keamanan ujian (Visibility API). Perbarui atau gunakan Chrome, Edge, Firefox, atau Safari resmi.",
        )

    # 4. Blokir browser tidak umum, WebView, dan in-app browser berdasarkan User-Agent & Client Hints
    for bad in _BLOCKED_BROWSER_TOKENS:
        if bad in ua:
            raise HTTPException(
                status_code=403,
                detail="Browser yang Anda gunakan tidak didukung oleh sistem anti-kecurangan CBT (UC Browser, Opera, WebView, atau browser modifikasi diblokir). Gunakan Google Chrome, Microsoft Edge, Mozilla Firefox, Safari resmi, atau aplikasi SIAK Mobile.",
            )

    if sec_ch_ua:
        for bad_brand in _BLOCKED_CH_BRANDS:
            if bad_brand in sec_ch_ua:
                raise HTTPException(
                    status_code=403,
                    detail="Browser tidak termasuk daftar resmi yang didukung CBT. Gunakan Google Chrome, Microsoft Edge, Mozilla Firefox, Safari resmi, atau aplikasi SIAK Mobile.",
                )

    # 5. Wajib cocok dengan salah satu browser resmi (Allowlist)
    is_official_chrome = ("chrome/" in ua or "crios/" in ua) and not any(k in ua for k in ("edg/", "edga/", "edgios/"))
    is_official_edge = any(k in ua for k in ("edg/", "edga/", "edgios/"))
    is_official_firefox = ("firefox/" in ua or "fxios/" in ua)
    is_official_safari = (
        "safari/" in ua
        and not any(k in ua for k in ("chrome/", "crios/", "edg/", "edga/", "edgios/", "firefox/", "fxios/", "android"))
    )

    if not (is_official_chrome or is_official_edge or is_official_firefox or is_official_safari):
        raise HTTPException(
            status_code=403,
            detail="Browser Anda tidak terdaftar sebagai browser resmi CBT. Silakan gunakan Google Chrome, Microsoft Edge, Mozilla Firefox, Apple Safari resmi, atau aplikasi SIAK Mobile.",
        )

class SubmitExamRequest(BaseModel):
    session_id: int


def _extract_student_id(current_user: dict) -> Optional[int]:
    """Mengambil ID siswa integer yang valid (mencegah string seperti 'STD-202402' dari akun SIAK)."""
    for candidate in (current_user.get("student_id"), current_user.get("id"), current_user.get("sub")):
        if candidate is not None and str(candidate).strip().isdigit():
            return int(str(candidate).strip())
    return None


@router.get("/available-exams")
def get_available_exams(request: Request, current_user: dict = Depends(get_current_user)):
    """
    Mengambil daftar ujian tersedia dengan RAM cache katalog ujian & 1 query tunggal sesi siswa.
    """
    raw_sid = current_user.get("student_id")
    raw_uid = current_user.get("id")
    student_id = None
    for candidate in (raw_sid, raw_uid):
        if candidate is not None and str(candidate).strip().isdigit():
            student_id = int(str(candidate).strip())
            break
    student_class = str(current_user.get("class_name") or "").strip()

    db = get_db()
    try:
        cursor = db.cursor()

        # Pastikan student_id (integer) & class_name selalu sinkron dengan cbt_synced_students
        # (mencegah bug saat login akun SIAK di Web mengirim student_id string seperti 'STD-...' atau class_name kosong)
        if student_id is None or not student_class:
            cursor.execute("""
                SELECT id, class_name
                FROM cbt_synced_students
                WHERE (%s IS NOT NULL AND id = %s)
                   OR (nisn IS NOT NULL AND nisn != '' AND LOWER(nisn) = LOWER(%s))
                   OR (nis IS NOT NULL AND nis != '' AND LOWER(nis) = LOWER(%s))
                LIMIT 1
            """, (
                student_id,
                student_id,
                str(current_user.get("nisn") or current_user.get("username") or ""),
                str(current_user.get("nis") or raw_sid or ""),
            ))
            stu_row = cursor.fetchone()
            if stu_row:
                student_id = int(stu_row["id"])
                if not student_class and stu_row.get("class_name"):
                    student_class = str(stu_row["class_name"]).strip()

        # Catat kehadiran / aktivitas login siswa (di-throttle tiap 30 detik agar tidak membebani DB)
        if student_id and str(current_user.get("role") or "").lower() in ("student", "siswa"):
            try:
                now_m = time.monotonic()
                with _cache_lock:
                    last_w = _presence_last_write.get(student_id, 0.0)
                    should_write = (now_m - last_w) >= _PRESENCE_THROTTLE_SECONDS
                    if should_write:
                        _presence_last_write[student_id] = now_m
                if should_write:
                    ua_parsed = _parse_user_agent(request.headers.get("user-agent") or "")
                    record_student_presence(
                        student_id,
                        ip_address=get_trusted_client_ip(request),
                        device_info=ua_parsed.get("device"),
                        browser_info=ua_parsed.get("browser"),
                        is_login=False,
                    )
            except Exception:
                pass

        cached_exams, subjects_by_exam = _get_cached_active_catalog(cursor)

        # 1 query terindeks untuk seluruh sesi milik siswa ini (menggantikan N+1 query per mapel)
        sess_by_key: dict[tuple, dict] = {}
        sess_fallback_by_exam: dict[int, dict] = {}
        if student_id is not None:
            cursor.execute("""
                SELECT id as session_id, exam_id, subject_id, status as session_status, score, remaining_seconds
                FROM cbt_exam_sessions
                WHERE student_id = %s
                ORDER BY id DESC
            """, (student_id,))
            for sr in cursor.fetchall():
                sd = dict(sr)
                eid = sd["exam_id"]
                sid = sd.get("subject_id") or 0
                if (eid, sid) not in sess_by_key:
                    sess_by_key[(eid, sid)] = sd
                if sid == 0 and eid not in sess_fallback_by_exam:
                    sess_fallback_by_exam[eid] = sd

        exams = []
        for orig_item in cached_exams:
            target_classes = orig_item.get("_parsed_target_classes") or []
            if not ("all" in target_classes or not target_classes or student_class in target_classes):
                continue

            item = {k: v for k, v in orig_item.items() if k != "_parsed_target_classes"}
            item["target_classes"] = target_classes
            raw_subjects = subjects_by_exam.get(item["id"], [])

            if raw_subjects:
                for orig_s in raw_subjects:
                    s_targets = orig_s.get("_parsed_target_classes") or []
                    if not (not s_targets or "all" in s_targets or student_class in s_targets):
                        continue

                    sub_item = dict(item)
                    sub_item["subject_id"] = orig_s["id"]
                    sub_item["subject_name"] = orig_s["subject_name"]
                    sub_item["grade"] = orig_s.get("grade") or item.get("grade")
                    sub_item["duration_minutes"] = orig_s.get("duration_minutes") or item.get("duration_minutes", 60)
                    sub_item["total_questions"] = orig_s.get("actual_questions") or orig_s.get("total_questions") or 0
                    sub_item["bank_id"] = orig_s.get("bank_id")

                    s_dict = sess_by_key.get((item["id"], orig_s["id"])) or sess_fallback_by_exam.get(item["id"])
                    if s_dict:
                        sub_item["session_id"] = s_dict["session_id"]
                        sub_item["session_status"] = s_dict["session_status"]
                        sub_item["score"] = s_dict["score"] if s_dict["session_status"] == "submitted" else None
                        sub_item["remaining_seconds"] = s_dict["remaining_seconds"]
                    else:
                        sub_item["session_id"] = None
                        sub_item["session_status"] = "not_started"
                        sub_item["score"] = None
                        sub_item["remaining_seconds"] = sub_item["duration_minutes"] * 60

                    if orig_s.get("show_score") is not None:
                        eff_show_score = bool(orig_s["show_score"])
                    elif orig_s.get("bank_show_score") is not None:
                        eff_show_score = bool(orig_s["bank_show_score"])
                    else:
                        eff_show_score = bool(item.get("show_results", 1))
                    sub_item["show_score"] = eff_show_score
                    sub_item["show_results"] = 1 if eff_show_score else 0
                    if not eff_show_score or sub_item["session_status"] != "submitted":
                        sub_item["score"] = None

                    is_session_active = bool(
                        item.get("status") == "active"
                        and (orig_s.get("session_status") == "active" or (orig_s["id"] == item.get("active_subject_id") and orig_s.get("session_status") != "completed"))
                    )
                    sub_item["is_session_active"] = is_session_active

                    # Opsi A ketat: hanya tampil jika sesi sedang dibuka (is_session_active)
                    # ATAU siswa benar-benar sudah mengumpulkan (submitted).
                    # Sesi yang ditutup tanpa pernah dikumpulkan siswa tidak ditampilkan agar tidak muncul di Terjadwal/Selesai.
                    is_submitted = (sub_item["session_status"] == "submitted")
                    if not is_session_active and not is_submitted:
                        continue

                    if is_submitted:
                        sub_item["display_status"] = "completed"
                    else:
                        sub_item["display_status"] = "live"

                    sub_item["schedule_info"] = {
                        "exam_date": orig_s.get("exam_date"),
                        "start_time": orig_s.get("start_time"),
                        "end_time": orig_s.get("end_time"),
                    }
                    sub_item["requires_token"] = bool(item.get("is_token_active"))
                    sub_item.pop("token", None)
                    exams.append(sub_item)
            else:
                sub_item = dict(item)
                sub_item["subject_id"] = None
                sub_item["subjects"] = []

                s_dict = sess_fallback_by_exam.get(item["id"])
                if s_dict:
                    sub_item["session_id"] = s_dict["session_id"]
                    sub_item["session_status"] = s_dict["session_status"]
                    sub_item["score"] = s_dict["score"] if s_dict["session_status"] == "submitted" else None
                    sub_item["remaining_seconds"] = s_dict["remaining_seconds"]
                else:
                    sub_item["session_id"] = None
                    sub_item["session_status"] = "not_started"
                    sub_item["score"] = None
                    sub_item["remaining_seconds"] = (item.get("duration_minutes") or 60) * 60

                if item.get("bank_show_score") is not None:
                    eff_show_score = bool(item["bank_show_score"])
                else:
                    eff_show_score = bool(item.get("show_results", 1))
                sub_item["show_score"] = eff_show_score
                sub_item["show_results"] = 1 if eff_show_score else 0
                if not eff_show_score or sub_item["session_status"] != "submitted":
                    sub_item["score"] = None

                is_active = (item.get("status") == "active")
                sub_item["is_session_active"] = is_active
                is_submitted = (sub_item["session_status"] == "submitted")
                if not is_active and not is_submitted:
                    continue

                sub_item["display_status"] = "completed" if is_submitted else "live"

                sub_item["schedule_info"] = {
                    "exam_date": item.get("start_date"),
                    "start_time": item.get("start_time"),
                    "end_time": item.get("end_time"),
                }
                sub_item["requires_token"] = bool(item.get("is_token_active"))
                sub_item.pop("token", None)
                exams.append(sub_item)

        sys_settings = get_system_settings(include_secrets=False)
        return {
            "success": True,
            "exams": exams,
            "browser_policy": {
                "anticheat_enabled": bool(sys_settings.get("anticheat_enabled", 1)),
                "strict_browser": bool(sys_settings.get("anticheat_strict_browser", 1)),
                "require_mobile_app": bool(sys_settings.get("anticheat_require_mobile_app", 0)),
            },
        }
    finally:
        db.close()


@router.get("/exam-state-version")
def get_exam_state_version(current_user: dict = Depends(get_current_user)):
    """Endpoint sangat ringan berbasis RAM (0 query DB) untuk cek perubahan status sesi ujian."""
    return {"success": True, **get_state_version()}


@router.get("/exam-events")
async def stream_exam_events(
    request: Request,
    token: Optional[str] = Query(default=None),
):
    """
    Server-Sent Events (SSE) real-time untuk siswa.
    Begitu pengawas/guru menekan tombol Mulai Sesi / Hentikan Sesi / Buka Kunci,
    klien mobile & web menerima notifikasi instan (< 100ms) agar tombol Kerjakan Ujian langsung berubah.
    """
    raw_token = token
    if not raw_token:
        auth_header = request.headers.get("authorization") or ""
        if auth_header.lower().startswith("bearer "):
            raw_token = auth_header.split(" ", 1)[1].strip()

    if not raw_token or not decode_access_token(raw_token):
        raise HTTPException(status_code=401, detail="Token autentikasi CBT tidak valid.")

    loop, queue = subscribe()

    async def event_generator():
        try:
            initial = get_state_version()
            yield f"event: connected\ndata: {json.dumps(initial)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=20.0)
                    yield f"event: exam_state_changed\ndata: {json.dumps(payload)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            unsubscribe(loop, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/start-exam")
def start_exam(req: StartExamRequest, request: Request, current_user: dict = Depends(get_current_user)):
    """
    Memulai ujian dengan RAM cache metadata/soal, tanpa nested DB connection,
    dan pengacakan thread-safe (random.Random) per sesi siswa.
    """
    student_id = _extract_student_id(current_user)
    student_name = current_user.get("name") or "Siswa"
    class_name = current_user.get("class_name") or "-"
    nisn = current_user.get("nisn") or current_user.get("nis") or "-"
    client_ip = request.client.host if request.client else "127.0.0.1"

    # Baca pengaturan dari RAM cache SEBELUM membuka koneksi DB (menghindari nested connection pool!)
    sys_settings = get_system_settings(include_secrets=False)

    # Validasi Whitelist Browser Resmi & Integritas Klien (SIAK Mobile + Chrome/Edge/Firefox/Safari)
    _validate_client_browser_and_integrity(request, req, sys_settings)

    anticheat_cfg = {
        "anticheat_enabled": bool(sys_settings.get("anticheat_enabled", 1)),
        "anticheat_fullscreen": bool(sys_settings.get("anticheat_fullscreen", 1)),
        "anticheat_tab_switch": bool(sys_settings.get("anticheat_tab_switch", 1)),
        "anticheat_window_blur": bool(sys_settings.get("anticheat_window_blur", 1)),
        "anticheat_block_right_click": bool(sys_settings.get("anticheat_block_right_click", 1)),
        "anticheat_block_shortcuts": bool(sys_settings.get("anticheat_block_shortcuts", 1)),
        "anticheat_block_copy_paste": bool(sys_settings.get("anticheat_block_copy_paste", 1)),
        "anticheat_single_device": bool(sys_settings.get("anticheat_single_device", 1)),
        "anticheat_auto_lock": bool(sys_settings.get("anticheat_auto_lock", 1)),
        "anticheat_max_violations": int(sys_settings.get("anticheat_max_violations", 3)),
        "anticheat_time_away_seconds": int(sys_settings.get("anticheat_time_away_seconds", 5)),
    }

    db = get_db()
    try:
        cursor = db.cursor()

        # 1. Cek Ujian & Mata Pelajaran (dari RAM cache terikat state_version)
        exam, subjects = _get_cached_exam_meta(cursor, req.exam_id)
        if not exam:
            raise HTTPException(status_code=400, detail="Ujian tidak ditemukan atau telah ditutup/diselesaikan oleh pihak sekolah.")

        target_subject = None
        active_subject_id = None

        if req.subject_id:
            target_subject = next((s for s in subjects if s["id"] == req.subject_id), None)
            if not target_subject:
                raise HTTPException(status_code=404, detail="Mata pelajaran jadwal tidak ditemukan dalam ujian ini.")
            active_subject_id = target_subject["id"]
            is_active = (target_subject.get("session_status") == "active" or target_subject["id"] == exam.get("active_subject_id"))
            if not is_active:
                raise HTTPException(
                    status_code=400,
                    detail=f"Sesi ujian untuk mata pelajaran '{target_subject['subject_name']}' belum dibuka oleh pengawas ruangan atau guru pengampu. Silakan tunggu instruksi pengawas."
                )
        elif subjects:
            if exam.get("active_subject_id"):
                target_subject = next((s for s in subjects if s["id"] == exam["active_subject_id"]), None)
            if not target_subject:
                target_subject = next((s for s in subjects if s.get("session_status") == "active"), None)
            if not target_subject:
                raise HTTPException(
                    status_code=400,
                    detail="Sesi ujian untuk mata pelajaran ini belum dibuka oleh pengawas ruangan atau guru pengampu. Silakan tunggu instruksi pengawas."
                )
            active_subject_id = target_subject["id"]
        else:
            if exam.get("status") != "active":
                raise HTTPException(
                    status_code=400,
                    detail="Ujian ini belum dibuka oleh guru atau pengawas ruangan."
                )

        # 2. Cek Sesi Ujian Siswa
        ua_header = request.headers.get("user-agent", "")
        parsed_ua = parse_user_agent(ua_header)
        device_info = req.device_info or parsed_ua["device"]
        browser_info = req.browser_info or parsed_ua["browser"]

        if active_subject_id:
            cursor.execute("""
                SELECT * FROM cbt_exam_sessions
                WHERE exam_id = %s AND student_id = %s AND (subject_id = %s OR subject_id IS NULL)
                ORDER BY CASE WHEN subject_id = %s THEN 0 ELSE 1 END, id DESC
                LIMIT 1
            """, (req.exam_id, student_id, active_subject_id, active_subject_id))
        else:
            cursor.execute("""
                SELECT * FROM cbt_exam_sessions
                WHERE exam_id = %s AND student_id = %s AND (subject_id IS NULL OR subject_id = 0)
                ORDER BY id DESC
                LIMIT 1
            """, (req.exam_id, student_id))
        session = cursor.fetchone()

        if not session and exam.get("is_token_active"):
            input_token = (req.token or "").strip().upper()
            valid_tokens = []
            if exam.get("token"):
                valid_tokens.append(exam["token"].strip().upper())
            if exam.get("previous_token"):
                valid_tokens.append(exam["previous_token"].strip().upper())
            if not input_token or input_token not in valid_tokens:
                raise HTTPException(status_code=400, detail="Token ujian salah! Silakan minta token ke pengawas ruangan.")

        exam_duration = (target_subject.get("duration_minutes") or exam.get("duration_minutes") or 60) if target_subject else (exam.get("duration_minutes") or 60)
        is_new_session = False

        if session:
            session = dict(session)
            if session["status"] == "submitted":
                raise HTTPException(status_code=400, detail="Anda telah menyelesaikan dan mengumpulkan ujian ini.")

            is_localhost = client_ip in ("127.0.0.1", "::1", "localhost") and (session.get("ip_address") in ("127.0.0.1", "::1", "localhost", None) or not session.get("ip_address"))
            if anticheat_cfg["anticheat_enabled"] and anticheat_cfg["anticheat_single_device"]:
                if session.get("device_id") and req.device_id and session["device_id"] != req.device_id and not is_localhost:
                    raise HTTPException(
                        status_code=403,
                        detail="Akun Anda sedang aktif di perangkat lain. Minta Pengawas untuk melakukan 'Reset Device' jika perangkat Anda bermasalah."
                    )

            session_id = session["id"]
            remaining_seconds = session["remaining_seconds"] or (exam_duration * 60)
            new_device_id = req.device_id if (not session.get("device_id") or is_localhost) else session.get("device_id")
            cursor.execute("""
                UPDATE cbt_exam_sessions
                SET device_id = %s,
                    device_info = COALESCE(%s, device_info),
                    browser_info = COALESCE(%s, browser_info),
                    ip_address = %s,
                    subject_id = COALESCE(subject_id, %s),
                    last_heartbeat = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (new_device_id, device_info, browser_info, client_ip, active_subject_id, session_id))
            current_status = session["status"]
        else:
            is_new_session = True
            remaining_seconds = exam_duration * 60
            cursor.execute("""
                INSERT INTO cbt_exam_sessions (
                    exam_id, subject_id, student_id, student_name, class_name, nisn,
                    start_time, remaining_seconds, status, device_id, ip_address,
                    device_info, browser_info, connection_quality, ping_ms, last_heartbeat
                ) VALUES (%s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP, %s, 'in_progress', %s, %s, %s, %s, 'stabil', 25, CURRENT_TIMESTAMP)
                RETURNING id
            """, (req.exam_id, active_subject_id, student_id, student_name, class_name, nisn, remaining_seconds, req.device_id, client_ip, device_info, browser_info))
            session_id = cursor.fetchone()[0]
            current_status = "in_progress"

        # 3. Ambil Bank & Soal dari RAM Cache (0 query berulang per siswa!)
        bank_ids = []
        if target_subject and target_subject.get("bank_id"):
            bank_ids.append(target_subject["bank_id"])
        elif active_subject_id:
            for s_row in subjects:
                if s_row["id"] != active_subject_id or not s_row.get("bank_id"):
                    continue
                try:
                    s_targets = json.loads(s_row.get("target_classes") or "[]")
                except Exception:
                    s_targets = []
                if not s_targets or "all" in s_targets or class_name in s_targets:
                    bank_ids.append(s_row["bank_id"])
        elif exam.get("bank_id"):
            bank_ids.append(exam["bank_id"])

        active_bank_info, cached_questions = _get_cached_bank_questions(cursor, bank_ids)

        bank_rand_opts = active_bank_info.get("randomize_options") if active_bank_info else None
        bank_rand_qs = active_bank_info.get("randomize_questions") if active_bank_info else None
        subj_rand_opts = target_subject.get("randomize_options") if target_subject else None
        subj_rand_qs = target_subject.get("randomize_questions") if target_subject else None

        if subj_rand_opts is not None:
            exam_rand_opts = bool(subj_rand_opts)
        elif bank_rand_opts is not None:
            exam_rand_opts = bool(bank_rand_opts)
        else:
            exam_rand_opts = bool(exam.get("randomize_options", 1))

        if subj_rand_qs is not None:
            exam_rand_qs = bool(subj_rand_qs)
        elif bank_rand_qs is not None:
            exam_rand_qs = bool(bank_rand_qs)
        else:
            exam_rand_qs = bool(exam.get("randomize_questions", 1))

        raw_questions = []
        for orig_q in cached_questions:
            q = {k: v for k, v in orig_q.items() if k != "_parsed_options"}
            parsed_opts = orig_q.get("_parsed_options") or []
            opts = [dict(o) if isinstance(o, dict) else o for o in parsed_opts]
            opt_mode = q.get("randomize_options_mode") or "default"
            if opt_mode == "disabled":
                should_shuffle_opts = False
            elif opt_mode == "enabled":
                should_shuffle_opts = True
            else:
                should_shuffle_opts = exam_rand_opts

            if should_shuffle_opts and isinstance(opts, list) and len(opts) > 1:
                random.Random(f"{session_id}_{q['id']}").shuffle(opts)
            if isinstance(opts, list):
                for idx, opt in enumerate(opts):
                    if isinstance(opt, dict):
                        opt["display_key"] = chr(65 + idx)
            q["options"] = opts
            raw_questions.append(q)

        if exam_rand_qs and len(raw_questions) > 1:
            rng = random.Random(f"exam_{session_id}")
            unlocked = [q for q in raw_questions if not q.get("lock_order")]
            rng.shuffle(unlocked)

            shuffled_result = []
            unlocked_idx = 0
            for q in raw_questions:
                if q.get("lock_order"):
                    shuffled_result.append(q)
                else:
                    shuffled_result.append(unlocked[unlocked_idx])
                    unlocked_idx += 1
            raw_questions = shuffled_result

        # 4. Hanya query jawaban tersimpan jika RESUME sesi lama (sesi baru pasti kosong)
        saved_answers = {}
        last_answered_qid = None
        if not is_new_session:
            cursor.execute(
                "SELECT question_id, student_answer, is_doubtful, answered_at FROM cbt_student_answers WHERE session_id = %s ORDER BY answered_at DESC",
                (session_id,),
            )
            for row in cursor.fetchall():
                qid = row["question_id"]
                ans_val = row["student_answer"]
                saved_answers[qid] = {"answer": ans_val, "is_doubtful": bool(row["is_doubtful"])}
                if last_answered_qid is None and ans_val is not None and ans_val != "":
                    last_answered_qid = qid

        db.commit()
    finally:
        db.close()

    return {
        "success": True,
        "session_id": session_id,
        "subject_id": active_subject_id,
        "status": current_status,
        "remaining_seconds": remaining_seconds,
        "duration_minutes": exam_duration,
        "max_violations": anticheat_cfg["anticheat_max_violations"] if anticheat_cfg["anticheat_enabled"] else 0,
        "anticheat": anticheat_cfg,
        "exam_title": exam["title"],
        "subject_name": (target_subject["subject_name"] if target_subject else exam["subject_name"]),
        "questions": raw_questions,
        "saved_answers": saved_answers,
        "last_answered_question_id": last_answered_qid
    }


@router.post("/save-answer")
def save_answer(req: SaveAnswerRequest, current_user: dict = Depends(get_current_user)):
    """
    Autosave jawaban berkecepatan tinggi:
    - SET LOCAL synchronous_commit = off (tetap crash-safe WAL, bebas hambatan fsync per klik).
    - Increment total_answered berbasis RETURNING (xmax = 0) tanpa subquery COUNT(*).
    """
    student_id = _extract_student_id(current_user)
    db = get_db()
    try:
        cursor = db.cursor()
        cursor.execute("SET LOCAL synchronous_commit = off")

        cursor.execute("""
            INSERT INTO cbt_student_answers (session_id, exam_id, student_id, question_id, student_answer, is_doubtful)
            SELECT s.id, s.exam_id, s.student_id, %s, %s, %s
            FROM cbt_exam_sessions s
            WHERE s.id = %s AND s.student_id = %s AND s.status != 'submitted'
            ON CONFLICT(session_id, question_id) DO UPDATE SET
                student_answer = excluded.student_answer,
                is_doubtful = excluded.is_doubtful,
                answered_at = CURRENT_TIMESTAMP
            RETURNING (xmax = 0) AS is_new
        """, (req.question_id, req.student_answer, 1 if req.is_doubtful else 0, req.session_id, student_id))
        ret = cursor.fetchone()
        if ret:
            is_new = bool(ret[0])
            if is_new and req.student_answer:
                cursor.execute("""
                    UPDATE cbt_exam_sessions
                    SET total_answered = COALESCE(total_answered, 0) + 1,
                        last_heartbeat = CURRENT_TIMESTAMP
                    WHERE id = %s
                """, (req.session_id,))
            else:
                cursor.execute("""
                    UPDATE cbt_exam_sessions
                    SET last_heartbeat = CURRENT_TIMESTAMP
                    WHERE id = %s
                """, (req.session_id,))

        db.commit()
    finally:
        db.close()

    return {"success": True}

@router.post("/report-violation")
def report_violation(req: ReportViolationRequest, current_user: dict = Depends(get_current_user)):
    """
    Mendeteksi & mengunci layar saat siswa berpindah tab (visibilitychange),
    membuka aplikasi lain (blur), atau keluar dari mode fullscreen!
    Menghormati toggle Anti-Cheating di Pengaturan Sistem CBT.
    """
    sys_settings = get_system_settings(include_secrets=False)
    if not bool(sys_settings.get("anticheat_enabled", 1)):
        return {
            "success": True,
            "is_locked": False,
            "lock_count": 0,
            "max_violations": 0,
            "message": "Sistem anti-cheating sedang dinonaktifkan oleh administrator."
        }

    student_id = _extract_student_id(current_user)
    db = get_db()
    cursor = db.cursor()

    # Catat ke log pelanggaran
    cursor.execute("""
        INSERT INTO cbt_violations (session_id, exam_id, student_id, violation_type, details)
        SELECT s.id, s.exam_id, s.student_id, ?, ?
        FROM cbt_exam_sessions s
        WHERE s.id = ? AND s.student_id = ?
    """, (req.violation_type, req.details or "Terdeteksi keluar dari jendela ujian", req.session_id, student_id))

    # Cek pengaturan max_violations dari sistem & ujian terkait
    cursor.execute("""
        SELECT e.max_violations, s.lock_count
        FROM cbt_exam_sessions s
        JOIN cbt_exams e ON s.exam_id = e.id
        WHERE s.id = ? AND s.student_id = ?
    """, (req.session_id, student_id))
    session_info = cursor.fetchone()

    sys_max = int(sys_settings.get("anticheat_max_violations", 3))
    auto_lock_enabled = bool(sys_settings.get("anticheat_auto_lock", 1))
    exam_max = session_info["max_violations"] if (session_info and session_info["max_violations"] is not None) else sys_max
    max_violations = sys_max if sys_max >= 0 else exam_max
    current_locks = session_info["lock_count"] if session_info else 0
    new_locks = current_locks + 1

    time_away_limit = int(sys_settings.get("anticheat_time_away_seconds", 5))
    is_time_away_timeout = (req.violation_type == "time_away_timeout")

    # Kunci jika anticheat_auto_lock ON dan (mencapai batas pelanggaran ATAU durasi time-away habis)
    should_lock = auto_lock_enabled and (
        (max_violations > 0 and new_locks >= max_violations) or is_time_away_timeout
    )

    reason_map = {
        "tab_switch": "Terdeteksi membuka tab atau aplikasi lain",
        "app_switch": "Terdeteksi berpindah ke aplikasi lain atau keluar dari aplikasi ujian",
        "window_blur": "Terdeteksi kehilangan fokus layar (membuka panel notifikasi / floating app / aplikasi lain)",
        "fullscreen_exit": "Terdeteksi keluar dari mode layar penuh (Fullscreen)",
        "split_screen": "Terdeteksi mengaktifkan mode layar terpisah (Split-Screen / Multi-Window)",
        "screen_capture": "Terdeteksi percobaan tangkapan layar (Screenshot / Rekam Layar)",
        "time_away_timeout": f"Meninggalkan lembar ujian melebihi batas waktu toleransi ({time_away_limit} detik)"
    }
    lock_reason = reason_map.get(req.violation_type, "Pelanggaran aturan ujian")

    if should_lock:
        unlock_code = str(random.randint(100000, 999999))
        cursor.execute("""
            UPDATE cbt_exam_sessions
            SET status = 'locked',
                lock_count = lock_count + 1,
                lock_reason = ?,
                unlock_code = ?
            WHERE id = ? AND student_id = ? AND status != 'submitted'
        """, (lock_reason, unlock_code, req.session_id, student_id))
    else:
        cursor.execute("""
            UPDATE cbt_exam_sessions
            SET lock_count = lock_count + 1
            WHERE id = ? AND student_id = ? AND status != 'submitted'
        """, (req.session_id, student_id))

    db.commit()
    db.close()

    if should_lock:
        if is_time_away_timeout:
            lock_msg = f"Ujian terkunci otomatis karena Anda meninggalkan jendela ujian lebih dari {time_away_limit} detik. Hubungi pengawas ruangan untuk mendapatkan kode buka kunci."
        else:
            lock_msg = f"Ujian terkunci karena Anda melanggar aturan ({new_locks}/{max_violations} pelanggaran). Hubungi pengawas ruangan untuk mendapatkan kode buka kunci."

        return {
            "success": True,
            "is_locked": True,
            "lock_reason": lock_reason,
            "lock_count": new_locks,
            "message": lock_msg
        }
    else:
        return {
            "success": True,
            "is_locked": False,
            "lock_count": new_locks,
            "max_violations": max_violations,
            "message": f"Peringatan {new_locks}/{max_violations}: Anda keluar dari layar ujian. Jangan ulangi atau ujian Anda akan terkunci!"
        }

@router.post("/unlock-with-code")
def unlock_with_code(req: UnlockWithCodeRequest, current_user: dict = Depends(get_current_user)):
    """
    Siswa memasukkan 6-digit kode buka kunci yang diberikan oleh Pengawas Ruangan.
    Jika kode cocok, status sesi dikembalikan ke 'in_progress'.
    """
    student_id = _extract_student_id(current_user)
    db = get_db()
    cursor = db.cursor()

    cursor.execute("""
        SELECT id, status, unlock_code
        FROM cbt_exam_sessions
        WHERE id = ? AND student_id = ?
    """, (req.session_id, student_id))
    session = cursor.fetchone()

    if not session:
        db.close()
        raise HTTPException(status_code=404, detail="Sesi ujian tidak ditemukan.")

    if session["status"] != "locked":
        db.close()
        return {"success": True, "message": "Ujian Anda tidak sedang terkunci."}

    clean_code = (req.unlock_code or "").strip()
    saved_code = (session["unlock_code"] or "").strip()

    if not saved_code or clean_code != saved_code:
        db.close()
        raise HTTPException(status_code=400, detail="Kode buka kunci salah atau tidak valid. Silakan minta kode terbaru kepada Pengawas Ruangan.")

    cursor.execute("""
        UPDATE cbt_exam_sessions
        SET status = 'in_progress', lock_reason = NULL, unlock_code = NULL
        WHERE id = ?
    """, (req.session_id,))
    db.commit()
    db.close()

    return {
        "success": True,
        "message": "Kode valid! Kunci ujian Anda berhasil dibuka. Silakan lanjutkan pengerjaan."
    }

@router.post("/heartbeat")
def heartbeat(req: HeartbeatRequest, current_user: dict = Depends(get_current_user)):
    """
    Heartbeat berkala ringan (1 query UPDATE ... RETURNING + SET LOCAL synchronous_commit = off).
    """
    student_id = _extract_student_id(current_user)
    ping = req.ping_ms if req.ping_ms is not None else 25
    conn_q = req.connection_quality or ("stabil" if ping < 60 else "sedang" if ping < 180 else "lemah")

    db = get_db()
    try:
        cursor = db.cursor()
        cursor.execute("SET LOCAL synchronous_commit = off")

        cursor.execute("""
            UPDATE cbt_exam_sessions
            SET remaining_seconds = %s,
                ping_ms = %s,
                connection_quality = %s,
                device_info = COALESCE(%s, device_info),
                browser_info = COALESCE(%s, browser_info),
                last_heartbeat = CURRENT_TIMESTAMP
            WHERE id = %s AND student_id = %s AND status != 'submitted'
            RETURNING status, lock_reason, lock_count, ping_ms, connection_quality
        """, (req.remaining_seconds, ping, conn_q, req.device_info, req.browser_info, req.session_id, student_id))
        session = cursor.fetchone()

        if not session:
            cursor.execute(
                "SELECT status, lock_reason, lock_count, ping_ms, connection_quality FROM cbt_exam_sessions WHERE id = %s AND student_id = %s",
                (req.session_id, student_id),
            )
            session = cursor.fetchone()

        db.commit()
    finally:
        db.close()

    if not session:
        return {"success": False, "status": "unknown"}

    return {
        "success": True,
        "status": session["status"],
        "lock_reason": session["lock_reason"],
        "lock_count": session["lock_count"],
        "ping_ms": session.get("ping_ms", 25),
        "connection_quality": session.get("connection_quality", "stabil")
    }


@router.post("/submit-exam")
def submit_exam(req: SubmitExamRequest, current_user: dict = Depends(get_current_user)):
    """
    Mengumpulkan lembar ujian & penilaian otomatis dengan RAM cache kunci jawaban
    dan 1x batch UPDATE (menggantikan N+1 UPDATE loop per soal).
    """
    student_id = _extract_student_id(current_user)
    db = get_db()
    try:
        cursor = db.cursor()

        cursor.execute("""
            SELECT s.*, e.bank_id as exam_bank_id, e.show_results
            FROM cbt_exam_sessions s
            JOIN cbt_exams e ON s.exam_id = e.id
            WHERE s.id = %s AND s.student_id = %s
        """, (req.session_id, student_id))
        session = cursor.fetchone()

        if not session:
            raise HTTPException(status_code=404, detail="Sesi ujian tidak ditemukan.")

        bank_id = None
        subj_info = None
        if session.get("subject_id"):
            cursor.execute("SELECT bank_id, show_score, show_explanation FROM cbt_exam_subjects WHERE id = %s", (session["subject_id"],))
            subj_row = cursor.fetchone()
            if subj_row:
                subj_info = dict(subj_row)
                if subj_info.get("bank_id"):
                    bank_id = subj_info["bank_id"]
        if not bank_id:
            bank_id = session.get("exam_bank_id") or session.get("bank_id")

        bank_info, questions = _get_cached_grading_key(cursor, bank_id)

        if subj_info and subj_info.get("show_score") is not None:
            show_score = bool(subj_info["show_score"])
        elif bank_info and bank_info.get("show_score") is not None:
            show_score = bool(bank_info["show_score"])
        else:
            show_score = bool(session.get("show_results", 1))

        if subj_info and subj_info.get("show_explanation") is not None:
            show_explanation = bool(subj_info["show_explanation"])
        elif bank_info and bank_info.get("show_explanation") is not None:
            show_explanation = bool(bank_info["show_explanation"])
        else:
            show_explanation = False

        if session["status"] == "submitted":
            return {
                "success": True,
                "message": "Ujian sudah berhasil dikumpulkan sebelumnya.",
                "score": session["score"] if show_score else None,
                "show_score": show_score,
                "show_explanation": show_explanation,
            }

        cursor.execute("SELECT id, question_id, student_answer FROM cbt_student_answers WHERE session_id = %s", (req.session_id,))
        student_answers = cursor.fetchall()

        total_correct = 0
        total_earned_points = 0.0
        total_max_points = sum(q["points"] for q in questions.values()) or 1.0

        grade_updates = []
        for ans in student_answers:
            q_id = ans["question_id"]
            q_info = questions.get(q_id)
            if q_info:
                is_correct = 1 if (ans["student_answer"] or "").strip().upper() == q_info["correct"] else 0
                points = float(q_info["points"]) if is_correct else 0.0
                if is_correct:
                    total_correct += 1
                    total_earned_points += points
                grade_updates.append((ans["id"], is_correct, points))

        # 1x Batch UPDATE untuk seluruh jawaban siswa (menggantikan N+1 UPDATE loop)
        if grade_updates:
            execute_values(
                cursor._cur,
                """
                UPDATE cbt_student_answers AS a
                SET is_correct = v.is_correct,
                    points_earned = v.points_earned
                FROM (VALUES %s) AS v(id, is_correct, points_earned)
                WHERE a.id = v.id
                """,
                grade_updates,
                template="(%s::int, %s::int, %s::double precision)",
            )

        final_score = round((total_earned_points / total_max_points) * 100, 2)

        cursor.execute("""
            UPDATE cbt_exam_sessions
            SET status = 'submitted',
                score = %s,
                total_correct = %s,
                total_answered = %s,
                submitted_at = CURRENT_TIMESTAMP
            WHERE id = %s
        """, (final_score, total_correct, len(student_answers), req.session_id))

        review_questions = []
        if show_explanation and bank_id:
            cursor.execute("""
                SELECT q.id, q.question_number, q.question_type, q.content, q.explanation, q.correct_answer, q.options,
                       sa.student_answer, sa.is_correct
                FROM cbt_questions q
                LEFT JOIN cbt_student_answers sa ON sa.question_id = q.id AND sa.session_id = %s
                WHERE q.bank_id = %s
                ORDER BY q.question_number ASC
            """, (req.session_id, bank_id))
            for r_row in cursor.fetchall():
                rq = dict(r_row)
                try:
                    rq["options"] = json.loads(rq["options"])
                except Exception:
                    rq["options"] = []
                rq["question_text"] = rq.get("content") or ""
                review_questions.append(rq)

        db.commit()
    finally:
        db.close()

    return {
        "success": True,
        "message": "Ujian berhasil dikumpulkan!",
        "score": final_score if show_score else None,
        "total_correct": total_correct if show_score else None,
        "total_questions": len(questions),
        "show_explanation": show_explanation,
        "review_questions": review_questions
    }
