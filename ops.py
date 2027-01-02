#!/usr/bin/env python3
"""Runner-side helper for the Bluesky workflows (Google Sheet, Mega/rclone, device profiles, profile setup).
phone.py (emulator side, adb) imports this file. Nothing here needs adb.

Commands (all run from the repo root):
  pending --mode pending|loggedin [--limit N] [--include-blocked]   -> JSON list of sheet row numbers
  groups  --mode pending|loggedin [--limit N] [--group-size N] [--include-blocked] -> JSON list of groups
  row ROW [--restore]                 load one account row + pick a device from the Devices tab
  row-env ROW --out FILE [--restore]  same as row, writes a bash-sourceable env file
  fetch [--session]                      download the Bluesky APK zip (and this account's session) from Mega
  plan                                   print Settings + open image/video counts of the PostPlan tab
  patch-avd                              apply the chosen device name/screen to the AVD config
  finish login|restore                   profile + session upload (login) and write results/result-<row>.json
  apply [DIR]                            write the results/*.json files back to the Credentials tab

Env: GSHEET_SA_JSON, SHEET_ID (optional), RCLONE_CONF, MEGA_APK_ZIP, MEGA_BACKUP_DIR, MEGA_POST_DIR, MEGA_DONE_DIR
"""
import argparse, difflib, glob, html, io, itertools, json, os, posixpath, random, re, subprocess, sys, tempfile, time, textwrap, unicodedata
import urllib.error, urllib.parse, urllib.request, zipfile

DEFAULT_SHEET_ID = "1x1NvDQnNeEnbG-UIuMoPJg0wV4eeZgV1OqhZyWSs9mM"
COLS = ["password", "username", "status", "device"]
APK_ZIP = os.environ.get("MEGA_APK_ZIP", "blueskyapk/bluesky-backup.zip")
BACKUP_DIR = os.environ.get("MEGA_BACKUP_DIR", "blueskybackup")
SESSION = "session/bluesky-session.tar.zst"
SHOTS = "screenshots"
RCLONE_CONF = os.path.expanduser("~/.config/rclone/rclone.conf")

# Spoof profiles are not hardcoded. Login/restore read them from the Google
# Sheet tab "Devices" and pick at random when Credentials.device is empty.
# Columns: name, market, model, brand, manufacturer, build, product, code, width, height, dpi
# Optional: enabled (no/false/0/off skips that row). market defaults to name.
DEVICES_TAB = "Devices"
DEVICE_VARS = ["DEVICE_MARKET", "DEVICE_MODEL", "DEVICE_BRAND", "DEVICE_MANUF", "DEVICE_BUILD",
               "DEVICE_PNAME", "DEVICE_CODE", "SCREEN_W", "SCREEN_H", "SCREEN_DPI"]


def log(*a):
    print("[ops]", *a, flush=True)


def die(msg):
    sys.exit(f"ERROR: {msg}")


class MediaNotFoundError(RuntimeError):
    """Definitive missing media; mark the sheet row and continue posting others."""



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
    configured = (os.environ.get("SHEET_ID") or "").strip()
    candidates = []
    for sheet_id in (configured, DEFAULT_SHEET_ID):
        if sheet_id and sheet_id not in candidates:
            candidates.append(sheet_id)
    last_error = None
    for sheet_id in candidates:
        try:
            return retry(gc.open_by_key, sheet_id)
        except gspread.SpreadsheetNotFound as e:
            last_error = e
            log(f"Google Sheet '{sheet_id}' returned 404; trying the configured default if different")
    raise RuntimeError(
        "Google Sheet could not be opened (404). Checked SHEET_ID and the repository default. "
        "Confirm the sheet ID and share the spreadsheet with the service-account email in GSHEET_SA_JSON "
        "as Editor. A job-count/parallelism change will not fix spreadsheet access."
    ) from last_error


def canon(h):
    return re.sub(r"[^a-z0-9]+", "_", (h or "").strip().lower()).strip("_")


def norm_user(u):
    return (u or "").strip().lower().lstrip("@")


def account_key(u):
    """Stable account key; treat bare handles and *.bsky.social as the same account."""
    value = norm_user(u)
    return value[:-len(".bsky.social")] if value.endswith(".bsky.social") else value


def norm_status(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def accounts():
    """(worksheet, canonical header list, rows). Each row is a dict of canonical column -> value plus
    '_row' = the real sheet row number. Rows without a username are skipped."""
    ws = retry(book().worksheet, "Credentials")
    vals = retry(ws.get_all_values)
    hdr = [canon(h) for h in (vals[0] if vals else [])]
    missing = [c for c in COLS if c not in hdr]
    if missing:
        die(f"Credentials tab is missing column(s) {missing} (found: {hdr})")
    rows = []
    for n, r in enumerate(vals[1:], 2):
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
def remote(preferred=None):
    """Resolve a remote; APK and account backups use mega1 by default."""
    names = re.findall(r"^\[(.+?)\]", read_text(RCLONE_CONF), re.M)
    want = preferred or os.environ.get("RCLONE_REMOTE") or os.environ.get("MEGA_BACKUP_REMOTE", "mega1")
    if want in names:
        return want
    if len(names) == 1:
        return names[0]
    die(f"rclone remote '{want}' is not configured (available: {names})")


def media_remotes():
    """Configured media remotes; mega1 is reserved for APK and account backups."""
    names = re.findall(r"^\[(.+?)\]", read_text(RCLONE_CONF), re.M)
    pool = [x.strip() for x in os.environ.get("MEGA_MEDIA_REMOTES", "").split(",") if x.strip()]
    if not pool:
        pool = [n for n in names if re.fullmatch(r"mega\d+", n, re.I) and int(n[4:]) >= 2]
    bad = [n for n in pool if n not in names or n.lower() == "mega1"]
    if bad:
        die(f"MEGA_MEDIA_REMOTES contains unavailable/reserved remotes {bad}; config has {names}")
    if not pool:
        die("No media remotes found; add [mega2], [mega3], ... to RCLONE_CONF")
    return pool


def choose_media_remote(item):
    """Find a PostPlan filename across every configured media Mega remote.

    The PostPlan mega_account column is intentionally ignored: the RCLONE_CONF
    secret is the source of truth for which megaN accounts are available.
    mega1 remains reserved for APK/session backups; media search uses mega2+.
    """
    pool = media_remotes()
    raw_name = (item.get("file_name") or "").strip().strip("/")
    name = posixpath.basename(raw_name)
    if not name:
        raise MediaNotFoundError("PostPlan row has an empty File Name; cannot search Mega.")

    cfg = load_settings()
    upload_folder = cfg["upload_folder"].strip("/")
    log(f"searching sheet filename '{name}' across all configured media remotes: {pool}")
    # Don't search only the remote named in PostPlan. Search every media remote
    # from the secret and inspect its recursive listing once; this also catches
    # files stored outside the configured upload folder or in album subfolders.
    for chosen in pool:
        log(f"searching filename '{name}' on '{chosen}' (recursive whole-drive listing)")
        search = rclone("lsf", rp("", chosen), "-R", "--files-only", "--max-depth", "12",
                        timeout=240, attempts=2)
        if search.returncode != 0:
            log(f"could not list '{chosen}': {tail(search, 500)}; continuing to next Mega remote")
            continue

        paths = [p.strip("/") for p in search.stdout.splitlines() if p.strip("/")]
        hits = [p for p in paths if posixpath.basename(p).casefold() == name.casefold()]
        if not hits:
            log(f"'{name}' not found on '{chosen}'; checking next configured media account")
            continue

        # Prefer a matching file in the configured incoming folder, then the
        # shallowest match. Keep its actual path so download/move uses the hit.
        def rank(path):
            in_upload = path == upload_folder or path.startswith(upload_folder + "/")
            return (0 if in_upload else 1, path.count("/"), path.casefold(), path)
        found = sorted(hits, key=rank)[0]
        item["mega_remote"], item["mega_path"] = chosen, found
        item["move_folder"] = cfg["move_folder"]
        log(f"sheet filename '{name}' found at '{found}' on '{chosen}' ({len(hits)} exact basename match(es)); ignoring PostPlan mega_account")
        return chosen

    raise MediaNotFoundError(
        f"sheet filename '{name}' not found on any configured media remote {pool}; "
        f"searched each whole drive recursively to depth 12. PostPlan mega_account was ignored."
    )


TRANSIENT = re.compile(r"previous auth keys failed|unexpected end of JSON|too many requests|EAGAIN|temporarily|"
                       r"connection reset|timeout awaiting|i/o timeout|try again", re.I)


def _drop_cached_auth():
    conf = read_text(RCLONE_CONF)
    keep = [l for l in conf.splitlines() if not re.match(r"\s*(session_id|master_key)\s*=", l)]
    if len(keep) != len(conf.splitlines()):
        write_text(RCLONE_CONF, "\n".join(keep) + "\n")
        log("removed the cached Mega session keys from the rclone config")


def rclone(*args, timeout=900, attempts=4):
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


def rp(path="", remote_name=None):
    return f"{remote(remote_name)}:{path.strip('/')}"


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
    media_pool = [n for n in names if re.fullmatch(r"mega\d+", n, re.I) and int(n[4:]) >= 2]
    log(f"rclone remotes in config: {names}; backup/APK remote='{remote(os.environ.get('MEGA_BACKUP_REMOTE', 'mega1'))}'; media pool={media_pool}")


def mega_find(path, root="", remote_name=None):
    path = path.strip("/")
    d, base = posixpath.split(path)
    r = rclone("lsf", rp(d, remote_name), "--files-only", timeout=90, attempts=2)
    if r.returncode == 0 and base in r.stdout.splitlines():
        return path
    where = root.strip("/")
    log(f"'{path}' is not at that exact path - searching {where or 'the whole Mega drive'} for '{base}'")
    if where:
        r = rclone("lsf", rp(where, remote_name), "-R", "--files-only", "--max-depth", "8", timeout=180, attempts=2)
        if r.returncode == 0:
            hits = sorted((p for p in r.stdout.splitlines() if posixpath.basename(p).lower() == base.lower()),
                          key=lambda p: (p.count("/"), p))
            if hits:
                found = where + "/" + hits[0]
                log(f"found it at '{found}'" + (f" ({len(hits)} matches, using the shallowest)" if len(hits) > 1 else ""))
                return found
        else:
            log(f"expected folder '{where}' missing/unlistable on '{remote(remote_name)}'; will search whole drive")
    r = rclone("lsf", rp("", remote_name), "-R", "--files-only", "--max-depth", "8", timeout=180, attempts=2)
    if r.returncode == 0:
        hits = sorted((p for p in r.stdout.splitlines() if posixpath.basename(p).lower() == base.lower()),
                      key=lambda p: (p.count("/"), p))
        if hits:
            log(f"found it on the whole drive at '{hits[0]}'" +
                (f" ({len(hits)} matches, using the shallowest)" if len(hits) > 1 else ""))
            return hits[0]
    top = rclone("lsf", rp("", remote_name), "--max-depth", "1", timeout=90, attempts=2)
    names = re.findall(r"^\[(.+?)\]", read_text(RCLONE_CONF), re.M)
    raise RuntimeError(f"'{base}' is not on rclone remote '{remote(remote_name)}'. "
                       f"Top level of that remote has: {', '.join(top.stdout.split()[:25]) or '(nothing)'}. "
                       f"Remotes in the RCLONE_CONF secret: {names}. Check the configured remote/account and filename.")


def mega_get(remote_path, local, remote_name=None):
    os.makedirs(os.path.dirname(local) or ".", exist_ok=True)
    r = rclone("copyto", rp(remote_path, remote_name), local, "--stats", "10s", "--stats-one-line", timeout=900)
    if r.returncode != 0 or not os.path.exists(local):
        raise RuntimeError(f"download of '{remote_path}' failed: " + tail(r))
    log(f"downloaded {remote_path} ({os.path.getsize(local) / 1e6:.1f} MB)")
    return local


def mega_put(local, remote_path, retries=3, remote_name=None):
    r = rclone("copyto", local, rp(remote_path, remote_name), timeout=600)
    return r.returncode == 0, (r.stderr or "") + (r.stdout or "")


def backup_name():
    safe = re.sub(r"[^A-Za-z0-9._@-]", "_", os.environ.get("BSKY_FINAL_USER") or os.environ.get("BSKY_USER", ""))
    return f"{os.environ.get('CHOICE', '')} - {safe}.session.tar.zst"


def _device_field(row, *names):
    return next((row[n].strip() for n in names if (row.get(n) or "").strip()), "")


def devices_from_rows(vals):
    """Parse a Devices-tab get_all_values() result.

    Returns (profiles, enabled_names). profiles is {name: profile list} for every
    complete row, including disabled ones, so an account that already uses that
    name can still restore its Mega backup. enabled_names is the random-pick pool.
    Profile order matches DEVICE_VARS:
    market, model, brand, manufacturer, build, product, code, width, height, dpi.
    """
    if not vals:
        return {}, []
    hdr = [canon(h) for h in vals[0]]
    devices, enabled = {}, []
    dupes, disabled_n = [], 0
    for n, r in enumerate(vals[1:], 2):
        d = {}
        for h, v in zip(hdr, r):
            if h and h not in d:
                d[h] = (v or "").strip()
        name = _device_field(d, "name", "device_name", "market_name") or (d.get("device") or "").strip()
        if not name:
            continue
        disabled = norm_status(_device_field(d, "enabled", "active", "use")) in (
            "no", "false", "0", "n", "disabled", "off", "skip", "inactive")
        market = _device_field(d, "market", "market_name", "device_market") or name
        model = _device_field(d, "model", "device_model")
        brand = _device_field(d, "brand", "device_brand")
        manuf = _device_field(d, "manufacturer", "manuf", "device_manuf")
        build = _device_field(d, "build", "build_id", "device_build")
        pname = _device_field(d, "product", "product_name", "pname", "device_pname")
        code = _device_field(d, "code", "device_code")
        width = _device_field(d, "width", "screen_w", "screen_width")
        height = _device_field(d, "height", "screen_h", "screen_height")
        dpi = _device_field(d, "dpi", "screen_dpi", "density")
        fields = {
            "model": model, "brand": brand, "manufacturer": manuf, "build": build,
            "product": pname, "code": code, "width": width, "height": height, "dpi": dpi,
        }
        missing = [k for k, v in fields.items() if not v]
        if missing:
            log(f"Devices row {n} '{name}' skipped, missing {missing}")
            continue
        try:
            width_i, height_i, dpi_i = int(float(width)), int(float(height)), int(float(dpi))
        except ValueError:
            log(f"Devices row {n} '{name}' skipped, width/height/dpi must be numbers")
            continue
        if width_i <= 0 or height_i <= 0 or dpi_i <= 0:
            log(f"Devices row {n} '{name}' skipped, width/height/dpi must be positive")
            continue
        if name in devices:
            dupes.append(n)
            continue
        devices[name] = [market, model, brand, manuf, build, pname, code, str(width_i), str(height_i), str(dpi_i)]
        if disabled:
            disabled_n += 1
        else:
            enabled.append(name)
    if dupes:
        log(f"Devices tab: ignored {len(dupes)} duplicate row(s), starting at sheet row {dupes[0]}. "
            "The first row for each name is kept. Delete the repeated block on the Devices tab to clear this.")
    if disabled_n:
        log(f"Devices tab: {disabled_n} row(s) disabled for new random picks; saved accounts can still use them")
    return devices, enabled


def sheet_devices():
    """Load spoof profiles from the Devices tab. The sheet is the only source."""
    import gspread
    try:
        ws = retry(book().worksheet, DEVICES_TAB)
    except gspread.exceptions.WorksheetNotFound:
        die(
            "Google Sheet has no tab named 'Devices'. Add one with columns: "
            "name, market, model, brand, manufacturer, build, product, code, width, height, dpi"
        )
    devices, enabled = devices_from_rows(retry(ws.get_all_values))
    if not devices:
        die(
            "Devices tab has no usable rows. Required columns: "
            "name, model, brand, manufacturer, build, product, code, width, height, dpi "
            "(market is optional and defaults to name)."
        )
    log(f"Devices tab: {len(devices)} profile(s), {len(enabled)} enabled for random login")
    return devices, enabled


def _match_device(devices, saved):
    saved = (saved or "").strip()
    if saved in devices:
        return saved
    folded = {k.casefold(): k for k in devices}
    return folded.get(saved.casefold())


def choose_device(saved, restore=False, allow_random=True):
    """Pick a spoof profile.

    A Credentials.device value that matches the Devices tab is kept (including
    its original spelling) so Mega backup filenames stay stable.
    Login may choose a random Devices-tab row when the saved name is empty or
    unknown. Restore never substitutes a different name. Profile updates never
    replace a name that is already stored.
    """
    devices = sheet_devices()
    saved = (saved or "").strip()
    profiles, enabled = devices
    key = _match_device(profiles, saved)
    if key:
        label = saved if saved and key.casefold() == saved.casefold() else key
        if label != key:
            log(f"device '{saved}' matched Devices tab row '{key}'; backup name stays '{label}'")
        return label, list(profiles[key])
    if restore:
        die(
            f"device '{saved or '(empty)'}' is not on the Devices tab. "
            "Restore needs the same name saved on Credentials so the Mega session backup can be found."
        )
    if saved and not allow_random:
        log(f"WARNING: device '{saved}' is not on the Devices tab; leaving the saved name unchanged")
        return saved, [""] * len(DEVICE_VARS)
    if not enabled:
        die("Devices tab has no enabled row to pick at random. Set enabled=yes on at least one device.")
    if saved:
        log(f"WARNING: device '{saved}' is not on the Devices tab, choosing another at random")
    name = random.choice(enabled)
    log(f"random device from Devices tab: {name}")
    return name, list(profiles[name])


def account_device(a, allow_random):
    _, _, rows = accounts()
    r = next((x for x in rows if x["_row"] == a.row), None)
    if not r:
        die(f"sheet row {a.row} has no username")
    dev, profile = choose_device(
        r.get("device", ""),
        restore=bool(getattr(a, "restore", False)),
        allow_random=allow_random,
    )
    override = os.environ.get("BUILD_OVERRIDE", "").strip()
    if override and any(profile):
        profile[4] = override
    return r, dev, profile


# ============================================================ commands: accounts / device
def is_blocked(row):
    """Only definitive invalid credentials or disabled/taken-down accounts are skipped."""
    n = norm_status(row.get("status"))
    return any(k in n for k in ("wrongpassword", "wrongpasswordemail", "invalidcredentials",
                                "suspended", "takendown", "deactivated", "accountdisabled", "banned"))


def _select_rows(a):
    _, _, rows = accounts()
    # The OG-card feature was added after some accounts had already been marked
    # profile_status=updated. Include those accounts until their ProfileSetup
    # row has a persisted OG-post URI; completed accounts are not reprocessed.
    profile_rows = profile_sheet()[2] if a.mode == "profile" else []
    profile_settings = load_settings() if a.mode == "profile" else {}
    out, skipped, seen = [], 0, set()
    for r in rows:
        key = account_key(r["username"])
        if key in seen:
            log(f"skipping duplicate Credentials username '{r['username']}' on sheet row {r['_row']}")
            continue
        seen.add(key)
        done = norm_status(r["status"]) == "loggedin"
        if a.mode == "loggedin":
            if done:
                out.append(r["_row"])
        elif a.mode == "profile":
            profile = select_profile(profile_rows, r["username"]) if done else None
            has_og_post = bool(profile and profile.get("og_post_uri"))
            profile_complete = bool(profile and norm_status(profile.get("status")) == "updated")
            settings = profile_settings
            wanted_link = pick(r, "bio_link", "profile_link", "website", "link", "url").strip()
            wanted_title = _profile_link_title(pick(profile or {}, "bio_description"))
            pronouns_missing = bool(profile and profile.get("profile_pronouns", "").strip().lower() != "she/her")
            link_missing = bool(profile and (
                (settings.get("biolink", True) and (
                    (wanted_link and (
                        profile.get("profile_link_url", "").strip() != _profile_link_url(wanted_link) or
                        profile.get("profile_link_title", "").strip() != wanted_title or
                        not profile.get("profile_link_uri", "").strip()
                    )) or (not wanted_link and profile.get("profile_link_uri", "").strip())
                )) or (not settings.get("biolink", True) and profile.get("profile_link_uri", "").strip())
            ))
            if done and not (has_og_post and profile_complete and not pronouns_missing and not link_missing):
                out.append(r["_row"])
        elif not done:
            if is_blocked(r) and not a.include_blocked:
                skipped += 1
            else:
                out.append(r["_row"])
    if a.limit > 0:
        out = out[:a.limit]
    return rows, out, skipped


def reserve_profile_rows(rows_to_run, credential_rows):
    """Validate a one-to-one account/profile mapping, then reserve it before jobs start."""
    if not rows_to_run:
        return
    profile_ws, profile_hdr, profile_rows = profile_sheet()
    by_row = {r["_row"]: r for r in credential_rows}
    planned, seen_profile_rows, seen_accounts = [], {}, set()

    # Phase 1: resolve and validate the entire batch without writing anything.
    for credential_row in rows_to_run:
        account = by_row.get(int(credential_row))
        if not account:
            raise RuntimeError(f"Credentials row {credential_row} disappeared during profile reservation")
        user_key = account_key(account["username"])
        if user_key in seen_accounts:
            raise RuntimeError(
                f"Duplicate account identity '{account['username']}' appears more than once in the batch"
            )
        seen_accounts.add(user_key)
        profile = select_profile(profile_rows, account["username"])
        if not profile:
            raise RuntimeError(
                f"No unclaimed ProfileSetup row is available for {account['username']} "
                f"(Credentials row {credential_row}); refusing to start the batch"
            )
        previous = seen_profile_rows.get(profile["_row"])
        if previous:
            raise RuntimeError(
                f"DUPLICATE PROFILE MATCH: Credentials rows {previous[0]} ({previous[1]}) and "
                f"{credential_row} ({account['username']}) both resolve to ProfileSetup row "
                f"{profile['_row']}. No rows were reserved and no update jobs should start. "
                "Resolve the duplicate account/alias mapping in Credentials or ProfileSetup first."
            )
        seen_profile_rows[profile["_row"]] = (credential_row, account["username"])
        owner_values = [profile.get("assigned_to", "")]
        owner_values.extend(re.split(r"[|,;]", profile.get("assigned_aliases", "")))
        owner_keys = {account_key(v) for v in owner_values if account_key(v)}
        if owner_keys and user_key not in owner_keys:
            raise RuntimeError(
                f"ProfileSetup row {profile['_row']} is owned by '{profile.get('assigned_to')}', "
                f"not '{account['username']}'. Refusing to update another account's profile."
            )
        needs_claim = not owner_keys
        planned.append((credential_row, profile, account["username"], needs_claim))
        if needs_claim:
            # Simulate the reservation in memory so the next account selects a
            # different unclaimed row during phase 1; no Sheet write yet.
            profile["assigned_to"] = norm_user(account["username"])
            profile["status"] = "reserved"

    # Phase 2: all identities are unique; now reserve rows serially before matrix fan-out.
    for credential_row, profile, username, needs_claim in planned:
        if needs_claim:
            mark_profile_row(profile_ws, profile_hdr, profile, username, "reserved")
    log("validated and reserved one-to-one profile assignments: " +
        ", ".join(f"Credentials {cr}->ProfileSetup {p['_row']} ({user})"
                  for cr, p, user, _ in planned))


def cmd_pending(a):
    try:
        rows, out, skipped = _select_rows(a)
        reserve_rows = []
        if a.mode == "profile":
            reserve_rows = out
        elif a.mode == "pending" and load_settings().get("profile_setup", False):
            by_row = {r["_row"]: r for r in rows}
            reserve_rows = [
                n for n in out
                if norm_status(pick(by_row.get(n, {}), "profile_status", "profile_setup_status"))
                   not in ("updated", "profilesaved")
            ]
        if reserve_rows:
            reserve_profile_rows(reserve_rows, rows)
    except Exception as e:
        log(f"pending failed: {type(e).__name__}: {e}")
        gh_output("rows", "[]")
        sys.exit(1)
    group_size = max(1, int(getattr(a, "group_size", 5)))
    batches = [{"index": i // group_size + 1, "rows": out[i:i + group_size]}
               for i in range(0, len(out), group_size)]
    log(f"{len(rows)} account(s), {len(out)} selected ({a.mode}), {len(batches)} batch job(s) of up to {group_size} rows, {skipped} skipped")
    print(json.dumps(out))
    gh_output("rows", json.dumps(out))
    gh_output("batches", json.dumps(batches))


def cmd_groups(a):
    """Chunk pending/loggedin rows into groups of N; prints JSON list of lists."""
    try:
        rows, out, skipped = _select_rows(a)
    except Exception as e:
        log(f"groups failed: {type(e).__name__}: {e}")
        gh_output("groups", "[]")
        sys.exit(1)
    size = max(1, a.group_size)
    groups = [out[i:i + size] for i in range(0, len(out), size)]
    log(f"{len(rows)} account(s), {len(out)} selected, {len(groups)} group(s) of {size}, {skipped} skipped (confirmed invalid credentials or suspended/taken-down only)")
    print(json.dumps(groups))
    gh_output("groups", json.dumps(groups))


def cmd_row(a):
    r, dev, p = account_device(a, allow_random=True)
    if r["password"]:
        print(f"::add-mask::{r['password']}")
    env_set("BSKY_ROW", a.row)
    env_set("BSKY_USER", r["username"])
    env_set("BSKY_LINK", pick(r, "bio_link", "profile_link", "website", "link", "url"))
    env_set("BSKY_HASHTAGS", pick(r, "hashtags", "tags", "tag"))
    env_set("BSKY_PASS", r["password"])
    env_set("CHOICE", dev)
    for k, v in zip(DEVICE_VARS, p):
        env_set(k, v)
    log(f"row {a.row}: status='{r['status']}' device='{dev}' (build {p[4]})")


def cmd_row_env(a):
    """Like `row`, but writes a KEY=VALUE file to --out for `source` inside a loop.

    Used by restore (must keep the saved device) and by profile update (must not
    replace a device name already stored on Credentials).
    """
    r, dev, p = account_device(a, allow_random=False)
    vals = {
        "BSKY_ROW": a.row,
        "BSKY_USER": r["username"],
        "BSKY_PASS": r["password"],
        "BSKY_LINK": pick(r, "bio_link", "profile_link", "website", "link", "url"),
        "BSKY_HASHTAGS": pick(r, "hashtags", "tags", "tag"),
        # Compute this in the row-env process so phone.py receives it in the
        # same shell step (GITHUB_ENV only affects later workflow steps).
        "MEGA_BACKUP_REMOTE": os.environ.get("MEGA_BACKUP_REMOTE", "mega1"),
        "BACKUP_NAME": f"{dev} - {re.sub(r'[^A-Za-z0-9._@-]', '_', r['username'])}.session.tar.zst",
        "CHOICE": dev,
        **dict(zip(DEVICE_VARS, p)),
    }
    lines = []
    for k, v in vals.items():
        q = str(v).replace("'", "'\"'\"'")
        lines.append(f"export {k}='{q}'")
    write_text(a.out, "\n".join(lines) + "\n")
    log(f"row {a.row}: wrote env to {a.out} (device={dev}, build {p[4]})")


# ============================================================ commands: Mega fetch
def cmd_fetch(a):
    setup_rclone()
    backup_remote = os.environ.get("MEGA_BACKUP_REMOTE", "mega1")
    if a.session:
        name = backup_name()
        env_set("BACKUP_NAME", name)
        r = rclone("lsf", rp(BACKUP_DIR, backup_remote), "--files-only", timeout=300)
        have = r.stdout.splitlines() if r.returncode == 0 else []
        log(f"backups in {BACKUP_DIR}/: {have or '(none)'}")
        if name not in have:
            log(f"no backup named '{name}' on backup remote '{backup_remote}'; continuing to download the APK")
            gh_output("exists", "false")
        else:
            gh_output("exists", "true")
            mega_get(f"{BACKUP_DIR}/{name}", SESSION, backup_remote)
    if getattr(a, "session_only", False):
        if not a.session:
            die("--session-only requires --session")
        return
    # APK archives are sometimes stored on a different Mega account/remote than
    # session backups. Search the configured remotes in order instead of failing
    # immediately on mega1 when the archive is actually on mega2+.
    names = re.findall(r"^\[(.+?)\]", read_text(RCLONE_CONF), re.M)
    requested_name = posixpath.basename(APK_ZIP)
    candidates = [backup_remote] + [n for n in names if n != backup_remote]
    zip_path = None
    failures = []
    for apk_remote in candidates:
        try:
            found = mega_find(APK_ZIP, remote_name=apk_remote)
            log(f"APK archive found on remote '{apk_remote}' at '{found}'")
            zip_path = mega_get(found, "apk/bluesky-backup.zip", apk_remote)
            break
        except RuntimeError as e:
            failures.append(f"{apk_remote}: {e}")
            log(f"APK not found on '{apk_remote}'; trying next configured remote")
    if not zip_path:
        die(f"Could not find APK archive '{requested_name}' on any configured Mega remote ({names}). " + " | ".join(failures[-3:]))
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
    ["images_percent", "30", "Share of posts that are images (only the ratio to videos_percent matters)"],
    ["videos_percent", "70", "Share of posts that are videos"],
    ["posts_per_account", "5", "Posts per account per run (the workflow input max_videos overrides this when not 0)"],
    ["profile_setup", "FALSE", "TRUE = apply one ProfileSetup row to each account and update its name, bio, avatar and cover"],
    ["updateusername", "FALSE", "TRUE = change the Bluesky handle to ProfileSetup.username; FALSE = leave the current handle unchanged"],
    ["biolink", "TRUE", "TRUE = add/update Credentials.bio_link as a titled Bluesky profile link; FALSE = remove the link managed by this workflow"],
    ["LINK_PERCENTAGE", "0", "Percentage of posts that include the account link from Credentials (bio_link/profile_link/website/link/url) in their caption (0-100)"],
    ["AUTO_CAPTIONS_ENABLED", "TRUE", "Generate a caption from the Description tab for each image/video post (TRUE/FALSE)"],
    ["hashtags_source", "credentials", "Hashtags to append: credentials (each account's Credentials.hashtags), postplan (PostPlan.hashtags), both, or none"],
    ["HASHTAG_POST_PERCENTAGE", "100", "Percentage of posts that include hashtags (0 = no hashtags, 100 = every post)"],
    ["upload_folder", "postmedia", "Mega folder to read media files from (exact folder; no recursive or whole-drive search)"],
    ["move_folder", "postmedia_posted", "Mega folder to move successfully posted media into"],
]


def kind_of(name):
    n = (name or "").lower()
    return "image" if n.endswith(IMAGE_EXT) else "video" if n.endswith(VIDEO_EXT) else ""


def _int(v, default):
    try:
        return max(0, int(float(str(v).strip().rstrip("%"))))
    except (ValueError, TypeError):
        return default


def load_settings():
    import gspread
    b = book()
    try:
        ws = retry(b.worksheet, SETTINGS_TAB)
    except gspread.WorksheetNotFound:
        ws = retry(b.add_worksheet, SETTINGS_TAB, 20, 3)
        retry(ws.update, range_name="A1", values=[["Setting", "Value", "Notes"]] + DEFAULT_SETTINGS)
        log("created the Settings tab with default values")
    values = retry(ws.get_all_values)
    present = {canon(r[0]) for r in values[1:] if r and r[0].strip()}
    missing_defaults = [row for row in DEFAULT_SETTINGS if canon(row[0]) not in present]
    if missing_defaults:
        retry(ws.append_rows, missing_defaults, value_input_option="RAW")
        log("added missing Settings rows:", [row[0] for row in missing_defaults])
        values = retry(ws.get_all_values)
    raw = {canon(r[0]): (r[1] if len(r) > 1 else "") for r in values[1:] if r and r[0].strip()}
    return {"images_percent": _int(raw.get("images_percent"), 30),
            "videos_percent": _int(raw.get("videos_percent"), 70),
            "posts_per_account": _int(raw.get("posts_per_account"), 5),
            "LINK_PERCENTAGE": min(100, _int(raw.get("link_percentage"), 0)),
            "AUTO_CAPTIONS_ENABLED": str(raw.get("auto_captions_enabled", "true")).strip().lower() in ("1", "true", "yes", "on"),
            "hashtags_source": str(raw.get("hashtags_source", "credentials")).strip().lower() or "credentials",
            "HASHTAG_POST_PERCENTAGE": min(100, _int(raw.get("hashtag_post_percentage"), 100)),
            "upload_folder": str(raw.get("upload_folder", "postmedia")).strip().strip("/") or "postmedia",
            "move_folder": str(raw.get("move_folder", "postmedia_posted")).strip().strip("/") or "postmedia_posted",
            "profile_setup": str(raw.get("profile_setup", "false")).strip().lower() in ("1", "true", "yes", "on"),
            "updateusername": str(raw.get("updateusername", "false")).strip().lower() in ("1", "true", "yes", "on"),
            "biolink": str(raw.get("biolink", "true")).strip().lower() in ("1", "true", "yes", "on")}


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


def _cell(vals, i, c):
    if not c:
        return ""
    r = vals[i]
    return (r[c - 1] if c - 1 < len(r) else "").strip()


def is_open(status):
    s = canon(status)
    # A confirmed missing file is terminal until its filename/media is corrected.
    if s in ("not_found", "notfound"):
        return False
    return s in ("", "pending", "new", "todo", "ready", "not_posted_retry") or (os.environ.get("RETRY_FAILED") == "true" and s == "failed")



CAPTION_HISTORY_TAB = "CaptionHistory"
CAPTION_HISTORY_LIMIT = 10000
CAPTION_SIMILARITY = 0.82
CAPTION_LINK_MARKER = re.compile(r"(?i)\[(?:your\s+)?link\]|\{(?:your\s+)?link\}")


# Caption readability helpers adapted from the user's shorten.py.
_CAPTION_EMOJI = r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]"
_CAPTION_ONE_EMOJI = (
    r"[\U0001F000-\U0001F3FA\U0001F400-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]"
    r"[\U0001F3FB-\U0001F3FF\uFE0F]*"
    r"(?:\u200D.[\U0001F3FB-\U0001F3FF\uFE0F]*)*"
)
_CAPTION_EMOJI_LIST = re.compile(
    rf":\s*(?={_CAPTION_EMOJI})(.+?)(?=\s*[.!?]|\s+so\s+(?:send|message|come|join)\b|$)[.!?]?",
    re.DOTALL,
)


def _caption_fix_grammar(text):
    """Normalize HTML/fancy Unicode and repair recurring grammar/punctuation issues."""
    text = unicodedata.normalize("NFKC", html.unescape(text or ""))
    text = re.sub(r"(?<!\.)\.\.(?!\.)", "...", text)
    text = re.sub(r"\s+(\.\.\.)", r"\1", text)
    text = re.sub(r"(?i)\bwith dirty mind\b", "with a dirty mind", text)
    # Split this recurring run-on opener into two complete sentences.
    text = re.sub(r"(?i)\b(addiction)\s+(I[’']m)\b", r"\1. \2", text)
    text = re.sub(r"(?i)\bsex ?tape\b", "SEX TAPE", text)
    text = re.sub(r"(?i)\bvip\b(?!\w)", "VIP", text)
    text = re.sub(r"\bi\b", "I", text)
    text = re.sub(r"(?i)\bim\b", "I’m", text)
    text = re.sub(r"(?i)\blets be\b", "let’s be", text)
    text = re.sub(r"(?<![,.!?])\s+but (?=I\b)", ", but ", text)
    text = re.sub(r"(?<![.!?])\s+so (?=(?:send|message|come|join)\b)", ". So ", text, flags=re.I)
    text = re.sub(r"\b(send me a message) and\b", r"\1, and", text, flags=re.I)
    text = re.sub(r"(SEX TAPE)\s+(?=I[’']m\b)", r"\1!\n", text)
    text = re.sub(r"(let’s be\s+friends)(?![.!?])", r"\1!", text, flags=re.I)
    text = re.sub(r"(?<=[a-z,])[ \t]*\n[ \t]*(?=[a-z&])", " ", text)
    return text


def _caption_format_emoji_lists(text):
    def repl(match):
        items = " ".join(match.group(1).split())
        items = re.sub(rf"\s*({_CAPTION_ONE_EMOJI})\s*", r"\n\1 ", items)
        items = re.sub(rf"\s*\n({_CAPTION_ONE_EMOJI}) (?=&|and\b)", r" \1 ", items)
        return ":\n" + items.strip() + ".\n"
    return _CAPTION_EMOJI_LIST.sub(repl, text)


def _caption_readable(text):
    """Repair grammar and split run-ons while keeping emoji-led list items readable."""
    text = _caption_format_emoji_lists(_caption_fix_grammar(text))
    text = text.replace(r"\r", " ").replace(r"\n", " ").replace(r"\N", " ")
    lines = []
    for raw in text.splitlines():
        raw = re.sub(r"\s+", " ", raw).strip()
        if not raw:
            if lines and lines[-1] != "":
                lines.append("")
            continue
        if re.match(_CAPTION_ONE_EMOJI, raw):
            lines.append(raw)
            continue
        parts = re.split(r"(?<=[.!?…])\s+|(?<=" + _CAPTION_EMOJI + r")(?!"+_CAPTION_EMOJI+r")\s*(?=\S)", raw)
        for part in parts:
            part = part.strip()
            if part and any(ch.isalnum() for ch in part):
                lines.append(part)
    return "\n".join(lines).strip()


def _caption_clean(s):
    return re.sub(r"\s+", " ", _caption_readable(s).replace("\n", " ")).strip()

def _caption_sentences(text):
    return [s for s in re.split(r"(?<=[.!?])\s+", _caption_clean(text)) if s]


def _caption_short_sentence(description, max_chars=110):
    """Choose one concise source sentence; never turn a description into a paragraph."""
    clean = _caption_clean(description)
    sentences = _caption_sentences(clean)
    good = [x.strip() for x in sentences if len(x.strip()) >= 25]
    sentence = random.choice(good or sentences or [clean])
    sentence = sentence.strip(" \t\r\n")
    if len(sentence) > max_chars:
        sentence = sentence[:max_chars].rsplit(" ", 1)[0]
    sentence = sentence.strip(" ,;:-")
    if sentence and sentence[-1] not in ".!?…":
        sentence += "."
    return sentence


def _caption_split(description):
    text = _caption_clean(description)
    parts = re.split(r"(?<=[.!?;])\s+|\s+[—–-]\s+|\s*,\s+", text)
    return [p.strip(" .,!?:;—–-") for p in parts if p.strip(" .,!?:;—–-")]


def _caption_variations(description, limit=None):
    """Generate varied captions from the whole description, preserving its meaning/content."""
    text = _caption_clean(description)
    parts = _caption_split(text)
    if not text:
        return []
    candidates = []
    seen = set()

    def add(value):
        value = _caption_clean(value).strip(" ,;:-")
        key = _caption_normalize(value)
        if value and key and key not in seen:
            seen.add(key)
            candidates.append(value)

    replacements = [
        (r"\bI am\b", "I'm"), (r"\bI’m\b", "I'm"),
        (r"\bdo not\b", "don't"), (r"\bdon't\b", "do not"),
        (r"\bwant to\b", "wanna"), (r"\bwanna\b", "want to"),
        (r"\bcome and\b", "come &"), (r"\band\b", "&"),
        (r"\bvery\b", "really"), (r"\breally\b", "very"),
        (r"\benjoy\b", "love"), (r"\blove\b", "enjoy"),
        (r"\bmessage me\b", "DM me"), (r"\bDM me\b", "message me"),
        (r"\bfeel free to\b", "you can"), (r"\byou can\b", "feel free to"),
        (r"\bhello\b", "hey"), (r"\bhey\b", "hello"),
        (r"\bchat\b", "talk"), (r"\btalk\b", "chat"),
        (r"\bsometimes\b", "at times"), (r"\bat times\b", "sometimes"),
    ]

    add(text)
    bases = candidates[:]
    for base in bases:
        for pattern, replacement in replacements:
            if re.search(pattern, base, re.I):
                add(re.sub(pattern, replacement, base, count=1, flags=re.I))
                if limit is not None and len(candidates) >= limit:
                    break
        if limit is not None and len(candidates) >= limit:
            break

    for base in bases:
        add(base.rstrip(".!") + " ✨")
        add(base.rstrip(".!") + " 💖")
        add(base.rstrip(".!") + " 😉")
        if limit is not None and len(candidates) >= limit:
            break
    random.shuffle(candidates)
    return candidates if limit is None else candidates[:limit]

def _caption_cta_styles(sentence, url):
    """Produce distinct readable CTA+link styles; deduplication is checked on the full post."""
    sentence = _caption_complete_cta(sentence, url)
    if not CAPTION_LINK_MARKER.search(sentence):
        sentence = sentence.rstrip("!.?") + ": [link]"
    head = CAPTION_LINK_MARKER.sub("", sentence).strip(" :.!—–-→")
    filled = CAPTION_LINK_MARKER.sub(lambda _: url, sentence)
    styles = [filled]
    if head:
        variants = [
            head, head.rstrip("!.?") + "!", head.rstrip("!.?") + ".",
            " " .join(head.split()), "Please " + head[0].lower() + head[1:] if head else head,
            "If you're curious, " + head[0].lower() + head[1:] if head else head,
            "When you're ready, " + head[0].lower() + head[1:] if head else head,
        ]
        for h in variants:
            h = h.strip()
            if not h:
                continue
            styles.extend([
                f"{h}: {url}", f"{h} → {url}", f"{h} —\n{url}",
                f"{url} ← {h}", f"{h} 💌 {url}", f"{h} ✨ {url}",
            ])
        clauses = head.split(", ")
        if len(clauses) > 1:
            reverse = ", ".join(clauses[::-1])
            styles.extend([f"{reverse}: {url}", f"{reverse} → {url}"])
    return list(dict.fromkeys(styles))

def _caption_complete_cta(text, url=""):
    """Turn common CTA fragments into a grammatical, actionable line without adding personal claims."""
    text = _caption_clean(text)
    if not text:
        return ""
    text = re.sub(r"(?i)^\s*so\s+(send|message|come|join)\b", r"So, \1", text)
    text = re.sub(r"(?i)\bmessage me\b", "send me a message", text)
    text = re.sub(r"(?i)\bwanna find out more\b", "Want to find out more", text)
    text = text[0].upper() + text[1:] if text else text
    if not re.search(r"[.!?…]$", text):
        text += "!"
    return text


def _caption_options(desc, ctas, url):
    if ctas:
        choices = [(desc, _caption_complete_cta(c, url)) for c in ctas]
    else:
        parts = _caption_sentences(desc)
        if len(parts) < 2:
            default_cta = "Want to know more? Take a look here: [link]" if url else "Want to chat? Send me a message."
            return [(desc, _caption_complete_cta(default_cta, url))]
        choices = [(" ".join(parts[:i] + parts[i + 1:]), _caption_complete_cta(parts[i], url))
                   for i in reversed(range(len(parts)))]
    styled = [(body, _caption_cta_styles(cta, url)) for body, cta in choices]
    return [(body, styles[i]) for i in range(max(len(s) for _, s in styled))
            for body, styles in styled if i < len(styles)]


def _caption_normalize(s):
    s = (s or "").lower()
    s = re.sub(r"https?://\S+", "<url>", s)
    s = re.sub(r"[^\w<>\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _caption_body(caption):
    """Compare the entire caption, not just the first paragraph; ignore link and hashtags."""
    caption = caption or ""
    caption = re.sub(r"https?://\S+|share\.google/\S+", " ", caption, flags=re.I)
    caption = re.sub(r"(?<!\w)#\w+", " ", caption)
    return re.sub(r"\s+", " ", caption).strip()

def _caption_too_similar(candidate, existing, threshold=CAPTION_SIMILARITY):
    normalized = _caption_normalize(_caption_body(candidate))
    for old in existing:
        other = _caption_normalize(_caption_body(old))
        if normalized == other or difflib.SequenceMatcher(None, normalized, other).ratio() >= threshold:
            return True
    return False


def _caption_history_sheet():
    """Get/create shared history sheet; this persists across ephemeral GitHub runners."""
    import gspread
    try:
        return retry(book().worksheet, CAPTION_HISTORY_TAB)
    except gspread.WorksheetNotFound:
        history = retry(book().add_worksheet, CAPTION_HISTORY_TAB, 1000, 5)
        retry(history.update, range_name="A1", values=[["caption", "source_description", "username", "state", "created_at"]])
        log("created CaptionHistory tab for cross-run duplicate prevention")
        return history


def _caption_history(ws=None):
    """Read recent saved/reserved captions; runner SQLite is ephemeral, so history lives in Sheets."""
    history = ws or _caption_history_sheet()
    last = history.row_count
    if last <= 1:
        return history, []
    first = max(2, last - CAPTION_HISTORY_LIMIT + 1)
    values = retry(history.get, f"A{first}:E{last}")
    captions = [r[0].strip() for r in values if r and r[0].strip()]
    return history, captions


def _caption_mark_links(text, enabled=True):
    """Flask Caption Studio behavior: replace pasted URLs/domains with the workflow link marker."""
    if not enabled:
        return text
    pattern = r"(?<![@\w.-])(https?://|www\.)?((?:[\w-]+\.)+[A-Za-z]{2,})(?::\d+)?(?:[/?#]\S*)?"

    def swap(match):
        value = match.group().rstrip(".,!?;:)")
        tail = match.group()[len(value):]
        if not match.group(1) and not (value.rsplit(".", 1)[-1].islower() or value.rsplit(".", 1)[-1].isupper()):
            return match.group()
        return "[link]" + tail
    return re.sub(pattern, swap, text)


def description_caption(account, url_override=""):
    """Port of the Flask Caption Studio's extractive descriptions + CTA rules, without paid AI."""
    import gspread
    try:
        ws = retry(book().worksheet, "Description")
    except gspread.WorksheetNotFound:
        return {"caption": "", "cta": "", "source": ""}
    rows = retry(ws.get_all_values)
    if not rows:
        return {"caption": "", "cta": "", "source": ""}
    headers = [canon(x) for x in rows[0]]
    col = next((headers.index(x) for x in ("description", "caption", "text", "template") if x in headers), 0)
    entries = []
    for row in rows[1:]:
        if len(row) <= col or not row[col].strip():
            continue
        # A Description cell may wrap one sentence across multiple spreadsheet
        # lines (for example: "Welcome to your new addiction I'm" on one line
        # and "the freak you dream about..." on the next). Joining the cell
        # before sentence selection prevents publishing that dangling fragment.
        cell_text = _caption_clean(row[col])
        cell_text = _caption_mark_links(
            cell_text, bool(url_override or os.environ.get("BSKY_LINK", ""))
        )
        if not cell_text:
            continue
        body, ctas = [], []
        for sentence in _caption_sentences(cell_text):
            is_cta = CAPTION_LINK_MARKER.search(sentence) or sentence.rstrip().endswith(":")
            (ctas if is_cta else body).append(sentence)
        if body:
            entries.append({"caption": " ".join(body), "ctas": ctas})
        elif ctas and entries:
            entries[-1]["ctas"].extend(ctas)
        elif ctas:
            entries.append({"caption": "", "ctas": ctas})
    entries = [e for e in entries if e["caption"] or e["ctas"]]
    if not entries:
        return {"caption": "", "cta": "", "source": ""}

    username = (os.environ.get("BSKY_USER", "") or account.get("username") or "").strip().lstrip("@")
    name = pick(account, "full_name", "fullname", "display_name", "displayname", "name") or username
    name = name.strip().strip('"').strip("'")
    url = (url_override or os.environ.get("BSKY_LINK", "")).strip()
    if url and not re.match(r"^https?://", url, re.I):
        url = "https://" + url

    def personalize(text):
        text = re.sub(r"(?i)\[(?:your\s+)?name\]|\{(?:your\s+)?name\}", name, text)
        text = re.sub(r"(?i)\[(?:your\s+)?full\s*name\]|\{(?:your\s+)?full\s*name\}", name, text)
        if name:
            intro = r'(?i)(\bmy\s+name\s+is\s+["“]?)[\w.-]{1,40}(["”]?)'
            text = re.sub(intro, lambda m: m.group(1) + name + m.group(2), text)
        if username:
            text = re.sub(r"(?i)(?:https?://(?:www\.)?bsky\.app/profile/)?@?[a-z0-9][a-z0-9.-]*\.bsky\.social", "@" + username, text)
            text = re.sub(r"(?<![\w.+-])@[\w.-]+", "@" + username, text)
            text = re.sub(r"(?i)\[(?:your\s+)?username\]|\{(?:your\s+)?username\}", "@" + username, text)
        return text

    entries = [{"caption": personalize(e["caption"]), "ctas": [personalize(c) for c in e["ctas"]]}
               for e in entries]
    try:
        history, used = _caption_history(ws)
    except Exception as e:
        log(f"CaptionHistory read failed; duplicate check limited to this run: {e}")
        history, used = None, []
    substantial = [e for e in entries if len(_caption_clean(e.get("caption", ""))) >= 55]
    preferred = substantial or entries
    random.shuffle(preferred)
    entries = preferred + [e for e in entries if e not in preferred]

    for entry in entries:
        desc, ctas = entry["caption"], entry["ctas"]
        if not desc:
            continue
        body = _caption_short_sentence(desc, 170)
        cta = _caption_complete_cta(ctas[0], url) if ctas else ""
        for candidate in _caption_variations(body):
            caption = CAPTION_LINK_MARKER.sub(lambda _: url, candidate) if url else candidate
            full = caption + (" " + cta if cta else "") + (" " + url if url else "")
            if not _caption_too_similar(full, used):
                return {"caption": caption.strip(), "cta": cta.strip(), "source": desc}

    fallback = random.choice(entries)
    desc = fallback.get("caption", "").strip()
    body = _caption_short_sentence(desc, 170)
    ctas = fallback.get("ctas", [])
    cta = _caption_complete_cta(ctas[0], url) if ctas else ""
    caption = CAPTION_LINK_MARKER.sub(lambda _: url, body) if url else body
    log("caption uniqueness fallback: using one short source sentence in the fixed layout")
    return {"caption": caption, "cta": cta, "source": desc}


def reserve_caption(item):
    caption = (item.get("caption") or "").strip()
    cta = (item.get("cta") or "").strip()
    full = caption if not cta else caption + "\n\n" + cta
    if not full:
        return
    try:
        history = _caption_history_sheet()
        retry(history.append_row, [full, item.get("caption_source", ""), os.environ.get("BSKY_USER", ""),
                                   "claimed", time.strftime("%Y-%m-%d %H:%M:%S")], value_input_option="RAW")
    except Exception as e:
        log(f"CaptionHistory reserve failed: {e}")



def claim(kind):
    user = os.environ.get("BSKY_USER", "")
    mark = f"claimed|{user}|{os.environ.get('RUN_TOKEN') or os.getpid()}"
    for _ in range(8):
        ws, vals, col = _plan()
        posted_names = {posixpath.basename(_cell(vals, j, col["file_name"]).strip().strip("/")).lower()
                        for j in range(1, len(vals)) if norm_status(_cell(vals, j, col["status"])) == "posted"}
        cands = [i for i in range(1, len(vals))
                 if kind_of(_cell(vals, i, col["file_name"])) == kind
                 and is_open(_cell(vals, i, col["status"]))
                 and posixpath.basename(_cell(vals, i, col["file_name"]).strip().strip("/")).lower() not in posted_names]
        if not cands:
            return None
        i = random.choice(cands[:10])
        row = i + 1
        if not is_open(retry(ws.cell, row, col["status"]).value or ""):
            continue
        retry(ws.update_cell, row, col["status"], mark)
        time.sleep(3 + random.random() * 2)
        if (retry(ws.cell, row, col["status"]).value or "").strip() == mark:
            account_link = os.environ.get("BSKY_LINK", "").strip()
            plan_link = _cell(vals, i, col.get("link_url") or col.get("link") or col.get("url"))
            account = my_row(accounts()[2]) or {}
            cfg = load_settings()
            generated = description_caption(account, account_link or plan_link) if cfg.get("AUTO_CAPTIONS_ENABLED") else {"caption": "", "cta": "", "source": ""}
            caption = generated.get("caption", "") or _cell(vals, i, col.get("caption"))
            cta = generated.get("cta", "")
            plan_tags = _cell(vals, i, col.get("hashtags"))
            account_tags = pick(account, "hashtags", "tags", "tag")
            tag_source = cfg.get("hashtags_source", "credentials")
            if tag_source == "postplan":
                selected_tags = plan_tags
            elif tag_source == "both":
                selected_tags = " ".join(x for x in (account_tags, plan_tags) if x)
            elif tag_source == "none":
                selected_tags = ""
            else:
                selected_tags = account_tags
            item = {"row": row, "kind": kind, "file_name": _cell(vals, i, col["file_name"]),
                    "caption": caption, "cta": cta, "caption_source": generated.get("source", ""),
                    "hashtags": selected_tags, "hashtags_source": tag_source,
                    "link_url": account_link or plan_link,
                    "mega_account": _cell(vals, i, col.get("mega_account") or col.get("mega_remote") or col.get("remote"))}
            if generated.get("caption"):
                reserve_caption(item)
            return item
    return None


def set_status(row, status):
    ws, _, col = _plan()
    retry(ws.update_cell, row, col["status"], status)


def counts():
    _, vals, col = _plan()
    out = {"image": 0, "video": 0}
    for i in range(1, len(vals)):
        k = kind_of(_cell(vals, i, col["file_name"]))
        if k and is_open(_cell(vals, i, col["status"])):
            out[k] += 1
    return out


def post_download(item):
    for old in glob.glob("media/*"):
        os.remove(old)
    name = posixpath.basename(item["file_name"].strip().strip("/"))
    media_remote = choose_media_remote(item)
    src = item["mega_path"]
    return mega_get(src, os.path.join("media", "src_" + name), media_remote)


def post_move_done(item):
    name = posixpath.basename(item["file_name"].strip().strip("/"))
    cfg = load_settings()
    src = item.get("mega_path") or f"{cfg['upload_folder']}/{name}"
    move_folder = item.get("move_folder") or cfg["move_folder"]
    r = rclone("moveto", rp(src, item.get("mega_remote")), rp(f"{move_folder}/{name}", item.get("mega_remote")), timeout=300)
    log(f"moved on Mega: {src} -> {move_folder}/{name}" if r.returncode == 0
        else "WARNING: could not move the file on Mega (status is already 'posted'): " + tail(r, 200))


def cmd_plan(_):
    print(load_settings())
    print(counts())


# ============================================================ profile (AT Protocol, no UI)
UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"
MAX_BLOB = 950_000
PROFILE_TAB = "ProfileSetup"
PROFILE_HEADERS = ["full_name", "username", "bio_description", "avatar_file", "cover_file", "mega_account", "status", "assigned_to", "assigned_aliases", "og_post_uri", "og_post_cid", "profile_pronouns", "profile_link_uri", "profile_link_url", "profile_link_title"]


def http(method, url, body=None, headers=None, raw=False):
    h = {"User-Agent": UA, **(headers or {})}
    data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode() if body is not None else None
    if body is not None and not isinstance(body, (bytes, bytearray)):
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


def shrink(img, square=True):
    mime = "image/jpeg" if img[:3] == b"\xff\xd8\xff" else "image/png" if img[:8] == b"\x89PNG\r\n\x1a\n" else None
    if mime and len(img) <= MAX_BLOB:
        return img, mime
    try:
        from PIL import Image
    except ImportError:
        raise RuntimeError("avatar/cover too large or unsupported and Pillow is not installed")
    im = Image.open(io.BytesIO(img)).convert("RGB")
    if square:
        side = min(im.size)
        l, t = (im.width - side) // 2, (im.height - side) // 2
        im = im.crop((l, t, l + side, t + side))
    for size, q in ((1500, 90), (1200, 85), (1000, 80), (800, 75), (640, 70), (512, 65), (400, 60)):
        out = io.BytesIO()
        if square:
            dims = (min(size, im.width),) * 2
        else:
            scale = min(1.0, size / max(im.size))
            dims = (max(1, int(im.width * scale)), max(1, int(im.height * scale)))
        im.resize(dims).save(out, "JPEG", quality=q)
        if out.tell() <= MAX_BLOB:
            return out.getvalue(), "image/jpeg"
    raise RuntimeError("could not shrink profile image under 1 MB")


def profile_sheet():
    import gspread
    b = book()
    try:
        ws = retry(b.worksheet, PROFILE_TAB)
    except gspread.WorksheetNotFound:
        ws = retry(b.add_worksheet, PROFILE_TAB, 100, len(PROFILE_HEADERS))
        seed_profiles = [
            PROFILE_HEADERS,
            ["40kbaby", "bayb40k", "40kbabby! Welcome to titty Wonderland where all your titty dreams come true. Send a request for your own personal video; don't be shy.", "avatars/bayb40k_avatar.jpg", "covers/bayb40k_cover.jpg", "willa82_487@cosas.lat", "", ""],
            ["Teanna James", "theonlymrsperfect", "Welcome to my world of soft touches, slow tease, and quiet luxury. I'm Teanna James—your favorite escape in silk. Feminine, sensual, and just the right kind of spoiled. Think long glances, whispered secrets, and my wishlist will help my late-night fantasies. Soft moans, lace lingerie, and the art of the tease. I give luxury girlfriend vibes with a wild little edge, just for you. Subscribe for daily exclusive content, messages for extras, custom videos and voice notes, real-time life vlogs added each week, and pay-per-view live attractions. I don't rush the fantasy; I make you feel it. Let's make this our little secret. Xo, Teanna James. Wishlist:", "avatars/theonlymrsperfect_avatar.jpg", "covers/theonlymrsperfect_cover.jpg", "willa82_487@cosas.lat", "", ""],
        ]
        retry(ws.update, range_name="A1", values=seed_profiles)
        log("created ProfileSetup tab and seeded the two provided profiles")
    vals = retry(ws.get_all_values)
    hdr = [canon(x) for x in (vals[0] if vals else [])]
    for col in PROFILE_HEADERS:
        if canon(col) not in hdr:
            ws.update_cell(1, len(hdr) + 1, col)
            hdr.append(canon(col))
    rows = []
    for n, cells in enumerate(vals[1:], 2):
        d = {h: v.strip() for h, v in zip(hdr, cells) if h}
        d["_row"] = n
        if d.get("username") or d.get("full_name"):
            rows.append(d)
    return ws, hdr, rows


def select_profile(profile_rows, account_user):
    """Find this account's permanently reserved profile, or one genuinely unclaimed row."""
    user = account_key(account_user)
    def owners(row):
        values = [row.get("assigned_to", "")]
        values.extend(re.split(r"[|,;]", row.get("assigned_aliases", "")))
        return {account_key(value) for value in values if account_key(value)}

    assigned = [r for r in profile_rows if user in owners(r)]
    if len(assigned) > 1:
        rows = [r["_row"] for r in assigned]
        raise RuntimeError(f"account '{account_user}' owns multiple ProfileSetup rows {rows}; refusing ambiguous profile data")
    if assigned:
        return assigned[0]

    # Never take a row already owned by another account, regardless of its status label.
    exact = [r for r in profile_rows if account_key(r.get("username")) == user
             and not r.get("assigned_to") and not r.get("status")]
    if len(exact) > 1:
        rows = [r["_row"] for r in exact]
        raise RuntimeError(f"multiple unclaimed exact-match ProfileSetup rows for '{account_user}': {rows}")
    if exact:
        return exact[0]

    return next((r for r in profile_rows if not r.get("status") and not r.get("assigned_to")), None)


def mark_profile_row(profile_ws, profile_hdr, profile, account_user, status, aliases=None):
    """Persist ownership and lifecycle state together in one Sheets batch request."""
    import gspread
    row = profile["_row"]
    owner_col = profile_hdr.index("assigned_to") + 1
    status_col = profile_hdr.index("status") + 1
    updates = [
        {"range": gspread.utils.rowcol_to_a1(row, owner_col), "values": [[norm_user(account_user)]]},
        {"range": gspread.utils.rowcol_to_a1(row, status_col), "values": [[status]]},
    ]
    known_aliases = [x.strip() for x in re.split(r"[|,;]", profile.get("assigned_aliases", "")) if x.strip()]
    for alias in aliases or []:
        if alias and account_key(alias) != account_key(account_user) and all(account_key(alias) != account_key(x) for x in known_aliases):
            known_aliases.append(norm_user(alias))
    if "assigned_aliases" in profile_hdr:
        alias_col = profile_hdr.index("assigned_aliases") + 1
        updates.append({"range": gspread.utils.rowcol_to_a1(row, alias_col), "values": [[" | ".join(known_aliases)]]})
    retry(profile_ws.batch_update, updates, value_input_option="RAW")
    profile["assigned_to"] = norm_user(account_user)
    profile["assigned_aliases"] = " | ".join(known_aliases)
    profile["status"] = status


def short_profile_bio(raw, limit=256):
    text = re.sub(r"\s+", " ", html.unescape(raw or "")).strip()
    if len(text) <= limit:
        return text
    out = ""
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        candidate = (out + " " + sentence).strip()
        if len(candidate) > limit:
            break
        out = candidate
    if out:
        return out
    out = ""
    for word in text.split():
        candidate = (out + " " + word).strip()
        if len(candidate) > limit:
            break
        out = candidate
    return out.rstrip(" ,;:-") + ("." if out and out[-1] not in ".!?" else "")


def upload_profile_image(file_path, remote_hint, pds, auth, label):
    if not file_path:
        return None
    if file_path.lower().startswith(("http://", "https://")):
        img = http("GET", file_path, raw=True)
    else:
        setup_rclone()
        with tempfile.TemporaryDirectory() as td:
            remotes = media_remotes()
            hint_remote = remote_hint if remote_hint in remotes else ""
            if remote_hint and not hint_remote:
                # ProfileSetup mega_account may be the Mega login email stored in
                # a remote's rclone config; resolve it to the actual remote name.
                for block in re.finditer(r"(?ms)^\[(.+?)\]\s*\n(.*?)(?=^\[|\Z)", read_text(RCLONE_CONF)):
                    remote_name, body = block.group(1), block.group(2)
                    remote_user = re.search(r"(?im)^\s*user\s*=\s*(.*?)\s*$", body)
                    if remote_name in remotes and remote_user and remote_user.group(1).strip().lower() == remote_hint.lower():
                        hint_remote = remote_name
                        break
            if hint_remote:
                remotes = [hint_remote] + [x for x in remotes if x != hint_remote]
            last = None
            for rem in remotes:
                try:
                    path = mega_find(file_path, os.environ.get("MEGA_AVATAR_DIR", ""), rem)
                    img = open(mega_get(path, os.path.join(td, os.path.basename(file_path)), rem), "rb").read()
                    break
                except Exception as e:
                    last = e
            else:
                raise RuntimeError(f"could not locate profile image '{file_path}' on media remotes: {last}")
    img, mime = shrink(img, square=(label == "avatar"))
    up = http("POST", f"{pds}/xrpc/com.atproto.repo.uploadBlob", img, headers={**auth, "Content-Type": mime})
    log(f"{label} uploaded ({len(img)} bytes)")
    return up["blob"]


def profile_handle(base, pds, auth):
    stem = re.sub(r"[^a-z0-9-]", "", norm_user(base).split(".bsky.social")[0]).strip("-") or "profile"
    stem = stem[:18].strip("-")
    candidates = [stem + ".bsky.social"]
    candidates += [f"{stem}{i}.bsky.social" for i in range(2, 100)]
    candidates += [f"{stem}{letter}.bsky.social" for letter in "abcdefghijklmnopqrstuvwxyz"]
    for candidate in candidates:
        try:
            http("POST", f"{pds}/xrpc/com.atproto.identity.updateHandle", {"handle": candidate}, headers=auth)
            log("handle changed to " + candidate)
            return candidate
        except RuntimeError as e:
            msg = str(e).lower()
            if any(x in msg for x in ("taken", "not available", "unavailable", "invalid handle")):
                continue
            if "400" in msg:
                continue
            raise
    raise RuntimeError(f"no available handle found based on '{stem}'")


def _og_caption(bio, limit=80):
    """Create a compact, readable post caption from the profile description."""
    source = re.sub(r"https?://\S+|www\.\S+", " ", html.unescape(bio or ""), flags=re.I)
    source = re.sub(r"[@#][\w.-]+", " ", source)
    source = re.sub(r"[^\w\s'’-]", " ", source, flags=re.UNICODE)
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'’-]*", source)
    if not words:
        return "A little more about me"
    # Keep the post intentionally short; do not copy a long bio into the post.
    caption = " ".join(words[:6]).strip()
    return caption[:limit].rstrip()


def _og_hashtags(account, limit=180):
    raw = pick(account, "hashtags", "tags", "tag")
    tags = re.findall(r"(?<!\S)#[\w]+", raw, flags=re.UNICODE)
    if not tags:
        tags = ["#" + x.lstrip("#") for x in re.findall(r"[\w]+", raw, flags=re.UNICODE)]
    out = []
    for tag in tags:
        if tag not in out and len(" ".join(out + [tag])) <= limit:
            out.append(tag)
    return " ".join(out)


def _bluesky_hashtag_facets(text):
    """Build AT Protocol hashtag facets using UTF-8 byte offsets."""
    facets = []
    for match in re.finditer(r"(?<![\w])#([\w]+)", text, flags=re.UNICODE):
        tag = match.group(1)
        start = len(text[:match.start()].encode("utf-8"))
        end = start + len(match.group(0).encode("utf-8"))
        facets.append({
            "$type": "app.bsky.richtext.facet",
            "index": {"byteStart": start, "byteEnd": end},
            "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": tag}],
        })
    return facets


def publish_and_pin_og_card(profile_ws, profile_hdr, profile, account, did, pds, auth, verified_profile):
    """Publish an avatar-thumbnail external card, pin that exact post, and verify both."""
    link = pick(account, "bio_link", "website", "link").strip()
    if not link:
        raise RuntimeError("Credentials.bio_link is empty; cannot create the requested OG card")
    if not re.match(r"^https?://", link, re.I):
        link = "https://" + link
    parsed = urllib.parse.urlparse(link)
    if not parsed.netloc:
        raise RuntimeError(f"Credentials.bio_link is not a valid URL: {link}")
    avatar = verified_profile.get("avatar")
    if not avatar:
        raise RuntimeError("OG card requires the account avatar, but the verified profile has no avatar blob")
    bio = pick(profile, "bio_description")
    card_description = short_profile_bio(bio, 180) or "A little glimpse into my world."
    caption = _og_caption(bio)
    hashtags = _og_hashtags(account)
    post_text = caption + ("\n\n" + hashtags if hashtags else "")
    post_facets = _bluesky_hashtag_facets(post_text)
    if len(post_text) > 300:
        raise RuntimeError("OG card post text exceeds Bluesky's 300-character limit")

    uri_col = profile_hdr.index("og_post_uri") + 1
    cid_col = profile_hdr.index("og_post_cid") + 1
    post_uri = (profile.get("og_post_uri") or "").strip()
    post_cid = (profile.get("og_post_cid") or "").strip()

    # Reuse a post already created for this ProfileSetup row, so a pin retry
    # never creates a second post after a successful publish.
    if post_uri:
        post_rkey = post_uri.rstrip("/").rsplit("/", 1)[-1]
        post_q = urllib.parse.urlencode({"repo": did, "collection": "app.bsky.feed.post", "rkey": post_rkey})
        existing = http("GET", f"{pds}/xrpc/com.atproto.repo.getRecord?{post_q}", headers=auth)
        existing_record = existing.get("value") or {}
        post_cid = existing.get("cid") or post_cid
        if not post_cid:
            raise RuntimeError("saved OG post URI exists but its CID could not be recovered")
        saved_embed = (existing_record.get("embed") or {}).get("external") or {}
        if saved_embed.get("uri") != link or saved_embed.get("thumb") != avatar:
            raise RuntimeError("saved OG-card post does not match this profile's link/avatar; refusing to pin it")
        # Repair older saved posts that have visible #words but no clickable facets.
        if existing_record.get("text") == post_text and existing_record.get("facets") != post_facets:
            existing_record["facets"] = post_facets
            repair = {"repo": did, "collection": "app.bsky.feed.post", "rkey": post_rkey,
                      "record": existing_record}
            if existing.get("cid"):
                repair["swapRecord"] = existing["cid"]
            http("POST", f"{pds}/xrpc/com.atproto.repo.putRecord", repair, headers=auth)
            existing = http("GET", f"{pds}/xrpc/com.atproto.repo.getRecord?{post_q}", headers=auth)
            existing_record = existing.get("value") or {}
            if existing_record.get("facets") != post_facets:
                raise RuntimeError("saved OG-card hashtag facets could not be repaired")
            post_cid = existing.get("cid") or post_cid
            retry(profile_ws.update_cell, profile["_row"], cid_col, post_cid)
            profile["og_post_cid"] = post_cid
            log("repaired clickable hashtag facets on the existing OG-card post")
        log(f"reusing previously published OG-card post {post_uri}")
    else:
        record = {
            "$type": "app.bsky.feed.post",
            "text": post_text,
            "facets": post_facets,
            "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
            "embed": {
                "$type": "app.bsky.embed.external",
                "external": {
                    "uri": link,
                    "title": (pick(profile, "full_name") or account.get("username") or "My profile")[:200],
                    "description": card_description,
                    "thumb": avatar,
                },
            },
        }
        created = http("POST", f"{pds}/xrpc/com.atproto.repo.createRecord",
                       {"repo": did, "collection": "app.bsky.feed.post", "record": record}, headers=auth)
        post_uri, post_cid = created.get("uri", ""), created.get("cid", "")
        if not post_uri or not post_cid:
            raise RuntimeError("Bluesky did not return both URI and CID after publishing the OG card")
        # Persist the URI immediately. If pinning or a later step fails, retry
        # will pin this same post instead of publishing a duplicate.
        retry(profile_ws.update_cell, profile["_row"], uri_col, post_uri)
        retry(profile_ws.update_cell, profile["_row"], cid_col, post_cid)
        profile["og_post_uri"], profile["og_post_cid"] = post_uri, post_cid
        post_rkey = post_uri.rstrip("/").rsplit("/", 1)[-1]
        post_q = urllib.parse.urlencode({"repo": did, "collection": "app.bsky.feed.post", "rkey": post_rkey})
        existing = http("GET", f"{pds}/xrpc/com.atproto.repo.getRecord?{post_q}", headers=auth)
        if existing.get("cid") != post_cid:
            raise RuntimeError("OG-card post was created but its record could not be verified")
        saved_post = existing.get("value") or {}
        saved_embed = (saved_post.get("embed") or {}).get("external") or {}
        if saved_embed.get("uri") != link or saved_embed.get("thumb") != avatar:
            raise RuntimeError("OG-card post verification failed: destination URL or avatar thumbnail mismatch")
        log(f"published OG-card post {post_uri}")

    # Pin the exact post by updating the actor profile's pinnedPost strong ref.
    profile_q = urllib.parse.urlencode({"repo": did, "collection": "app.bsky.actor.profile", "rkey": "self"})
    current = http("GET", f"{pds}/xrpc/com.atproto.repo.getRecord?{profile_q}", headers=auth)
    actor_record, swap = current["value"], current.get("cid")
    actor_record.setdefault("$type", "app.bsky.actor.profile")
    actor_record["pinnedPost"] = {"uri": post_uri, "cid": post_cid}
    put = {"repo": did, "collection": "app.bsky.actor.profile", "rkey": "self", "record": actor_record}
    if swap:
        put["swapRecord"] = swap
    http("POST", f"{pds}/xrpc/com.atproto.repo.putRecord", put, headers=auth)
    check = http("GET", f"{pds}/xrpc/com.atproto.repo.getRecord?{profile_q}", headers=auth)["value"]
    pinned = check.get("pinnedPost") or {}
    if pinned.get("uri") != post_uri or pinned.get("cid") != post_cid:
        raise RuntimeError("OG-card post was published, but pin verification failed")
    log(f"verified pinned OG-card post {post_uri}")
    return post_uri



def _profile_link_title(description, limit=30):
    """Create a short, actionable link-pill title from the ProfileSetup description."""
    source = re.sub(r"\s+", " ", html.unescape(description or "")).strip().lower()
    choices = [
        (("wishlist", "wish list"), "View My Wishlist"),
        (("custom video", "custom videos"), "Get Custom Videos"),
        (("exclusive", "vip", "premium"), "Unlock Exclusive Content"),
        (("video", "videos", "vlog", "clips", "watch"), "Watch My Videos"),
        (("photo", "photos", "picture", "gallery"), "See My Photos"),
        (("subscribe", "subscription"), "Subscribe for More"),
        (("message", "chat", "voice note"), "Let's Connect"),
        (("follow", "updates"), "Follow Along"),
    ]
    for keywords, title in choices:
        if any(word in source for word in keywords):
            return title[:limit]
    match = re.search(r"\b(check out|explore|discover|visit|see|watch|join|unlock|access|get)\s+(?:my\s+)?([a-z0-9][a-z0-9 '&-]{2,45})", source)
    if match:
        phrase = (match.group(1) + " " + match.group(2)).strip(" .,!?:;-")
        words = phrase.split()
        while len(phrase) > limit and len(words) > 1:
            words.pop()
            phrase = " ".join(words)
        return phrase[:limit].title()
    return "Explore More"


def _profile_link_url(raw):
    value = (raw or "").strip()
    if not value:
        return ""
    if not re.match(r"^[a-z][a-z0-9+.-]*://", value, re.I):
        value = "https://" + value
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise RuntimeError("Credentials.bio_link must be a valid HTTPS URL")
    return value


def sync_profile_link_record(profile_record, did, pds, auth, profile, account, enabled):
    """Create/update/remove this workflow's titled app.bsky.actor.link record."""
    raw_url = pick(account, "bio_link", "profile_link", "website", "link", "url")
    url = _profile_link_url(raw_url) if enabled and raw_url else ""
    title = _profile_link_title(pick(profile, "bio_description"))
    refs = list(profile_record.get("links") or [])
    tracked_uri = (profile.get("profile_link_uri") or "").strip()
    managed = None
    candidates = [tracked_uri] if tracked_uri else [r.get("uri", "") for r in refs]
    for uri in candidates:
        if not uri:
            continue
        rkey = uri.rstrip("/").rsplit("/", 1)[-1]
        query = urllib.parse.urlencode({"repo": did, "collection": "app.bsky.actor.link", "rkey": rkey})
        try:
            found = http("GET", f"{pds}/xrpc/com.atproto.repo.getRecord?{query}", headers=auth)
            value = found.get("value") or {}
            if tracked_uri or (url and value.get("url") == url):
                managed = {"uri": found.get("uri", uri), "cid": found.get("cid", ""), "value": value}
                break
        except RuntimeError as e:
            log(f"profile link record {uri} could not be read; " + str(e)[:180])

    if not enabled or not url:
        removed_uri = tracked_uri
        if removed_uri:
            refs = [r for r in refs if r.get("uri") != removed_uri]
            profile_record["links"] = refs
        return {"uri": "", "url": "", "title": "", "removed_uri": removed_uri}

    now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    if managed:
        link_record = dict(managed["value"])
        changed = link_record.get("url") != url or link_record.get("title") != title
        link_record.update({"$type": "app.bsky.actor.link", "url": url, "title": title})
        if not link_record.get("createdAt"):
            link_record["createdAt"] = now
        if changed:
            put = {"repo": did, "collection": "app.bsky.actor.link",
                   "rkey": managed["uri"].rstrip("/").rsplit("/", 1)[-1],
                   "record": link_record}
            if managed.get("cid"):
                put["swapRecord"] = managed["cid"]
            saved = http("POST", f"{pds}/xrpc/com.atproto.repo.putRecord", put, headers=auth)
            managed = {"uri": saved.get("uri", managed["uri"]), "cid": saved.get("cid", ""), "value": link_record}
        link_ref = {"uri": managed["uri"], "cid": managed.get("cid", "")}
        refs = [r for r in refs if r.get("uri") != managed["uri"]]
    else:
        # A tracked record may have been deleted remotely; remove its stale ref
        # before attaching the replacement so the profile never points to both.
        if tracked_uri:
            refs = [r for r in refs if r.get("uri") != tracked_uri]
        link_record = {"$type": "app.bsky.actor.link", "url": url, "title": title, "createdAt": now}
        saved = http("POST", f"{pds}/xrpc/com.atproto.repo.createRecord",
                     {"repo": did, "collection": "app.bsky.actor.link", "record": link_record}, headers=auth)
        if not saved.get("uri") or not saved.get("cid"):
            raise RuntimeError("Bluesky did not return a URI and CID for the profile link")
        link_ref = {"uri": saved["uri"], "cid": saved["cid"]}
    refs.append(link_ref)
    profile_record["links"] = refs
    return {"uri": link_ref["uri"], "url": url, "title": title, "removed_uri": ""}


def save_profile_link_tracking(profile_ws, profile_hdr, profile, link_state):
    """Persist the workflow-managed profile link identity after API verification."""
    import gspread
    fields = {
        "profile_link_uri": link_state.get("uri", ""),
        "profile_link_url": link_state.get("url", ""),
        "profile_link_title": link_state.get("title", ""),
        "profile_pronouns": "she/her",
    }
    updates = []
    for key, value in fields.items():
        if key in profile_hdr:
            updates.append({"range": gspread.utils.rowcol_to_a1(profile["_row"], profile_hdr.index(key) + 1),
                            "values": [[value]]})
        profile[key] = value
    if updates:
        retry(profile_ws.batch_update, updates, value_input_option="RAW")


def set_profile():
    cfg = load_settings()
    if not cfg.get("profile_setup", False):
        return "skipped - Settings.profile_setup is FALSE", "", ""
    creds_ws, creds_hdr, creds_rows = accounts()
    account = my_row(creds_rows)
    if not account:
        return "failed - Credentials row not found", "", ""
    if "profile_status" not in creds_hdr:
        creds_ws.update_cell(1, len(creds_hdr) + 1, "profile_status")
        creds_hdr.append("profile_status")
    profile_ws, profile_hdr, profile_rows = profile_sheet()
    profile = select_profile(profile_rows, account["username"])
    if not profile:
        return "failed - no unassigned ProfileSetup row", "", ""
    # ProfileSetup is the durable source of truth if the prior job saved the
    # Bluesky profile but its GitHub artifact/writeback was interrupted.
    raw_bio_link = pick(account, "bio_link", "profile_link", "website", "link", "url")
    expected_link = _profile_link_url(raw_bio_link) if cfg.get("biolink", True) and raw_bio_link else ""
    expected_title = _profile_link_title(pick(profile, "bio_description"))
    link_state_complete = (
        (cfg.get("biolink", True) and (
            (expected_link and
             profile.get("profile_link_url", "").strip() == expected_link and
             profile.get("profile_link_title", "").strip() == expected_title and
             bool(profile.get("profile_link_uri", "").strip())
            ) or (not expected_link and not profile.get("profile_link_uri", "").strip())
        )) or (not cfg.get("biolink", True) and not profile.get("profile_link_uri", "").strip())
    )
    profile_fields_complete = profile.get("profile_pronouns", "").strip().lower() == "she/her" and link_state_complete
    if norm_status(profile.get("status")) == "updated" and profile.get("og_post_uri") and profile_fields_complete:
        log(f"ProfileSetup row {profile['_row']} already has a completed profile, pronouns, link settings and OG card; skipping")
        return "skipped - profile, pronouns, link and OG card already updated", "updated", ""
    user, password = os.environ.get("BSKY_USER", ""), os.environ.get("BSKY_PASS") or account["password"]
    name, bio = pick(profile, "full_name"), short_profile_bio(pick(profile, "bio_description"))
    avatar, cover, remote_hint = pick(profile, "avatar_file"), pick(profile, "cover_file"), pick(profile, "mega_account")
    # Handle changes are controlled independently by Settings.updateusername.
    # When enabled, use the requested handle from the matching ProfileSetup row.
    desired = norm_user(pick(profile, "username")) if cfg.get("updateusername", False) else ""
    log(f"Settings.updateusername={cfg.get('updateusername', False)}; handle update {'enabled' if desired else 'disabled'}")
    if not (name or bio or avatar or cover or desired):
        return "skipped - ProfileSetup row has no data", "", ""
    # Claim the row before any network/API/image work. Retries for this account
    # always recover this exact row; another account can only take an unclaimed row.
    # Keep the original Credentials username as the stable owner even if the handle changes.
    try:
        mark_profile_row(profile_ws, profile_hdr, profile, user, "in_progress")
    except Exception as e:
        return f"failed - could not reserve ProfileSetup row {profile['_row']}: {e}", "", ""
    s = http("POST", "https://bsky.social/xrpc/com.atproto.server.createSession", {"identifier": user, "password": password})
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
    image_errors = []
    # Try each image independently so one missing file does not block the other.
    if avatar:
        try:
            av = upload_profile_image(avatar, remote_hint, pds, auth, "avatar")
            if av: record["avatar"] = av
        except Exception as e:
            image_errors.append(f"avatar: {e}")
    if cover:
        try:
            cv = upload_profile_image(cover, remote_hint, pds, auth, "cover")
            if cv: record["banner"] = cv
        except Exception as e:
            image_errors.append(f"cover: {e}")
    if name: record["displayName"] = name[:64]
    if bio: record["description"] = bio[:256]
    record["pronouns"] = "she/her"
    try:
        link_state = sync_profile_link_record(record, did, pds, auth, profile, account, cfg.get("biolink", True))
    except Exception as e:
        mark_profile_row(profile_ws, profile_hdr, profile, user, "retry")
        return f"failed - prepare profile link: {type(e).__name__}: {e}", "", ""
    body = {"repo": did, "collection": "app.bsky.actor.profile", "rkey": "self", "record": record}
    if swap: body["swapRecord"] = swap
    try:
        http("POST", f"{pds}/xrpc/com.atproto.repo.putRecord", body, headers=auth)
        # Read the profile record back from the PDS; never report success based
        # only on a successful write response.
        verify_q = urllib.parse.urlencode({"repo": did, "collection": "app.bsky.actor.profile", "rkey": "self"})
        verified = http("GET", f"{pds}/xrpc/com.atproto.repo.getRecord?{verify_q}", headers=auth)["value"]
        expected = {"displayName": (name[:64] if name else None),
                    "description": (bio[:256] if bio else None),
                    "pronouns": "she/her"}
        for field, value in expected.items():
            if value is not None and verified.get(field) != value:
                raise RuntimeError(f"profile verification mismatch for {field}")
        if avatar and not verified.get("avatar"):
            raise RuntimeError("profile verification failed: avatar blob is missing")
        if cover and not verified.get("banner"):
            raise RuntimeError("profile verification failed: cover blob is missing")
        verified_links = verified.get("links") or []
        if link_state.get("uri") and not any(x.get("uri") == link_state["uri"] for x in verified_links):
            raise RuntimeError("profile verification failed: titled profile link is not attached")
        if not link_state.get("uri") and link_state.get("removed_uri") and any(
            x.get("uri") == link_state["removed_uri"] for x in verified_links
        ):
            raise RuntimeError("profile verification failed: disabled profile link is still attached")
    except RuntimeError as e:
        mark_profile_row(profile_ws, profile_hdr, profile, user, "retry")
        return f"failed - save/verify profile: {e}", "", ""
    try:
        # Verify the standalone link record itself after attaching it to the profile.
        if link_state.get("uri"):
            link_rkey = link_state["uri"].rstrip("/").rsplit("/", 1)[-1]
            link_q = urllib.parse.urlencode({"repo": did, "collection": "app.bsky.actor.link", "rkey": link_rkey})
            saved_link = http("GET", f"{pds}/xrpc/com.atproto.repo.getRecord?{link_q}", headers=auth)
            saved_value = saved_link.get("value") or {}
            if saved_value.get("url") != link_state["url"] or saved_value.get("title") != link_state["title"]:
                raise RuntimeError("titled profile link record did not verify")
        import gspread
        tracking = {
            "profile_link_uri": link_state.get("uri", ""),
            "profile_link_url": link_state.get("url", ""),
            "profile_link_title": link_state.get("title", ""),
            "profile_pronouns": "she/her",
        }
        cells = []
        for key, value in tracking.items():
            if key in profile_hdr:
                cells.append({"range": gspread.utils.rowcol_to_a1(profile["_row"], profile_hdr.index(key) + 1), "values": [[value]]})
                profile[key] = value
        if cells:
            retry(profile_ws.batch_update, cells, value_input_option="RAW")
        # Remove the old managed link record only after the profile no longer references it.
        if link_state.get("removed_uri"):
            old_rkey = link_state["removed_uri"].rstrip("/").rsplit("/", 1)[-1]
            http("POST", f"{pds}/xrpc/com.atproto.repo.deleteRecord",
                 {"repo": did, "collection": "app.bsky.actor.link", "rkey": old_rkey}, headers=auth)
        log("verified pronouns she/her and profile link settings")
    except Exception as e:
        mark_profile_row(profile_ws, profile_hdr, profile, user, "retry")
        return f"failed - verify/save profile link: {type(e).__name__}: {e}", "", ""
    final_handle = ""
    if image_errors:
        mark_profile_row(profile_ws, profile_hdr, profile, user, "retry")
        return "failed - profile saved with image error(s): " + "; ".join(image_errors), "", ""
    current_handle = s.get("handle", "")
    # Updating a handle to the account's existing handle can be reported as "taken";
    # the old fallback then appended 2, 3, ... and unintentionally changed the username.
    if desired and account_key(desired) != account_key(current_handle):
        try:
            final_handle = profile_handle(desired, pds, auth)
        except RuntimeError as e:
            mark_profile_row(profile_ws, profile_hdr, profile, user, "retry")
            return f"failed - profile saved but handle change failed: {e}", "", ""
    # Publish and pin the profile OG card before allowing the workflow to mark
    # this profile complete. The post URI is persisted for safe pin retries.
    try:
        og_uri = publish_and_pin_og_card(profile_ws, profile_hdr, profile, account, did, pds, auth, verified)
    except Exception as e:
        mark_profile_row(profile_ws, profile_hdr, profile, user, "retry")
        # The handle may already have changed successfully before OG-card
        # publication failed. Return it so the result artifact still writes
        # the real current handle back to Credentials instead of leaving the
        # stale old username in the sheet.
        return f"failed - OG-card publish/pin: {type(e).__name__}: {e}", "", final_handle
    # Keep the ProfileSetup row in_progress until the Mega1 backup has been
    # uploaded and size-verified by cmd_finish.
    return "profile saved; OG card published and pinned: " + og_uri, "updated", final_handle


def complete_profile_row(final_handle=""):
    """Mark the reserved ProfileSetup row complete after profile/OG verification."""
    _, _, credential_rows = accounts()
    account = my_row(credential_rows)
    if not account:
        raise RuntimeError("Credentials row disappeared before profile completion")
    profile_ws, profile_hdr, profile_rows = profile_sheet()
    profile = select_profile(profile_rows, account["username"])
    if not profile:
        raise RuntimeError(f"reserved ProfileSetup row not found for {account['username']}")
    if final_handle and account_key(final_handle) != account_key(account["username"]):
        # Move the ProfileSetup ownership to the real current handle and drop
        # the stale Credentials handle from the alias list. This keeps the
        # profile row attached to the renamed account without retaining the
        # old public username as its current identity.
        aliases = [x.strip() for x in re.split(r"[|,;]", profile.get("assigned_aliases", "")) if x.strip()]
        profile["assigned_aliases"] = " | ".join(
            x for x in aliases
            if account_key(x) not in (account_key(account["username"]), account_key(final_handle))
        )
        mark_profile_row(profile_ws, profile_hdr, profile, final_handle, "updated")
    else:
        mark_profile_row(profile_ws, profile_hdr, profile, account["username"], "updated")
    log(f"ProfileSetup row {profile['_row']} marked updated for current handle {final_handle or account['username']}")


# ============================================================ finish / apply
def upload_backup():
    if not (os.path.exists(SESSION) and os.path.getsize(SESSION)):
        return "failed - backup pack"
    setup_rclone()
    name, local = backup_name(), os.path.getsize(SESSION)
    backup_remote = os.environ.get("MEGA_BACKUP_REMOTE", "mega1")
    log(f"== Mega backup storage ({backup_remote}) ==\n{rclone('about', rp('', backup_remote), timeout=120).stdout}")
    dest, last = f"{BACKUP_DIR}/{name}", ""
    for attempt in (1, 2, 3):
        log(f"upload attempt {attempt}: {local} bytes -> {dest}")
        _, last = mega_put(SESSION, dest, remote_name=backup_remote)
        listing = rclone("lsf", "--format", "sp", rp(BACKUP_DIR, backup_remote), timeout=120).stdout.splitlines()
        remote_size = next((l.split(";", 1)[0] for l in listing if l.split(";", 1)[-1] == name), "")
        log(f"size on Mega: {remote_size or '<not found>'}")
        if remote_size == str(local):
            return None
        time.sleep(attempt * 20)
    write_text(f"{SHOTS}/upload_log.txt", last)
    return "failed - mega storage full" if re.search(r"quota|storage|full|-17", last, re.I) else "failed - backup upload"


def write_result(status, profile_status=""):
    row, user = int(os.environ["BSKY_ROW"]), os.environ["BSKY_USER"]
    write_text(f"results/result-{row}.json", json.dumps(
        {"row": row, "username": user, "status": status, "device": os.environ.get("CHOICE", ""),
         "profile_status": profile_status, "final_username": os.environ.get("BSKY_FINAL_USER", "")}))
    log(f"row {row}: result '{status}' recorded")


def cmd_finish(a):
    status = read_text(f"{SHOTS}/login_status.txt")
    print(f"login status: {status or '<none>'} | reason: {read_text(SHOTS + '/login_reason.txt', '<none>')}")
    if a.mode == "restore":
        if os.environ.get("BACKUP_EXISTS") == "false":
            log("no session archive was downloaded from the configured backup remote; leaving the Credentials status unchanged")
            return
        if not status:
            return log("session archive was downloaded, but emulator restore/login verification produced no status; leaving this row unchanged")
        return write_result(status)
    if a.mode == "profile":
        # Profile updates use the authenticated AT Protocol API and do not depend
        # on an Android app-private session archive. A missing/expired Mega
        # archive must never prevent display name, bio, avatar, cover, handle,
        # or OG-card work from running.
        try:
            profile_result, profile_mark, final_handle = set_profile()
        except Exception as e:
            profile_result, profile_mark, final_handle = f"failed - {type(e).__name__}: {e}", "", ""
        write_text(f"{SHOTS}/profile_status.txt", profile_result)
        log("profile-only: " + profile_result)
        if final_handle:
            env_set("BSKY_FINAL_USER", final_handle)
            log("FINAL_BSKY_USERNAME=" + final_handle)
        if profile_mark == "updated":
            # set_profile verifies the profile record, OG-card record, and pin
            # before returning updated. Complete the ProfileSetup reservation
            # here; re-uploading a stale Android archive is neither required nor
            # a valid proof of the API profile update.
            try:
                complete_profile_row(final_handle)
            except Exception as e:
                profile_mark = ""
                log(f"profile was updated, but ProfileSetup completion failed: {e}")
        else:
            log("profile was not marked updated; inspect profile_status.txt for the exact failed/skipped step")
        return write_result("logged in", profile_mark)
    final = status or "failed - emulator error"
    profile_mark = ""
    if status == "logged in":
        if os.environ.get("SKIP_PROFILE_SETUP", "").strip().lower() in ("1", "true", "yes"):
            p, profile_mark = "skipped - profile setup is handled by the profile-only workflow", ""
        else:
            try:
                p, profile_mark, final_handle = set_profile()
                if final_handle:
                    env_set("BSKY_FINAL_USER", final_handle)
            except Exception as e:
                p, profile_mark = f"failed - {type(e).__name__}: {e}", ""
        write_text(f"{SHOTS}/profile_status.txt", p)
        log("profile: " + p)
        backup_error = upload_backup()
        if backup_error:
            final = backup_error
            if profile_mark == "updated":
                profile_mark = ""
                log("profile changes verified, but login workflow did not verify the Mega1 session backup; ProfileSetup remains retryable")
        else:
            final = final or "logged in"
            if profile_mark == "updated":
                try:
                    complete_profile_row(final_handle)
                except Exception as e:
                    profile_mark = ""
                    log(f"profile updated and session backup verified, but ProfileSetup completion failed: {e}")
        if final_handle:
            log("FINAL_BSKY_USERNAME=" + final_handle)
    log("final status for row: " + final)
    write_result(final, profile_mark)


def cmd_apply(a):
    import gspread
    os.makedirs(a.dir, exist_ok=True)
    files = sorted(glob.glob(os.path.join(a.dir, "**", "result-*.json"), recursive=True))
    if not files:
        return log("no result files - nothing to write")
    ws, hdr, rows = accounts()
    if "profile_status" not in hdr:
        ws.update_cell(1, len(hdr) + 1, "profile_status")
        hdr.append("profile_status")
        for account in rows:
            account.setdefault("profile_status", "")
        log("added profile_status tracking column to Credentials")
    by_row, cells = {r["_row"]: r for r in rows}, []
    for p in files:
        res = json.load(open(p, encoding="utf-8"))
        r = by_row.get(res["row"])
        if not r or r["username"] != res["username"]:
            log(f"skip {p}: row {res['row']} no longer matches the sheet")
            continue
        for k in ("status", "device", "profile_status"):
            v = (res.get(k) or "").strip()
            if v and v != r[k]:
                cells.append({"range": gspread.utils.rowcol_to_a1(res["row"], hdr.index(k) + 1), "values": [[v]]})
        final_user = (res.get("final_username") or "").strip()
        if final_user and final_user != r["username"] and "username" in hdr:
            cells.append({"range": gspread.utils.rowcol_to_a1(res["row"], hdr.index("username") + 1), "values": [[final_user]]})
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
    x.add_argument("--mode", default="pending", choices=["pending", "loggedin", "profile"])
    x.add_argument("--limit", type=lambda v: int(v) if str(v).strip().isdigit() else 0, default=0)
    x.add_argument("--group-size", type=int, default=5)
    x.add_argument("--include-blocked", action="store_true")
    x = s.add_parser("groups"); x.set_defaults(f=cmd_groups)
    x.add_argument("--mode", default="pending", choices=["pending", "loggedin"])
    x.add_argument("--limit", type=lambda v: int(v) if str(v).strip().isdigit() else 0, default=0)
    x.add_argument("--group-size", type=int, default=3)
    x.add_argument("--include-blocked", action="store_true")
    x = s.add_parser("row"); x.set_defaults(f=cmd_row)
    x.add_argument("row", type=int); x.add_argument("--restore", action="store_true")
    x = s.add_parser("row-env"); x.set_defaults(f=cmd_row_env)
    x.add_argument("row", type=int)
    x.add_argument("--restore", action="store_true"); x.add_argument("--out", required=True)
    x = s.add_parser("fetch"); x.set_defaults(f=cmd_fetch); x.add_argument("--session", action="store_true"); x.add_argument("--session-only", action="store_true")
    s.add_parser("plan").set_defaults(f=cmd_plan)
    s.add_parser("patch-avd").set_defaults(f=cmd_patch_avd)
    x = s.add_parser("finish"); x.set_defaults(f=cmd_finish); x.add_argument("mode", choices=["login", "restore", "profile"])
    x = s.add_parser("apply"); x.set_defaults(f=cmd_apply); x.add_argument("dir", nargs="?", default="results")
    a = p.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
