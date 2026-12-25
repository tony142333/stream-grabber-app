import sys
import os
import time
import subprocess

if len(sys.argv) < 4:
    print("Usage: python3 downloader.py <STREAM_URL> <OUTPUT_FILE> <REFERER> [COOKIE_HEADER]", flush=True)
    sys.exit(1)

stream_url = sys.argv[1]
output_file = sys.argv[2]
referer = sys.argv[3]
cookie_header = sys.argv[4] if len(sys.argv) > 4 else ""
download_dir = os.path.expanduser("~/downloads")
out_path = os.path.join(download_dir, output_file)

os.makedirs(download_dir, exist_ok=True)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"

print("=" * 60, flush=True)
print(f"[✓] STARTING DOWNLOAD: {output_file}", flush=True)
print(f"[✓] TARGET STREAM    : {stream_url}", flush=True)
print(f"[✓] SAVING TO        : {out_path}", flush=True)
print("=" * 60, flush=True)


def run_aria2() -> int:
    aria2_cmd = [
        "aria2c",
        "-c",
        "-x", "16",
        "-s", "16",
        "-k", "1M",
        "--summary-interval=1",
        f"--header=Referer: {referer}",
        f"--user-agent={UA}",
        f"--dir={download_dir}",
        "-o", output_file,
    ]
    if cookie_header.strip():
        aria2_cmd.append(f"--header=Cookie: {cookie_header}")
    aria2_cmd.append(stream_url)

    proc = subprocess.Popen(
        aria2_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    for line in iter(proc.stdout.readline, ""):
        cleaned = line.strip()
        if cleaned:
            print(cleaned, flush=True)
    proc.stdout.close()
    proc.wait()
    return proc.returncode


def fmt_bytes(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}GiB"


def run_curl_cffi(use_cookies: bool = False) -> int:
    try:
        from curl_cffi import requests as cffi_requests
    except ImportError:
        print("[-] Error: curl_cffi not installed. Run: pip install curl_cffi", flush=True)
        return 1

    aria2_ctrl = f"{out_path}.aria2"
    if os.path.exists(aria2_ctrl):
        try:
            os.remove(aria2_ctrl)
        except OSError:
            pass

    headers = {
        "Referer": referer,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if use_cookies and cookie_header.strip():
        headers["Cookie"] = cookie_header

    print("[*] Downloading with Chrome TLS impersonation (curl_cffi)...", flush=True)
    resp = None
    try:
        session = cffi_requests.Session(impersonate="chrome")
        resp = session.get(
            stream_url,
            headers=headers,
            stream=True,
            timeout=60,
            allow_redirects=True,
        )
        if resp.status_code not in (200, 206):
            print(f"[-] Error: curl_cffi got HTTP {resp.status_code} at {resp.url}", flush=True)
            return 22

        ctype = (resp.headers.get("content-type") or "").lower()
        if "html" in ctype or ctype.startswith("text/"):
            print(f"[-] Error: Server returned non-video content-type: {ctype}", flush=True)
            return 22

        total = int(resp.headers.get("content-length") or 0)
        downloaded = 0
        last_report = time.monotonic()
        last_bytes = 0

        with open(out_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 256):
                if not chunk:
                    continue
                f.write(chunk)
                downloaded += len(chunk)

                now = time.monotonic()
                dt = now - last_report
                if dt >= 1.0:
                    speed = (downloaded - last_bytes) / dt
                    pct = int((downloaded / total) * 100) if total else 0
                    eta_s = int((total - downloaded) / speed) if (total and speed > 0) else 0
                    eta = f"{eta_s // 60}m{eta_s % 60}s" if eta_s >= 60 else f"{eta_s}s"
                    print(
                        f"[#cffi01 {fmt_bytes(downloaded)}/{fmt_bytes(total)}({pct}%) CN:1 DL:{fmt_bytes(speed)} ETA:{eta}]",
                        flush=True,
                    )
                    last_report = now
                    last_bytes = downloaded

        if total:
            print(
                f"[#cffi01 {fmt_bytes(downloaded)}/{fmt_bytes(total)}(100%) CN:1 DL:0B ETA:0s]",
                flush=True,
            )
        return 0
    except Exception as e:
        print(f"[-] Error: curl_cffi download failed: {e}", flush=True)
        return 1
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass


if "pimpbunny.com" in stream_url:
    rc = run_curl_cffi(use_cookies=False)
else:
    rc = run_aria2()
    if rc == 22:
        print("[!] aria2c returned HTTP error (code 22). Retrying with Chrome TLS impersonation...", flush=True)
        rc = run_curl_cffi(use_cookies=True)

if rc != 0:
    print(f"[-] Error: downloader exited with return code {rc}", flush=True)
    sys.exit(rc)

sys.exit(0)
