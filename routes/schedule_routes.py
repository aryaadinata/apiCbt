import csv
import io
import random
import re
from datetime import date, datetime, timedelta
from typing import List, Optional
from fastapi import APIRouter, HTTPException, Depends, UploadFile, File, Form
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from database import get_db
from auth import get_current_user, require_admin

def clean_academic_titles(name: str) -> str:
    if not name:
        return ""
    prefixes = [r'^\s*dr\.\s*', r'^\s*drs\.\s*', r'^\s*dra\.\s*', r'^\s*prof\.\s*', r'^\s*ir\.\s*', r'^\s*h\.\s*', r'^\s*hj\.\s*']
    res = name.strip()
    for p in prefixes:
        res = re.sub(p, '', res, flags=re.IGNORECASE)
    res = re.sub(r',.*$', '', res)
    res = re.sub(r'\s+s\.pd\b.*$', '', res, flags=re.IGNORECASE)
    res = re.sub(r'\s+m\.pd\b.*$', '', res, flags=re.IGNORECASE)
    res = re.sub(r'\s+s\.sn\b.*$', '', res, flags=re.IGNORECASE)
    res = re.sub(r'\s+s\.si\b.*$', '', res, flags=re.IGNORECASE)
    res = re.sub(r'\s+m\.kom\b.*$', '', res, flags=re.IGNORECASE)
    res = re.sub(r'\s+s\.kom\b.*$', '', res, flags=re.IGNORECASE)
    res = re.sub(r'\s+s\.e\b.*$', '', res, flags=re.IGNORECASE)
    res = re.sub(r'\s+m\.m\b.*$', '', res, flags=re.IGNORECASE)
    res = re.sub(r'\s+s\.t\b.*$', '', res, flags=re.IGNORECASE)
    res = re.sub(r'\s+m\.t\b.*$', '', res, flags=re.IGNORECASE)
    return res.strip(' ,.')

def is_name_match(query_name: str, candidate_name: str) -> bool:
    if not query_name or not candidate_name:
        return False
    q = query_name.strip().lower()
    cand = candidate_name.strip().lower()
    return q == cand or q in cand or cand in q

def get_teacher_matched_names(current_user: dict, cursor) -> list[str]:
    names = set()
    raw_name = (current_user.get("name") or "").strip()
    if raw_name:
        names.add(raw_name)
        c_name = clean_academic_titles(raw_name)
        if c_name:
            names.add(c_name)
    nip = (current_user.get("nip") or "").strip()
    username = (current_user.get("username") or "").strip()
    teacher_id = current_user.get("teacher_id") or current_user.get("id")
    try:
        cursor.execute("""
            SELECT id, name, nip, email FROM cbt_synced_teachers 
            WHERE (nip IS NOT NULL AND nip != '' AND (nip = %s OR nip = %s)) 
               OR (CAST(id AS TEXT) = %s) 
               OR LOWER(TRIM(name)) = LOWER(TRIM(%s)) 
               OR LOWER(TRIM(%s)) LIKE CONCAT('%%', LOWER(TRIM(name)), '%%') 
               OR LOWER(TRIM(name)) LIKE CONCAT('%%', LOWER(TRIM(%s)), '%%') 
            ORDER BY CASE WHEN nip = %s THEN 1 WHEN LOWER(TRIM(name)) = LOWER(TRIM(%s)) THEN 2 ELSE 3 END 
            LIMIT 1
        """, (nip, username, str(teacher_id) if teacher_id else '-1', raw_name, raw_name, raw_name, nip, raw_name))
        row_t = cursor.fetchone()
        if row_t:
            t_name = (row_t["name"] if isinstance(row_t, dict) else row_t[1] or "").strip()
            if t_name:
                names.add(t_name)
                c2 = clean_academic_titles(t_name)
                if c2:
                    names.add(c2)
    except Exception as e_match:
        print("[MATCH] Error resolving synced teacher:", e_match)

    return [n for n in names if len(n) >= 2]

router = APIRouter(prefix="/api/cbt/schedule", tags=["Schedule & Allocation"])

class RoomRequest(BaseModel):
    name: str
    capacity: int = 36
    location: Optional[str] = None

class UpdateRoomRequest(BaseModel):
    name: str
    capacity: int = 36
    location: Optional[str] = None

class AllocateStudentsRequest(BaseModel):
    student_ids: List[int]
    session_name: Optional[str] = "Sesi 1"

class AllocateClassRequest(BaseModel):
    class_name: str
    session_name: Optional[str] = "Sesi 1"
    only_unallocated: bool = True

class SessionRequest(BaseModel):
    session_name: str
    start_time: str # "07:30"
    end_time: str   # "09:30"

class SupervisorAssignmentRequest(BaseModel):
    id: Optional[int] = None
    exam_id: Optional[int] = None
    exam_date: str
    room_name: str
    session_name: str
    supervisor1_name: Optional[str] = None
    supervisor2_name: Optional[str] = None
    supervisor3_name: Optional[str] = None
    proctor_name: Optional[str] = None
    notes: Optional[str] = None

class BackupSupervisorRequest(BaseModel):
    id: Optional[int] = None
    exam_id: Optional[int] = None
    exam_date: str
    session_name: str
    teacher_name: str
    order_num: int = 1
    notes: Optional[str] = None

class SupervisorExclusionItem(BaseModel):
    teacher_name: str
    rule_type: str = "date"  # "date" | "day"
    exam_date: Optional[str] = None
    day_of_week: Optional[str] = None
    session_name: str = "ALL"  # "ALL" atau nama sesi spesifik
    reason: Optional[str] = None

class SupervisorExclusionCreateRequest(SupervisorExclusionItem):
    exam_id: Optional[int] = None

class AutoAssignSupervisorsRequest(BaseModel):
    exam_id: Optional[int] = None
    exam_dates: Optional[List[str]] = None
    supervisors_per_room: int = 2 # 1, 2, or 3
    backup_count_per_session: int = 1 # 0, 1, 2, or 3
    assign_proctors: bool = True
    selected_teachers: Optional[List[str]] = None
    proctors_pool: Optional[List[str]] = None
    replace_existing: bool = True
    exclusions: Optional[List[SupervisorExclusionItem]] = None
    use_saved_exclusions: bool = True
    adjust_by_participants: bool = True
    single_supervisor_max_participants: int = 20

class SasMatrixRequest(BaseModel):
    exam_date: str
    day_name: str
    period_number: int = 1
    subject_name: str
    grade: int = 10
    bank_id: Optional[int] = None
    duration_minutes: int = 90
    start_time: str = "07:30"
    end_time: str = "09:00"

class ToggleSupervisorRequest(BaseModel):
    exam_id: Optional[int] = None
    teacher_id: int
    is_supervisor: bool

class BatchSupervisorsRequest(BaseModel):
    exam_id: Optional[int] = None
    teacher_ids: Optional[List[int]] = None
    action: str = "set_selected" # "set_selected" | "set_all" | "clear_all"


_ID_WEEKDAYS = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")
_ID_WEEKDAY_MAP = {
    "senin": "Senin", "monday": "Senin", "mon": "Senin",
    "selasa": "Selasa", "tuesday": "Selasa", "tue": "Selasa",
    "rabu": "Rabu", "wednesday": "Rabu", "wed": "Rabu",
    "kamis": "Kamis", "thursday": "Kamis", "thu": "Kamis",
    "jumat": "Jumat", "jum'at": "Jumat", "friday": "Jumat", "fri": "Jumat",
    "sabtu": "Sabtu", "saturday": "Sabtu", "sat": "Sabtu",
    "minggu": "Minggu", "ahad": "Minggu", "sunday": "Minggu", "sun": "Minggu",
}


def _date_to_id_weekday(date_str: str) -> str:
    try:
        d = datetime.strptime(str(date_str)[:10], "%Y-%m-%d").date()
        return _ID_WEEKDAYS[d.weekday()]
    except Exception:
        return ""


def _norm_id_weekday(val: Optional[str]) -> str:
    if not val:
        return ""
    return _ID_WEEKDAY_MAP.get(val.strip().lower(), "")


_NO_EXAM_PACKAGE_MSG = (
    "Belum ada Paket Ujian Sekolah (Aktif atau Draft) yang tersedia. "
    "Silakan buat paket ujian terlebih dahulu pada menu 'Ujian' sebelum menentukan pengawas atau mengatur jadwal pengawas."
)


def _list_manageable_exam_packages(cursor) -> list[dict]:
    """Mengambil daftar paket ujian sekolah (SAS) berstatus active/draft yang dapat diatur pengawas & jadwalnya."""
    cursor.execute("""
        SELECT id, title, exam_type, status, start_date, end_date, created_at
        FROM cbt_exams
        WHERE LOWER(COALESCE(exam_type, 'sas')) = 'sas'
          AND LOWER(COALESCE(status, 'draft')) IN ('active', 'draft')
        ORDER BY CASE LOWER(COALESCE(status, 'draft')) WHEN 'active' THEN 1 ELSE 2 END, id DESC
    """)
    return [dict(r) for r in cursor.fetchall()]


def _resolve_target_exam(cursor, exam_id: Optional[int], require_manageable: bool = True) -> tuple[Optional[dict], list[dict]]:
    """
    Memilih paket ujian target:
    - Jika exam_id dikirim, validasi keberadaannya di cbt_exams.
    - Jika exam_id tidak dikirim, otomatis pilih paket active/draft terbaru (atau None jika belum ada).
    """
    packages = _list_manageable_exam_packages(cursor)
    if exam_id is not None:
        cursor.execute(
            "SELECT id, title, exam_type, status, start_date, end_date, created_at FROM cbt_exams WHERE id = %s",
            (exam_id,),
        )
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Paket ujian tidak ditemukan.")
        exam = dict(row)
        if require_manageable:
            if (exam.get("exam_type") or "sas").lower() != "sas":
                raise HTTPException(
                    status_code=400,
                    detail="Penetapan dan penjadwalan pengawas hanya berlaku untuk Paket Ujian Sekolah (SAS)."
                )
            if (exam.get("status") or "").lower() not in ("active", "draft"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Paket ujian '{exam['title']}' sudah berstatus selesai/arsip dan tidak dapat diubah jadwal pengawasnya."
                )
        return exam, packages
    return (packages[0] if packages else None), packages


def _require_target_exam(cursor, exam_id: Optional[int]) -> dict:
    exam, _ = _resolve_target_exam(cursor, exam_id, require_manageable=True)
    if not exam:
        raise HTTPException(status_code=400, detail=_NO_EXAM_PACKAGE_MSG)
    return exam


def _get_exam_available_dates(cursor, exam: dict) -> list[str]:
    """Mengambil daftar tanggal ujian khusus milik paket ujian ini (mapel, jadwal pengawas, dan rentang start..end)."""
    eid = exam["id"]
    cursor.execute("""
        SELECT DISTINCT exam_date FROM (
            SELECT exam_date FROM cbt_exam_subjects WHERE exam_id = %s AND exam_date IS NOT NULL AND exam_date != ''
            UNION
            SELECT exam_date FROM cbt_supervisor_assignments WHERE exam_id = %s AND exam_date IS NOT NULL AND exam_date != ''
            UNION
            SELECT exam_date FROM cbt_backup_supervisors WHERE exam_id = %s AND exam_date IS NOT NULL AND exam_date != ''
        ) AS sub
        ORDER BY exam_date ASC
    """, (eid, eid, eid))
    dates = {str(r[0])[:10] for r in cursor.fetchall() if r[0]}
    s_raw = _parse_import_date(exam.get("start_date"))
    e_raw = _parse_import_date(exam.get("end_date"))
    if s_raw and e_raw:
        try:
            sd = datetime.strptime(s_raw, "%Y-%m-%d").date()
            ed = datetime.strptime(e_raw, "%Y-%m-%d").date()
            if sd <= ed and (ed - sd).days <= 31:
                cur_d = sd
                while cur_d <= ed:
                    dates.add(cur_d.strftime("%Y-%m-%d"))
                    cur_d += timedelta(days=1)
        except Exception:
            pass
    elif s_raw:
        dates.add(s_raw)
    return sorted(dates)

@router.get("/overview")
def get_schedule_overview(current_user: dict = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()

    cursor.execute("SELECT COUNT(*) FROM cbt_rooms")
    total_rooms = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM cbt_sessions")
    total_sessions = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM cbt_synced_students")
    total_students = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM cbt_student_allocations")
    total_allocated = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM cbt_supervisor_assignments")
    total_assignments = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM cbt_sas_schedules")
    total_matrix = cursor.fetchone()[0]

    db.close()

    return {
        "success": True,
        "total_rooms": total_rooms,
        "total_sessions": total_sessions,
        "total_students": total_students,
        "total_allocated": total_allocated,
        "total_unallocated": max(0, total_students - total_allocated),
        "total_assignments": total_assignments,
        "total_matrix": total_matrix
    }

# -------------------------------------------------------------
# 1. MASTER RUANGAN & ALOKASI SISWA PER RUANGAN
# -------------------------------------------------------------
@router.get("/rooms")
def list_rooms(current_user: dict = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("""
        SELECT r.*,
               COUNT(a.id) as allocated_count,
               STRING_AGG(DISTINCT a.class_name, ',') as allocated_classes_str
        FROM cbt_rooms r
        LEFT JOIN cbt_student_allocations a ON (a.room_id = r.id OR a.room_name = r.name)
        GROUP BY r.id
        ORDER BY r.name ASC
    """)
    rooms = []
    for row in cursor.fetchall():
        item = dict(row)
        classes_str = item.pop("allocated_classes_str", None)
        item["allocated_classes"] = [c.strip() for c in classes_str.split(",") if c.strip()] if classes_str else []
        item["remaining_seats"] = max(0, item["capacity"] - item["allocated_count"])
        item["is_full"] = item["allocated_count"] >= item["capacity"]
        rooms.append(item)
    db.close()
    return {"success": True, "rooms": rooms}

@router.post("/rooms")
def create_room(req: RoomRequest, current_user: dict = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()
    try:
        cursor.execute("INSERT INTO cbt_rooms (name, capacity, location) VALUES (%s, %s, %s) RETURNING id",
                       (req.name.strip(), req.capacity, req.location))
        room_id = cursor.fetchone()[0]
        db.commit()
        db.close()
        return {"success": True, "message": f"Ruangan '{req.name}' berhasil ditambahkan.", "room_id": room_id}
    except Exception as e:
        db.close()
        raise HTTPException(status_code=400, detail=f"Gagal menambahkan ruangan: {str(e)}")

@router.put("/rooms/{room_id}")
def update_room(room_id: int, req: UpdateRoomRequest, current_user: dict = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("SELECT * FROM cbt_rooms WHERE id = ?", (room_id,))
    old_room = cursor.fetchone()
    if not old_room:
        db.close()
        raise HTTPException(status_code=404, detail="Ruangan tidak ditemukan.")
    
    old_name = old_room["name"]
    new_name = req.name.strip()

    cursor.execute("""
        UPDATE cbt_rooms
        SET name = ?, capacity = ?, location = ?
        WHERE id = ?
    """, (new_name, req.capacity, req.location, room_id))

    # Sinkronkan room_name di tabel alokasi siswa jika nama berubah
    if old_name != new_name:
        cursor.execute("""
            UPDATE cbt_student_allocations
            SET room_name = ?
            WHERE room_id = ? OR room_name = ?
        """, (new_name, room_id, old_name))

    db.commit()
    db.close()
    return {"success": True, "message": f"Ruangan '{new_name}' berhasil diperbarui!"}

@router.delete("/rooms/{room_id}")
def delete_room(room_id: int, current_user: dict = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("SELECT name FROM cbt_rooms WHERE id = ?", (room_id,))
    row = cursor.fetchone()
    if not row:
        db.close()
        raise HTTPException(status_code=404, detail="Ruangan tidak ditemukan.")
    
    room_name = row[0]
    # Hapus alokasi siswa di ruangan ini
    cursor.execute("DELETE FROM cbt_student_allocations WHERE room_id = ? OR room_name = ?", (room_id, room_name))
    cursor.execute("DELETE FROM cbt_rooms WHERE id = ?", (room_id,))
    db.commit()
    db.close()
    return {"success": True, "message": f"Ruangan '{room_name}' dan data alokasi siswanya berhasil dihapus."}

@router.get("/rooms/{room_id}/students")
def get_room_students(room_id: int, current_user: dict = Depends(get_current_user)):
    """Mengambil daftar siswa yang dialokasikan di ruangan tertentu"""
    db = get_db()
    cursor = db.cursor()
    cursor.execute("SELECT * FROM cbt_rooms WHERE id = ?", (room_id,))
    room = cursor.fetchone()
    if not room:
        db.close()
        raise HTTPException(status_code=404, detail="Ruangan tidak ditemukan.")
    
    room_dict = dict(room)
    cursor.execute("""
        SELECT a.*, s.nis, s.gender, s.photo, s.nik, s.exam_password
        FROM cbt_student_allocations a
        LEFT JOIN cbt_synced_students s ON a.student_id = s.id
        WHERE a.room_id = ? OR a.room_name = ?
        ORDER BY a.seat_number ASC, a.student_name ASC
    """, (room_id, room_dict["name"]))
    
    students = [dict(r) for r in cursor.fetchall()]
    db.close()

    return {
        "success": True,
        "room": room_dict,
        "total_students": len(students),
        "capacity": room_dict["capacity"],
        "remaining_seats": max(0, room_dict["capacity"] - len(students)),
        "students": students
    }

@router.post("/rooms/{room_id}/allocate-students")
def allocate_students_to_room(room_id: int, req: AllocateStudentsRequest, current_user: dict = Depends(get_current_user)):
    """Menambahkan beberapa siswa pilihan secara spesifik ke ruangan ini"""
    db = get_db()
    cursor = db.cursor()
    cursor.execute("SELECT * FROM cbt_rooms WHERE id = ?", (room_id,))
    room = cursor.fetchone()
    if not room:
        db.close()
        raise HTTPException(status_code=404, detail="Ruangan tidak ditemukan.")
    
    room_dict = dict(room)
    capacity = room_dict["capacity"]

    # Ambil nomor kursi yang sudah terpakai
    cursor.execute("SELECT seat_number, student_id FROM cbt_student_allocations WHERE room_id = ? OR room_name = ?", (room_id, room_dict["name"]))
    existing = cursor.fetchall()
    existing_student_ids = {r[1] for r in existing}
    used_seats = {r[0] for r in existing if r[0]}

    available_seats = [s for s in range(1, capacity + 1) if s not in used_seats]
    if not available_seats:
        db.close()
        raise HTTPException(status_code=400, detail=f"Ruangan '{room_dict['name']}' sudah penuh (Kapasitas: {capacity} siswa).")

    added = 0
    session_name = req.session_name or "Sesi 1"

    for sid in req.student_ids:
        if sid in existing_student_ids:
            continue
        if not available_seats:
            break
        
        cursor.execute("SELECT id, name, class_name, nisn FROM cbt_synced_students WHERE id = ?", (sid,))
        stu = cursor.fetchone()
        if not stu:
            continue
        
        next_seat = available_seats.pop(0)
        # Hapus jika siswa sebelumnya ada di ruangan lain
        cursor.execute("DELETE FROM cbt_student_allocations WHERE student_id = ?", (sid,))
        
        cursor.execute("""
            INSERT INTO cbt_student_allocations 
            (room_id, room_name, student_id, student_name, class_name, nisn, session_name, seat_number)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (room_id, room_dict["name"], stu[0], stu[1], stu[2], stu[3], session_name, next_seat))
        added += 1

    db.commit()
    db.close()

    return {
        "success": True,
        "message": f"Berhasil menambahkan {added} siswa ke ruangan '{room_dict['name']}'!",
        "added_count": added
    }

@router.post("/rooms/{room_id}/allocate-class")
def allocate_class_to_room(room_id: int, req: AllocateClassRequest, current_user: dict = Depends(get_current_user)):
    """Memasukkan seluruh siswa dari satu kelas tertentu ke ruangan ini (hingga kapasitas penuh)"""
    db = get_db()
    cursor = db.cursor()
    cursor.execute("SELECT * FROM cbt_rooms WHERE id = ?", (room_id,))
    room = cursor.fetchone()
    if not room:
        db.close()
        raise HTTPException(status_code=404, detail="Ruangan tidak ditemukan.")
    
    room_dict = dict(room)
    capacity = room_dict["capacity"]

    cursor.execute("SELECT seat_number FROM cbt_student_allocations WHERE room_id = ? OR room_name = ?", (room_id, room_dict["name"]))
    used_seats = {r[0] for r in cursor.fetchall() if r[0]}
    available_seats = [s for s in range(1, capacity + 1) if s not in used_seats]

    if not available_seats:
        db.close()
        raise HTTPException(status_code=400, detail=f"Ruangan '{room_dict['name']}' sudah penuh.")

    if req.only_unallocated:
        cursor.execute("""
            SELECT s.id, s.name, s.class_name, s.nisn
            FROM cbt_synced_students s
            LEFT JOIN cbt_student_allocations a ON s.id = a.student_id
            WHERE TRIM(s.class_name) = TRIM(?) AND a.id IS NULL
            ORDER BY s.name ASC
        """, (req.class_name,))
    else:
        cursor.execute("""
            SELECT s.id, s.name, s.class_name, s.nisn
            FROM cbt_synced_students s
            WHERE TRIM(s.class_name) = TRIM(?)
            ORDER BY s.name ASC
        """, (req.class_name,))
    
    class_students = cursor.fetchall()
    if not class_students:
        db.close()
        raise HTTPException(status_code=400, detail=f"Tidak ada siswa yang tersedia di kelas '{req.class_name}'.")

    added = 0
    session_name = req.session_name or "Sesi 1"

    for stu in class_students:
        if not available_seats:
            break
        next_seat = available_seats.pop(0)
        cursor.execute("DELETE FROM cbt_student_allocations WHERE student_id = ?", (stu[0],))
        cursor.execute("""
            INSERT INTO cbt_student_allocations 
            (room_id, room_name, student_id, student_name, class_name, nisn, session_name, seat_number)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (room_id, room_dict["name"], stu[0], stu[1], stu[2], stu[3], session_name, next_seat))
        added += 1

    db.commit()
    db.close()

    return {
        "success": True,
        "message": f"Berhasil memasukkan {added} siswa kelas '{req.class_name}' ke ruangan '{room_dict['name']}'!",
        "added_count": added
    }

@router.delete("/rooms/{room_id}/students/{allocation_id}")
def remove_student_from_room(room_id: int, allocation_id: int, current_user: dict = Depends(get_current_user)):
    """Mengeluarkan satu siswa dari ruangan ujian"""
    db = get_db()
    cursor = db.cursor()
    cursor.execute("DELETE FROM cbt_student_allocations WHERE id = ? AND (room_id = ? OR room_name = (SELECT name FROM cbt_rooms WHERE id = ?))", (allocation_id, room_id, room_id))
    db.commit()
    db.close()
    return {"success": True, "message": "Siswa berhasil dikeluarkan dari ruangan."}

@router.delete("/rooms/{room_id}/clear-students")
def clear_room_students(room_id: int, current_user: dict = Depends(get_current_user)):
    """Mengosongkan seluruh siswa dari ruangan ujian terpilih"""
    db = get_db()
    cursor = db.cursor()
    cursor.execute("DELETE FROM cbt_student_allocations WHERE room_id = ? OR room_name = (SELECT name FROM cbt_rooms WHERE id = ?)", (room_id, room_id))
    db.commit()
    db.close()
    return {"success": True, "message": "Seluruh alokasi siswa pada ruangan ini berhasil dikosongkan."}

@router.get("/available-students")
def get_available_students(
    class_name: Optional[str] = None,
    unallocated_only: bool = False,
    current_user: dict = Depends(get_current_user)
):
    """Mengambil daftar siswa beserta informasi alokasi ruangannya untuk kebutuhan plotting"""
    db = get_db()
    cursor = db.cursor()

    query = """
        SELECT s.id, s.name, s.class_name, s.nisn, s.nis, s.gender,
               a.id as allocation_id, a.room_id, a.room_name, a.seat_number, a.session_name
        FROM cbt_synced_students s
        LEFT JOIN cbt_student_allocations a ON s.id = a.student_id
        WHERE 1=1
    """
    params = []

    if class_name and class_name != "all":
        query += " AND TRIM(s.class_name) = TRIM(?)"
        params.append(class_name)

    if unallocated_only:
        query += " AND a.id IS NULL"

    query += " ORDER BY s.class_name ASC, s.name ASC"
    cursor.execute(query, tuple(params))
    students = [dict(r) for r in cursor.fetchall()]

    # Ambil juga ringkasan seluruh kelas resmi (prioritaskan yang memiliki siswa)
    cursor.execute("""
        SELECT 
            COALESCE(c.name, s.class_name) as class_name,
            MIN(COALESCE(c.grade, s.grade, 10)) as grade,
            COUNT(DISTINCT s.id) as total_students,
            COUNT(DISTINCT a.id) as allocated_count
        FROM cbt_synced_classes c
        LEFT JOIN cbt_synced_students s ON (TRIM(s.class_name) = TRIM(c.name))
        LEFT JOIN cbt_student_allocations a ON s.id = a.student_id
        WHERE COALESCE(c.name, s.class_name) IS NOT NULL 
          AND COALESCE(c.name, s.class_name) != '' 
          AND COALESCE(c.name, s.class_name) != '-'
        GROUP BY COALESCE(c.name, s.class_name)
        ORDER BY 
            CASE WHEN COUNT(DISTINCT s.id) > 0 THEN 0 ELSE 1 END,
            MIN(COALESCE(c.grade, s.grade, 10)) ASC, 
            COALESCE(c.name, s.class_name) ASC
    """)
    classes = [dict(r) for r in cursor.fetchall()]

    db.close()
    return {
        "success": True,
        "total": len(students),
        "students": students,
        "classes": classes
    }

# -------------------------------------------------------------
# 2. MASTER SESI UJIAN
# -------------------------------------------------------------
@router.get("/sessions")
def list_sessions(current_user: dict = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("SELECT * FROM cbt_sessions ORDER BY start_time ASC")
    sessions = [dict(row) for row in cursor.fetchall()]
    db.close()
    return {"success": True, "sessions": sessions}

@router.post("/sessions")
def create_session(req: SessionRequest, current_user: dict = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()
    try:
        cursor.execute("INSERT INTO cbt_sessions (session_name, start_time, end_time) VALUES (%s, %s, %s) RETURNING id",
                       (req.session_name.strip(), req.start_time.strip(), req.end_time.strip()))
        s_id = cursor.fetchone()[0]
        db.commit()
        db.close()
        return {"success": True, "message": f"Sesi '{req.session_name}' berhasil ditambahkan.", "session_id": s_id}
    except Exception as e:
        db.close()
        raise HTTPException(status_code=400, detail=f"Gagal menambahkan sesi: {str(e)}")

@router.delete("/sessions/{session_id}")
def delete_session(session_id: int, current_user: dict = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("DELETE FROM cbt_sessions WHERE id = ?", (session_id,))
    db.commit()
    db.close()
    return {"success": True, "message": "Sesi berhasil dihapus."}

# -------------------------------------------------------------
# 3. PLOTTING & ALOKASI SISWA KE RUANG & SESI
# -------------------------------------------------------------
@router.get("/allocations")
def list_allocations(
    class_name: Optional[str] = None,
    room_name: Optional[str] = None,
    session_name: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    db = get_db()
    cursor = db.cursor()

    query = """
        SELECT a.*, s.nis, s.gender, s.photo, s.nik, s.exam_password
        FROM cbt_student_allocations a
        LEFT JOIN cbt_synced_students s ON a.student_id = s.id
        WHERE 1=1
    """
    params = []

    if class_name and class_name != "all":
        query += " AND a.class_name = ?"
        params.append(class_name)
    if room_name and room_name != "all":
        query += " AND a.room_name = ?"
        params.append(room_name)
    if session_name and session_name != "all":
        query += " AND a.session_name = ?"
        params.append(session_name)

    query += " ORDER BY a.room_name ASC, a.session_name ASC, a.seat_number ASC"
    cursor.execute(query, tuple(params))
    allocations = [dict(row) for row in cursor.fetchall()]
    db.close()

    return {"success": True, "total": len(allocations), "allocations": allocations}

@router.post("/auto-allocate")
def auto_allocate_students(current_user: dict = Depends(get_current_user)):
    """
    GENERATE PLOTTING OTOMATIS:
    Membagi seluruh siswa dari database SIAK secara berurutan ke dalam:
    1. Ruangan-ruangan yang tersedia (berdasarkan kapasitas kursi/PC)
    2. Sesi 1, Sesi 2, Sesi 3 jika kapasitas lab lebih kecil dari total siswa
    3. Nomor Meja (01, 02, 03... per ruangan)
    """
    db = get_db()
    cursor = db.cursor()

    # Ambil seluruh siswa aktif terurut per kelas dan nama
    cursor.execute("""
        SELECT id, name, class_name, nisn
        FROM cbt_synced_students
        ORDER BY class_name ASC, name ASC
    """)
    students = [dict(row) for row in cursor.fetchall()]

    if not students:
        db.close()
        raise HTTPException(status_code=400, detail="Belum ada data siswa. Silakan lakukan 'Sinkron Data SIAK' terlebih dahulu.")

    # Ambil ruangan dan sesi yang tersedia
    cursor.execute("SELECT * FROM cbt_rooms ORDER BY name ASC")
    rooms = [dict(row) for row in cursor.fetchall()]

    cursor.execute("SELECT * FROM cbt_sessions ORDER BY start_time ASC")
    sessions = [dict(row) for row in cursor.fetchall()]

    if not rooms:
        # Fallback default room
        rooms = [{"name": "Lab Komputer 1", "capacity": 36}]
    if not sessions:
        # Fallback default session
        sessions = [{"session_name": "Sesi 1"}]

    # Bersihkan alokasi lama
    cursor.execute("DELETE FROM cbt_student_allocations")

    allocated_count = 0
    student_idx = 0
    total_students = len(students)

    # Distribusi: Loop Sesi -> Loop Ruangan -> Isi sampai kapasitas -> Nomor Meja
    for sess in sessions:
        s_name = sess["session_name"]
        for rm in rooms:
            r_name = rm["name"]
            capacity = rm.get("capacity") or 36

            for seat in range(1, capacity + 1):
                if student_idx >= total_students:
                    break

                stu = students[student_idx]
                cursor.execute("""
                    INSERT INTO cbt_student_allocations 
                    (student_id, student_name, class_name, nisn, room_name, session_name, seat_number)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (stu["id"], stu["name"], stu["class_name"], stu["nisn"], r_name, s_name, seat))

                allocated_count += 1
                student_idx += 1

            if student_idx >= total_students:
                break
        if student_idx >= total_students:
            break

    db.commit()
    db.close()

    return {
        "success": True,
        "message": f"Berhasil membagi {allocated_count} siswa ke dalam {len(rooms)} ruangan dan {len(sessions)} sesi secara otomatis!",
        "allocated_count": allocated_count,
        "remaining_unallocated": max(0, total_students - allocated_count)
    }


# -------------------------------------------------------------
# 3b. PORTAL JADWAL JAGA SAYA (KHUSUS ROLE GURU - READ-ONLY)
# -------------------------------------------------------------
@router.get("/my-schedule")
def get_my_schedule(
    teacher_name: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Mengambil data jadwal tugas mengawas khusus guru yang sedang login (Read-Only).
    Admin atau staff dapat melihat jadwal guru mana pun dengan mengirim param `teacher_name`.
    """
    db = get_db()
    cursor = db.cursor()

    role = (current_user.get("role") or "").lower()
    is_admin = role in ("admin", "superadmin", "administrator", "staff")

    # Cek apakah ada ujian SAS yang sedang aktif
    cursor.execute("SELECT COUNT(*) FROM cbt_exams WHERE exam_type = 'sas' AND status = 'active'")
    row_active_sas = cursor.fetchone()
    active_sas_count = row_active_sas[0] if row_active_sas else 0
    is_exam_completed = (active_sas_count == 0)

    # Tentukan nama guru target & nama-nama padanan (dengan/tanpa gelar, NIP)
    target_name = (current_user.get("name") or "").strip()
    matched_names = get_teacher_matched_names(current_user, cursor)
    if teacher_name and teacher_name.strip():
        if is_admin or teacher_name.strip().lower() == target_name.lower():
            target_name = teacher_name.strip()
            matched_names.append(target_name)
            t_clean = clean_academic_titles(target_name)
            if t_clean:
                matched_names.append(t_clean)
    matched_names = list(set([n for n in matched_names if len(n) >= 2]))
    official_name = matched_names[0] if matched_names else target_name

    norm_name = target_name.lower()
    teacher_profile = {
        "id": current_user.get("teacher_id") or current_user.get("id"),
        "name": official_name,
        "nip": current_user.get("nip") or "-",
        "email": current_user.get("email") or "-",
    }

    # 2. Cek apakah guru terdaftar di cbt_selected_supervisors pada paket ujian yang sedang AKTIF
    sel_checks = []
    sel_params = []
    for n in matched_names:
        sel_checks.append("""
            (s.teacher_name IS NOT NULL AND TRIM(s.teacher_name) != '' AND (
                LOWER(TRIM(s.teacher_name)) = LOWER(TRIM(%s))
                OR LOWER(TRIM(%s)) LIKE CONCAT('%%', LOWER(TRIM(s.teacher_name)), '%%')
                OR LOWER(TRIM(s.teacher_name)) LIKE CONCAT('%%', LOWER(TRIM(%s)), '%%')
            ))
        """)
        sel_params.extend([n, n, n])
    where_sel = " OR ".join(sel_checks) if sel_checks else "1=0"
    cursor.execute(f"""
        SELECT s.is_active, s.nip, s.email
        FROM cbt_selected_supervisors s
        JOIN cbt_exams e ON s.exam_id = e.id
        WHERE LOWER(COALESCE(e.status, '')) = 'active'
          AND ({where_sel})
        LIMIT 1
    """, tuple(sel_params))
    row_sel = cursor.fetchone()
    is_selected = bool(row_sel and (row_sel["is_active"] if isinstance(row_sel, dict) else row_sel[0]) == 1)

    # 3. Master Ruang & Master Sesi
    cursor.execute("SELECT id, name, capacity, location FROM cbt_rooms")
    rooms_map = {r["name"]: dict(r) for r in cursor.fetchall()}

    cursor.execute("SELECT id, session_name, start_time, end_time FROM cbt_sessions")
    sessions_map = {s["session_name"]: dict(s) for s in cursor.fetchall()}

    # 4. Ambil jadwal penugasan ruang pada paket ujian AKTIF
    col_checks = []
    col_params = []
    for n in matched_names:
        for col in ["supervisor1_name", "supervisor2_name", "supervisor3_name", "proctor_name"]:
            col_checks.append(f"""
                (a.{col} IS NOT NULL AND TRIM(a.{col}) != '' AND (
                    LOWER(TRIM(a.{col})) = LOWER(TRIM(%s))
                    OR LOWER(TRIM(%s)) LIKE CONCAT('%%', LOWER(TRIM(a.{col})), '%%')
                    OR LOWER(TRIM(a.{col})) LIKE CONCAT('%%', LOWER(TRIM(%s)), '%%')
                ))
            """)
            col_params.extend([n, n, n])
    where_assign = " OR ".join(col_checks) if col_checks else "1=0"
    cursor.execute(f"""
        SELECT a.id, a.exam_id, e.title AS exam_title, a.exam_date, a.room_name, a.session_name, 
               a.supervisor1_name, a.supervisor2_name, a.supervisor3_name, 
               a.proctor_name, a.notes, a.created_at
        FROM cbt_supervisor_assignments a
        JOIN cbt_exams e ON a.exam_id = e.id
        WHERE LOWER(COALESCE(e.status, '')) = 'active'
          AND ({where_assign})
        ORDER BY a.exam_date ASC, a.session_name ASC, a.room_name ASC
    """, tuple(col_params))
    raw_assignments = [dict(r) for r in cursor.fetchall()]

    # 5. Ambil jadwal pengawas cadangan pada paket ujian AKTIF
    back_checks = []
    back_params = []
    for n in matched_names:
        back_checks.append("""
            (b.teacher_name IS NOT NULL AND TRIM(b.teacher_name) != '' AND (
                LOWER(TRIM(b.teacher_name)) = LOWER(TRIM(%s))
                OR LOWER(TRIM(%s)) LIKE CONCAT('%%', LOWER(TRIM(b.teacher_name)), '%%')
                OR LOWER(TRIM(b.teacher_name)) LIKE CONCAT('%%', LOWER(TRIM(%s)), '%%')
            ))
        """)
        back_params.extend([n, n, n])
    where_back = " OR ".join(back_checks) if back_checks else "1=0"
    cursor.execute(f"""
        SELECT b.id, b.exam_id, e.title AS exam_title, b.exam_date, b.session_name, b.teacher_name, b.order_num, b.notes, b.created_at
        FROM cbt_backup_supervisors b
        JOIN cbt_exams e ON b.exam_id = e.id
        WHERE LOWER(COALESCE(e.status, '')) = 'active'
          AND ({where_back})
        ORDER BY b.exam_date ASC, b.session_name ASC, b.order_num ASC
    """, tuple(back_params))
    raw_backups = [dict(r) for r in cursor.fetchall()]

    # 6. Ambil mapel ujian pada tanggal-tanggal tersebut
    distinct_dates = set([a["exam_date"] for a in raw_assignments if a.get("exam_date")] + [b["exam_date"] for b in raw_backups if b.get("exam_date")])
    date_subjects_map = {}
    if distinct_dates:
        placeholders = ", ".join(["%s"] * len(distinct_dates))
        cursor.execute(f"""
            SELECT DISTINCT id, exam_id, exam_date, subject_name, start_time, end_time, duration_minutes, session_status, session_started_at, session_ended_at
            FROM cbt_exam_subjects
            WHERE exam_date IN ({placeholders})
            ORDER BY exam_date ASC, start_time ASC
        """, tuple(distinct_dates))
        for row in cursor.fetchall():
            d = dict(row)
            ed = d["exam_date"]
            if ed not in date_subjects_map:
                date_subjects_map[ed] = []
            date_subjects_map[ed].append(d)

    # 7. Enrich room assignments
    enriched_room_assignments = []
    for a in raw_assignments:
        s1 = (a.get("supervisor1_name") or "").strip()
        s2 = (a.get("supervisor2_name") or "").strip()
        s3 = (a.get("supervisor3_name") or "").strip()
        pr = (a.get("proctor_name") or "").strip()

        # Tentukan posisi tugas
        role_label = "Pengawas Ruang"
        partners = []
        is_p1 = any(is_name_match(n, s1) for n in matched_names)
        is_p2 = any(is_name_match(n, s2) for n in matched_names)
        is_p3 = any(is_name_match(n, s3) for n in matched_names)
        is_pr = any(is_name_match(n, pr) for n in matched_names)
        if is_p1:
            role_label = "Pengawas 1 (Utama)"
            if s2 and s2 != "-": partners.append(s2)
            if s3 and s3 != "-": partners.append(s3)
        elif is_p2:
            role_label = "Pengawas 2"
            if s1 and s1 != "-": partners.append(s1)
            if s3 and s3 != "-": partners.append(s3)
        elif is_p3:
            role_label = "Pengawas 3"
            if s1 and s1 != "-": partners.append(s1)
            if s2 and s2 != "-": partners.append(s2)
        elif is_pr:
            role_label = "Proktor Ruangan"
            if s2 and s2 != "-": partners.append(s2)
            if s3 and s3 != "-": partners.append(s3)
        elif norm_name in s2.lower():
            role_label = "Pengawas 2"
            if s1 and s1 != "-": partners.append(s1)
            if s3 and s3 != "-": partners.append(s3)
        elif norm_name in s3.lower():
            role_label = "Pengawas 3"
            if s1 and s1 != "-": partners.append(s1)
            if s2 and s2 != "-": partners.append(s2)

        r_info = rooms_map.get(a.get("room_name"), {})
        s_info = sessions_map.get(a.get("session_name"), {})

        time_range = ""
        s_start = (s_info.get("start_time") or "").strip()
        s_end = (s_info.get("end_time") or "").strip()
        if s_start and s_end:
            time_range = f"{s_start} - {s_end}"

        # Cari mata pelajaran yang relevan dengan sesi ini
        all_day_subjects = date_subjects_map.get(a.get("exam_date"), [])
        matched_subjects = []
        for sub in all_day_subjects:
            sub_st = (sub.get("start_time") or "").strip()
            if s_start and sub_st:
                if sub_st == s_start:
                    matched_subjects.append(sub)
                elif s_end and s_start <= sub_st < s_end:
                    matched_subjects.append(sub)

        # Fallback jika tidak ada kecocokan jam persis
        if not matched_subjects and all_day_subjects:
            m = re.search(r'\d+', a.get("session_name") or "")
            if m:
                s_idx = int(m.group(0)) - 1
                if 0 <= s_idx < len(all_day_subjects):
                    matched_subjects = [all_day_subjects[s_idx]]
            if not matched_subjects:
                matched_subjects = all_day_subjects

        # Tentukan status sesi ujian berdasarkan cbt_exam_subjects yang diaktifkan Admin
        is_session_active = any((s.get("session_status") or "").lower() == "active" for s in matched_subjects)
        all_completed = len(matched_subjects) > 0 and all((s.get("session_status") or "").lower() == "completed" for s in matched_subjects)
        any_completed = any((s.get("session_status") or "").lower() == "completed" for s in matched_subjects)

        if is_session_active:
            duty_session_status = "active"
        elif all_completed:
            duty_session_status = "completed"
        elif any_completed:
            duty_session_status = "completed"
        else:
            duty_session_status = "idle"

        enriched_room_assignments.append({
            "id": a["id"],
            "type": "room",
            "exam_date": a.get("exam_date"),
            "session_name": a.get("session_name"),
            "session_time": time_range,
            "room_name": a.get("room_name"),
            "room_location": r_info.get("location") or "Gedung Sekolah",
            "room_capacity": r_info.get("capacity") or 36,
            "role_label": role_label,
            "partners": partners,
            "proctor_name": a.get("proctor_name"),
            "notes": a.get("notes"),
            "subjects": matched_subjects if matched_subjects else all_day_subjects,
            "all_day_subjects": all_day_subjects,
            "is_session_active": is_session_active,
            "session_status": duty_session_status,
            "can_start_proctoring": is_session_active or is_admin
        })

    # 8. Enrich backup assignments
    enriched_backup_assignments = []
    for b in raw_backups:
        s_info = sessions_map.get(b.get("session_name"), {})
        time_range = ""
        s_start = (s_info.get("start_time") or "").strip()
        s_end = (s_info.get("end_time") or "").strip()
        if s_start and s_end:
            time_range = f"{s_start} - {s_end}"

        all_day_subjects = date_subjects_map.get(b.get("exam_date"), [])
        matched_subjects = []
        for sub in all_day_subjects:
            sub_st = (sub.get("start_time") or "").strip()
            if s_start and sub_st:
                if sub_st == s_start:
                    matched_subjects.append(sub)
                elif s_end and s_start <= sub_st < s_end:
                    matched_subjects.append(sub)

        is_session_active = any((s.get("session_status") or "").lower() == "active" for s in matched_subjects)
        all_completed = len(matched_subjects) > 0 and all((s.get("session_status") or "").lower() == "completed" for s in matched_subjects)
        if is_session_active:
            duty_session_status = "active"
        elif all_completed:
            duty_session_status = "completed"
        else:
            duty_session_status = "idle"

        enriched_backup_assignments.append({
            "id": b["id"],
            "type": "backup",
            "exam_date": b.get("exam_date"),
            "session_name": b.get("session_name"),
            "session_time": time_range,
            "order_num": b.get("order_num", 1),
            "role_label": f"Pengawas Cadangan (Ke-{b.get('order_num', 1)})",
            "location": "Sekretariat Panitia Ujian / Ruang Piket",
            "notes": b.get("notes") or "Standby di Ruang Panitia CBT untuk menggantikan pengawas utama yang berhalangan",
            "subjects": matched_subjects if matched_subjects else all_day_subjects,
            "is_session_active": is_session_active,
            "session_status": duty_session_status
        })

    # 9. Profil Sekolah untuk Lembar Cetak
    cursor.execute("SELECT * FROM cbt_synced_school_profile LIMIT 1")
    sp = cursor.fetchone()
    school_profile = dict(sp) if sp else {
        "school_name": "SMA Negeri 1",
        "address": "Jl. Pendidikan No. 1",
        "headmaster_name": "Kepala Sekolah",
        "headmaster_nip": "-"
    }

    # 10. Daftar seluruh guru pengawas (untuk switcher admin jika admin membuka halaman ini)
    all_supervisors = []
    if is_admin:
        cursor.execute("""
            SELECT t.name, t.nip,
                   MAX(CASE WHEN LOWER(COALESCE(e.status, '')) = 'active' AND s.is_active = 1 THEN 1 ELSE 0 END) as is_supervisor
            FROM cbt_synced_teachers t
            LEFT JOIN cbt_selected_supervisors s ON LOWER(TRIM(t.name)) = LOWER(TRIM(s.teacher_name))
            LEFT JOIN cbt_exams e ON s.exam_id = e.id
            GROUP BY t.name, t.nip
            ORDER BY t.name ASC
        """)
        all_supervisors = [dict(r) for r in cursor.fetchall()]

    db.close()

    total_duties = len(enriched_room_assignments) + len(enriched_backup_assignments)

    return {
        "success": True,
        "teacher": teacher_profile,
        "is_selected_supervisor": is_selected,
        "is_admin": is_admin,
        "is_exam_completed": is_exam_completed,
        "summary": {
            "total_duties": total_duties,
            "room_duties_count": len(enriched_room_assignments),
            "backup_duties_count": len(enriched_backup_assignments),
            "distinct_dates_count": len(distinct_dates),
            "distinct_dates": sorted(list(distinct_dates))
        },
        "room_assignments": enriched_room_assignments,
        "backup_assignments": enriched_backup_assignments,
        "school_profile": school_profile,
        "all_teachers": all_supervisors
    }

# -------------------------------------------------------------
# 4. PENUGASAN PENGAWAS & PROKTOR RUANGAN + PENGAWAS CADANGAN (TERIKAT PAKET UJIAN)
# -------------------------------------------------------------
@router.get("/supervisors")
def list_supervisors(
    exam_id: Optional[int] = None,
    current_user: dict = Depends(get_current_user),
):
    db = get_db()
    try:
        cursor = db.cursor()
        target_exam, exam_packages = _resolve_target_exam(cursor, exam_id, require_manageable=False)

        # Master Guru, Ruang, Sesi
        cursor.execute("SELECT id, name, nip, email FROM cbt_synced_teachers ORDER BY name ASC")
        teachers = [dict(row) for row in cursor.fetchall()]

        cursor.execute("SELECT id, name, capacity, location FROM cbt_rooms ORDER BY name ASC")
        rooms = [dict(row) for row in cursor.fetchall()]

        cursor.execute("SELECT id, session_name, start_time, end_time FROM cbt_sessions ORDER BY start_time ASC")
        sessions = [dict(row) for row in cursor.fetchall()]

        assignments = []
        backups = []
        selected_supervisors = []
        exclusions = []
        dates = []
        duty_counts = {}

        if target_exam is not None:
            eid = target_exam["id"]
            cursor.execute(
                "SELECT * FROM cbt_supervisor_assignments WHERE exam_id = %s ORDER BY exam_date ASC, session_name ASC, room_name ASC",
                (eid,),
            )
            assignments = [dict(row) for row in cursor.fetchall()]

            cursor.execute(
                "SELECT * FROM cbt_backup_supervisors WHERE exam_id = %s ORDER BY exam_date ASC, session_name ASC, order_num ASC",
                (eid,),
            )
            backups = [dict(row) for row in cursor.fetchall()]

            for a in assignments:
                for s_field in ["supervisor1_name", "supervisor2_name", "supervisor3_name"]:
                    name = a.get(s_field)
                    if name and name.strip() and name != "-":
                        duty_counts[name] = duty_counts.get(name, 0) + 1
            for b in backups:
                name = b.get("teacher_name")
                if name and name.strip():
                    duty_counts[name] = duty_counts.get(name, 0) + 1

            cursor.execute(
                "SELECT teacher_id, teacher_name, nip FROM cbt_selected_supervisors WHERE exam_id = %s AND is_active = 1 ORDER BY teacher_name ASC",
                (eid,),
            )
            selected_supervisors = [dict(row) for row in cursor.fetchall()]

            cursor.execute(
                """
                SELECT id, exam_id, teacher_name, rule_type, exam_date, day_of_week, session_name, reason, created_at
                FROM cbt_supervisor_exclusions
                WHERE exam_id = %s
                ORDER BY id DESC
                """,
                (eid,),
            )
            exclusions = [dict(row) for row in cursor.fetchall()]

            dates = _get_exam_available_dates(cursor, target_exam)

        cursor.execute("SELECT COUNT(*) FROM cbt_exams WHERE LOWER(COALESCE(exam_type, 'sas')) = 'sas' AND status = 'active'")
        row_active_sas = cursor.fetchone()
        active_sas_count = row_active_sas[0] if row_active_sas else 0
        is_exam_completed = (active_sas_count == 0)
    finally:
        db.close()

    return {
        "success": True,
        "has_exam_package": target_exam is not None,
        "selected_exam": target_exam,
        "exam_packages": exam_packages,
        "is_exam_completed": is_exam_completed,
        "assignments": assignments,
        "backups": backups,
        "teachers": teachers,
        "duty_counts": duty_counts,
        "rooms": rooms,
        "sessions": sessions,
        "selected_supervisors": selected_supervisors,
        "exclusions": exclusions,
        "available_dates": dates,
    }

@router.get("/supervisors/archives")
def list_supervisor_archives(current_user: dict = Depends(get_current_user)):
    """Mengambil daftar riwayat arsip jadwal pengawas dari paket ujian yang telah selesai"""
    db = get_db()
    cursor = db.cursor()

    cursor.execute("""
        SELECT 
            e.id as exam_id,
            e.title as exam_title,
            e.status as exam_status,
            COUNT(DISTINCT a.id) as assignments_count,
            COUNT(DISTINCT b.id) as backups_count,
            MAX(COALESCE(a.archived_at, b.archived_at)) as archived_at
        FROM cbt_exams e
        LEFT JOIN cbt_supervisor_assignments_archive a ON e.id = a.exam_id
        LEFT JOIN cbt_backup_supervisors_archive b ON e.id = b.exam_id
        WHERE a.id IS NOT NULL OR b.id IS NOT NULL
        GROUP BY e.id, e.title, e.status
        ORDER BY MAX(COALESCE(a.archived_at, b.archived_at)) DESC
    """)
    archives = [dict(r) for r in cursor.fetchall()]
    db.close()
    return {"success": True, "archives": archives}

@router.get("/supervisors/archives/{exam_id}")
def get_supervisor_archive_detail(exam_id: int, current_user: dict = Depends(get_current_user)):
    """Mengambil detail jadwal pengawas ruangan dan cadangan yang tersimpan di arsip untuk paket ujian tertentu"""
    db = get_db()
    cursor = db.cursor()

    cursor.execute("SELECT id, title, status FROM cbt_exams WHERE id = %s", (exam_id,))
    exam = cursor.fetchone()
    if not exam:
        db.close()
        raise HTTPException(status_code=404, detail="Paket ujian tidak ditemukan.")

    cursor.execute("""
        SELECT * FROM cbt_supervisor_assignments_archive 
        WHERE exam_id = %s 
        ORDER BY exam_date ASC, session_name ASC, room_name ASC
    """, (exam_id,))
    assignments = [dict(r) for r in cursor.fetchall()]

    cursor.execute("""
        SELECT * FROM cbt_backup_supervisors_archive 
        WHERE exam_id = %s 
        ORDER BY exam_date ASC, session_name ASC, order_num ASC
    """, (exam_id,))
    backups = [dict(r) for r in cursor.fetchall()]

    cursor.execute("""
        SELECT teacher_id, teacher_name, nip, email 
        FROM cbt_selected_supervisors_archive 
        WHERE exam_id = %s 
        ORDER BY teacher_name ASC
    """, (exam_id,))
    selected_supervisors = [dict(r) for r in cursor.fetchall()]

    # Hitung rekap beban mengawas dari arsip
    duty_counts = {}
    for a in assignments:
        for s_field in ["supervisor1_name", "supervisor2_name", "supervisor3_name"]:
            name = a.get(s_field)
            if name and name.strip() and name != "-":
                duty_counts[name] = duty_counts.get(name, 0) + 1
    for b in backups:
        name = b.get("teacher_name")
        if name and name.strip():
            duty_counts[name] = duty_counts.get(name, 0) + 1

    db.close()
    return {
        "success": True,
        "exam": dict(exam),
        "assignments": assignments,
        "backups": backups,
        "selected_supervisors": selected_supervisors,
        "duty_counts": duty_counts
    }

# -------------------------------------------------------------
# 4b. MANAJEMEN PENGAWAS UJIAN (TERIKAT PAKET UJIAN)
# -------------------------------------------------------------
@router.get("/supervisors/candidates")
def list_supervisor_candidates(
    exam_id: Optional[int] = None,
    current_user: dict = Depends(get_current_user),
):
    """Mengambil daftar seluruh guru dari SIAK beserta status pengawas untuk paket ujian tertentu."""
    db = get_db()
    try:
        cursor = db.cursor()
        target_exam, exam_packages = _resolve_target_exam(cursor, exam_id, require_manageable=False)

        if target_exam is None:
            return {
                "success": True,
                "has_exam_package": False,
                "selected_exam": None,
                "exam_packages": exam_packages,
                "total": 0,
                "total_supervisors": 0,
                "total_non_supervisors": 0,
                "teachers": [],
            }

        eid = target_exam["id"]
        cursor.execute("""
            SELECT 
                t.id, 
                t.nip, 
                t.name, 
                t.email, 
                t.synced_at,
                CASE WHEN s.id IS NOT NULL AND s.is_active = 1 THEN 1 ELSE 0 END as is_supervisor,
                s.assigned_at,
                (
                    SELECT COUNT(*) FROM cbt_supervisor_assignments a 
                    WHERE a.exam_id = %s
                      AND (a.supervisor1_name = t.name 
                           OR a.supervisor2_name = t.name 
                           OR a.supervisor3_name = t.name)
                ) as duty_count,
                (
                    SELECT COUNT(*) FROM cbt_backup_supervisors b 
                    WHERE b.exam_id = %s AND b.teacher_name = t.name
                ) as backup_count
            FROM cbt_synced_teachers t
            LEFT JOIN cbt_selected_supervisors s ON t.id = s.teacher_id AND s.exam_id = %s
            ORDER BY 
                is_supervisor DESC,
                t.name ASC
        """, (eid, eid, eid))
        teachers = [dict(row) for row in cursor.fetchall()]

        total_teachers = len(teachers)
        total_supervisors = sum(1 for t in teachers if t["is_supervisor"] == 1)
        total_non_supervisors = total_teachers - total_supervisors
    finally:
        db.close()

    return {
        "success": True,
        "has_exam_package": True,
        "selected_exam": target_exam,
        "exam_packages": exam_packages,
        "total": total_teachers,
        "total_supervisors": total_supervisors,
        "total_non_supervisors": total_non_supervisors,
        "teachers": teachers,
    }

@router.post("/supervisors/toggle")
def toggle_supervisor(req: ToggleSupervisorRequest, current_user: dict = Depends(require_admin)):
    """Menjadikan atau membatalkan seorang guru sebagai pengawas ujian untuk paket ujian tertentu."""
    db = get_db()
    try:
        cursor = db.cursor()
        target_exam = _require_target_exam(cursor, req.exam_id)
        eid = target_exam["id"]

        cursor.execute("SELECT id, name, nip, email FROM cbt_synced_teachers WHERE id = %s", (req.teacher_id,))
        tch = cursor.fetchone()
        if not tch:
            raise HTTPException(status_code=404, detail="Data guru tidak ditemukan.")

        tch_dict = dict(tch)

        if req.is_supervisor:
            cursor.execute("""
                INSERT INTO cbt_selected_supervisors (exam_id, teacher_id, teacher_name, nip, email, is_active, assigned_at)
                VALUES (%s, %s, %s, %s, %s, 1, CURRENT_TIMESTAMP)
                ON CONFLICT (exam_id, teacher_id) DO UPDATE SET 
                    is_active = 1,
                    teacher_name = EXCLUDED.teacher_name,
                    nip = EXCLUDED.nip,
                    email = EXCLUDED.email,
                    assigned_at = CURRENT_TIMESTAMP
            """, (eid, tch_dict["id"], tch_dict["name"], tch_dict["nip"], tch_dict["email"]))
            msg = f"Guru '{tch_dict['name']}' berhasil ditetapkan sebagai Pengawas untuk '{target_exam['title']}'."
        else:
            cursor.execute(
                "DELETE FROM cbt_selected_supervisors WHERE exam_id = %s AND teacher_id = %s",
                (eid, req.teacher_id),
            )
            msg = f"Status Pengawas untuk '{tch_dict['name']}' pada '{target_exam['title']}' berhasil dicabut."

        db.commit()
    finally:
        db.close()
    return {
        "success": True,
        "message": msg,
        "exam_id": eid,
        "teacher_id": req.teacher_id,
        "is_supervisor": req.is_supervisor,
    }

@router.post("/supervisors/batch-select")
def batch_select_supervisors(req: BatchSupervisorsRequest, current_user: dict = Depends(require_admin)):
    """Memperbarui penetapan pengawas ujian secara massal untuk paket ujian tertentu."""
    db = get_db()
    try:
        cursor = db.cursor()
        target_exam = _require_target_exam(cursor, req.exam_id)
        eid = target_exam["id"]

        if req.action == "clear_all":
            cursor.execute("DELETE FROM cbt_selected_supervisors WHERE exam_id = %s", (eid,))
            db.commit()
            return {"success": True, "exam_id": eid, "message": f"Seluruh penetapan pengawas untuk '{target_exam['title']}' berhasil dikosongkan."}

        if req.action == "set_all":
            cursor.execute("SELECT id, name, nip, email FROM cbt_synced_teachers")
            all_teachers = cursor.fetchall()
            for t in all_teachers:
                t_d = dict(t)
                cursor.execute("""
                    INSERT INTO cbt_selected_supervisors (exam_id, teacher_id, teacher_name, nip, email, is_active, assigned_at)
                    VALUES (%s, %s, %s, %s, %s, 1, CURRENT_TIMESTAMP)
                    ON CONFLICT (exam_id, teacher_id) DO UPDATE SET 
                        is_active = 1,
                        teacher_name = EXCLUDED.teacher_name,
                        nip = EXCLUDED.nip,
                        email = EXCLUDED.email
                """, (eid, t_d["id"], t_d["name"], t_d["nip"], t_d["email"]))
            db.commit()
            return {"success": True, "exam_id": eid, "message": f"Seluruh guru ({len(all_teachers)} guru) berhasil ditetapkan sebagai Pengawas untuk '{target_exam['title']}'."}

        # action == "set_selected"
        selected_ids = set(req.teacher_ids or [])
        cursor.execute("DELETE FROM cbt_selected_supervisors WHERE exam_id = %s", (eid,))
        if selected_ids:
            placeholders = ",".join(["%s"] * len(selected_ids))
            cursor.execute(f"SELECT id, name, nip, email FROM cbt_synced_teachers WHERE id IN ({placeholders})", tuple(selected_ids))
            chosen_teachers = cursor.fetchall()
            for t in chosen_teachers:
                t_d = dict(t)
                cursor.execute("""
                    INSERT INTO cbt_selected_supervisors (exam_id, teacher_id, teacher_name, nip, email, is_active, assigned_at)
                    VALUES (%s, %s, %s, %s, %s, 1, CURRENT_TIMESTAMP)
                    ON CONFLICT (exam_id, teacher_id) DO UPDATE SET
                        is_active = 1,
                        teacher_name = EXCLUDED.teacher_name,
                        nip = EXCLUDED.nip,
                        email = EXCLUDED.email
                """, (eid, t_d["id"], t_d["name"], t_d["nip"], t_d["email"]))
            count = len(chosen_teachers)
        else:
            count = 0

        db.commit()
    finally:
        db.close()
    return {"success": True, "exam_id": eid, "message": f"Berhasil memperbarui penetapan pengawas untuk '{target_exam['title']}' ({count} guru terpilih)."}


# -------------------------------------------------------------
# 4c. IMPORT EXCEL/CSV JADWAL PENGAWAS RUANG & CADANGAN (KHUSUS ADMIN)
# -------------------------------------------------------------

_MAX_IMPORT_BYTES = 5 * 1024 * 1024  # Maks 5 MB

_NO_SELECTED_SUPERVISORS_MSG = (
    "Belum ada guru yang ditetapkan sebagai Pengawas Ujian. "
    "Silakan tentukan terlebih dahulu siapa saja guru yang menjadi pengawas di menu 'Pengawas Ujian' "
    "sebelum melakukan penjadwalan atau import jadwal pengawas."
)

_ID_MONTHS = {
    "januari": 1, "jan": 1,
    "februari": 2, "feb": 2, "pebruari": 2,
    "maret": 3, "mar": 3,
    "april": 4, "apr": 4,
    "mei": 5, "may": 5,
    "juni": 6, "jun": 6,
    "juli": 7, "jul": 7,
    "agustus": 8, "ags": 8, "agu": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "oktober": 10, "okt": 10, "oct": 10,
    "november": 11, "nov": 11, "nopember": 11,
    "desember": 12, "des": 12, "dec": 12,
}


def _norm_cell_str(val) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val).strip()


def _norm_nip(val) -> str:
    return re.sub(r"[\s\-]+", "", _norm_cell_str(val))


def _parse_import_date(val) -> str:
    """Konversi nilai tanggal Excel/CSV (datetime, date, serial number, YYYY-MM-DD, DD/MM/YYYY, atau tanggal Indonesia) ke YYYY-MM-DD."""
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, (int, float)) and 30000 <= val <= 80000:
        try:
            d = datetime(1899, 12, 30) + timedelta(days=int(val))
            return d.strftime("%Y-%m-%d")
        except Exception:
            pass
    raw = str(val).strip()
    if not raw:
        return ""
    # Hapus prefiks nama hari jika ada, mis. "Senin, 01 Juni 2026"
    if "," in raw:
        after_comma = raw.split(",", 1)[1].strip()
        if after_comma:
            raw = after_comma

    raw_short = raw[:10]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(raw_short, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue

    # Coba format tanggal berbahasa Indonesia, mis. "1 Juni 2026" / "15 Ags 2026"
    m_id = re.match(r"^(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})$", raw)
    if m_id:
        day_i = int(m_id.group(1))
        mon_key = m_id.group(2).lower()
        year_i = int(m_id.group(3))
        if mon_key in _ID_MONTHS:
            try:
                return date(year_i, _ID_MONTHS[mon_key], day_i).strftime("%Y-%m-%d")
            except ValueError:
                pass
    return ""


def _read_tabular_sheets(filename: str, content: bytes) -> dict[str, list[list]]:
    """Membaca file .xlsx atau .csv menjadi dict {nama_sheet: [[cell, ...], ...]}."""
    lower_name = (filename or "").lower()
    if lower_name.endswith(".csv"):
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content.decode("latin-1", errors="ignore")
        sample = text[:2048]
        delim = ";" if sample.count(";") > sample.count(",") else ","
        rows = list(csv.reader(io.StringIO(text), delimiter=delim))
        return {"CSV": rows}

    if lower_name.endswith(".xlsx"):
        import openpyxl
        try:
            wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
        except Exception:
            raise HTTPException(status_code=400, detail="File Excel (.xlsx) rusak atau tidak valid.")
        sheets: dict[str, list[list]] = {}
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            sheets[sheet_name] = [list(r) for r in ws.iter_rows(values_only=True)]
        wb.close()
        return sheets

    raise HTTPException(status_code=400, detail="Format file tidak didukung. Gunakan file Excel (.xlsx) atau CSV (.csv).")


def _build_teacher_lookup(cursor):
    cursor.execute("SELECT id, nip, name, email FROM cbt_synced_teachers ORDER BY id ASC")
    teachers = [dict(r) for r in cursor.fetchall()]
    by_nip: dict[str, dict] = {}
    by_email: dict[str, dict] = {}
    by_name: dict[str, dict] = {}
    by_clean_name: dict[str, dict] = {}
    for t in teachers:
        n_nip = _norm_nip(t.get("nip"))
        if n_nip:
            by_nip[n_nip.lower()] = t
        n_email = _norm_cell_str(t.get("email")).lower()
        if n_email:
            by_email[n_email] = t
        n_name = _norm_cell_str(t.get("name")).lower()
        if n_name:
            by_name[n_name] = t
            c_name = clean_academic_titles(t.get("name") or "").lower()
            if c_name and c_name not in by_clean_name:
                by_clean_name[c_name] = t
    return {
        "teachers": teachers,
        "by_nip": by_nip,
        "by_email": by_email,
        "by_name": by_name,
        "by_clean_name": by_clean_name,
    }


def _build_selected_supervisor_lookup(cursor, exam_id: int):
    """
    Membangun indeks pencocokan khusus guru yang SUDAH ditetapkan aktif sebagai Pengawas Ujian
    untuk paket ujian `exam_id` di tabel cbt_selected_supervisors (diperkaya NIP/email dari cbt_synced_teachers).
    """
    cursor.execute("""
        SELECT
            s.teacher_id AS id,
            s.teacher_name AS name,
            COALESCE(NULLIF(TRIM(COALESCE(s.nip, '')), ''), t.nip) AS nip,
            COALESCE(NULLIF(TRIM(COALESCE(s.email, '')), ''), t.email) AS email
        FROM cbt_selected_supervisors s
        LEFT JOIN cbt_synced_teachers t ON s.teacher_id = t.id
        WHERE s.exam_id = %s AND s.is_active = 1
        ORDER BY s.teacher_name ASC
    """, (exam_id,))
    supervisors = [dict(r) for r in cursor.fetchall()]
    by_nip: dict[str, dict] = {}
    by_email: dict[str, dict] = {}
    by_name: dict[str, dict] = {}
    by_clean_name: dict[str, dict] = {}
    for s in supervisors:
        n_nip = _norm_nip(s.get("nip"))
        if n_nip:
            by_nip[n_nip.lower()] = s
        n_email = _norm_cell_str(s.get("email")).lower()
        if n_email:
            by_email[n_email] = s
        n_name = _norm_cell_str(s.get("name")).lower()
        if n_name:
            by_name[n_name] = s
            c_name = clean_academic_titles(s.get("name") or "").lower()
            if c_name and c_name not in by_clean_name:
                by_clean_name[c_name] = s
    return {
        "supervisors": supervisors,
        "teachers": supervisors,
        "by_nip": by_nip,
        "by_email": by_email,
        "by_name": by_name,
        "by_clean_name": by_clean_name,
    }


def _require_active_selected_supervisors(cursor, exam_id: int) -> dict:
    """Memastikan minimal 1 guru telah ditetapkan sebagai Pengawas Ujian aktif untuk paket ujian `exam_id`."""
    lookup = _build_selected_supervisor_lookup(cursor, exam_id)
    if not lookup["supervisors"]:
        raise HTTPException(status_code=400, detail=_NO_SELECTED_SUPERVISORS_MSG)
    return lookup


def _match_teacher(lookup: dict, nip: str = "", name: str = "", email: str = "") -> Optional[dict]:
    n_nip = _norm_nip(nip).lower()
    if n_nip and n_nip in lookup["by_nip"]:
        return lookup["by_nip"][n_nip]
    n_email = _norm_cell_str(email).lower()
    if n_email and n_email in lookup["by_email"]:
        return lookup["by_email"][n_email]
    n_name = _norm_cell_str(name).lower()
    if n_name:
        if n_name in lookup["by_name"]:
            return lookup["by_name"][n_name]
        n_as_nip = _norm_nip(name).lower()
        if n_as_nip and n_as_nip in lookup["by_nip"]:
            return lookup["by_nip"][n_as_nip]
        c_name = clean_academic_titles(name).lower()
        if c_name and c_name in lookup["by_clean_name"]:
            return lookup["by_clean_name"][c_name]
    return None


@router.get("/supervisors/import-template")
def download_supervisor_schedule_template(
    exam_id: Optional[int] = None,
    current_user: dict = Depends(require_admin),
):
    """
    Mengunduh template Excel (.xlsx) multi-sheet untuk import Jadwal Pengawas Ruang & Cadangan (Role Admin)
    yang terikat pada paket ujian tertentu (`exam_id`), lengkap dengan dropdown Data Validation.
    """
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    db = get_db()
    try:
        cursor = db.cursor()
        target_exam = _require_target_exam(cursor, exam_id)
        eid = target_exam["id"]
        sup_lookup = _require_active_selected_supervisors(cursor, eid)
        sup_list = sup_lookup["supervisors"]

        cursor.execute("SELECT name FROM cbt_rooms ORDER BY name ASC")
        rooms = [r[0] for r in cursor.fetchall()]
        cursor.execute("SELECT session_name, start_time, end_time FROM cbt_sessions ORDER BY start_time ASC")
        sessions = [dict(r) for r in cursor.fetchall()]
        dates = _get_exam_available_dates(cursor, target_exam)
    finally:
        db.close()

    wb = openpyxl.Workbook()
    header_fill = PatternFill(start_color="4F46E5", end_color="4F46E5", fill_type="solid")
    backup_fill = PatternFill(start_color="D97706", end_color="D97706", fill_type="solid")
    ref_fill = PatternFill(start_color="0F766E", end_color="0F766E", fill_type="solid")
    note_fill = PatternFill(start_color="EEF2FF", end_color="EEF2FF", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    note_font = Font(italic=True, color="3730A3", size=10)
    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )

    sample_date = dates[0] if dates else datetime.now().strftime("%Y-%m-%d")
    sample_room_1 = rooms[0] if len(rooms) > 0 else "Ruang 01"
    sample_room_2 = rooms[1] if len(rooms) > 1 else "Ruang 02"
    sample_session = sessions[0]["session_name"] if sessions else "Sesi 1"
    t1 = sup_list[0]["name"]
    t2 = sup_list[1]["name"] if len(sup_list) > 1 else ""
    t3 = sup_list[2]["name"] if len(sup_list) > 2 else ""
    t4 = sup_list[3]["name"] if len(sup_list) > 3 else ""
    t5 = sup_list[4]["name"] if len(sup_list) > 4 else ""

    # Sheet 1: Jadwal Pengawas Ruang
    ws1 = wb.active
    ws1.title = "Jadwal Pengawas Ruang"
    ws1.merge_cells("A1:G1")
    ws1["A1"] = (
        f"TEMPLATE IMPORT JADWAL PENGAWAS RUANG — PAKET: {target_exam['title']} — "
        "Hanya guru yang ditetapkan di menu 'Pengawas Ujian' untuk paket ini (Sheet 'Referensi Master') yang dapat dijadwalkan. Format Tanggal: YYYY-MM-DD / DD/MM/YYYY."
    )
    ws1["A1"].font = note_font
    ws1["A1"].fill = note_fill
    ws1["A1"].alignment = Alignment(vertical="center", wrap_text=True)
    ws1.row_dimensions[1].height = 28

    h1 = ["Tanggal Ujian", "Ruangan", "Sesi", "Pengawas 1", "Pengawas 2", "Pengawas 3 (Opsional)", "Catatan"]
    ws1.append(h1)
    for col_idx in range(1, len(h1) + 1):
        c = ws1.cell(row=2, column=col_idx)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = thin_border
    ws1.row_dimensions[2].height = 24

    ws1.append([sample_date, sample_room_1, sample_session, t1, t2, "", ""])
    sample_room_rows = [3]
    if t3:
        ws1.append([sample_date, sample_room_2, sample_session, t3, t4, "", ""])
        sample_room_rows.append(4)
    for r_i in sample_room_rows:
        for c_i in range(1, 8):
            ws1.cell(row=r_i, column=c_i).border = thin_border

    for i, w in enumerate([18, 22, 18, 32, 32, 26, 26], 1):
        ws1.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w

    # Sheet 2: Pengawas Cadangan
    ws2 = wb.create_sheet("Pengawas Cadangan")
    ws2.merge_cells("A1:E1")
    ws2["A1"] = "OPSIONAL: Jadwal Pengawas Cadangan (Standby Sekretariat) per Tanggal & Sesi (hanya dari daftar Pengawas Ujian terpilih)."
    ws2["A1"].font = note_font
    ws2["A1"].fill = note_fill
    ws2["A1"].alignment = Alignment(vertical="center")
    ws2.row_dimensions[1].height = 24

    h2 = ["Tanggal Ujian", "Sesi", "Nama Pengawas Cadangan", "Urutan", "Catatan"]
    ws2.append(h2)
    for col_idx in range(1, len(h2) + 1):
        c = ws2.cell(row=2, column=col_idx)
        c.fill = backup_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = thin_border
    ws2.row_dimensions[2].height = 24

    if t5:
        ws2.append([sample_date, sample_session, t5, 1, "Standby Sekretariat"])
        for c_i in range(1, 6):
            ws2.cell(row=3, column=c_i).border = thin_border
    for i, w in enumerate([18, 18, 34, 10, 28], 1):
        ws2.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w

    # Sheet 3: Referensi Master (sumber dropdown Excel)
    ws3 = wb.create_sheet("Referensi Master")
    h3 = ["Tanggal Ujian Aktif", "Master Ruangan", "Master Sesi", "Nama Pengawas / Guru", "NIP Guru"]
    ws3.append(h3)
    for col_idx in range(1, len(h3) + 1):
        c = ws3.cell(row=1, column=col_idx)
        c.fill = ref_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = thin_border
    ws3.row_dimensions[1].height = 24

    max_ref_rows = max(len(dates), len(rooms), len(sessions), len(sup_list), 1)
    for i in range(max_ref_rows):
        d_val = dates[i] if i < len(dates) else ""
        r_val = rooms[i] if i < len(rooms) else ""
        s_val = sessions[i]["session_name"] if i < len(sessions) else ""
        t_val = sup_list[i]["name"] if i < len(sup_list) else ""
        nip_val = (sup_list[i].get("nip") or "") if i < len(sup_list) else ""
        ws3.append([d_val, r_val, s_val, t_val, nip_val])
        for c_i in range(1, 6):
            ws3.cell(row=2 + i, column=c_i).border = thin_border

    for i, w in enumerate([20, 22, 20, 34, 24], 1):
        ws3.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w

    # Tambahkan Excel Data Validation Dropdown (allow_blank=True, warning style agar tetap fleksibel)
    if dates:
        dv_date = DataValidation(type="list", formula1=f"='Referensi Master'!$A$2:$A${len(dates) + 1}", allow_blank=True)
        dv_date.errorStyle = "warning"
        ws1.add_data_validation(dv_date)
        dv_date.add("A3:A200")
        dv_date2 = DataValidation(type="list", formula1=f"='Referensi Master'!$A$2:$A${len(dates) + 1}", allow_blank=True)
        dv_date2.errorStyle = "warning"
        ws2.add_data_validation(dv_date2)
        dv_date2.add("A3:A200")
    if rooms:
        dv_room = DataValidation(type="list", formula1=f"='Referensi Master'!$B$2:$B${len(rooms) + 1}", allow_blank=True)
        dv_room.errorStyle = "warning"
        ws1.add_data_validation(dv_room)
        dv_room.add("B3:B200")
    if sessions:
        dv_sess = DataValidation(type="list", formula1=f"='Referensi Master'!$C$2:$C${len(sessions) + 1}", allow_blank=True)
        dv_sess.errorStyle = "warning"
        ws1.add_data_validation(dv_sess)
        dv_sess.add("C3:C200")
        dv_sess2 = DataValidation(type="list", formula1=f"='Referensi Master'!$C$2:$C${len(sessions) + 1}", allow_blank=True)
        dv_sess2.errorStyle = "warning"
        ws2.add_data_validation(dv_sess2)
        dv_sess2.add("B3:B200")
    if sup_list:
        dv_sup = DataValidation(type="list", formula1=f"='Referensi Master'!$D$2:$D${len(sup_list) + 1}", allow_blank=True)
        dv_sup.errorStyle = "warning"
        ws1.add_data_validation(dv_sup)
        dv_sup.add("D3:F200")
        dv_sup2 = DataValidation(type="list", formula1=f"='Referensi Master'!$D$2:$D${len(sup_list) + 1}", allow_blank=True)
        dv_sup2.errorStyle = "warning"
        ws2.add_data_validation(dv_sup2)
        dv_sup2.add("C3:C200")

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="template_import_jadwal_pengawas_cbt.xlsx"'},
    )


@router.post("/supervisors/import")
async def import_supervisor_schedules(
    file: UploadFile = File(...),
    exam_id: Optional[int] = Form(None),
    replace_existing: bool = Form(False),
    dry_run: bool = Form(False),
    current_user: dict = Depends(require_admin),
):
    """
    Import massal Jadwal Pengawas Ruang & Pengawas Cadangan dari Excel (.xlsx) atau CSV (.csv) — Khusus Role Admin.
    Terikat langsung ke paket ujian (`exam_id`), mendukung `dry_run`, tanggal Indonesia, sel merge, serta deteksi bentrok lintas paket.
    """
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="File import kosong.")
    if len(content) > _MAX_IMPORT_BYTES:
        raise HTTPException(status_code=413, detail="Ukuran file melebihi batas maksimum 5 MB.")

    # Prasyarat wajib: paket ujian harus tersedia & pengawas untuk paket tersebut sudah ditetapkan
    db_check = get_db()
    try:
        cur_check = db_check.cursor()
        pre_exam = _require_target_exam(cur_check, exam_id)
        _require_active_selected_supervisors(cur_check, pre_exam["id"])
    finally:
        db_check.close()

    sheets = _read_tabular_sheets(file.filename or "", content)

    # Identifikasi sheet ruang & sheet cadangan
    room_sheet_name = None
    backup_sheet_name = None
    for sname in sheets.keys():
        low = sname.lower()
        if "referensi" in low or "master" in low:
            continue
        if "cadangan" in low or "backup" in low:
            backup_sheet_name = sname
        elif room_sheet_name is None:
            room_sheet_name = sname

    if room_sheet_name is None:
        room_sheet_name = next(iter(sheets.keys()))

    room_rows = sheets.get(room_sheet_name, [])
    backup_rows = sheets.get(backup_sheet_name, []) if backup_sheet_name else []

    def _find_header(rows_list, keys_spec: dict[str, tuple[str, ...]]):
        for r_idx, row in enumerate(rows_list[:10]):
            norm_row = [_norm_cell_str(c).lower() for c in row]
            found = {k: -1 for k in keys_spec}
            for c_idx, txt in enumerate(norm_row):
                if not txt:
                    continue
                for k, aliases in keys_spec.items():
                    if found[k] == -1 and any(a in txt for a in aliases):
                        found[k] = c_idx
                        break
            if any(v != -1 for v in found.values()):
                if found.get("date", -1) != -1 or found.get("room", -1) != -1 or found.get("teacher", -1) != -1:
                    return r_idx, found
        return -1, {k: -1 for k in keys_spec}

    r_hdr_idx, r_cols = _find_header(room_rows, {
        "date": ("tanggal", "tgl", "exam_date", "date"),
        "room": ("ruang", "room"),
        "session": ("sesi", "session"),
        "sup1": ("pengawas 1", "pengawas1", "supervisor 1", "supervisor1"),
        "sup2": ("pengawas 2", "pengawas2", "supervisor 2", "supervisor2"),
        "sup3": ("pengawas 3", "pengawas3", "supervisor 3", "supervisor3"),
        "proctor": ("proktor", "proctor"),
        "notes": ("catatan", "notes", "keterangan"),
    })
    if r_hdr_idx == -1 or r_cols["date"] == -1 or r_cols["room"] == -1 or r_cols["session"] == -1:
        raise HTTPException(
            status_code=400,
            detail="Header kolom Jadwal Pengawas Ruang tidak dikenali. Wajib memuat kolom 'Tanggal Ujian', 'Ruangan', dan 'Sesi'.",
        )

    b_hdr_idx, b_cols = (-1, {})
    if backup_rows:
        b_hdr_idx, b_cols = _find_header(backup_rows, {
            "date": ("tanggal", "tgl", "exam_date", "date"),
            "session": ("sesi", "session"),
            "teacher": ("pengawas", "nama", "guru", "teacher"),
            "order": ("urutan", "order", "no"),
            "notes": ("catatan", "notes", "keterangan"),
        })

    db = get_db()
    try:
        cursor = db.cursor()
        target_exam = _require_target_exam(cursor, exam_id)
        eid = target_exam["id"]
        sup_lookup = _require_active_selected_supervisors(cursor, eid)

        # Lookup kanonik untuk nama ruangan & sesi dari master DB
        cursor.execute("SELECT name FROM cbt_rooms")
        room_canon = {_norm_cell_str(r[0]).lower(): _norm_cell_str(r[0]) for r in cursor.fetchall() if r[0]}
        cursor.execute("SELECT session_name FROM cbt_sessions")
        session_canon = {_norm_cell_str(s[0]).lower(): _norm_cell_str(s[0]) for s in cursor.fetchall() if s[0]}

        def _resolve_selected_sup(raw_val) -> tuple[Optional[str], bool]:
            """Mencocokkan nama/NIP/email secara ketat hanya terhadap daftar Pengawas Ujian aktif."""
            cleaned = _norm_cell_str(raw_val)
            if not cleaned or cleaned == "-":
                return None, True
            matched = _match_teacher(sup_lookup, name=cleaned, nip=cleaned, email=cleaned)
            if matched:
                return matched["name"], True
            return cleaned, False

        parsed_assignments = []
        parsed_backups = []
        warnings: list[str] = []
        skipped = 0
        conflicts = 0
        unregistered = 0
        imported_dates: set[str] = set()

        # 1. Parse Sheet Jadwal Pengawas Ruang (mendukung carry-forward sel merge Tanggal & Sesi)
        last_room_date = ""
        last_room_session = ""
        for row_num, row in enumerate(room_rows[r_hdr_idx + 1:], start=r_hdr_idx + 2):
            def _get(col_key):
                c_i = r_cols.get(col_key, -1)
                return row[c_i] if (c_i != -1 and c_i < len(row)) else None

            raw_date = _get("date")
            raw_room = _norm_cell_str(_get("room"))
            raw_session = _norm_cell_str(_get("session"))
            raw_s1 = _norm_cell_str(_get("sup1"))
            raw_s2 = _norm_cell_str(_get("sup2"))
            raw_s3 = _norm_cell_str(_get("sup3"))
            raw_proctor = _norm_cell_str(_get("proctor"))

            # Baris benar-benar kosong
            if not any([raw_date, raw_room, raw_session, raw_s1, raw_s2, raw_s3, raw_proctor]):
                continue

            exam_date = _parse_import_date(raw_date) if raw_date else last_room_date
            if raw_date and not exam_date:
                skipped += 1
                warnings.append(f"Ruang baris {row_num}: Format tanggal '{raw_date}' tidak dikenali.")
                continue
            if exam_date:
                last_room_date = exam_date

            session_raw = raw_session or last_room_session
            if raw_session:
                last_room_session = raw_session

            if not exam_date or not raw_room or not session_raw:
                skipped += 1
                warnings.append(f"Ruang baris {row_num}: Tanggal/Ruangan/Sesi tidak lengkap.")
                continue

            room_name = room_canon.get(raw_room.lower(), raw_room)
            session_name = session_canon.get(session_raw.lower(), session_raw)

            s1, ok1 = _resolve_selected_sup(raw_s1)
            s2, ok2 = _resolve_selected_sup(raw_s2)
            s3, ok3 = _resolve_selected_sup(raw_s3)
            proctor = raw_proctor if (raw_proctor and raw_proctor != "-") else None
            notes = _norm_cell_str(_get("notes")) or None

            if not any([s1, s2, s3]):
                skipped += 1
                warnings.append(f"Ruang baris {row_num} ({room_name} - {session_name}): Belum ada nama pengawas.")
                continue

            unreg_names = [nm for nm, ok in ((s1, ok1), (s2, ok2), (s3, ok3)) if nm and not ok]

            imported_dates.add(exam_date)
            parsed_assignments.append({
                "row_num": row_num,
                "exam_date": exam_date,
                "room_name": room_name,
                "session_name": session_name,
                "s1": s1,
                "s2": s2,
                "s3": s3,
                "proctor": proctor,
                "notes": notes,
                "unreg_names": unreg_names,
            })

        # 2. Parse Sheet Pengawas Cadangan (opsional, mendukung carry-forward Tanggal & Sesi)
        if b_hdr_idx != -1 and b_cols.get("date", -1) != -1 and b_cols.get("session", -1) != -1 and b_cols.get("teacher", -1) != -1:
            last_b_date = ""
            last_b_session = ""
            for row_num, row in enumerate(backup_rows[b_hdr_idx + 1:], start=b_hdr_idx + 2):
                def _getb(col_key):
                    c_i = b_cols.get(col_key, -1)
                    return row[c_i] if (c_i != -1 and c_i < len(row)) else None

                raw_date = _getb("date")
                raw_session = _norm_cell_str(_getb("session"))
                raw_tch = _getb("teacher")
                if not any([raw_date, raw_session, raw_tch]):
                    continue

                exam_date = _parse_import_date(raw_date) if raw_date else last_b_date
                if raw_date and not exam_date:
                    skipped += 1
                    warnings.append(f"Cadangan baris {row_num}: Format tanggal '{raw_date}' tidak dikenali.")
                    continue
                if exam_date:
                    last_b_date = exam_date

                session_raw = raw_session or last_b_session
                if raw_session:
                    last_b_session = raw_session

                tch_name, ok_tch = _resolve_selected_sup(raw_tch)
                if not exam_date or not session_raw or not tch_name:
                    skipped += 1
                    warnings.append(f"Cadangan baris {row_num}: Tanggal/Sesi/Nama Pengawas tidak lengkap.")
                    continue

                session_name = session_canon.get(session_raw.lower(), session_raw)
                ord_raw = _norm_cell_str(_getb("order"))
                order_num = int(ord_raw) if ord_raw.isdigit() else 1
                notes = _norm_cell_str(_getb("notes")) or "Standby Sekretariat"
                imported_dates.add(exam_date)
                parsed_backups.append({
                    "row_num": row_num,
                    "exam_date": exam_date,
                    "session_name": session_name,
                    "teacher_name": tch_name,
                    "order_num": order_num,
                    "notes": notes,
                    "is_registered": ok_tch,
                })

        if not parsed_assignments and not parsed_backups:
            raise HTTPException(status_code=400, detail="Tidak ada data jadwal pengawas yang valid untuk diimpor.")

        # 3. Bangun peta jadwal eksisting di DB (termasuk lintas paket aktif/draft untuk cegah bentrok antar-paket)
        # Map: (exam_date, session_name) -> {teacher_name_lower: (room_name, occ_exam_id, occ_exam_title)}
        room_occupants: dict[tuple[str, str], dict[str, tuple[str, int, str]]] = {}
        # Map: (exam_date, session_name) -> {teacher_name_lower: (occ_exam_id, occ_exam_title)}
        backup_occupants: dict[tuple[str, str], dict[str, tuple[int, str]]] = {}

        if imported_dates:
            placeholders = ",".join(["%s"] * len(imported_dates))
            if replace_existing:
                # Tetap muat jadwal dari paket ujian LAIN yang aktif/draft agar bentrok lintas paket tetap terdeteksi
                cursor.execute(f"""
                    SELECT a.exam_id, e.title AS exam_title, a.exam_date, a.session_name, a.room_name,
                           a.supervisor1_name, a.supervisor2_name, a.supervisor3_name
                    FROM cbt_supervisor_assignments a
                    JOIN cbt_exams e ON a.exam_id = e.id
                    WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
                      AND a.exam_id != %s
                      AND a.exam_date IN ({placeholders})
                """, (eid, *imported_dates))
            else:
                cursor.execute(f"""
                    SELECT a.exam_id, e.title AS exam_title, a.exam_date, a.session_name, a.room_name,
                           a.supervisor1_name, a.supervisor2_name, a.supervisor3_name
                    FROM cbt_supervisor_assignments a
                    JOIN cbt_exams e ON a.exam_id = e.id
                    WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
                      AND a.exam_date IN ({placeholders})
                """, tuple(imported_dates))
            for r in cursor.fetchall():
                key = (r["exam_date"], r["session_name"])
                occ = room_occupants.setdefault(key, {})
                for sf in ("supervisor1_name", "supervisor2_name", "supervisor3_name"):
                    if r.get(sf):
                        occ[r[sf].strip().lower()] = (r["room_name"], r["exam_id"], r["exam_title"] or "")

            if replace_existing:
                cursor.execute(f"""
                    SELECT b.exam_id, e.title AS exam_title, b.exam_date, b.session_name, b.teacher_name
                    FROM cbt_backup_supervisors b
                    JOIN cbt_exams e ON b.exam_id = e.id
                    WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
                      AND b.exam_id != %s
                      AND b.exam_date IN ({placeholders})
                """, (eid, *imported_dates))
            else:
                cursor.execute(f"""
                    SELECT b.exam_id, e.title AS exam_title, b.exam_date, b.session_name, b.teacher_name
                    FROM cbt_backup_supervisors b
                    JOIN cbt_exams e ON b.exam_id = e.id
                    WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
                      AND b.exam_date IN ({placeholders})
                """, tuple(imported_dates))
            for r in cursor.fetchall():
                key = (r["exam_date"], r["session_name"])
                if r.get("teacher_name"):
                    backup_occupants.setdefault(key, {})[r["teacher_name"].strip().lower()] = (r["exam_id"], r["exam_title"] or "")

        # 4. Validasi seluruh baris ruang & cadangan (status pengawas terpilih + bentrok intra-file, DB, & lintas paket)
        valid_assignments = []
        preview_assignments = []
        for item in parsed_assignments:
            if item["unreg_names"]:
                unregistered += 1
                names_lbl = ", ".join(f"'{n}'" for n in item["unreg_names"])
                reason = f"Guru {names_lbl} belum ditetapkan sebagai Pengawas Ujian untuk paket '{target_exam['title']}'."
                warnings.append(f"Ruang baris {item['row_num']}: Bukan Pengawas Terpilih — {reason}")
                preview_assignments.append({
                    "row_num": item["row_num"],
                    "exam_date": item["exam_date"],
                    "room_name": item["room_name"],
                    "session_name": item["session_name"],
                    "supervisor1_name": item["s1"],
                    "supervisor2_name": item["s2"],
                    "supervisor3_name": item["s3"],
                    "proctor_name": item["proctor"],
                    "status": "unregistered",
                    "reason": reason,
                })
                continue

            sups = [s for s in (item["s1"], item["s2"], item["s3"]) if s]
            lower_sups = [s.strip().lower() for s in sups]
            key = (item["exam_date"], item["session_name"])
            occ = room_occupants.setdefault(key, {})
            b_occ = backup_occupants.get(key, {})

            clash_reason = None
            if len(lower_sups) != len(set(lower_sups)):
                clash_reason = f"Pengawas duplikat di ruangan yang sama ({item['room_name']})."
            else:
                for s_orig, s_low in zip(sups, lower_sups):
                    existing_info = occ.get(s_low)
                    if existing_info:
                        existing_room, occ_eid, occ_title = existing_info
                        if occ_eid != eid:
                            clash_reason = f"'{s_orig}' sudah bertugas di '{existing_room}' (Paket: '{occ_title}') pada {item['exam_date']} {item['session_name']}."
                            break
                        if existing_room.lower() != item["room_name"].lower():
                            clash_reason = f"'{s_orig}' sudah bertugas di '{existing_room}' pada {item['exam_date']} {item['session_name']}."
                            break
                    if s_low in b_occ:
                        b_eid, b_title = b_occ[s_low]
                        pkg_note = f" (Paket: '{b_title}')" if b_eid != eid else ""
                        clash_reason = f"'{s_orig}' sudah terdaftar sebagai Pengawas Cadangan{pkg_note} pada {item['exam_date']} {item['session_name']}."
                        break

            if clash_reason:
                conflicts += 1
                warnings.append(f"Ruang baris {item['row_num']}: Bentrok — {clash_reason}")
                preview_assignments.append({
                    "row_num": item["row_num"],
                    "exam_date": item["exam_date"],
                    "room_name": item["room_name"],
                    "session_name": item["session_name"],
                    "supervisor1_name": item["s1"],
                    "supervisor2_name": item["s2"],
                    "supervisor3_name": item["s3"],
                    "proctor_name": item["proctor"],
                    "status": "conflict",
                    "reason": clash_reason,
                })
                continue

            # Tandai ruangan ini ditempati pengawas tersebut (hapus entri lama di ruangan & paket yang sama jika overwrite slot)
            for k_tch in [k for k, (rm, oeid, _) in occ.items() if oeid == eid and rm.lower() == item["room_name"].lower()]:
                occ.pop(k_tch, None)
            for s_low in lower_sups:
                occ[s_low] = (item["room_name"], eid, target_exam["title"])

            valid_assignments.append(item)
            preview_assignments.append({
                "row_num": item["row_num"],
                "exam_date": item["exam_date"],
                "room_name": item["room_name"],
                "session_name": item["session_name"],
                "supervisor1_name": item["s1"],
                "supervisor2_name": item["s2"],
                "supervisor3_name": item["s3"],
                "proctor_name": item["proctor"],
                "status": "valid",
            })

        valid_backups = []
        preview_backups = []
        for b in parsed_backups:
            if not b["is_registered"]:
                unregistered += 1
                reason = f"Guru '{b['teacher_name']}' belum ditetapkan sebagai Pengawas Ujian untuk paket '{target_exam['title']}'."
                warnings.append(f"Cadangan baris {b['row_num']}: Bukan Pengawas Terpilih — {reason}")
                preview_backups.append({
                    "row_num": b["row_num"],
                    "exam_date": b["exam_date"],
                    "session_name": b["session_name"],
                    "teacher_name": b["teacher_name"],
                    "order_num": b["order_num"],
                    "notes": b["notes"],
                    "status": "unregistered",
                    "reason": reason,
                })
                continue

            key = (b["exam_date"], b["session_name"])
            t_low = b["teacher_name"].strip().lower()
            occ = room_occupants.get(key, {})
            b_occ = backup_occupants.get(key, {})
            clash_info = occ.get(t_low)
            clash_reason = None
            if clash_info:
                clash_room, occ_eid, occ_title = clash_info
                pkg_note = f" (Paket: '{occ_title}')" if occ_eid != eid else ""
                clash_reason = f"'{b['teacher_name']}' sudah mengawas di '{clash_room}'{pkg_note} pada {b['exam_date']} {b['session_name']}."
            elif t_low in b_occ and b_occ[t_low][0] != eid:
                _, b_title = b_occ[t_low]
                clash_reason = f"'{b['teacher_name']}' sudah menjadi Pengawas Cadangan pada Paket '{b_title}' di {b['exam_date']} {b['session_name']}."

            if clash_reason:
                conflicts += 1
                warnings.append(f"Cadangan baris {b['row_num']}: Bentrok — {clash_reason}")
                preview_backups.append({
                    "row_num": b["row_num"],
                    "exam_date": b["exam_date"],
                    "session_name": b["session_name"],
                    "teacher_name": b["teacher_name"],
                    "order_num": b["order_num"],
                    "notes": b["notes"],
                    "status": "conflict",
                    "reason": clash_reason,
                })
                continue

            backup_occupants.setdefault(key, {})[t_low] = (eid, target_exam["title"])
            valid_backups.append(b)
            preview_backups.append({
                "row_num": b["row_num"],
                "exam_date": b["exam_date"],
                "session_name": b["session_name"],
                "teacher_name": b["teacher_name"],
                "order_num": b["order_num"],
                "notes": b["notes"],
                "status": "valid",
            })

        # 5. Jika mode Pratinjau (dry_run=True), kembalikan hasil validasi tanpa mengubah DB
        if dry_run:
            return {
                "success": True,
                "dry_run": True,
                "exam_id": eid,
                "exam_title": target_exam["title"],
                "message": (
                    f"Pratinjau selesai untuk '{target_exam['title']}': {len(valid_assignments)} jadwal ruang & {len(valid_backups)} pengawas cadangan siap disimpan "
                    f"({conflicts} bentrok, {unregistered} bukan pengawas terpilih, {skipped} dilewati)."
                ),
                "summary": {
                    "assignments_saved": len(valid_assignments),
                    "backups_saved": len(valid_backups),
                    "skipped": skipped,
                    "conflicts": conflicts,
                    "unregistered": unregistered,
                    "dates_affected": sorted(imported_dates),
                },
                "preview_assignments": preview_assignments[:100],
                "preview_backups": preview_backups[:50],
                "warnings": warnings[:30],
            }

        if not valid_assignments and not valid_backups:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Tidak ada baris jadwal yang dapat disimpan. "
                    f"Ditemukan {unregistered} baris berisi guru yang belum ditetapkan sebagai Pengawas Ujian dan {conflicts} baris bentrok."
                ),
            )

        # 6. Simpan ke Database khusus exam_id ini (dry_run=False) — tidak menyentuh paket ujian lain
        if replace_existing and imported_dates:
            placeholders = ",".join(["%s"] * len(imported_dates))
            cursor.execute(
                f"DELETE FROM cbt_supervisor_assignments WHERE exam_id = %s AND exam_date IN ({placeholders})",
                (eid, *imported_dates),
            )
            cursor.execute(
                f"DELETE FROM cbt_backup_supervisors WHERE exam_id = %s AND exam_date IN ({placeholders})",
                (eid, *imported_dates),
            )

        for item in valid_assignments:
            cursor.execute("""
                INSERT INTO cbt_supervisor_assignments (
                    exam_id, exam_date, room_name, session_name,
                    supervisor1_name, supervisor2_name, supervisor3_name, proctor_name, notes
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (exam_id, exam_date, room_name, session_name) DO UPDATE SET
                    supervisor1_name = EXCLUDED.supervisor1_name,
                    supervisor2_name = EXCLUDED.supervisor2_name,
                    supervisor3_name = EXCLUDED.supervisor3_name,
                    proctor_name = EXCLUDED.proctor_name,
                    notes = EXCLUDED.notes
            """, (
                eid, item["exam_date"], item["room_name"], item["session_name"],
                item["s1"], item["s2"], item["s3"], item["proctor"], item["notes"],
            ))

        for b in valid_backups:
            cursor.execute("""
                INSERT INTO cbt_backup_supervisors (exam_id, exam_date, session_name, teacher_name, order_num, notes)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (exam_id, exam_date, session_name, teacher_name) DO UPDATE SET
                    order_num = EXCLUDED.order_num,
                    notes = EXCLUDED.notes
            """, (eid, b["exam_date"], b["session_name"], b["teacher_name"], b["order_num"], b["notes"]))

        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Gagal mengimpor jadwal pengawas: {str(e)}")
    finally:
        db.close()

    return {
        "success": True,
        "dry_run": False,
        "exam_id": eid,
        "exam_title": target_exam["title"],
        "message": (
            f"Jadwal pengawas untuk '{target_exam['title']}' berhasil diimpor! {len(valid_assignments)} penugasan ruang & {len(valid_backups)} pengawas cadangan tersimpan "
            f"({conflicts} bentrok, {unregistered} bukan pengawas terpilih, {skipped} dilewati)."
        ),
        "summary": {
            "assignments_saved": len(valid_assignments),
            "backups_saved": len(valid_backups),
            "skipped": skipped,
            "conflicts": conflicts,
            "unregistered": unregistered,
            "dates_affected": sorted(imported_dates),
        },
        "warnings": warnings[:30],
    }

@router.post("/supervisors")
def assign_supervisor(req: SupervisorAssignmentRequest, current_user: dict = Depends(require_admin)):
    db = get_db()
    try:
        cursor = db.cursor()
        resolved_exam_id = req.exam_id
        if req.id and resolved_exam_id is None:
            cursor.execute("SELECT exam_id FROM cbt_supervisor_assignments WHERE id = %s", (req.id,))
            ex_row = cursor.fetchone()
            if ex_row and ex_row[0] is not None:
                resolved_exam_id = ex_row[0]

        target_exam = _require_target_exam(cursor, resolved_exam_id)
        eid = target_exam["id"]
        sup_lookup = _require_active_selected_supervisors(cursor, eid)

        raw_s1 = req.supervisor1_name.strip() if req.supervisor1_name and req.supervisor1_name.strip() else None
        raw_s2 = req.supervisor2_name.strip() if req.supervisor2_name and req.supervisor2_name.strip() else None
        raw_s3 = req.supervisor3_name.strip() if req.supervisor3_name and req.supervisor3_name.strip() else None
        proctor = req.proctor_name.strip() if req.proctor_name and req.proctor_name.strip() else None
        notes = req.notes.strip() if req.notes and req.notes.strip() else None

        if not any([raw_s1, raw_s2, raw_s3]):
            raise HTTPException(
                status_code=400,
                detail="Pilih minimal satu pengawas ruang dari daftar Pengawas Ujian yang telah ditetapkan."
            )

        def _validate_selected(raw_name: Optional[str]) -> Optional[str]:
            if not raw_name:
                return None
            matched = _match_teacher(sup_lookup, name=raw_name, nip=raw_name, email=raw_name)
            if not matched:
                raise HTTPException(
                    status_code=400,
                    detail=f"Guru '{raw_name}' belum ditetapkan sebagai Pengawas Ujian untuk paket '{target_exam['title']}'. Silakan pilih guru tersebut terlebih dahulu di menu 'Pengawas Ujian'."
                )
            return matched["name"]

        s1 = _validate_selected(raw_s1)
        s2 = _validate_selected(raw_s2)
        s3 = _validate_selected(raw_s3)

        # 1. Validasi Bentrok Pengawas di Ruangan yang Sama
        non_empty_sups = [s for s in (s1, s2, s3) if s]
        if len(non_empty_sups) != len({s.lower() for s in non_empty_sups}):
            raise HTTPException(
                status_code=400,
                detail="Jadwal Bentrok: Guru yang sama tidak dapat dipilih lebih dari satu posisi di ruangan yang sama."
            )

        # Tentukan ID penugasan yang sedang diproses (khusus dalam paket ujian ini)
        target_id = req.id
        if not target_id:
            cursor.execute("""
                SELECT id FROM cbt_supervisor_assignments
                WHERE exam_id = %s AND exam_date = %s AND room_name = %s AND session_name = %s
            """, (eid, req.exam_date, req.room_name, req.session_name))
            existing_row = cursor.fetchone()
            if existing_row:
                target_id = existing_row[0]

        # 2. Validasi Bentrok Guru Mengawas di Ruangan Lain (termasuk lintas paket aktif/draft)
        for tch in non_empty_sups:
            if target_id is not None:
                cursor.execute("""
                    SELECT a.room_name, a.exam_id, e.title AS exam_title
                    FROM cbt_supervisor_assignments a
                    JOIN cbt_exams e ON a.exam_id = e.id
                    WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
                      AND a.exam_date = %s AND a.session_name = %s
                      AND a.id != %s
                      AND (a.supervisor1_name = %s OR a.supervisor2_name = %s OR a.supervisor3_name = %s)
                    LIMIT 1
                """, (req.exam_date, req.session_name, target_id, tch, tch, tch))
            else:
                cursor.execute("""
                    SELECT a.room_name, a.exam_id, e.title AS exam_title
                    FROM cbt_supervisor_assignments a
                    JOIN cbt_exams e ON a.exam_id = e.id
                    WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
                      AND a.exam_date = %s AND a.session_name = %s
                      AND (a.supervisor1_name = %s OR a.supervisor2_name = %s OR a.supervisor3_name = %s)
                    LIMIT 1
                """, (req.exam_date, req.session_name, tch, tch, tch))
            clash_room = cursor.fetchone()
            if clash_room:
                pkg_note = f" pada Paket '{clash_room['exam_title']}'" if clash_room["exam_id"] != eid else ""
                raise HTTPException(
                    status_code=400,
                    detail=f"Jadwal Bentrok: Guru '{tch}' sudah ditugaskan mengawas di ruangan '{clash_room['room_name']}'{pkg_note} pada {req.session_name} ({req.exam_date}). Satu pengawas tidak dapat mengawas di lebih dari satu ruangan pada sesi yang sama."
                )

            # 3. Validasi Bentrok Pengawas Ruang vs Pengawas Cadangan (termasuk lintas paket aktif/draft)
            cursor.execute("""
                SELECT b.order_num, b.exam_id, e.title AS exam_title
                FROM cbt_backup_supervisors b
                JOIN cbt_exams e ON b.exam_id = e.id
                WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
                  AND b.exam_date = %s AND b.session_name = %s AND b.teacher_name = %s
                LIMIT 1
            """, (req.exam_date, req.session_name, tch))
            clash_backup = cursor.fetchone()
            if clash_backup:
                pkg_note = f" (Paket: '{clash_backup['exam_title']}')" if clash_backup["exam_id"] != eid else ""
                raise HTTPException(
                    status_code=400,
                    detail=f"Jadwal Bentrok: Guru '{tch}' sudah terdaftar sebagai Pengawas Cadangan {clash_backup['order_num']}{pkg_note} pada {req.session_name} ({req.exam_date}). Harap batalkan tugas cadangannya terlebih dahulu jika ingin menugaskannya di ruangan."
                )

        if req.id:
            cursor.execute("""
                UPDATE cbt_supervisor_assignments
                SET exam_id = %s, exam_date = %s, room_name = %s, session_name = %s,
                    supervisor1_name = %s, supervisor2_name = %s, supervisor3_name = %s, proctor_name = %s, notes = %s
                WHERE id = %s
            """, (eid, req.exam_date, req.room_name, req.session_name, s1, s2, s3, proctor, notes, req.id))
        else:
            if target_id:
                cursor.execute("""
                    UPDATE cbt_supervisor_assignments
                    SET supervisor1_name = %s, supervisor2_name = %s, supervisor3_name = %s, proctor_name = %s, notes = %s
                    WHERE id = %s
                """, (s1, s2, s3, proctor, notes, target_id))
            else:
                cursor.execute("""
                    INSERT INTO cbt_supervisor_assignments
                    (exam_id, exam_date, room_name, session_name, supervisor1_name, supervisor2_name, supervisor3_name, proctor_name, notes)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (eid, req.exam_date, req.room_name, req.session_name, s1, s2, s3, proctor, notes))

        db.commit()
    finally:
        db.close()
    return {"success": True, "exam_id": eid, "message": f"Penugasan Pengawas Ruang untuk '{target_exam['title']}' berhasil disimpan!"}

@router.delete("/supervisors/{assignment_id}")
def delete_supervisor_assignment(assignment_id: int, current_user: dict = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("DELETE FROM cbt_supervisor_assignments WHERE id = ?", (assignment_id,))
    db.commit()
    db.close()
    return {"success": True, "message": "Tugas pengawas ruang berhasil dihapus."}

@router.post("/supervisors/backups")
def add_backup_supervisor(req: BackupSupervisorRequest, current_user: dict = Depends(require_admin)):
    db = get_db()
    try:
        cursor = db.cursor()
        resolved_exam_id = req.exam_id
        if req.id and resolved_exam_id is None:
            cursor.execute("SELECT exam_id FROM cbt_backup_supervisors WHERE id = %s", (req.id,))
            ex_row = cursor.fetchone()
            if ex_row and ex_row[0] is not None:
                resolved_exam_id = ex_row[0]

        target_exam = _require_target_exam(cursor, resolved_exam_id)
        eid = target_exam["id"]
        sup_lookup = _require_active_selected_supervisors(cursor, eid)

        raw_tch = (req.teacher_name or "").strip()
        if not raw_tch:
            raise HTTPException(status_code=400, detail="Nama guru pengawas cadangan wajib dipilih.")
        matched = _match_teacher(sup_lookup, name=raw_tch, nip=raw_tch, email=raw_tch)
        if not matched:
            raise HTTPException(
                status_code=400,
                detail=f"Guru '{raw_tch}' belum ditetapkan sebagai Pengawas Ujian untuk paket '{target_exam['title']}'. Silakan pilih guru tersebut terlebih dahulu di menu 'Pengawas Ujian'."
            )
        tch = matched["name"]

        # 1. Validasi Bentrok Guru Sedang Mengawas di Ruangan pada Sesi Tersebut (termasuk lintas paket aktif/draft)
        cursor.execute("""
            SELECT a.room_name, a.exam_id, e.title AS exam_title
            FROM cbt_supervisor_assignments a
            JOIN cbt_exams e ON a.exam_id = e.id
            WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
              AND a.exam_date = %s AND a.session_name = %s
              AND (a.supervisor1_name = %s OR a.supervisor2_name = %s OR a.supervisor3_name = %s)
            LIMIT 1
        """, (req.exam_date, req.session_name, tch, tch, tch))
        clash_room = cursor.fetchone()
        if clash_room:
            pkg_note = f" pada Paket '{clash_room['exam_title']}'" if clash_room["exam_id"] != eid else ""
            raise HTTPException(
                status_code=400,
                detail=f"Jadwal Bentrok: Guru '{tch}' sedang bertugas mengawas di ruangan '{clash_room['room_name']}'{pkg_note} pada {req.session_name} ({req.exam_date}). Tidak dapat ditugaskan sebagai pengawas cadangan pada sesi yang sama."
            )

        # 2. Validasi Bentrok Guru Sudah Terdaftar Sebagai Cadangan pada Sesi Tersebut (termasuk lintas paket aktif/draft)
        if req.id is not None:
            cursor.execute("""
                SELECT b.order_num, b.exam_id, e.title AS exam_title
                FROM cbt_backup_supervisors b
                JOIN cbt_exams e ON b.exam_id = e.id
                WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
                  AND b.exam_date = %s AND b.session_name = %s AND b.teacher_name = %s
                  AND b.id != %s
                LIMIT 1
            """, (req.exam_date, req.session_name, tch, req.id))
        else:
            cursor.execute("""
                SELECT b.order_num, b.exam_id, e.title AS exam_title
                FROM cbt_backup_supervisors b
                JOIN cbt_exams e ON b.exam_id = e.id
                WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
                  AND b.exam_date = %s AND b.session_name = %s AND b.teacher_name = %s
                LIMIT 1
            """, (req.exam_date, req.session_name, tch))
        clash_backup = cursor.fetchone()
        if clash_backup:
            pkg_note = f" (Paket: '{clash_backup['exam_title']}')" if clash_backup["exam_id"] != eid else ""
            raise HTTPException(
                status_code=400,
                detail=f"Jadwal Bentrok: Guru '{tch}' sudah terdaftar sebagai Cadangan {clash_backup['order_num']}{pkg_note} pada {req.session_name} ({req.exam_date})."
            )

        if req.id:
            cursor.execute("""
                UPDATE cbt_backup_supervisors
                SET exam_id = %s, exam_date = %s, session_name = %s, teacher_name = %s, order_num = %s, notes = %s
                WHERE id = %s
            """, (eid, req.exam_date, req.session_name, tch, req.order_num, req.notes, req.id))
            msg = f"Pengawas cadangan '{tch}' untuk '{target_exam['title']}' berhasil diperbarui!"
        else:
            cursor.execute("""
                INSERT INTO cbt_backup_supervisors (exam_id, exam_date, session_name, teacher_name, order_num, notes)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (eid, req.exam_date, req.session_name, tch, req.order_num, req.notes))
            msg = f"Pengawas cadangan '{tch}' untuk '{target_exam['title']}' berhasil ditambahkan!"
        db.commit()
        return {"success": True, "exam_id": eid, "message": msg}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Gagal menambahkan pengawas cadangan: {str(e)}")
    finally:
        db.close()

@router.delete("/supervisors/backups/{backup_id}")
def delete_backup_supervisor(backup_id: int, current_user: dict = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("DELETE FROM cbt_backup_supervisors WHERE id = ?", (backup_id,))
    db.commit()
    db.close()
    return {"success": True, "message": "Pengawas cadangan berhasil dihapus."}

@router.delete("/supervisors/clear-all")
def clear_all_supervisors(
    exam_id: Optional[int] = None,
    exam_date: Optional[str] = None,
    current_user: dict = Depends(require_admin),
):
    db = get_db()
    try:
        cursor = db.cursor()
        target_exam = _require_target_exam(cursor, exam_id)
        eid = target_exam["id"]
        if exam_date:
            cursor.execute("DELETE FROM cbt_supervisor_assignments WHERE exam_id = %s AND exam_date = %s", (eid, exam_date))
            cursor.execute("DELETE FROM cbt_backup_supervisors WHERE exam_id = %s AND exam_date = %s", (eid, exam_date))
            msg = f"Seluruh jadwal pengawas untuk '{target_exam['title']}' pada tanggal {exam_date} berhasil dikosongkan."
        else:
            cursor.execute("DELETE FROM cbt_supervisor_assignments WHERE exam_id = %s", (eid,))
            cursor.execute("DELETE FROM cbt_backup_supervisors WHERE exam_id = %s", (eid,))
            msg = f"Seluruh penugasan pengawas dan cadangan untuk '{target_exam['title']}' berhasil dikosongkan."
        db.commit()
    finally:
        db.close()
    return {"success": True, "exam_id": eid, "message": msg}

@router.get("/supervisors/exclusions")
def list_supervisor_exclusions(
    exam_id: Optional[int] = None,
    current_user: dict = Depends(require_admin),
):
    """Daftar aturan pengecualian / pengkondisian jadwal pengawas untuk paket ujian tertentu."""
    db = get_db()
    try:
        cursor = db.cursor()
        target_exam, _ = _resolve_target_exam(cursor, exam_id, require_manageable=False)
        if not target_exam:
            return {"success": True, "exam_id": None, "exclusions": []}
        eid = target_exam["id"]
        cursor.execute(
            """
            SELECT id, exam_id, teacher_name, rule_type, exam_date, day_of_week, session_name, reason, created_at
            FROM cbt_supervisor_exclusions
            WHERE exam_id = %s
            ORDER BY id DESC
            """,
            (eid,),
        )
        rows = [dict(r) for r in cursor.fetchall()]
    finally:
        db.close()
    return {"success": True, "exam_id": eid, "exclusions": rows}


@router.post("/supervisors/exclusions")
def add_supervisor_exclusion(
    req: SupervisorExclusionCreateRequest,
    current_user: dict = Depends(require_admin),
):
    """Menambahkan aturan pengecualian (mis. Guru A jangan dijadwalkan pada Senin Sesi 1) untuk paket ujian tertentu."""
    db = get_db()
    try:
        cursor = db.cursor()
        target_exam = _require_target_exam(cursor, req.exam_id)
        eid = target_exam["id"]
        sup_lookup = _require_active_selected_supervisors(cursor, eid)

        raw_t = (req.teacher_name or "").strip()
        matched = _match_teacher(sup_lookup, name=raw_t, nip=raw_t, email=raw_t)
        if not matched:
            raise HTTPException(
                status_code=400,
                detail=f"Guru '{raw_t}' belum ditetapkan sebagai Pengawas Ujian untuk paket '{target_exam['title']}'.",
            )
        teacher_name = matched["name"]

        # Pengkondisian hanya berdasarkan TANGGAL yang ada pada jadwal paket ujian ini
        rule_type = "date"
        parsed_d = _parse_import_date(req.exam_date)
        if not parsed_d:
            raise HTTPException(status_code=400, detail="Pilih tanggal pengecualian yang valid (format YYYY-MM-DD).")
        exam_dates_allowed = _get_exam_available_dates(cursor, target_exam)
        if exam_dates_allowed and parsed_d not in exam_dates_allowed:
            raise HTTPException(
                status_code=400,
                detail=f"Tanggal {parsed_d} tidak termasuk dalam jadwal paket ujian '{target_exam['title']}'.",
            )
        exam_date_val = parsed_d
        day_of_week_val = _date_to_id_weekday(parsed_d)

        raw_sess = (req.session_name or "ALL").strip()
        if raw_sess.upper() == "ALL" or raw_sess.lower() == "semua sesi":
            session_name = "ALL"
        else:
            cursor.execute("SELECT session_name FROM cbt_sessions")
            sess_canon = {_norm_cell_str(s[0]).lower(): _norm_cell_str(s[0]) for s in cursor.fetchall() if s[0]}
            session_name = sess_canon.get(raw_sess.lower(), raw_sess)

        reason = (req.reason or "").strip() or None

        cursor.execute(
            """
            SELECT id FROM cbt_supervisor_exclusions
            WHERE exam_id = %s AND teacher_name = %s AND rule_type = %s
              AND COALESCE(exam_date, '') = %s AND COALESCE(day_of_week, '') = %s AND session_name = %s
            LIMIT 1
            """,
            (eid, teacher_name, rule_type, exam_date_val or "", day_of_week_val or "", session_name),
        )
        if cursor.fetchone():
            raise HTTPException(status_code=400, detail="Aturan pengecualian yang sama sudah terdaftar untuk guru ini.")

        cursor.execute(
            """
            INSERT INTO cbt_supervisor_exclusions
            (exam_id, teacher_name, rule_type, exam_date, day_of_week, session_name, reason)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id, exam_id, teacher_name, rule_type, exam_date, day_of_week, session_name, reason, created_at
            """,
            (eid, teacher_name, rule_type, exam_date_val, day_of_week_val, session_name, reason),
        )
        created = dict(cursor.fetchone())
        db.commit()
    finally:
        db.close()

    return {"success": True, "message": f"Aturan pengecualian untuk '{teacher_name}' berhasil ditambahkan.", "exclusion": created}


@router.delete("/supervisors/exclusions/{exclusion_id}")
def delete_supervisor_exclusion(
    exclusion_id: int,
    current_user: dict = Depends(require_admin),
):
    """Menghapus satu aturan pengecualian jadwal pengawas."""
    db = get_db()
    try:
        cursor = db.cursor()
        cursor.execute("DELETE FROM cbt_supervisor_exclusions WHERE id = %s", (exclusion_id,))
        db.commit()
    finally:
        db.close()
    return {"success": True, "message": "Aturan pengecualian berhasil dihapus."}


def _time_to_min(t: Optional[str]) -> Optional[int]:
    try:
        hh, mm = str(t).strip()[:5].split(":")
        return int(hh) * 60 + int(mm)
    except Exception:
        return None


def _compute_slot_participants(
    cursor, eid: int, dates: list[str], rooms: list[str], session_rows: list[dict]
) -> tuple[dict[tuple[str, str, str], int], bool]:
    """
    Menghitung jumlah peserta yang BENAR-BENAR ujian di setiap (tanggal, sesi, ruangan) untuk paket `eid`:
    siswa yang dialokasikan di ruangan/sesi tersebut DAN kelasnya menjadi sasaran mapel paket ini
    yang waktunya bertepatan dengan sesi tersebut.
    Mengembalikan (peta_jumlah_peserta, data_tersedia). Jika belum ada alokasi siswa sama sekali,
    data_tersedia = False sehingga pemanggil memakai jumlah pengawas default.
    """
    import json as _json

    cursor.execute("SELECT room_name, session_name, class_name FROM cbt_student_allocations")
    allocs = [dict(r) for r in cursor.fetchall()]
    if not allocs:
        return {}, False

    d_placeholders = ",".join(["%s"] * len(dates))
    cursor.execute(
        f"""
        SELECT exam_date, start_time, end_time, target_classes
        FROM cbt_exam_subjects
        WHERE exam_id = %s AND exam_date IN ({d_placeholders})
        """,
        (eid, *dates),
    )
    subjects = [dict(r) for r in cursor.fetchall()]

    # Roster per (ruangan, sesi) mengikuti logika halaman pengawas ruang
    by_room: dict[str, list[dict]] = {}
    for a in allocs:
        by_room.setdefault((a.get("room_name") or "").strip(), []).append(a)

    def roster(rm: str, sess: str) -> list[dict]:
        # Sama dengan logika halaman Pengawas Ruang: siswa sesi ini + siswa "Semua Sesi";
        # jika ruangan tidak punya alokasi khusus sesi ini, seluruh siswa ruangan dianggap hadir.
        items = by_room.get(rm, [])
        has_sess = any((a.get("session_name") or "").strip() == sess for a in items)
        if not has_sess:
            return items
        return [a for a in items if (a.get("session_name") or "").strip() in (sess, "", "Semua Sesi")]

    result: dict[tuple[str, str, str], int] = {}
    for d in dates:
        subs_today = [s for s in subjects if s.get("exam_date") == d]
        if not subs_today:
            # Belum ada mapel terjadwal di tanggal ini -> tidak bisa dihitung, pakai jumlah pengawas default
            continue
        for srow in session_rows:
            sess = srow["session_name"]
            s_start, s_end = _time_to_min(srow.get("start_time")), _time_to_min(srow.get("end_time"))

            # Mapel paket ini yang waktunya bertepatan dengan sesi
            target_all = False
            target_classes: set[str] = set()
            for sub in subs_today:
                b_start, b_end = _time_to_min(sub.get("start_time")), _time_to_min(sub.get("end_time"))
                if s_start is not None and b_start is not None:
                    e1 = s_end if s_end is not None else s_start + 1
                    e2 = b_end if b_end is not None else b_start + 1
                    if not (b_start < e1 and e2 > s_start):
                        continue
                try:
                    t_cls = _json.loads(sub.get("target_classes") or "[]")
                except Exception:
                    t_cls = []
                if not t_cls or any(str(c).strip().lower() == "all" for c in t_cls):
                    target_all = True
                else:
                    target_classes.update(str(c).strip().lower() for c in t_cls)

            for rm in rooms:
                people = roster(rm, sess)
                if target_all:
                    cnt = len(people)
                else:
                    cnt = sum(1 for p in people if (p.get("class_name") or "").strip().lower() in target_classes)
                result[(d, sess, rm)] = cnt
    return result, True


@router.post("/supervisors/auto-assign")
def auto_assign_supervisors(req: AutoAssignSupervisorsRequest, current_user: dict = Depends(require_admin)):
    db = get_db()
    try:
        cursor = db.cursor()

        # 0. Prasyarat wajib: paket ujian & daftar guru Pengawas Ujian untuk paket tersebut harus tersedia
        target_exam = _require_target_exam(cursor, req.exam_id)
        eid = target_exam["id"]
        sup_lookup = _require_active_selected_supervisors(cursor, eid)

        # 1. Tentukan tanggal ujian milik paket ujian ini yang akan di-plot
        dates = req.exam_dates
        if not dates or len(dates) == 0:
            dates = _get_exam_available_dates(cursor, target_exam)
        if not dates:
            dates = [datetime.now().strftime("%Y-%m-%d")]

        # 2. Ambil master Ruangan
        cursor.execute("SELECT name FROM cbt_rooms ORDER BY name ASC")
        rooms = [r[0] for r in cursor.fetchall()]
        if not rooms:
            raise HTTPException(status_code=400, detail="Belum ada Ruang Lab yang terdaftar. Tambahkan ruang lab terlebih dahulu.")

        # 3. Ambil master Sesi
        cursor.execute("SELECT session_name, start_time, end_time FROM cbt_sessions ORDER BY start_time ASC")
        session_rows = [dict(r) for r in cursor.fetchall()]
        sessions = [r["session_name"] for r in session_rows]
        if not sessions:
            raise HTTPException(status_code=400, detail="Belum ada Sesi Ujian yang terdaftar. Tambahkan sesi terlebih dahulu.")

        # 4. Ambil daftar Guru khusus dari Pengawas Ujian terpilih pada paket ini (tanpa fallback ke seluruh guru)
        if req.selected_teachers and len(req.selected_teachers) > 0:
            validated_teachers = []
            for raw_t in req.selected_teachers:
                matched = _match_teacher(sup_lookup, name=raw_t, nip=raw_t, email=raw_t)
                if not matched:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Guru '{raw_t}' belum ditetapkan sebagai Pengawas Ujian untuk paket '{target_exam['title']}'. Silakan pilih guru tersebut terlebih dahulu di menu 'Pengawas Ujian'."
                    )
                if matched["name"] not in validated_teachers:
                    validated_teachers.append(matched["name"])
            teachers = validated_teachers
        else:
            teachers = [s["name"] for s in sup_lookup["supervisors"]]

        # 5. Parameter pembagian
        sup_per_room = min(max(req.supervisors_per_room, 1), 3)
        backup_count = max(req.backup_count_per_session, 0)

        # 5b. Kebutuhan pengawas per (tanggal, sesi, ruangan) berdasarkan jumlah peserta aktual:
        #     0 peserta -> tanpa pengawas, 1..batas -> 1 pengawas, > batas -> sup_per_room pengawas
        single_max = max(int(req.single_supervisor_max_participants or 0), 0)
        participants_map: dict[tuple[str, str, str], int] = {}
        participants_available = False
        if req.adjust_by_participants:
            participants_map, participants_available = _compute_slot_participants(
                cursor, eid, list(dates), rooms, session_rows
            )

        def slot_need(d: str, sess: str, rm: str) -> int:
            if not req.adjust_by_participants or not participants_available:
                return sup_per_room
            cnt = participants_map.get((d, sess, rm))
            if cnt is None:
                return sup_per_room
            if cnt <= 0:
                return 0
            if cnt <= single_max:
                return min(1, sup_per_room)
            return sup_per_room

        slot_needs = {(d, sess, rm): slot_need(d, sess, rm) for d in dates for sess in sessions for rm in rooms}

        # 6. Kumpulkan aturan pengecualian (tersimpan di DB + ad-hoc dari request)
        exclusion_rules: list[dict] = []
        if req.use_saved_exclusions:
            cursor.execute(
                """
                SELECT teacher_name, rule_type, exam_date, day_of_week, session_name, reason
                FROM cbt_supervisor_exclusions
                WHERE exam_id = %s
                """,
                (eid,),
            )
            exclusion_rules.extend([dict(r) for r in cursor.fetchall()])

        if req.exclusions:
            for ex_item in req.exclusions:
                matched = _match_teacher(sup_lookup, name=ex_item.teacher_name, nip=ex_item.teacher_name, email=ex_item.teacher_name)
                if not matched:
                    continue
                r_type = "date"
                exclusion_rules.append({
                    "teacher_name": matched["name"],
                    "rule_type": r_type,
                    "exam_date": _parse_import_date(ex_item.exam_date),
                    "day_of_week": _date_to_id_weekday(ex_item.exam_date or ""),
                    "session_name": (ex_item.session_name or "ALL").strip(),
                    "reason": ex_item.reason,
                })

        # Peta guru yang dikecualikan pada setiap slot (exam_date, session_name)
        excluded_map: dict[tuple[str, str], set[str]] = {}
        for d in dates:
            d_day = _date_to_id_weekday(d).lower()
            for sess in sessions:
                sess_low = sess.strip().lower()
                blocked_here: set[str] = set()
                for rule in exclusion_rules:
                    r_sess = (rule.get("session_name") or "ALL").strip()
                    sess_match = (r_sess.upper() == "ALL" or r_sess.lower() == "semua sesi" or r_sess.lower() == sess_low)
                    if not sess_match:
                        continue
                    # Pengkondisian hanya berbasis tanggal jadwal ujian
                    if rule.get("exam_date") == d:
                        blocked_here.add(rule["teacher_name"].strip().lower())
                if blocked_here:
                    excluded_map[(d, sess)] = blocked_here

        # Muat guru yang sudah sibuk di paket ujian LAIN (aktif/draft) pada tanggal & sesi terpilih agar tidak bentrok lintas paket
        cross_pkg_busy: dict[tuple[str, str], set[str]] = {}
        d_placeholders = ",".join(["%s"] * len(dates))
        cursor.execute(f"""
            SELECT a.exam_date, a.session_name, a.supervisor1_name, a.supervisor2_name, a.supervisor3_name
            FROM cbt_supervisor_assignments a
            JOIN cbt_exams e ON a.exam_id = e.id
            WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
              AND a.exam_id != %s
              AND a.exam_date IN ({d_placeholders})
        """, (eid, *dates))
        for r in cursor.fetchall():
            k = (r["exam_date"], r["session_name"])
            for sf in ("supervisor1_name", "supervisor2_name", "supervisor3_name"):
                if r.get(sf):
                    cross_pkg_busy.setdefault(k, set()).add(r[sf].strip().lower())
        cursor.execute(f"""
            SELECT b.exam_date, b.session_name, b.teacher_name
            FROM cbt_backup_supervisors b
            JOIN cbt_exams e ON b.exam_id = e.id
            WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
              AND b.exam_id != %s
              AND b.exam_date IN ({d_placeholders})
        """, (eid, *dates))
        for r in cursor.fetchall():
            k = (r["exam_date"], r["session_name"])
            if r.get("teacher_name"):
                cross_pkg_busy.setdefault(k, set()).add(r["teacher_name"].strip().lower())

        # 7. Algoritma Multi-Trial Fair & Anti-Monotony Optimizer
        # Memaksimalkan: (1) keadilan beban total/ruang/harian, (2) rotasi ruangan agar tidak monoton,
        # (3) variasi pasangan Pengawas 1 & Pengawas 2 agar tidak monoton, serta menghormati pengecualian.
        NUM_TRIALS = 15
        best_trial = None

        for _ in range(NUM_TRIALS):
            total_duty = {t: 0 for t in teachers}
            room_duty = {t: 0 for t in teachers}
            backup_duty = {t: 0 for t in teachers}
            daily_duty: dict[tuple[str, str], int] = {}
            room_visits: dict[tuple[str, str], int] = {}
            last_room: dict[str, Optional[str]] = {t: None for t in teachers}
            pair_counts: dict[tuple[str, str], int] = {}

            trial_rooms: list[tuple[str, str, str, str, Optional[str], Optional[str]]] = []
            trial_backups: list[tuple[str, str, str, int]] = []
            trial_shortages: list[str] = []
            unfilled_slots = 0

            for d in dates:
                for sess in sessions:
                    assigned_this_session = (
                        set(cross_pkg_busy.get((d, sess), set()))
                        | set(excluded_map.get((d, sess), set()))
                    )

                    # Acak urutan ruangan tiap sesi agar rotasi ruangan tidak bias urutan alfabet
                    rooms_order = list(rooms)
                    random.shuffle(rooms_order)

                    # A. Plotting Pengawas Ruangan
                    for rm in rooms_order:
                        need = slot_needs.get((d, sess, rm), sup_per_room)
                        if need <= 0:
                            # Ruangan kosong pada sesi ini (tidak ada peserta) -> tidak perlu pengawas
                            continue
                        chosen_supervisors: list[str] = []
                        for _slot in range(need):
                            candidates = [
                                t for t in teachers
                                if t.strip().lower() not in assigned_this_session
                            ]
                            if not candidates:
                                unfilled_slots += 1
                                break

                            best_cand = None
                            best_cost = None
                            for t in candidates:
                                pair_pen = sum(
                                    pair_counts.get((min(t, p), max(t, p)), 0)
                                    for p in chosen_supervisors
                                )
                                r_visits = room_visits.get((t, rm), 0)
                                consec_pen = 1 if last_room.get(t) == rm else 0
                                d_cnt = daily_duty.get((t, d), 0)

                                cost = (
                                    total_duty[t] * 120.0
                                    + room_duty[t] * 30.0
                                    + d_cnt * 20.0
                                    + pair_pen * 80.0
                                    + r_visits * 55.0
                                    + consec_pen * 40.0
                                    + random.random() * 2.5
                                )
                                if best_cost is None or cost < best_cost:
                                    best_cost = cost
                                    best_cand = t

                            if best_cand is not None:
                                for prev_p in chosen_supervisors:
                                    pk = (min(best_cand, prev_p), max(best_cand, prev_p))
                                    pair_counts[pk] = pair_counts.get(pk, 0) + 1
                                chosen_supervisors.append(best_cand)
                                assigned_this_session.add(best_cand.strip().lower())
                                total_duty[best_cand] += 1
                                room_duty[best_cand] += 1
                                daily_duty[(best_cand, d)] = daily_duty.get((best_cand, d), 0) + 1
                                room_visits[(best_cand, rm)] = room_visits.get((best_cand, rm), 0) + 1
                                last_room[best_cand] = rm

                        if len(chosen_supervisors) < need:
                            trial_shortages.append(
                                f"{d} ({sess}) — {rm}: hanya terisi {len(chosen_supervisors)}/{need} pengawas."
                            )

                        s1 = chosen_supervisors[0] if len(chosen_supervisors) > 0 else "-"
                        s2 = chosen_supervisors[1] if len(chosen_supervisors) > 1 else None
                        s3 = chosen_supervisors[2] if len(chosen_supervisors) > 2 else None
                        trial_rooms.append((d, rm, sess, s1, s2, s3))

                    # B. Plotting Pengawas Cadangan / Standby (Sekretariat Panitia)
                    #    Dilewati jika seluruh ruangan pada sesi ini kosong (tidak ada ujian berlangsung)
                    session_active = any(slot_needs.get((d, sess, r), sup_per_room) > 0 for r in rooms)
                    if backup_count > 0 and session_active:
                        for b_idx in range(1, backup_count + 1):
                            backup_avail = [
                                t for t in teachers
                                if t.strip().lower() not in assigned_this_session
                            ]
                            if not backup_avail:
                                break
                            chosen_backup = min(
                                backup_avail,
                                key=lambda t: (
                                    total_duty[t] * 120.0
                                    + backup_duty[t] * 45.0
                                    + daily_duty.get((t, d), 0) * 20.0
                                    + random.random() * 2.5
                                ),
                            )
                            assigned_this_session.add(chosen_backup.strip().lower())
                            total_duty[chosen_backup] += 1
                            backup_duty[chosen_backup] += 1
                            daily_duty[(chosen_backup, d)] = daily_duty.get((chosen_backup, d), 0) + 1
                            trial_backups.append((d, sess, chosen_backup, b_idx))

            # Evaluasi kualitas jadwal hasil trial ini
            duties_vals = list(total_duty.values())
            spread = (max(duties_vals) - min(duties_vals)) if duties_vals else 0
            repeat_rooms = sum(max(0, c - 1) for c in room_visits.values())
            repeat_pairs = sum(max(0, c - 1) for c in pair_counts.values())
            daily_overload = sum(max(0, c - 1) for c in daily_duty.values())

            trial_score = (
                unfilled_slots * 10000
                + spread * 1000
                + repeat_pairs * 85
                + repeat_rooms * 55
                + daily_overload * 15
            )

            if best_trial is None or trial_score < best_trial["score"]:
                best_trial = {
                    "score": trial_score,
                    "rooms": trial_rooms,
                    "backups": trial_backups,
                    "duty_counts": total_duty,
                    "shortages": trial_shortages,
                    "metrics": {
                        "min_duty": min(duties_vals) if duties_vals else 0,
                        "max_duty": max(duties_vals) if duties_vals else 0,
                        "fairness_spread": spread,
                        "unique_pairs": len(pair_counts),
                        "repeated_pairs": repeat_pairs,
                        "repeated_rooms": repeat_rooms,
                        "exclusions_applied": len(exclusion_rules),
                    },
                }

        # 7b. Verifikasi akhir: pastikan tidak ada guru yang dikecualikan ikut terjadwal
        for d, rm, sess, s1, s2, s3 in best_trial["rooms"]:
            blocked = excluded_map.get((d, sess), set())
            for p in (s1, s2, s3):
                if p and p != "-" and p.strip().lower() in blocked:
                    raise HTTPException(status_code=500, detail=f"Validasi gagal: '{p}' dikecualikan pada {d} {sess}.")
        for d, sess, chosen_backup, _ in best_trial["backups"]:
            if chosen_backup.strip().lower() in excluded_map.get((d, sess), set()):
                raise HTTPException(status_code=500, detail=f"Validasi gagal: '{chosen_backup}' dikecualikan pada {d} {sess}.")

        # 8. Simpan jadwal terbaik ke PostgreSQL
        # Seluruh ruangan & sesi pada tanggal terpilih di-plot ulang, sehingga data cadangan lama
        # pada tanggal tersebut selalu dibersihkan agar tidak tersisa guru yang sudah dikecualikan.
        for d in dates:
            if req.replace_existing:
                cursor.execute("DELETE FROM cbt_supervisor_assignments WHERE exam_id = %s AND exam_date = %s", (eid, d))
            cursor.execute("DELETE FROM cbt_backup_supervisors WHERE exam_id = %s AND exam_date = %s", (eid, d))

        # Ruangan tanpa peserta pada sesi tertentu: hapus penugasan lama agar tidak tersisa
        for (d, sess, rm), need in slot_needs.items():
            if need <= 0:
                cursor.execute(
                    "DELETE FROM cbt_supervisor_assignments WHERE exam_id = %s AND exam_date = %s AND session_name = %s AND room_name = %s",
                    (eid, d, sess, rm),
                )

        for d, rm, sess, s1, s2, s3 in best_trial["rooms"]:
            p_cnt = participants_map.get((d, sess, rm)) if (req.adjust_by_participants and participants_available) else None
            slot_note = f"{p_cnt} peserta" if p_cnt is not None else None
            cursor.execute("""
                INSERT INTO cbt_supervisor_assignments
                (exam_id, exam_date, room_name, session_name, supervisor1_name, supervisor2_name, supervisor3_name, proctor_name, notes)
                VALUES (%s, %s, %s, %s, %s, %s, %s, NULL, %s)
                ON CONFLICT (exam_id, exam_date, room_name, session_name) DO UPDATE SET
                    supervisor1_name = EXCLUDED.supervisor1_name,
                    supervisor2_name = EXCLUDED.supervisor2_name,
                    supervisor3_name = EXCLUDED.supervisor3_name,
                    proctor_name = NULL,
                    notes = EXCLUDED.notes
            """, (eid, d, rm, sess, s1, s2, s3, slot_note))

        for d, sess, chosen_backup, b_idx in best_trial["backups"]:
            cursor.execute("""
                INSERT INTO cbt_backup_supervisors
                (exam_id, exam_date, session_name, teacher_name, order_num, notes)
                VALUES (%s, %s, %s, %s, %s, 'Pengawas Cadangan (Standby Sekretariat)')
                ON CONFLICT (exam_id, exam_date, session_name, teacher_name) DO UPDATE SET
                    order_num = EXCLUDED.order_num,
                    notes = EXCLUDED.notes
            """, (eid, d, sess, chosen_backup, b_idx))

        db.commit()
    finally:
        db.close()

    m = dict(best_trial["metrics"])
    total_room_assignments = len(best_trial["rooms"])
    total_backups_assigned = len(best_trial["backups"])
    duty_counts = best_trial["duty_counts"]
    shortages = best_trial["shortages"]

    adjusted = bool(req.adjust_by_participants and participants_available)
    m["participants_adjusted"] = adjusted
    m["participants_data_available"] = participants_available
    m["single_supervisor_max_participants"] = single_max
    m["rooms_empty"] = sum(1 for v in slot_needs.values() if v <= 0) if adjusted else 0
    m["rooms_reduced"] = sum(1 for v in slot_needs.values() if 0 < v < sup_per_room) if adjusted else 0
    m["rooms_full"] = sum(1 for v in slot_needs.values() if v >= sup_per_room)

    summary_note = (
        f"Beban merata {m['min_duty']}–{m['max_duty']} sesi/guru, "
        f"{m['unique_pairs']} kombinasi pasangan pengawas, "
        f"{m['exclusions_applied']} aturan pengecualian diterapkan."
    )
    if adjusted:
        summary_note += (
            f" Penyesuaian peserta: {m['rooms_reduced']} ruang cukup 1 pengawas, "
            f"{m['rooms_empty']} ruang kosong tanpa pengawas."
        )
    elif req.adjust_by_participants and not participants_available:
        summary_note += " Data alokasi siswa belum ada, sehingga seluruh ruangan memakai jumlah pengawas default."
    if shortages:
        summary_note += f" ({len(shortages)} slot kekurangan pengawas karena keterbatasan guru tersedia)."

    return {
        "success": True,
        "exam_id": eid,
        "exam_title": target_exam["title"],
        "message": (
            f"Berhasil menjadwalkan {len(teachers)} pengawas terpilih untuk '{target_exam['title']}' "
            f"({total_room_assignments} ruangan, {total_backups_assigned} cadangan). {summary_note}"
        ),
        "total_room_assignments": total_room_assignments,
        "total_backups_assigned": total_backups_assigned,
        "duty_counts": duty_counts,
        "quality_metrics": m,
        "shortage_warnings": shortages[:20],
    }

# -------------------------------------------------------------
# 5. MATRIKS JADWAL MATA PELAJARAN SAS
# -------------------------------------------------------------
@router.get("/matriks")
def list_matrix(current_user: dict = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("""
        SELECT m.*, b.title as bank_title, b.total_questions
        FROM cbt_sas_schedules m
        LEFT JOIN cbt_question_banks b ON m.bank_id = b.id
        ORDER BY m.exam_date ASC, m.period_number ASC
    """)
    matrix = [dict(row) for row in cursor.fetchall()]
    db.close()
    return {"success": True, "matrix": matrix}

@router.post("/matriks")
def create_matrix_item(req: SasMatrixRequest, current_user: dict = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("""
        INSERT INTO cbt_sas_schedules
        (exam_date, day_name, period_number, subject_name, grade, bank_id, duration_minutes, start_time, end_time)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (req.exam_date, req.day_name, req.period_number, req.subject_name, req.grade, req.bank_id, req.duration_minutes, req.start_time, req.end_time))
    db.commit()
    db.close()
    return {"success": True, "message": f"Mata pelajaran {req.subject_name} berhasil ditambahkan ke jadwal SAS!"}

@router.delete("/matriks/{item_id}")
def delete_matrix_item(item_id: int, current_user: dict = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("DELETE FROM cbt_sas_schedules WHERE id = ?", (item_id,))
    db.commit()
    db.close()
    return {"success": True, "message": "Jadwal berhasil dihapus."}


# -------------------------------------------------------------
# 6. PENGAWAS RUANGAN: PROKTORING, PRESENSI & BERITA ACARA
# -------------------------------------------------------------

class RoomProctorUnlockRequest(BaseModel):
    session_ids: Optional[List[int]] = None
    session_id: Optional[int] = None

class RoomProctorResetLoginRequest(BaseModel):
    session_id: int

class RoomProctorSubmitRequest(BaseModel):
    session_id: int

class RoomAttendanceItem(BaseModel):
    student_id: int
    student_name: str
    class_name: Optional[str] = None
    nisn: Optional[str] = None
    status: str = "H"  # 'H' (Hadir), 'I' (Izin), 'S' (Sakit), 'A' (Alpa)
    notes: Optional[str] = None

class SaveRoomAttendanceRequest(BaseModel):
    exam_date: str
    session_name: str
    room_name: str
    subject_name: Optional[str] = None
    attendances: List[RoomAttendanceItem]

class SaveRoomBeritaAcaraRequest(BaseModel):
    exam_date: str
    session_name: str
    room_name: str
    subject_name: Optional[str] = None
    total_registered: int = 0
    total_present: int = 0
    total_absent: int = 0
    absent_students: Optional[str] = None
    supervisor1_name: Optional[str] = None
    supervisor2_name: Optional[str] = None
    proctor_name: Optional[str] = None
    notes: Optional[str] = None


@router.get("/my-supervisor-status")
def get_my_supervisor_status(current_user: dict = Depends(get_current_user)):
    """
    Cek apakah user yang login memiliki penugasan sebagai Pengawas Ruangan atau Pengawas Cadangan.
    Digunakan oleh Sidebar untuk menentukan apakah menu Pengawas Ruangan harus ditampilkan atau disembunyikan.
    """
    db = get_db()
    cursor = db.cursor()

    role = (current_user.get("role") or "").lower()
    is_admin = role in ("admin", "superadmin", "administrator", "staff")
    target_name = (current_user.get("name") or "").strip()

    # Cek apakah ada paket ujian SAS/sekolah yang sedang aktif
    cursor.execute("SELECT COUNT(*) FROM cbt_exams WHERE exam_type = 'sas' AND status = 'active'")
    row_active_sas = cursor.fetchone()
    active_sas_count = row_active_sas[0] if row_active_sas else 0
    is_exam_completed = (active_sas_count == 0)

    # Jika seluruh ujian sekolah SAS telah diselesaikan/ditutup oleh Admin (atau belum ada ujian aktif),
    # maka menu Jadwal Jaga Saya di role guru otomatis disembunyikan (has_duty = False)!
    if not is_admin and active_sas_count == 0:
        db.close()
        return {
            "success": True,
            "has_duty": False,
            "is_admin": False,
            "total_duties": 0,
            "room_duties_count": 0,
            "backup_duties_count": 0,
            "duties": [],
            "is_exam_completed": True,
            "message": "Seluruh pelaksanaan ujian sekolah telah selesai. Menunggu paket ujian selanjutnya."
        }

    # Ambil data profil dari master guru jika ada
    cursor.execute("""
        SELECT name FROM cbt_synced_teachers
        WHERE LOWER(TRIM(name)) = LOWER(TRIM(%s))
           OR LOWER(TRIM(name)) LIKE LOWER(TRIM(%s))
        LIMIT 1
    """, (target_name, f"%{target_name}%"))
    row_t = cursor.fetchone()
    official_name = (row_t["name"] if row_t else target_name).strip()

    # Master Ruangan & Sesi
    cursor.execute("SELECT name, capacity, location FROM cbt_rooms")
    rooms_map = {r["name"]: dict(r) for r in cursor.fetchall()}

    cursor.execute("SELECT session_name, start_time, end_time FROM cbt_sessions")
    sessions_map = {s["session_name"]: dict(s) for s in cursor.fetchall()}

    # Jika admin, admin punya akses penuh ke semua penugasan ruangan pada paket ujian yang sedang aktif
    if is_admin:
        cursor.execute("""
            SELECT a.id, a.exam_id, e.title AS exam_title, a.exam_date, a.room_name, a.session_name,
                   a.supervisor1_name, a.supervisor2_name, a.supervisor3_name,
                   a.proctor_name, a.notes
            FROM cbt_supervisor_assignments a
            JOIN cbt_exams e ON a.exam_id = e.id
            WHERE LOWER(COALESCE(e.status, '')) = 'active'
            ORDER BY a.exam_date ASC, a.session_name ASC, a.room_name ASC
        """)
        all_assignments = [dict(r) for r in cursor.fetchall()]

        duties = []
        for a in all_assignments:
            s_info = sessions_map.get(a.get("session_name"), {})
            r_info = rooms_map.get(a.get("room_name"), {})
            time_range = f"{s_info.get('start_time', '')} - {s_info.get('end_time', '')}".strip(" -")
            duties.append({
                "id": a["id"],
                "type": "room",
                "exam_date": a["exam_date"],
                "session_name": a["session_name"],
                "session_time": time_range,
                "room_name": a["room_name"],
                "room_location": r_info.get("location") or "Gedung Sekolah",
                "room_capacity": r_info.get("capacity") or 36,
                "role_label": "Pengawas Ruangan (Mode Admin)",
                "supervisor1_name": a.get("supervisor1_name"),
                "supervisor2_name": a.get("supervisor2_name"),
                "supervisor3_name": a.get("supervisor3_name"),
                "proctor_name": a.get("proctor_name"),
                "notes": a.get("notes")
            })

        db.close()
        return {
            "success": True,
            "has_duty": len(duties) > 0,
            "is_admin": True,
            "total_duties": len(duties),
            "room_duties_count": len(duties),
            "backup_duties_count": 0,
            "duties": duties,
            "is_exam_completed": is_exam_completed
        }

    # Untuk Guru: Ambil jadwal penugasan ruang khusus paket ujian yang berstatus AKTIF
    matched_names = get_teacher_matched_names(current_user, cursor)
    col_checks = []
    col_params = []
    for n in matched_names:
        for col in ["supervisor1_name", "supervisor2_name", "supervisor3_name", "proctor_name"]:
            col_checks.append(f"""
                (a.{col} IS NOT NULL AND TRIM(a.{col}) != '' AND (
                    LOWER(TRIM(a.{col})) = LOWER(TRIM(%s))
                    OR LOWER(TRIM(%s)) LIKE CONCAT('%%', LOWER(TRIM(a.{col})), '%%')
                    OR LOWER(TRIM(a.{col})) LIKE CONCAT('%%', LOWER(TRIM(%s)), '%%')
                ))
            """)
            col_params.extend([n, n, n])
    where_assign = " OR ".join(col_checks) if col_checks else "1=0"
    cursor.execute(f"""
        SELECT a.id, a.exam_id, e.title AS exam_title, a.exam_date, a.room_name, a.session_name,
               a.supervisor1_name, a.supervisor2_name, a.supervisor3_name,
               a.proctor_name, a.notes
        FROM cbt_supervisor_assignments a
        JOIN cbt_exams e ON a.exam_id = e.id
        WHERE LOWER(COALESCE(e.status, '')) = 'active'
          AND ({where_assign})
        ORDER BY a.exam_date ASC, a.session_name ASC, a.room_name ASC
    """, tuple(col_params))
    raw_assignments = [dict(r) for r in cursor.fetchall()]

    # Jadwal pengawas cadangan khusus paket ujian yang berstatus AKTIF
    back_checks = []
    back_params = []
    for n in matched_names:
        back_checks.append("""
            (b.teacher_name IS NOT NULL AND TRIM(b.teacher_name) != '' AND (
                LOWER(TRIM(b.teacher_name)) = LOWER(TRIM(%s))
                OR LOWER(TRIM(%s)) LIKE CONCAT('%%', LOWER(TRIM(b.teacher_name)), '%%')
                OR LOWER(TRIM(b.teacher_name)) LIKE CONCAT('%%', LOWER(TRIM(%s)), '%%')
            ))
        """)
        back_params.extend([n, n, n])
    where_back = " OR ".join(back_checks) if back_checks else "1=0"
    cursor.execute(f"""
        SELECT b.id, b.exam_id, e.title AS exam_title, b.exam_date, b.session_name, b.teacher_name, b.order_num, b.notes
        FROM cbt_backup_supervisors b
        JOIN cbt_exams e ON b.exam_id = e.id
        WHERE LOWER(COALESCE(e.status, '')) = 'active'
          AND ({where_back})
        ORDER BY b.exam_date ASC, b.session_name ASC, b.order_num ASC
    """, tuple(back_params))
    raw_backups = [dict(r) for r in cursor.fetchall()]

    duties = []

    for a in raw_assignments:
        s1 = (a.get("supervisor1_name") or "").strip()
        s2 = (a.get("supervisor2_name") or "").strip()
        s3 = (a.get("supervisor3_name") or "").strip()
        pr = (a.get("proctor_name") or "").strip()

        role_label = "Pengawas Ruangan"
        partners = []
        is_p1 = any(is_name_match(n, s1) for n in matched_names)
        is_p2 = any(is_name_match(n, s2) for n in matched_names)
        is_p3 = any(is_name_match(n, s3) for n in matched_names)
        is_pr = any(is_name_match(n, pr) for n in matched_names)
        if is_p1:
            role_label = "Pengawas 1 (Utama)"
            if s2 and s2 != "-": partners.append(s2)
            if s3 and s3 != "-": partners.append(s3)
        elif is_p2:
            role_label = "Pengawas 2"
            if s1 and s1 != "-": partners.append(s1)
            if s3 and s3 != "-": partners.append(s3)
        elif is_p3:
            role_label = "Pengawas 3"
            if s1 and s1 != "-": partners.append(s1)
            if s2 and s2 != "-": partners.append(s2)
        elif is_pr:
            role_label = "Proktor Ruangan"

        r_info = rooms_map.get(a.get("room_name"), {})
        s_info = sessions_map.get(a.get("session_name"), {})
        time_range = f"{s_info.get('start_time', '')} - {s_info.get('end_time', '')}".strip(" -")

        duties.append({
            "id": a["id"],
            "type": "room",
            "exam_date": a["exam_date"],
            "session_name": a["session_name"],
            "session_time": time_range,
            "room_name": a["room_name"],
            "room_location": r_info.get("location") or "Gedung Sekolah",
            "room_capacity": r_info.get("capacity") or 36,
            "role_label": role_label,
            "partners": partners,
            "supervisor1_name": s1,
            "supervisor2_name": s2,
            "supervisor3_name": s3,
            "proctor_name": pr,
            "notes": a.get("notes")
        })

    for b in raw_backups:
        s_info = sessions_map.get(b.get("session_name"), {})
        time_range = f"{s_info.get('start_time', '')} - {s_info.get('end_time', '')}".strip(" -")
        duties.append({
            "id": b["id"],
            "type": "backup",
            "exam_date": b["exam_date"],
            "session_name": b["session_name"],
            "session_time": time_range,
            "room_name": "Ruang Panitia",
            "room_location": "Sekretariat Panitia Ujian / Ruang Piket",
            "room_capacity": 0,
            "role_label": f"Pengawas Cadangan (Ke-{b.get('order_num', 1)})",
            "partners": [],
            "supervisor1_name": b.get("teacher_name"),
            "supervisor2_name": None,
            "supervisor3_name": None,
            "proctor_name": None,
            "notes": b.get("notes") or "Standby di Ruang Panitia CBT"
        })

    db.close()

    total_duties = len(duties)
    return {
        "success": True,
        "has_duty": total_duties > 0,
        "is_admin": False,
        "total_duties": total_duties,
        "room_duties_count": len(raw_assignments),
        "backup_duties_count": len(raw_backups),
        "duties": duties
    }


@router.get("/room-proctoring")
def get_room_proctoring_data(
    exam_date: Optional[str] = None,
    session_name: Optional[str] = None,
    room_name: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Mengambil data lengkap proktoring untuk ruangan dan sesi tertentu:
    - Informasi ruangan & penugasan pengawas
    - Mata pelajaran yang sedang diujikan
    - Daftar peserta teralokasi dengan status live (sedang ujian, terkunci, selesai)
    - Presensi / Kehadiran siswa
    - Berita Acara Pelaksanaan
    """
    db = get_db()
    cursor = db.cursor()

    role = (current_user.get("role") or "").lower()
    is_admin = role in ("admin", "superadmin", "administrator", "staff")
    target_name = (current_user.get("name") or "").strip()

    # Cek apakah ada paket ujian SAS/sekolah yang sedang aktif
    cursor.execute("SELECT COUNT(*) FROM cbt_exams WHERE exam_type = 'sas' AND status = 'active'")
    row_active_sas = cursor.fetchone()
    active_sas_count = row_active_sas[0] if row_active_sas else 0
    is_exam_completed = (active_sas_count == 0)

    matched_names = get_teacher_matched_names(current_user, cursor)

    # 1. Ambil daftar tugas yang dimiliki user pada paket ujian AKTIF (atau seluruh penugasan aktif jika admin)
    if is_admin:
        cursor.execute("""
            SELECT a.id, a.exam_id, e.title AS exam_title, a.exam_date, a.room_name, a.session_name,
                   a.supervisor1_name, a.supervisor2_name, a.supervisor3_name,
                   a.proctor_name, a.notes
            FROM cbt_supervisor_assignments a
            JOIN cbt_exams e ON a.exam_id = e.id
            WHERE LOWER(COALESCE(e.status, '')) = 'active'
            ORDER BY a.exam_date ASC, a.session_name ASC, a.room_name ASC
        """)
    else:
        col_checks = []
        col_params = []
        for n in matched_names:
            for col in ["supervisor1_name", "supervisor2_name", "supervisor3_name", "proctor_name"]:
                col_checks.append(f"""
                    (a.{col} IS NOT NULL AND TRIM(a.{col}) != '' AND (
                        LOWER(TRIM(a.{col})) = LOWER(TRIM(%s))
                        OR LOWER(TRIM(%s)) LIKE CONCAT('%%', LOWER(TRIM(a.{col})), '%%')
                        OR LOWER(TRIM(a.{col})) LIKE CONCAT('%%', LOWER(TRIM(%s)), '%%')
                    ))
                """)
                col_params.extend([n, n, n])
        where_assign = " OR ".join(col_checks) if col_checks else "1=0"
        cursor.execute(f"""
            SELECT a.id, a.exam_id, e.title AS exam_title, a.exam_date, a.room_name, a.session_name,
                   a.supervisor1_name, a.supervisor2_name, a.supervisor3_name,
                   a.proctor_name, a.notes
            FROM cbt_supervisor_assignments a
            JOIN cbt_exams e ON a.exam_id = e.id
            WHERE LOWER(COALESCE(e.status, '')) = 'active'
              AND ({where_assign})
            ORDER BY a.exam_date ASC, a.session_name ASC, a.room_name ASC
        """, tuple(col_params))

    available_duties = [dict(r) for r in cursor.fetchall()]

    # Jika guru tidak punya tugas dan bukan admin
    if not is_admin and not available_duties:
        db.close()
        raise HTTPException(
            status_code=403, 
            detail="Anda belum memiliki penugasan pengawas ruangan. Menu ini hanya untuk guru yang bertugas mengawas."
        )

    # Tentukan penugasan aktif
    active_assignment = None

    if is_admin:
        # LOGIKA ADMIN: Admin memiliki kewenangan penuh memilih tanggal, ruangan, dan sesi manapun dari paket ujian
        # 1. Tentukan tanggal ujian (hanya dari tanggal yang benar-benar ada di jadwal, jangan sisipkan hari ini bila tidak ada di jadwal)
        cur_exam_date = exam_date
        if not cur_exam_date:
            today_str = datetime.now().strftime("%Y-%m-%d")
            match_today = next((d["exam_date"] for d in available_duties if d["exam_date"] == today_str), None)
            if match_today:
                cur_exam_date = match_today
            elif available_duties:
                cur_exam_date = available_duties[0]["exam_date"]
            else:
                cursor.execute("""
                    SELECT DISTINCT exam_date FROM (
                        SELECT s.exam_date
                        FROM cbt_exam_subjects s
                        JOIN cbt_exams e ON s.exam_id = e.id
                        WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
                          AND s.exam_date IS NOT NULL AND s.exam_date != ''
                        UNION
                        SELECT a.exam_date
                        FROM cbt_supervisor_assignments a
                        JOIN cbt_exams e ON a.exam_id = e.id
                        WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
                          AND a.exam_date IS NOT NULL AND a.exam_date != ''
                    ) t
                    ORDER BY exam_date ASC
                    LIMIT 1
                """)
                first_d = cursor.fetchone()
                cur_exam_date = first_d["exam_date"] if first_d else ""

        # 2. Tentukan ruangan ujian
        cur_room = room_name
        if not cur_room:
            match_room_duty = next((d["room_name"] for d in available_duties if d["exam_date"] == cur_exam_date), None)
            if match_room_duty:
                cur_room = match_room_duty
            else:
                cursor.execute("SELECT name FROM cbt_rooms ORDER BY name ASC LIMIT 1")
                r_row = cursor.fetchone()
                cur_room = r_row["name"] if r_row else "G1"

        # 3. Tentukan sesi ujian
        cur_session = session_name
        if not cur_session:
            match_sess_duty = next((d["session_name"] for d in available_duties if d["exam_date"] == cur_exam_date and d["room_name"] == cur_room), None)
            if match_sess_duty:
                cur_session = match_sess_duty
            else:
                cursor.execute("SELECT session_name FROM cbt_sessions ORDER BY start_time ASC LIMIT 1")
                s_row = cursor.fetchone()
                cur_session = s_row["session_name"] if s_row else "Sesi 1"

        # Cari penugasan pengawas untuk kombinasi spesifik yang dipilih admin (pada paket ujian aktif)
        cursor.execute("""
            SELECT a.id, a.exam_id, e.title AS exam_title, a.exam_date, a.room_name, a.session_name,
                   a.supervisor1_name, a.supervisor2_name, a.supervisor3_name,
                   a.proctor_name, a.notes
            FROM cbt_supervisor_assignments a
            JOIN cbt_exams e ON a.exam_id = e.id
            WHERE LOWER(COALESCE(e.status, '')) = 'active'
              AND a.exam_date = %s AND a.session_name = %s AND a.room_name = %s
            LIMIT 1
        """, (cur_exam_date, cur_session, cur_room))
        row_ass = cursor.fetchone()
        if row_ass:
            active_assignment = dict(row_ass)
        else:
            active_assignment = {
                "id": None,
                "exam_date": cur_exam_date,
                "session_name": cur_session,
                "room_name": cur_room,
                "supervisor1_name": "-",
                "supervisor2_name": "-",
                "supervisor3_name": "-",
                "proctor_name": "Panitia CBT",
                "notes": "Pengawasan Terpusat (Admin)"
            }
    else:
        # LOGIKA GURU PENGAWAS: Hanya dapat membuka tugas yang ditugaskan kepada guru bersangkutan
        if room_name or session_name or exam_date:
            for d in available_duties:
                match_room = (not room_name) or (d["room_name"] == room_name)
                match_session = (not session_name) or (d["session_name"] == session_name)
                match_date = (not exam_date) or (d["exam_date"] == exam_date)
                if match_room and match_session and match_date:
                    active_assignment = d
                    break
        if not active_assignment and available_duties:
            active_assignment = available_duties[0]

        if not active_assignment:
            db.close()
            raise HTTPException(status_code=403, detail="Anda belum memiliki penugasan pengawas ruangan pada sesi ini.")

        cur_exam_date = active_assignment["exam_date"]
        cur_session = active_assignment["session_name"]
        cur_room = active_assignment["room_name"]

    # 2. Detail Ruangan & Sesi
    is_all_rooms = (str(cur_room or "").strip().lower() == "all")
    if is_all_rooms:
        room_info = {"name": "Semua Ruangan", "capacity": 0, "location": "Seluruh Ruangan Ujian"}
    else:
        cursor.execute("SELECT id, name, capacity, location FROM cbt_rooms WHERE name = %s LIMIT 1", (cur_room,))
        room_detail = cursor.fetchone()
        room_info = dict(room_detail) if room_detail else {"name": cur_room, "capacity": 36, "location": "Gedung Sekolah"}

    cursor.execute("SELECT id, session_name, start_time, end_time FROM cbt_sessions WHERE session_name = %s LIMIT 1", (cur_session,))
    session_detail = cursor.fetchone()
    session_info = dict(session_detail) if session_detail else {"session_name": cur_session, "start_time": "", "end_time": ""}
    session_time = f"{session_info.get('start_time', '')} - {session_info.get('end_time', '')}".strip(" -")

    # 3. Ambil Rombel / Kelas yang dialokasikan di Ruangan ini pada Sesi ini
    if is_all_rooms:
        cursor.execute("SELECT DISTINCT class_name FROM cbt_student_allocations")
        alloc_classes = [r["class_name"] for r in cursor.fetchall() if r.get("class_name")]
    else:
        cursor.execute("""
            SELECT DISTINCT class_name 
            FROM cbt_student_allocations 
            WHERE room_name = %s 
              AND (session_name = %s OR session_name = 'Semua Sesi' OR session_name IS NULL OR session_name = '')
        """, (cur_room, cur_session))
        alloc_classes = [r["class_name"] for r in cursor.fetchall() if r.get("class_name")]
        if not alloc_classes:
            cursor.execute("SELECT DISTINCT class_name FROM cbt_student_allocations WHERE room_name = %s", (cur_room,))
            alloc_classes = [r["class_name"] for r in cursor.fetchall() if r.get("class_name")]

    # Ambil mata pelajaran pada tanggal ini dari paket ujian yang ada
    cursor.execute("""
        SELECT s.id, s.exam_id, s.subject_name, s.grade, s.start_time, s.end_time,
               s.duration_minutes, s.session_status, s.session_started_at, s.target_classes
        FROM cbt_exam_subjects s
        JOIN cbt_exams e ON s.exam_id = e.id
        WHERE s.exam_date = %s
          AND e.status != 'draft'
        ORDER BY s.start_time ASC, s.id ASC
    """, (cur_exam_date,))
    all_candidate_subs = [dict(r) for r in cursor.fetchall()]

    if not all_candidate_subs:
        # Fallback jika exam_date kosong atau belum diset
        cursor.execute("""
            SELECT s.id, s.exam_id, s.subject_name, s.grade, s.start_time, s.end_time,
                   s.duration_minutes, s.session_status, s.session_started_at, s.target_classes
            FROM cbt_exam_subjects s
            JOIN cbt_exams e ON s.exam_id = e.id
            WHERE e.status = 'active'
            ORDER BY s.start_time ASC, s.id ASC
        """)
        all_candidate_subs = [dict(r) for r in cursor.fetchall()]

    if not all_candidate_subs:
        # Fallback ke cbt_sas_schedules jika belum ada di cbt_exam_subjects
        cursor.execute("""
            SELECT DISTINCT id, subject_name, start_time, end_time, duration_minutes
            FROM cbt_sas_schedules
            WHERE exam_date = %s
            ORDER BY period_number ASC
        """, (cur_exam_date,))
        all_candidate_subs = [dict(r) for r in cursor.fetchall()]

    # Saring mata pelajaran yang sesuai dengan SESI dan RUANGAN (kelas siswa di ruangan ini)
    s_start = session_info.get("start_time")
    s_end = session_info.get("end_time")
    matched_subjects = []

    for sub in all_candidate_subs:
        # 1. Kecocokan Waktu Sesi
        time_match = False
        if s_start and sub.get("start_time"):
            time_match = (sub["start_time"] == s_start)
        elif not s_start and not sub.get("start_time"):
            time_match = True
        elif not s_start:
            time_match = True

        # 2. Kecocokan Kelas / Sasaran
        try:
            t_cls = json.loads(sub.get("target_classes") or "[]")
        except Exception:
            t_cls = []

        class_match = False
        if not t_cls or "all" in t_cls:
            class_match = True
        elif alloc_classes:
            class_match = any(c in t_cls for c in alloc_classes)
        else:
            class_match = True

        if time_match and class_match:
            matched_subjects.append(sub)

    # Jika pencocokan waktu sesi tidak menghasilkan mapel, coba fallback berdasarkan urutan sesi
    if not matched_subjects and cur_session and all_candidate_subs:
        m = re.search(r'\d+', cur_session)
        if m:
            idx = int(m.group(0)) - 1
            if 0 <= idx < len(all_candidate_subs):
                matched_subjects = [all_candidate_subs[idx]]

    if not matched_subjects and all_candidate_subs:
        matched_subjects = all_candidate_subs

    subjects = matched_subjects
    target_subject = subjects[0] if subjects else None
    target_sub_id = target_subject["id"] if target_subject else None
    target_sub_name = target_subject["subject_name"] if target_subject else None
    sub_ids = [s["id"] for s in subjects if s.get("id")]
    sub_ids_param = sub_ids if sub_ids else [-1]

    # 4. Ambil Siswa yang Teralokasi di Ruangan & Sesi ini beserta Mapel, Status Login & Sesi Pengerjaannya
    if is_all_rooms:
        cursor.execute("""
            SELECT DISTINCT ON (a.student_id)
                a.id as allocation_id,
                a.student_id,
                a.student_name,
                a.class_name,
                a.nisn,
                a.room_name,
                a.session_name,
                a.seat_number,
                st.last_login_at,
                st.last_seen_at,
                st.last_ip,
                st.last_device_info,
                st.last_browser_info,
                att.status as attendance_status,
                att.notes as attendance_notes,
                att.updated_at as attendance_updated_at,
                es.id as session_id,
                es.exam_id,
                es.subject_id,
                es.subject_name,
                es.status as exam_status,
                es.lock_reason,
                es.lock_count,
                es.unlock_code,
                es.total_answered,
                es.score,
                es.device_id,
                es.device_info,
                es.browser_info,
                es.connection_quality,
                es.ping_ms,
                es.last_heartbeat,
                es.ip_address,
                es.start_time as exam_start_time,
                es.submitted_at
            FROM cbt_student_allocations a
            LEFT JOIN cbt_synced_students st ON st.id = a.student_id
            LEFT JOIN cbt_room_attendance att
                ON att.exam_date = %s
               AND att.session_name = %s
               AND att.room_name = a.room_name
               AND att.student_id = a.student_id
            LEFT JOIN LATERAL (
                SELECT s.id, s.exam_id, s.subject_id, s.status, s.lock_reason, s.lock_count, s.unlock_code,
                       s.total_answered, s.score, s.device_id, s.device_info, s.browser_info, s.connection_quality,
                       s.ping_ms, s.last_heartbeat, s.ip_address, s.start_time, s.submitted_at,
                       sub.subject_name
                FROM cbt_exam_sessions s
                LEFT JOIN cbt_exam_subjects sub ON s.subject_id = sub.id
                WHERE s.student_id = a.student_id
                  AND (
                      (s.subject_id = ANY(%s))
                      OR (s.status IN ('in_progress', 'locked') AND sub.exam_date = %s)
                  )
                ORDER BY
                    CASE WHEN s.subject_id = ANY(%s) THEN 0 ELSE 1 END,
                    CASE WHEN s.status = 'in_progress' THEN 0 WHEN s.status = 'locked' THEN 1 ELSE 2 END,
                    s.id DESC
                LIMIT 1
            ) es ON true
            ORDER BY a.student_id, CASE WHEN a.session_name = %s THEN 0 ELSE 1 END, a.id ASC
        """, (
            cur_exam_date, cur_session,
            sub_ids_param, cur_exam_date, sub_ids_param,
            cur_session
        ))
    else:
        cursor.execute("""
            SELECT 
                a.id as allocation_id,
                a.student_id,
                a.student_name,
                a.class_name,
                a.nisn,
                a.room_name,
                a.session_name,
                a.seat_number,
                st.last_login_at,
                st.last_seen_at,
                st.last_ip,
                st.last_device_info,
                st.last_browser_info,
                att.status as attendance_status,
                att.notes as attendance_notes,
                att.updated_at as attendance_updated_at,
                es.id as session_id,
                es.exam_id,
                es.subject_id,
                es.subject_name,
                es.status as exam_status,
                es.lock_reason,
                es.lock_count,
                es.unlock_code,
                es.total_answered,
                es.score,
                es.device_id,
                es.device_info,
                es.browser_info,
                es.connection_quality,
                es.ping_ms,
                es.last_heartbeat,
                es.ip_address,
                es.start_time as exam_start_time,
                es.submitted_at
            FROM cbt_student_allocations a
            LEFT JOIN cbt_synced_students st ON st.id = a.student_id
            LEFT JOIN cbt_room_attendance att 
                ON att.exam_date = %s 
               AND att.session_name = %s 
               AND att.room_name = %s 
               AND att.student_id = a.student_id
            LEFT JOIN LATERAL (
                SELECT s.id, s.exam_id, s.subject_id, s.status, s.lock_reason, s.lock_count, s.unlock_code, 
                       s.total_answered, s.score, s.device_id, s.device_info, s.browser_info, s.connection_quality, 
                       s.ping_ms, s.last_heartbeat, s.ip_address, s.start_time, s.submitted_at,
                       sub.subject_name
                FROM cbt_exam_sessions s
                LEFT JOIN cbt_exam_subjects sub ON s.subject_id = sub.id
                WHERE s.student_id = a.student_id
                  AND (
                      (s.subject_id = ANY(%s))
                      OR (s.status IN ('in_progress', 'locked') AND sub.exam_date = %s)
                  )
                ORDER BY 
                    CASE WHEN s.subject_id = ANY(%s) THEN 0 ELSE 1 END,
                    CASE WHEN s.status = 'in_progress' THEN 0 WHEN s.status = 'locked' THEN 1 ELSE 2 END,
                    s.id DESC
                LIMIT 1
            ) es ON true
            WHERE a.room_name = %s 
              AND (
                  a.session_name = %s 
                  OR a.session_name = 'Semua Sesi'
                  OR a.session_name IS NULL 
                  OR a.session_name = ''
                  OR NOT EXISTS (
                      SELECT 1 FROM cbt_student_allocations a2 
                      WHERE a2.room_name = a.room_name AND a2.session_name = %s
                  )
              )
            ORDER BY a.seat_number ASC, a.class_name ASC, a.student_name ASC
        """, (
            cur_exam_date, cur_session, cur_room,
            sub_ids_param, cur_exam_date, sub_ids_param,
            cur_room, cur_session, cur_session
        ))
    
    raw_students = [dict(r) for r in cursor.fetchall()]

    # Fallback khusus mode 'Semua Ruangan' (room_name=all):
    # sertakan juga siswa kelas sasaran yang belum dialokasikan ke ruangan mana pun.
    # Untuk ruangan spesifik (G1, G2, dst.), tampilkan MURNI sesuai pembagian ruangan di cbt_student_allocations.
    using_fallback_students = False
    cursor.execute("SELECT COUNT(*) FROM cbt_student_allocations")
    total_alloc_rows = cursor.fetchone()[0]

    if is_all_rooms:
        target_class_set = set()
        allow_all_classes = False
        for sub in subjects:
            try:
                tc = json.loads(sub.get("target_classes") or "[]")
            except Exception:
                tc = []
            if not tc or any(str(c).strip().lower() == "all" for c in tc):
                allow_all_classes = True
            else:
                for c in tc:
                    if c:
                        target_class_set.add(str(c).strip())
        if not subjects:
            allow_all_classes = True

        existing_sids = {r.get("student_id") for r in raw_students if r.get("student_id") is not None}
        fb_query = """
            SELECT
                -st.id as allocation_id,
                st.id as student_id,
                st.name as student_name,
                st.class_name,
                st.nisn,
                %s as room_name,
                %s as session_name,
                0 as seat_number,
                st.last_login_at,
                st.last_seen_at,
                st.last_ip,
                st.last_device_info,
                st.last_browser_info,
                att.status as attendance_status,
                att.notes as attendance_notes,
                att.updated_at as attendance_updated_at,
                es.id as session_id,
                es.exam_id,
                es.subject_id,
                es.subject_name,
                es.status as exam_status,
                es.lock_reason,
                es.lock_count,
                es.unlock_code,
                es.total_answered,
                es.score,
                es.device_id,
                es.device_info,
                es.browser_info,
                es.connection_quality,
                es.ping_ms,
                es.last_heartbeat,
                es.ip_address,
                es.start_time as exam_start_time,
                es.submitted_at
            FROM cbt_synced_students st
            LEFT JOIN cbt_room_attendance att
                ON att.exam_date = %s
               AND att.session_name = %s
               AND att.room_name = %s
               AND att.student_id = st.id
            LEFT JOIN LATERAL (
                SELECT s.id, s.exam_id, s.subject_id, s.status, s.lock_reason, s.lock_count, s.unlock_code,
                       s.total_answered, s.score, s.device_id, s.device_info, s.browser_info, s.connection_quality,
                       s.ping_ms, s.last_heartbeat, s.ip_address, s.start_time, s.submitted_at,
                       sub.subject_name
                FROM cbt_exam_sessions s
                LEFT JOIN cbt_exam_subjects sub ON s.subject_id = sub.id
                WHERE s.student_id = st.id
                  AND (
                      (s.subject_id = ANY(%s))
                      OR (s.status IN ('in_progress', 'locked') AND sub.exam_date = %s)
                  )
                ORDER BY
                    CASE WHEN s.subject_id = ANY(%s) THEN 0 ELSE 1 END,
                    CASE WHEN s.status = 'in_progress' THEN 0 WHEN s.status = 'locked' THEN 1 ELSE 2 END,
                    s.id DESC
                LIMIT 1
            ) es ON true
        """
        fb_room_label = "Belum Dialokasi" if is_all_rooms else cur_room
        fb_params = [
            fb_room_label, cur_session,
            cur_exam_date, cur_session, fb_room_label,
            sub_ids_param, cur_exam_date, sub_ids_param,
        ]
        if not allow_all_classes and target_class_set:
            fb_query += " WHERE st.class_name = ANY(%s)"
            fb_params.append(list(target_class_set))
        fb_query += " ORDER BY st.class_name ASC, st.name ASC"
        cursor.execute(fb_query, tuple(fb_params))
        fb_rows = [dict(r) for r in cursor.fetchall()]

        next_seat = len(raw_students) + 1
        added_any = False
        for fr in fb_rows:
            if fr["student_id"] not in existing_sids:
                fr["seat_number"] = next_seat
                next_seat += 1
                raw_students.append(fr)
                existing_sids.add(fr["student_id"])
                added_any = True
        if added_any and total_alloc_rows == 0:
            using_fallback_students = True

    if is_all_rooms:
        raw_students.sort(key=lambda x: (x.get("room_name") or "", x.get("class_name") or "", x.get("student_name") or ""))

    students = []
    
    total_present = 0
    total_absent = 0
    in_progress_count = 0
    locked_count = 0
    submitted_count = 0
    logged_in_count = 0
    not_logged_in_count = 0
    not_started_count = 0
    suspicious_count = 0
    now_dt = datetime.now()

    for r in raw_students:
        s = dict(r)
        # Default attendance status is 'H' (Hadir) jika belum ada di database
        att_status = s.get("attendance_status") or "H"
        s["attendance_status"] = att_status
        s["attendance_notes"] = s.get("attendance_notes") or ""

        # Tentukan Mapel Ujian untuk siswa ini
        st_sub_name = s.get("subject_name")
        st_sub_id = s.get("subject_id")

        if not st_sub_name:
            # Mapel yang dijadwalkan untuk siswa ini berdasarkan kelasnya di ruangan ini
            stu_class = s.get("class_name")
            matched_for_student = None
            if stu_class and subjects:
                for sub in subjects:
                    try:
                        tc = json.loads(sub.get("target_classes") or "[]")
                    except Exception:
                        tc = []
                    if not tc or "all" in tc or stu_class in tc:
                        matched_for_student = sub
                        break
            if not matched_for_student and subjects:
                matched_for_student = subjects[0]

            st_sub_id = matched_for_student.get("id") if matched_for_student else None
            st_sub_name = matched_for_student.get("subject_name") if matched_for_student else "Mata Pelajaran"

        s["subject_id"] = st_sub_id
        s["subject_name"] = st_sub_name

        # Cek status login siswa dari cbt_synced_students (last_login_at / last_seen_at)
        raw_last_login = s.get("last_login_at")
        raw_last_seen = s.get("last_seen_at")
        latest_presence = raw_last_seen or raw_last_login
        has_recent_login = False
        if latest_presence:
            try:
                if isinstance(latest_presence, str):
                    latest_dt = datetime.fromisoformat(latest_presence.replace("Z", "+00:00")).replace(tzinfo=None)
                else:
                    latest_dt = latest_presence.replace(tzinfo=None) if getattr(latest_presence, "tzinfo", None) else latest_presence
                diff_hours = abs((now_dt - latest_dt).total_seconds()) / 3600.0
                if diff_hours <= 12.0 or latest_dt.date() == now_dt.date():
                    has_recent_login = True
            except Exception:
                has_recent_login = True

        s["last_login_at"] = raw_last_login.isoformat() if hasattr(raw_last_login, "isoformat") else raw_last_login
        s["last_seen_at"] = raw_last_seen.isoformat() if hasattr(raw_last_seen, "isoformat") else raw_last_seen

        # Live exam status yang granular:
        # submitted | locked | in_progress | logged_in (sudah login, belum mengerjakan) | not_logged_in (belum login)
        raw_ex_status = s.get("exam_status")
        if raw_ex_status in ("in_progress", "locked", "submitted"):
            ex_status = raw_ex_status
        elif has_recent_login:
            ex_status = "logged_in"
        else:
            ex_status = "not_logged_in"

        s["exam_status"] = ex_status
        s["lock_reason"] = s.get("lock_reason") or ""
        lock_cnt = s.get("lock_count") or 0
        s["lock_count"] = lock_cnt
        s["total_answered"] = s.get("total_answered") or 0

        # Cek indikasi kecurangan:
        # Siswa dicurigai curang jika sedang terkunci karena melanggar atau pernah terkunci (lock_count > 0)
        is_suspicious = bool((ex_status == "locked") or (lock_cnt > 0))
        s["is_suspicious"] = is_suspicious
        if is_suspicious:
            suspicious_count += 1

        # Perangkat & Browser yang digunakan
        if s.get("session_id") and ex_status in ("in_progress", "locked", "submitted"):
            s["device_info"] = s.get("device_info") or s.get("last_device_info") or (s.get("device_id") and "Laptop/PC (Windows)") or None
            s["browser_info"] = s.get("browser_info") or s.get("last_browser_info") or None
            s["ip_address"] = s.get("ip_address") or s.get("last_ip") or None

            # Kualitas Koneksi & Ping
            ping_val = s.get("ping_ms") if s.get("ping_ms") is not None else 25
            s["ping_ms"] = ping_val

            # Cek apakah heartbeat terputus
            last_hb = s.get("last_heartbeat")
            is_offline = False
            if ex_status == "in_progress" and last_hb:
                try:
                    diff = (now_dt - last_hb).total_seconds()
                    if diff > 45:
                        is_offline = True
                except Exception:
                    pass

            if is_offline:
                s["connection_quality"] = "offline"
            else:
                s["connection_quality"] = s.get("connection_quality") or ("stabil" if ping_val < 60 else "sedang" if ping_val < 180 else "lemah")
        elif ex_status == "logged_in":
            # Sudah login ke portal CBT tapi belum mulai mengerjakan
            s["device_info"] = s.get("last_device_info") or "Perangkat CBT"
            s["browser_info"] = s.get("last_browser_info") or None
            s["ip_address"] = s.get("last_ip") or None
            s["ping_ms"] = None
            s["connection_quality"] = "standby"
        else:
            s["device_info"] = None
            s["browser_info"] = None
            s["ip_address"] = None
            s["ping_ms"] = None
            s["connection_quality"] = None

        # Jika siswa terkunci, pastikan ada kode buka kunci 6 digit yang dapat diberikan pengawas
        if ex_status == "locked":
            cur_code = s.get("unlock_code")
            if not cur_code:
                cur_code = str(random.randint(100000, 999999))
                if s.get("session_id"):
                    cursor.execute("UPDATE cbt_exam_sessions SET unlock_code = %s WHERE id = %s", (cur_code, s["session_id"]))
            s["unlock_code"] = cur_code
        else:
            s["unlock_code"] = None

        # Hitung statistik
        if att_status == "H":
            total_present += 1
        else:
            total_absent += 1

        if ex_status == "in_progress":
            in_progress_count += 1
        elif ex_status == "locked":
            locked_count += 1
        elif ex_status == "submitted":
            submitted_count += 1
        elif ex_status == "logged_in":
            logged_in_count += 1
            not_started_count += 1
        else:
            not_logged_in_count += 1
            not_started_count += 1

        students.append(s)

    # 4b. Ambil Token Ujian SAS (Sekolah) Aktif dari Admin (cbt_exams)
    cursor.execute("""
        SELECT e.id, e.title, e.token, e.is_token_active, e.token_updated_at, 
               e.token_refresh_interval, e.active_subject_id, s.subject_name as active_subject_name
        FROM cbt_exams e
        LEFT JOIN cbt_exam_subjects s ON s.id = e.active_subject_id
        WHERE e.exam_type = 'sas' AND e.is_token_active = 1
        ORDER BY e.id DESC
        LIMIT 1
    """)
    active_exam_row = cursor.fetchone()
    if not active_exam_row:
        cursor.execute("""
            SELECT e.id, e.title, e.token, e.is_token_active, e.token_updated_at, 
                   e.token_refresh_interval, e.active_subject_id, s.subject_name as active_subject_name
            FROM cbt_exams e
            LEFT JOIN cbt_exam_subjects s ON s.id = e.active_subject_id
            WHERE e.exam_type = 'sas' AND e.token IS NOT NULL AND e.token != ''
            ORDER BY e.id DESC
            LIMIT 1
        """)
        active_exam_row = cursor.fetchone()

    active_token_info = {
        "token": (active_exam_row["token"] if active_exam_row else "-") or "-",
        "is_active": bool(active_exam_row and active_exam_row.get("is_token_active") == 1),
        "exam_title": (active_exam_row.get("title") if active_exam_row else "Ujian CBT") or "Ujian CBT",
        "active_subject": target_sub_name or (active_exam_row.get("active_subject_name") if active_exam_row else None) or (subjects[0]["subject_name"] if subjects else "Mata Pelajaran"),
        "token_refresh_interval": (active_exam_row.get("token_refresh_interval") if active_exam_row else 15) or 15
    }

    # 5. Berita Acara yang tersimpan
    cursor.execute("""
        SELECT * FROM cbt_room_berita_acara
        WHERE exam_date = %s AND session_name = %s AND room_name = %s
        LIMIT 1
    """, (cur_exam_date, cur_session, cur_room))
    ba_row = cursor.fetchone()
    berita_acara = dict(ba_row) if ba_row else None

    # Jika berita acara belum ada, siapkan data default
    if not berita_acara:
        absent_names = [f"{st['student_name']} ({st['attendance_status']})" for st in students if st['attendance_status'] != "H"]
        berita_acara = {
            "id": None,
            "exam_date": cur_exam_date,
            "session_name": cur_session,
            "room_name": cur_room,
            "subject_name": target_sub_name or (subjects[0]["subject_name"] if subjects else "Mata Pelajaran"),
            "total_registered": len(students),
            "total_present": total_present,
            "total_absent": total_absent,
            "absent_students": ", ".join(absent_names) if absent_names else "-",
            "supervisor1_name": active_assignment.get("supervisor1_name") or "",
            "supervisor2_name": active_assignment.get("supervisor2_name") or "",
            "proctor_name": active_assignment.get("proctor_name") or "",
            "notes": "Pelaksanaan ujian di ruangan berlangsung tertib, aman, dan lancar.",
            "submitted_by": None,
            "submitted_at": None
        }

    # 6. Profil Sekolah untuk format cetak
    cursor.execute("SELECT * FROM cbt_synced_school_profile LIMIT 1")
    sp = cursor.fetchone()
    school_profile = dict(sp) if sp else {
        "school_name": "SMA Negeri 1",
        "address": "Jl. Pendidikan No. 1",
        "headmaster_name": "Kepala Sekolah",
        "headmaster_nip": "-"
    }

    # 7. Ambil Seluruh Daftar Master Ruangan, Sesi, dan Tanggal Ujian dari Paket Ujian Aktif
    cursor.execute("""
        SELECT DISTINCT name FROM (
            SELECT name FROM cbt_rooms WHERE name IS NOT NULL AND name != ''
            UNION
            SELECT room_name as name FROM cbt_student_allocations WHERE room_name IS NOT NULL AND room_name != ''
            UNION
            SELECT room_name as name FROM cbt_supervisor_assignments WHERE room_name IS NOT NULL AND room_name != ''
        ) t ORDER BY name ASC
    """)
    all_rooms = [dict(r) for r in cursor.fetchall()]

    cursor.execute("""
        SELECT DISTINCT session_name FROM (
            SELECT session_name FROM cbt_sessions WHERE session_name IS NOT NULL AND session_name != ''
            UNION
            SELECT session_name FROM cbt_student_allocations WHERE session_name IS NOT NULL AND session_name != ''
            UNION
            SELECT session_name FROM cbt_supervisor_assignments WHERE session_name IS NOT NULL AND session_name != ''
        ) t ORDER BY session_name ASC
    """)
    all_sessions = [dict(r) for r in cursor.fetchall()]

    cursor.execute("""
        SELECT DISTINCT exam_date FROM (
            SELECT s.exam_date
            FROM cbt_exam_subjects s
            JOIN cbt_exams e ON s.exam_id = e.id
            WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
              AND s.exam_date IS NOT NULL AND s.exam_date != ''
            UNION
            SELECT a.exam_date
            FROM cbt_supervisor_assignments a
            JOIN cbt_exams e ON a.exam_id = e.id
            WHERE LOWER(COALESCE(e.status, 'draft')) IN ('active', 'draft')
              AND a.exam_date IS NOT NULL AND a.exam_date != ''
        ) t
        ORDER BY exam_date ASC
    """)
    all_dates = [r["exam_date"] for r in cursor.fetchall() if r.get("exam_date")]

    db.close()

    target_status = (target_subject.get("session_status") or "idle").lower() if target_subject else "idle"
    duty_info = {
        "id": active_assignment.get("id"),
        "exam_date": cur_exam_date,
        "session_name": cur_session,
        "session_time": session_time,
        "room_name": cur_room,
        "room_location": room_info.get("location") or "Gedung Sekolah",
        "room_capacity": room_info.get("capacity") or 36,
        "supervisor1_name": active_assignment.get("supervisor1_name"),
        "supervisor2_name": active_assignment.get("supervisor2_name"),
        "supervisor3_name": active_assignment.get("supervisor3_name"),
        "proctor_name": active_assignment.get("proctor_name"),
        "notes": active_assignment.get("notes"),
        "target_subject": target_subject,
        "session_status": target_status,
        "is_session_active": target_status == "active"
    }

    return {
        "success": True,
        "is_exam_completed": is_exam_completed,
        "using_fallback_students": using_fallback_students,
        "duty": duty_info,
        "active_token": active_token_info,
        "available_duties": available_duties,
        "rooms": all_rooms,
        "sessions": all_sessions,
        "dates": all_dates,
        "subjects": subjects,
        "students": students,
        "berita_acara": berita_acara,
        "school_profile": school_profile,
        "stats": {
            "total_registered": len(students),
            "total_present": total_present,
            "total_absent": total_absent,
            "in_progress": in_progress_count,
            "locked": locked_count,
            "submitted": submitted_count,
            "logged_in": logged_in_count,
            "not_logged_in": not_logged_in_count,
            "not_started": not_started_count,
            "suspicious_count": suspicious_count
        }
    }


@router.post("/room-proctoring/unlock")
def unlock_room_students(req: RoomProctorUnlockRequest, current_user: dict = Depends(get_current_user)):
    """
    Buka kunci siswa di ruangan (baik individual maupun massal).
    Siswa dapat langsung melanjutkan pengerjaan soal.
    """
    ids_to_unlock = []
    if req.session_ids:
        ids_to_unlock.extend(req.session_ids)
    if req.session_id and req.session_id not in ids_to_unlock:
        ids_to_unlock.append(req.session_id)

    if not ids_to_unlock:
        return {"success": True, "message": "Tidak ada siswa yang dipilih.", "unlocked": 0}

    db = get_db()
    cursor = db.cursor()

    cursor.execute("""
        UPDATE cbt_exam_sessions
        SET status = 'in_progress', lock_reason = NULL, unlock_code = NULL
        WHERE id = ANY(%s) AND status = 'locked'
    """, (ids_to_unlock,))

    affected = cursor.rowcount
    db.commit()
    db.close()

    return {
        "success": True,
        "message": f"Berhasil membuka kunci {affected} siswa. Siswa dapat melanjutkan pengerjaan.",
        "unlocked": affected
    }


@router.post("/room-proctoring/reset-login")
def reset_student_login(req: RoomProctorResetLoginRequest, current_user: dict = Depends(get_current_user)):
    """
    Reset perangkat / login siswa jika siswa berganti komputer / HP atau koneksi terputus.
    Menghapus device_id dan ip_address serta merestore status jika terkunci.
    """
    db = get_db()
    cursor = db.cursor()

    cursor.execute("""
        UPDATE cbt_exam_sessions
        SET device_id = NULL,
            ip_address = NULL,
            lock_reason = NULL,
            unlock_code = NULL,
            status = CASE WHEN status = 'locked' THEN 'in_progress' ELSE status END
        WHERE id = %s
    """, (req.session_id,))

    affected = cursor.rowcount
    db.commit()
    db.close()

    if affected == 0:
        raise HTTPException(status_code=404, detail="Sesi ujian siswa tidak ditemukan.")

    return {
        "success": True,
        "message": "Sesi login siswa berhasil direset. Siswa dapat login kembali di perangkat baru."
    }


@router.post("/room-proctoring/submit-student")
def submit_student_exam(req: RoomProctorSubmitRequest, current_user: dict = Depends(get_current_user)):
    """
    Pengawas mengumpulkan / menyelesaikan ujian siswa secara paksa (force submit) dari ruangan pengawas.
    """
    db = get_db()
    cursor = db.cursor()

    cursor.execute("""
        UPDATE cbt_exam_sessions
        SET status = 'submitted', submitted_at = CURRENT_TIMESTAMP
        WHERE id = %s
    """, (req.session_id,))

    affected = cursor.rowcount
    db.commit()
    db.close()

    if affected == 0:
        raise HTTPException(status_code=404, detail="Sesi ujian siswa tidak ditemukan.")

    return {
        "success": True,
        "message": "Ujian siswa berhasil diselesaikan dan dikumpulkan ke sistem."
    }


@router.post("/room-attendance")
def save_room_attendance(req: SaveRoomAttendanceRequest, current_user: dict = Depends(get_current_user)):
    """
    Menyimpan daftar hadir peserta ujian di ruangan dan sesi tertentu.
    Juga otomatis memperbarui ringkasan kehadiran di berita acara ruangan.
    """
    db = get_db()
    cursor = db.cursor()

    user_name = (current_user.get("name") or "Pengawas").strip()
    absent_list = []
    total_present = 0
    total_absent = 0

    for item in req.attendances:
        status_val = (item.status or "H").upper()
        if status_val not in ("H", "I", "S", "A"):
            status_val = "H"

        if status_val == "H":
            total_present += 1
        else:
            total_absent += 1
            label = {"I": "Izin", "S": "Sakit", "A": "Alpa"}.get(status_val, status_val)
            absent_list.append(f"{item.student_name} ({label})")

        cursor.execute("""
            INSERT INTO cbt_room_attendance (
                exam_date, session_name, room_name, subject_name,
                student_id, student_name, class_name, nisn,
                status, notes, updated_by, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
            ON CONFLICT (exam_date, session_name, room_name, student_id)
            DO UPDATE SET
                status = EXCLUDED.status,
                notes = EXCLUDED.notes,
                subject_name = COALESCE(EXCLUDED.subject_name, cbt_room_attendance.subject_name),
                updated_by = EXCLUDED.updated_by,
                updated_at = CURRENT_TIMESTAMP
        """, (
            req.exam_date, req.session_name, req.room_name, req.subject_name,
            item.student_id, item.student_name, item.class_name, item.nisn,
            status_val, item.notes, user_name
        ))

    # Auto-update atau inisialisasi berita acara dengan data presensi terkini
    absent_str = ", ".join(absent_list) if absent_list else "-"
    cursor.execute("""
        INSERT INTO cbt_room_berita_acara (
            exam_date, session_name, room_name, subject_name,
            total_registered, total_present, total_absent, absent_students,
            submitted_by, submitted_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT (exam_date, session_name, room_name)
        DO UPDATE SET
            total_registered = EXCLUDED.total_registered,
            total_present = EXCLUDED.total_present,
            total_absent = EXCLUDED.total_absent,
            absent_students = EXCLUDED.absent_students,
            subject_name = COALESCE(EXCLUDED.subject_name, cbt_room_berita_acara.subject_name)
    """, (
        req.exam_date, req.session_name, req.room_name, req.subject_name,
        len(req.attendances), total_present, total_absent, absent_str,
        user_name
    ))

    db.commit()
    db.close()

    return {
        "success": True,
        "message": f"Daftar hadir berhasil disimpan ({total_present} hadir, {total_absent} tidak hadir).",
        "total_present": total_present,
        "total_absent": total_absent
    }


@router.post("/room-berita-acara")
def save_room_berita_acara(req: SaveRoomBeritaAcaraRequest, current_user: dict = Depends(get_current_user)):
    """
    Menyimpan atau memperbarui Berita Acara Pelaksanaan Ujian di Ruangan.
    """
    db = get_db()
    cursor = db.cursor()

    user_name = (current_user.get("name") or "Pengawas").strip()

    cursor.execute("""
        INSERT INTO cbt_room_berita_acara (
            exam_date, session_name, room_name, subject_name,
            total_registered, total_present, total_absent, absent_students,
            supervisor1_name, supervisor2_name, proctor_name, notes,
            submitted_by, submitted_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT (exam_date, session_name, room_name)
        DO UPDATE SET
            subject_name = EXCLUDED.subject_name,
            total_registered = EXCLUDED.total_registered,
            total_present = EXCLUDED.total_present,
            total_absent = EXCLUDED.total_absent,
            absent_students = EXCLUDED.absent_students,
            supervisor1_name = EXCLUDED.supervisor1_name,
            supervisor2_name = EXCLUDED.supervisor2_name,
            proctor_name = EXCLUDED.proctor_name,
            notes = EXCLUDED.notes,
            submitted_by = EXCLUDED.submitted_by,
            submitted_at = CURRENT_TIMESTAMP
    """, (
        req.exam_date, req.session_name, req.room_name, req.subject_name,
        req.total_registered, req.total_present, req.total_absent, req.absent_students,
        req.supervisor1_name, req.supervisor2_name, req.proctor_name, req.notes,
        user_name
    ))

    db.commit()
    db.close()

    return {
        "success": True,
        "message": "Berita acara ujian ruangan berhasil disimpan."
    }

