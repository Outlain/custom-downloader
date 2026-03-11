import json
import os
import re
import shutil
import sqlite3
import ipaddress
import secrets
import socket
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, unquote

import uvicorn
from fastapi import Depends, FastAPI, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates

APP_PORT = int(os.getenv("APP_PORT", "8091"))
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
INCOMPLETE_DIR = Path(os.getenv("INCOMPLETE_DIR", "/downloads/incomplete"))
COMPLETE_DIR = Path(os.getenv("COMPLETE_DIR", "/downloads/complete"))
AUTH_USERNAME = os.getenv("AUTH_USERNAME", "").strip()
AUTH_PASSWORD = os.getenv("AUTH_PASSWORD", "").strip()
AUTH_ENABLED = bool(AUTH_USERNAME and AUTH_PASSWORD)
ALLOW_PRIVATE_NETWORK_DOWNLOADS = os.getenv("ALLOW_PRIVATE_NETWORK_DOWNLOADS", "false").lower() in {
    "1",
    "true",
    "yes",
    "on",
}
ALLOWED_URL_SCHEMES = {"http", "https", "ftp", "ftps"}

DB_PATH = DATA_DIR / "downloads.db"

if bool(AUTH_USERNAME) != bool(AUTH_PASSWORD):
    raise RuntimeError("AUTH_USERNAME and AUTH_PASSWORD must be set together")

DATA_DIR.mkdir(parents=True, exist_ok=True)
INCOMPLETE_DIR.mkdir(parents=True, exist_ok=True)
COMPLETE_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI()
templates = Jinja2Templates(directory="/app/templates")
security = HTTPBasic(auto_error=False)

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


def require_auth(credentials: HTTPBasicCredentials | None = Depends(security)):
    if not AUTH_ENABLED:
        return

    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Basic"},
        )

    username_ok = secrets.compare_digest(credentials.username, AUTH_USERNAME)
    password_ok = secrets.compare_digest(credentials.password, AUTH_PASSWORD)
    if not (username_ok and password_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Basic"},
        )


def normalize_origin(value: str) -> str:
    parsed = urlparse(value)
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def require_same_origin(request: Request):
    allowed_origin = normalize_origin(str(request.base_url))
    for header_name in ("origin", "referer"):
        candidate = request.headers.get(header_name, "")
        if not candidate:
            continue
        if normalize_origin(candidate) == allowed_origin:
            return
        break

    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-site request blocked")


def host_uses_private_network(hostname: str) -> bool:
    try:
        addrinfo = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError("Could not resolve the download host") from exc

    resolved_any = False
    for _family, _type, _proto, _canonname, sockaddr in addrinfo:
        ip_text = sockaddr[0].split("%", 1)[0]
        ip = ipaddress.ip_address(ip_text)
        resolved_any = True
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return True

    if not resolved_any:
        raise ValueError("Could not resolve the download host")
    return False


def validate_download_url(url: str) -> str:
    candidate = (url or "").strip()
    parsed = urlparse(candidate)

    if parsed.scheme.lower() not in ALLOWED_URL_SCHEMES:
        allowed = ", ".join(sorted(ALLOWED_URL_SCHEMES))
        raise ValueError(f"Only these URL schemes are allowed: {allowed}")
    if not parsed.hostname:
        raise ValueError("Download URL must include a valid host")
    if parsed.username or parsed.password:
        raise ValueError("Credentials embedded in the download URL are not allowed")
    if not ALLOW_PRIVATE_NETWORK_DOWNLOADS and host_uses_private_network(parsed.hostname):
        raise ValueError("Private or local network download targets are blocked")

    return candidate


def create_download_record(
    *,
    url: str,
    filename: str,
    status_value: str,
    error: str = "",
    headers_json: str = "",
    cookies: str = "",
    referer: str = "",
    user_agent: str = "",
) -> int:
    created = now_str()
    conn = get_db()
    cur = conn.execute(
        """
        INSERT INTO downloads (
            url, filename, status, headers_json, cookies, referer, user_agent,
            error, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """,
        (
            url,
            filename,
            status_value,
            headers_json,
            cookies,
            referer,
            user_agent,
            error,
            created,
            created,
        ),
    )
    conn.commit()
    download_id = cur.lastrowid
    conn.close()
    return download_id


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


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    )
    return response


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
def index(request: Request, _auth: None = Depends(require_auth)):
    rows = [public_download_dict(row) for row in list_downloads()]
    return templates.TemplateResponse("index.html", {"request": request, "downloads": rows})


@app.post("/add")
def add_download(
    request: Request,
    url: str = Form(...),
    filename: str = Form(""),
    user_agent: str = Form(""),
    referer: str = Form(""),
    cookies: str = Form(""),
    extra_headers: str = Form(""),
    _auth: None = Depends(require_auth),
    _same_origin: None = Depends(require_same_origin),
):
    del request  # dependency-enforced only
    raw_url = url.strip()
    sanitized_filename = filename.strip()
    headers_json = json.dumps([line.strip() for line in extra_headers.splitlines() if line.strip()])

    try:
        validated_url = validate_download_url(raw_url)
    except ValueError as exc:
        create_download_record(
            url=raw_url,
            filename=sanitized_filename,
            status_value="failed",
            error=str(exc),
        )
        return RedirectResponse(url="/", status_code=303)

    download_id = create_download_record(
        url=validated_url,
        filename=sanitized_filename,
        status_value="queued",
        headers_json=headers_json,
        cookies=cookies.strip(),
        referer=referer.strip(),
        user_agent=user_agent.strip(),
    )

    stop_flags[download_id] = False
    t = threading.Thread(target=run_download, args=(download_id,), daemon=True)
    download_threads[download_id] = t
    t.start()

    return RedirectResponse(url="/", status_code=303)


@app.post("/cancel/{download_id}")
def cancel_download(
    request: Request,
    download_id: int,
    _auth: None = Depends(require_auth),
    _same_origin: None = Depends(require_same_origin),
):
    del request  # dependency-enforced only
    row = get_download(download_id)
    if row and row["status"] in {"queued", "downloading"}:
        stop_flags[download_id] = True
    return RedirectResponse(url="/", status_code=303)


@app.post("/delete/{download_id}")
def delete_download(
    request: Request,
    download_id: int,
    _auth: None = Depends(require_auth),
    _same_origin: None = Depends(require_same_origin),
):
    del request  # dependency-enforced only
    conn = get_db()
    conn.execute("DELETE FROM downloads WHERE id=?", (download_id,))
    conn.commit()
    conn.close()
    return RedirectResponse(url="/", status_code=303)


@app.post("/delete-selected")
def delete_selected_downloads(
    request: Request,
    download_ids: str = Form(""),
    _auth: None = Depends(require_auth),
    _same_origin: None = Depends(require_same_origin),
):
    del request  # dependency-enforced only
    selected_ids: list[int] = []
    for raw_id in download_ids.split(","):
        raw_id = raw_id.strip()
        if raw_id.isdigit():
            selected_ids.append(int(raw_id))

    if selected_ids:
        placeholders = ", ".join("?" for _ in selected_ids)
        conn = get_db()
        conn.execute(f"DELETE FROM downloads WHERE id IN ({placeholders})", selected_ids)
        conn.commit()
        conn.close()

    return RedirectResponse(url="/", status_code=303)


@app.get("/api/downloads")
def api_downloads(_auth: None = Depends(require_auth)):
    rows = [public_download_dict(row) for row in list_downloads()]
    return JSONResponse(rows)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=APP_PORT)
