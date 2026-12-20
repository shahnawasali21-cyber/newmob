#!/usr/bin/env python3
"""Runner-side helper for the Bluesky workflows (Google Sheet, Mega/rclone, device profiles, profile setup).
phone.py (emulator side, adb) imports this file. Nothing here needs adb.

Commands (all run from the repo root):
  pending --mode pending|loggedin [--limit N] [--include-blocked]   -> JSON list of sheet row numbers
  row ROW [--device NAME] [--restore]    load one account row + pick device, exports env for later steps
  fetch [--session]                      download the Bluesky APK zip (and this account's session) from Mega
  plan                                   print Settings + open image/video counts of the PostPlan tab
  patch-avd                              apply the chosen device name/screen to the AVD config
  finish login|restore                   profile + session upload (login) and write results/result-<row>.json
  apply [DIR]                            write the results/*.json files back to the Credentials tab

Env: GSHEET_SA_JSON, SHEET_ID (optional), RCLONE_CONF, MEGA_APK_ZIP, MEGA_BACKUP_DIR, MEGA_POST_DIR, MEGA_DONE_DIR
"""
import argparse, glob, io, json, os, posixpath, random, re, subprocess, sys, tempfile, time
import urllib.error, urllib.parse, urllib.request, zipfile

DEFAULT_SHEET_ID = "1z0vvEOO8IVtwT38kM8Tkhvd81SaOMz6nU8HtvnHqoWQ"
COLS = ["password", "username", "status", "device"]
APK_ZIP = os.environ.get("MEGA_APK_ZIP", "blueskyapk/bluesky-backup.zip")
BACKUP_DIR = os.environ.get("MEGA_BACKUP_DIR", "blueskybackup")
POST_DIR = os.environ.get("MEGA_POST_DIR", "postmedia")
DONE_DIR = os.environ.get("MEGA_DONE_DIR", "postmedia_posted")
BACKUP_REMOTE = os.environ.get("MEGA_BACKUP_REMOTE", "").strip() or "mega1"
SESSION = "session/bluesky-session.tar.zst"
SHOTS = "screenshots"
RCLONE_CONF = os.path.expanduser("~/.config/rclone/rclone.conf")

# market name, model, brand, manufacturer, build id, product name, device code, width, height, dpi
DEVICES = {
    "Infinix Smart 8 Plus":     ("Infinix Smart 8 Plus", "Infinix Smart 8 Plus", "Infinix", "INFINIX", "X6526-H894A-U-GL-240115V1", "X6526-GL", "Infinix-X6526", 720, 1612, 270),
    "Infinix Hot 40 Pro":       ("Infinix Hot 40 Pro", "Infinix Hot 40 Pro", "Infinix", "INFINIX", "X6837-H8917ABCD-U-GL-240102V1", "X6837-GL", "Infinix-X6837", 1080, 2460, 400),
    "Infinix Note 30":          ("Infinix Note 30", "Infinix Note 30", "Infinix", "INFINIX", "X6833B-H8915-U-GL-231010V1", "X6833B-GL", "Infinix-X6833B", 1080, 2460, 400),
    "Samsung Galaxy S24 Ultra": ("Galaxy S24 Ultra", "SM-S928B", "samsung", "samsung", "UP1A.231005.007.S928BXXU1AXBA", "e3qxxx", "e3q", 1080, 2340, 420),
    "Samsung Galaxy S23":       ("Galaxy S23", "SM-S911B", "samsung", "samsung", "TP1A.220624.014.S911BXXU2BWLA", "dm1qxxx", "dm1q", 1080, 2340, 420),
    "Samsung Galaxy A54 5G":    ("Galaxy A54 5G", "SM-A546E", "samsung", "samsung", "TP1A.220624.014.A546EXXU5CXA1", "a54xnsxx", "a54x", 1080, 2340, 400),
    "Samsung Galaxy A15":       ("Galaxy A15", "SM-A155F", "samsung", "samsung", "UP1A.231005.007.A155FXXU2AXB1", "a15xx", "a15", 1080, 2340, 400),
    "Samsung Galaxy M34 5G":    ("Galaxy M34 5G", "SM-M346B", "samsung", "samsung", "TP1A.220624.014.M346BXXU3AWK1", "m34xnsxx", "m34x", 1080, 2340, 400),
    "vivo V29":                 ("vivo V29", "V2250", "vivo", "vivo", "V2250_A_1.9.12.1", "V2250", "V2250", 1080, 2400, 400),
    "vivo V27":                 ("vivo V27", "V2231", "vivo", "vivo", "V2231_A_1.8.6.3", "V2231", "V2231", 1080, 2400, 400),
    "vivo Y36":                 ("vivo Y36", "V2247", "vivo", "vivo", "V2247_A_1.5.10.2", "V2247", "V2247", 1080, 2408, 400),
    "vivo Y27":                 ("vivo Y27", "V2249", "vivo", "vivo", "V2249_A_1.4.8.1", "V2249", "V2249", 1080, 2388, 400),
    "vivo X90 Pro":             ("vivo X90 Pro", "V2242", "vivo", "vivo", "V2242_A_1.9.7.4", "V2242", "V2242", 1080, 2400, 420),
}
DEVICE_VARS = ["DEVICE_MARKET", "DEVICE_MODEL", "DEVICE_BRAND", "DEVICE_MANUF", "DEVICE_BUILD",
               "DEVICE_PNAME", "DEVICE_CODE", "SCREEN_W", "SCREEN_H", "SCREEN_DPI"]


def log(*a):
    print("[ops]", *a, flush=True)


def die(msg):
    sys.exit(f"ERROR: {msg}")


def _append(env_name, text):
    path = os.environ.get(env_name)
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)


def env_set(name, value):
    """Export to later workflow steps (multi-line safe)."""
    value = str(value)
    os.environ[name] = value
    delim = "EOF_" + os.urandom(8).hex()
    _append("GITHUB_ENV", f"{name}<<{delim}\n{value}\n{delim}\n")


def gh_output(name, value):
    _append("GITHUB_OUTPUT", f"{name}={value}\n")


def read_text(path, default=""):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return default


def write_text(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


# ============================================================ Google Sheet
def retry(fn, *a, tries=6, **kw):
    import gspread
    for i in range(tries):
        try:
            return fn(*a, **kw)
        except gspread.exceptions.APIError:
            if i == tries - 1:
                raise
            time.sleep(5 * (i + 1) + random.random() * 3)


def book():
    import gspread
    gc = gspread.service_account_from_dict(json.loads(os.environ["GSHEET_SA_JSON"]))
    return retry(gc.open_by_key, os.environ.get("SHEET_ID") or DEFAULT_SHEET_ID)


def canon(h):
    return re.sub(r"[^a-z0-9]+", "_", (h or "").strip().lower()).strip("_")


def norm_user(u):
    return (u or "").strip().lower().lstrip("@")


def norm_status(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def accounts():
    """Find the Credentials header within the first 10 rows, then return account rows with real sheet row numbers."""
    ws = retry(book().worksheet, "Credentials")
    vals = retry(ws.get_all_values)
    header_row = None
    hdr = []
    # Sheets may have a title/banner row above the actual column headings.
    for idx, row in enumerate(vals[:10]):
        candidate = [canon(h) for h in row]
        if all(c in candidate for c in COLS):
            header_row, hdr = idx, candidate
            break
    if header_row is None:
        found = [ [canon(h) for h in row] for row in vals[:10] ]
        die(f"Credentials tab needs a header row containing {COLS} within its first 10 rows. Found rows: {found}")
    rows = []
    for n, r in enumerate(vals[header_row + 1:], header_row + 2):
        d = {}
        for h, v in zip(hdr, r):
            if h and h not in d:
                d[h] = v.strip()
        for c in COLS:
            d.setdefault(c, "")
        d["_row"] = n
        if d["username"]:
            rows.append(d)
    return ws, hdr, rows

def pick(row, *names):
    return next((row[n] for n in names if row.get(n)), "")


def my_row(rows):
    n = int(os.environ.get("BSKY_ROW") or 0)
    user = norm_user(os.environ.get("BSKY_USER"))
    return next((r for r in rows if r["_row"] == n), None) or next((r for r in rows if norm_user(r["username"]) == user), None)


# ============================================================ Mega (rclone)
def remote():
    """Use explicit remote override, else Settings default media remote."""
    want = os.environ.get("RCLONE_REMOTE", "").strip()
    if not want:
        try:
            want = load_settings()["default_media_remote"]
        except Exception:
            want = "mega2"
    names = re.findall(r"^\[(.+?)\]", read_text(RCLONE_CONF), re.M)
    return want if want in names or len(names) != 1 else names[0]


TRANSIENT = re.compile(r"previous auth keys failed|unexpected end of JSON|too many requests|EAGAIN|temporarily|"
                       r"connection reset|timeout awaiting|i/o timeout|try again", re.I)


def _drop_cached_auth():
    """rclone caches the Mega session (session_id / master_key) in the config; if Mega rejects it, remove it so
    the next call logs in again with the user + password."""
    conf = read_text(RCLONE_CONF)
    keep = [l for l in conf.splitlines() if not re.match(r"\s*(session_id|master_key)\s*=", l)]
    if len(keep) != len(conf.splitlines()):
        write_text(RCLONE_CONF, "\n".join(keep) + "\n")
        log("removed the cached Mega session keys from the rclone config")


def rclone(*args, timeout=900, attempts=4):
    """Runs rclone, streaming its log (-v) live; stdout is captured. Transient Mega errors (stale login keys,
    rate limits, resets) are retried with a pause; 'not found' style errors are not."""
    import threading
    log("rclone", args[0], *[a for a in args[1:3] if not a.startswith("-")])
    for attempt in range(1, attempts + 1):
        p = subprocess.Popen(["rclone", *args, "-v", "--retries", "1", "--low-level-retries", "3"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out, err = [], []

        def pump(stream, sink, echo):
            for line in stream:
                sink.append(line)
                if echo:
                    sys.stderr.write(line); sys.stderr.flush()
        ts = [threading.Thread(target=pump, args=(p.stdout, out, False), daemon=True),
              threading.Thread(target=pump, args=(p.stderr, err, True), daemon=True)]
        for t in ts:
            t.start()
        try:
            p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            log(f"rclone {args[0]} timed out after {timeout}s")
        for t in ts:
            t.join(5)
        rc, text = (p.returncode if p.returncode is not None else 124), "".join(err)
        if rc == 0 or attempt == attempts or not TRANSIENT.search(text):
            return subprocess.CompletedProcess(args, rc, "".join(out), text[-2000:])
        log(f"transient Mega error (attempt {attempt}/{attempts}) - retrying")
        if re.search(r"previous auth keys|unexpected end of JSON", text, re.I):
            _drop_cached_auth()
        time.sleep(8 * attempt + random.random() * 4)


def rp(path=""):
    return f"{remote()}:{path.strip('/')}"


def tail(r, n=300):
    return ((r.stderr or "") + (r.stdout or "")).strip()[-n:] or "no output"


def setup_rclone():
    conf = os.environ.get("RCLONE_CONF", "")
    if conf.strip():
        write_text(RCLONE_CONF, conf.rstrip() + "\n")
        os.chmod(RCLONE_CONF, 0o600)
    names = re.findall(r"^\[(.+?)\]", read_text(RCLONE_CONF), re.M)
    if not names:
        die("RCLONE_CONF secret is empty or has no [remote] section")
    if remote() not in names:
        die(f"RCLONE_REMOTE '{remote()}' is not configured. Available remotes: {names}")
    log(f"rclone remotes in config: {names} -> using '{remote()}'")


def mega_find(path, root=""):
    """Real remote path of a file. Tries the exact path first; if it is not there, searches the whole drive
    (or `root`) for a file with the same name, shallowest match first."""
    path = path.strip("/")
    d, base = posixpath.split(path)
    r = rclone("lsf", rp(d), "--files-only", timeout=120)
    if r.returncode == 0 and base in r.stdout.splitlines():
        return path
    where = root.strip("/") or "the whole Mega drive"
    log(f"'{path}' is not at that exact path - searching {where} for '{base}'")
    r = rclone("lsf", rp(root), "-R", "--files-only", "--max-depth", "4", timeout=300)
    if r.returncode != 0:
        raise RuntimeError("Mega listing failed: " + tail(r))
    hits = sorted((p for p in r.stdout.splitlines() if posixpath.basename(p).lower() == base.lower()),
                  key=lambda p: (p.count("/"), p))
    if hits:
        found = (root.strip("/") + "/" if root.strip("/") else "") + hits[0]
        log(f"found it at '{found}'" + (f" ({len(hits)} matches, using the shallowest)" if len(hits) > 1 else ""))
        return found
    top = rclone("lsf", rp(), "--max-depth", "1", timeout=300)
    names = re.findall(r"^\[(.+?)\]", read_text(RCLONE_CONF), re.M)
    raise RuntimeError(f"'{base}' is not on rclone remote '{remote()}'. Top level of that remote has: "
                       f"{', '.join(top.stdout.split()[:25]) or '(nothing)'}. Remotes in the RCLONE_CONF secret: {names}. "
                       f"If the file lives on another remote set RCLONE_REMOTE in the workflow env; otherwise check the path/name "
                       f"(MEGA_APK_ZIP, MEGA_POST_DIR or the file_name in the sheet).")


def mega_get(remote_path, local):
    os.makedirs(os.path.dirname(local) or ".", exist_ok=True)
    r = rclone("copyto", rp(remote_path), local, "--stats", "10s", "--stats-one-line", timeout=900)
    if r.returncode != 0 or not os.path.exists(local):
        raise RuntimeError(f"download of '{remote_path}' failed: " + tail(r))
    log(f"downloaded {remote_path} ({os.path.getsize(local) / 1e6:.1f} MB)")
    return local


def mega_put(local, remote_path, retries=3):
    r = rclone("copyto", local, rp(remote_path), timeout=600)
    return r.returncode == 0, (r.stderr or "") + (r.stdout or "")


def backup_name():
    safe = re.sub(r"[^A-Za-z0-9._@-]", "_", os.environ.get("BSKY_USER", ""))
    return f"{os.environ.get('CHOICE', '')} - {safe}.session.tar.zst"


# ============================================================ commands: accounts / device
def is_blocked(row):
    n = norm_status(row.get("status"))
    return any(k in n for k in ("wrongpassword", "suspended", "2fa"))


def cmd_pending(a):
    _, _, rows = accounts()
    out, skipped = [], 0
    for r in rows:
        done = norm_status(r["status"]) == "loggedin"
        if a.mode == "loggedin":
            if done:
                out.append(r["_row"])
        elif not done:
            if is_blocked(r) and not a.include_blocked:
                skipped += 1
            else:
                out.append(r["_row"])
    if a.limit > 0:
        out = out[:a.limit]
    log(f"{len(rows)} account(s), {len(out)} selected ({a.mode}), {skipped} skipped (wrong password / suspended / 2FA)")
    print(json.dumps(out))
    gh_output("rows", json.dumps(out))


def cmd_row(a):
    _, _, rows = accounts()
    r = next((x for x in rows if x["_row"] == a.row), None)
    if not r:
        die(f"sheet row {a.row} has no username")
    if r["password"]:
        print(f"::add-mask::{r['password']}")
    dev = r["device"]
    if dev not in DEVICES:
        if a.restore:
            die(f"row {a.row}: no valid device in the sheet, cannot find its session backup")
        if dev:
            log(f"WARNING: unknown device '{dev}' in the sheet, choosing another")
        dev = a.device if a.device in DEVICES else random.choice(list(DEVICES))
    p = list(DEVICES[dev])
    if os.environ.get("BUILD_OVERRIDE", "").strip():
        p[4] = os.environ["BUILD_OVERRIDE"].strip()
    env_set("BSKY_ROW", a.row)
    env_set("BSKY_USER", r["username"])
    env_set("BSKY_PASS", r["password"])
    env_set("CHOICE", dev)
    for k, v in zip(DEVICE_VARS, p):
        env_set(k, v)
    log(f"row {a.row}: status='{r['status']}' device='{dev}' (build {p[4]})")


# ============================================================ commands: Mega fetch
def cmd_fetch(a):
    setup_rclone()
    if a.session:
        # Session archives live only on the dedicated backup remote.
        media_remote = os.environ.get("RCLONE_REMOTE", "")
        BACKUP_REMOTE = load_settings()["apk_and_session_backup_remote"]
        os.environ["RCLONE_REMOTE"] = BACKUP_REMOTE
        setup_rclone()
        name = backup_name()
        env_set("BACKUP_NAME", name)
        r = rclone("lsf", rp(BACKUP_DIR), "--files-only", timeout=300)
        have = r.stdout.splitlines() if r.returncode == 0 else []
        log(f"session backups in {BACKUP_REMOTE}:{BACKUP_DIR}/: {have or '(none)'}")
        if name not in have:
            log(f"no session backup named '{name}' on {BACKUP_REMOTE}")
            gh_output("exists", "false")
            return
        gh_output("exists", "true")
        mega_get(f"{BACKUP_DIR}/{name}", SESSION)
        os.environ["RCLONE_REMOTE"] = media_remote
        setup_rclone()
    os.environ["RCLONE_REMOTE"] = load_settings()["apk_and_session_backup_remote"]
    setup_rclone()
    try:
        zip_path = mega_get(mega_find(APK_ZIP), "apk/bluesky-backup.zip")
    except RuntimeError as e:
        die(str(e))
    with zipfile.ZipFile(zip_path) as z:
        z.extractall("apk/bluesky")
    for p in glob.glob("apk/bluesky/**/*", recursive=True):
        if p.endswith((".apk", "version.txt")):
            print("  ", p)


# ============================================================ commands: PostPlan / Settings
POSTPLAN_TAB, SETTINGS_TAB = "PostPlan", "Settings"
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp")
VIDEO_EXT = (".mp4", ".mov", ".m4v", ".webm")
DEFAULT_SETTINGS = [
    ["apk_and_session_backup_remote", "mega1", "Dedicated APK/session backup remote"],
    ["default_media_remote", "mega2", "Default image/video remote; PostPlan mega_account may override"],
    ["upload_folder", "redgif", "Source folder for queued images/videos"],
    ["done_folder", "redgifm", "Move successfully posted media here to prevent reposting"],
    ["available_mega_remotes", "mega1,mega2,mega3,mega4,mega5,mega6,mega7,mega8,mega9,mega10", "Remotes configured in rclone"],
    ["images_percent", "70", "Image share; image/video percentages normalized"],
    ["videos_percent", "30", "Video share; image/video percentages normalized"],
    ["posts_per_account", "5", "Posts per account per run"],
    ["profile_setup", "FALSE", "Apply profile fields from Credentials"],
    ["manual_review_before_post", "TRUE", "Only READY PostPlan rows are eligible"],
    ["images_per_post", "1", "Images per post; current Android path supports 1"],
    ["link_enabled_image", "TRUE", "Allow account link in image captions"],
    ["link_enabled_video", "TRUE", "Allow account link in video captions"],
    ["link_percentage", "20", "Percent of eligible posts with account link"],
    ["duplicate_check", "media_file + account_username + status", "Avoid repeat media/account claims"],
]


def kind_of(name):
    n = (name or "").lower()
    return "image" if n.endswith(IMAGE_EXT) else "video" if n.endswith(VIDEO_EXT) else ""


def _int(v, default):
    try:
        return max(0, int(float(str(v).strip().rstrip("%"))))
    except (ValueError, TypeError):
        return default


SETTINGS_CACHE = None


def load_settings():
    """Read Settings once per process; repeated Sheets API reads were stalling plan/counts."""
    global SETTINGS_CACHE
    if SETTINGS_CACHE is not None:
        return SETTINGS_CACHE
    import gspread
    b = book()
    try:
        ws = retry(b.worksheet, SETTINGS_TAB)
    except gspread.WorksheetNotFound:
        ws = retry(b.add_worksheet, SETTINGS_TAB, 30, 3)
        retry(ws.update, range_name="A1", values=[["Setting", "Value", "Notes"]] + DEFAULT_SETTINGS)
        log("created Settings tab with defaults")
    vals = retry(ws.get_all_values)
    raw = {}
    for row in vals:
        if not row or not str(row[0]).strip():
            continue
        key = canon(row[0])
        if key in ("setting", "settings", "key", "name"):
            continue
        raw[key] = str(row[1]).strip() if len(row) > 1 else ""
    def val(*keys, default=""):
        return next((raw[canon(k)] for k in keys if raw.get(canon(k), "") != ""), default)
    def flag(v, default=False):
        return default if v == "" else str(v).strip().lower() in ("true", "1", "yes", "on", "enabled")
    backup = val("apk_and_session_backup_remote", "backup_remote", default="mega1").strip() or "mega1"
    media = val("default_media_remote", "media_remote", default="mega2").strip() or "mega2"
    available = [x.strip() for x in re.split(r"[,;\s]+", val("available_mega_remotes", default="mega1,mega2,mega3,mega4,mega5")) if x.strip()]
    settings = {
        "apk_and_session_backup_remote": backup,
        "default_media_remote": media,
        "upload_folder": val("upload_folder", default="redgif").strip().strip("/") or "redgif",
        "done_folder": val("done_folder", "posted_folder", default="redgifm").strip().strip("/") or "redgifm",
        "available_mega_remotes": available,
        "images_percent": _int(val("images_percent", "image_post_percentage", default="70"), 70),
        "videos_percent": _int(val("videos_percent", "video_post_percentage", default="30"), 30),
        "posts_per_account": _int(val("posts_per_account", default="5"), 5),
        "profile_setup_enabled": flag(val("profile_setup_enabled", "profile_setup", default="FALSE")),
        "manual_review_before_post": flag(val("manual_review_before_post", default="TRUE"), True),
        "images_per_post": min(4, max(1, _int(val("images_per_post", default="1"), 1))),
        "link_enabled_image": flag(val("link_enabled_image", default="TRUE"), True),
        "link_enabled_video": flag(val("link_enabled_video", default="TRUE"), True),
        "link_percentage": min(100, _int(val("link_percentage", default="20"), 20)),
        "duplicate_check": val("duplicate_check", default="media_file + account_username + status").lower(),
    }
    configured = re.findall(r"^\[(.+?)\]", read_text(os.environ.get("RCLONE_CONF") or RCLONE_CONF), re.M)
    if configured:
        for remote_name in (backup, media):
            if remote_name not in configured:
                die(f"Settings remote '{remote_name}' absent from RCLONE_CONF. Configured: {configured}")
    SETTINGS_CACHE = settings
    log("Settings loaded once and cached for this process")
    return settings



def plan_types(n, img_pct, vid_pct):
    total = img_pct + vid_pct
    if n <= 0 or total <= 0:
        return []
    n_img = round(n * img_pct / total)
    kinds = ["image"] * n_img + ["video"] * (n - n_img)
    random.shuffle(kinds)
    return kinds


def _plan():
    ws = retry(book().worksheet, POSTPLAN_TAB)
    vals = retry(ws.get_all_values)
    if not vals:
        die("PostPlan tab is empty")
    col = {}
    for i, h in enumerate(vals[0]):
        col.setdefault(canon(h), i + 1)
    missing = [c for c in ("file_name", "status") if c not in col]
    if missing:
        die(f"PostPlan tab is missing column(s) {missing} (found: {vals[0]})")
    return ws, vals, col


def album_of(file_name):
    """Infer album from the media's parent folder; no album column is needed."""
    path = str(file_name or "").replace("\\", "/").strip("/")
    parent = posixpath.dirname(path)
    return parent.lower() if parent else "default-album"


def status_owner(status):
    s = str(status or "").strip()
    if "|" in s:
        parts = s.split("|")
        if parts[0].lower() in ("claimed", "posted"):
            return norm_user(parts[1]) if len(parts) > 1 else ""
    return ""


def account_link(username):
    _, _, rows = accounts()
    row = next((r for r in rows if norm_user(r.get("username")) == norm_user(username)), {})
    link = pick(row, "link", "website", "profile_link", "bio_link", "url").strip()
    if not link:
        return ""
    if not link.lower().startswith(("https://", "http://")):
        link = "https://" + link
    return link


def _cell(vals, i, c):
    if not c:
        return ""
    r = vals[i]
    return (r[c - 1] if c - 1 < len(r) else "").strip()


def is_open(status):
    s = canon(status)
    settings = load_settings()
    if settings["manual_review_before_post"]:
        return s == "ready"
    return s in ("", "pending", "new", "todo", "ready") or (os.environ.get("RETRY_FAILED") == "true" and s == "failed")


def claim(kind):
    """Claim a media row only from an album owned by this account or not yet owned."""
    user = norm_user(os.environ.get("BSKY_USER", ""))
    mark = f"claimed|{user}|{os.environ.get('RUN_TOKEN') or os.getpid()}"
    for _ in range(8):
        ws, vals, col = _plan()
        albums = {}
        for i in range(1, len(vals)):
            name = _cell(vals, i, col["file_name"])
            if not kind_of(name):
                continue
            album = album_of(name)
            albums.setdefault(album, []).append(i)
        allowed = []
        for album, indexes in albums.items():
            owners = {status_owner(_cell(vals, i, col["status"])) for i in indexes}
            owners.discard("")
            if owners and owners != {user}:
                continue
            has_this_user = user in owners
            available = [i for i in indexes if kind_of(_cell(vals, i, col["file_name"])) == kind
                         and is_open(_cell(vals, i, col["status"]))]
            settings = load_settings()
            if settings["duplicate_check"] and "media_file" in settings["duplicate_check"]:
                available = [i for i in available if not any(
                    j != i and _cell(vals, j, col["file_name"]).strip().lower() == _cell(vals, i, col["file_name"]).strip().lower()
                    and status_owner(_cell(vals, j, col["status"])) == user for j in range(1, len(vals)))]
            if available:
                allowed.append((0 if has_this_user else 1, album, available))
        if not allowed:
            return None
        allowed.sort(key=lambda x: (x[0], x[1]))
        _, album, cands = allowed[0]
        i = random.choice(cands)
        row = i + 1
        if not is_open(retry(ws.cell, row, col["status"]).value or ""):
            continue
        retry(ws.update_cell, row, col["status"], mark)
        time.sleep(3 + random.random() * 2)
        if (retry(ws.cell, row, col["status"]).value or "").strip() == mark:
            settings = load_settings()
            link = account_link(user)
            link_allowed = settings["link_enabled_image"] if kind == "image" else settings["link_enabled_video"]
            add_link = link and link_allowed and random.randint(1, 100) <= settings["link_percentage"]
            return {"row": row, "kind": kind, "file_name": _cell(vals, i, col["file_name"]),
                    "caption": _cell(vals, i, col.get("caption")), "hashtags": _cell(vals, i, col.get("hashtags")),
                    "mega_account": _cell(vals, i, col.get("mega_account")), "album_key": album,
                    "account_link": link if add_link else ""}
    return None


def set_status(row, status):
    ws, _, col = _plan()
    username = norm_user(os.environ.get("BSKY_USER", ""))
    value = f"{status}|{username}" if status.lower() in ("posted", "claimed") else status
    retry(ws.update_cell, row, col["status"], value)


def counts():
    _, vals, col = _plan()
    out = {"image": 0, "video": 0}
    for i in range(1, len(vals)):
        k = kind_of(_cell(vals, i, col["file_name"]))
        if k and is_open(_cell(vals, i, col["status"])):
            out[k] += 1
    return out


def post_download(item):
    """Fetch one media row from its designated rclone remote (mega_account column, optional)."""
    for old in glob.glob("media/*"):
        os.remove(old)
    item_remote = (item.get("mega_account") or "").strip()
    settings = load_settings()
    os.environ["RCLONE_REMOTE"] = item_remote or settings["default_media_remote"]
    if item_remote and item_remote not in settings["available_mega_remotes"]:
        die(f"PostPlan mega_account '{item_remote}' is not in Settings available_mega_remotes")
    setup_rclone()
    name = item["file_name"].strip().strip("/")
    upload_folder = settings["upload_folder"]
    try:
        src = mega_find(f"{upload_folder}/{name}", root=upload_folder)
    except RuntimeError:
        src = mega_find(posixpath.basename(name), root=upload_folder)
    item["mega_path"] = src
    item["mega_remote"] = remote()
    return mega_get(src, os.path.join("media", "src_" + posixpath.basename(name)))


def post_move_done(item):
    name = item["file_name"].strip().strip("/")
    if item.get("mega_remote"):
        os.environ["RCLONE_REMOTE"] = item["mega_remote"]
    src = item.get("mega_path") or f"{load_settings()['upload_folder']}/{name}"
    done_folder = load_settings()["done_folder"]
    dest = f"{done_folder}/{name}"
    r = rclone("moveto", rp(src), rp(dest), timeout=300)
    if r.returncode == 0:
        log(f"moved on Mega: {src} -> {dest}")
        return True
    log("WARNING: Bluesky post succeeded but Mega move failed; keeping row posted to prevent duplicate posting: " + tail(r, 200))
    return False


def ensure_images_tab():
    """Create a Google-Sheets Images catalog and seed it from image rows in PostPlan."""
    import gspread
    b = book()
    headers = ["file_name", "caption", "album", "hashtags", "mega_account", "status", "source_postplan_row"]
    try:
        ws = retry(b.worksheet, "Images")
    except gspread.WorksheetNotFound:
        ws = retry(b.add_worksheet, "Images", 1000, len(headers))
        retry(ws.update, range_name="A1", values=[headers])
        log("created Images tab (native Sheets filter + pagination)")
    vals = retry(ws.get_all_values)
    if not vals:
        retry(ws.update, range_name="A1", values=[headers])
        vals = [headers]
    existing = {canon(r[0]) for r in vals[1:] if r and r[0].strip()}
    _, pv, pc = _plan()
    add = []
    for i in range(1, len(pv)):
        name = _cell(pv, i, pc["file_name"])
        if not name or not name.lower().endswith(IMAGE_EXT) or canon(name) in existing:
            continue
        add.append([name, _cell(pv, i, pc.get("caption")), _cell(pv, i, pc.get("album")),
                    _cell(pv, i, pc.get("hashtags")), _cell(pv, i, pc.get("mega_account")),
                    _cell(pv, i, pc["status"]), str(i + 1)])
    if add:
        retry(ws.append_rows, add, value_input_option="USER_ENTERED")
    log(f"Images tab ready; seeded {len(add)} new image row(s), existing rows preserved")


def cmd_plan(_):
    print(load_settings())
    print(counts())


def cmd_images(_):
    ensure_images_tab()
    print("Images tab initialized/synced. Use Google Sheets filters and native pagination for catalog browsing.")


# ============================================================ profile (AT Protocol, no UI)
UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"
MAX_BLOB = 950_000


def http(method, url, body=None, headers=None, raw=False):
    h = {"User-Agent": UA, **(headers or {})}
    data = None
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        else:
            data = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            payload = r.read()
            return payload if raw else json.loads(payload or b"{}")
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read())
        except Exception:
            err = {}
        raise RuntimeError(f"{err.get('error', 'HTTP')} {e.code}: {err.get('message', '')}".strip())


def shrink(img):
    mime = "image/jpeg" if img[:3] == b"\xff\xd8\xff" else "image/png" if img[:8] == b"\x89PNG\r\n\x1a\n" else None
    if mime and len(img) <= MAX_BLOB:
        return img, mime
    try:
        from PIL import Image
    except ImportError:
        raise RuntimeError("avatar is too big or not jpeg/png and Pillow is not installed")
    im = Image.open(io.BytesIO(img)).convert("RGB")
    side = min(im.size)
    l, t = (im.width - side) // 2, (im.height - side) // 2
    im = im.crop((l, t, l + side, t + side))
    for size, q in ((1000, 90), (800, 85), (640, 80), (512, 75), (400, 70)):
        out = io.BytesIO()
        im.resize((min(size, side),) * 2).save(out, "JPEG", quality=q)
        if out.tell() <= MAX_BLOB:
            return out.getvalue(), "image/jpeg"
    raise RuntimeError("could not shrink the avatar under 1 MB")


def build_bio(bio, link):
    link = link.strip()
    if not link or link.lower() in bio.lower():
        return bio[:256]
    room = 256 - len(link) - 1
    if room <= 0:
        return link[:256]
    return bio[:room].rstrip() + "\n" + link if bio else link


def set_profile():
    """Returns a status string; respects the profile_setup_enabled Sheet setting."""
    if not load_settings()["profile_setup_enabled"]:
        return "skipped - profile_setup_enabled is FALSE in Settings"
    _, _, rows = accounts()
    row = my_row(rows)
    if not row:
        return "skipped - account row not found in the sheet"
    user, password = os.environ.get("BSKY_USER", ""), os.environ.get("BSKY_PASS") or row["password"]
    name = pick(row, "display_name", "displayname", "name")
    bio, avatar = pick(row, "bio"), pick(row, "avatar", "avatar_url", "avatar_file")
    link, pronouns = pick(row, "bio_link", "biolink", "link"), os.environ.get("PRONOUNS", "she/her")
    if not (name or bio or avatar or link or pronouns):
        return "skipped - nothing to set"
    try:
        s = http("POST", "https://bsky.social/xrpc/com.atproto.server.createSession", {"identifier": user, "password": password})
    except RuntimeError as e:
        return f"failed - api login: {e}"
    did, pds = s["did"], "https://bsky.social"
    for svc in (s.get("didDoc") or {}).get("service", []):
        if svc.get("id", "").endswith("#atproto_pds"):
            pds = svc["serviceEndpoint"].rstrip("/")
    auth = {"Authorization": "Bearer " + s["accessJwt"]}
    record, swap = {"$type": "app.bsky.actor.profile"}, None
    try:
        q = urllib.parse.urlencode({"repo": did, "collection": "app.bsky.actor.profile", "rkey": "self"})
        cur = http("GET", f"{pds}/xrpc/com.atproto.repo.getRecord?{q}", headers=auth)
        record, swap = cur["value"], cur.get("cid")
        record.setdefault("$type", "app.bsky.actor.profile")
    except RuntimeError as e:
        log(f"no existing profile record ({e}); creating one")
    avatar_failed = False
    if avatar:
        try:
            if avatar.lower().startswith(("http://", "https://")):
                img = http("GET", avatar, raw=True)
            else:
                setup_rclone()
                with tempfile.TemporaryDirectory() as td:
                    path = mega_get(mega_find(avatar, os.environ.get("MEGA_AVATAR_DIR", "")), os.path.join(td, "avatar"))
                    img = open(path, "rb").read()
            img, mime = shrink(img)
            up = http("POST", f"{pds}/xrpc/com.atproto.repo.uploadBlob", img, headers={**auth, "Content-Type": mime})
            record["avatar"] = up["blob"]
            log(f"avatar uploaded ({len(img)} bytes)")
        except Exception as e:
            log(f"avatar FAILED: {e}")
            avatar_failed = True
    if name:
        record["displayName"] = name[:64]
    if bio or link:
        record["description"] = build_bio(bio, link)
    if pronouns:
        record["pronouns"] = pronouns[:20]
    body = {"repo": did, "collection": "app.bsky.actor.profile", "rkey": "self", "record": record}
    if swap:
        body["swapRecord"] = swap
    try:
        http("POST", f"{pds}/xrpc/com.atproto.repo.putRecord", body, headers=auth)
    except RuntimeError as e:
        return f"failed - save profile: {e}"
    return "profile saved - avatar failed" if avatar_failed else "profile saved"


# ============================================================ finish / apply
def upload_backup():
    """Upload session archive to the dedicated Mega1 remote and verify the size."""
    if not (os.path.exists(SESSION) and os.path.getsize(SESSION)):
        return "failed - backup pack"
    media_remote = os.environ.get("RCLONE_REMOTE", "")
    BACKUP_REMOTE = load_settings()["apk_and_session_backup_remote"]
    os.environ["RCLONE_REMOTE"] = BACKUP_REMOTE
    setup_rclone()
    name, local = backup_name(), os.path.getsize(SESSION)
    log(f"== Session backup storage ({BACKUP_REMOTE}) ==\n{rclone('about', rp(), timeout=120).stdout}")
    dest, last = f"{BACKUP_DIR}/{name}", ""
    for attempt in (1, 2, 3):
        log(f"upload attempt {attempt}: {local} bytes -> {BACKUP_REMOTE}:{dest}")
        _, last = mega_put(SESSION, dest)
        listing = rclone("lsf", "--format", "sp", rp(BACKUP_DIR), timeout=120).stdout.splitlines()
        remote_size = next((l.split(";", 1)[0] for l in listing if l.split(";", 1)[-1] == name), "")
        log(f"size on Mega1: {remote_size or '<not found>'}")
        if remote_size == str(local):
            os.environ["RCLONE_REMOTE"] = media_remote
            return None
        time.sleep(attempt * 20)
    write_text(f"{SHOTS}/upload_log.txt", last)
    os.environ["RCLONE_REMOTE"] = media_remote
    return "failed - mega1 storage full" if re.search(r"quota|storage|full|-17", last, re.I) else "failed - mega1 backup upload"

def write_result(status):
    row, user = int(os.environ["BSKY_ROW"]), os.environ["BSKY_USER"]
    write_text(f"results/result-{row}.json", json.dumps(
        {"row": row, "username": user, "status": status, "device": os.environ.get("CHOICE", "")}))
    log(f"row {row}: result '{status}' recorded")


def cmd_finish(a):
    status = read_text(f"{SHOTS}/login_status.txt")
    print(f"login status: {status or '<none>'} | reason: {read_text(SHOTS + '/login_reason.txt', '<none>')}")
    if a.mode == "restore":
        if os.environ.get("BACKUP_EXISTS") == "false":
            return write_result("failed")
        if not status:
            return log("emulator/infrastructure problem - leaving this row unchanged")
        return write_result(status)
    final = status or "failed - emulator error"
    if status == "logged in":
        try:
            p = set_profile()
        except Exception as e:
            p = f"failed - {type(e).__name__}: {e}"
        write_text(f"{SHOTS}/profile_status.txt", p)
        log("profile: " + p)
        final = upload_backup() or final
    log("final status for row: " + final)
    write_result(final)


def cmd_apply(a):
    import gspread
    files = sorted(glob.glob(os.path.join(a.dir, "**", "result-*.json"), recursive=True))
    if not files:
        return log("no result files - nothing to write")
    ws, hdr, rows = accounts()
    by_row, cells = {r["_row"]: r for r in rows}, []
    for p in files:
        res = json.load(open(p, encoding="utf-8"))
        r = by_row.get(res["row"])
        if not r or r["username"] != res["username"]:
            log(f"skip {p}: row {res['row']} no longer matches the sheet")
            continue
        for k in ("status", "device"):
            v = (res.get(k) or "").strip()
            if v and v != r[k]:
                cells.append({"range": gspread.utils.rowcol_to_a1(res["row"], hdr.index(k) + 1), "values": [[v]]})
        log(f"row {res['row']}: status={res['status']}")
    if cells:
        retry(ws.batch_update, cells)
    log(f"{len(cells)} cell(s) written to the Credentials tab")


def cmd_patch_avd(_):
    cfg = os.path.expanduser("~/.android/avd/test.avd/config.ini")
    if not os.path.exists(cfg):
        return log(f"AVD config not found: {cfg}")
    e = os.environ
    want = {"hw.device.manufacturer": e["DEVICE_MANUF"], "hw.device.name": e["DEVICE_MARKET"],
            "hw.lcd.width": e["SCREEN_W"], "hw.lcd.height": e["SCREEN_H"], "hw.lcd.density": e["SCREEN_DPI"]}
    lines = [l for l in read_text(cfg).splitlines() if l.split("=", 1)[0] not in want]
    write_text(cfg, "\n".join(lines + [f"{k}={v}" for k, v in want.items()]) + "\n")
    log("patched AVD config: " + ", ".join(f"{k}={v}" for k, v in want.items()))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    x = s.add_parser("pending"); x.set_defaults(f=cmd_pending)
    x.add_argument("--mode", default="pending", choices=["pending", "loggedin"])
    x.add_argument("--limit", type=lambda v: int(v) if str(v).strip().isdigit() else 0, default=0)
    x.add_argument("--include-blocked", action="store_true")
    x = s.add_parser("row"); x.set_defaults(f=cmd_row)
    x.add_argument("row", type=int); x.add_argument("--device", default="random"); x.add_argument("--restore", action="store_true")
    x = s.add_parser("fetch"); x.set_defaults(f=cmd_fetch); x.add_argument("--session", action="store_true")
    s.add_parser("plan").set_defaults(f=cmd_plan)
    s.add_parser("images").set_defaults(f=cmd_images)
    s.add_parser("patch-avd").set_defaults(f=cmd_patch_avd)
    x = s.add_parser("finish"); x.set_defaults(f=cmd_finish); x.add_argument("mode", choices=["login", "restore"])
    x = s.add_parser("apply"); x.set_defaults(f=cmd_apply); x.add_argument("dir", nargs="?", default="results")
    a = p.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
