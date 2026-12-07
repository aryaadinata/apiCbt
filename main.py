import os
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from database import init_db
from auth import CbtRBACMiddleware, SecurityHeadersMiddleware, get_cbt_cors_config, APP_ENV
from routes.auth_routes import router as auth_router
from routes.sync_routes import router as sync_router
from routes.bank_routes import router as bank_router
from routes.exam_routes import router as exam_router
from routes.student_routes import router as student_router
from routes.proctor_routes import router as proctor_router
from routes.schedule_routes import router as schedule_router
from routes.settings_routes import router as settings_router
from routes.results_routes import router as results_router
from routes.notification_routes import router as notification_router

# Inisialisasi database PostgreSQL db_cbt saat aplikasi dimulai
init_db()

_ENABLE_DOCS = os.environ.get(
    "ENABLE_API_DOCS",
    "false" if APP_ENV == "production" else "true",
).strip().lower() in ("1", "true", "yes")

app = FastAPI(
    title="CBT High-Concurrency Service API",
    description="Layanan API Mandiri untuk Ujian Komputer (Ulangan Harian & SAS) dengan Proteksi Anti-Curang",
    version="1.0.0",
    docs_url="/docs" if _ENABLE_DOCS else None,
    redoc_url="/redoc" if _ENABLE_DOCS else None,
    openapi_url="/openapi.json" if _ENABLE_DOCS else None,
)

# 1. Middleware Header Keamanan & RBAC CBT Terpusat (di dalam CORS agar 401/403 tetap membawa header CORS)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(CbtRBACMiddleware)

# 2. Konfigurasi CORS berbasis .env (aman tanpa wildcard '*' + credentials)
_cbt_cors = get_cbt_cors_config()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cbt_cors["allow_origins"],
    allow_origin_regex=_cbt_cors["allow_origin_regex"],
    allow_credentials=_cbt_cors["allow_credentials"],
    allow_methods=_cbt_cors["allow_methods"],
    allow_headers=_cbt_cors["allow_headers"],
)

# Folder statis untuk upload gambar/audio soal
UPLOAD_DIR = os.path.join(os.path.dirname(__file__), "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)
app.mount("/static/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")

# Registrasi Router Modul
app.include_router(auth_router)
app.include_router(sync_router)
app.include_router(bank_router)
app.include_router(exam_router)
app.include_router(student_router)
app.include_router(proctor_router)
app.include_router(schedule_router)
app.include_router(settings_router)
app.include_router(results_router)
app.include_router(notification_router)

@app.get("/")
def root():
    return {
        "service": "CBT Microservice API",
        "status": "online",
        "port": 5005,
        "docs": "/docs"
    }

if __name__ == "__main__":
    current_dir = os.path.dirname(os.path.abspath(__file__))
    enable_reload = os.environ.get(
        "CBT_RELOAD",
        "false" if APP_ENV == "production" else "true",
    ).strip().lower() in ("1", "true", "yes")
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=5005,
        reload=enable_reload,
        reload_dirs=[current_dir] if enable_reload else None,
        app_dir=current_dir,
        timeout_graceful_shutdown=2,
    )
