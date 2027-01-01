import os
import time
import base64
import json
import threading
from datetime import datetime, timezone, timedelta
import cv2
import face_recognition
import numpy as np
import requests

from flask import Flask, Response, request, jsonify, render_template_string

# Optional GUI editor import with safe fallback
try:
    import tkinter as tk
    from tkinter import messagebox
    TK_AVAILABLE = True
except ImportError:
    TK_AVAILABLE = False

# Try importing the bypass library
try:
    from infinityfree import Bypasse
    BYPASS_AVAILABLE = True
except ImportError:
    print("[WARNING] 'infinityfree' library not installed. Falling back to standard requests (will likely fail due to firewall).")
    BYPASS_AVAILABLE = False

# --- PHILIPPINE TIME (Asia/Manila, UTC+8) ---
PH_TZ = timezone(timedelta(hours=8))

def ph_now():
    """Return current datetime in Philippine Time (UTC+8)."""
    return datetime.now(PH_TZ)

def ph_strftime(dt, fmt="%I:%M:%S %p"):
    """Format a datetime in Philippine Time. Default is 12-hour with AM/PM."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=PH_TZ)
    return dt.astimezone(PH_TZ).strftime(fmt)

def ph_time_now():
    """Current PH time as 12-hour string, e.g. '04:00:00 PM'."""
    return ph_now().strftime("%I:%M:%S %p")

def ph_date_now():
    """Current PH date as YYYY-MM-DD."""
    return ph_now().strftime("%Y-%m-%d")

# --- API CONFIGURATION ---
API_URL = "https://phronesis-pre-schooler.kesug.com/api.php"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML,"
        " like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://phronesis-pre-schooler.kesug.com",
    "Referer": "https://phronesis-pre-schooler.kesug.com/",
}

# --- UNISMS / PHILSMS CONFIGURATION ---
PHILSMS_API_KEY = os.environ.get("PHILSMS_API_KEY", "sk_YK8Mtru5QrHRdU_y2bvWJ7DV7ZfqqY90Y6EBiLdUnV9sfioPxYGn4tiWy0CN5BPHRd56UNEnuejiRU97rPIILA-3375")
PHILSMS_SENDER_ID = os.environ.get("PHILSMS_SENDER_ID", "Unisoft")
PHILSMS_ENDPOINT = "https://unismsapi.com/api/sms"

print("[INFO] Fetching student profiles from website API...")

KNOWN_FACES_DIR = "known_faces"
os.makedirs(KNOWN_FACES_DIR, exist_ok=True)

# --- 4 SESSIONS CONFIGURATION ---
SCHEDULE_FILE = "session_schedules.json"
DEFAULT_SESSIONS = [
    {"name": "SESSION_1", "label": "Session 1", "start": "07:00:00", "end": "09:30:00", "late_after": "08:15:00"},
    {"name": "SESSION_2", "label": "Session 2", "start": "09:31:00", "end": "12:00:00", "late_after": "09:45:00"},
    {"name": "SESSION_3", "label": "Session 3", "start": "13:00:00", "end": "15:30:00", "late_after": "13:15:00"},
    {"name": "SESSION_4", "label": "Session 4", "start": "15:31:00", "end": "18:00:00", "late_after": "15:59:00"},
]

def load_session_schedules():
    if os.path.exists(SCHEDULE_FILE):
        try:
            with open(SCHEDULE_FILE, "r") as f:
                data = json.load(f)
                if isinstance(data, list) and len(data) == 4:
                    return data
        except Exception as e:
            print(f"[WARN] Could not load {SCHEDULE_FILE}, using default 4 sessions: {e}")
    return [dict(s) for s in DEFAULT_SESSIONS]

def save_session_schedules(schedules):
    try:
        with open(SCHEDULE_FILE, "w") as f:
            json.dump(schedules, f, indent=2)
        print("[INFO] Saved updated 4-session schedule.")
    except Exception as e:
        print(f"[WARN] Could not save {SCHEDULE_FILE}: {e}")

session_schedules = load_session_schedules()

# Helper function to handle POST requests with or without bypass
def make_api_request(url, data):
    if BYPASS_AVAILABLE:
        return Bypasse.post(url, data=data, headers=HEADERS, timeout=15)
    else:
        return requests.post(url, data=data, headers=HEADERS, timeout=15)

# --- INITIALIZE SCANNED TRACKING & LOCAL CACHE (CHECK-IN & TIME-OUT) ---
checked_in_students = set()
timed_out_students = set()
completed_scan_keys = set()
# track SMS sent keys so we never send the same SMS twice
sms_sent_keys = set()
CACHE_FILE = "scanned_cache.json"
today_date = ph_date_now()

# Cache of student names (populated when students are fetched)
student_names = {}

# Cache of student last names (NEW: for "Last, First" SMS format)
student_last_names = {}

# Cache of student phone numbers (populated when students are fetched)
student_phones = {}

# Cache of student face image file paths (for the on-screen picture)
student_images = {}

# Helper function to save tracking state to local cache
def save_scanned_cache():
    try:
        with open(CACHE_FILE, "w") as f:
            json.dump({
                "date": today_date,
                "checked_in": list(checked_in_students),
                "timed_out": list(timed_out_students),
                "completed_scan_keys": list(completed_scan_keys),
                "sms_sent_keys": list(sms_sent_keys),
            }, f)
    except Exception as e:
        print(f"[WARN] Could not save local cache: {e}")

# Helper function to sync attendance from database and reflect deleted records
def sync_attendance_from_api(quiet=False):
    global checked_in_students, timed_out_students, completed_scan_keys, today_date, sms_sent_keys
    current_day = ph_date_now()
    if current_day != today_date:
        today_date = current_day
        checked_in_students = set()
        timed_out_students = set()
        completed_scan_keys = set()
        sms_sent_keys = set()
        save_scanned_cache()

    api_attendance_synced = False
    try:
        if not quiet:
            print("[INFO] Checking database for already logged attendance today...")
        att_response = make_api_request(API_URL, {"action": "get_attendance", "date": today_date})
        att_result = att_response.json()
        if att_result.get("status") == "success":
            api_attendance_synced = True
            new_checked_in = set()
            new_timed_out = set()
            new_completed_keys = set()

            for record in att_result.get("attendance", []):
                s_id = str(record.get("student_id", "")).strip()
                status_val = str(record.get("status", "")).upper()
                sess_val = str(record.get("session", "")).upper().strip()
                time_out_val = record.get("time_out")
                completed_val = int(record.get("completed", 0) or 0)
                already_completed_val = bool(record.get("already_completed", False))

                if s_id:
                    has_time_out = (
                        time_out_val
                        and str(time_out_val).strip().lower() not in ("", "n/a", "null", "0000-00-00 00:00:00")
                    )
                    is_completed = has_time_out or completed_val == 1 or already_completed_val or status_val == "ABSENT"

                    if is_completed:
                        # Student is done for today -> both checked-in and timed-out state
                        new_timed_out.add(s_id)
                        new_checked_in.add(s_id)
                        if sess_val:
                            new_completed_keys.add(f"{today_date}:{s_id}:{sess_val}:OUT")
                            new_completed_keys.add(f"{today_date}:{s_id}:{sess_val}:IN")
                        # Mark SMS as already sent for both actions so we never re-send
                        if sess_val:
                            sms_sent_keys.add(f"{today_date}:{s_id}:{sess_val}:IN")
                            sms_sent_keys.add(f"{today_date}:{s_id}:{sess_val}:OUT")
                    else:
                        new_checked_in.add(s_id)
                        if sess_val:
                            new_completed_keys.add(f"{today_date}:{s_id}:{sess_val}:IN")
                            sms_sent_keys.add(f"{today_date}:{s_id}:{sess_val}:IN")

            checked_in_students = new_checked_in
            timed_out_students = new_timed_out
            completed_scan_keys = new_completed_keys
            save_scanned_cache()
            if not quiet:
                print(f"[INFO] Synced attendance from API: {len(checked_in_students)} checked-in, {len(timed_out_students)} timed-out.")
    except Exception as e:
        if not quiet:
            print(f"[INFO] Skipped or unable to fetch existing attendance from API: {e}")

    if not api_attendance_synced and os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r") as f:
                cache_data = json.load(f)
                if cache_data.get("date") == today_date:
                    checked_in_students = set(cache_data.get("checked_in", []))
                    timed_out_students = set(cache_data.get("timed_out", []))
                    completed_scan_keys = set(cache_data.get("completed_scan_keys", []))
                    sms_sent_keys = set(cache_data.get("sms_sent_keys", []))
                    if not quiet:
                        print(f"[INFO] Loaded local cache for today: {len(checked_in_students)} checked-in, {len(timed_out_students)} timed-out.")
        except Exception as e:
            if not quiet:
                print(f"[INFO] Could not read local cache file: {e}")

# --- SYNC STUDENTS VIA API ---
synced_student_ids = set()

try:
    response = make_api_request(API_URL, {"action": "get_students"})

    print(f"[DEBUG] HTTP Status: {response.status_code}")
    print(f"[DEBUG] First 500 chars of response:\n{response.text[:500]}\n")

    try:
        result = response.json()
    except ValueError:
        result = {
            "status": "error",
            "message": "Server returned non-JSON response (InfinityFree block still active)."
        }

    if result.get("status") == "success":
        students_data = result.get("students", [])

        for s in students_data:
            s_id = str(s["student_id"])
            safe_sid = "".join(
                c if c.isalnum() or c in "-" else "" for c in s_id
            )
            if safe_sid:
                synced_student_ids.add(safe_sid)
                # Cache the name so we can send it on log_attendance
                student_names[safe_sid] = s.get("first_name", "")
                # NEW: cache last name too so SMS can say "Last, First"
                last_name_val = (
                    s.get("last_name")
                    or s.get("surname")
                    or s.get("family_name")
                    or ""
                )
                student_last_names[safe_sid] = str(last_name_val).strip()
                # Cache the phone number for SMS notifications
                phone_val = s.get("phone") or s.get("contact_number") or s.get("phone_number") or ""
                student_phones[safe_sid] = str(phone_val).strip()

            img_data = s.get("face_image")

            if not img_data:
                continue

            if isinstance(img_data, str) and img_data.startswith("data:image"):
                img_data = img_data.split(",")[1]

            raw_binary = None
            try:
                raw_binary = base64.b64decode(img_data, validate=True)
            except Exception:
                if isinstance(img_data, str):
                    possible_paths = [
                        img_data,
                        img_data.lstrip("/\\"),
                        os.path.join(os.getcwd(), img_data),
                        os.path.basename(img_data),
                        os.path.join(KNOWN_FACES_DIR, os.path.basename(img_data)),
                    ]
                    for p in possible_paths:
                        if os.path.exists(p):
                            with open(p, "rb") as f:
                                raw_binary = f.read()
                            break

            if raw_binary:
                ext = "jpg"
                if raw_binary.startswith(b"\x89PNG"):
                    ext = "png"
                elif raw_binary.startswith(b"GIF8"):
                    ext = "gif"
                elif raw_binary.startswith(b"RIFF") and raw_binary[8:12] == b"WEBP":
                    ext = "webp"

                file_path = os.path.join(KNOWN_FACES_DIR, f"{safe_sid}.{ext}")
                with open(file_path, "wb") as f:
                    f.write(raw_binary)

                # Remember this image path for on-screen display
                if safe_sid:
                    student_images[safe_sid] = file_path

        # Clean up local face files for deleted students so stale profiles don't linger
        for filename in os.listdir(KNOWN_FACES_DIR):
            if filename.lower().endswith((".jpg", ".png", ".jpeg", ".webp", ".gif")):
                file_sid = os.path.splitext(filename)[0].split("_")[0]
                if file_sid not in synced_student_ids:
                    try:
                        os.remove(os.path.join(KNOWN_FACES_DIR, filename))
                        print(f"[INFO] Removed deleted student face image: {filename}")
                    except Exception as rem_err:
                        print(f"[WARN] Could not remove {filename}: {rem_err}")

        print("[INFO] Student database sync complete via API.")
    else:
        print(f"[SYNC ERROR]: {result.get('message')}")
except Exception as e:
    print(f"[SYNC CONNECTION ERROR]: {e}")

# --- LOAD KNOWN FACES INTO MEMORY ---
known_face_encodings = []
known_student_ids = []

for filename in os.listdir(KNOWN_FACES_DIR):
    if filename.lower().endswith((".jpg", ".png", ".jpeg", ".webp", ".gif")):
        student_id = os.path.splitext(filename)[0].split("_")[0]
        image_path = os.path.join(KNOWN_FACES_DIR, filename)

        try:
            image = face_recognition.load_image_file(image_path)
            encodings = face_recognition.face_encodings(image)
            if len(encodings) > 0:
                known_face_encodings.append(encodings[0])
                known_student_ids.append(student_id)
        except Exception as e:
            print(f"[WARN] Could not load {filename}: {e}")

        # Make sure we have the image path for display even if not in student_images
        if student_id and student_id not in student_images:
            student_images[student_id] = image_path

print(f"[INFO] Loaded {len(known_student_ids)} student face profiles.")

# Sync today's attendance from API at startup (and fall back to cache if API fails)
sync_attendance_from_api(quiet=False)

# --- 4-SESSION TIME HELPER ---
def get_current_session_info(now_dt):
    date_str = now_dt.strftime("%Y-%m-%d")
    cur_ts = now_dt.timestamp()

    def to_ts(hms_str):
        return time.mktime(
            datetime.strptime(f"{date_str} {hms_str}", "%Y-%m-%d %H:%M:%S").timetuple()
        )

    for sess in session_schedules:
        try:
            s_start = to_ts(sess["start"])
            s_end = to_ts(sess["end"])
            s_late = to_ts(sess["late_after"])
            if s_start <= cur_ts <= s_end:
                return sess["name"], cur_ts >= s_late
        except Exception:
            continue

    # If outside exact window, pick nearest/current session by time of day
    parsed_sessions = []
    for sess in session_schedules:
        try:
            parsed_sessions.append((sess["name"], to_ts(sess["start"]), to_ts(sess["late_after"])))
        except Exception:
            continue

    if parsed_sessions:
        closest = min(parsed_sessions, key=lambda item: abs(cur_ts - item[1]))
        return closest[0], cur_ts >= closest[2]

    return "SESSION_1", False

# --- EDIT 4 SESSIONS DIALOG ---
def open_edit_sessions_dialog():
    global session_schedules
    print("[INFO] Opening 4-Session Time Editor...")

    if TK_AVAILABLE:
        try:
            root = tk.Tk()
            root.title("Edit 4 Sessions Time")
            root.resizable(False, False)

            headers = ["Session", "Start (HH:MM:SS)", "End (HH:MM:SS)", "Late After (HH:MM:SS)"]
            for col_idx, h_text in enumerate(headers):
                tk.Label(root, text=h_text, font=("Arial", 10, "bold"), padx=8, pady=6).grid(row=0, column=col_idx)

            entries = []
            for row_idx, sess in enumerate(session_schedules, start=1):
                lbl = tk.Label(root, text=sess.get("label", sess["name"]), padx=8, pady=4)
                lbl.grid(row=row_idx, column=0, sticky="w")

                e_start = tk.Entry(root, width=14)
                e_start.insert(0, sess["start"])
                e_start.grid(row=row_idx, column=1, padx=4, pady=4)

                e_end = tk.Entry(root, width=14)
                e_end.insert(0, sess["end"])
                e_end.grid(row=row_idx, column=2, padx=4, pady=4)

                e_late = tk.Entry(root, width=14)
                e_late.insert(0, sess["late_after"])
                e_late.grid(row=row_idx, column=3, padx=4, pady=4)

                entries.append((sess, e_start, e_end, e_late))

            def on_save():
                updated = []
                for sess, e_start, e_end, e_late in entries:
                    st_val = e_start.get().strip()
                    en_val = e_end.get().strip()
                    lt_val = e_late.get().strip()
                    for val in (st_val, en_val, lt_val):
                        datetime.strptime(val, "%H:%M:%S")
                    new_sess = dict(sess)
                    new_sess["start"] = st_val
                    new_sess["end"] = en_val
                    new_sess["late_after"] = lt_val
                    updated.append(new_sess)

                session_schedules = updated
                save_session_schedules(session_schedules)
                messagebox.showinfo("Saved", "4-session schedule updated!")
                root.destroy()

            def on_save_safe():
                try:
                    on_save()
                except ValueError:
                    messagebox.showerror("Invalid Format", "Please use HH:MM:SS format (e.g. 08:15:00).")

            btn_frame = tk.Frame(root)
            btn_frame.grid(row=5, column=0, columnspan=4, pady=10)
            tk.Button(btn_frame, text="Save Sessions", command=on_save_safe, width=15).pack(side="left", padx=6)
            tk.Button(btn_frame, text="Cancel", command=root.destroy, width=12).pack(side="left", padx=6)

            root.mainloop()
            return
        except Exception as gui_err:
            print(f"[WARN] Tkinter dialog unavailable ({gui_err}), falling back to console input.")

    # Console fallback
    updated = []
    for sess in session_schedules:
        print(f"\n--- {sess.get('label', sess['name'])} (Current: {sess['start']} - {sess['end']}, Late: {sess['late_after']}) ---")
        st_in = input(f"Start time HH:MM:SS [{sess['start']}]: ").strip() or sess["start"]
        en_in = input(f"End time HH:MM:SS [{sess['end']}]: ").strip() or sess["end"]
        lt_in = input(f"Late after HH:MM:SS [{sess['late_after']}]: ").strip() or sess["late_after"]
        try:
            datetime.strptime(st_in, "%H:%M:%S")
            datetime.strptime(en_in, "%H:%M:%S")
            datetime.strptime(lt_in, "%H:%M:%S")
            new_sess = dict(sess)
            new_sess["start"] = st_in
            new_sess["end"] = en_in
            new_sess["late_after"] = lt_in
            updated.append(new_sess)
        except ValueError:
            print("[WARN] Invalid time format entered; keeping previous values for this session.")
            updated.append(dict(sess))

    session_schedules = updated
    save_session_schedules(session_schedules)

# --- INTERACTIVE BUTTON STATE & MOUSE CALLBACK ---
# Modes: "IN" (force Time In), "OUT" (force Time Out)
scan_modes = ["IN", "OUT"]
scan_mode_index = 0
button_rects = {}
pending_edit_sessions = False
pending_sync_db = False

def on_mouse_click(event, x, y, flags, param):
    global scan_mode_index, pending_edit_sessions, pending_sync_db
    if event == cv2.EVENT_LBUTTONDOWN:
        # 1. Time In / Time Out button
        if "mode_btn" in button_rects:
            x1, y1, x2, y2 = button_rects["mode_btn"]
            if x1 <= x <= x2 and y1 <= y <= y2:
                scan_mode_index = (scan_mode_index + 1) % len(scan_modes)
                print(f"[UI] Scan mode switched to: {scan_modes[scan_mode_index]}")
                return

        # 2. Edit 4 Sessions button
        if "edit_btn" in button_rects:
            x1, y1, x2, y2 = button_rects["edit_btn"]
            if x1 <= x <= x2 and y1 <= y <= y2:
                pending_edit_sessions = True
                return

        # 3. Sync DB button
        if "sync_btn" in button_rects:
            x1, y1, x2, y2 = button_rects["sync_btn"]
            if x1 <= x <= x2 and y1 <= y <= y2:
                pending_sync_db = True
                return

def draw_controls_overlay(frame, banner_text=""):
    h, w, _ = frame.shape
    current_mode = scan_modes[scan_mode_index]
    now_dt = ph_now()
    curr_sess, _ = get_current_session_info(now_dt)

    # Top status bar
    cv2.rectangle(frame, (0, 0), (w, 36), (25, 25, 25), -1)
    cv2.putText(
        frame,
        f"Session: {curr_sess} | PH Time: {now_dt.strftime('%I:%M:%S %p')} | Mode: {current_mode}",
        (12, 24),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.6,
        (255, 255, 255),
        2,
    )

    # Optional scan-done feedback banner below top bar
    if banner_text:
        cv2.rectangle(frame, (0, 36), (w, 68), (35, 110, 35), -1)
        cv2.putText(
            frame,
            banner_text,
            (12, 58),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.58,
            (255, 255, 255),
            2,
        )

    # Bottom buttons are drawn in the HTML now (not OpenCV).
    # Keep button_rects empty so mouse clicks on the raw stream don't trigger anything.
    button_rects.clear()

# --- CAMERA HELPER ---
def open_camera():
    backends = []
    if hasattr(cv2, "CAP_V4L2"):
        backends.append(cv2.CAP_V4L2)
    backends.append(cv2.CAP_ANY)

    for idx in (0, 1, 2):
        for backend in backends:
            cap = cv2.VideoCapture(idx, backend) if backend != cv2.CAP_ANY else cv2.VideoCapture(idx)
            if cap.isOpened():
                # Warm-up reads in case camera needs a moment to produce frames
                for _ in range(5):
                    ok, frm = cap.read()
                    if ok and frm is not None and frm.size > 0:
                        print(f"[INFO] Camera opened on index {idx} (backend {backend}).")
                        return cap
                    time.sleep(0.1)
                cap.release()
    return None

# --- FLASK APP ---
app = Flask(__name__)

# Shared state for the camera/scanner loop
video_capture = None
last_scan_time = {}
COOLDOWN_SECONDS = 2.5          # FAST: react almost immediately (was 30s)
frame_count = 0
last_auto_sync_time = time.time()
AUTO_SYNC_INTERVAL_SECONDS = 30
scan_done_banner = ""
scan_done_banner_until = 0.0
consecutive_read_failures = 0
MAX_READ_FAILURES = 15

# --- LAST SCAN INFO FOR ON-SCREEN STUDENT PANEL ---
# Holds the most recent scan details so the web UI can show picture + times.
last_scan_info = {
    "student_id": "",
    "name": "",
    "status": "",
    "session": "",
    "time_in": "",
    "time_out": "",
    "timestamp": 0.0,
    "already_done": False,
}

# --- SMOOTH SCANNING: BACKGROUND RECOGNITION + FACE CACHE ---
_scan_lock = threading.Lock()
_recognition_thread = None
_latest_frame_for_recognition = None
_latest_frame_lock = threading.Lock()
_recognition_running = False

# Face cache: remember recently seen faces to avoid re-encoding identical detections
_face_cache = {}
_FACE_CACHE_TTL = 0.75  # seconds

def _format_full_name(student_id):
    """
    Build the full display name in "Last, First" format, e.g. 'Dalandang, Abdul Majid'.
    Falls back gracefully if last_name or first_name is missing.
    """
    first = student_names.get(student_id, "").strip()
    last = student_last_names.get(student_id, "").strip()

    if last and first:
        return f"{last}, {first}"
    if last:
        return last
    if first:
        return first
    return f"Student {student_id}"

def _get_student_display_name(student_id):
    """Display name: 'Last, First (student_id)' using the full name."""
    full = _format_full_name(student_id)
    return f"{full} ({student_id})"

def _format_sms_name(student_id):
    """
    Build the SMS display name in "Last, First" format, e.g. 'Gaspar, Althea Mae'.
    Falls back gracefully if last_name or first_name is missing.
    """
    return _format_full_name(student_id)

def _student_image_url(student_id):
    """Return a URL that serves the student's face image, or empty string."""
    if student_id and student_id in student_images:
        return f"/student_image/{student_id}"
    return ""

# --- UNISMS / PHILSMS SMS NOTIFICATION (FIXED) ---
def send_philsms_sms(phone_number, message):
    """
    Send an SMS via UniSMS API.
    Uses HTTP Basic Auth (API key as username, empty password)
    and correct payload fields: recipient, content, sender_id.
    Returns True on success, False on failure.
    """
    if not phone_number:
        print("[SMS] No phone number for student, skipping.")
        return False

    # Normalize phone number to +639XXXXXXXXX format (UniSMS requirement)
    clean = str(phone_number).strip().replace(" ", "").replace("-", "")
    if clean.startswith("0"):
        clean = "+63" + clean[1:]
    elif clean.startswith("9") and len(clean) == 10:
        clean = "+63" + clean
    elif clean.startswith("63") and not clean.startswith("+63"):
        clean = "+" + clean
    elif not clean.startswith("+63"):
        clean = "+63" + clean

    # Validate final format
    digits_only = clean.replace("+", "")
    if len(digits_only) != 12 or not digits_only.isdigit() or not clean.startswith("+63"):
        print(f"[SMS] Invalid phone number format: {phone_number} -> {clean}")
        return False

    payload = {
        "recipient": clean,
        "content": message,
        "sender_id": PHILSMS_SENDER_ID,
    }

    try:
        # UniSMS requires HTTP Basic Auth: API key as username, empty password
        resp = requests.post(
            PHILSMS_ENDPOINT,
            json=payload,
            auth=(PHILSMS_API_KEY, ""),
            timeout=15,
        )
        print(f"[SMS] UniSMS HTTP {resp.status_code} -> {clean}")
        try:
            body = resp.json()
            print(f"[SMS] Response: {body}")
            # If error, surface a clear hint
            if resp.status_code >= 400:
                err = body.get("error") or body.get("message") or "unknown"
                etype = body.get("type") or body.get("code") or ""
                print(f"[SMS] FAILED ({etype}): {err}")
        except ValueError:
            print(f"[SMS] Non-JSON response: {resp.text[:200]}")
        return resp.status_code in (200, 201)
    except Exception as e:
        print(f"[SMS] Error sending to {clean}: {e}")
        return False


def _send_sms_notification(student_id, status, session_val, time_str, action_tag=None):
    """
    Build the SMS message and send it in a background thread.
    NOW guarded by sms_sent_keys so the same student/session/action
    never receives a duplicate SMS on the same day.

    Message format (matching the school example):
      "Phronesis School: Good day. Gaspar, Althea Mae TIME IN at 7:05 AM, Dec 30, 2026."
    """
    phone = student_phones.get(student_id, "")
    if not phone:
        print(f"[SMS] No phone cached for student {student_id}, skipping SMS.")
        return

    # Determine the SMS dedup key
    if action_tag is None:
        if status == "TIME_OUT":
            action_tag = "OUT"
        elif status == "ABSENT":
            action_tag = "ABSENT"
        else:
            action_tag = "IN"
    sms_key = f"{today_date}:{student_id}:{session_val}:{action_tag}"
    if sms_key in sms_sent_keys:
        print(f"[SMS] Already sent {sms_key}, skipping duplicate SMS.")
        return
    sms_sent_keys.add(sms_key)
    save_scanned_cache()

    # Student name in "Last, First" format, e.g. "Gaspar, Althea Mae"
    student_display = _format_sms_name(student_id)

    # Philippine date/time string, e.g. "7:05 AM, Dec 30, 2026"
    now_dt = ph_now()
    time_part = now_dt.strftime("%I:%M %p").lstrip("0")
    date_part = now_dt.strftime("%b %d, %Y")
    when_str = f"{time_part}, {date_part}"

    if status == "TIME_OUT":
        msg = f"Phronesis School: Good day. {student_display} TIME OUT at {when_str}."
    elif status == "LATE":
        msg = f"Phronesis School: Good day. {student_display} LATE TIME IN at {when_str}."
    elif status == "ABSENT":
        msg = f"Phronesis School: Good day. {student_display} ABSENT at {when_str}."
    else:
        msg = f"Phronesis School: Good day. {student_display} TIME IN at {when_str}."

    threading.Thread(target=send_philsms_sms, args=(phone, msg), daemon=True).start()


INDEX_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Raspberry Pi Attendance Scanner</title>
<style>
  /* --- TRUE FULLSCREEN LAYOUT --- */
  * { box-sizing: border-box; }
  html, body {
    height: 100%; width: 100%; margin: 0; padding: 0;
    background: #000; color: #fff;
    font-family: 'Segoe UI', Arial, sans-serif;
    overflow: hidden;
  }
  .wrap {
    position: fixed;
    inset: 0;
    width: 100vw; height: 100vh;
    display: flex; flex-direction: column;
    padding: 0; gap: 0;
    background: #000;
  }
  .video-box {
    position: absolute;
    inset: 0;                       /* video fills the whole screen */
    width: 100%; height: 100%;
    background: #000;
    overflow: hidden;
    z-index: 1;
  }
  .video-box img {
    width: 100%; height: 100%;
    object-fit: cover;              /* fill the whole screen, no half-capture */
    object-position: center center;
    display: block;
  }

  /* --- CENTER FACE INDICATOR (does NOT cover the top OpenCV time bar) --- */
  .face-indicator {
    position: absolute;
    left: 50%;
    top: calc(50% + 18px);          /* nudged below the 36px OpenCV top bar */
    transform: translate(-50%, -50%);
    width: min(46vmin, 380px);
    height: min(46vmin, 380px);
    pointer-events: none;
    z-index: 5;
    display: flex;
    align-items: center;
    justify-content: center;
    transition: opacity 0.25s ease;
  }
  .face-indicator .corner {
    position: absolute;
    width: 46px; height: 46px;
    border: 4px solid #3ddc84;
    border-radius: 10px;
    box-shadow: 0 0 18px rgba(61, 220, 132, 0.55);
  }
  .face-indicator .corner.tl { top: 0; left: 0; border-right: none; border-bottom: none; border-top-left-radius: 18px; }
  .face-indicator .corner.tr { top: 0; right: 0; border-left: none; border-bottom: none; border-top-right-radius: 18px; }
  .face-indicator .corner.bl { bottom: 0; left: 0; border-right: none; border-top: none; border-bottom-left-radius: 18px; }
  .face-indicator .corner.br { bottom: 0; right: 0; border-left: none; border-top: none; border-bottom-right-radius: 18px; }
  .face-indicator .ring {
    width: 62%; height: 62%;
    border: 3px dashed rgba(61, 220, 132, 0.75);
    border-radius: 50%;
    animation: facePulse 1.8s ease-in-out infinite;
  }
  .face-indicator .label {
    position: absolute;
    bottom: -34px;
    left: 50%;
    transform: translateX(-50%);
    background: rgba(0, 0, 0, 0.55);
    color: #9fe3b8;
    font-size: 13px;
    font-weight: 700;
    letter-spacing: 1.2px;
    padding: 6px 14px;
    border-radius: 999px;
    border: 1px solid rgba(61, 220, 132, 0.35);
    white-space: nowrap;
  }
  @keyframes facePulse {
    0%, 100% { transform: scale(0.96); opacity: 0.85; }
    50%      { transform: scale(1.04); opacity: 1; }
  }
  .face-indicator.hidden { opacity: 0; }

  /* --- FULLSCREEN STUDENT RESULT OVERLAY --- */
  #resultOverlay {
    position: fixed; inset: 0; z-index: 200;
    display: none; flex-direction: column; align-items: center; justify-content: center;
    background: radial-gradient(circle at 50% 30%, #123a26 0%, #07130d 60%, #000 100%);
    padding: 24px; box-sizing: border-box;
    animation: fadeIn 0.35s ease-out;
    pointer-events: none;
  }
  #resultOverlay.visible { pointer-events: auto; }
  @keyframes fadeIn { from { opacity: 0; transform: scale(0.97); } to { opacity: 1; transform: scale(1); } }

  #resultOverlay .top-bar {
    position: absolute; top: 0; left: 0; right: 0;
    display: flex; justify-content: space-between; align-items: center;
    padding: 14px 24px; font-size: 15px; color: #9fe3b8;
    background: linear-gradient(180deg, rgba(0,0,0,0.65), rgba(0,0,0,0));
    letter-spacing: 0.5px;
  }
  #resultOverlay .top-bar .brand { font-weight: 700; color: #fff; }

  #resultOverlay .content {
    display: flex; align-items: center; justify-content: center;
    gap: 48px; flex-wrap: wrap; max-width: 1400px; width: 100%;
  }
  #resultOverlay .photo-wrap {
    position: relative;
    width: min(30vw, 320px); height: min(30vw, 320px);   /* SMALLER PICTURE */
    border-radius: 24px; overflow: hidden;
    border: 5px solid #2ecc71;
    box-shadow: 0 0 60px rgba(46, 204, 113, 0.55), 0 0 0 10px rgba(46,204,113,0.12);
    background: #111;
    flex: 0 0 auto;
  }
  #resultOverlay .photo-wrap img {
    width: 100%; height: 100%; object-fit: cover; display: block;
  }
  #resultOverlay .details { display: flex; flex-direction: column; gap: 18px; min-width: 320px; }
  #resultOverlay .student-name {
    font-size: clamp(22px, 3vw, 40px); font-weight: 800; line-height: 1.05;   /* SMALLER NAME TEXT */
    color: #fff; letter-spacing: -0.5px;
  }
  #resultOverlay .student-id { font-size: 14px; color: #9fe3b8; font-weight: 600; }   /* SMALLER ID TEXT */

  #resultOverlay .badge-row { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
  #resultOverlay .badge {
    display: inline-block; padding: 8px 22px; border-radius: 999px;
    font-size: 20px; font-weight: 800; letter-spacing: 1px;
    box-shadow: 0 4px 18px rgba(0,0,0,0.35);
  }
  #resultOverlay .badge.PRESENT { background: #1f8b4c; color: #fff; }
  #resultOverlay .badge.LATE { background: #d98a00; color: #1a1200; }
  #resultOverlay .badge.TIME_OUT { background: #b02a2a; color: #fff; }
  #resultOverlay .badge.ABSENT { background: #6c757d; color: #fff; }
  #resultOverlay .badge.ALREADY_DONE { background: #6c757d; color: #fff; }
  #resultOverlay .session-chip {
    padding: 8px 18px; border-radius: 999px; font-size: 16px; font-weight: 700;
    background: rgba(255,255,255,0.1); color: #cfe9da; border: 1px solid rgba(255,255,255,0.18);
  }

  #resultOverlay .times {
    display: flex; gap: 22px; flex-wrap: wrap; margin-top: 6px;
  }
  #resultOverlay .time-card {
    flex: 1 1 220px; min-width: 220px;
    background: rgba(255,255,255,0.06);
    border: 1px solid rgba(255,255,255,0.14);
    border-radius: 18px; padding: 18px 22px;
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.06);
  }
  #resultOverlay .time-card .label {
    font-size: 14px; letter-spacing: 1.5px; text-transform: uppercase;
    color: #8fb7a2; font-weight: 700; margin-bottom: 6px;
  }
  #resultOverlay .time-card .value {
    font-size: clamp(34px, 3.6vw, 52px); font-weight: 800; color: #fff;
    font-variant-numeric: tabular-nums;
  }
  #resultOverlay .time-card.in .value { color: #6ef0a0; }
  #resultOverlay .time-card.out .value { color: #ff8a8a; }

  #resultOverlay .already-done-box {
    display: none; margin-top: 6px;
    background: rgba(108,117,125,0.25);
    border: 1px solid rgba(255,255,255,0.18);
    border-radius: 18px; padding: 18px 22px;
    font-size: 20px; font-weight: 700; color: #ffd7a8;
  }

  #resultOverlay .footer {
    position: absolute; bottom: 18px; left: 0; right: 0;
    text-align: center; font-size: 13px; color: #7fae94; letter-spacing: 0.4px;
  }

  /* --- BOTTOM CONTROLS OVERLAY (never covered, sits above video) --- */
  .bottom-bar {
    position: fixed;
    left: 0; right: 0; bottom: 0;
    z-index: 20;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 8px;
    padding: 14px 16px 10px;
    background: linear-gradient(180deg, rgba(0,0,0,0) 0%, rgba(0,0,0,0.78) 45%, rgba(0,0,0,0.92) 100%);
    pointer-events: none;            /* let clicks pass unless on controls */
  }
  .bottom-bar .controls,
  .bottom-bar .status {
    pointer-events: auto;
  }
  .controls {
    display: flex; flex-wrap: wrap; gap: 14px;
    justify-content: center; align-items: center;
    width: 100%;
  }
  button {
    padding: 16px 28px; font-size: 18px; font-weight: 800; border: none;
    border-radius: 10px; cursor: pointer; color: #fff; transition: filter 0.15s;
    min-width: 180px;
  }
  button:hover { filter: brightness(1.15); }
  #modeBtn { background: #008cff; }
  #modeBtn.IN { background: #00a000; }
  #modeBtn.OUT { background: #c80000; }
  #editBtn { background: #a05014; }
  #fsBtn { background: #333; }
  #absentBtn { background: #c0392b; }

  .status {
    font-size: 14px; color: #cfe9da; text-align: center;
    text-shadow: 0 1px 3px rgba(0,0,0,0.9);
  }
  #toast {
    position: fixed; top: 16px; left: 50%; transform: translateX(-50%);
    background: #237023; padding: 12px 24px; border-radius: 6px;
    font-weight: bold; display: none; z-index: 300;
  }
</style>
</head>
<body>
<div class="wrap">
  <div class="video-box">
    <img id="stream" src="/video_feed" alt="Camera stream">

    <!-- CENTER FACE INDICATOR (nice UI, does not cover the top time bar) -->
    <div id="faceIndicator" class="face-indicator" aria-hidden="true">
      <div class="corner tl"></div>
      <div class="corner tr"></div>
      <div class="corner bl"></div>
      <div class="corner br"></div>
      <div class="ring"></div>
      <div class="label">ALIGN FACE HERE</div>
    </div>
  </div>

  <!-- BOTTOM BUTTONS OVERLAY -->
  <div class="bottom-bar">
    <div class="controls">
      <button id="modeBtn" onclick="toggleMode()">BUTTON: TIME IN</button>
      <button id="editBtn" onclick="openEdit()">EDIT 4 SESSIONS</button>
      <button id="fsBtn" onclick="goFullscreen()">FULLSCREEN</button>
      <button id="absentBtn" onclick="stopAndAbsent()">STOP & MARK ABSENT</button>
    </div>
    <div class="status" id="status">Loading status...</div>
  </div>
</div>

<!-- FULLSCREEN STUDENT RESULT OVERLAY -->
<div id="resultOverlay">
  <div class="top-bar">
    <span class="brand">ATTENDANCE SCANNER</span>
    <span id="roClock">--:--:--</span>
  </div>
  <div class="content">
    <div class="photo-wrap">
      <img id="roImg" src="" alt="Student picture">
    </div>
    <div class="details">
      <div>
        <div class="student-name" id="roName">—</div>
        <div class="student-id" id="roId"></div>
      </div>
      <div class="badge-row">
        <span class="badge PRESENT" id="roBadge">PRESENT</span>
        <span class="session-chip" id="roSession"></span>
      </div>
      <div class="times" id="roTimes">
        <div class="time-card in">
          <div class="label">Time In</div>
          <div class="value" id="roIn">—</div>
        </div>
        <div class="time-card out">
          <div class="label">Time Out</div>
          <div class="value" id="roOut">—</div>
        </div>
      </div>
      <div class="already-done-box" id="roAlreadyDone">
        Already done attendance for today.
      </div>
    </div>
  </div>
  <div class="footer">Philippine Time (UTC+8) • Scan result</div>
</div>

<!-- FULLSCREEN ABSENT CONFIRMATION OVERLAY -->
<div id="absentOverlay" style="position:fixed;inset:0;z-index:400;display:none;flex-direction:column;align-items:center;justify-content:center;background:rgba(0,0,0,0.92);padding:24px;box-sizing:border-box;pointer-events:auto;">
  <h2 style="margin:0 0 12px;font-size:32px;color:#fff;">Mark ABSENT for unscanned students?</h2>
  <p style="margin:0 0 24px;color:#aaa;text-align:center;max-width:700px;">
    This will mark every student who was <b>not scanned today</b> as <b style="color:#ffb3b3;">ABSENT</b>
    and send an SMS notification (PRESENT / ABSENT / LATE). This action cannot be undone.
  </p>
  <div style="display:flex;gap:16px;">
    <button style="background:#c0392b;padding:14px 28px;font-size:16px;" onclick="confirmAbsent()">YES, MARK ABSENT</button>
    <button style="background:#555;padding:14px 28px;font-size:16px;" onclick="closeAbsentOverlay()">Cancel</button>
  </div>
</div>

<div id="toast"></div>

<script>
let currentMode = "IN";
let overlayHideTimer = null;
let lastScanTimestamp = 0;
let serverPhTime = "";

function showToast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.style.display = "block";
  setTimeout(() => { t.style.display = "none"; }, 3000);
}

function goFullscreen() {
  const el = document.documentElement;
  if (!document.fullscreenElement) {
    (el.requestFullscreen || el.webkitRequestFullscreen || el.msRequestFullscreen).call(el);
  } else {
    (document.exitFullscreen || document.webkitExitFullscreen || document.msExitFullscreen).call(document);
  }
}

function toggleMode() {
  fetch("/api/toggle_mode", { method: "POST" })
    .then(r => r.json())
    .then(d => {
      currentMode = d.mode;
      const btn = document.getElementById("modeBtn");
      btn.className = d.mode;
      btn.textContent = d.mode === "IN" ? "BUTTON: TIME IN" : "BUTTON: TIME OUT";
    });
}

function openEdit() {
  fetch("/api/sessions")
    .then(r => r.json())
    .then(d => {
      const s = d.sessions;
      let html = "<h3 style='margin-top:0'>Edit 4 Sessions Time</h3>";
      html += "<table border='1' cellpadding='6' style='border-collapse:collapse;color:#fff;'>";
      html += "<tr><th>Session</th><th>Start</th><th>End</th><th>Late After</th></tr>";
      s.forEach((sess, i) => {
        html += `<tr>
          <td>${sess.label || sess.name}</td>
          <td><input id="st_${i}" value="${sess.start}" size="10"></td>
          <td><input id="en_${i}" value="${sess.end}" size="10"></td>
          <td><input id="lt_${i}" value="${sess.late_after}" size="10"></td>
        </tr>`;
      });
      html += "</table>";
      html += "<p style='font-size:12px;color:#aaa;'>Use HH:MM:SS format.</p>";
      html += "<button style='background:#1f8b4c;margin-right:8px' onclick='saveSessions()'>Save</button> <button style='background:#555' onclick='closeEdit()'>Cancel</button>";

      const div = document.createElement("div");
      div.id = "editModal";
      div.style.cssText = "position:fixed;inset:0;background:rgba(0,0,0,0.8);display:flex;align-items:center;justify-content:center;z-index:250;";
      div.innerHTML = "<div style='background:#1b242c;padding:22px;border-radius:12px;'>" + html + "</div>";
      document.body.appendChild(div);
    });
}

function closeEdit() {
  const m = document.getElementById("editModal");
  if (m) m.remove();
}

function saveSessions() {
  const data = [];
  for (let i = 0; i < 4; i++) {
    data.push({
      start: document.getElementById("st_" + i).value.trim(),
      end: document.getElementById("en_" + i).value.trim(),
      late_after: document.getElementById("lt_" + i).value.trim()
    });
  }
  fetch("/api/sessions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ sessions: data })
  })
    .then(r => r.json())
    .then(d => {
      if (d.status === "success") {
        showToast("4-session schedule updated!");
        closeEdit();
      } else {
        alert("Error: " + d.message);
      }
    });
}

// --- STOP & MARK ABSENT FLOW ---
function stopAndAbsent() {
  const ov = document.getElementById("absentOverlay");
  ov.style.display = "flex";
  if (!document.fullscreenElement) goFullscreen();
}

function closeAbsentOverlay() {
  document.getElementById("absentOverlay").style.display = "none";
}

function confirmAbsent() {
  closeAbsentOverlay();
  fetch("/api/mark_absent", { method: "POST" })
    .then(r => r.json())
    .then(d => {
      if (d.status === "success") {
        showToast("Marked ABSENT: " + d.marked_count + " student(s)");
        alert("ABSENT marking complete.\\n\\nMarked: " + d.marked_count + "\\nAlready present/late: " + d.present_count + "\\nFailed: " + d.failed_count);
      } else {
        alert("Error: " + d.message);
      }
    });
}

// --- FULLSCREEN STUDENT RESULT OVERLAY ---
function showResultOverlay(info) {
  const overlay = document.getElementById("resultOverlay");
  const img = document.getElementById("roImg");
  const nameEl = document.getElementById("roName");
  const idEl = document.getElementById("roId");
  const badge = document.getElementById("roBadge");
  const sessEl = document.getElementById("roSession");
  const inEl = document.getElementById("roIn");
  const outEl = document.getElementById("roOut");
  const timesEl = document.getElementById("roTimes");
  const alreadyBox = document.getElementById("roAlreadyDone");

  nameEl.textContent = info.name || ("Student " + info.student_id);
  idEl.textContent = "ID: " + (info.student_id || "—");

  const isAlreadyDone = !!info.already_done;
  if (isAlreadyDone) {
    badge.textContent = "ALREADY DONE";
    badge.className = "badge ALREADY_DONE";
    timesEl.style.display = "none";
    alreadyBox.style.display = "block";
  } else {
    badge.textContent = info.status || "";
    badge.className = "badge " + (info.status || "PRESENT");
    timesEl.style.display = "flex";
    alreadyBox.style.display = "none";
    inEl.textContent = info.time_in || "—";
    outEl.textContent = info.time_out || "—";
  }

  sessEl.textContent = info.session ? ("Session: " + info.session) : "";

  if (info.image_url) {
    img.src = info.image_url + "?t=" + Date.now();
    img.style.display = "block";
  } else {
    img.style.display = "none";
  }

  overlay.style.display = "flex";
  overlay.classList.add("visible");

  if (overlayHideTimer) clearTimeout(overlayHideTimer);
  overlayHideTimer = setTimeout(() => {
    overlay.style.display = "none";
    overlay.classList.remove("visible");
  }, 10000);
}

// Use the server-provided PH time (12-hour format) for the overlay clock.
function updateClock() {
  const el = document.getElementById("roClock");
  if (!el) return;
  if (serverPhTime) {
    el.textContent = "PH " + serverPhTime;
  } else {
    const now = new Date();
    const phMs = now.getTime() + (now.getTimezoneOffset() * 60000) + (8 * 3600000);
    const ph = new Date(phMs);
    let h = ph.getHours();
    const ampm = h >= 12 ? "PM" : "AM";
    h = h % 12; if (h === 0) h = 12;
    const hh = String(h).padStart(2, "0");
    const mm = String(ph.getMinutes()).padStart(2, "0");
    const ss = String(ph.getSeconds()).padStart(2, "0");
    el.textContent = "PH " + hh + ":" + mm + ":" + ss + " " + ampm;
  }
}

setInterval(updateClock, 1000);
updateClock();

// Poll status + last scan every 1 second
setInterval(() => {
  fetch("/api/status")
    .then(r => r.json())
    .then(d => {
      serverPhTime = d.time;
      updateClock();
      document.getElementById("status").textContent =
        "Session: " + d.session + " | PH Time: " + d.time + " | Mode: " + d.mode;
      if (d.mode !== currentMode) {
        currentMode = d.mode;
        const btn = document.getElementById("modeBtn");
        btn.className = d.mode;
        btn.textContent = d.mode === "IN" ? "BUTTON: TIME IN" : "BUTTON: TIME OUT";
      }
    });

  fetch("/api/last_scan")
    .then(r => r.json())
    .then(d => {
      if (d && d.timestamp && d.timestamp !== lastScanTimestamp) {
        lastScanTimestamp = d.timestamp;
        showResultOverlay(d);
      }
    })
    .catch(() => {});
}, 1000);

// Try to enter fullscreen automatically on load, and again on first user interaction.
function tryAutoFullscreen() {
  const el = document.documentElement;
  try {
    if (!document.fullscreenElement) {
      const p = (el.requestFullscreen || el.webkitRequestFullscreen || el.msRequestFullscreen).call(el);
      if (p && p.catch) p.catch(() => {});
    }
  } catch (e) {}
}
window.addEventListener("load", () => {
  tryAutoFullscreen();
  setTimeout(tryAutoFullscreen, 300);
});
document.addEventListener("click", function once() {
  tryAutoFullscreen();
  document.removeEventListener("click", once);
}, { once: true });
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(INDEX_HTML)


@app.route("/api/status")
def api_status():
    now_dt = ph_now()
    curr_sess, _ = get_current_session_info(now_dt)
    return jsonify({
        "session": curr_sess,
        "time": now_dt.strftime("%I:%M:%S %p"),
        "mode": scan_modes[scan_mode_index],
    })


@app.route("/api/last_scan")
def api_last_scan():
    """Return the most recent scan info for the on-screen student panel."""
    info = dict(last_scan_info)
    if info.get("student_id"):
        info["image_url"] = _student_image_url(info["student_id"])
    return jsonify(info)


@app.route("/student_image/<student_id>")
def student_image(student_id):
    """Serve a student's face image file for the on-screen panel."""
    path = student_images.get(student_id)
    if not path or not os.path.exists(path):
        return ("", 404)
    ext = os.path.splitext(path)[1].lower()
    mime = "image/jpeg"
    if ext == ".png":
        mime = "image/png"
    elif ext == ".gif":
        mime = "image/gif"
    elif ext == ".webp":
        mime = "image/webp"
    with open(path, "rb") as f:
        data = f.read()
    return Response(data, mimetype=mime)


@app.route("/api/toggle_mode", methods=["POST"])
def api_toggle_mode():
    global scan_mode_index
    scan_mode_index = (scan_mode_index + 1) % len(scan_modes)
    print(f"[UI] Scan mode switched to: {scan_modes[scan_mode_index]}")
    return jsonify({"mode": scan_modes[scan_mode_index]})


@app.route("/api/sync_db", methods=["POST"])
def api_sync_db():
    sync_attendance_from_api(quiet=False)
    last_scan_time.clear()
    return jsonify({"status": "success", "message": "Attendance synced from API."})


@app.route("/api/sessions", methods=["GET"])
def api_get_sessions():
    return jsonify({"status": "success", "sessions": session_schedules})


@app.route("/api/sessions", methods=["POST"])
def api_set_sessions():
    global session_schedules
    data = request.get_json(silent=True) or {}
    new_sessions = data.get("sessions", [])
    if len(new_sessions) != 4:
        return jsonify({"status": "error", "message": "Exactly 4 sessions required."}), 400

    updated = []
    for i, new_s in enumerate(new_sessions):
        try:
            st_val = new_s["start"].strip()
            en_val = new_s["end"].strip()
            lt_val = new_s["late_after"].strip()
            for val in (st_val, en_val, lt_val):
                datetime.strptime(val, "%H:%M:%S")
        except Exception:
            return jsonify({"status": "error", "message": "Invalid HH:MM:SS format."}), 400

        base = dict(session_schedules[i])
        base["start"] = st_val
        base["end"] = en_val
        base["late_after"] = lt_val
        updated.append(base)

    session_schedules = updated
    save_session_schedules(session_schedules)
    return jsonify({"status": "success", "message": "Sessions updated."})


# --- STOP & MARK ABSENT FOR UNSCANNED STUDENTS ---
@app.route("/api/mark_absent", methods=["POST"])
def api_mark_absent():
    """
    Mark every student who was NOT scanned today as ABSENT.
    FIXED: SMS is now ALWAYS attempted for each missing student
    (deduped by sms_sent_keys), regardless of already_completed flags.
    """
    now_dt = ph_now()
    curr_sess, _ = get_current_session_info(now_dt)
    scan_time_str = now_dt.strftime("%I:%M:%S %p")

    all_ids = set(known_student_ids) | set(student_names.keys())
    already_present = set(checked_in_students)
    missing_ids = sorted(all_ids - already_present)

    marked_count = 0
    failed_count = 0
    already_count = 0

    for sid in missing_ids:
        checked_in_students.add(sid)
        scan_key = f"{today_date}:{sid}:{curr_sess}:IN"
        completed_scan_keys.add(scan_key)

        try:
            payload = {
                "action": "log_attendance",
                "student_id": sid,
                "status": "ABSENT",
                "session": curr_sess,
                "sname": student_names.get(sid, ""),
            }
            resp = make_api_request(API_URL, payload)
            try:
                res = resp.json()
                if res.get("status") == "success":
                    if res.get("already_completed") or res.get("already_logged"):
                        already_count += 1
                        print(f"[ABSENT] {sid} -> already completed today")
                    else:
                        marked_count += 1
                    # FIXED: ALWAYS send ABSENT SMS (deduped by sms_sent_keys)
                    _send_sms_notification(sid, "ABSENT", curr_sess, scan_time_str, action_tag="ABSENT")
                else:
                    failed_count += 1
                    # Even if the PHP returned an error, still try to send the ABSENT SMS
                    # (the student is missing from scanning; parent should be notified).
                    _send_sms_notification(sid, "ABSENT", curr_sess, scan_time_str, action_tag="ABSENT")
                print(f"[ABSENT] {sid} -> {res.get('message')}")
            except ValueError:
                failed_count += 1
                print(f"[ABSENT] {sid} -> non-JSON response")
                _send_sms_notification(sid, "ABSENT", curr_sess, scan_time_str, action_tag="ABSENT")
        except Exception as e:
            failed_count += 1
            print(f"[ABSENT] {sid} -> API error: {e}")
            # Even on API error, still notify the parent
            _send_sms_notification(sid, "ABSENT", curr_sess, scan_time_str, action_tag="ABSENT")

    save_scanned_cache()

    return jsonify({
        "status": "success",
        "message": f"Marked ABSENT for {marked_count} student(s).",
        "marked_count": marked_count,
        "present_count": len(already_present),
        "failed_count": failed_count,
        "already_count": already_count,
        "missing_ids": missing_ids,
    })


def _handle_recognized_face(student_id, now_dt):
    """Process a recognized face: check DB first, then log attendance only if not done."""
    global last_scan_info, scan_done_banner, scan_done_banner_until

    selected_mode = scan_modes[scan_mode_index]
    today_date_local = now_dt.strftime("%Y-%m-%d")
    session_val, is_late = get_current_session_info(now_dt)

    # Modes are only "IN" or "OUT".
    if selected_mode == "IN":
        do_time_in = True
    else:
        do_time_in = False

    action_tag = "IN" if do_time_in else "OUT"
    scan_key = f"{today_date_local}:{student_id}:{session_val}:{action_tag}"

    # Prevent scanning over and over once this scan action is already done for this session
    if scan_key in completed_scan_keys:
        return

    current_time = time.time()

    if student_id in last_scan_time and (current_time - last_scan_time[student_id] <= COOLDOWN_SECONDS):
        return

    last_scan_time[student_id] = current_time
    scan_time_str = now_dt.strftime("%I:%M:%S %p")

    if do_time_in:
        status = "LATE" if is_late else "PRESENT"
        print(f"[MATCH FOUND - TIME IN ({session_val})] Student ID: {student_id} ({status}) at {scan_time_str}.")
    else:
        status = "TIME_OUT"
        print(f"[MATCH FOUND - TIME OUT ({session_val})] Student ID: {student_id} at {scan_time_str}.")

    def _send_log_and_handle_response():
        """Send to PHP API; only update state + SMS if the server did NOT say already_completed."""
        global last_scan_info, scan_done_banner, scan_done_banner_until
        payload = {
            "action": "log_attendance",
            "student_id": student_id,
            "status": status,
            "session": session_val,
            "sname": _format_full_name(student_id),
        }
        try:
            resp = make_api_request(API_URL, payload)
            print(f"[DEBUG] Attendance HTTP: {resp.status_code}")
            try:
                res = resp.json()
            except ValueError:
                print("[API ERROR]: Server returned non-JSON (Bypass failed or blocked).")
                return

            print(f"[API RESPONSE]: {res.get('message')}")

            already = bool(res.get("already_completed")) or bool(res.get("already_logged"))
            if res.get("status") == "error" and already:
                # Already done / already checked in -> DO NOT send SMS, show ALREADY DONE
                completed_scan_keys.add(scan_key)
                save_scanned_cache()
                scan_done_banner = f"ALREADY DONE: {_format_full_name(student_id)}"
                scan_done_banner_until = time.time() + 4.0

                prev = dict(last_scan_info)
                last_scan_info = {
                    "student_id": student_id,
                    "name": _get_student_display_name(student_id),
                    "status": "ALREADY_DONE",
                    "session": session_val,
                    "time_in": prev.get("time_in", "") if prev.get("student_id") == student_id else "",
                    "time_out": prev.get("time_out", "") if prev.get("student_id") == student_id else "",
                    "timestamp": time.time(),
                    "already_done": True,
                }
                print(f"[ALREADY DONE] Student {student_id} already completed today; SMS skipped.")
                return

            # Server accepted the log
            if do_time_in:
                checked_in_students.add(student_id)
                timed_out_students.discard(student_id)
            else:
                timed_out_students.add(student_id)
                checked_in_students.add(student_id)

            completed_scan_keys.add(scan_key)
            save_scanned_cache()

            scan_done_banner = f"SCAN DONE: {_format_full_name(student_id)} ({status} - {session_val})"
            scan_done_banner_until = time.time() + 4.0

            prev = dict(last_scan_info)
            if prev.get("student_id") == student_id and prev.get("session") == session_val:
                time_in_val = prev.get("time_in") or (scan_time_str if do_time_in else "")
                time_out_val = scan_time_str if not do_time_in else prev.get("time_out") or ""
            else:
                time_in_val = scan_time_str if do_time_in else ""
                time_out_val = scan_time_str if not do_time_in else ""

            last_scan_info = {
                "student_id": student_id,
                "name": _get_student_display_name(student_id),
                "status": status,
                "session": session_val,
                "time_in": time_in_val,
                "time_out": time_out_val,
                "timestamp": time.time(),
                "already_done": False,
            }

            # Send SMS only after a fresh, successful log
            _send_sms_notification(student_id, status, session_val, scan_time_str, action_tag=action_tag)

        except Exception as api_err:
            print(f"[API ERROR]: {api_err}")

    threading.Thread(target=_send_log_and_handle_response, daemon=True).start()


# --- FAST SCAN: cache face encodings per detected box to avoid re-encoding ---
_recent_face_cache = {}   # box_tuple -> (encoding, timestamp)
_RECENT_FACE_CACHE_TTL = 0.6


def _recognize_from_frame(frame):
    """
    Fast recognition on a single frame.
    Returns list of matched student_ids (possibly duplicates removed).
    """
    global _recent_face_cache

    # FAST: 0.25 scale is ~1.5x faster than 0.2 while keeping accuracy
    small_frame = cv2.resize(frame, (0, 0), fx=0.25, fy=0.25)
    rgb_small_frame = cv2.cvtColor(small_frame, cv2.COLOR_BGR2RGB)

    # FAST: upsample=1 is the fastest HOG setting that still detects frontal faces
    face_locations = face_recognition.face_locations(
        rgb_small_frame, number_of_times_to_upsample=1, model="hog"
    )

    if not face_locations:
        # Clear stale cache entries occasionally
        if _recent_face_cache:
            now_ts = time.time()
            _recent_face_cache = {
                k: v for k, v in _recent_face_cache.items()
                if (now_ts - v[1]) <= _RECENT_FACE_CACHE_TTL
            }
        return []

    matched_ids = []
    now_ts = time.time()

    for loc in face_locations:
        cached = _recent_face_cache.get(loc)
        if cached and (now_ts - cached[1]) <= _RECENT_FACE_CACHE_TTL:
            face_encoding = cached[0]
        else:
            encs = face_recognition.face_encodings(rgb_small_frame, [loc])
            if not encs:
                continue
            face_encoding = encs[0]
            _recent_face_cache[loc] = (face_encoding, now_ts)

        if not known_face_encodings:
            continue

        matches = face_recognition.compare_faces(
            known_face_encodings, face_encoding, tolerance=0.5
        )
        face_distances = face_recognition.face_distance(
            known_face_encodings, face_encoding
        )

        if len(face_distances) > 0:
            best_match_index = np.argmin(face_distances)
            if matches[best_match_index]:
                matched_ids.append(known_student_ids[best_match_index])

    # Remove duplicates while preserving order
    seen = set()
    unique_ids = []
    for sid in matched_ids:
        if sid not in seen:
            seen.add(sid)
            unique_ids.append(sid)
    return unique_ids


def process_frame(frame):
    """Run face recognition on a frame and return (banner_text, updated_frame)."""
    global frame_count, last_auto_sync_time, scan_done_banner, scan_done_banner_until

    if (time.time() - last_auto_sync_time) >= AUTO_SYNC_INTERVAL_SECONDS:
        last_auto_sync_time = time.time()
        threading.Thread(target=sync_attendance_from_api, args=(True,), daemon=True).start()

    frame_count += 1
    banner_active = scan_done_banner if time.time() < scan_done_banner_until else ""

    # FAST: recognize on every frame at 0.25 scale with cache
    matched_ids = _recognize_from_frame(frame)

    if matched_ids:
        now_dt = ph_now()
        for student_id in matched_ids:
            _handle_recognized_face(student_id, now_dt)

    return banner_active, frame


def generate_frames():
    """Generator that yields JPEG frames for the MJPEG stream."""
    global video_capture, consecutive_read_failures

    while True:
        if video_capture is None or not video_capture.isOpened():
            video_capture = open_camera()

        ret, frame = (False, None)
        if video_capture is not None:
            ret, frame = video_capture.read()

        if not ret or frame is None or frame.size == 0:
            consecutive_read_failures += 1
            print(f"[ERROR] Cannot read from camera. (Attempt {consecutive_read_failures}/{MAX_READ_FAILURES})")
            if consecutive_read_failures >= MAX_READ_FAILURES:
                if video_capture is not None:
                    video_capture.release()
                video_capture = open_camera()
                consecutive_read_failures = 0
                if video_capture is None:
                    print("[ERROR] Camera device unavailable. Check connection, permissions, or camera index.")
                    break
            time.sleep(0.1)
            continue

        consecutive_read_failures = 0

        banner_active, processed_frame = process_frame(frame)
        display_frame = processed_frame.copy()
        draw_controls_overlay(display_frame, banner_text=banner_active)

        ok, jpeg = cv2.imencode(".jpg", display_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
        if not ok:
            continue

        yield (b"--frame\r\n"
               b"Content-Type: image/jpeg\r\n\r\n" + jpeg.tobytes() + b"\r\n")


@app.route("/video_feed")
def video_feed():
    return Response(
        generate_frames(),
        mimetype="multipart/x-mixed-replace; boundary=frame"
    )


if __name__ == "__main__":
    video_capture = open_camera()
    print("[INFO] Flask scanner starting on http://0.0.0.0:5000")
    print("[INFO] Keyboard shortcuts (in the web UI): use the buttons on screen.")
    print("[INFO] Press Ctrl+C to stop the server.")
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
