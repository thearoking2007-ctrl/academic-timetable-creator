print("Application initialization started (waiting for Gunicorn/Gevent)...")
import sys
print(f"Python Version: {sys.version}")

from flask import Flask, send_file, send_from_directory, session, request, jsonify, make_response
from flask_socketio import SocketIO, emit
import os, json, threading, datetime, random, smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from db import load_all_dbs, load_db, save_db, clear_db

# ─── SMTP EMAIL CONFIGURATION ───────────────────────────────────────
SMTP_SENDER = os.environ.get("SMTP_SENDER", "")
SMTP_APP_PASSWORD = os.environ.get("SMTP_APP_PASSWORD", "")

# In-memory OTP store: email -> { code, expires_at, purpose }
OTP_STORE: dict = {}

def send_otp_email(to_email: str, otp_code: str, purpose: str = "verify") -> bool:
    """Send a 6-digit OTP to the given email address. Returns True on success."""
    subject_map = {
        "register": "Your Registration OTP - Academic Timetable Creator",
        "change_password": "Password Change OTP - Academic Timetable Creator",
        "change_email": "Email Change OTP - Academic Timetable Creator",
    }
    subject = subject_map.get(purpose, "Your OTP Code")

    body = f"""\
Your One-Time Password (OTP) is:

    {otp_code}

This code expires in 10 minutes. Do not share it with anyone.

If you did not request this, please ignore this email.
— Academic Timetable Creator"""

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = SMTP_SENDER
    msg["To"] = to_email
    msg.attach(MIMEText(body, "plain"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=10) as server:
            server.login(SMTP_SENDER, SMTP_APP_PASSWORD)
            server.sendmail(SMTP_SENDER, to_email, msg.as_string())
        print(f"OTP {otp_code} sent to {to_email} (purpose={purpose})")
        return True
    except Exception as e:
        print(f"Failed to send OTP email: {e}")
        return False

import firebase_admin
from firebase_admin import credentials, messaging

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'change-me-in-production')
# SameSite=Lax works for both localhost (http) and ngrok (https).
# SameSite=None requires Secure=True — browsers silently drop None+Secure=False cookies.
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('RENDER', False)
app.config['SESSION_COOKIE_HTTPONLY'] = True
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='gevent')

# Initialize Firebase Admin SDK
# On Render: reads from FIREBASE_CREDENTIALS_JSON environment variable
# Locally: reads from firebase-adminsdk.json file
FIREBASE_KEY_PATH = "firebase-adminsdk.json"
_firebase_initialized = False
try:
    firebase_creds_json = os.environ.get('FIREBASE_CREDENTIALS_JSON')
    if firebase_creds_json:
        import json as _json
        cred_dict = _json.loads(firebase_creds_json)
        cred = credentials.Certificate(cred_dict)
        firebase_admin.initialize_app(cred)
        _firebase_initialized = True
        print("Firebase Admin SDK initialized from environment variable.")
    elif os.path.exists(FIREBASE_KEY_PATH):
        cred = credentials.Certificate(FIREBASE_KEY_PATH)
        firebase_admin.initialize_app(cred)
        _firebase_initialized = True
        print("Firebase Admin SDK initialized from local file.")
    else:
        print(f"Warning: No Firebase credentials found. Push notifications and Firestore will be disabled.")
except Exception as e:
    print(f"Failed to initialize Firebase Admin SDK: {e}")


@app.after_request
def add_cors_headers(response):
    origin = request.headers.get('Origin', '')
    
    allowed = origin if origin else 'null'
    response.headers['Access-Control-Allow-Origin'] = allowed
    response.headers['Access-Control-Allow-Credentials'] = 'true'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, ngrok-skip-browser-warning, X-Staff-Token'
    return response

@app.route('/api/options', methods=['OPTIONS'])
def options_handler():
    return '', 200

# Handle preflight for all routes
@app.before_request
def handle_preflight():
    if request.method == 'OPTIONS':
        response = make_response()
        origin = request.headers.get('Origin', '')
        response.headers['Access-Control-Allow-Origin'] = origin if origin else 'null'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, ngrok-skip-browser-warning, X-Staff-Token'
        return response

# Persistent storage — loaded from database.json on startup
server_states = load_all_dbs()
def get_school_state(school_id):
    if not school_id: school_id = 'default'
    if school_id not in server_states:
        server_states[school_id] = load_db(school_id)
    return server_states[school_id]

connected_clients: dict = {}  # sid -> user info
USERS: dict = {}
fcm_tokens: dict = {}
APP_TOKENS: dict = {}

# ─── PERIOD REMINDER BACKGROUND THREAD ──────────────────────────────
_reminded_today = set()  # tracks (staffId, periodNum, date) already notified

def _build_period_times(schedule, periods_per_day):
    """Mirrors the client-side buildPeriodTimes logic. Returns [(period_num, start_min)] for non-break slots."""
    if not schedule or not schedule.get('startTime'):
        h, m, dur = 8, 30, 50
    else:
        h, m = map(int, schedule['startTime'].split(':'))
        dur = int(schedule.get('periodDuration', 50))

    cur = h * 60 + m
    breaks = schedule.get('breaks', []) if schedule else []
    result = []
    for i in range(1, (periods_per_day or 6) + 1):
        result.append((i, cur))
        cur += dur
        brk = next((b for b in breaks if b.get('afterPeriod') == i), None)
        if brk:
            cur += int(brk.get('duration', 0))
    return result

def period_reminder_loop():
    """Runs every 60 s; sends FCM push 5 min before a period starts."""
    global _reminded_today
    DAY_MAP = {0:'sun',1:'mon',2:'tue',3:'wed',4:'thu',5:'fri',6:'sat'}
    while True:
        try:
            now = datetime.datetime.now()
            cur_min = now.hour * 60 + now.minute
            today_code = DAY_MAP[now.weekday() if now.weekday() < 6 else 6]  # 0=Mon in Python weekday()
            # Python weekday(): Mon=0 … Sun=6 — remap to Sun=0 … Sat=6
            PY_TO_APP = {6:'sun',0:'mon',1:'tue',2:'wed',3:'thu',4:'fri',5:'sat'}
            today_code = PY_TO_APP[now.weekday()]
            today_str = now.strftime('%Y-%m-%d')

            # Reset reminder set at midnight
            if cur_min == 0:
                _reminded_today = set()

            for school_id, state in server_states.items():
                sched_cfg    = state.get('periodSchedule', {})
                periods_num  = state.get('periodsPerDay', 6)
                period_times = _build_period_times(sched_cfg, periods_num)
                staff_sched  = state.get('staffSchedule', {})
                staff_list   = state.get('staff', [])

                for staff_id, entries in staff_sched.items():
                    if not isinstance(entries, list):
                        continue
                    for entry in entries:
                        if entry.get('day', '').lower()[:3] != today_code:
                            continue
                        pnum = entry.get('period')
                        if pnum is None:
                            continue

                        # Find start_min for this period
                        slot = next((s for s in period_times if s[0] == pnum), None)
                        if not slot:
                            continue
                        start_min = slot[1]
                        mins_until = start_min - cur_min

                        # Fire exactly once in the 5-min window (4 < mins_until <= 5)
                        key = (school_id, staff_id, pnum, today_str)
                        if 4 < mins_until <= 5 and key not in _reminded_today:
                            _reminded_today.add(key)

                            # Resolve username from USERS
                            target_username = None
                            for uname, udata in USERS.items():
                                if udata.get('staffId') == staff_id and udata.get('schoolId', 'default') == school_id:
                                    target_username = uname
                                    break

                            if not target_username or target_username not in fcm_tokens:
                                continue

                            subj = entry.get('subjectName', 'Class')
                            grp  = entry.get('groupKey', '')
                            body = f"P{pnum} {subj}{(' (' + grp + ')') if grp else ''} starts in 5 minutes!"

                            try:
                                entry = fcm_tokens[target_username]
                                raw_tok = entry.get('token') if isinstance(entry, dict) else entry
                                msg = messaging.Message(
                                    notification=messaging.Notification(
                                        title="⏰ Upcoming Period",
                                        body=body
                                    ),
                                    token=raw_tok
                                )
                                messaging.send(msg)
                                print(f"[Reminder] Sent 5-min reminder to {target_username} for P{pnum} {subj}")
                            except Exception as e:
                                print(f"[Reminder] Failed to send reminder to {target_username}: {e}")

        except Exception as e:
            print(f"[Reminder] Unexpected error: {e}")
        threading.Event().wait(60)  # sleep 60 seconds

# Start the background reminder daemon
_reminder_thread = threading.Thread(target=period_reminder_loop, daemon=True)
_reminder_thread.start()
print("Period reminder background thread started.")


# ─── USER CREDENTIALS ───────────────────────────────────────────────


# Default built-in users (always included)
DEFAULT_USERS = {
    "AROKING": {"password": "aro@0103", "role": "admin",  "staffId": None, "schoolId": "default"}
}

def load_users():
    '''Load users from Firestore'''
    from firebase_admin import firestore
    try:
        db = firestore.client()
        doc = db.collection('app_config').document('users').get()
        if doc.exists:
            data = json.loads(doc.to_dict().get('payload', '{}'))
            # Combine with defaults
            for k, v in DEFAULT_USERS.items():
                if k not in data:
                    data[k] = v
            return data
    except Exception as e:
        print(f"Error loading users from firestore: {e}")
    return DEFAULT_USERS.copy()

def save_users(users):
    """Save user credentials to JSON."""
    to_save = {u: d for u, d in users.items() if u not in DEFAULT_USERS}
    try:
        with open(USERS_FILE, 'w') as f:
            json.dump(to_save, f, indent=4)
    except Exception as e:
        print(f"Error saving users: {e}")

USERS = load_users()

# ─── STATIC FILE ROUTES ─────────────────────────────────────────────
@app.route('/')
@app.route('/index.html')
def index():
    return send_file('index.html')

@app.route('/register.html')
def register_page():
    return send_file('register.html')

@app.route('/staff')
def staff_portal():
    return send_file('staff.html')

@app.route('/js/<path:filename>')
def serve_js(filename):
    return send_from_directory('js', filename)

@app.route('/css/<path:filename>')
def serve_css(filename):
    return send_from_directory('css', filename)

def current_school_id():
    token_user = get_token_user()
    if token_user: return token_user.get('schoolId', 'default')
    return session.get('school_id', 'default')

def get_token_user():
    """Validates the optional X-Staff-Token header and returns the associated user context."""
    auth_header = request.headers.get('X-Staff-Token')
    if auth_header and auth_header in APP_TOKENS:
        return APP_TOKENS[auth_header]
    return None

# ─── FCM DEVICE REGISTRATION ─────────────────────────────────────────


def load_fcm_tokens():
    from firebase_admin import firestore
    try:
        db = firestore.client()
        doc = db.collection('app_config').document('fcm_tokens').get()
        if doc.exists:
            return json.loads(doc.to_dict().get('payload', '{}'))
    except Exception:
        pass
    return {}
    return {}

def save_fcm_tokens(tokens):
    try:
        with open(FCM_TOKENS_FILE, 'w') as f:
            json.dump(tokens, f, indent=4)
    except Exception as e:
        print(f"Error saving FCM tokens: {e}")

fcm_tokens = load_fcm_tokens()

@app.route('/api/register-device', methods=['POST'])
def register_device():
    """Accepts an FCM token from the client and maps it to their login session."""
    data = request.json or {}
    token = data.get('fcmToken')
    
    if not token:
        return jsonify({"error": "No token provided"}), 400

    token_user = get_token_user()
    username = None
    school_id_for_token = 'default'
    if token_user:
        username = token_user.get('username')
        school_id_for_token = token_user.get('schoolId', 'default')
    elif 'username' in session:
        username = session['username']
        school_id_for_token = session.get('school_id', 'default')
        
    if not username:
        return jsonify({"error": "Not authenticated"}), 401
    
    # Remove this FCM token from any other user who previously had it
    stale_users = [u for u, v in fcm_tokens.items() if (v.get('token') if isinstance(v, dict) else v) == token and u != username]
    for u in stale_users:
        fcm_tokens.pop(u, None)
        print(f"Removed stale FCM token from user {u} (now belongs to {username})")

    # Store token with school scope
    fcm_tokens[username] = {"token": token, "schoolId": school_id_for_token}
    save_fcm_tokens(fcm_tokens)
    
    print(f"Registered FCM token for user {username} (school: {school_id_for_token})")
    return jsonify({"success": True})

# ─── AUTHENTICATION API ─────────────────────────────────────────────


def load_tokens():
    from firebase_admin import firestore
    try:
        db = firestore.client()
        doc = db.collection('app_config').document('tokens').get()
        if doc.exists:
            return json.loads(doc.to_dict().get('payload', '{}'))
    except Exception:
        pass
    return {}

def save_tokens(tokens):
    try:
        with open(TOKENS_FILE, 'w') as f:
            json.dump(tokens, f, indent=2)
    except Exception as e:
        print(f"Error saving tokens: {e}")

APP_TOKENS = load_tokens()

@app.route('/api/login', methods=['POST'])
def login():
    data = request.json or {}
    identifier = data.get('username', '').strip()  # can be username or email
    password = data.get('password', '')
    device_name = data.get('device_name', 'Unknown Device')

    # Try direct username lookup first
    user = USERS.get(identifier)
    username = identifier

    # If not found by username, try matching by email
    if not user:
        for uname, udata in USERS.items():
            if (udata.get('email') or '').lower() == identifier.lower():
                user = udata
                username = uname
                break

    if user and user['password'] == password:
        session['role']        = user['role']
        session['username']    = username
        session['device_name'] = device_name
        session['staffId']     = user.get('staffId')
        session['school_id']   = user.get('schoolId', 'default')
        session['adminDept']   = user.get('adminDept')
        return jsonify({
            "success":  True,
            "role":     user['role'],
            "staffId":  user.get('staffId'),
            "schoolId": user.get('schoolId', 'default'),
            "username": username,
            "adminDept": user.get('adminDept')
        })
    return jsonify({"success": False, "message": "Invalid credentials"}), 401

@app.route('/api/app-login', methods=['POST'])
def app_login():
    """Token-based login for Android WebView (no cookies needed)."""
    import hashlib, time
    data = request.json or {}
    username = data.get('username', '')
    password = data.get('password', '')
    user = USERS.get(username)
    if user and user['password'] == password:
        token = hashlib.sha256(f"{username}{time.time()}secret2025".encode()).hexdigest()
        APP_TOKENS[token] = {
            "username": username,
            "role":     user['role'],
            "staffId":  user.get('staffId'),
            "schoolId": user.get('schoolId', 'default'),
            "adminDept": user.get('adminDept')
        }
        save_tokens(APP_TOKENS)
        return jsonify({
            "success": True,
            "token":   token,
            "role":    user['role'],
            "staffId": user.get('staffId'),
            "username": username,
            "adminDept": user.get('adminDept')
        })
    return jsonify({"success": False, "message": "Invalid credentials"}), 401

@app.route('/api/app-timetable', methods=['GET'])
def app_timetable():
    """Token-based timetable endpoint for Android WebView."""
    user = get_token_user()
    if not user:
        return jsonify({"error": "Not authenticated"}), 401
    role     = user['role']
    staff_id = user['staffId']

    staff_schedule  = get_school_state(current_school_id()).get('staffSchedule', {})
    period_schedule = get_school_state(current_school_id()).get('periodSchedule', {})
    staff_list      = get_school_state(current_school_id()).get('staff', [])
    staff_member    = next((s for s in staff_list if s.get('id') == staff_id), None)
    schedule        = staff_schedule.get(staff_id, {}) if staff_id else {}

    return jsonify({
        "staffId":        staff_id,
        "staffName":      staff_member['name'] if staff_member else (user['username'] if user else "Unknown"),
        "schedule":       schedule,
        "periodSchedule": period_schedule,
        "days":           get_school_state(current_school_id()).get('days', []),
        "periodsPerDay":  get_school_state(current_school_id()).get('periodsPerDay', 6),
        "role":           role
    })

@app.route('/api/status', methods=['GET'])
def status():
    role = session.get('role')
    if role:
        return jsonify({
            "authenticated": True,
            "role":     role,
            "username": session.get('username'),
            "staffId":  session.get('staffId'),
            "adminDept": session.get('adminDept')
        })
    return jsonify({"authenticated": False})

@app.route('/api/logout', methods=['POST'])
def logout():
    session.clear()
    return jsonify({"success": True})

# ─── SERVER STATE (source of truth) ──────────────────────────────────
@app.route('/api/state', methods=['GET'])
def get_state():
    """Return the full shared state. Clients fetch this on login."""
    role = session.get('role')
    if not role:
        token_user = get_token_user()
        if not token_user:
            return jsonify({"error": "Not authenticated"}), 401
    return jsonify(get_school_state(current_school_id()))

@app.route('/api/reset', methods=['POST'])
def reset_all():
    """Clear generated timetables and schedules but KEEP master data (staff, subjects, etc.)."""
    if session.get('role') != 'admin':
        return jsonify({"error": "Forbidden"}), 403
    
    school_id = current_school_id()
    state = get_school_state(school_id)
    
    preserved = {}
    for key in ['days', 'periodsPerDay', 'institutionType', 'fixedFirstPeriod', 'classes', 'staff', 'subjects']:
        if key in state:
            preserved[key] = state[key]
            
    # Reset everything else
    server_states[school_id] = preserved
    save_db(preserved, school_id)
    
    socketio.emit('state_reset', room=school_id)  # tell all clients to reset
    return jsonify({"success": True, "message": "Timetables cleared. Staff and subjects were preserved."})

# ─── STAFF ACCOUNT MANAGEMENT (admin only) ────────────────────────────
@app.route('/api/staff-accounts', methods=['GET'])
def get_staff_accounts():
    """Return all staff accounts — admin only."""
    if session.get('role') != 'admin':
        return jsonify({"error": "Forbidden"}), 403

    accounts = []
    for uname, data in USERS.items():
        if data.get('role') == 'staff':
            accounts.append({
                "username": uname,
                "staffId":  data.get('staffId'),
                "role":     data['role']
            })
    return jsonify(accounts)

@app.route('/api/staff-accounts', methods=['POST'])
def create_staff_account():
    """Create or update a staff login account — admin only."""
    if session.get('role') != 'admin':
        return jsonify({"error": "Forbidden"}), 403

    data = request.json or {}
    username = data.get('username', '').strip()
    password = data.get('password', '').strip()
    staff_id = data.get('staffId')

    if not username or not password:
        return jsonify({"error": "Username and password required"}), 400

    USERS[username] = {
        "password": password,
        "role":     "staff",
        "staffId":  staff_id
    }
    save_users(USERS)
    return jsonify({"success": True, "username": username})

@app.route('/api/admin/auto-create-staff', methods=['POST'])
def auto_create_staff_accounts():
    """Admin bulk ensures staff accounts exist for all given staff."""
    if session.get('role') != 'admin':
        return jsonify({"error": "Forbidden"}), 403
        
    data = request.json or {}
    staff_list = data.get('staff', [])
    
    # Track existing accounts by staffId
    existing_by_staff_id = {}
    for uname, udata in list(USERS.items()):
        if udata.get('role') == 'staff' and udata.get('staffId'):
            existing_by_staff_id[udata.get('staffId')] = uname
            
    count = 0
    for s in staff_list:
        staff_id = s.get('id')
        name = s.get('name', '')
        if not staff_id or not name: continue
        
        # Sanitize name for username use (lowercase, no spaces, no special chars)
        import re
        raw_username = re.sub(r'[^a-z0-9]', '', name.lower())
        if not raw_username: continue
        
        # Remove old account if username changed
        old_uname = existing_by_staff_id.get(staff_id)
        if old_uname and old_uname != raw_username:
            if old_uname in USERS:
                USERS.pop(old_uname, None)
            
        # Create or update account
        if raw_username not in USERS:
            USERS[raw_username] = {
                "password": raw_username, # password defaults to their lowercase name
                "role": "staff",
                "staffId": staff_id
            }
            count += 1
        else:
            USERS[raw_username]["staffId"] = staff_id
            USERS[raw_username]["role"] = "staff"
                
    save_users(USERS)
    return jsonify({"success": True, "message": f"Auto-created/updated {count} accounts."})

@app.route('/api/admin/delete-all-staff-logins', methods=['POST'])
def delete_all_staff_logins():
    """Delete all non-admin/editor staff logs."""
    if session.get('role') != 'admin':
        return jsonify({"error": "Forbidden"}), 403
    
    global USERS
    keys_to_delete = []
    for uname, udata in USERS.items():
        if udata.get('role') == 'staff':
            keys_to_delete.append(uname)
            
    for k in keys_to_delete:
        USERS.pop(k, None)
        
    save_users(USERS)
    return jsonify({"success": True, "deleted": len(keys_to_delete)})

@app.route('/api/admin/export-users', methods=['GET'])
def export_users():
    """Allows Admin to extract all usernames and passwords to push to Firebase."""
    if session.get('role') != 'admin':
        return jsonify({"error": "Forbidden"}), 403
    
    # We only send staff accounts to the firebase portal
    staff_cred = {}
    for uname, data in USERS.items():
        if data.get('role') == 'staff':
            staff_cred[uname] = {
                "password": data.get("password"),
                "staffId": data.get("staffId")
            }
    return jsonify({"success": True, "users": staff_cred})

@app.route('/api/admin/import-users', methods=['POST'])
def import_users():
    """Allows Admin to merge staff usernames and passwords from an imported config."""
    if session.get('role') != 'admin':
        return jsonify({"error": "Forbidden"}), 403
    
    data = request.json or {}
    imported_users = data.get('users', {})
    
    for uname, udata in imported_users.items():
        if uname in DEFAULT_USERS: continue
        USERS[uname] = {
            "password": udata.get("password"),
            "role": "staff",
            "staffId": udata.get("staffId")
        }
        
    save_users(USERS)
    return jsonify({"success": True, "message": f"Imported {len(imported_users)} staff accounts."})

@app.route('/api/staff-accounts/<username>', methods=['DELETE'])
def delete_staff_account(username):
    """Delete a staff login account — admin only."""
    if session.get('role') != 'admin':
        return jsonify({"error": "Forbidden"}), 403
    if username in DEFAULT_USERS:
        return jsonify({"error": "Cannot delete built-in accounts"}), 400

    if username in USERS:
        USERS.pop(username, None)
        save_users(USERS)
    return jsonify({"success": True})

# ─── STAFF TIMETABLE API ────────────────────────────────────────────
@app.route('/api/my-timetable', methods=['GET'])
def my_timetable():
    """Return the staff's timetable. Accepts both session cookies and X-Staff-Token header."""
    # Try token-based auth first (Android WebView)
    token_user = get_token_user()
    if token_user:
        role     = token_user['role']
        staff_id = token_user['staffId']
    else:
        # Fall back to cookie session
        role     = session.get('role')
        staff_id = session.get('staffId')

    if not role:
        return jsonify({"error": "Not authenticated"}), 401
    if role not in ('staff', 'admin'):
        return jsonify({"error": "Forbidden"}), 403

    staff_schedule  = get_school_state(current_school_id()).get('staffSchedule', {})
    period_schedule = get_school_state(current_school_id()).get('periodSchedule', {})
    staff_list      = get_school_state(current_school_id()).get('staff', [])
    absences        = get_school_state(current_school_id()).setdefault('absences', {})
    subs            = get_school_state(current_school_id()).setdefault('subs', {})
    staff_member    = next((s for s in staff_list if s.get('id') == staff_id), None)
    schedule        = staff_schedule.get(staff_id, {}) if staff_id else {}

    return jsonify({
        "staffId":        staff_id,
        "staffName":      staff_member['name'] if staff_member else (token_user['username'] if token_user else session.get('username') or "Unknown"),
        "schedule":       schedule,
        "periodSchedule": period_schedule,
        "days":           get_school_state(current_school_id()).get('days', []),
        "periodsPerDay":  get_school_state(current_school_id()).get('periodsPerDay', 6),
        "role":           role,
        "username":       token_user['username'] if token_user else session.get('username'),
        "absences":       absences,
        "subs":           subs,
        "classOverrides": get_school_state(current_school_id()).setdefault('classOverrides', {})
    })

# ─── ADMIN DASHBOARD API ─────────────────────────────────────────────
@app.route('/api/admin/today-data', methods=['GET'])
def admin_today_data():
    token_user = get_token_user()
    role = token_user['role'] if token_user else session.get('role')
    if role != 'admin':
        return jsonify({"error": "Forbidden"}), 403
    
    staff_list = get_school_state(current_school_id()).get('staff', [])
    enriched_staff = []
    for s in staff_list:
        staff_id = s.get('id')
        # Default to staff, but search USERS if they have an account
        role = 'staff'
        username = None
        for u, d in USERS.items():
            if d.get('staffId') == staff_id:
                role = d.get('role', 'staff')
                username = u
                break
        enriched_staff.append({**s, 'role': role, 'username': username})

    return jsonify({
        "staff": enriched_staff,
        "staffSchedule": get_school_state(current_school_id()).get('staffSchedule', {}),
        "periodSchedule": get_school_state(current_school_id()).get('periodSchedule', {}),
        "absences": get_school_state(current_school_id()).setdefault('absences', {}),
        "subs": get_school_state(current_school_id()).setdefault('subs', {}),
        "classOverrides": get_school_state(current_school_id()).setdefault('classOverrides', {})
    })

@app.route('/api/admin/mark-absent', methods=['POST'])
def mark_absent():
    token_user = get_token_user()
    role = token_user['role'] if token_user else session.get('role')
    if role != 'admin':
        return jsonify({"error": "Forbidden"}), 403
        
    data = request.json
    date_str = data.get('date')
    staff_id = data.get('staffId')
    if staff_id is None:
        return jsonify({"error": "Missing staffId"}), 400
    is_absent = data.get('isAbsent', True)
    
    absences = get_school_state(current_school_id()).setdefault('absences', {})
    daily_absences = absences.setdefault(date_str, [])
    
    if is_absent and staff_id not in daily_absences:
        daily_absences.append(staff_id)
    elif not is_absent and staff_id in daily_absences:
        daily_absences.remove(staff_id)
        # remove their subs for the day too
        if date_str in get_school_state(current_school_id()).get('subs', {}) and staff_id in server_state['subs'][date_str]:
            del server_state['subs'][date_str][staff_id]
            
    # Broadcast state back down to trigger update polling on other devices
    save_db(get_school_state(current_school_id()), current_school_id())
    socketio.emit('state_update', get_school_state(current_school_id()), room=current_school_id())
    return jsonify({"success": True})

@app.route('/api/admin/assign-sub', methods=['POST'])
def assign_sub():
    token_user = get_token_user()
    role = token_user['role'] if token_user else session.get('role')
    if role != 'admin':
        return jsonify({"error": "Forbidden"}), 403
        
    data = request.get_json(silent=True) or {}
    print(f"DEBUG: /api/admin/assign-sub received data: {data}")
    
    date_str = data.get('date')
    absent_staff_id = data.get('absentStaffId')
    if absent_staff_id is None:
        print(f"ERROR: Missing absentStaffId in assign_sub. Data received: {data}")
        return jsonify({"error": "Missing absentStaffId", "received": data}), 400
        
    reason = data.get('reason', '')
    period_raw = data.get('period')
    period = str(period_raw) if period_raw is not None else None
    sub_staff_id = data.get('subStaffId')
    sub_info = data.get('subInfo')
    
    subs = get_school_state(current_school_id()).setdefault('subs', {})
    daily_subs = subs.setdefault(date_str, {})
    staff_subs = daily_subs.setdefault(absent_staff_id, {})
    
    if sub_staff_id is None:
        if period in staff_subs:
            staff_subs.pop(period, None)
    else:
        # If frontend sent rich sub_info, store that, else just the sub_staff_id
        if sub_info:
            if isinstance(sub_info, dict):
                sub_info['reason'] = reason
            staff_subs[period] = sub_info
        else:
            staff_subs[period] = {"subStaffId": sub_staff_id, "reason": reason}

        # Get absent staff name
        absent_name = "Unknown Staff"
        for st in get_school_state(current_school_id()).get('staff', []):
            if st.get('id') == absent_staff_id:
                absent_name = st.get('name')
                break

        sub_name = sub_info.get('subjectName', 'Class') if isinstance(sub_info, dict) else 'Class'
        group_key = sub_info.get('groupKey', '') if isinstance(sub_info, dict) else ''

        # Send targeted notification to the substituting staff member (if connected)
        for sid, client in connected_clients.items():
            if client.get('staffId') == sub_staff_id:
                socketio.emit('sub_assigned', {
                    'period': period,
                    'subjectName': sub_name,
                    'groupKey': group_key,
                    'absentName': absent_name,
                    'subUsername': client.get('username'),
                    'reason': reason
                }, room=sid)

        # Send Native FCM Notification if token exists
        potential_usernames = [uname for uname, udata in USERS.items() if udata.get('staffId') == sub_staff_id]
        
        # Fallback if somehow not in USERS but in connected_clients
        for sid, client in connected_clients.items():
            if client.get('staffId') == sub_staff_id:
                uname = client.get('username')
                if uname and uname not in potential_usernames:
                    potential_usernames.append(uname)

        sent_count = 0
        notif_body = f"{absent_name} is absent so the P{period} {sub_name} {group_key} is assigned for you."
        if reason:
            notif_body += f"\nReason: {reason}"

        for target_username in potential_usernames:
            if target_username in fcm_tokens:
                try:
                    message = messaging.Message(
                        notification=messaging.Notification(
                            title="New Cover Assignment",
                            body=notif_body
                        ),
                        android=messaging.AndroidConfig(
                            notification=messaging.AndroidNotification(
                                channel_id="StaffPortalTimetableUpdates",
                                default_sound=True,
                                priority="high"
                            )
                        ),
                        data={
                            "title": "New Cover Assignment",
                            "body": notif_body,
                            "period": str(period),
                            "reason": reason
                        },
                        token=fcm_tokens[target_username]
                    )
                    messaging.send(message)
                    print(f"Sent FCM notification to {target_username}")
                    sent_count += 1
                except Exception as e:
                    print(f"Failed to send FCM notification to {target_username}: {e}")
        
        if not potential_usernames:
            print(f"No usernames found for staffId {sub_staff_id}. Notification skipped.")
        elif sent_count == 0:
            print(f"Found usernames {potential_usernames} for staffId {sub_staff_id}, but none have FCM tokens registered.")
        
    save_db(get_school_state(current_school_id()), current_school_id())
    socketio.emit('state_update', get_school_state(current_school_id()), room=current_school_id())
    return jsonify({"success": True})

@app.route('/api/admin/combine-classes', methods=['POST'])
def combine_classes():
    token_user = get_token_user()
    role = token_user['role'] if token_user else session.get('role')
    if role != 'admin':
        return jsonify({"error": "Forbidden"}), 403
        
    data = request.json or {}
    print(f"DEBUG: /api/admin/combine-classes received data: {data}")
    
    date_str = data.get('date')
    period = str(data.get('period'))
    absent_staff_ids = data.get('absentStaffIds', []) # List of staff IDs who are absent
    sub_staff_id = data.get('subStaffId')
    
    if not date_str or not absent_staff_ids or not sub_staff_id:
        return jsonify({"error": "Missing essential parameters"}), 400

    subs = get_school_state(current_school_id()).setdefault('subs', {})
    daily_subs = subs.setdefault(date_str, {})
    
    absent_names = []
    
    for absent_id in absent_staff_ids:
        staff_subs = daily_subs.setdefault(absent_id, {})
        
        # We tag this as combined so the frontend can style it uniquely
        sub_info = {
            "subStaffId": sub_staff_id,
            "subjectName": "Combined Class",
            "groupKey": "Various",
            "isCombined": True
        }
        
        staff_subs[period] = sub_info
        
        for st in get_school_state(current_school_id()).get('staff', []):
            if st.get('id') == absent_id:
                absent_names.append(st.get('name'))
                break

    combined_names_str = ", ".join(absent_names)

    # Broadcast
    save_db(get_school_state(current_school_id()), current_school_id())
    socketio.emit('state_update', get_school_state(current_school_id()), room=current_school_id())
    
    # Send Notification to the one sub covering all these
    potential_usernames = [uname for uname, udata in USERS.items() if udata.get('staffId') == sub_staff_id]
    for sid, client in connected_clients.items():
        if client.get('staffId') == sub_staff_id:
            socketio.emit('sub_assigned', {
                'period': period,
                'subjectName': 'Combined Class',
                'groupKey': 'Multiple',
                'absentName': combined_names_str,
                'subUsername': client.get('username')
            }, room=sid)

            uname = client.get('username')
            if uname and uname not in potential_usernames:
                potential_usernames.append(uname)

    for target_username in potential_usernames:
        if target_username in fcm_tokens:
            try:
                message = messaging.Message(
                    notification=messaging.Notification(
                        title="Combined Cover Assignment",
                        body=f"You are assigned to cover a Combined Class for {combined_names_str} during P{period}."
                    ),
                    android=messaging.AndroidConfig(
                        notification=messaging.AndroidNotification(
                            channel_id="StaffPortalTimetableUpdates",
                            default_sound=True,
                            priority="high"
                        )
                    ),
                    data={
                        "title": "Combined Cover Assignment",
                        "body": f"You are assigned to cover a Combined Class for {combined_names_str} during P{period}.",
                        "period": str(period)
                    },
                    token=fcm_tokens[target_username]
                )
                messaging.send(message)
                print(f"Sent FCM notification for combined class to {target_username}")
            except Exception as e:
                print(f"Failed to send combined FCM notification to {target_username}: {e}")

    return jsonify({"success": True})


@app.route('/api/admin/collapse-timetable', methods=['POST'])
def collapse_timetable():
    token_user = get_token_user()
    role = token_user['role'] if token_user else session.get('role')
    if role != 'admin':
        return jsonify({"error": "Forbidden"}), 403

    data = request.json or {}
    date_str = data.get('date')
    group_key = data.get('groupKey')
    study_hall_staff_map = data.get('studyHallStaffMap', {}) # e.g. { "1": "staffA", "2": "staffB" }
    study_hall_name = data.get('studyHallName', 'Study Hall')
    arrangement = data.get('arrangement', 'bottom') # 'top' or 'bottom'

    if not date_str or not group_key:
        return jsonify({"error": "Missing date or groupKey"}), 400

    # 1. Gather all periods this group is taught today
    staff_schedule = get_school_state(current_school_id()).get('staffSchedule', {})
    daily_absences = get_school_state(current_school_id()).setdefault('absences', {}).get(date_str, [])
    
    # Check what day of week this date_str is
    import datetime
    dt_obj = datetime.datetime.strptime(date_str, '%Y-%m-%d')
    PY_TO_APP = {6:'sun',0:'mon',1:'tue',2:'wed',3:'thu',4:'fri',5:'sat'}
    today_code = PY_TO_APP[dt_obj.weekday()]

    # Collect list of periods: [ {"staffId": "...", "period": N}, ... ]
    taught_periods = []
    for staff_id, entries in staff_schedule.items():
        for entry in entries:
            entry_day = entry.get('day', '').lower()
            # Handle normalized days. E.g "monday" -> "mon"
            if entry_day[:3] == today_code:
                if entry.get('groupKey', '').strip() == group_key.strip():
                    taught_periods.append({
                        "staffId": staff_id,
                        "period": entry.get('period')
                    })
    
    # Sort by period number ascending
    taught_periods.sort(key=lambda x: x['period'])

    if not taught_periods:
         return jsonify({"error": "No periods found for this class today."}), 400

    # Separate absent vs present
    absent_p = []
    present_p = []
    for tp in taught_periods:
        if tp['staffId'] in daily_absences:
            absent_p.append(tp)
        else:
            present_p.append(tp)

    # 2. Check threshold
    if len(absent_p) < 3:
        return jsonify({"error": "Cannot collapse: requires 3 or more absent periods."}), 400
    
    # 3. Collapse Logic:
    # First len(absent_p) periods become Study Hall
    # Remaining periods become the shifted original classes
    study_hall_count = len(absent_p)
    class_overrides = get_school_state(current_school_id()).setdefault('classOverrides', {})
    date_overrides = class_overrides.setdefault(date_str, {})
    group_overrides = date_overrides.setdefault(group_key, {})

    # Clear previous overrides for this group today to rewrite
    group_overrides.clear()

    for idx, tp in enumerate(taught_periods):
        p_num_str = str(tp['period'])
        
        is_sh = False
        if arrangement == 'top':
            # Present classes first, then Study Halls
            is_sh = idx >= (len(taught_periods) - study_hall_count)
        else:
            # Study Halls first, then Present classes (default/bottom)
            is_sh = idx < study_hall_count

        if is_sh:
            # Assign Study Hall
            staff_to_assign = study_hall_staff_map.get(p_num_str)
            group_overrides[p_num_str] = {
                "type": "STUDY_HALL",
                "name": study_hall_name,
                "staffId": staff_to_assign
            }
        else:
            # Shift present teacher
            if arrangement == 'top':
                present_idx = idx
            else:
                present_idx = idx - study_hall_count
                
            shifted_tp = present_p[present_idx]
            group_overrides[p_num_str] = {
                "type": "SHIFTED",
                "originalPeriod": shifted_tp['period'],
                "originalStaffId": shifted_tp['staffId']
            }

    save_db(get_school_state(current_school_id()), current_school_id())
    socketio.emit('state_update', get_school_state(current_school_id()), room=current_school_id())
    return jsonify({"success": True})

@app.route('/api/admin/adjust-timetable', methods=['POST'])
def adjust_timetable():
    token_user = get_token_user()
    role = token_user['role'] if token_user else session.get('role')
    if role != 'admin':
        return jsonify({"error": "Forbidden"}), 403

    data = request.json or {}
    date_str = data.get('date')
    group_key = data.get('groupKey')
    absent_staff_id = data.get('absentStaffId')
    absent_period = str(data.get('absentPeriod'))
    adjust_staff_id = data.get('adjustStaffId')
    adjust_original_period = str(data.get('adjustOriginalPeriod'))

    if not all([date_str, group_key, absent_staff_id, absent_period, adjust_staff_id, adjust_original_period]):
        return jsonify({"error": "Missing required fields for adjustment."}), 400

    class_overrides = get_school_state(current_school_id()).setdefault('classOverrides', {})
    date_overrides = class_overrides.setdefault(date_str, {})
    group_overrides = date_overrides.setdefault(group_key, {})

    # The present staff takes over the absent period
    group_overrides[absent_period] = {
        "type": "SHIFTED",
        "originalPeriod": int(adjust_original_period),
        "originalStaffId": adjust_staff_id
    }

    # The absent staff's period moves to the other period, leaving it open to need a sub
    group_overrides[adjust_original_period] = {
        "type": "SHIFTED",
        "originalPeriod": int(absent_period),
        "originalStaffId": absent_staff_id
    }

    save_db(get_school_state(current_school_id()), current_school_id())
    socketio.emit('state_update', get_school_state(current_school_id()), room=current_school_id())
    return jsonify({"success": True})

@app.route('/api/admin/promote-staff', methods=['POST'])
def promote_staff():
    token_user = get_token_user()
    role = token_user['role'] if token_user else session.get('role')
    username = token_user['username'] if token_user else session.get('username')

    # Ensure only the root 'admin' user can promote/demote staff
    if role != 'admin' or username != 'admin':
        return jsonify({"error": "Forbidden - Only root admin can manage roles"}), 403
        
    data = request.json
    staff_id = data.get('staffId')
    new_role = data.get('role')
    admin_dept = data.get('adminDept')

    if new_role not in ['admin', 'staff']:
        return jsonify({"error": "Invalid role"}), 400

    target_username = ""
    for username, user_data in USERS.items():
        if user_data.get('staffId') == staff_id:
            target_username = username
            break

    if not target_username:
        return jsonify({"error": "Staff member not found"}), 404

    if target_username == 'admin' and new_role != 'admin':
        return jsonify({"error": "Cannot demote the root admin account"}), 400

    USERS[target_username]['role'] = new_role
    if new_role == 'admin' and admin_dept:
        USERS[target_username]['adminDept'] = admin_dept
    else:
        USERS[target_username].pop('adminDept', None)
        
    save_users(USERS)
    socketio.emit('state_update', get_school_state(current_school_id()), room=current_school_id())
    
    # Broadcast state for role change if needed (not strictly required for roles but good practice)
    # socketio.emit('state_update', get_school_state(current_school_id()), room=current_school_id())
    return jsonify({"success": True, "staffId": staff_id, "newRole": new_role})

# ─── PUSH SCHEDULE (REST fallback for Android) ───────────────────────
@app.route('/api/admin/push-schedule', methods=['POST'])
def push_schedule():
    """REST endpoint so admin can push staffSchedule to server_state without Socket.IO."""
    if session.get('role') != 'admin':
        return jsonify({"error": "Forbidden"}), 403

    data = dict(request.get_json(silent=True) or {})
    for key in ['days', 'periodsPerDay', 'institutionType', 'fixedFirstPeriod',
                'classes', 'staff', 'subjects', 'busySlots', 'lastWarnings', 
                'periodSchedule', 'timetables', 'staffSchedule']:
        if key in data:
            server_state[key] = data[key]

    save_db(get_school_state(current_school_id()), current_school_id())  # persist to disk
    # Do NOT broadcast state_update here — the sender already has the data locally,
    # and broadcasting partial server_state (no subjects) would wipe client data.
    return jsonify({"success": True, "message": "Schedule pushed."})

# ─── SOCKET.IO ───────────────────────────────────────────────────────
@socketio.on('connect')
def handle_connect(auth=None):
    auth = auth or {}
    token = auth.get('token')
    
    # Check Token First (Android App)
    if token and token in APP_TOKENS:
        user_info = APP_TOKENS[token]
        role     = user_info['role']
        username = user_info['username']
        staff_id = user_info.get('staffId')
        device_name_session = 'Android App'
    else:
        # Fallback to Cookie (Web Portal)
        role     = session.get('role')
        username = session.get('username')
        device_name_session = session.get('device_name')
        staff_id = session.get('staffId')

    # Always allow the connection — client may not be logged in yet.
    if not role:
        print('Socket connected (unauthenticated — waiting for login)')
        return

    device_ua = request.headers.get('User-Agent', '')
    if 'Windows' in device_ua:    base_device = 'Windows PC'
    elif 'Android' in device_ua:  base_device = 'Android'
    elif 'iPhone' in device_ua or 'iPad' in device_ua: base_device = 'iOS'
    elif 'Mac' in device_ua:      base_device = 'Mac'
    else:                         base_device = 'Unknown Device'

    if device_name_session and device_name_session not in ('Unknown Device', 'Unknown Auto-Login'):
        device_name = f"{device_name_session} ({base_device})"
    else:
        device_name = base_device

    connected_clients[request.sid] = {
        'username': username,
        'role':     role,
        'device':   device_name,
        'staffId':  staff_id,
        'schoolId': current_school_id()
    }
    socketio.server.enter_room(request.sid, current_school_id(), namespace='/')
    print(f'Client {username} connected to room {current_school_id()}')
    emit('state_update', get_school_state(current_school_id()))
    broadcast_clients_to_admins(current_school_id())

@socketio.on('authenticated')
def handle_authenticated(auth=None):
    """Client fires this event after a successful login so we can register them."""
    auth = auth or {}
    token = auth.get('token')
    
    if token and token in APP_TOKENS:
        user_info = APP_TOKENS[token]
        role     = user_info['role']
        username = user_info['username']
        staff_id = user_info.get('staffId')
        device_name_session = 'Android App'
    else:
        role     = session.get('role')
        username = session.get('username')
        device_name_session = session.get('device_name')
        staff_id = session.get('staffId')

    if not role:
        return

    device_ua = request.headers.get('User-Agent', '')
    if 'Windows' in device_ua:    base_device = 'Windows PC'
    elif 'Android' in device_ua:  base_device = 'Android'
    elif 'iPhone' in device_ua or 'iPad' in device_ua: base_device = 'iOS'
    elif 'Mac' in device_ua:      base_device = 'Mac'
    else:                         base_device = 'Unknown Device'

    if device_name_session and device_name_session not in ('Unknown Device', 'Unknown Auto-Login'):
        device_name = f"{device_name_session} ({base_device})"
    else:
        device_name = base_device

    connected_clients[request.sid] = {
        'username': username,
        'role':     role,
        'device':   device_name,
        'staffId':  staff_id,
        'schoolId': current_school_id()
    }
    socketio.server.enter_room(request.sid, current_school_id(), namespace='/')
    print(f'Client {username} connected to room {current_school_id()}')
    emit('state_update', get_school_state(current_school_id()))
    broadcast_clients_to_admins(current_school_id())

@socketio.on('disconnect')
def handle_disconnect():
    sid = request.sid
    if sid in connected_clients:
        user = connected_clients.pop(sid)
        print(f'Client {user.get("username")} disconnected')
        broadcast_clients_to_admins()

@socketio.on('kick_client')
def handle_kick_client(data):
    if session.get('role') != 'admin':
        return
    target_sid = data.get('sid')
    if target_sid in connected_clients:
        emit('force_disconnect', {}, room=target_sid)

def broadcast_clients_to_admins(school_id='default'):
    admin_sids = [sid for sid, d in connected_clients.items() if d['role'] == 'admin' and d.get('schoolId') == school_id]
    for sid in admin_sids:
        emit('clients_update', connected_clients, room=sid)

@socketio.on('update_state')
def handle_state_update(data):
    school_id = current_school_id()
    state = get_school_state(school_id)
    if not state:
        state = data
        server_states[school_id] = state
    else:
        if 'timetables' in data:
            state.setdefault('timetables', {}).update(data['timetables'])
        if 'staffSchedule' in data:
            state.setdefault('staffSchedule', {}).update(data['staffSchedule'])
        for key in ['days', 'periodsPerDay', 'institutionType', 'fixedFirstPeriod',
                    'classes', 'staff', 'subjects', 'busySlots', 'lastWarnings', 'periodSchedule']:
            if key in data:
                state[key] = data[key]

    save_db(state, school_id)
    emit('state_update', state, room=school_id, include_self=False)
    emit('timetable_published', room=school_id, include_self=False)
    
    # Send FCM push notifications ONLY to staff of this school
    if fcm_tokens:
        try:
            # Filter tokens: only staff belonging to the current school
            school_tokens = []
            for uname, entry in fcm_tokens.items():
                if isinstance(entry, dict):
                    entry_school = entry.get('schoolId', 'default')
                    tok = entry.get('token', '')
                else:
                    # Legacy format: plain token string — look up school from USERS
                    tok = entry
                    user_data = USERS.get(uname, {})
                    entry_school = user_data.get('schoolId', 'default')
                if entry_school == school_id and tok:
                    school_tokens.append(tok)

            if school_tokens:
                message = messaging.MulticastMessage(
                    notification=messaging.Notification(
                        title="Timetable Published",
                        body="The master timetable was just republished by the Admin! Your schedule has been updated."
                    ),
                    android=messaging.AndroidConfig(
                        notification=messaging.AndroidNotification(
                            channel_id="StaffPortalTimetableUpdates",
                            default_sound=True,
                            priority="high"
                        )
                    ),
                    data={
                        "title": "Timetable Published",
                        "body": "The master timetable was just republished by the Admin! Your schedule has been updated.",
                        "period": ""
                    },
                    tokens=school_tokens
                )
                response = messaging.send_each_for_multicast(message)
                print(f"[FCM] School {school_id}: sent to {len(school_tokens)} devices — {response.success_count} ok, {response.failure_count} failed")
            else:
                print(f"[FCM] No registered devices for school {school_id}")
        except Exception as e:
            print(f"Failed to send FCM notifications: {e}")


# ─── OTP & ACCOUNT MANAGEMENT ENDPOINTS ────────────────────────────────────

@app.route('/api/send-otp', methods=['POST'])
def send_otp():
    """Generate a 6-digit OTP and email it. Purpose: register | change_password | change_email"""
    data = request.json or {}
    email = (data.get('email') or '').strip()
    purpose = data.get('purpose', 'register')

    if not email:
        return jsonify({"success": False, "message": "Email is required"}), 400

    # Rate-limit: don't re-send if a fresh OTP (< 60s old) exists
    existing = OTP_STORE.get(email)
    if existing:
        age = (datetime.datetime.utcnow() - existing['sent_at']).total_seconds()
        if age < 60:
            return jsonify({"success": False, "message": "Please wait before requesting another OTP"}), 429

    code = str(random.randint(100000, 999999))
    OTP_STORE[email] = {
        "code": code,
        "sent_at": datetime.datetime.utcnow(),
        "expires_at": datetime.datetime.utcnow() + datetime.timedelta(minutes=10),
        "purpose": purpose,
    }

    if send_otp_email(email, code, purpose):
        return jsonify({"success": True, "message": f"OTP sent to {email}"})
    else:
        OTP_STORE.pop(email, None)
        return jsonify({"success": False, "message": "Failed to send email. Check server SMTP config."}), 500


def verify_otp(email: str, code: str, purpose: str) -> tuple:
    """Returns (True, '') or (False, 'error message')."""
    entry = OTP_STORE.get(email)
    if not entry:
        return False, "No OTP found for this email. Request a new one."
    if entry['purpose'] != purpose:
        return False, "OTP purpose mismatch. Request a fresh OTP."
    if datetime.datetime.utcnow() > entry['expires_at']:
        OTP_STORE.pop(email, None)
        return False, "OTP expired. Please request a new one."
    if entry['code'] != code.strip():
        return False, "Incorrect OTP code."
    OTP_STORE.pop(email, None)  # Consume OTP
    return True, ''


@app.route('/api/register', methods=['POST'])
def register():
    data = request.json or {}
    username = data.get('username', '').strip()
    password = data.get('password', '').strip()
    email = data.get('email', '').strip()
    otp_code = data.get('otp', '').strip()

    if not username or not password or not email:
        return jsonify({"success": False, "message": "All fields are required"}), 400

    if username in USERS:
        return jsonify({"success": False, "message": "Username already taken"}), 400

    # Check if email is already registered
    for udata in USERS.values():
        if (udata.get('email') or '').lower() == email.lower():
            return jsonify({"success": False, "message": "Email already registered"}), 400

    # Strong password rule
    if len(password) < 6:
        return jsonify({"success": False, "message": "Password must be at least 6 characters"}), 400
    if not any(c.isupper() for c in password):
        return jsonify({"success": False, "message": "Password must contain at least one capital letter"}), 400

    # Verify OTP
    if not otp_code:
        return jsonify({"success": False, "message": "OTP verification is required"}), 400
    ok, err = verify_otp(email, otp_code, "register")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    school_id = username  # Unique school per admin
    USERS[username] = {
        "password": password,
        "email": email,
        "role": "admin",
        "schoolId": school_id,
        "staffId": None
    }
    save_users(USERS)

    # Initialize empty state for this school
    if school_id not in server_states:
        server_states[school_id] = {}
        save_db({}, school_id)

    return jsonify({"success": True})


# ─── ACCOUNT SETTINGS ENDPOINTS ─────────────────────────────────────

@app.route('/api/account/change-username', methods=['POST'])
def change_username():
    """Change admin username. Requires current password."""
    token_user = get_token_user()
    current_username = (token_user or {}).get('username') or session.get('username')
    if not current_username:
        return jsonify({"success": False, "message": "Not authenticated"}), 401

    data = request.json or {}
    new_username = data.get('new_username', '').strip()
    current_password = data.get('password', '').strip()

    if not new_username or not current_password:
        return jsonify({"success": False, "message": "New username and current password are required"}), 400

    user = USERS.get(current_username)
    if not user or user['password'] != current_password:
        return jsonify({"success": False, "message": "Incorrect password"}), 401

    if new_username in USERS:
        return jsonify({"success": False, "message": "Username already taken"}), 400

    # Migrate user record
    user_data = dict(USERS.pop(current_username))
    old_school_id = user_data.get('schoolId', current_username)
    USERS[new_username] = user_data
    # Update session
    session['username'] = new_username
    save_users(USERS)
    print(f"Username changed: {current_username} -> {new_username}")
    return jsonify({"success": True, "new_username": new_username})


@app.route('/api/account/change-email', methods=['POST'])
def change_email():
    """Change admin email. Requires current password + OTP to new email."""
    token_user = get_token_user()
    current_username = (token_user or {}).get('username') or session.get('username')
    if not current_username:
        return jsonify({"success": False, "message": "Not authenticated"}), 401

    data = request.json or {}
    new_email = data.get('new_email', '').strip()
    current_password = data.get('password', '').strip()
    otp_code = data.get('otp', '').strip()

    if not new_email or not current_password or not otp_code:
        return jsonify({"success": False, "message": "All fields are required"}), 400

    user = USERS.get(current_username)
    if not user or user['password'] != current_password:
        return jsonify({"success": False, "message": "Incorrect password"}), 401

    ok, err = verify_otp(new_email, otp_code, "change_email")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    USERS[current_username]['email'] = new_email
    save_users(USERS)
    session['email'] = new_email
    return jsonify({"success": True})


@app.route('/api/account/change-password', methods=['POST'])
def change_password_account():
    """Change admin password. Requires OTP to current email."""
    token_user = get_token_user()
    current_username = (token_user or {}).get('username') or session.get('username')
    if not current_username:
        return jsonify({"success": False, "message": "Not authenticated"}), 401

    data = request.json or {}
    new_password = data.get('new_password', '').strip()
    otp_code = data.get('otp', '').strip()

    if not new_password or not otp_code:
        return jsonify({"success": False, "message": "New password and OTP are required"}), 400

    if len(new_password) < 6:
        return jsonify({"success": False, "message": "Password must be at least 6 characters"}), 400
    if not any(c.isupper() for c in new_password):
        return jsonify({"success": False, "message": "Password must contain at least one capital letter"}), 400

    user = USERS.get(current_username)
    if not user:
        return jsonify({"success": False, "message": "User not found"}), 404

    current_email = user.get('email', '')
    ok, err = verify_otp(current_email, otp_code, "change_password")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    USERS[current_username]['password'] = new_password
    save_users(USERS)
    return jsonify({"success": True})


@app.route('/api/account/me', methods=['GET'])
def account_me():
    """Return current user's username and email for the account panel."""
    token_user = get_token_user()
    current_username = (token_user or {}).get('username') or session.get('username')
    if not current_username:
        return jsonify({"success": False}), 401
    user = USERS.get(current_username, {})
    return jsonify({
        "success": True,
        "username": current_username,
        "email": user.get('email', ''),
        "role": user.get('role', '')
    })


@app.route('/api/forgot-password', methods=['POST'])
def forgot_password():
    """Reset password using email OTP. No authentication required."""
    data = request.json or {}
    email = (data.get('email') or '').strip()
    otp_code = (data.get('otp') or '').strip()
    new_password = (data.get('new_password') or '').strip()

    if not email or not otp_code or not new_password:
        return jsonify({"success": False, "message": "All fields are required"}), 400

    if len(new_password) < 6:
        return jsonify({"success": False, "message": "Password must be at least 6 characters"}), 400
    if not any(c.isupper() for c in new_password):
        return jsonify({"success": False, "message": "Password must contain at least one capital letter"}), 400

    # Verify OTP
    ok, err = verify_otp(email, otp_code, "forgot_password")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    # Find user by email
    target_username = None
    for uname, udata in USERS.items():
        if (udata.get('email') or '').lower() == email.lower():
            target_username = uname
            break

    if not target_username:
        return jsonify({"success": False, "message": "No account found with this email"}), 404

    USERS[target_username]['password'] = new_password
    save_users(USERS)
    print(f"Password reset for user: {target_username}")
    return jsonify({"success": True})


if __name__ == '__main__':
    print("Starting Dynamic Host Server...")
    print("Access via http://localhost:5000")
    print("Staff portal: http://localhost:5000/staff")
    print("Access via online https://buildable-nikola-unacclimatized.ngrok-free.dev/")
    socketio.run(app, host='0.0.0.0', port=5000, debug=True)

