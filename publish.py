#!/usr/bin/env python3
"""Runs on GitHub Actions (free) while the computer is off.
The computer uploads Instagram posts in advance (ready "containers", valid 24 h) and lists them in ig_queue.json.
The computer starts this job right after uploading (GitHub's own timer is often hours late, so it is only a backup).
The job stays on (handing over to a fresh run before GitHub's 6 h limit), presses "publish" at each post's exact time and records the result in ig_done.json
(committed after every post, so the computer sees it the next morning).
Secrets (GitHub repo settings): META_PAGE_TOKEN, META_IG_ID. Values are never printed."""
import datetime, json, os, subprocess, time, urllib.error, urllib.parse, urllib.request

GRAPH = "https://graph.facebook.com/v23.0"
TOK, IG = os.environ["META_PAGE_TOKEN"], os.environ["META_IG_ID"]
START = time.time()
DEADLINE = START + 5 * 3600 + 40 * 60   # GitHub stops a job at 6 h; posts due later are left for a later run
MAX_LATE = 3 * 3600                    # later than 3 h: give up (container may also expire)
MAX_ATTEMPTS = 6
RETRY_AFTER = 180                      # seconds between attempts when Meta returns an error


def load(p, d):
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else d


def git(*a):
    return subprocess.run(["git", *a], capture_output=True, text=True).returncode == 0


def sync():
    """Get queue additions the computer pushed while this job is running."""
    git("pull", "--rebase", "-q")


def save(done, msg):
    json.dump(done, open("ig_done.json", "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    git("add", "ig_done.json")
    if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
        return
    git("commit", "-q", "-m", msg)
    for _ in range(3):
        if git("pull", "--rebase", "-q") and git("push", "-q"):
            return
        time.sleep(5)
    print("warning: could not push results yet")


def graph_error(e):
    try:
        return json.loads(e.read()).get("error", {}).get("message", "")[:200]
    except Exception:
        return ""


def publish(cid):
    data = urllib.parse.urlencode({"creation_id": cid, "access_token": TOK}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{GRAPH}/{IG}/media_publish", data=data), timeout=120) as r:
            return json.loads(r.read())["id"]
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} {graph_error(e)}")


def restart():
    """Start a new run of this workflow (allowed with the built-in GITHUB_TOKEN)."""
    repo, tok = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not (repo and tok):
        return
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/actions/workflows/publish.yml/dispatches",
                                 data=json.dumps({"ref": os.environ.get("GITHUB_REF_NAME", "main")}).encode(),
                                 headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"})
    try:
        urllib.request.urlopen(req, timeout=60)
        print("later posts: started a new run")
    except urllib.error.HTTPError as e:
        print("could not start a new run:", e.code)


def token_check():
    q = urllib.parse.urlencode({"fields": "username", "access_token": TOK})
    try:
        with urllib.request.urlopen(f"{GRAPH}/{IG}?{q}", timeout=60) as r:
            print("token OK for @" + json.loads(r.read()).get("username", "?"))
    except urllib.error.HTTPError as e:
        print("token check failed:", e.code, graph_error(e))


def main():
    token_check()
    not_before = {}
    while True:
        sync()
        queue, done = load("ig_queue.json", []), load("ig_done.json", {})
        todo = sorted((x for x in queue
                       if done.get(x["key"], {}).get("status") in (None, "retry") and x["ts"] <= DEADLINE),
                      key=lambda x: max(x["ts"], not_before.get(x["key"], 0)))
        if not todo:
            later = [x for x in queue if done.get(x["key"], {}).get("status") in (None, "retry") and x["ts"] > DEADLINE]
            if later:
                left = DEADLINE - 120 - time.time()
                if left > 0:             # stay on (and keep picking up new queue entries) until near the 6 h limit
                    time.sleep(min(left, 600))
                    continue
                restart()            # jobs are limited to 6 h: hand over to a fresh run
            print("nothing more to publish in this run")
            return
        x = todo[0]
        now = time.time()
        r = done.setdefault(x["key"], {"attempts": 0})
        if now - x["ts"] > MAX_LATE:
            r.update(status="missed", note="more than 3 h late")
            save(done, f"missed {x['key']}"); print(x["key"], "missed")
            continue
        wait = max(x["ts"], not_before.get(x["key"], 0)) - now
        if wait > 0:
            step = max(1, min(wait, 600, DEADLINE - now))        # wake every 10 min to pick up new queue entries
            print(f"{x['key']}: due in {int(wait)} s, sleeping {int(step)} s", flush=True)
            time.sleep(step)
            continue
        r["attempts"] = r.get("attempts", 0) + 1
        try:
            r.update(status="done", media_id=publish(x["container"]),
                     at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"))
            r.pop("error", None)
            print(x["key"], "published", flush=True)
        except Exception as e:
            r.update(status="failed" if r["attempts"] >= MAX_ATTEMPTS else "retry", error=str(e))
            not_before[x["key"]] = time.time() + RETRY_AFTER
            print(x["key"], f"attempt {r['attempts']} error:", e, flush=True)
        save(done, f"result {x['key']}")


if __name__ == "__main__":
    main()
