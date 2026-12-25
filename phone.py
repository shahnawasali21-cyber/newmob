#!/usr/bin/env python3
"""Emulator-side (adb) part of the Bluesky workflows. Replaces all the old .sh files.

  phone.py login     fresh emulator: install Bluesky -> spoof device -> log in -> save session to session/
  phone.py restore   fresh emulator: install -> spoof -> restore saved session -> check login (password
                     re-login if it was signed out) -> post from PostPlan -> save the refreshed session to Mega

Env (set by `ops.py row`): BSKY_USER, BSKY_PASS, DEVICE_*, SCREEN_*.  Also: POST_VIDEOS, MAX_VIDEOS, SAVE_SESSION.
Never prints the password.
"""
import base64, glob, hashlib, html, json, os, posixpath, random, re, shutil, subprocess, sys, time
import xml.etree.ElementTree as ET

import ops

PKG = "xyz.blueskyweb.app"
OUT = "screenshots"
USER, PASS = os.environ.get("BSKY_USER", ""), os.environ.get("BSKY_PASS", "")
os.makedirs(OUT, exist_ok=True)


def refresh_account():
    """Re-read the account for the current sheet row. The batch runner switches accounts inside one
    emulator, so module globals cannot be fixed at import time."""
    global USER, PASS
    USER = os.environ.get("BSKY_USER", "")
    PASS = os.environ.get("BSKY_PASS", "")
    return USER


def sess():
    """This account's session archive: one file per sheet row in batch mode."""
    return os.environ.get("SESSION_FILE") or ops.SESSION


def log(*a):
    line = f"[{time.strftime('%H:%M:%S')}] " + " ".join(str(x) for x in a)
    print(line, flush=True)
    with open(f"{OUT}/phone_log.txt", "a", encoding="utf-8") as f:
        f.write(line + "\n")


# ============================================================ adb basics
def adb_rc(*args, timeout=60, binary=False):
    """(returncode, stdout, stderr). Timeouts return rc 124 without a traceback (it would print the command)."""
    try:
        r = subprocess.run(["adb", *args], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, b"" if binary else "", ""
    if binary:
        return r.returncode, r.stdout, r.stderr
    return r.returncode, r.stdout.decode("utf-8", "replace").replace("\r", ""), r.stderr.decode("utf-8", "replace").replace("\r", "")


def adb(*args, timeout=60, binary=False):
    return adb_rc(*args, timeout=timeout, binary=binary)[1]


def wait_ready(boot_timeout=420):
    n = 0
    while adb("get-state").strip() != "device":
        n += 1
        if n > 150:
            log("device never came back:", adb("devices"))
            return False
        if n % 30 == 0:
            log(f"still not online after {n * 2}s, restarting adb server")
            adb("kill-server"); adb("start-server")
        time.sleep(2)
    t0 = time.time()
    while adb("shell", "getprop", "sys.boot_completed").strip() != "1":
        if time.time() - t0 > boot_timeout:
            log("boot_completed never reached 1")
            return False
        time.sleep(2)
    for _ in range(90):
        if any(l.startswith("package:") for l in adb("shell", "pm", "list", "packages").splitlines()):
            return True
        time.sleep(1)
    log("package manager never answered")
    return False


def root():
    adb("root")
    time.sleep(3)


def shot(name):
    with open(f"{OUT}/{name}.png", "wb") as f:
        f.write(adb("exec-out", "screencap", "-p", timeout=60, binary=True))


def home_shot(name):
    e = os.environ
    w, h = int(e["SCREEN_W"]), int(e["SCREEN_H"])
    adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
    adb("shell", "input", "keyevent", "82")
    adb("shell", "input", "keyevent", "KEYCODE_HOME")
    time.sleep(3)
    adb("shell", "input", "swipe", str(w // 2), str(h * 92 // 100), str(w // 2), str(h * 25 // 100), "300")
    time.sleep(4)
    shot(name)


# ============================================================ UI helpers
_dumps = 0


def dump(save=None):
    """uiautomator dump -> ElementTree root (or None). Saved copies have the password blanked out."""
    for _ in range(3):
        adb("shell", "uiautomator", "dump", "/sdcard/ui.xml", timeout=40)
        x = adb("exec-out", "cat", "/sdcard/ui.xml", timeout=20)
        if "<hierarchy" in x:
            x = x[x.index("<hierarchy"):]
            try:
                root_ = ET.fromstring(x)
            except ET.ParseError:
                time.sleep(1)
                continue
            if save:
                with open(f"{OUT}/{save}.xml", "w", encoding="utf-8") as f:
                    f.write(x.replace(PASS, "***") if PASS else x)
            return root_
        time.sleep(1)
    return None


def snap(name):
    shot(name)
    return dump(name)


F3, FT = ("text", "content-desc", "resource-id"), ("text", "content-desc")


def find(root_, pat, fields=F3):
    """Matching nodes of a dump root (or of a list of nodes)."""
    if root_ is None:
        return []
    rx = re.compile(pat, re.I)
    nodes = root_.iter("node") if hasattr(root_, "iter") else root_
    return [n for n in nodes if any(rx.search(n.get(f) or "") for f in fields)]


def best(lst):
    """Clickable node first, else the first one, else None. NOTE: an XML node without children is falsy,
    so always test the result with `is not None`, never with `if node:`."""
    return next((n for n in lst if n.get("clickable") == "true"), lst[0] if lst else None)


def center(n):
    x1, y1, x2, y2 = map(int, re.findall(r"\d+", n.get("bounds") or "0 0 0 0"))
    return (x1 + x2) // 2, (y1 + y2) // 2


def tap(n):
    x, y = center(n)
    adb("shell", "input", "tap", str(x), str(y))


def type_text(value):
    """Type login credentials using Android's input command; escape its special text tokens."""
    value = str(value)
    # adb shell input text interprets %s as a space; escape literal percent first.
    value = value.replace("%", "%25").replace(" ", "%s")
    adb("shell", "input", "text", value, timeout=30)


def ensure_unicode_ime():
    """Install and activate ADBKeyboard, accounting for Android 16 IME list format."""
    apk = os.path.join(os.getcwd(), "ADBKeyboard.apk")
    ime_id = "com.android.adbkeyboard/.AdbIME"
    package = "com.android.adbkeyboard"
    if not os.path.isfile(apk):
        raise RuntimeError("ADBKeyboard.apk missing; workflow must download it before emulator launch")
    adb("shell", "pm", "uninstall", package, timeout=60)
    rc, out, err = adb_rc("install", "-r", "-t", apk, timeout=180)
    if rc != 0 or "Success" not in out:
        raise RuntimeError("ADBKeyboard install failed: " + (err or out)[-500:])
    # Android 16 ADBKeyboard v2.5-dev may appear as '/0/com.android.adbkeyboard'
    # in the full IME list, while the short list omits it.
    short_list = full_list = ""
    for _ in range(30):
        short_list = adb("shell", "ime", "list", "-s", timeout=30)
        full_list = adb("shell", "ime", "list", "-a", timeout=30)
        if ime_id in short_list or package in full_list:
            break
        time.sleep(1)
    else:
        services = adb("shell", "dumpsys", "package", package, timeout=30)
        raise RuntimeError("ADBKeyboard absent from IME registry. short="
                           + short_list[-400:] + "; full=" + full_list[-600:]
                           + "; services=" + services[-1200:])
    rc, out, err = adb_rc("shell", "ime", "enable", ime_id, timeout=30)
    if rc != 0:
        raise RuntimeError("ADBKeyboard enable failed: " + (err or out)[-600:]
                           + "; ime list -a=" + full_list[-600:])
    rc, out, err = adb_rc("shell", "ime", "set", ime_id, timeout=30)
    if rc != 0:
        raise RuntimeError("ADBKeyboard set failed: " + (err or out)[-600:]
                           + "; ime list -a=" + full_list[-600:])
    selected = adb("shell", "settings", "get", "secure", "default_input_method").strip()
    if selected != ime_id:
        raise RuntimeError("ADBKeyboard selection verification failed; default_input_method="
                           + selected + "; expected=" + ime_id)
    log("ADBKeyboard registered, enabled and selected")


def paste_text_unicode(text):
    """Inject full UTF-8 caption with the keyboard's base64 broadcast, not adb input text."""
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    rc, out, err = adb_rc("shell", "am", "broadcast", "-a", "ADB_INPUT_B64", "--es", "msg", encoded, timeout=60)
    if rc != 0 or "Broadcast completed" not in out:
        raise RuntimeError("Unicode caption paste failed: " + (err or out)[-300:])
    log(f"Unicode caption paste sent ({len(text)} chars, {len(text.encode('utf-8'))} UTF-8 bytes)")


def verify_composer_caption(expected, link_url=""):
    """Read the actual EditText inside the open composer and fail safely on mismatch."""
    root_ = dump(save="caption_verify")
    nodes = [n for n in composer_nodes(root_) if "composerTextInput" in (n.get("resource-id") or "")]
    if not nodes:
        shot("caption_verify_missing_field")
        raise RuntimeError("Composer EditText not found inside composePostView; UI dump saved")
    actual = nodes[0].get("text") or ""
    exact = actual == expected
    expected_link_text = re.sub(r"^https?://", "", link_url, flags=re.I)
    link_ok = not expected_link_text or expected_link_text in actual
    emoji_expected = any(ord(ch) > 0xFFFF for ch in expected)
    emoji_ok = not emoji_expected or any(ord(ch) > 0xFFFF for ch in actual)
    log(f"composer readback: exact={exact}, full_link={link_ok}, emoji_present={emoji_ok}, chars={len(actual)}, field={actual[:60]!r}")
    if not exact or not link_ok or not emoji_ok:
        shot("caption_verify_mismatch")
        raise RuntimeError("Composer text differs from generated caption; refusing to post (caption_verify.xml and screenshot saved)")
    return actual


def tap_xy(x, y):
    adb("shell", "input", "tap", str(int(x)), str(int(y)))


def set_geo():
    """Fake GPS fix (GEO_LAT / GEO_LON, default Toronto). Bluesky's Age Assurance wall guesses the region from the
    runner's IP (often Texas); its 'update location via GPS' link then uses this fix instead."""
    lat, lon = os.environ.get("GEO_LAT", "43.6532"), os.environ.get("GEO_LON", "-79.3832")
    for p in ("ACCESS_FINE_LOCATION", "ACCESS_COARSE_LOCATION"):
        adb("shell", "pm", "grant", PKG, f"android.permission.{p}")
    adb("shell", "settings", "put", "secure", "location_mode", "3")
    rc, out, err = adb_rc("emu", "geo", "fix", lon, lat)
    log(f"GPS fix set to lat {lat}, lon {lon}" if rc == 0 else f"WARNING: could not set GPS fix: {(err or out)[-120:]}")


def launch():
    adb("shell", "monkey", "-p", PKG, "-c", "android.intent.category.LAUNCHER", "1")


def is_edit(n):
    return (n.get("class") or "").endswith("EditText")


def keyboard_shown():
    out = adb("shell", "dumpsys", "input_method", timeout=30)
    return "mInputShown=true" in out or "mIsInputViewShown=true" in out


def wait_for(pat, timeout=30, fields=F3):
    end = time.time() + timeout
    while time.time() < end:
        r = dump()
        hits = find(r, pat, fields)
        if hits:
            return hits
        for n in find(r, r"permission_allow_(foreground_button|all_button)|^Allow$|^While using the app$"):
            tap(n); time.sleep(1)
            break
        time.sleep(1.5)
    return []


def list_buttons(r):
    seen = [f"desc={n.get('content-desc')!r} text={n.get('text')!r} id={n.get('resource-id')!r}"
            for n in (r.iter("node") if r is not None else [])
            if n.get("clickable") == "true" and (n.get("content-desc") or n.get("text") or n.get("resource-id"))]
    log("clickable elements on screen:\n    " + "\n    ".join(seen[:40]))


# ============================================================ install + spoof
def install_app():
    if not wait_ready():
        raise RuntimeError("emulator not ready")
    log("Android SDK", adb("shell", "getprop", "ro.build.version.sdk").strip(),
        "| ABIs", adb("shell", "getprop", "ro.product.cpu.abilist").strip())
    apks = sorted(glob.glob("apk/bluesky/**/*.apk", recursive=True))
    if not apks:
        raise RuntimeError("no .apk found in apk/bluesky (is the zip layout what you expect?)")
    d = os.path.dirname(apks[0])
    apks = sorted(glob.glob(d + "/*.apk"))
    log(f"installing {len(apks)} apk file(s) from {d}")
    cmd = ["install", "-r", "-g", apks[0]] if len(apks) == 1 else ["install-multiple", "-r", "-g", *apks]
    rc, out, err = adb_rc(*cmd, timeout=600)
    if rc != 0 or "Success" not in out:
        raise RuntimeError("adb install failed: " + (err or out)[-300:])
    if PKG not in adb("shell", "pm", "list", "packages"):
        raise RuntimeError("Bluesky not installed")
    log("Bluesky installed")
    time.sleep(10)
    home_shot("bluesky_installed_icon")


def spoof_device():
    e = os.environ
    market, model, brand, manuf = e["DEVICE_MARKET"], e["DEVICE_MODEL"], e["DEVICE_BRAND"], e["DEVICE_MANUF"]
    build, pname, code = e["DEVICE_BUILD"], e["DEVICE_PNAME"], e["DEVICE_CODE"]
    fp = f"{brand}/{pname}/{code}:13/TP1A.220624.014/{build}:user/release-keys"
    q = lambda s: re.sub(r"([\\|&])", r"\\\1", s.replace("'", ""))      # safe inside sed 's|..|..|'
    P = r"ro\.product\.([a-z_]+\.)?"
    subs = [(P + "model", model), (P + "brand", brand), (P + "manufacturer", manuf), (P + "name", pname),
            (P + "device", code), (P + "marketname", market), (r"ro\.build\.display\.id", build),
            (r"ro\.build\.fingerprint", fp), (r"ro\.build\.description", f"{pname}-user 13 TP1A.220624.014 {build} release-keys")]
    sed = " ".join(f"-e 's|^({k})=.*|\\1={q(v)}|'" for k, v in subs)
    script = (
        "for f in $(find /system /system_ext /product /vendor /odm -maxdepth 3 -type f -name build.prop 2>/dev/null); do\n"
        f"  sed -i -E {sed} \"$f\"\n"
        "done\n"
        f"grep -q '^ro\\.product\\.marketname=' /system/build.prop || echo 'ro.product.marketname={q(market)}' >> /system/build.prop\n")
    log(f"spoofing: {market} / {model} / {brand} / {manuf} / build {build}")
    root()
    adb("disable-verity")
    adb("reboot")
    if not wait_ready():
        raise RuntimeError("emulator did not come back after disable-verity")
    root()
    rc, _, err = adb_rc("remount")
    if rc != 0:
        raise RuntimeError("adb remount failed: " + err[-200:])
    with open("/tmp/patch.sh", "w") as f:
        f.write(script)
    adb("push", "/tmp/patch.sh", "/data/local/tmp/patch.sh")
    adb("shell", "sh", "/data/local/tmp/patch.sh")
    adb("reboot")
    if not wait_ready():
        raise RuntimeError("emulator did not come back after patching build.prop")
    got = adb("shell", "getprop", "ro.product.model").strip()
    if got != model:
        raise RuntimeError(f"model is '{got}', expected '{model}'")
    log("spoof OK:", got, adb("shell", "getprop", "ro.product.brand").strip(), adb("shell", "getprop", "ro.build.display.id").strip())
    adb("shell", "wm", "size", f"{e['SCREEN_W']}x{e['SCREEN_H']}")
    adb("shell", "wm", "density", e["SCREEN_DPI"])
    if PKG not in adb("shell", "pm", "list", "packages"):
        raise RuntimeError("Bluesky missing after spoof")
    home_shot("bluesky_after_spoof")


def reset_app():
    """Log the previous account out completely before the next one runs.

    Uninstalling removes the app's private data (session tokens, account cache, notification state),
    its granted permissions and its external files. Media pushed for the last post is deleted too, so
    nothing from account A can be read by account B in the same emulator.
    """
    log(f"== clearing all traces of {PKG} ==")
    adb("shell", "am", "force-stop", PKG, timeout=60)
    adb_rc("uninstall", PKG, timeout=180)
    adb("shell", "rm", "-rf",
        f"/data/data/{PKG}", f"/data/user/0/{PKG}", f"/data/user_de/0/{PKG}",
        f"/sdcard/Android/data/{PKG}", f"/sdcard/Android/media/{PKG}", f"/sdcard/Android/obb/{PKG}",
        "/data/local/tmp/session.tar", "/data/local/tmp/patch.sh", timeout=180)
    adb("shell", "rm", "-rf", "/sdcard/Movies/post.mp4", "/sdcard/Pictures/post.jpg",
        "/sdcard/Download/post.mp4", "/sdcard/Download/post.jpg", timeout=120)
    adb("shell", "sync")
    if PKG in adb("shell", "pm", "list", "packages", timeout=60):
        raise RuntimeError("Bluesky is still installed after the reset")
    log("app data, permissions, external files and pushed media cleared")


def spoof_if_needed():
    """Apply the account's own device profile, but skip the two reboots when it is already running."""
    e = os.environ
    current = adb("shell", "getprop", "ro.product.model").strip()
    if current == e["DEVICE_MODEL"]:
        adb("shell", "wm", "size", f"{e['SCREEN_W']}x{e['SCREEN_H']}")
        adb("shell", "wm", "density", e["SCREEN_DPI"])
        log(f"device profile already matches ({current}); screen set to {e['SCREEN_W']}x{e['SCREEN_H']}")
        return
    spoof_device()


# ============================================================ session pack / restore
def session_pack(out, min_size=2048):
    """Only the app's private data (the logged-in session), a few MB instead of the whole emulator."""
    root()
    if not wait_ready():
        raise RuntimeError("emulator not ready for session backup")
    adb("shell", "am", "force-stop", PKG)
    adb("shell", "sync")
    if not adb("shell", f"ls /data/data/{PKG}").strip():
        raise RuntimeError(f"/data/data/{PKG} not readable (is adb root working?)")
    tar = adb("exec-out", f"tar -cf - -C /data/data --exclude={PKG}/cache --exclude={PKG}/code_cache {PKG}",
              timeout=600, binary=True)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    subprocess.run(["zstd", "-q", "-3", "-f", "-o", out], input=tar, check=True)
    size = os.path.getsize(out)
    log(f"session archive: {size} bytes ({out})")
    if size < min_size:
        os.remove(out)
        raise RuntimeError("session archive is empty/too small")


def session_restore():
    root()
    if not wait_ready():
        raise RuntimeError("emulator not ready after adb root")
    adb("shell", "am", "force-stop", PKG)
    uid = adb("shell", "stat", "-c", "%u", f"/data/data/{PKG}").strip()
    if not uid.isdigit():
        raise RuntimeError("cannot read the app uid")
    tar = subprocess.run(["zstd", "-dc", sess()], capture_output=True, check=True).stdout
    with open("/tmp/session.tar", "wb") as f:
        f.write(tar)
    adb("push", "/tmp/session.tar", "/data/local/tmp/session.tar", timeout=300)
    rc, _, err = adb_rc("shell", f"rm -rf /data/data/{PKG}/* && tar -xf /data/local/tmp/session.tar -C /data/data "
                                 f"&& rm -f /data/local/tmp/session.tar", timeout=300)
    if rc != 0:
        raise RuntimeError("extracting the session failed: " + err[-200:])
    adb("shell", f"chown -R {uid}:{uid} /data/data/{PKG} && restorecon -R /data/data/{PKG}")
    adb("shell", "sync")
    log(f"session restored into /data/data/{PKG} (uid {uid})")


def session_save_back():
    """Bluesky rotates tokens, so put the refreshed session back on Mega for the next run."""
    name = os.environ.get("BACKUP_NAME")
    if not (name and shutil.which("rclone")):
        return
    try:
        session_pack("session/new-session.tar.zst", min_size=50000)
    except Exception as e:
        return log(f"WARNING: new session archive not usable ({e}) - Mega backup left unchanged")
    ops.mega_put(sess(), f"{ops.BACKUP_DIR}/{name}.prev", remote_name=os.environ.get("MEGA_BACKUP_REMOTE", "mega1"))
    ok, out = ops.mega_put("session/new-session.tar.zst", f"{ops.BACKUP_DIR}/{name}", retries=5, remote_name=os.environ.get("MEGA_BACKUP_REMOTE", "mega1"))
    log(f"session saved back to Mega as '{name}' (old one kept as .prev)" if ok else "WARNING: could not save the session back to Mega: " + out[-200:])


# ============================================================ login (fresh, restored, or signed-out)
TWOFA = r"2fa|two.factor|confirmation code|verification code|sign.?in code|code (has been )?sent"
ERR_PASSWORD = r"invalid (identifier|username)|incorrect (username|password|identifier)|invalid password|wrong password|identifier or password"
ERR_SUSPENDED = r"suspended|taken down|deactivated|account is disabled|has been banned"
ERR_RATE = r"rate limit|too many (requests|attempts)"
ERR_NET = r"network request failed|unable to (connect|contact)|could.?n.t connect|no internet|connection (error|failed)"
DISMISS = r"^(Skip|Not now|Maybe later|Close|Dismiss|Done|Got it|OK|Continue|Later|No thanks)$"
TABS = ["Home", "Search", "Notifications", "Profile", "Messages|Chat"]
MAX_ATTEMPTS, NO_PROGRESS_SECS, BLANK_SECS, HARD_LIMIT_SECS = 3, 60, 30, 660


def is_logged_in(nodes):
    hits = sum(1 for t in TABS if find(nodes, rf"^(?:{t})(?:,|\s|$)", FT))
    ids = find(nodes, r"bottomBar(Home|Search|Notifications|Profile|Messages)Btn", ("resource-id",))
    return hits >= 3 or len(ids) >= 2 or bool(find(nodes, r"composeFAB", ("resource-id",)))


def enter_text(node, value, verify):
    for _ in range(2):
        tap(node); time.sleep(1.0)
        adb("shell", "input", "keyevent", "KEYCODE_MOVE_END")
        adb("shell", "input", "keyevent", *["67"] * 80)
        time.sleep(0.3)
        type_text(value)
        time.sleep(0.8)
        if not verify:
            return
        r_ = dump()
        if any(is_edit(n) and n.get("password") != "true" and (n.get("text") or "") == value
               for n in (r_.iter("node") if r_ is not None else [])):
            return
        log("username field does not match what was typed, retrying")


def tap_next():
    if keyboard_shown():
        adb("shell", "input", "keyevent", "4")
        time.sleep(1.5)
    btns = [n for n in find(dump(), r"^Next$|loginNextButton|^Sign in$|^Log in$|^Login$")
            if n.get("clickable") == "true" and not is_edit(n)]
    if btns:
        tap(btns[-1])
        return True
    return False


def finish_login(ok, tag, detail="", shot_name="logged_in"):
    shot(shot_name if ok else "login_failed")
    status = "logged in" if ok else ("login again" if tag == "login again" else f"failed - {tag}")
    ops.write_text(f"{OUT}/login_status.txt", status)
    ops.write_text(f"{OUT}/login_reason.txt", detail or tag)
    if not ok:
        ops.write_text(f"{OUT}/focus.txt", adb("shell", "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'", timeout=30))
    log(("logged in" if ok else f"failed - {tag}"), f"({detail or tag})")
    return ok


def login(shot_name="logged_in", stop_if_signed_out=False):
    """True when the app ends up logged in. Handles: already logged in, welcome screen, 'Select account' list,
    one- and two-step username/password forms, dialogs, stalls (restarts the app up to 3 times)."""
    if not USER or not PASS:
        return finish_login(False, "credentials missing", shot_name=shot_name)
    adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
    adb("shell", "input", "keyevent", "82")
    launch(); time.sleep(6)

    def new_flow():
        return dict(typed_user=False, typed_pass=False, next_tapped=False, submitted=False, submit_t=0.0, button_tried=False, net=0)

    S, attempt, t_start = new_flow(), 1, time.time()
    last_progress, prev_sig, blank_since = time.time(), None, None
    empty = stable = relaunches = dismissed = welcome_taps = picks = aa_tries = 0
    uname = re.escape(USER.lstrip("@"))

    def restart(reason):
        nonlocal attempt, last_progress, blank_since, empty, stable, S
        attempt += 1
        shot(f"stuck_{attempt - 1}")
        log(f"STALL ({reason}) - restart {attempt}/{MAX_ATTEMPTS}")
        if attempt > MAX_ATTEMPTS:
            return False
        if keyboard_shown():
            adb("shell", "input", "keyevent", "4")
        adb("shell", "am", "force-stop", PKG)
        time.sleep(2); launch(); time.sleep(8)
        S, last_progress, blank_since, empty, stable = new_flow(), time.time(), None, 0, 0
        return True

    while time.time() - t_start < HARD_LIMIT_SECS:
        root_ = dump()
        nodes = list(root_.iter("node")) if root_ is not None else []
        if not nodes:
            empty += 1
            log(f"UI dump returned nothing ({empty})")
            if empty >= 5 and not restart("UI dump keeps failing"):
                return finish_login(False, "timeout", "stuck: UI dump keeps failing", shot_name)
            time.sleep(2)
            continue
        empty = 0

        sig = hashlib.md5("|".join(" ".join(n.get(k) or "" for k in F3) for n in nodes).encode()).hexdigest()
        if sig != prev_sig:
            prev_sig, last_progress = sig, time.time()
            log(f"screen changed: {len(nodes)} nodes, packages={sorted({n.get('package') for n in nodes if n.get('package')})}")
        elif time.time() - last_progress > NO_PROGRESS_SECS:
            if not restart(f"screen unchanged for {NO_PROGRESS_SECS}s"):
                return finish_login(False, "timeout", f"stuck: screen unchanged for {NO_PROGRESS_SECS}s", shot_name)
            continue

        if PKG not in {n.get("package") for n in nodes}:        # a system dialog / launcher is on top
            btn = best(find(nodes, r"permission_allow_button|^Allow$|^While using the app$|^Wait$|aerr_wait"))
            if btn is not None:
                tap(btn); time.sleep(2); continue
            relaunches += 1
            if relaunches > 6:
                return finish_login(False, "app crashed", "Bluesky keeps leaving the foreground", shot_name)
            log("Bluesky not in foreground, relaunching")
            launch(); time.sleep(6)
            continue

        if sum(1 for n in nodes if n.get("package") == PKG) <= 2:      # white screen
            blank_since = blank_since or time.time()
            if time.time() - blank_since > BLANK_SECS:
                if not restart(f"blank screen for {BLANK_SECS}s"):
                    return finish_login(False, "timeout", "stuck: blank screen", shot_name)
                continue
        else:
            blank_since = None

        if is_logged_in(nodes):
            stable += 1
            if stable >= 2:
                return finish_login(True, "ok", "fresh login" if S["typed_pass"] else "already logged in (session restored)", shot_name)
            time.sleep(2)
            continue
        stable = 0

        if find(nodes, TWOFA, FT):
            return finish_login(False, "2FA required", "Bluesky asked for an email confirmation code", shot_name)
        if find(nodes, ERR_SUSPENDED, FT):
            return finish_login(False, "account suspended", "Bluesky reports the account as suspended / taken down", shot_name)
        if find(nodes, ERR_RATE, FT):
            return finish_login(False, "rate limited", "Bluesky is rate limiting logins", shot_name)
        if S["submitted"] and find(nodes, ERR_PASSWORD, FT):
            return finish_login(False, "wrong password", "Bluesky says the username or password is invalid", shot_name)
        if S["submitted"] and find(nodes, ERR_NET, FT):
            S["net"] += 1
            if S["net"] >= 3:
                return finish_login(False, "network error", "Bluesky could not reach its server", shot_name)
            log("network error on screen, submitting again")
            time.sleep(6)
            adb("shell", "input", "keyevent", "66")
            continue

        if find(nodes, r"Age Assurance|verify your age", FT):
            aa_tries += 1
            last_progress = time.time()                 # the wall is a static screen, not a stall
            shot(f"age_assurance_{aa_tries}")
            if aa_tries > 6:
                return finish_login(False, "age assurance", "Bluesky age-verification wall could not be passed", shot_name)
            gps = best(find(nodes, r"update your approximate location", FT))
            share = best(find(nodes, r"Share age range", FT))
            if aa_tries <= 3 and gps is not None:
                x1, y1, x2, y2 = map(int, re.findall(r"\d+", gps.get("bounds") or "0 0 0 0"))
                log("Age Assurance wall: tapping the 'update location via GPS' link")
                tap_xy(x1 + (x2 - x1) * 0.2, y2 - max(20, (y2 - y1) // 8))   # the link is the last line of the paragraph
            elif share is not None:
                log("Age Assurance wall: tapping 'Share age range'")
                tap(share)
            time.sleep(8)
            continue

        fields = [n for n in nodes if is_edit(n)]
        if stop_if_signed_out and (fields or find(nodes, r"^Sign in$|^Log in$|^Welcome to Bluesky$|^Welcome$", FT)):
            return finish_login(False, "login again",
                                "restored Mega session is signed out; manual login is required. Skipping this account without attempting a fresh login.",
                                shot_name)
        if fields:
            pw = [n for n in fields if n.get("password") == "true"]
            plain = [n for n in fields if n.get("password") != "true"]
            if plain and not S["typed_user"]:
                enter_text(plain[0], USER, verify=True)
                S["typed_user"] = True
                log("typed username")
                continue
            if pw and not S["typed_pass"]:
                enter_text(pw[0], PASS, verify=False)
                S["typed_pass"] = True
                log("typed password")
                continue
            if S["typed_user"] and not pw and not S["next_tapped"]:
                if not tap_next():
                    adb("shell", "input", "keyevent", "66")
                S["next_tapped"] = True
                log("moved past the username step")
                time.sleep(2)
                continue
            if S["typed_pass"] and not S["submitted"]:
                adb("shell", "input", "keyevent", "66")
                S["submitted"], S["submit_t"] = True, time.time()
                log("submitted credentials with Enter")
                time.sleep(5)
                continue
            if S["submitted"] and not S["button_tried"] and time.time() - S["submit_t"] > 20:
                S["button_tried"] = True
                log("still on the form 20s after Enter, tapping the Next button")
                tap_next()
            time.sleep(3)
            continue

        # no text fields: 'Select account' list, welcome screen or a dialog
        acct = find(nodes, r"chooseAccountBtn-" + uname, ("resource-id",)) or find(nodes, r"^Sign in as " + uname, ("content-desc",))
        other = find(nodes, r"chooseAddAccountBtn", ("resource-id",))
        if (acct or other) and picks < 4 and not S["submitted"]:
            picks += 1
            log("'Select account' screen:", "tapping the saved account" if acct else "tapping 'Other account'")
            tap(best(acct or other)); time.sleep(4)
            continue
        sign = best(find(nodes, r"^Sign in$|signInButton"))
        if sign is not None and welcome_taps < 6 and not S["submitted"]:
            welcome_taps += 1
            tap(sign); log("tapped Sign in"); time.sleep(3)
            continue
        btn = best(find(nodes, DISMISS, FT))
        if btn is not None and dismissed < 12:
            dismissed += 1
            tap(btn); log("dismissed a dialog"); time.sleep(2)
            continue
        time.sleep(3)
    return finish_login(False, "timeout", "hard time limit reached", shot_name)


# ============================================================ posting
LIMIT, MAX_BYTES, IMG_MAX, MAX_CONSECUTIVE_FAILS = 300, 95 * 1024 * 1024, 950 * 1000, 3
PHONE = {"video": "/sdcard/Movies/post.mp4", "image": "/sdcard/Pictures/post.jpg"}


def ascii_clean(s):
    """Normalize source/CTA text and strip literal escaped newline markers."""
    s = html.unescape(s or "")
    # Remove backslash+n sequences supplied literally by sheets/AI; then flatten real breaks.
    s = s.replace(r"\r", " ").replace(r"\n", " ").replace(r"\N", " ")
    s = s.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    s = re.sub(r"\s+", " ", s)
    return s.strip()

def graphemes(s):
    """Approximate Unicode grapheme clusters for Bluesky's visible-character limit."""
    import unicodedata
    count, join_next = 0, False
    for ch in s:
        if ch == "\u200d":
            join_next = True
            continue
        if ch in ("\ufe0f", "\ufe0e") or unicodedata.combining(ch):
            continue
        if join_next:
            join_next = False
            continue
        count += 1
    return count


def trim_graphemes(s, max_count):
    import unicodedata
    if max_count <= 0:
        return ""
    out, count, join_next = [], 0, False
    for ch in s:
        out.append(ch)
        if ch == "\u200d":
            join_next = True
            continue
        if ch in ("\ufe0f", "\ufe0e") or unicodedata.combining(ch):
            continue
        if join_next:
            join_next = False
            continue
        count += 1
        if count >= max_count:
            break
    return "".join(out).rstrip()


def norm_tags(raw):
    """Normalize hashtags as complete tokens; never cut a tag."""
    out = []
    for t in re.split(r"[，,\s]+", ascii_clean(raw)):
        t = "#" + re.sub(r"[^\w]", "", t.lstrip("#"), flags=re.UNICODE)
        if len(t) > 1 and not t[1:].isdigit() and t.lower() not in [x.lower() for x in out]:
            out.append(t)
    return out


def trim_words(s, max_count):
    """Trim only after a complete word; never leave a partial final word."""
    if graphemes(s) <= max_count:
        return s
    if max_count <= 0:
        return ""
    prefix = trim_graphemes(s, max_count)
    cut = max(prefix.rfind(" "), prefix.rfind("\n"), prefix.rfind("\t"))
    return prefix[:cut].rstrip(" ,;:-") if cut > 0 else ""


def build_caption(text, tags_raw, link_url="", cta="", hashtag_percent=100,
                  cta_max_chars=65, hashtag_max_chars=300, total_limit=300):
    """Build a readable post first; keep CTA and the complete link, add only useful tags.

    Priority: meaningful source caption > CTA > complete link > hashtags.
    Keep the caption + CTA + link intact whenever possible; hashtags are the
    first component reduced when the Bluesky 300-grapheme cap is approached.
    """
    body, call = ascii_clean(text), ascii_clean(cta)
    full_link = (link_url or "").strip()
    display_link = re.sub(r"^https?://", "", full_link, flags=re.I)

    marker = r"(?i)\\[(?:your\\s+)?link\\]|\\{(?:your\\s+)?link\\}"
    body = re.sub(marker, lambda _: display_link, body) if display_link else re.sub(marker, "", body)
    call = re.sub(marker, lambda _: display_link, call) if display_link else re.sub(marker, "", call)
    if display_link:
        body = body.replace(full_link, "").replace(display_link, "").strip()
        call = call.replace(full_link, "").replace(display_link, "").strip()

    total_limit = max(1, min(300, int(total_limit or 300)))
    cta_max_chars = max(0, min(300, int(cta_max_chars or 65)))
    if graphemes(call) > cta_max_chars:
        call = trim_words(call, cta_max_chars) or trim_graphemes(call, cta_max_chars)

    # A link post should have an actionable CTA even if the source description
    # contains no CTA line. Keep it short so the description gets priority.
    if display_link and not call:
        call = "Want to see more? Check it out:"

    # Extract and deduplicate tags before calculating the caption budget.
    tags = norm_tags(tags_raw)[:15]
    pct = max(0, min(100, int(hashtag_percent)))
    if not tags or random.random() >= pct / 100.0:
        tags = []

    def render(desc, selected_tags):
        # Fixed layout: caption, blank line, hashtags, blank line, CTA then link.
        tag_block = " ".join(selected_tags)
        cta_link = "\n".join(part for part in (call.strip(), display_link) if part)
        sections = [part for part in (desc.strip(), tag_block, cta_link) if part]
        return "\n\n".join(sections)

    def fits(value):
        return graphemes(value) <= total_limit and len(value.encode("utf-8")) <= 3000

    # First keep the complete meaning, CTA and link. Reduce tags one-by-one
    # (up to 15, ideally 7–15) before ever shortening the actual caption.
    caption = render(body, tags)
    removed_tags = 0
    while tags and not fits(caption):
        tags.pop()
        removed_tags += 1
        caption = render(body, tags)
    if removed_tags:
        log(f"caption budget: dropped {removed_tags} hashtags first; retained {len(tags)}")

    # If the caption/CTA/link alone is too long, shorten the description at
    # whole-word boundaries while preserving CTA and URL. Never trim the URL.
    while body and not fits(caption):
        shorter = trim_words(body, max(0, graphemes(body) - 8))
        if not shorter or shorter == body:
            body = ""
        else:
            body = shorter
        caption = render(body, tags)

    # Keep tags only if there's room after all required text. Add back a few
    # relevant complete tags in source order, never an enormous hashtag wall.
    if fits(caption) and len(tags) < 7:
        all_tags = norm_tags(tags_raw)[:15]
        for tag in all_tags:
            if tag in tags:
                continue
            candidate_tags = tags + [tag]
            candidate = render(body, candidate_tags)
            if fits(candidate):
                tags = candidate_tags
                caption = candidate
            if len(tags) >= 15:
                break

    if not fits(caption):
        raise ValueError(f"Caption plus CTA and full link exceed Bluesky {total_limit}-grapheme limit; URL was not truncated.")
    log(f"caption final: body={graphemes(body)}, CTA={graphemes(call)}, link={graphemes(display_link)}, tags={len(tags)}, total={graphemes(caption)}/{total_limit} graphemes, {len(caption.encode('utf-8'))} bytes")
    log("caption preview:", repr(caption))
    os.makedirs("screenshots", exist_ok=True)
    with open("screenshots/caption_preview.txt", "w", encoding="utf-8") as f:
        f.write(caption)
    return caption

def ffmpeg(args, timeout):
    return subprocess.run(["ffmpeg", "-y", *args], capture_output=True, timeout=timeout)


def prep_video(src):
    out = "media/post.mp4"
    if src.lower().endswith(".mp4") and os.path.getsize(src) <= MAX_BYTES:
        os.replace(src, out)
        return out
    ffmpeg(["-i", src, "-vf", "scale=-2:720", "-c:v", "libx264", "-crf", "30", "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart", out], 900)
    if os.path.exists(out) and os.path.getsize(out) < MAX_BYTES:
        return out
    raise RuntimeError("video could not be converted to an mp4 under 100 MB")


def prep_image(src):
    out = "media/post.jpg"
    for q in (3, 6, 10, 15, 22):
        ffmpeg(["-i", src, "-vf", "scale='min(2048,iw)':-2", "-frames:v", "1", "-q:v", str(q), out], 120)
        if os.path.exists(out) and os.path.getsize(out) <= IMG_MAX:
            return out
    raise RuntimeError("image still larger than ~1 MB after compression")


def push_media(path, kind):
    adb("shell", "rm", "-rf", "/sdcard/Movies/*", "/sdcard/Pictures/*", "/sdcard/DCIM/*", "/sdcard/Download/*.mp4")
    dst = PHONE[kind]
    adb("shell", "mkdir", "-p", posixpath.dirname(dst))
    adb("push", path, dst, timeout=300)
    adb("shell", "am", "broadcast", "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE", "-d", f"file://{dst}")
    time.sleep(4)


def cleanup_media():
    for old in glob.glob("media/*"):
        try:
            os.remove(old)
        except OSError:
            pass
    for dst in PHONE.values():
        adb("shell", "rm", "-f", dst)
        adb("shell", "am", "broadcast", "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE", "-d", f"file://{dst}")


def composer_nodes(r):
    """Only nodes INSIDE the composer; the feed stays in the tree behind it."""
    if r is None:
        return []
    comp = next((n for n in r.iter("node") if "composePostView" in (n.get("resource-id") or "")), None)
    return [n for n in comp.iter("node") if n is not comp] if comp is not None else []


def comp_find(r, pat, fields=F3, skip_edit=True):
    return [n for n in find(composer_nodes(r), pat, fields) if not (skip_edit and "EditText" in (n.get("class") or ""))]


def pick_file_in_picker(idx, fname):
    hits = wait_for(rf"^{re.escape(fname)}$|icon_thumbnail|documentsui:id/item_root", 25, fields=("text", "resource-id"))
    if not hits:
        list_buttons(snap(f"fail_{idx}_picker"))
        raise RuntimeError(f"file picker shows no {fname}")
    snap(f"step_{idx}_3_picker")
    chosen = next((n for n in hits if (n.get("text") or "").lower() == fname.lower()), None)
    if chosen is None:
        chosen = next((n for n in hits if "item_root" in (n.get("resource-id") or "")), hits[0])
    log("picking file:", chosen.get("text") or chosen.get("resource-id"))
    tap(chosen)
    for _ in range(3):
        time.sleep(3)
        r = dump()
        if not find(r, r"documentsui|providers\.media|photopicker", fields=("resource-id", "package")):
            return
        confirm = find(r, r"^(open|select|done|add)$|action_menu_select|button_add")
        if confirm:
            log("confirming selection:", confirm[0].get("text") or confirm[0].get("resource-id"))
            tap(confirm[0])
        else:
            x, y = center(chosen)
            adb("shell", "input", "swipe", str(x), str(y), str(x), str(y), "800")
    list_buttons(snap(f"fail_{idx}_picker_stuck"))
    raise RuntimeError(f"file picker did not close after selecting {fname}")


def media_attached(r, kind):
    mb = comp_find(r, r"openMediaBtn", fields=("resource-id",))
    if kind == "video":
        vid = comp_find(r, r"remove.{0,15}(video|media)|^video\b|video preview|play video|\.mp4")
        return bool((mb and mb[0].get("enabled") == "false") or vid)
    return bool(comp_find(r, r"remove.{0,20}(image|photo|media)|\balt\b|alt text|image preview|selected image|post\.jpg"))


def post_one(item, idx):
    kind = item["kind"]
    log(f"[{idx}] loading posting settings")
    cfg = ops.load_settings()
    log(f"[{idx}] settings loaded; building caption")
    link_url = item.get("link_url", "").strip()
    add_link = bool(link_url) and random.random() < cfg["LINK_PERCENTAGE"] / 100.0
    caption = build_caption(item["caption"], item.get("hashtags", ""), link_url if add_link else "", item.get("cta", ""), cfg["HASHTAG_POST_PERCENTAGE"], 65, 300, 300)
    log("Credentials/profile link included" if add_link else "Credentials/profile link omitted", f"(LINK_PERCENTAGE={cfg['LINK_PERCENTAGE']}%)")
    log("caption source:", item.get("caption_source", "PostPlan fallback"))
    log("hashtags source:", item.get("hashtags_source", "Settings selection"), "| tags:", item.get("hashtags", ""))
    log("caption:", repr(caption[:350]))
    log(f"[{idx}] locating and downloading media from Mega: {item['file_name']}")
    src = ops.post_download(item)
    log(f"[{idx}] media downloaded ({os.path.getsize(src)} bytes); preparing {kind}")
    prepared = prep_video(src) if kind == "video" else prep_image(src)
    log(f"[{idx}] media prepared ({os.path.getsize(prepared)} bytes); pushing to emulator")
    push_media(prepared, kind)
    log(f"[{idx}] media pushed; opening Bluesky composer")
    fname = posixpath.basename(PHONE[kind])
    adb("shell", "am", "force-stop", PKG)
    launch(); time.sleep(6)
    # Activate Unicode IME before entering the composer; switching keyboards after
    # tapping the text field can blur it and cause only a tiny prefix to be inserted.
    ensure_unicode_ime()

    fab = wait_for(r"composeFAB|^New post$|^Compose new post$", 45, fields=("content-desc", "resource-id"))
    if not fab:
        snap(f"fail_{idx}_home")
        raise RuntimeError("home screen / New post button not found")
    tap(fab[0]); time.sleep(3)
    box = wait_for(r"composerTextInput", 20, fields=("resource-id",))
    if not box:
        snap(f"fail_{idx}_composer")
        raise RuntimeError("composer text box not found")
    snap(f"step_{idx}_1_composer")
    if caption:
        tap(box[0]); time.sleep(1)
        # Make sure the input remains focused and the software keyboard is open.
        if not keyboard_shown():
            adb("shell", "input", "tap", str(center(box[0])[0]), str(center(box[0])[1]))
            time.sleep(1)
        paste_text_unicode(caption)
        time.sleep(3)
        verify_composer_caption(caption, link_url if add_link else "")
    media = wait_for(r"openMediaBtn|^Add media to post$", 15, fields=("resource-id", "content-desc"))
    if not media:
        list_buttons(snap(f"fail_{idx}_toolbar"))
        raise RuntimeError("'Add media to post' button not found")
    snap(f"step_{idx}_2_composer_typed")
    tap(media[0]); time.sleep(3)
    pick_file_in_picker(idx, fname)

    end, attached = time.time() + 90, False          # media MUST be attached, or the post goes out as text only
    while time.time() < end:
        r = dump()
        if composer_nodes(r) and media_attached(r, kind):
            attached = True
            break
        time.sleep(2)
    if not attached:
        list_buttons(snap(f"fail_{idx}_not_attached"))
        raise RuntimeError(f"{kind} did not attach to the composer")
    log(f"{kind} attached")

    end, post_btn = time.time() + 300, None
    while time.time() < end:
        r = dump()
        pb = comp_find(r, r"composerPublishBtn", fields=("resource-id",))
        if pb and pb[0].get("enabled") == "true" and not comp_find(r, r"processing|uploading|compressing"):
            post_btn = pb[0]
            break
        time.sleep(3)
    if post_btn is None:
        list_buttons(snap(f"fail_{idx}_notready"))
        raise RuntimeError("Post button never became ready (media still processing or rejected)")
    snap(f"step_{idx}_4_before_post")
    tap(post_btn)

    err_pat = r"something went wrong|couldn't|could not|verify your email|failed to|upload failed|too large|too long|not allowed"
    end = time.time() + 180
    while time.time() < end:
        time.sleep(4)
        r = dump()
        if not composer_nodes(r):
            snap(f"step_{idx}_5_posted")
            return
        err = comp_find(r, err_pat)
        if err:
            snap(f"fail_{idx}_error")
            raise RuntimeError("Bluesky error after Post: " + (err[0].get("text") or err[0].get("content-desc") or "")[:120])
    snap(f"fail_{idx}_timeout")
    raise RuntimeError("composer did not close after Post")


def post_all():
    os.makedirs("media", exist_ok=True)
    for p in ("READ_MEDIA_VIDEO", "READ_MEDIA_IMAGES", "READ_EXTERNAL_STORAGE", "POST_NOTIFICATIONS"):
        adb("shell", "pm", "grant", PKG, f"android.permission.{p}")
    if not shutil.which("ffmpeg"):
        return log("ffmpeg is not installed on this runner - skipping posting")
    cfg = ops.load_settings()
    img_pct, vid_pct = cfg["images_percent"], cfg["videos_percent"]
    n = int(os.environ.get("MAX_VIDEOS") or 0) or cfg["posts_per_account"]
    kinds = ops.plan_types(n, img_pct, vid_pct)
    log(f"{USER}: images {img_pct}% / videos {vid_pct}%, {n} post(s) -> {kinds.count('image')} image(s), {kinds.count('video')} video(s)")
    summary, fails = {"user": USER, "posted": 0, "failed": 0, "images": 0, "videos": 0}, 0
    for i, kind in enumerate(kinds, 1):
        item = ops.claim(kind)
        if not item:                                  # this kind is used up -> try the other if its % > 0
            other = "video" if kind == "image" else "image"
            if (vid_pct if other == "video" else img_pct) > 0:
                item = ops.claim(other)
        if not item:
            log("no open images/videos left in PostPlan")
            break
        log(f"[{i}/{len(kinds)}] claimed row {item['row']}: {item['file_name']} ({item['kind']})")
        try:
            post_one(item, i)
            ops.set_status(item["row"], "posted")
            summary["posted"] += 1
            summary["images" if item["kind"] == "image" else "videos"] += 1
            fails = 0
            log("POSTED")
            ops.post_move_done(item)
        except Exception as e:
            log("FAILED:", f"{type(e).__name__}: {e}")
            try:
                ops.set_status(item["row"], "not posted - retry")
            except Exception as e2:
                log("could not release claim / write retry status:", e2)
            summary["failed"] += 1
            fails += 1
        finally:
            cleanup_media()
        if fails >= MAX_CONSECUTIVE_FAILS:
            log(f"{fails} failures in a row - stopping this account")
            break
    ops.write_text(f"{OUT}/post_summary.json", json.dumps(summary))
    log("summary", summary)


# ============================================================ entry points
def cmd_login():
    install_app()
    spoof_device()
    set_geo()
    if not login("logged_in"):
        return 1
    adb("shell", "am", "force-stop", PKG)
    adb("shell", "sync")
    time.sleep(5)
    session_pack(ops.SESSION)
    log("login run finished OK")
    return 0


def cmd_restore():
    rows = ops.parse_rows(os.environ.get("BATCH_ROWS", ""))
    if rows:
        return run_batch(rows)
    if not os.path.getsize(sess()):
        raise RuntimeError(f"{sess()} is empty")
    install_app()
    spoof_device()
    set_geo()
    session_restore()
    ok = login("restored_logged_in", stop_if_signed_out=True)
    log("session check:", ops.read_text(f"{OUT}/login_reason.txt"))
    if ok and os.environ.get("POST_VIDEOS", "true") == "true":
        post_all()
    if ok and os.environ.get("SAVE_SESSION", "true") == "true":
        session_save_back()
    adb("shell", "am", "force-stop", PKG)
    return 0 if ok else 1


def run_batch(rows):
    """Run several sheet rows in one emulator on one GitHub runner (one IP).

    Per account: load its own row -> wipe the previous account -> install -> apply its device
    profile -> restore its session -> post -> save the session back. Each account keeps its own
    result file, so one failing account does not hide the others.
    """
    budget = int(os.environ.get("BATCH_TIME_BUDGET", "2700"))   # seconds, below the job timeout
    t0, results = time.time(), []
    log(f"batch: {len(rows)} account(s) -> rows {rows}, {budget // 60} min budget")
    for i, row in enumerate(rows, 1):
        left = budget - (time.time() - t0)
        if left < 300:
            log(f"row {row}: only {int(left)}s left of the batch budget - skipping")
            results.append({"row": row, "status": "skipped - batch time budget"})
            ops.write_result_for(row, "", "skipped - batch time budget", os.environ.get("CHOICE", ""))
            continue
        log(f"\n{'=' * 66}\naccount {i}/{len(rows)}: sheet row {row}\n{'=' * 66}")
        try:
            ops.load_row(row, restore=True)
        except SystemExit as e:
            log(f"row {row}: {e}")
            results.append({"row": row, "status": "failed - no device/session in sheet"})
            ops.write_result_for(row, "", "failed - no device/session in sheet", "")
            continue
        except Exception as e:
            log(f"row {row}: could not load the sheet row: {type(e).__name__}: {e}")
            results.append({"row": row, "status": "failed - sheet read"})
            ops.write_result_for(row, "", "failed - sheet read", "")
            continue
        refresh_account()
        ops.env_set("SESSION_FILE", f"session/bluesky-session-{row}.tar.zst")
        ops.env_set("BACKUP_NAME", ops.backup_name())
        if i > 1:
            reset_app()
        shutil.rmtree("media", ignore_errors=True)
        for stale in ("login_status.txt", "login_reason.txt", "post_summary.json"):
            try:
                os.remove(f"{OUT}/{stale}")
            except OSError:
                pass
        status = "failed - emulator error"
        try:
            if not os.path.exists(sess()) or not os.path.getsize(sess()):
                raise RuntimeError("session archive for this row is missing")
            install_app()
            spoof_if_needed()
            set_geo()
            session_restore()
            ok = login("restored_logged_in", stop_if_signed_out=True)
            log("session check:", ops.read_text(f"{OUT}/login_reason.txt"))
            if ok and os.environ.get("POST_VIDEOS", "true") == "true":
                post_all()
            if ok and os.environ.get("SAVE_SESSION", "true") == "true":
                session_save_back()
            adb("shell", "am", "force-stop", PKG)
            status = ops.read_text(f"{OUT}/login_status.txt") or ("logged in" if ok else "failed - login")
        except Exception as e:
            log(f"row {row} ABORT: {type(e).__name__}: {e}")
            try:
                snap(f"fail_row{row}")
            except Exception:
                pass
            status = f"failed - {type(e).__name__}"
        ops.write_result_for(row, USER, status, os.environ.get("CHOICE", ""))
        results.append({"row": row, "status": status})
        log(f"account {i}/{len(rows)} (row {row}) finished: {status}")
    ops.write_text(f"{OUT}/batch_summary.json", json.dumps(results))
    log("batch summary:", results)
    return 0 if results and all(r["status"] == "logged in" for r in results) else 1


if __name__ == "__main__":
    fn = {"login": cmd_login, "restore": cmd_restore}.get(sys.argv[1] if len(sys.argv) > 1 else "")
    if not fn:
        sys.exit(__doc__)
    try:
        sys.exit(fn())
    except Exception as e:                       # message only: a traceback could echo command lines
        log(f"ABORT: {type(e).__name__}: {e}")
        sys.exit(1)
