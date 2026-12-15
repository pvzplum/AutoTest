import concurrent.futures
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

RAW_TEMPLATES = os.environ.get("TARGET_TEMPLATES", "").strip()
PATH_TEMPLATES = [t.strip() for t in RAW_TEMPLATES.split(",") if t.strip()]
WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
STATE_FILE = Path(".cache_state/known_builds.json")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120.0.0.0 Mobile Safari/537.36"
}

VER_RANGE = range(1800, 4001)
PATCH_RANGE = range(1, 26)


def check_target(ver: int, patch: int, timeout: float = 6.0) -> dict | None:
    for tmpl in PATH_TEMPLATES:
        url = tmpl.format(ver=ver, patch=patch)
        req = urllib.request.Request(url, headers=HEADERS, method="HEAD")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 200:
                    size = int(resp.headers.get("Content-Length", 0))
                    return {"id": f"{ver}_HD/{patch}", "ver": ver, "patch": patch, "url": url, "size": size}
        except urllib.error.HTTPError as e:
            if e.code == 405:
                try:
                    get_req = urllib.request.Request(url, headers={**HEADERS, "Range": "bytes=0-15"}, method="GET")
                    with urllib.request.urlopen(get_req, timeout=timeout) as resp:
                        if resp.status in (200, 206):
                            return {
                                "id": f"{ver}_HD/{patch}",
                                "ver": ver,
                                "patch": patch,
                                "url": url,
                                "size": int(resp.headers.get("Content-Length", 0)),
                            }
                except Exception:
                    pass
        except Exception:
            pass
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

    tasks = [(v, p) for v in VER_RANGE for p in PATCH_RANGE]
    found: list[dict] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as executor:
        futures = [executor.submit(check_target, v, p) for v, p in tasks]
        for future in concurrent.futures.as_completed(futures):
            hit = future.result()
            if hit:
                found.append(hit)

    found.sort(key=lambda x: (x["ver"], x["patch"]))
    new_items = [item for item in found if item["id"] not in known]

    # Do NOT print URLs to stdout logs
    print(f"Scan finished. Total matched: {len(found)} | New: {len(new_items)}")

    if new_items:
        send_discord_notification(new_items)
        for item in new_items:
            known[item["id"]] = {"id": item["id"], "size": item["size"]}
        STATE_FILE.write_text(json.dumps(known, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
