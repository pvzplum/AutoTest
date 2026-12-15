import concurrent.futures
import http.client
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

RAW_TEMPLATES = os.environ.get("TARGET_TEMPLATES", "").strip()
PATH_TEMPLATES = [t.strip() for t in RAW_TEMPLATES.split(",") if t.strip()]
WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
STATE_FILE = Path(".cache_state/known_builds.json")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120.0.0.0 Mobile Safari/537.36",
    "Connection": "keep-alive",
}

# Current builds are around 1845-19xx; 1800..2300 provides plenty of headroom without wasting CI minutes
VER_RANGE = range(1800, 2201)
PATCH_RANGE = range(1, 21)
MAX_WORKERS = 32
REQUEST_TIMEOUT = 4.0

_thread_local = threading.local()


def _get_connection(scheme: str, host: str, timeout: float) -> http.client.HTTPConnection:
    conns: dict[tuple[str, str], http.client.HTTPConnection] | None = getattr(_thread_local, "conns", None)
    if conns is None:
        conns = {}
        _thread_local.conns = conns

    key = (scheme, host)
    conn = conns.get(key)
    if conn is None:
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(host, timeout=timeout)
        conns[key] = conn
    return conn


def _drop_connection(scheme: str, host: str) -> None:
    conns: dict[tuple[str, str], http.client.HTTPConnection] | None = getattr(_thread_local, "conns", None)
    if not conns:
        return
    conn = conns.pop((scheme, host), None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def probe_url(url: str, timeout: float = REQUEST_TIMEOUT) -> tuple[int, int]:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme or "https"
    host = parsed.netloc
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    # Retry once if a pooled Keep-Alive socket was closed remotely
    for attempt in range(2):
        try:
            conn = _get_connection(scheme, host, timeout)
            conn.request("HEAD", path, headers=HEADERS)
            resp = conn.getresponse()
            status = resp.status
            size = int(resp.getheader("Content-Length") or 0)
            resp.read()  # Drain body so the socket stays reusable

            if status == 405:
                range_headers = {**HEADERS, "Range": "bytes=0-15"}
                conn.request("GET", path, headers=range_headers)
                resp2 = conn.getresponse()
                status2 = resp2.status
                size2 = int(resp2.getheader("Content-Length") or 0)
                resp2.read()
                return status2, size2

            return status, size
        except Exception:
            _drop_connection(scheme, host)
            if attempt == 1:
                return 0, 0
    return 0, 0


def check_target(tmpl_idx: int, tmpl: str, ver: int, patch: int) -> dict | None:
    url = tmpl.format(ver=ver, patch=patch)
    status, size = probe_url(url)
    if status in (200, 206):
        return {
            "key": f"t{tmpl_idx}:{ver}_HD/{patch}",
            "id": f"{ver}_HD/{patch}",
            "ver": ver,
            "patch": patch,
            "url": url,
            "size": size,
        }
    return None


def send_discord_notification(new_items: list[dict]) -> None:
    if not WEBHOOK_URL:
        return

    lines = [f"🚨 **发现 {len(new_items)} 个新的构建版本：**\n"]
    for item in new_items:
        size_mb = f"{item['size'] / (1024 * 1024):.2f} MB" if item["size"] else "Unknown size"
        lines.append(f"• **`{item['id']}`** ({size_mb})\n  {item['url']}")

    chunks: list[str] = []
    current = ""
    for line in lines:
        if len(current) + len(line) + 1 > 1900:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)

    for chunk in chunks:
        payload = json.dumps({"content": chunk}).encode("utf-8")
        req = urllib.request.Request(
            WEBHOOK_URL,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "Build-Monitor"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=15.0)


def main() -> None:
    if not PATH_TEMPLATES:
        raise RuntimeError("TARGET_TEMPLATES secret is empty.")

    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    known: dict[str, dict] = {}
    if STATE_FILE.exists():
        known = json.loads(STATE_FILE.read_text(encoding="utf-8"))

    tasks = [
        (idx, tmpl, v, p)
        for idx, tmpl in enumerate(PATH_TEMPLATES)
        for v in VER_RANGE
        for p in PATCH_RANGE
    ]
    total = len(tasks)
    print(f"Starting scan: {total} probes across {len(PATH_TEMPLATES)} template(s)...", flush=True)

    found: list[dict] = []
    completed = 0
    start_time = time.monotonic()
    last_log_time = start_time

    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [executor.submit(check_target, idx, tmpl, v, p) for idx, tmpl, v, p in tasks]
        for future in concurrent.futures.as_completed(futures):
            completed += 1
            hit = future.result()
            if hit:
                found.append(hit)

            now = time.monotonic()
            if completed % 1000 == 0 or (now - last_log_time) >= 15.0 or completed == total:
                elapsed = now - start_time
                rate = completed / elapsed if elapsed > 0 else 0.0
                pct = completed * 100 // total
                # Do NOT print URLs to stdout logs
                print(
                    f"Progress: {completed}/{total} ({pct}%) | Hits: {len(found)} | {rate:.1f} req/s | {elapsed:.1f}s",
                    flush=True,
                )
                last_log_time = now

    found.sort(key=lambda x: (x["ver"], x["patch"], x["key"]))
    new_items = [item for item in found if item["key"] not in known]

    print(f"Scan finished. Total matched: {len(found)} | New: {len(new_items)}", flush=True)

    if new_items:
        send_discord_notification(new_items)
        for item in new_items:
            known[item["key"]] = {"id": item["id"], "size": item["size"]}
        STATE_FILE.write_text(json.dumps(known, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
