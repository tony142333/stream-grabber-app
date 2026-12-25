import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from typing import List

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel

SOURCE_DIR = os.path.expanduser("~/downloads")
TEMP_DIR = os.path.expanduser("~")
THUMB_DIR = "/tmp/batcher_thumbs"
DEFAULT_BUCKET = "mybuckets123tarunv7"
S3_REGION = "ap-south-2"
VIDEO_EXTS = {"mp4", "mkv", "avi", "mov", "webm", "m4v", "ts"}
MEDIA_EXTS = VIDEO_EXTS | {"mp3", "flac", "aac", "jpg", "jpeg", "png", "webp"}
JUNK_EXTS = {"nfo", "txt", "srt", "url", "lnk", "db", "ini", "sfv", "tmp", "aria2"}

os.makedirs(THUMB_DIR, exist_ok=True)
router = APIRouter(prefix="/batcher", tags=["batcher"])

subscribers: set = set()
main_loop = None


def _emit(payload: dict):
    msg = json.dumps(payload)
    for q in list(subscribers):
        q.put_nowait(msg)


def emit_sync(payload: dict):
    if main_loop:
        main_loop.call_soon_threadsafe(_emit, payload)


def safe_source_path(name: str) -> str:
    clean = os.path.basename(name.strip("/"))
    full = os.path.realpath(os.path.join(SOURCE_DIR, clean))
    if not full.startswith(os.path.realpath(SOURCE_DIR) + os.sep):
        raise HTTPException(400, "Invalid path")
    return full


def get_path_size(path: str) -> int:
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            fp = os.path.join(root, f)
            if os.path.isfile(fp):
                total += os.path.getsize(fp)
    return total


def find_built_archives(name: str, fmt: str) -> List[str]:
    out = []
    if not name:
        return out
    for entry in os.scandir(TEMP_DIR):
        if not entry.is_file():
            continue
        fn = entry.name
        if fn == f"{name}.{fmt}" or (fn.startswith(f"{name}.part") and fn.endswith(f".{fmt}")):
            out.append(entry.path)
    return sorted(out)


class DeleteFilesReq(BaseModel):
    files: List[str]


class S3DeleteReq(BaseModel):
    key: str
    bucket: str = DEFAULT_BUCKET


class ArchiveActionReq(BaseModel):
    archive_id: str
    name: str
    fmt: str = "rar"
    level: int = 0
    split_mb: int = 0
    password: str = ""
    files: List[str] = []
    bucket: str = DEFAULT_BUCKET
    prefix: str = ""
    do_verify: bool = True
    do_upload: bool = True
    delete_archive_after: bool = True
    delete_originals_after: bool = False


class BatchRunAllReq(BaseModel):
    archives: List[ArchiveActionReq]


@router.get("/api/state")
def get_state():
    os.makedirs(SOURCE_DIR, exist_ok=True)
    items = []
    for entry in os.scandir(SOURCE_DIR):
        if entry.name.endswith(".aria2"):
            continue
        ext = entry.name.rsplit(".", 1)[-1].lower() if "." in entry.name else ""
        sz = get_path_size(entry.path)
        items.append({
            "name": entry.name,
            "is_dir": entry.is_dir(),
            "is_video": (not entry.is_dir()) and (ext in VIDEO_EXTS),
            "size_bytes": sz,
            "is_junk": ext in JUNK_EXTS,
            "is_media": ext in MEDIA_EXTS,
        })
    items.sort(key=lambda x: x["name"].lower())

    total, used, free = shutil.disk_usage(TEMP_DIR)
    staged = []
    for entry in os.scandir(TEMP_DIR):
        if entry.is_file() and (entry.name.endswith(".rar") or entry.name.endswith(".zip")):
            staged.append({"name": entry.name, "size_bytes": entry.stat().st_size})
    staged.sort(key=lambda x: x["name"].lower())

    return {
        "files": items,
        "staged_archives": staged,
        "disk": {"total": total, "used": used, "free": free},
        "bucket": DEFAULT_BUCKET,
        "region": S3_REGION,
    }


@router.get("/api/thumb/{name:path}")
def get_thumbnail(name: str):
    p = safe_source_path(name)
    if not os.path.isfile(p):
        raise HTTPException(404, "File not found")
    stat = os.stat(p)
    key = hashlib.md5(f"{p}:{stat.st_mtime}:{stat.st_size}".encode()).hexdigest()
    thumb_path = os.path.join(THUMB_DIR, f"{key}.jpg")
    if not os.path.isfile(thumb_path):
        for seek in ("00:00:05", "00:00:00"):
            res = subprocess.run(
                ["ffmpeg", "-y", "-ss", seek, "-i", p, "-frames:v", "1", "-vf", "scale=240:-1", "-q:v", "5", thumb_path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15
            )
            if res.returncode == 0 and os.path.isfile(thumb_path) and os.path.getsize(thumb_path) > 0:
                break
    if not os.path.isfile(thumb_path):
        raise HTTPException(404, "Could not generate thumbnail")
    return FileResponse(thumb_path, media_type="image/jpeg")


# ----------------- Interactive S3 Explorer ----------------- #
@router.get("/api/s3/list")
def s3_list(prefix: str = "", bucket: str = DEFAULT_BUCKET):
    clean_prefix = prefix.lstrip("/")
    cmd = ["aws", "s3api", "list-objects-v2", "--bucket", bucket, "--region", S3_REGION, "--delimiter", "/", "--output", "json"]
    if clean_prefix:
        cmd += ["--prefix", clean_prefix]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        raise HTTPException(502, f"S3 list failed: {res.stderr.strip()}")
    data = json.loads(res.stdout or "{}")
    folders = [cp["Prefix"] for cp in data.get("CommonPrefixes", [])]
    objects = [
        {"key": o["Key"], "name": o["Key"].split("/")[-1], "size": o["Size"], "modified": o["LastModified"]}
        for o in data.get("Contents", []) if o["Key"] != clean_prefix
    ]
    return {"bucket": bucket, "prefix": clean_prefix, "folders": folders, "objects": objects}


@router.post("/api/s3/delete")
def s3_delete(req: S3DeleteReq):
    res = subprocess.run(
        ["aws", "s3api", "delete-object", "--bucket", req.bucket, "--key", req.key, "--region", S3_REGION],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    if res.returncode != 0:
        raise HTTPException(502, f"S3 delete failed: {res.stderr.strip()}")
    emit_sync({"type": "log", "text": f"[S3 DELETE] Removed s3://{req.bucket}/{req.key}"})
    return {"deleted": req.key}


# ----------------- Local Cleanup ----------------- #
@router.post("/api/delete-files")
def delete_files(req: DeleteFilesReq):
    deleted = []
    for name in req.files:
        p = safe_source_path(name)
        if os.path.isdir(p):
            shutil.rmtree(p)
            deleted.append(name)
        elif os.path.isfile(p):
            os.remove(p)
            deleted.append(name)
    emit_sync({"type": "log", "text": f"[DELETE] Removed {len(deleted)} item(s) from downloads"})
    return {"deleted": deleted}


@router.post("/api/cleanup-staged")
def cleanup_staged():
    removed = []
    for entry in os.scandir(TEMP_DIR):
        if entry.is_file() and (entry.name.endswith(".rar") or entry.name.endswith(".zip")):
            os.remove(entry.path)
            removed.append(entry.name)
    for entry in os.scandir(SOURCE_DIR):
        if entry.is_file() and entry.name.endswith(".aria2"):
            os.remove(entry.path)
            removed.append(entry.name)
    emit_sync({"type": "log", "text": f"[CLEANUP] Removed {len(removed)} staged/temp file(s)"})
    return {"removed": removed}


# ----------------- Archive Workers ----------------- #
def _build_worker(req: ArchiveActionReq) -> bool:
    aid = req.archive_id
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", req.name.strip()) or f"archive_{aid}"
    fmt = "zip" if req.fmt.lower() == "zip" else "rar"
    outfile = os.path.join(TEMP_DIR, f"{name}.{fmt}")

    for old in find_built_archives(name, fmt):
        os.remove(old)

    valid_files = [os.path.basename(f) for f in req.files if os.path.exists(safe_source_path(f))]
    if not valid_files:
        emit_sync({"type": "status", "id": aid, "state": "error", "msg": "No valid files selected"})
        return False

    total_bytes = sum(get_path_size(safe_source_path(f)) for f in valid_files)
    lvl = req.level
    if lvl > 0 and all((f.rsplit(".", 1)[-1].lower() in MEDIA_EXTS) for f in valid_files if "." in f):
        lvl = 0
        emit_sync({"type": "log", "text": f"[{name}] All media — auto-switching to store mode (level 0)"})

    emit_sync({"type": "status", "id": aid, "state": "building", "msg": f"Building {name}.{fmt}...", "pct": 0})
    emit_sync({"type": "log", "text": f"[BUILD] Starting {name}.{fmt} ({len(valid_files)} items)"})

    if fmt == "zip":
        cmd = ["zip", "-r", f"-{lvl}"]
        if req.password:
            cmd += ["-P", req.password]
        cmd += [outfile] + valid_files
    else:
        cmd = ["rar", "a", "-r", f"-m{lvl}", "-ep1"]
        if req.split_mb > 0:
            cmd += [f"-v{req.split_mb}m"]
        if req.password:
            cmd += [f"-p{req.password}"]
        cmd += [outfile] + valid_files

    proc = subprocess.Popen(cmd, cwd=SOURCE_DIR, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    while proc.poll() is None:
        cur = sum(os.path.getsize(p) for p in find_built_archives(name, fmt) if os.path.exists(p))
        pct = min(99, int((cur / total_bytes) * 100)) if total_bytes else 0
        emit_sync({"type": "progress", "id": aid, "pct": pct, "msg": f"Building {name}.{fmt} ({pct}%)"})
        time.sleep(0.5)

    if proc.returncode != 0:
        err = (proc.stderr.read() or "").strip()[-200:]
        emit_sync({"type": "status", "id": aid, "state": "error", "msg": f"Build failed: {err}"})
        emit_sync({"type": "log", "text": f"[ERROR] Build failed for {name}.{fmt}: {err}"})
        return False

    if fmt == "zip" and req.split_mb > 0 and os.path.isfile(outfile):
        emit_sync({"type": "log", "text": f"[SPLIT] Splitting {name}.zip into {req.split_mb}MB parts..."})
        subprocess.run(
            ["split", "-b", f"{req.split_mb}M", "-d", "--additional-suffix=.zip", outfile, os.path.join(TEMP_DIR, f"{name}.part")],
            check=True,
        )
        os.remove(outfile)

    built = [os.path.basename(p) for p in find_built_archives(name, fmt)]
    emit_sync({"type": "status", "id": aid, "state": "built", "msg": f"Built {len(built)} file(s)", "pct": 100})
    emit_sync({"type": "log", "text": f"[BUILD OK] Created: {', '.join(built)}"})
    return True


def _verify_worker(req: ArchiveActionReq) -> bool:
    aid = req.archive_id
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", req.name.strip())
    fmt = "zip" if req.fmt.lower() == "zip" else "rar"
    built = find_built_archives(name, fmt)
    if not built:
        emit_sync({"type": "status", "id": aid, "state": "error", "msg": "No built archive found"})
        return False

    emit_sync({"type": "status", "id": aid, "state": "verifying", "msg": "Verifying integrity..."})
    emit_sync({"type": "log", "text": f"[VERIFY] Testing {os.path.basename(built[0])}..."})

    cmd = ["rar", "t", f"-p{req.password}" if req.password else "-p-", built[0]] if fmt == "rar" else ["zip", "-T", built[0]]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if res.returncode != 0:
        emit_sync({"type": "status", "id": aid, "state": "error", "msg": "Integrity check failed"})
        emit_sync({"type": "log", "text": f"[VERIFY FAIL] {(res.stdout or '').strip()[-200:]}"})
        return False

    emit_sync({"type": "status", "id": aid, "state": "verified", "msg": "Integrity OK ✓"})
    emit_sync({"type": "log", "text": f"[VERIFY OK] {name}.{fmt} passed"})
    return True


def _upload_worker(req: ArchiveActionReq) -> bool:
    aid = req.archive_id
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", req.name.strip())
    fmt = "zip" if req.fmt.lower() == "zip" else "rar"
    built = find_built_archives(name, fmt)
    if not built:
        emit_sync({"type": "status", "id": aid, "state": "error", "msg": "No built archive found"})
        return False

    prefix = req.prefix.strip("/")
    prefix = f"{prefix}/" if prefix else ""

    for idx, fpath in enumerate(built, 1):
        fname = os.path.basename(fpath)
        s3_uri = f"s3://{req.bucket}/{prefix}{fname}"
        emit_sync({"type": "status", "id": aid, "state": "uploading", "msg": f"Uploading {idx}/{len(built)}: {fname}"})
        emit_sync({"type": "log", "text": f"[S3] Uploading {fname} -> {s3_uri}"})

        res = subprocess.run(
            ["aws", "s3", "cp", fpath, s3_uri, "--region", S3_REGION, "--no-progress"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        if res.returncode != 0:
            emit_sync({"type": "status", "id": aid, "state": "error", "msg": f"S3 upload failed: {fname}"})
            emit_sync({"type": "log", "text": f"[S3 FAIL] {res.stdout}"})
            return False

        head = subprocess.run(
            ["aws", "s3api", "head-object", "--bucket", req.bucket, "--key", f"{prefix}{fname}", "--region", S3_REGION],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        if head.returncode != 0:
            emit_sync({"type": "status", "id": aid, "state": "error", "msg": f"S3 verify failed: {fname}"})
            return False

        emit_sync({"type": "log", "text": f"[S3 VERIFIED] {fname} confirmed in S3"})
        if req.delete_archive_after and os.path.isfile(fpath):
            os.remove(fpath)
            emit_sync({"type": "log", "text": f"[POST] Deleted staged {fname}"})

    if req.delete_originals_after:
        for f in req.files:
            p = safe_source_path(f)
            if os.path.isdir(p):
                shutil.rmtree(p)
            elif os.path.isfile(p):
                os.remove(p)
        emit_sync({"type": "log", "text": f"[POST] Deleted {len(req.files)} original file(s) from downloads"})

    emit_sync({"type": "status", "id": aid, "state": "uploaded", "msg": "Done & Verified in S3 ✓"})
    return True


def _run_pipeline(req: ArchiveActionReq) -> bool:
    if not _build_worker(req):
        return False
    if req.do_verify and not _verify_worker(req):
        return False
    if req.do_upload and not _upload_worker(req):
        return False
    return True


@router.post("/api/action/{action}")
async def run_action(action: str, req: ArchiveActionReq):
    global main_loop
    main_loop = asyncio.get_running_loop()

    def runner():
        if action == "build":
            _build_worker(req)
        elif action == "verify":
            _verify_worker(req)
        elif action == "upload":
            _upload_worker(req)
        elif action == "full":
            _run_pipeline(req)
        emit_sync({"type": "refresh"})

    if action not in ("build", "verify", "upload", "full"):
        raise HTTPException(400, "Unknown action")
    threading.Thread(target=runner, daemon=True).start()
    return {"status": "started"}


@router.post("/api/run-all")
async def run_all(req: BatchRunAllReq):
    global main_loop
    main_loop = asyncio.get_running_loop()

    def runner():
        emit_sync({"type": "log", "text": f"[PIPELINE] Starting sequential run of {len(req.archives)} archive(s)..."})
        for arc in req.archives:
            if not arc.files:
                continue
            ok = _run_pipeline(arc)
            emit_sync({"type": "refresh"})
            if not ok:
                emit_sync({"type": "log", "text": f"[PIPELINE] Stopped due to error on {arc.name}"})
                break
        emit_sync({"type": "log", "text": "[PIPELINE] All queued archives finished."})

    threading.Thread(target=runner, daemon=True).start()
    return {"status": "started", "count": len(req.archives)}


@router.get("/events")
async def sse_events():
    global main_loop
    main_loop = asyncio.get_running_loop()

    async def gen():
        q = asyncio.Queue()
        subscribers.add(q)
        try:
            while True:
                msg = await q.get()
                yield f"data: {msg}\n\n"
        finally:
            subscribers.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream")


PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>S3 Batcher Studio</title>
<link rel="stylesheet" href="/static/css/style.css">
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;700&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  body { height:auto; min-height:100vh; overflow-y:auto;
    background-image: radial-gradient(circle at 12% 10%, rgba(56,189,248,.13) 0%, transparent 42%),
                      radial-gradient(circle at 88% 18%, rgba(168,85,247,.12) 0%, transparent 42%); }
  .wrap { max-width:1480px; margin:0 auto; padding:1.25rem 1.5rem 2.5rem; display:flex; flex-direction:column; gap:1rem; }
  .top { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:1rem;
    padding:.9rem 1.25rem; border-radius:14px; background:rgba(11,17,32,.78); border:1px solid var(--border); backdrop-filter:blur(14px); }
  .top h1 { font-size:1.15rem; font-weight:700; }
  .pills { display:flex; gap:.6rem; align-items:center; flex-wrap:wrap; font-family:var(--font-mono); font-size:.76rem; }
  .pill { padding:5px 11px; border-radius:999px; background:rgba(15,23,42,.8); border:1px solid var(--border); color:#cbd5e1; }
  .pill b { color:var(--accent); }
  .cfg-bar { display:flex; gap:.65rem; flex-wrap:wrap; align-items:center; padding:.85rem 1.1rem; border-radius:12px;
    background:var(--bg-card); border:1px solid var(--border); }
  .inp, .sel { background:#090e1a; color:#fff; border:1px solid var(--border); border-radius:7px; padding:7px 10px; font-size:.8rem; outline:none; }
  .inp:focus, .sel:focus { border-color:var(--accent); }
  .btn { background:linear-gradient(135deg,#38bdf8,#6366f1); color:#fff; border:0; border-radius:7px; padding:7px 14px; font-weight:600; font-size:.79rem; cursor:pointer; }
  .btn:hover { filter:brightness(1.1); }
  .btn-g { background:rgba(255,255,255,.04); color:#cbd5e1; border:1px solid var(--border); border-radius:7px; padding:6px 11px; font-size:.77rem; cursor:pointer; }
  .btn-g:hover { border-color:var(--accent); color:#fff; }
  .btn-d { background:rgba(239,68,68,.12); color:#f87171; border:1px solid rgba(239,68,68,.35); border-radius:7px; padding:5px 9px; font-size:.73rem; cursor:pointer; }
  .board { display:grid; grid-template-columns: 390px 1fr; gap:1rem; align-items:start; }
  @media(max-width:1024px){ .board { grid-template-columns:1fr; } }
  .panel { background:var(--bg-card); border:1px solid var(--border); border-radius:14px; padding:1rem; backdrop-filter:blur(12px); }
  .file-list { display:flex; flex-direction:column; gap:.5rem; max-height:62vh; overflow-y:auto; margin-top:.7rem; min-height:120px; padding:4px; border-radius:8px; }
  .fitem { display:flex; align-items:center; gap:9px; padding:6px 8px; border-radius:8px;
    background:rgba(9,14,26,.88); border:1px solid var(--border); cursor:grab; font-size:.76rem; transition:border-color .15s; }
  .fitem:hover { border-color:var(--accent); }
  .fthumb { width:64px; height:36px; border-radius:5px; object-fit:cover; background:#0f172a; flex-shrink:0; display:grid; place-items:center; font-size:.9rem; color:var(--text-muted); }
  .finfo { flex:1; min-width:0; }
  .fn { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; color:#e2e8f0; font-weight:500; }
  .fs { font-family:var(--font-mono); font-size:.69rem; color:var(--accent); }
  .archives-grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(380px, 1fr)); gap:1rem; }
  .acard { background:rgba(10,16,30,.88); border:1px solid var(--border); border-radius:12px; padding:1rem; display:flex; flex-direction:column; gap:.65rem; }
  .arow { display:flex; gap:6px; flex-wrap:wrap; align-items:center; }
  .dropzone { min-height:90px; max-height:200px; overflow-y:auto; padding:6px; border-radius:8px;
    background:rgba(4,6,12,.55); border:1px dashed rgba(148,163,184,.25); display:flex; flex-direction:column; gap:5px; }
  .feas { font-family:var(--font-mono); font-size:.71rem; padding:4px 8px; border-radius:6px; }
  .feas.ok { background:rgba(16,185,129,.12); color:#34d399; }
  .feas.warn { background:rgba(245,158,11,.14); color:#fbbf24; }
  .feas.bad { background:rgba(239,68,68,.15); color:#f87171; }
  .post-opts { display:flex; gap:10px; flex-wrap:wrap; font-size:.73rem; color:#cbd5e1; padding:4px 2px; }
  .post-opts label { display:flex; align-items:center; gap:4px; cursor:pointer; }
  .s3-panel { background:rgba(10,16,30,.9); border:1px solid var(--border-active); border-radius:14px; padding:1rem; display:none; flex-direction:column; gap:.7rem; }
  .s3-list { display:grid; grid-template-columns:repeat(auto-fill, minmax(260px, 1fr)); gap:.5rem; max-height:240px; overflow-y:auto; }
  .s3-row { display:flex; justify-content:space-between; align-items:center; gap:8px; padding:6px 10px; border-radius:7px; background:#090e1a; border:1px solid var(--border); font-size:.76rem; }
  .logbox { background:#04060c; border:1px solid var(--border); border-radius:10px; padding:.8rem 1rem;
    font-family:var(--font-mono); font-size:.74rem; color:#93c5fd; max-height:190px; overflow-y:auto; }
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <h1>⚡ S3 Batcher Studio</h1>
    <div class="pills">
      <span class="pill">Bucket: <b id="pBucket">mybuckets123tarunv7</b></span>
      <span class="pill">Prefix: <b id="pPrefix">/</b></span>
      <span class="pill">Disk Free: <b id="pDisk">--</b></span>
      <button class="btn-g" onclick="toggleS3()">☁ S3 Explorer</button>
      <a class="btn-g" href="/pb" style="text-decoration:none">PB Grabber</a>
      <a class="btn-g" href="/" style="text-decoration:none">Main Console</a>
    </div>
  </header>

  <section class="s3-panel" id="s3Panel">
    <div class="arow" style="justify-content:space-between">
      <div class="arow">
        <strong style="font-size:.88rem">☁ S3 Explorer:</strong>
        <span id="s3Path" style="font-family:var(--font-mono);font-size:.8rem;color:var(--accent)">s3://mybuckets123tarunv7/</span>
      </div>
      <div class="arow">
        <button class="btn-g" onclick="s3Up()">⬆ Up</button>
        <button class="btn-g" onclick="s3NewFolder()">+ New Folder</button>
        <button class="btn" onclick="useCurrentS3Prefix()">✓ Use This Folder as Target</button>
        <button class="btn-g" onclick="loadS3(s3CurPrefix)">↻</button>
        <button class="btn-d" onclick="toggleS3()">✕</button>
      </div>
    </div>
    <div class="s3-list" id="s3List">Loading...</div>
  </section>

  <section class="cfg-bar">
    <input id="s3Prefix" class="inp" style="width:200px" placeholder="S3 folder/prefix" oninput="$('pPrefix').textContent = this.value || '/'">
    <input id="globalPass" class="inp" type="password" style="width:165px" placeholder="Default password">
    <label style="font-size:.77rem;color:var(--text-muted);display:flex;gap:5px;align-items:center">
      <input type="checkbox" id="hideJunk" checked onchange="renderPool()"> Hide junk
    </label>
    <button class="btn-g" onclick="addArchive()">+ New Archive</button>
    <button class="btn-g" onclick="cleanupStaged()">🧹 Clean Staged/Temp</button>
    <button class="btn-g" onclick="refreshState()">↻ Refresh</button>
    <button class="btn" style="margin-left:auto" onclick="runAllSequential()">▶ Run All Archives Sequentially</button>
  </section>

  <div class="board">
    <div class="panel">
      <div class="arow" style="justify-content:space-between">
        <strong style="font-size:.9rem">Downloads Pool</strong>
        <span id="poolCount" style="font-family:var(--font-mono);font-size:.74rem;color:var(--text-muted)">0 files</span>
      </div>
      <div id="poolList" class="file-list" ondragover="allowDrop(event)" ondrop="dropToPool(event)"></div>
    </div>

    <div class="panel">
      <div class="arow" style="justify-content:space-between; margin-bottom:.7rem">
        <strong style="font-size:.9rem">Archives (Drag videos here or between cards)</strong>
        <button class="btn-g" onclick="assignAllToFirst()">Assign All → Archive #1</button>
      </div>
      <div id="archivesGrid" class="archives-grid"></div>
    </div>
  </div>

  <div class="logbox" id="logBox">[READY] Connected to S3 Batcher Studio...</div>
</div>

<script>
let allFiles = [];
let diskFree = 0;
let archives = [];
let dragFile = null;
let s3CurPrefix = '';

const $ = id => document.getElementById(id);
const fmtSize = b => b >= 1073741824 ? (b/1073741824).toFixed(2)+' GB' : b >= 1048576 ? (b/1048576).toFixed(1)+' MB' : (b/1024).toFixed(0)+' KB';

function logLine(txt) {
  const b = $('logBox');
  const d = document.createElement('div');
  d.textContent = txt;
  b.appendChild(d);
  b.scrollTop = b.scrollHeight;
}

function thumbHtml(f) {
  if (f && f.is_video) {
    return `<img class="fthumb" src="/batcher/api/thumb/${encodeURIComponent(f.name)}" loading="lazy" alt="">`;
  }
  return `<div class="fthumb">${f && f.is_dir ? '📁' : '📄'}</div>`;
}

async function refreshState() {
  const res = await fetch('/batcher/api/state');
  const data = await res.json();
  allFiles = data.files;
  diskFree = data.disk.free;
  $('pDisk').textContent = fmtSize(diskFree);
  $('pBucket').textContent = data.bucket;
  const existing = new Set(allFiles.map(f => f.name));
  archives.forEach(a => { a.files = a.files.filter(fn => existing.has(fn)); });
  renderPool();
  renderArchives();
}

function assignedSet() {
  const s = new Set();
  archives.forEach(a => a.files.forEach(f => s.add(f)));
  return s;
}

function renderPool() {
  const assigned = assignedSet();
  const hideJunk = $('hideJunk').checked;
  const pool = allFiles.filter(f => !assigned.has(f.name) && (!hideJunk || !f.is_junk));
  $('poolCount').textContent = `${pool.length} unassigned`;
  $('poolList').innerHTML = pool.map(f => `
    <div class="fitem" draggable="true" ondragstart="startDrag(event, '${encodeURIComponent(f.name)}')">
      ${thumbHtml(f)}
      <div class="finfo">
        <div class="fn" title="${f.name}">${f.name}</div>
        <div class="fs">${fmtSize(f.size_bytes)}</div>
      </div>
      <button class="btn-d" onclick="deleteOne('${encodeURIComponent(f.name)}')" title="Delete from disk">✕</button>
    </div>`).join('') || '<div style="color:var(--text-muted);font-size:.78rem;padding:1rem;text-align:center">No unassigned files</div>';
}

function addArchive() {
  const idx = archives.length + 1;
  archives.push({
    id: 'arc_' + Math.random().toString(36).slice(2, 7),
    name: `batch_${idx}`, fmt: 'rar', level: 0, split_mb: 0, password: '',
    do_verify: true, do_upload: true, delete_archive_after: true, delete_originals_after: true,
    files: [], state: 'idle', msg: 'Ready', pct: 0
  });
  renderArchives();
}

function assignAllToFirst() {
  if (!archives.length) addArchive();
  const assigned = assignedSet();
  const hideJunk = $('hideJunk').checked;
  allFiles.forEach(f => {
    if (!assigned.has(f.name) && (!hideJunk || !f.is_junk)) archives[0].files.push(f.name);
  });
  renderPool(); renderArchives();
}

function renderArchives() {
  const fileMap = Object.fromEntries(allFiles.map(f => [f.name, f]));
  $('archivesGrid').innerHTML = archives.map((a, idx) => {
    const total = a.files.reduce((s, fn) => s + ((fileMap[fn] || {}).size_bytes || 0), 0);
    const needed = total * 2;
    let feasCls = 'ok', feasTxt = `Size: ${fmtSize(total)} • Fits in disk`;
    if (total > diskFree) { feasCls = 'bad'; feasTxt = `Size: ${fmtSize(total)} • Exceeds free disk! Delete earlier batch first`; }
    else if (needed > diskFree) { feasCls = 'warn'; feasTxt = `Size: ${fmtSize(total)} • Tight space (2x = ${fmtSize(needed)})`; }

    return `
    <div class="acard" ondragover="allowDrop(event)" ondrop="dropToArchive(event, '${a.id}')">
      <div class="arow" style="justify-content:space-between">
        <input class="inp" style="flex:1;font-weight:600" value="${a.name}" onchange="archives[${idx}].name=this.value">
        <select class="sel" onchange="archives[${idx}].fmt=this.value">
          <option value="rar" ${a.fmt==='rar'?'selected':''}>RAR</option>
          <option value="zip" ${a.fmt==='zip'?'selected':''}>ZIP</option>
        </select>
        <input class="inp" type="number" style="width:74px" placeholder="Split MB" value="${a.split_mb}" title="Split MB (0=none)" onchange="archives[${idx}].split_mb=parseInt(this.value||0)">
        <button class="btn-d" onclick="archives.splice(${idx},1);renderPool();renderArchives()">✕</button>
      </div>
      <div class="feas ${feasCls}">${feasTxt}</div>
      <div class="dropzone">
        ${a.files.map(fn => {
          const f = fileMap[fn];
          return `
          <div class="fitem" draggable="true" ondragstart="startDrag(event, '${encodeURIComponent(fn)}')">
            ${thumbHtml(f)}
            <div class="finfo">
              <div class="fn" title="${fn}">${fn}</div>
              <div class="fs">${fmtSize((f||{}).size_bytes||0)}</div>
            </div>
            <button class="btn-g" style="padding:2px 7px" onclick="removeFromArchive('${a.id}','${encodeURIComponent(fn)}')">↩</button>
          </div>`;
        }).join('') || '<div style="color:var(--text-muted);font-size:.75rem;text-align:center;padding:1.2rem">Drop videos here</div>'}
      </div>
      <div class="post-opts">
        <label><input type="checkbox" ${a.do_verify?'checked':''} onchange="archives[${idx}].do_verify=this.checked"> Verify</label>
        <label><input type="checkbox" ${a.do_upload?'checked':''} onchange="archives[${idx}].do_upload=this.checked"> Upload S3</label>
        <label><input type="checkbox" ${a.delete_archive_after?'checked':''} onchange="archives[${idx}].delete_archive_after=this.checked"> Del Zip/Rar</label>
        <label><input type="checkbox" ${a.delete_originals_after?'checked':''} onchange="archives[${idx}].delete_originals_after=this.checked"> Del Originals</label>
      </div>
      <div class="progress-bar-track"><div class="progress-bar-fill" id="bar-${a.id}" style="width:${a.pct}%"></div></div>
      <div style="font-family:var(--font-mono);font-size:.72rem;color:#93c5fd" id="msg-${a.id}">${a.msg}</div>
      <div class="arow">
        <button class="btn-g" onclick="runStep('${a.id}','build')">1. Build</button>
        <button class="btn-g" onclick="runStep('${a.id}','verify')">2. Verify</button>
        <button class="btn-g" onclick="runStep('${a.id}','upload')">3. Upload</button>
        <button class="btn-d" onclick="deleteOriginals('${a.id}')">4. Del Src</button>
        <button class="btn" style="margin-left:auto" onclick="runStep('${a.id}','full')">▶ Run</button>
      </div>
    </div>`;
  }).join('');
}

function buildPayload(a) {
  return {
    archive_id: a.id, name: a.name, fmt: a.fmt, level: a.level, split_mb: a.split_mb,
    password: a.password || $('globalPass').value, files: a.files,
    prefix: $('s3Prefix').value, do_verify: a.do_verify, do_upload: a.do_upload,
    delete_archive_after: a.delete_archive_after, delete_originals_after: a.delete_originals_after
  };
}

async function runStep(aid, action) {
  const a = archives.find(x => x.id === aid);
  if (!a) return;
  await fetch(`/batcher/api/action/${action}`, {
    method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(buildPayload(a))
  });
}

async function runAllSequential() {
  const valid = archives.filter(a => a.files.length > 0);
  if (!valid.length) return alert('Drag files into at least one archive first.');
  await fetch('/batcher/api/run-all', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({ archives: valid.map(buildPayload) })
  });
}

function startDrag(ev, encName) { dragFile = decodeURIComponent(encName); }
function allowDrop(ev) { ev.preventDefault(); }
function dropToPool(ev) {
  ev.preventDefault();
  if (!dragFile) return;
  archives.forEach(a => { a.files = a.files.filter(f => f !== dragFile); });
  dragFile = null; renderPool(); renderArchives();
}
function dropToArchive(ev, aid) {
  ev.preventDefault();
  if (!dragFile) return;
  archives.forEach(a => { a.files = a.files.filter(f => f !== dragFile); });
  const target = archives.find(a => a.id === aid);
  if (target && !target.files.includes(dragFile)) target.files.push(dragFile);
  dragFile = null; renderPool(); renderArchives();
}
function removeFromArchive(aid, encName) {
  const fn = decodeURIComponent(encName);
  const a = archives.find(x => x.id === aid);
  if (a) a.files = a.files.filter(f => f !== fn);
  renderPool(); renderArchives();
}

async function deleteOne(encName) {
  const fn = decodeURIComponent(encName);
  if (!confirm(`Delete "${fn}" from EC2 downloads?`)) return;
  await fetch('/batcher/api/delete-files', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({files:[fn]}) });
  refreshState();
}
async function deleteOriginals(aid) {
  const a = archives.find(x => x.id === aid);
  if (!a || !a.files.length) return;
  if (!confirm(`Delete ${a.files.length} original file(s) from downloads?`)) return;
  await fetch('/batcher/api/delete-files', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({files:a.files}) });
  refreshState();
}
async function cleanupStaged() {
  if (!confirm('Delete all staged .rar/.zip in /home/ubuntu and leftover .aria2 files?')) return;
  await fetch('/batcher/api/cleanup-staged', { method:'POST' });
  refreshState();
}

function toggleS3() {
  const p = $('s3Panel');
  p.style.display = p.style.display === 'flex' ? 'none' : 'flex';
  if (p.style.display === 'flex') loadS3(s3CurPrefix);
}
async function loadS3(prefix) {
  s3CurPrefix = prefix;
  $('s3Path').textContent = `s3://${$('pBucket').textContent}/${prefix}`;
  $('s3List').innerHTML = '<div style="color:var(--text-muted);font-size:.78rem">Loading S3...</div>';
  const res = await fetch(`/batcher/api/s3/list?prefix=${encodeURIComponent(prefix)}`);
  const data = await res.json();
  let html = '';
  data.folders.forEach(f => {
    const label = f.replace(prefix, '').replace(/\/$/, '');
    html += `<div class="s3-row" style="cursor:pointer" onclick="loadS3('${encodeURIComponent(f)}'.replace(/%2F/g,'/'))"><span>📁 ${label}/</span><span style="color:var(--accent)">Open →</span></div>`;
  });
  data.objects.forEach(o => {
    html += `<div class="s3-row"><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${o.name}">📦 ${o.name}</span><span class="arow"><span class="fs">${fmtSize(o.size)}</span><button class="btn-d" onclick="deleteS3('${encodeURIComponent(o.key)}')">✕</button></span></div>`;
  });
  $('s3List').innerHTML = html || '<div style="color:var(--text-muted);font-size:.78rem">Empty folder</div>';
}
function s3Up() {
  const parts = s3CurPrefix.replace(/\/$/, '').split('/').filter(Boolean);
  parts.pop();
  loadS3(parts.length ? parts.join('/') + '/' : '');
}
function s3NewFolder() {
  const name = prompt('New folder name:');
  if (!name) return;
  const clean = name.replace(/^\/+|\/+$/g, '');
  s3CurPrefix = s3CurPrefix + clean + '/';
  $('s3Prefix').value = s3CurPrefix;
  $('pPrefix').textContent = s3CurPrefix;
  $('s3Path').textContent = `s3://${$('pBucket').textContent}/${s3CurPrefix}`;
  logLine(`[S3] Target prefix set to new folder: ${s3CurPrefix}`);
}
function useCurrentS3Prefix() {
  $('s3Prefix').value = s3CurPrefix;
  $('pPrefix').textContent = s3CurPrefix || '/';
  logLine(`[S3] Upload target set to s3://${$('pBucket').textContent}/${s3CurPrefix}`);
}
async function deleteS3(encKey) {
  const key = decodeURIComponent(encKey);
  if (!confirm(`Permanently delete s3://${$('pBucket').textContent}/${key}?`)) return;
  await fetch('/batcher/api/s3/delete', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({key}) });
  loadS3(s3CurPrefix);
}

const es = new EventSource('/batcher/events');
es.onmessage = e => {
  const d = JSON.parse(e.data);
  if (d.type === 'log') logLine(d.text);
  else if (d.type === 'refresh') refreshState();
  else if (d.type === 'progress' || d.type === 'status') {
    const a = archives.find(x => x.id === d.id);
    if (a) {
      if (d.msg) a.msg = d.msg;
      if (d.pct !== undefined) a.pct = d.pct;
      const mEl = $(`msg-${a.id}`), bEl = $(`bar-${a.id}`);
      if (mEl) mEl.textContent = a.msg;
      if (bEl) bEl.style.width = a.pct + '%';
    }
  }
};

addArchive();
refreshState();
</script>
</body>
</html>"""


@router.get("", response_class=HTMLResponse)
def batcher_page():
    return PAGE_HTML