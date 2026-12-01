"""
KANTOR VIRTUAL — Mission Control untuk tim AI.

Aplikasi lokal (FastAPI + SQLite). Menampilkan:
  - Dashboard ringkasan
  - Kantor virtual (status agen per ruangan)
  - Papan tugas (kanban)
  - Proyek & tahap rilis
  - Aktivitas nyata dari Hermes (state.db)
  - Jadwal
  - Skill/knowledge

Status agen runtime dibaca LANGSUNG dari ~/.hermes/state.db (read-only),
jadi yang tampil adalah kondisi sebenarnya, bukan dekorasi.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
HERMES_HOME = Path(os.getenv("HERMES_HOME", Path.home() / "AppData" / "Local" / "hermes"))
STATE_DB = HERMES_HOME / "state.db"
SKILLS_DIR = HERMES_HOME / "skills"
_VERCEL = bool(os.getenv("VERCEL"))
APP_DB = Path("/tmp/kantor.db") if _VERCEL else BASE_DIR / "kantor.db"

app = FastAPI(title="Kantor Virtual — Mission Control", version="1.0.0")

WIB = timezone_wib = None  # placeholder agar linter tenang


# --------------------------------------------------------------------------
# Database aplikasi
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nama TEXT NOT NULL UNIQUE,
    peran TEXT DEFAULT '',
    tanggung_jawab TEXT DEFAULT '',
    ruangan TEXT DEFAULT 'meja',
    aktif INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nama TEXT NOT NULL,
    deskripsi TEXT DEFAULT '',
    tahap TEXT DEFAULT 'brief',
    target_rilis TEXT DEFAULT '',
    repo_path TEXT DEFAULT '',
    url_demo TEXT DEFAULT '',
    dibuat REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    judul TEXT NOT NULL,
    deskripsi TEXT DEFAULT '',
    agent_id INTEGER,
    project_id INTEGER,
    status TEXT DEFAULT 'backlog',
    prioritas TEXT DEFAULT 'normal',
    dibuat REAL DEFAULT 0,
    diperbarui REAL DEFAULT 0,
    selesai_pada REAL
);
CREATE TABLE IF NOT EXISTS schedule (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    judul TEXT NOT NULL,
    agent_id INTEGER,
    kapan TEXT DEFAULT '',
    catatan TEXT DEFAULT '',
    aktif INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    waktu REAL DEFAULT 0,
    jenis TEXT DEFAULT 'info',
    teks TEXT DEFAULT '',
    agent_id INTEGER
);
"""

SEED_AGENTS = [
    ("Lead Agent", "Orkestrasi", "Terima kebutuhan dari owner, susun rencana, delegasi, jaga konteks proyek."),
    ("Lead Engineer", "Spesifikasi & Review", "Pecah requirement jadi spesifikasi produk dan tiket teknis, review hasil kerja."),
    ("Frontend Dev", "UI/Web", "Bangun antarmuka, komponen, navigasi, dan integrasi API."),
    ("Backend Dev", "API & Data", "Bangun endpoint, model data, autentikasi, dan integrasi layanan."),
    ("QA & Release", "Uji & Rilis", "Uji alur, perbaiki bug, siapkan build dan langkah rilis."),
]


@contextmanager
def db():
    conn = sqlite3.connect(APP_DB)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with db() as conn:
        conn.executescript(SCHEMA)
        n = conn.execute("SELECT COUNT(*) c FROM agents").fetchone()["c"]
        if n == 0:
            for nama, peran, tj in SEED_AGENTS:
                conn.execute(
                    "INSERT INTO agents (nama, peran, tanggung_jawab) VALUES (?,?,?)",
                    (nama, peran, tj),
                )
            now = time.time()
            conn.execute(
                "INSERT INTO projects (nama, deskripsi, tahap, dibuat) VALUES (?,?,?,?)",
                ("Kantor Virtual", "Mission control untuk memantau tim AI dan progres rilis.", "build", now),
            )
            contoh = [
                ("Susun spesifikasi produk", "Lead Engineer", "done"),
                ("Bangun dashboard ringkasan", "Frontend Dev", "progress"),
                ("Endpoint papan tugas", "Backend Dev", "progress"),
                ("Uji alur kantor virtual", "QA & Release", "review"),
                ("Rencana rilis versi 1.0", "Lead Agent", "backlog"),
            ]
            ids = {r["nama"]: r["id"] for r in conn.execute("SELECT id, nama FROM agents")}
            for judul, agen, status in contoh:
                conn.execute(
                    "INSERT INTO tasks (judul, agent_id, project_id, status, dibuat, diperbarui) VALUES (?,?,?,?,?,?)",
                    (judul, ids.get(agen), 1, status, now, now),
                )


init_db()


# --------------------------------------------------------------------------
# Baca data Hermes (read-only)
# --------------------------------------------------------------------------
def state_conn() -> Optional[sqlite3.Connection]:
    if not STATE_DB.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def runtime_snapshot() -> dict:
    """Status runtime Hermes yang sebenarnya."""
    now = time.time()
    out = {
        "tersedia": False,
        "gateway_online": False,
        "heartbeat_detik": None,
        "sesi_aktif": [],
        "sesi_total": 0,
        "pesan_total": 0,
    }
    conn = state_conn()
    if conn is None:
        return out
    try:
        out["tersedia"] = True
        hb = conn.execute(
            "SELECT pid, last_heartbeat FROM gateway_heartbeats ORDER BY last_heartbeat DESC LIMIT 1"
        ).fetchone()
        if hb:
            delta = now - float(hb["last_heartbeat"] or 0)
            out["heartbeat_detik"] = int(delta)
            out["gateway_online"] = delta < 120

        leases = {
            r["conversation_id"]: r["expires_at"]
            for r in conn.execute("SELECT conversation_id, expires_at FROM session_turn_leases")
        }

        for s in conn.execute(
            """
            SELECT id, source, display_name, title, last_activity_at,
                   message_count, profile_name, archived
            FROM sessions
            WHERE COALESCE(archived, 0) = 0
            ORDER BY COALESCE(last_activity_at, started_at) DESC
            LIMIT 20
            """
        ):
            exp = leases.get(s["id"])
            sedang_jalan = bool(exp and float(exp) > now)
            out["sesi_total"] += 1
            item = {
                "id": s["id"],
                "sumber": s["source"],
                "nama": s["display_name"] or s["title"] or s["id"][:18],
                "judul": s["title"] or "",
                "profil": s["profile_name"] or "default",
                "pesan": int(s["message_count"] or 0),
                "aktivitas_terakhir": s["last_activity_at"],
                "bekerja": sedang_jalan,
            }
            if sedang_jalan:
                out["sesi_aktif"].append(item)
        out["pesan_total"] = int(
            conn.execute("SELECT COUNT(*) c FROM messages").fetchone()["c"]
        )
    except sqlite3.Error as e:
        out["error"] = str(e)
    finally:
        conn.close()
    return out


def recent_activity(limit: int = 40) -> list[dict]:
    conn = state_conn()
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT m.role, m.tool_name, m.timestamp, m.content, m.tool_calls,
                   s.display_name, s.title, s.source
            FROM messages m
            LEFT JOIN sessions s ON s.id = m.session_id
            WHERE m.role IN ('user','assistant','tool')
            ORDER BY m.id DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        hasil = []
        for r in rows:
            teks = (r["content"] or "").strip().replace("\n", " ")
            if r["role"] == "tool":
                teks = f"{r['tool_name'] or 'tool'}: {teks[:160]}"
                jenis = "tool"
            elif r["role"] == "user":
                jenis = "user"
                teks = teks[:180]
            else:
                jenis = "bot"
                if not teks and r["tool_calls"]:
                    try:
                        calls = json.loads(r["tool_calls"])
                        nama = [c.get("function", {}).get("name") or c.get("name", "tool")
                                for c in calls if isinstance(c, dict)]
                        teks = "memakai tool: " + ", ".join(nama[:4])
                    except (json.JSONDecodeError, TypeError):
                        teks = "menjalankan tool"
                teks = (teks or "membalas")[:180]
            hasil.append(
                {
                    "waktu": r["timestamp"],
                    "jenis": jenis,
                    "teks": teks or "(kosong)",
                    "asal": r["display_name"] or r["title"] or r["source"] or "",
                }
            )
        return hasil
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def daftar_skill() -> list[dict]:
    hasil = []
    if not SKILLS_DIR.exists():
        return hasil
    for path in sorted(SKILLS_DIR.rglob("SKILL.md")):
        try:
            isi = path.read_text(encoding="utf-8", errors="ignore")[:1500]
        except OSError:
            continue
        nama = path.parent.name
        desk = ""
        m = re.search(r"^description:\s*(.+)$", isi, re.MULTILINE)
        if m:
            desk = m.group(1).strip().strip('"')
        kategori = path.parent.parent.name if path.parent.parent != SKILLS_DIR else "umum"
        hasil.append({"nama": nama, "deskripsi": desk, "kategori": kategori})
    return hasil


# --------------------------------------------------------------------------
# Skema request
# --------------------------------------------------------------------------
class TaskIn(BaseModel):
    judul: str
    deskripsi: str = ""
    agent_id: Optional[int] = None
    project_id: Optional[int] = None
    status: str = "backlog"
    prioritas: str = "normal"


class TaskPatch(BaseModel):
    judul: Optional[str] = None
    deskripsi: Optional[str] = None
    agent_id: Optional[int] = None
    status: Optional[str] = None
    prioritas: Optional[str] = None


class ProjectIn(BaseModel):
    nama: str
    deskripsi: str = ""
    tahap: str = "brief"
    target_rilis: str = ""
    repo_path: str = ""
    url_demo: str = ""


class ScheduleIn(BaseModel):
    judul: str
    agent_id: Optional[int] = None
    kapan: str = ""
    catatan: str = ""


STATUS_SAH = {"backlog", "progress", "review", "done"}
TAHAP_SAH = ["brief", "spec", "build", "test", "release"]


def catat(conn, jenis: str, teks: str, agent_id=None) -> None:
    conn.execute(
        "INSERT INTO activity (waktu, jenis, teks, agent_id) VALUES (?,?,?,?)",
        (time.time(), jenis, teks, agent_id),
    )


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------
@app.get("/api/overview")
def overview():
    rt = runtime_snapshot()
    with db() as conn:
        agen = [dict(r) for r in conn.execute("SELECT * FROM agents ORDER BY id")]
        tugas = [dict(r) for r in conn.execute("SELECT * FROM tasks")]
        proyek = [dict(r) for r in conn.execute("SELECT * FROM projects ORDER BY id")]
        jadwal = [dict(r) for r in conn.execute("SELECT * FROM schedule WHERE aktif=1 ORDER BY id DESC LIMIT 5")]
        log_app = [dict(r) for r in conn.execute("SELECT * FROM activity ORDER BY id DESC LIMIT 10")]

    hitung = {s: 0 for s in STATUS_SAH}
    for t in tugas:
        hitung[t["status"]] = hitung.get(t["status"], 0) + 1

    for a in agen:
        milik = [t for t in tugas if t["agent_id"] == a["id"]]
        a["tugas_aktif"] = sum(1 for t in milik if t["status"] in ("progress", "review"))
        a["tugas_selesai"] = sum(1 for t in milik if t["status"] == "done")
        if not a["aktif"]:
            a["status"] = "offline"
        elif any(t["status"] == "progress" for t in milik):
            a["status"] = "bekerja"
        elif any(t["status"] == "review" for t in milik):
            a["status"] = "review"
        else:
            a["status"] = "idle"

    return {
        "waktu_server": time.time(),
        "runtime": rt,
        "kpi": {
            "agen": len([a for a in agen if a["aktif"]]),
            "bekerja": sum(1 for a in agen if a["status"] == "bekerja"),
            "tugas_terbuka": hitung.get("backlog", 0) + hitung.get("progress", 0) + hitung.get("review", 0),
            "selesai": hitung.get("done", 0),
            "proyek": len(proyek),
            "sesi_aktif": len(rt["sesi_aktif"]),
        },
        "status_tugas": hitung,
        "agen": agen,
        "proyek": proyek,
        "jadwal": jadwal,
        "log": log_app,
        "aktivitas": recent_activity(12),
    }


@app.get("/api/office")
def office():
    with db() as conn:
        agen = [dict(r) for r in conn.execute("SELECT * FROM agents ORDER BY id")]
        tugas = [dict(r) for r in conn.execute("SELECT * FROM tasks")]

    ruangan = {"meja": [], "rapat": [], "pantry": [], "rumah": []}
    for a in agen:
        milik = [t for t in tugas if t["agent_id"] == a["id"]]
        progres = [t for t in milik if t["status"] == "progress"]
        review = [t for t in milik if t["status"] == "review"]
        if not a["aktif"]:
            status, room = "offline", "rumah"
        elif progres:
            status, room = "bekerja", "meja"
        elif review:
            status, room = "review", "rapat"
        else:
            status, room = "idle", "pantry"
        a["status"] = status
        a["tugas_sekarang"] = progres[0]["judul"] if progres else (review[0]["judul"] if review else "")
        ruangan[room].append(a)

    return {
        "ruangan": ruangan,
        "runtime": runtime_snapshot(),
        "legenda": {
            "bekerja": "Sedang mengerjakan tugas (ada tugas berstatus progress)",
            "review": "Menunggu review / rapat",
            "idle": "Siap, belum ada tugas",
            "offline": "Nonaktif",
        },
    }


@app.get("/api/board")
def board():
    with db() as conn:
        tugas = [dict(r) for r in conn.execute("SELECT * FROM tasks ORDER BY id DESC")]
        agen = {r["id"]: r["nama"] for r in conn.execute("SELECT id, nama FROM agents")}
        proyek = {r["id"]: r["nama"] for r in conn.execute("SELECT id, nama FROM projects")}
    for t in tugas:
        t["agen"] = agen.get(t["agent_id"], "")
        t["proyek"] = proyek.get(t["project_id"], "")
    kolom = {s: [t for t in tugas if t["status"] == s] for s in ["backlog", "progress", "review", "done"]}
    return {"kolom": kolom, "agen": [{"id": k, "nama": v} for k, v in agen.items()],
            "proyek": [{"id": k, "nama": v} for k, v in proyek.items()]}


@app.post("/api/tasks")
def buat_tugas(body: TaskIn):
    if body.status not in STATUS_SAH:
        raise HTTPException(400, "Status tidak dikenal")
    now = time.time()
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO tasks (judul, deskripsi, agent_id, project_id, status, prioritas, dibuat, diperbarui)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (body.judul, body.deskripsi, body.agent_id, body.project_id, body.status, body.prioritas, now, now),
        )
        catat(conn, "tugas", f"Tugas baru: {body.judul}", body.agent_id)
        return {"id": cur.lastrowid}


@app.patch("/api/tasks/{task_id}")
def ubah_tugas(task_id: int, body: TaskPatch):
    with db() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Tugas tidak ditemukan")
        data = dict(row)
        for k, v in body.model_dump(exclude_none=True).items():
            data[k] = v
        if body.status and body.status not in STATUS_SAH:
            raise HTTPException(400, "Status tidak dikenal")
        selesai = time.time() if data["status"] == "done" else None
        conn.execute(
            "UPDATE tasks SET judul=?, deskripsi=?, agent_id=?, status=?, prioritas=?, diperbarui=?, selesai_pada=? WHERE id=?",
            (data["judul"], data["deskripsi"], data["agent_id"], data["status"],
             data["prioritas"], time.time(), selesai, task_id),
        )
        if body.status and body.status != row["status"]:
            catat(conn, "tugas", f"{data['judul']} → {body.status}", data["agent_id"])
        return {"ok": True}


@app.delete("/api/tasks/{task_id}")
def hapus_tugas(task_id: int):
    with db() as conn:
        conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        return {"ok": True}


@app.get("/api/projects")
def projects():
    with db() as conn:
        proyek = [dict(r) for r in conn.execute("SELECT * FROM projects ORDER BY id DESC")]
        tugas = [dict(r) for r in conn.execute("SELECT * FROM tasks")]
    for p in proyek:
        milik = [t for t in tugas if t["project_id"] == p["id"]]
        p["total_tugas"] = len(milik)
        p["selesai"] = sum(1 for t in milik if t["status"] == "done")
        p["progres"] = round(100 * p["selesai"] / len(milik)) if milik else 0
        p["tahap_index"] = TAHAP_SAH.index(p["tahap"]) if p["tahap"] in TAHAP_SAH else 0
    return {"proyek": proyek, "tahap": TAHAP_SAH}


@app.post("/api/projects")
def buat_proyek(body: ProjectIn):
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO projects (nama, deskripsi, tahap, target_rilis, repo_path, url_demo, dibuat)"
            " VALUES (?,?,?,?,?,?,?)",
            (body.nama, body.deskripsi, body.tahap, body.target_rilis, body.repo_path, body.url_demo, time.time()),
        )
        catat(conn, "proyek", f"Proyek baru: {body.nama}")
        return {"id": cur.lastrowid}


@app.patch("/api/projects/{pid}")
def ubah_proyek(pid: int, body: dict):
    with db() as conn:
        row = conn.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        if not row:
            raise HTTPException(404, "Proyek tidak ditemukan")
        data = dict(row)
        for k in ("nama", "deskripsi", "tahap", "target_rilis", "repo_path", "url_demo"):
            if k in body and body[k] is not None:
                data[k] = body[k]
        if data["tahap"] not in TAHAP_SAH:
            raise HTTPException(400, "Tahap tidak dikenal")
        conn.execute(
            "UPDATE projects SET nama=?, deskripsi=?, tahap=?, target_rilis=?, repo_path=?, url_demo=? WHERE id=?",
            (data["nama"], data["deskripsi"], data["tahap"], data["target_rilis"],
             data["repo_path"], data["url_demo"], pid),
        )
        if body.get("tahap") and body["tahap"] != row["tahap"]:
            catat(conn, "proyek", f"{data['nama']} → tahap {data['tahap']}")
        return {"ok": True}


@app.get("/api/activity")
def activity(limit: int = 50):
    with db() as conn:
        log_app = [dict(r) for r in conn.execute("SELECT * FROM activity ORDER BY id DESC LIMIT ?", (limit,))]
    return {"hermes": recent_activity(limit), "aplikasi": log_app}


@app.get("/api/schedule")
def schedule_list():
    with db() as conn:
        jadwal = [dict(r) for r in conn.execute("SELECT * FROM schedule ORDER BY id DESC")]
        agen = {r["id"]: r["nama"] for r in conn.execute("SELECT id, nama FROM agents")}
    for j in jadwal:
        j["agen"] = agen.get(j["agent_id"], "")
    return {"jadwal": jadwal}


@app.post("/api/schedule")
def buat_jadwal(body: ScheduleIn):
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO schedule (judul, agent_id, kapan, catatan) VALUES (?,?,?,?)",
            (body.judul, body.agent_id, body.kapan, body.catatan),
        )
        catat(conn, "jadwal", f"Jadwal: {body.judul}", body.agent_id)
        return {"id": cur.lastrowid}


@app.delete("/api/schedule/{sid}")
def hapus_jadwal(sid: int):
    with db() as conn:
        conn.execute("DELETE FROM schedule WHERE id=?", (sid,))
        return {"ok": True}


@app.get("/api/agents")
def agents():
    with db() as conn:
        return {"agen": [dict(r) for r in conn.execute("SELECT * FROM agents ORDER BY id")]}


@app.get("/api/skills")
def skills():
    data = daftar_skill()
    grup: dict[str, list] = {}
    for s in data:
        grup.setdefault(s["kategori"], []).append(s)
    return {"total": len(data), "kategori": grup}


@app.get("/api/runtime")
def runtime():
    return runtime_snapshot()


@app.get("/")
def index():
    return FileResponse(BASE_DIR / "static" / "index.html")


app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8100")))
