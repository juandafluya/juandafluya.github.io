"""
Fluya Academy — 100% Cloud Instagram Auto-Publisher (GitHub Actions Cron).
Runs on GitHub servers even when the user's PC is completely turned off.
Reads META_SYSTEM_USER_TOKEN strictly from environment / GitHub Actions Secrets.
Uses live Instagram /media feed for stateless, zero-duplicate idempotency.
"""
import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

GRAPH_VER = os.environ.get("META_GRAPH_VERSION", "v22.0")
IG_USER_ID = os.environ.get("IG_USER_ID", "17841429852577571")
TOKEN = os.environ.get("META_SYSTEM_USER_TOKEN", "").strip()
TZ_CO = datetime.timezone(datetime.timedelta(hours=-5))
REPO_ROOT = Path(__file__).resolve().parents[2]
QUEUE_FILE = REPO_ROOT / ".github" / "scripts" / "ig_cloud_queue.json"


def norm(txt: str) -> str:
    return re.sub(r"\W+", "", (txt or "").lower())[:48]


def api_req(url: str, method: str = "GET", params: dict = None, headers: dict = None, body: bytes = None, timeout: int = 180):
    hdrs = dict(headers or {})
    if params and method == "GET":
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{urllib.parse.urlencode(params)}"
    elif params and method == "POST" and body is None:
        body = urllib.parse.urlencode(params).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip().startswith(("{", "[")) else {"raw": raw}
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Meta API HTTP {e.code} on {url.split('?')[0]}: {err[:500]}")


def fetch_published_signatures(graph: str) -> set:
    data = api_req(
        f"{graph}/{IG_USER_ID}/media",
        params={"fields": "id,caption,timestamp", "limit": "50", "access_token": TOKEN},
    )
    sigs = set()
    for item in data.get("data", []):
        s = norm(item.get("caption", ""))
        if s:
            sigs.add(s)
    return sigs


def publish_reel(graph: str, video_file: Path, caption: str, thumb_ms: int = 1400):
    size = video_file.stat().st_size
    params = {
        "media_type": "REELS",
        "upload_type": "resumable",
        "caption": caption,
        "share_to_feed": "true",
        "access_token": TOKEN,
    }
    if thumb_ms > 0:
        params["thumb_offset"] = str(thumb_ms)
    init = api_req(f"{graph}/{IG_USER_ID}/media", method="POST", params=params)
    cid, uri = init["id"], init["uri"]

    api_req(
        uri, method="POST",
        headers={
            "Authorization": f"OAuth {TOKEN}",
            "offset": "0",
            "file_size": str(size),
            "Content-Type": "application/octet-stream",
        },
        body=video_file.read_bytes(),
        timeout=300,
    )

    for _ in range(45):
        st = api_req(f"{graph}/{cid}", params={"fields": "status_code,status", "access_token": TOKEN})
        code = st.get("status_code", "")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"IG Reel failed: {st}")
        time.sleep(3)
    else:
        raise RuntimeError(f"Timeout waiting FINISHED on IG Reel {cid}")

    pub = api_req(f"{graph}/{IG_USER_ID}/media_publish", method="POST", params={"creation_id": cid, "access_token": TOKEN})
    return pub.get("id")


def publish_carousel(graph: str, urls: list, caption: str):
    child_ids = []
    for u in urls:
        c = api_req(
            f"{graph}/{IG_USER_ID}/media", method="POST",
            params={"image_url": u, "is_carousel_item": "true", "access_token": TOKEN},
        )
        child_ids.append(c["id"])
    time.sleep(2)
    parent = api_req(
        f"{graph}/{IG_USER_ID}/media", method="POST",
        params={"media_type": "CAROUSEL", "children": ",".join(child_ids), "caption": caption, "access_token": TOKEN},
    )
    pid = parent["id"]
    for _ in range(30):
        st = api_req(f"{graph}/{pid}", params={"fields": "status_code,status", "access_token": TOKEN})
        code = st.get("status_code", "")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"IG Carousel failed: {st}")
        time.sleep(2)
    pub = api_req(f"{graph}/{IG_USER_ID}/media_publish", method="POST", params={"creation_id": pid, "access_token": TOKEN})
    return pub.get("id")


def main():
    dry = "--dry-run" in sys.argv
    if not TOKEN:
        print("ERROR: META_SYSTEM_USER_TOKEN secret is not configured in GitHub Actions Secrets.", flush=True)
        sys.exit(1)

    graph = f"https://graph.facebook.com/{GRAPH_VER}"
    now = datetime.datetime.now(TZ_CO)
    print(f"=== FLUYA IG CLOUD PUBLISHER | {now.strftime('%Y-%m-%d %H:%M:%S COT')} | dry={dry} ===", flush=True)

    items = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
    live_sigs = fetch_published_signatures(graph)
    print(f"Loaded {len(items)} queued items | {len(live_sigs)} recent live IG posts detected.", flush=True)

    published_count = 0
    for item in items:
        sig = norm(item["caption"])
        if sig in live_sigs:
            print(f"  [ALREADY_LIVE] {item['id']} ({item['schedule_cot']})", flush=True)
            continue

        sched = datetime.datetime.strptime(item["schedule_cot"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ_CO)
        age_hours = (now - sched).total_seconds() / 3600.0
        if age_hours < 0:
            continue  # Not due yet
        if age_hours > 18.0:
            print(f"  [EXPIRED_WINDOW] {item['id']} ({item['schedule_cot']} was {age_hours:.1f}h ago)", flush=True)
            continue

        if dry:
            print(f"  [DRY_DUE] {item['id']} ({item['kind']}) scheduled={item['schedule_cot']}", flush=True)
            continue

        print(f"  [PUBLISHING] {item['kind'].upper()} {item['id']} (scheduled {item['schedule_cot']})...", flush=True)
        if item["kind"] == "reel":
            vpath = REPO_ROOT / item["repo_video"]
            mid = publish_reel(graph, vpath, item["caption"], thumb_ms=item.get("thumb_ms", 1400))
        else:
            mid = publish_carousel(graph, item["web_urls"], item["caption"])
        print(f"  [PUBLISHED_OK] {item['id']} -> ig_media_id={mid}", flush=True)
        published_count += 1
        # Publish at most 1 item per 15-min cloud run to keep natural feed cadence
        break

    pending = sum(1 for x in items if norm(x["caption"]) not in live_sigs) - published_count
    print(f"=== DONE | published_now={published_count} | remaining_pending={max(0, pending)} ===", flush=True)


if __name__ == "__main__":
    main()
