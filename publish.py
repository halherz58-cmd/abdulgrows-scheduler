"""Publishes approved posts from queue/ to Instagram and a Facebook Page when due.

Standard library only. Each post is a folder: queue/<id>/post.json plus media.
post.json: {"type": "image|carousel|reel", "files": [...], "caption": "...",
            "platforms": ["instagram", "facebook"],
            "publish_at": "2027-01-05T18:00:00+08:00", "approved": true}
"""
import json, mimetypes, os, subprocess, sys, time, uuid
import urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(os.environ.get("SCHEDULER_ROOT", Path(__file__).resolve().parent))
QUEUE = ROOT / "queue"
GRAPH = os.environ.get("GRAPH_URL") or "https://graph.facebook.com/v27.0"
RUPLOAD = os.environ.get("RUPLOAD_URL") or "https://rupload.facebook.com/ig-api-upload/v27.0"
POLL = float(os.environ.get("POLL_SECONDS") or 10)
MAX_LATE = timedelta(hours=12)
MAX_BYTES = 95 * 1024 * 1024
IMAGES, VIDEOS = {".jpg", ".jpeg"}, {".mp4", ".mov"}


class PostError(Exception):
    pass


def token():
    return os.environ["META_PAGE_TOKEN"]


def use_page_token():
    """Accept either a Page key or the owner's own key, and always work as the Page."""
    page = os.environ.get("FB_PAGE_ID")
    if page:
        found = api("GET", page, fields="access_token").get("access_token")
        if found and found != token():
            print(f"::add-mask::{found}")
            os.environ["META_PAGE_TOKEN"] = found


def send(req, timeout=600):
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            err = json.loads(body).get("error", {})
            body = err.get("error_user_msg") or err.get("message") or body
        except (ValueError, AttributeError):
            pass
        raise PostError(f"Meta said ({e.code}): {str(body)[:400]}".replace(token(), "***"))


def api(method, path, **params):
    data = urllib.parse.urlencode(params)
    url = f"{GRAPH}/{path}"
    if method == "GET" and data:
        url += "?" + data
    req = urllib.request.Request(url, method=method, data=data.encode() if method == "POST" else None)
    req.add_header("Authorization", f"Bearer {token()}")
    return send(req)


def upload(path, file, **fields):
    """Multipart upload of a local file to a Page endpoint."""
    b = uuid.uuid4().hex
    out = b""
    for k, v in fields.items():
        out += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    kind = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
    out += (f'--{b}\r\nContent-Disposition: form-data; name="source"; filename="media{file.suffix}"\r\n'
            f"Content-Type: {kind}\r\n\r\n").encode() + file.read_bytes() + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(f"{GRAPH}/{path}", method="POST", data=out)
    req.add_header("Authorization", f"Bearer {token()}")
    req.add_header("Content-Type", f"multipart/form-data; boundary={b}")
    return send(req)


def is_video(f):
    return f.suffix.lower() in VIDEOS


def validate(folder, post):
    problems = []
    kind, names, plats = post.get("type"), post.get("files") or [], post.get("platforms") or []
    if kind not in ("image", "carousel", "reel"):
        problems.append("type must be image, carousel or reel")
    if not plats or set(plats) - {"instagram", "facebook"}:
        problems.append("platforms must be instagram and/or facebook")
    try:
        if datetime.fromisoformat(post["publish_at"]).tzinfo is None:
            problems.append("publish_at needs a time zone, e.g. +08:00")
    except (KeyError, ValueError, TypeError):
        problems.append("publish_at is missing or not a valid date")
    files = [folder / n for n in names]
    for f in files:
        if f.resolve().parent != folder.resolve():
            problems.append(f"{f.name} must be inside the post folder")
        elif not f.is_file():
            problems.append(f"{f.name} is missing")
        elif f.suffix.lower() not in IMAGES | VIDEOS:
            problems.append(f"{f.name} must be JPG, MP4 or MOV")
        elif f.stat().st_size > MAX_BYTES:
            problems.append(f"{f.name} is over 95 MB")
    if kind == "carousel" and not 2 <= len(files) <= 10:
        problems.append("a carousel needs 2 to 10 files")
    if kind in ("image", "reel") and len(files) != 1:
        problems.append(f"{kind} needs exactly one file")
    if kind == "image" and any(map(is_video, files)):
        problems.append("image posts need a JPG")
    if kind == "reel" and not all(map(is_video, files)):
        problems.append("reels need a video")
    if kind == "carousel" and "facebook" in plats and any(map(is_video, files)):
        problems.append("Facebook carousels here are pictures only")
    if len(post.get("caption") or "") > 2200:
        problems.append("caption is over 2,200 characters")
    if (post.get("caption") or "").count("#") > 30:
        problems.append("more than 30 hashtags")
    return problems


def public_url(f):
    base = os.environ.get("MEDIA_BASE_URL") or (
        f"https://raw.githubusercontent.com/{os.environ['GITHUB_REPOSITORY']}/{os.environ.get('GITHUB_REF_NAME') or 'main'}")
    return f"{base}/{urllib.parse.quote(f.relative_to(ROOT).as_posix())}"


def wait_ready(cid):
    for _ in range(90):
        s = api("GET", cid, fields="status_code,status")
        if s.get("status_code") == "FINISHED":
            return
        if s.get("status_code") in ("ERROR", "EXPIRED"):
            raise PostError(f"Instagram could not process the file: {s.get('status', '')}")
        time.sleep(POLL)
    raise PostError("Instagram took too long to process the file")


def ig_upload(ig, f, **params):
    """Send the video straight to Instagram."""
    made = api("POST", f"{ig}/media", upload_type="resumable", **params)
    req = urllib.request.Request(made.get("uri") or f"{RUPLOAD}/{made['id']}", method="POST", data=f.read_bytes())
    req.add_header("Authorization", f"OAuth {token()}")
    req.add_header("offset", "0")
    req.add_header("file_size", str(f.stat().st_size))
    req.add_header("Content-Type", "application/octet-stream")
    send(req)
    return made["id"]


def ig_container(ig, f, **params):
    """Prepare one file. Nothing is public until media_publish, so a second try here is safe."""
    if not is_video(f):
        cid = api("POST", f"{ig}/media", image_url=public_url(f), **params)["id"]
        wait_ready(cid)
        return cid
    params.setdefault("media_type", "VIDEO")
    try:
        cid = api("POST", f"{ig}/media", video_url=public_url(f), **params)["id"]
        wait_ready(cid)
        print("Instagram fetched the video from its link")
    except PostError as e:
        print("Fetching by link failed, uploading directly instead:", e)
        cid = ig_upload(ig, f, **params)
        wait_ready(cid)
    return cid


def to_instagram(folder, post):
    ig, cap = os.environ["IG_USER_ID"], post.get("caption") or ""
    files = [folder / n for n in post["files"]]
    if post["type"] == "carousel":
        kids = [ig_container(ig, f, is_carousel_item="true") for f in files]
        cid = api("POST", f"{ig}/media", media_type="CAROUSEL", children=",".join(kids), caption=cap)["id"]
        wait_ready(cid)
    elif post["type"] == "reel":
        cid = ig_container(ig, files[0], media_type="REELS", caption=cap, share_to_feed="true")
    else:
        cid = ig_container(ig, files[0], caption=cap)
    return api("POST", f"{ig}/media_publish", creation_id=cid)["id"]


def to_facebook(folder, post):
    page, cap = os.environ["FB_PAGE_ID"], post.get("caption") or ""
    files = [folder / n for n in post["files"]]
    if post["type"] == "reel":
        return upload(f"{page}/videos", files[0], description=cap)["id"]
    if post["type"] == "image":
        r = upload(f"{page}/photos", files[0], caption=cap)
        return r.get("post_id") or r["id"]
    ids = [upload(f"{page}/photos", f, published="false")["id"] for f in files]
    media = {f"attached_media[{i}]": json.dumps({"media_fbid": x}) for i, x in enumerate(ids)}
    return api("POST", f"{page}/feed", message=cap, **media)["id"]


def git(*args):
    subprocess.run(["git", "-C", str(ROOT), *args], check=True)


def save(path, post, note):
    """Record progress and push it BEFORE going live, so a crash can never double-post."""
    path.write_text(json.dumps(post, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if os.environ.get("NO_GIT"):
        return
    git("add", "--", str(path))
    git("commit", "-m", note)
    for attempt in range(4):
        try:
            git("pull", "--rebase", "--quiet")
            git("push", "--quiet")
            return
        except subprocess.CalledProcessError:
            if attempt == 3:
                raise
            time.sleep(3)


def run(now=None):
    now, bad = now or datetime.now(timezone.utc), 0
    items, ready = [], False
    for p in QUEUE.glob("*/post.json"):
        try:
            items.append((p, json.loads(p.read_text(encoding="utf-8"))))
        except ValueError:
            print(f"{p.parent.name}: post.json is not readable")
            bad += 1
    for path, post in sorted(items, key=lambda x: str(x[1].get("publish_at"))):
        name = path.parent.name
        if post.get("approved") is not True or post.get("done"):
            continue
        try:
            due = datetime.fromisoformat(post["publish_at"])
            if due > now:
                continue
        except (KeyError, ValueError, TypeError):
            pass  # validate() reports a bad date below
        if os.environ.get("SPARSE"):  # download media only for the post that is due
            git("sparse-checkout", "add", f"/queue/{name}/")
        problems = validate(path.parent, post)
        if not problems and not ready:
            use_page_token()
            ready = True
        if problems:
            print(f"{name}: {'; '.join(problems)}")
            bad += 1
            continue
        results = post.setdefault("results", {})
        for plat in post["platforms"]:
            if plat in results:
                if results[plat]["status"] == "publishing":
                    results[plat] = {"status": "check", "error": "Stopped midway. Check the account before retrying."}
                    save(path, post, f"{name}: {plat} needs checking")
                    bad += 1
                continue
            if now - due > MAX_LATE:
                results[plat] = {"status": "missed", "error": "More than 12 hours late, so not posted"}
                save(path, post, f"{name}: {plat} missed")
                bad += 1
                continue
            results[plat] = {"status": "publishing"}
            save(path, post, f"{name}: posting to {plat}")
            try:
                pid = (to_instagram if plat == "instagram" else to_facebook)(path.parent, post)
                results[plat] = {"status": "posted", "id": pid, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            except (PostError, OSError, KeyError) as e:
                # After a timeout the post may still be live, so nothing is retried automatically.
                results[plat] = {"status": "failed", "error": f"{type(e).__name__}: {e}".replace(token(), "***")}
                bad += 1
            save(path, post, f"{name}: {plat} {results[plat]['status']}")
            print(f"{name}: {plat} {results[plat]['status']} {results[plat].get('error', '')}")
        post["done"] = True
        save(path, post, f"{name}: done")
    return bad


def check():
    """Reads account names only. Posts nothing."""
    try:
        info = api("GET", "debug_token", input_token=token()).get("data", {})
        for label, key in (("Key expires", "expires_at"), ("Account access expires", "data_access_expires_at")):
            when = info.get(key)
            print(f"{label}:", datetime.fromtimestamp(when, timezone.utc).date() if when else "never")
        print("Key type:", info.get("type"), "| permissions:", ", ".join(info.get("scopes", [])))
    except PostError as e:
        print("Could not read the key's expiry:", e)
    use_page_token()
    ig = api("GET", os.environ["IG_USER_ID"], fields="username")
    print("Instagram connected:", ig.get("username"))
    if os.environ.get("FB_PAGE_ID"):
        print("Facebook Page connected:", api("GET", os.environ["FB_PAGE_ID"], fields="name").get("name"))
    return 0


def prepare_test():
    """Have Instagram process every queued file. Publishes nothing."""
    use_page_token()
    bad = 0
    for path in sorted(QUEUE.glob("*/post.json")):
        post = json.loads(path.read_text(encoding="utf-8"))
        name = path.parent.name
        if post.get("results", {}).get("instagram", {}).get("status") == "posted":
            continue
        if os.environ.get("SPARSE"):
            git("sparse-checkout", "add", f"/queue/{name}/")
        extra = {"media_type": "REELS"} if post["type"] == "reel" else {"is_carousel_item": "true"}
        try:
            for f in post["files"]:
                ig_container(os.environ["IG_USER_ID"], path.parent / f, **extra)
            print(f"{name}: accepted by Instagram, not published")
        except (PostError, OSError, KeyError) as e:
            bad += 1
            print(f"{name}: REJECTED {e}".replace(token(), "***"))
        if os.environ.get("ONLY_FIRST"):
            break
    return bad


if __name__ == "__main__":
    mode = check if "--check" in sys.argv else prepare_test if "--prepare" in sys.argv else run
    sys.exit(1 if mode() else 0)
