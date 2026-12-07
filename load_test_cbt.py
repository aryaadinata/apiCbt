"""
CBT Load & Stress Test Simulator (1.500+ Peserta Ujian Serentak)
----------------------------------------------------------------
Mensimulasikan siklus ujian lengkap pada server apiCbt:
  1. Login peserta via Kartu Ujian (POST /api/cbt/auth/login, login_mode='exam_card')
  2. Cek daftar ujian tersedia (GET /api/cbt/student/available-exams)
  3. Mulai ujian & ambil soal acak (POST /api/cbt/student/start-exam)
  4. Simpan jawaban bertahap (POST /api/cbt/student/save-answer x N)
  5. Kirim heartbeat sesi (POST /api/cbt/student/heartbeat)
  6. Submit ujian & auto-grading (POST /api/cbt/student/submit-exam)

Otomatis membuat data uji terisolasi (ID 900001..) dan membersihkan seluruhnya
setelah selesai sehingga database db_cbt tetap bersih.

Contoh pemakaian:
  python load_test_cbt.py --url http://127.0.0.1:5005 --users 1500 --concurrency 120
"""
import argparse
import asyncio
import json
import os
import random
import statistics
import sys
import time
from collections import Counter, defaultdict

import httpx

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from database import get_db

SIM_ID_START = 900001
SIM_CLASS = "SIM-LOAD-X"
SIM_TOKEN = "SIM1500"
SIM_EXAM_TITLE = "SIM_LOAD_TEST_EXAM_1500"
SIM_BANK_TITLE = "SIM_LOAD_TEST_BANK_1500"


def percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = int(round((p / 100.0) * (len(sorted_vals) - 1)))
    idx = max(0, min(idx, len(sorted_vals) - 1))
    return sorted_vals[idx]


def setup_sim_data(num_users: int, num_questions: int = 10) -> tuple[int, int, list[dict], list[int]]:
    """Menyiapkan 1.500 siswa uji sementara, 1 bank soal, dan 1 ujian aktif di db_cbt."""
    db = get_db()
    cur = db.cursor()
    try:
        # Bersihkan sisa uji sebelumnya jika pernah terhenti mendadak
        cleanup_sim_data_with_cursor(cur, num_users)

        # 1. Buat Bank Soal Dummy
        cur.execute(
            """
            INSERT INTO cbt_question_banks (
                title, subject_name, grade, teacher_id, teacher_name,
                total_questions, origin, randomize_questions, randomize_options,
                show_score, show_explanation, duration_minutes
            ) VALUES (%s, 'Simulasi Beban', 10, 1, 'Simulator', %s, 'self', 1, 1, 1, 0, 90)
            RETURNING id
            """,
            (SIM_BANK_TITLE, num_questions),
        )
        bank_id = cur.fetchone()[0]

        # 2. Buat Soal Pilihan Ganda
        options_json = json.dumps(
            [
                {"key": "A", "text": "Pilihan Jawaban A"},
                {"key": "B", "text": "Pilihan Jawaban B"},
                {"key": "C", "text": "Pilihan Jawaban C"},
                {"key": "D", "text": "Pilihan Jawaban D"},
            ]
        )
        q_ids = []
        for qn in range(1, num_questions + 1):
            cur.execute(
                """
                INSERT INTO cbt_questions (
                    bank_id, question_number, question_type, content, points, options, correct_answer
                ) VALUES (%s, %s, 'multiple_choice', %s, 10.0, %s, 'A')
                RETURNING id
                """,
                (bank_id, qn, f"<p>Soal simulasi beban nomor {qn}?</p>", options_json),
            )
            q_ids.append(cur.fetchone()[0])

        # 3. Buat Ujian Aktif
        cur.execute(
            """
            INSERT INTO cbt_exams (
                title, exam_type, bank_id, subject_name, grade, target_classes,
                duration_minutes, token, is_token_active, randomize_questions,
                randomize_options, show_results, max_violations, status, created_by_name
            ) VALUES (
                %s, 'UH', %s, 'Simulasi Beban', 10, %s,
                90, %s, 1, 1, 1, 1, 3, 'active', 'Simulator'
            )
            RETURNING id
            """,
            (SIM_EXAM_TITLE, bank_id, json.dumps([SIM_CLASS]), SIM_TOKEN),
        )
        exam_id = cur.fetchone()[0]

        # 4. Bulk Insert 1.500 Siswa Dummy
        students = []
        rows_to_insert = []
        for i in range(num_users):
            sid = SIM_ID_START + i
            nisn = f"9900{i + 1:06d}"
            nis = f"SIM-{i + 1:05d}"
            pwd = f"{700000 + i}@"
            name = f"Siswa Simulasi {i + 1:04d}"
            students.append({"id": sid, "nisn": nisn, "password": pwd, "name": name})
            rows_to_insert.append((sid, nis, nisn, f"9999000000{i + 1:06d}", name, 9999, SIM_CLASS, 10, "L", pwd))

        cur.executemany(
            """
            INSERT INTO cbt_synced_students (
                id, nis, nisn, nik, name, class_id, class_name, grade, gender, exam_password
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                nisn = EXCLUDED.nisn,
                class_name = EXCLUDED.class_name,
                exam_password = EXCLUDED.exam_password
            """,
            rows_to_insert,
        )

        db.commit()
        return exam_id, bank_id, students, q_ids
    finally:
        db.close()


def cleanup_sim_data_with_cursor(cur, num_users: int):
    cur.execute("SELECT id FROM cbt_exams WHERE title = %s", (SIM_EXAM_TITLE,))
    exam_ids = [r[0] for r in cur.fetchall()]
    for eid in exam_ids:
        cur.execute("DELETE FROM cbt_student_answers WHERE exam_id = %s", (eid,))
        cur.execute("DELETE FROM cbt_violations WHERE exam_id = %s", (eid,))
        cur.execute("DELETE FROM cbt_exam_sessions WHERE exam_id = %s", (eid,))
        cur.execute("DELETE FROM cbt_exams WHERE id = %s", (eid,))
    cur.execute("DELETE FROM cbt_question_banks WHERE title = %s", (SIM_BANK_TITLE,))
    cur.execute(
        "DELETE FROM cbt_synced_students WHERE id >= %s AND id < %s",
        (SIM_ID_START, SIM_ID_START + max(num_users, 5000)),
    )


def cleanup_sim_data(num_users: int):
    db = get_db()
    cur = db.cursor()
    try:
        cleanup_sim_data_with_cursor(cur, num_users)
        db.commit()
    finally:
        db.close()


class MetricsCollector:
    def __init__(self):
        self.latencies: dict[str, list[float]] = defaultdict(list)
        self.statuses: dict[str, Counter] = defaultdict(Counter)
        self.errors: dict[str, Counter] = defaultdict(Counter)

    def record(self, phase: str, elapsed_ms: float, status_code: int | str, err_msg: str = ""):
        self.latencies[phase].append(elapsed_ms)
        self.statuses[phase][str(status_code)] += 1
        if err_msg:
            self.errors[phase][err_msg[:140]] += 1

    def print_summary(self, phase_durations: dict[str, float]):
        print("\n" + "=" * 96)
        print(f"{'FASE / ENDPOINT':<24} {'REQ':>6} {'OK%':>7} {'RPS':>7} {'AVG ms':>8} {'p50 ms':>8} {'p95 ms':>8} {'p99 ms':>8} {'MAX ms':>8}")
        print("-" * 96)
        total_req = 0
        total_ok = 0
        for phase in ("1_login", "2_available_exams", "3_start_exam", "4_save_answer", "5_heartbeat", "6_submit_exam"):
            lats = sorted(self.latencies.get(phase, []))
            if not lats:
                continue
            n = len(lats)
            ok = self.statuses[phase].get("200", 0)
            total_req += n
            total_ok += ok
            ok_pct = (ok / n) * 100.0
            dur = max(0.001, phase_durations.get(phase, 0.001))
            rps = n / dur
            avg = statistics.mean(lats)
            p50 = percentile(lats, 50)
            p95 = percentile(lats, 95)
            p99 = percentile(lats, 99)
            mx = lats[-1]
            print(f"{phase:<24} {n:>6} {ok_pct:>6.1f}% {rps:>7.1f} {avg:>8.1f} {p50:>8.1f} {p95:>8.1f} {p99:>8.1f} {mx:>8.1f}")
        print("=" * 96)
        overall_ok = (total_ok / total_req * 100.0) if total_req else 0.0
        print(f"TOTAL REQUEST: {total_req} | BERHASIL (200 OK): {total_ok} ({overall_ok:.2f}%) | GAGAL: {total_req - total_ok}")

        any_err = False
        for phase, counts in self.statuses.items():
            non_200 = {k: v for k, v in counts.items() if k != "200"}
            if non_200:
                any_err = True
                print(f"\n[!] Non-200 di {phase}: {dict(non_200)}")
                for msg, cnt in self.errors[phase].most_common(5):
                    print(f"    ({cnt}x) {msg}")
        if not any_err:
            print("\n[OK] 0 error di seluruh fase!")


async def run_simulation(base_url: str, num_users: int, concurrency: int, answers_per_student: int, do_cleanup: bool):
    print(f"[SETUP] Menyiapkan {num_users} peserta dummy & paket ujian simulasi di db_cbt...")
    t_setup = time.perf_counter()
    exam_id, bank_id, students, q_ids = setup_sim_data(num_users, num_questions=10)
    print(f"[SETUP] Selesai dalam {time.perf_counter() - t_setup:.2f}s (exam_id={exam_id}, bank_id={bank_id}, questions={len(q_ids)})")

    metrics = MetricsCollector()
    phase_durations: dict[str, float] = {}
    sem = asyncio.Semaphore(concurrency)

    limits = httpx.Limits(
        max_connections=max(concurrency + 30, 150),
        max_keepalive_connections=min(concurrency, 120),
    )
    timeout = httpx.Timeout(connect=10.0, read=25.0, write=15.0, pool=15.0)

    sessions: list[dict] = []

    try:
        async with httpx.AsyncClient(base_url=base_url.rstrip("/"), limits=limits, timeout=timeout) as client:
            # --- FASE 1: LOGIN 1.500 SISWA ---
            print(f"\n[FASE 1] Login {num_users} siswa serentak (concurrency={concurrency}, mode=exam_card)...")
            t0 = time.perf_counter()

            async def do_login(stu: dict, idx: int):
                async with sem:
                    ts = time.perf_counter()
                    # Beri X-Forwarded-For unik per siswa (mensimulasikan perangkat/IP lab berbeda)
                    fake_ip = f"10.{(idx // 250) % 250}.{(idx % 250) + 1}.10"
                    try:
                        r = await client.post(
                            "/api/cbt/auth/login",
                            json={"username": stu["nisn"], "password": stu["password"], "login_mode": "exam_card"},
                            headers={"X-Forwarded-For": fake_ip},
                        )
                        ms = (time.perf_counter() - ts) * 1000
                        if r.status_code == 200:
                            tok = r.json().get("token")
                            metrics.record("1_login", ms, 200)
                            return {**stu, "token": tok, "ip": fake_ip}
                        metrics.record("1_login", ms, r.status_code, r.text)
                        return None
                    except Exception as e:
                        metrics.record("1_login", (time.perf_counter() - ts) * 1000, "EXC", f"{type(e).__name__}: {e}")
                        return None

            login_results = await asyncio.gather(*(do_login(s, idx) for idx, s in enumerate(students)))
            phase_durations["1_login"] = time.perf_counter() - t0
            logged_in = [x for x in login_results if x and x.get("token")]
            print(f"[FASE 1] Selesai {phase_durations['1_login']:.2f}s | Login sukses: {len(logged_in)}/{num_users}")

            # --- FASE 2: AVAILABLE EXAMS ---
            print(f"\n[FASE 2] {len(logged_in)} siswa memuat daftar ujian (/available-exams)...")
            t0 = time.perf_counter()

            async def do_avail(stu: dict):
                async with sem:
                    ts = time.perf_counter()
                    try:
                        r = await client.get(
                            "/api/cbt/student/available-exams",
                            headers={"Authorization": f"Bearer {stu['token']}", "X-Forwarded-For": stu["ip"]},
                        )
                        ms = (time.perf_counter() - ts) * 1000
                        metrics.record("2_available_exams", ms, r.status_code, "" if r.status_code == 200 else r.text)
                    except Exception as e:
                        metrics.record("2_available_exams", (time.perf_counter() - ts) * 1000, "EXC", f"{type(e).__name__}: {e}")

            await asyncio.gather(*(do_avail(s) for s in logged_in))
            phase_durations["2_available_exams"] = time.perf_counter() - t0
            print(f"[FASE 2] Selesai {phase_durations['2_available_exams']:.2f}s")

            # --- FASE 3: START EXAM ---
            print(f"\n[FASE 3] {len(logged_in)} siswa memulai ujian & menarik soal (/start-exam)...")
            t0 = time.perf_counter()

            async def do_start(stu: dict):
                async with sem:
                    ts = time.perf_counter()
                    try:
                        r = await client.post(
                            "/api/cbt/student/start-exam",
                            json={
                                "exam_id": exam_id,
                                "token": SIM_TOKEN,
                                "device_id": f"sim-dev-{stu['id']}",
                                "device_info": "Smartphone (Android)",
                                "browser_info": "SIAK Mobile",
                            },
                            headers={"Authorization": f"Bearer {stu['token']}", "X-Forwarded-For": stu["ip"]},
                        )
                        ms = (time.perf_counter() - ts) * 1000
                        if r.status_code == 200:
                            body = r.json()
                            metrics.record("3_start_exam", ms, 200)
                            return {**stu, "session_id": body.get("session_id")}
                        metrics.record("3_start_exam", ms, r.status_code, r.text)
                        return None
                    except Exception as e:
                        metrics.record("3_start_exam", (time.perf_counter() - ts) * 1000, "EXC", f"{type(e).__name__}: {e}")
                        return None

            start_results = await asyncio.gather(*(do_start(s) for s in logged_in))
            phase_durations["3_start_exam"] = time.perf_counter() - t0
            sessions = [x for x in start_results if x and x.get("session_id")]
            print(f"[FASE 3] Selesai {phase_durations['3_start_exam']:.2f}s | Sesi aktif: {len(sessions)}/{len(logged_in)}")

            # --- FASE 4: SAVE ANSWERS (N jawaban per siswa) ---
            total_ans_req = len(sessions) * answers_per_student
            print(f"\n[FASE 4] {len(sessions)} siswa menyimpan {answers_per_student} jawaban ({total_ans_req} req /save-answer)...")
            t0 = time.perf_counter()

            async def do_answers(stu: dict):
                chosen_qs = q_ids[:answers_per_student]
                for qid in chosen_qs:
                    async with sem:
                        ts = time.perf_counter()
                        try:
                            r = await client.post(
                                "/api/cbt/student/save-answer",
                                json={
                                    "session_id": stu["session_id"],
                                    "question_id": qid,
                                    "student_answer": random.choice(["A", "B", "C", "D"]),
                                    "is_doubtful": False,
                                },
                                headers={"Authorization": f"Bearer {stu['token']}", "X-Forwarded-For": stu["ip"]},
                            )
                            ms = (time.perf_counter() - ts) * 1000
                            metrics.record("4_save_answer", ms, r.status_code, "" if r.status_code == 200 else r.text)
                        except Exception as e:
                            metrics.record("4_save_answer", (time.perf_counter() - ts) * 1000, "EXC", f"{type(e).__name__}: {e}")

            await asyncio.gather(*(do_answers(s) for s in sessions))
            phase_durations["4_save_answer"] = time.perf_counter() - t0
            print(f"[FASE 4] Selesai {phase_durations['4_save_answer']:.2f}s")

            # --- FASE 5: HEARTBEAT SERENTAK ---
            print(f"\n[FASE 5] {len(sessions)} siswa mengirim heartbeat serentak (/heartbeat)...")
            t0 = time.perf_counter()

            async def do_heartbeat(stu: dict):
                async with sem:
                    ts = time.perf_counter()
                    try:
                        r = await client.post(
                            "/api/cbt/student/heartbeat",
                            json={"session_id": stu["session_id"], "remaining_seconds": 3600, "ping_ms": 22},
                            headers={"Authorization": f"Bearer {stu['token']}", "X-Forwarded-For": stu["ip"]},
                        )
                        ms = (time.perf_counter() - ts) * 1000
                        metrics.record("5_heartbeat", ms, r.status_code, "" if r.status_code == 200 else r.text)
                    except Exception as e:
                        metrics.record("5_heartbeat", (time.perf_counter() - ts) * 1000, "EXC", f"{type(e).__name__}: {e}")

            await asyncio.gather(*(do_heartbeat(s) for s in sessions))
            phase_durations["5_heartbeat"] = time.perf_counter() - t0
            print(f"[FASE 5] Selesai {phase_durations['5_heartbeat']:.2f}s")

            # --- FASE 6: SUBMIT UJIAN MASSAL ---
            print(f"\n[FASE 6] {len(sessions)} siswa mengumpulkan ujian serentak (/submit-exam)...")
            t0 = time.perf_counter()

            async def do_submit(stu: dict):
                async with sem:
                    ts = time.perf_counter()
                    try:
                        r = await client.post(
                            "/api/cbt/student/submit-exam",
                            json={"session_id": stu["session_id"]},
                            headers={"Authorization": f"Bearer {stu['token']}", "X-Forwarded-For": stu["ip"]},
                        )
                        ms = (time.perf_counter() - ts) * 1000
                        metrics.record("6_submit_exam", ms, r.status_code, "" if r.status_code == 200 else r.text)
                    except Exception as e:
                        metrics.record("6_submit_exam", (time.perf_counter() - ts) * 1000, "EXC", f"{type(e).__name__}: {e}")

            await asyncio.gather(*(do_submit(s) for s in sessions))
            phase_durations["6_submit_exam"] = time.perf_counter() - t0
            print(f"[FASE 6] Selesai {phase_durations['6_submit_exam']:.2f}s")

        metrics.print_summary(phase_durations)
    finally:
        if do_cleanup:
            print("\n[CLEANUP] Menghapus seluruh data simulasi 1.500 siswa dari db_cbt...")
            cleanup_sim_data(num_users)
            print("[CLEANUP] Database db_cbt bersih kembali!")


def main():
    parser = argparse.ArgumentParser(description="Simulasi Beban 1.500 Peserta Ujian CBT")
    parser.add_argument("--url", default="http://127.0.0.1:5005", help="Base URL server apiCbt")
    parser.add_argument("--users", type=int, default=1500, help="Jumlah peserta simulasi")
    parser.add_argument("--concurrency", type=int, default=120, help="Jumlah request konkuren simultan")
    parser.add_argument("--answers", type=int, default=5, help="Jumlah simpan jawaban per peserta")
    parser.add_argument("--no-cleanup", action="store_true", help="Jangan hapus data dummy setelah selesai")
    args = parser.parse_args()

    asyncio.run(
        run_simulation(
            base_url=args.url,
            num_users=args.users,
            concurrency=args.concurrency,
            answers_per_student=args.answers,
            do_cleanup=not args.no_cleanup,
        )
    )


if __name__ == "__main__":
    main()
