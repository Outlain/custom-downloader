import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, unquote

import uvicorn
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates

APP_PORT = int(os.getenv("APP_PORT", "8091"))
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
INCOMPLETE_DIR = Path(os.getenv("INCOMPLETE_DIR", "/downloads/incomplete"))
COMPLETE_DIR = Path(os.getenv("COMPLETE_DIR", "/downloads/complete"))

DB_PATH = DATA_DIR / "downloads.db"

DATA_DIR.mkdir(parents=True, exist_ok=True)
INCOMPLETE_DIR.mkdir(parents=True, exist_ok=True)
COMPLETE_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI()
templates = Jinja2Templates(directory="/app/templates")

download_threads: dict[int, threading.Thread] = {}
stop_flags: dict[int, bool] = {}
PUBLIC_DOWNLOAD_FIELDS = (
    "id",
    "url",
    "filename",
    "status",
    "percent",
    "speed",
    "eta",
    "complete_path",
    "error",
)


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.execute(
        """
    CREATE TABLE IF NOT EXISTS downloads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        url TEXT NOT NULL,
        filename TEXT,
        status TEXT NOT NULL,
        headers_json TEXT,
        cookies TEXT,
        referer TEXT,
        user_agent TEXT,
        percent REAL DEFAULT 0,
        speed TEXT DEFAULT '',
        eta TEXT DEFAULT '',
        incomplete_path TEXT DEFAULT '',
        complete_path TEXT DEFAULT '',
        error TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        completed_at TEXT DEFAULT ''
    )
    """
    )
    conn.commit()
    conn.close()


def clear_stored_request_metadata():
    conn = get_db()
    conn.execute(
        """
        UPDATE downloads
        SET headers_json = '',
            cookies = '',
            referer = '',
            user_agent = ''
        WHERE headers_json != ''
           OR cookies != ''
           OR referer != ''
           OR user_agent != ''
        """
    )
    conn.commit()
    conn.close()


init_db()
clear_stored_request_metadata()


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def sanitize_filename(name: str) -> str:
    name = (name or "").strip()
    name = re.sub(r'[<>:"/\\|?*]+', "_", name)
    return name[:240] if name else ""


def split_name_ext(filename: str):
    p = Path(filename)
    return p.stem, p.suffix


def guess_filename_from_url(url: str) -> str:
    path = urlparse(url).path
    name = Path(unquote(path)).name
    return sanitize_filename(name) if name else ""


def update_download(download_id: int, **kwargs):
    if not kwargs:
        return
    kwargs["updated_at"] = now_str()
    cols = ", ".join([f"{k}=?" for k in kwargs.keys()])
    vals = list(kwargs.values())
    vals.append(download_id)
    conn = get_db()
    conn.execute(f"UPDATE downloads SET {cols} WHERE id=?", vals)
    conn.commit()
    conn.close()


def get_download(download_id: int):
    conn = get_db()
    row = conn.execute("SELECT * FROM downloads WHERE id=?", (download_id,)).fetchone()
    conn.close()
    return row


def list_downloads():
    conn = get_db()
    rows = conn.execute("SELECT * FROM downloads ORDER BY id DESC").fetchall()
    conn.close()
    return rows


def public_download_dict(row) -> dict:
    return {field: row[field] for field in PUBLIC_DOWNLOAD_FIELDS}


def build_headers_list(user_agent: str, referer: str, cookies: str, extra_headers: str):
    headers = []
    if user_agent.strip():
        headers.extend(["--header", f"User-Agent: {user_agent.strip()}"])
    if referer.strip():
        headers.extend(["--header", f"Referer: {referer.strip()}"])
    if cookies.strip():
        headers.extend(["--header", f"Cookie: {cookies.strip()}"])
    for line in extra_headers.splitlines():
        line = line.strip()
        if line:
            headers.extend(["--header", line])
    return headers


def unique_complete_path(filename: str) -> Path:
    base = COMPLETE_DIR / filename
    if not base.exists():
        return base

    stem = base.stem
    suffix = base.suffix
    i = 1
    while True:
        candidate = COMPLETE_DIR / f"{stem}_{i}{suffix}"
        if not candidate.exists():
            return candidate
        i += 1


def get_single_real_file(folder: Path):
    files = [p for p in folder.iterdir() if p.is_file() and not p.name.endswith(".aria2")]
    if len(files) == 1:
        return files[0]
    return None


def clear_request_metadata(download_id: int):
    update_download(
        download_id,
        headers_json="",
        cookies="",
        referer="",
        user_agent="",
    )


def cancel_requested(download_id: int) -> bool:
    return stop_flags.get(download_id, False)


def cleanup_job_dir(job_dir: Path | None):
    if job_dir and job_dir.exists():
        shutil.rmtree(job_dir, ignore_errors=True)


def stop_process(process):
    if process.poll() is not None:
        return

    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def finalize_cancelled_download(download_id: int, job_dir: Path | None = None):
    if job_dir is None:
        row = get_download(download_id)
        if row and row["incomplete_path"]:
            job_dir = Path(row["incomplete_path"])

    cleanup_job_dir(job_dir)
    update_download(
        download_id,
        status="cancelled",
        error="Cancelled by user",
        percent=0,
        speed="",
        eta="",
        incomplete_path="",
        complete_path="",
    )


def run_download(download_id: int):
    row = get_download(download_id)
    if row is None:
        return

    url = row["url"]
    custom_filename = sanitize_filename(row["filename"] or "")
    user_agent = row["user_agent"] or ""
    referer = row["referer"] or ""
    cookies = row["cookies"] or ""
    headers_json = row["headers_json"] or ""

    job_dir = INCOMPLETE_DIR / f"job_{download_id}"
    job_dir.mkdir(parents=True, exist_ok=True)
    process = None

    try:
        if cancel_requested(download_id):
            finalize_cancelled_download(download_id, job_dir)
            return

        update_download(
            download_id,
            status="downloading",
            error="",
            incomplete_path=str(job_dir),
        )

        extra_headers = ""
        if headers_json:
            try:
                parsed = json.loads(headers_json)
                extra_headers = "\n".join(parsed)
            except Exception:
                extra_headers = headers_json

        cmd = [
            "aria2c",
            "--dir",
            str(job_dir),
            "--continue=true",
            "--max-connection-per-server=8",
            "--split=8",
            "--min-split-size=1M",
            "--summary-interval=1",
            "--download-result=hide",
            "--console-log-level=notice",
            "--stderr=true",
            "--auto-file-renaming=true",
            "--allow-overwrite=false",
            url,
        ]

        cmd.extend(build_headers_list(user_agent, referer, cookies, extra_headers))

        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        stdout = process.stdout
        if stdout is None:
            raise RuntimeError("aria2c did not expose stdout")

        clear_request_metadata(download_id)

        if cancel_requested(download_id):
            stop_process(process)
            finalize_cancelled_download(download_id, job_dir)
            return

        current_percent = 0.0
        current_speed = ""
        current_eta = ""

        for raw_line in iter(stdout.readline, ""):
            if cancel_requested(download_id):
                stop_process(process)
                finalize_cancelled_download(download_id, job_dir)
                return

            line = raw_line.strip()

            m_pct = re.search(r"\((\d+)%\)", line)
            m_speed = re.search(r"DL:([0-9.]+[KMG]i?B)", line)
            m_eta = re.search(r"ETA:([0-9hms]+)", line)

            if m_pct:
                current_percent = float(m_pct.group(1))
            if m_speed:
                current_speed = m_speed.group(1)
            if m_eta:
                current_eta = m_eta.group(1)

            update_download(
                download_id,
                percent=current_percent,
                speed=current_speed,
                eta=current_eta,
                incomplete_path=str(job_dir),
            )

        process.wait()

        if cancel_requested(download_id):
            finalize_cancelled_download(download_id, job_dir)
            return

        if process.returncode != 0:
            update_download(download_id, status="failed", error=f"aria2c exited with code {process.returncode}")
            return

        finished_file = get_single_real_file(job_dir)
        if not finished_file:
            update_download(
                download_id,
                status="failed",
                error="Download finished but could not determine final file",
            )
            return

        source_name = sanitize_filename(finished_file.name)
        if not source_name:
            source_name = guess_filename_from_url(url) or f"download_{download_id}"

        _source_stem, source_ext = split_name_ext(source_name)

        if custom_filename:
            override_stem = sanitize_filename(Path(custom_filename).stem)
            final_name = f"{override_stem}{source_ext}" if source_ext else override_stem
        else:
            final_name = source_name

        final_complete_path = unique_complete_path(final_name)

        update_download(download_id, status="moving", percent=100)

        if cancel_requested(download_id):
            finalize_cancelled_download(download_id, job_dir)
            return

        shutil.move(str(finished_file), str(final_complete_path))

        cleanup_job_dir(job_dir)

        update_download(
            download_id,
            status="complete",
            filename=final_name,
            percent=100,
            speed="",
            eta="",
            incomplete_path="",
            complete_path=str(final_complete_path),
            completed_at=now_str(),
        )

    except Exception as e:
        if cancel_requested(download_id):
            if process is not None:
                stop_process(process)
            finalize_cancelled_download(download_id, job_dir)
        else:
            update_download(download_id, status="failed", error=str(e))
    finally:
        stop_flags.pop(download_id, None)
        download_threads.pop(download_id, None)


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    rows = [public_download_dict(row) for row in list_downloads()]
    return templates.TemplateResponse("index.html", {"request": request, "downloads": rows})


@app.post("/add")
def add_download(
    url: str = Form(...),
    filename: str = Form(""),
    user_agent: str = Form(""),
    referer: str = Form(""),
    cookies: str = Form(""),
    extra_headers: str = Form(""),
):
    created = now_str()
    conn = get_db()
    cur = conn.execute(
        """
        INSERT INTO downloads (
            url, filename, status, headers_json, cookies, referer, user_agent,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """,
        (
            url.strip(),
            filename.strip(),
            "queued",
            json.dumps([line.strip() for line in extra_headers.splitlines() if line.strip()]),
            cookies.strip(),
            referer.strip(),
            user_agent.strip(),
            created,
            created,
        ),
    )
    conn.commit()
    download_id = cur.lastrowid
    conn.close()

    stop_flags[download_id] = False
    t = threading.Thread(target=run_download, args=(download_id,), daemon=True)
    download_threads[download_id] = t
    t.start()

    return RedirectResponse(url="/", status_code=303)


@app.post("/cancel/{download_id}")
def cancel_download(download_id: int):
    row = get_download(download_id)
    if row and row["status"] in {"queued", "downloading"}:
        stop_flags[download_id] = True
    return RedirectResponse(url="/", status_code=303)


@app.post("/delete/{download_id}")
def delete_download(download_id: int):
    conn = get_db()
    conn.execute("DELETE FROM downloads WHERE id=?", (download_id,))
    conn.commit()
    conn.close()
    return RedirectResponse(url="/", status_code=303)


@app.get("/api/downloads")
def api_downloads():
    rows = [public_download_dict(row) for row in list_downloads()]
    return JSONResponse(rows)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=APP_PORT)
