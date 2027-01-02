#!/usr/bin/env python3
"""Runs on GitHub Actions (free) while the computer is off.
The computer uploads Instagram posts in advance (ready "containers", valid 24 h) and lists them in ig_queue.json.
The computer starts this job right after uploading (GitHub's own timer is often hours late, so it is only a backup).
The job stays on (handing over to a fresh run before GitHub's 6 h limit), presses "publish" at each post's exact time and records the result in ig_done.json
(committed after every post, so the computer sees it the next morning).
Posts made many days ahead ("media": true, tools/auto.py ahead) have no container yet: their photos/reel and caption wait in a
DRAFT release of this repo (drafts are not public); this job downloads them about an hour before the time, uploads them to
Instagram and then publishes.   python3 publish.py selftest KEY  builds such a post without publishing it.
Secrets (GitHub repo settings): META_PAGE_TOKEN, META_IG_ID. Values are never printed."""
import datetime, json, os, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request, uuid

GRAPH = "https://graph.facebook.com/v23.0"
TOK, IG = os.environ["META_PAGE_TOKEN"], os.environ["META_IG_ID"]
START = time.time()
DEADLINE = START + 5 * 3600 + 40 * 60   # GitHub stops a job at 6 h; posts due later are left for a later run
MAX_LATE = 3 * 3600                    # later than 3 h: give up (container may also expire)
MAX_ATTEMPTS = 6
MEDIA_MAX_LATE = 8 * 3600              # posts made days ahead have nobody to repair them: better late than missed
MEDIA_MAX_ATTEMPTS = 20
BUILD_EARLY = 3600                     # upload them to Instagram this long before their time
STORE = "media-store"                  # tag of the draft release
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


def call(method, path, params=None, file=None):
    """Graph API call. file: a JPEG sent as multipart field "source"."""
    params = dict(params or {}, access_token=TOK)
    url, data, head = f"{GRAPH}/{path}", None, {}
    if method == "GET":
        url += "?" + urllib.parse.urlencode(params)
    elif file:
        b = uuid.uuid4().hex
        data = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in params.items())
        data += (f'--{b}\r\nContent-Disposition: form-data; name="source"; filename="{os.path.basename(file)}"\r\n'
                 "Content-Type: image/jpeg\r\n\r\n").encode() + open(file, "rb").read() + f"\r\n--{b}--\r\n".encode()
        head = {"Content-Type": f"multipart/form-data; boundary={b}"}
    else:
        data = urllib.parse.urlencode(params).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=head, method=method), timeout=300) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} {graph_error(e)}")


def wait_ready(cid, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        code = call("GET", cid, {"fields": "status_code"}).get("status_code")
        if code == "FINISHED":
            return cid
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram processing {code}")
        time.sleep(8)
    raise RuntimeError("Instagram processing timed out")


def build(key):
    """Download the post from the draft release and upload it to Instagram. Returns the ready, unpublished container."""
    d = tempfile.mkdtemp()
    r = subprocess.run(["gh", "release", "download", STORE, "-R", os.environ["GITHUB_REPOSITORY"], "-p", f"{key}*", "-D", d],
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise RuntimeError("download failed: " + r.stderr.strip()[:200])
    m = json.load(open(os.path.join(d, key + ".json"), encoding="utf-8"))
    files = [os.path.join(d, f) for f in m["files"]]
    if m["kind"] == "reel":
        c = call("POST", f"{IG}/media", {"media_type": "REELS", "upload_type": "resumable", "caption": m["caption"], "share_to_feed": "true"})
        data = open(files[0], "rb").read()
        req = urllib.request.Request(c.get("uri") or f"https://rupload.facebook.com/ig-api-upload/v23.0/{c['id']}", data=data, method="POST",
                                     headers={"Authorization": f"OAuth {TOK}", "offset": "0", "file_size": str(len(data)),
                                              "Content-Type": "application/octet-stream"})
        try:
            urllib.request.urlopen(req, timeout=600).read()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"reel upload HTTP {e.code} {graph_error(e)}")
        return wait_ready(c["id"], 900)
    kids = []
    for f in files:                      # Instagram reads photos from a URL: an unpublished photo of the Page gives one
        ph = call("POST", "me/photos", {"published": "false"}, file=f)["id"]
        url = max(call("GET", ph, {"fields": "images"})["images"], key=lambda i: i.get("width", 0))["source"]
        kids.append(wait_ready(call("POST", f"{IG}/media", {"image_url": url, "is_carousel_item": "true"})["id"], 180))
    return wait_ready(call("POST", f"{IG}/media", {"media_type": "CAROUSEL", "children": ",".join(kids), "caption": m["caption"]})["id"], 300)


def container_state(cid):
    try:
        return call("GET", cid, {"fields": "status_code"}).get("status_code")
    except Exception:
        return None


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
    for _ in range(5):
        try:
            urllib.request.urlopen(req, timeout=60)
            print("later posts: started a new run")
            return
        except Exception as e:
            print("could not start a new run:", getattr(e, "code", type(e).__name__))
            time.sleep(20)


def token_check():
    q = urllib.parse.urlencode({"fields": "username", "access_token": TOK})
    try:
        with urllib.request.urlopen(f"{GRAPH}/{IG}?{q}", timeout=60) as r:
            print("token OK for @" + json.loads(r.read()).get("username", "?"))
    except urllib.error.HTTPError as e:
        print("token check failed:", e.code, graph_error(e))
    except Exception as e:
        print("token check failed:", type(e).__name__)


def main():
    token_check()
    not_before = {}


    def act_at(x):                       # when something has to be done for this post: upload (media posts) or publish
        t = x["ts"]
        if x.get("media") and not done.get(x["key"], {}).get("container"):
            t -= BUILD_EARLY
        return max(t, not_before.get(x["key"], 0))

    while True:
        sync()
        queue, done = load("ig_queue.json", []), load("ig_done.json", {})
        todo = sorted((x for x in queue
                       if done.get(x["key"], {}).get("status") in (None, "retry") and x["ts"] <= DEADLINE),
                      key=act_at)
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
        media = x.get("media")
        if now - x["ts"] > (MEDIA_MAX_LATE if media else MAX_LATE):
            r.update(status="missed", note="too late")
            save(done, f"missed {x['key']}"); print(x["key"], "missed")
            continue
        wait = act_at(x) - now
        if wait > 0:
            step = max(1, min(wait, 600, DEADLINE - now))        # wake every 10 min to pick up new queue entries
            print(f"{x['key']}: due in {int(wait)} s, sleeping {int(step)} s", flush=True)
            time.sleep(step)
            continue
        r["attempts"] = r.get("attempts", 0) + 1
        try:
            if media and not r.get("container"):
                r["container"] = build(x["key"])
                r["attempts"] = 0
                r.pop("status", None); r.pop("error", None)
                print(x["key"], "uploaded, waiting for its time", flush=True)
                save(done, f"ready {x['key']}")
                continue
            cid = r["container"] if media else x["container"]
            if r["attempts"] > 1:
                state = container_state(cid)
                if state == "PUBLISHED":     # an earlier try worked but its reply was lost: never publish twice
                    r.update(status="done", note="published (reply was lost)")
                    save(done, f"result {x['key']}")
                    continue
                if media and state in ("ERROR", "EXPIRED"):
                    r.pop("container")
                    save(done, f"rebuild {x['key']}")
                    continue
            r.update(status="done", media_id=publish(cid),
                     at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"))
            r.pop("error", None)
            print(x["key"], "published", flush=True)
        except Exception as e:
            r.update(status="failed" if r["attempts"] >= (MEDIA_MAX_ATTEMPTS if media else MAX_ATTEMPTS) else "retry", error=str(e))
            not_before[x["key"]] = time.time() + RETRY_AFTER
            print(x["key"], f"attempt {r['attempts']} error:", e, flush=True)
        save(done, f"result {x['key']}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["selftest"]:
        token_check()
        print("ready, not published:", sys.argv[2], container_state(build(sys.argv[2])))
    else:
        main()
