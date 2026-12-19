#!/usr/bin/env python3
"""Runs on GitHub Actions (free) while the computer is off.
The computer uploads Instagram posts in advance (ready "containers", valid 24 h) and lists them in ig_queue.json.
This script only presses "publish" at the right time and records the result in ig_done.json.
Secrets (GitHub repo settings): META_PAGE_TOKEN, META_IG_ID. Values are never printed."""
import datetime, json, os, time, urllib.error, urllib.parse, urllib.request

GRAPH = "https://graph.facebook.com/v23.0"
TOK, IG = os.environ["META_PAGE_TOKEN"], os.environ["META_IG_ID"]
LOOKAHEAD = 11 * 60          # this run waits for posts due in the next 11 minutes (runs are every 10 minutes)
MAX_LATE = 3 * 3600          # later than 3 h: give up (container may also expire)


def load(p, d):
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else d


def save(done):
    json.dump(done, open("ig_done.json", "w", encoding="utf-8"), indent=1, ensure_ascii=False)


def publish(cid):
    data = urllib.parse.urlencode({"creation_id": cid, "access_token": TOK}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{GRAPH}/{IG}/media_publish", data=data), timeout=120) as r:
            return json.loads(r.read())["id"]
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", {}).get("message", "")
        except Exception:
            msg = ""
        raise RuntimeError(f"HTTP {e.code} {msg[:200]}")


def main():
    queue, done = load("ig_queue.json", []), load("ig_done.json", {})
    now = time.time()
    todo = sorted((x for x in queue
                   if done.get(x["key"], {}).get("status") in (None, "retry") and x["ts"] <= now + LOOKAHEAD),
                  key=lambda x: x["ts"])
    if not todo:
        q = urllib.parse.urlencode({"fields": "username", "access_token": TOK})
        with urllib.request.urlopen(f"{GRAPH}/{IG}?{q}", timeout=60) as r:
            print("nothing due; token OK for @" + json.loads(r.read()).get("username", "?"))
        return
    for x in todo:
        r = done.setdefault(x["key"], {"attempts": 0})
        if time.time() - x["ts"] > MAX_LATE:
            r.update(status="missed", note="more than 3 h late"); save(done); print(x["key"], "missed"); continue
        wait = x["ts"] - time.time()
        if wait > 0:
            print(f"{x['key']}: waiting {int(wait)} s"); time.sleep(wait)
        r["attempts"] += 1
        try:
            r.update(status="done", media_id=publish(x["container"]),
                     at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"))
            print(x["key"], "published")
        except Exception as e:
            r.update(status="failed" if r["attempts"] >= 4 else "retry", error=str(e))
            print(x["key"], "error:", e)
        save(done)


if __name__ == "__main__":
    main()
