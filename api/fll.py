"""
FLL Attachment Lab API (Vercel Python serverless function).

One endpoint, routed by ?action=...
  Public : status, login, logout, me
  Kid    : progress (GET/POST), sketch (GET/POST)
           robot (GET/POST), robot_score (POST)   <- Pybricks Robot Lab (/pybricks/), same accounts
  Coach  : users, create_user, reset_password, delete_user, user_progress, sketch?username=
  Team page (/fll-team.html, kid logins used by parents):
           team (GET), team_avail, team_away, team_volunteer, team_parent (POST, kid)
           team_avail, team_away also work for the coach with {username} (answer stamped "Coach")
           team_meeting, team_mentor (POST, coach; captains may add sessions and edit their own)
           team_public (GET, no login: calendar with counts only, no names)
  Coach  : team_emails (POST {emails: [...]}) = parent email list for session notices
  Chat   : chat_sync, chat_channel, chat_thread, chat_members, chat_img, chat_mentions, chat_search (GET);
           chat_post, chat_edit (POST; kids, mentors, coach); chat_admin (POST coach)
  Mentor : (login set by the coach via team_mentor op=login) team (GET), mentor_avail, mentor_away,
           hours (GET/POST: their volunteer-hours sheet). Coach: hours (GET all), hours_decide.

Required environment variables (set in Vercel -> Project -> Settings -> Environment Variables):
  ADMIN_USERNAME      coach login name
  ADMIN_PASSWORD      coach password
  RESEND_API_KEY      optional; Resend key for emailing parents about new / confirmed /
                      cancelled sessions (NOTIFY_FROM overrides the sender address)
  PARENT_EMAILS       optional; default parent email list (used until the coach saves one)
  SESSION_SECRET      optional; long random string used to sign login cookies. If unset,
                      a key is derived from the Redis token (which is already secret).
  KV_REST_API_URL / KV_REST_API_TOKEN   (added automatically by the Upstash Redis integration;
  UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN are accepted too)

Local development only:
  FLL_DEV_STORE=path/to/file.json  stores data in a JSON file instead of Redis
  FLL_DEV_INSECURE_COOKIE=1        drops the Secure cookie flag for http://localhost
"""

from http.server import BaseHTTPRequestHandler
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
import urllib.error
import urllib.request

PREFIX = "fll:"
SESSION_DAYS = 30
LOGIN_APPROVAL_TTL = 600        # seconds a parent has to approve a student login
LOGIN_APPROVALS_PER_HOUR = 8
COOKIE = "fll_session"
PBKDF2_ROUNDS = 210_000
MAX_PROGRESS_BYTES = 60_000
MAX_SKETCH_BYTES = 250_000
MISSION_RE = re.compile(r"^M(0[1-9]|1[0-5])$")
MAP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MAX_ROBOT_CODE = 40_000      # characters per map program
MAX_ROBOT_BYTES = 200_000    # whole Robot Lab save (all maps)
ROBOT_SETUP_KEYS = {
    "left": "port", "right": "port", "arm": "port",
    "color": "sensor", "ultrasonic": "sensor", "force": "sensor",
}
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,23}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
ID_RE = re.compile(r"^[a-f0-9]{8}$")
AVAIL = {"yes", "maybe", "no"}
PARENTS = {"mother": "Mother", "father": "Father", "self": "Self"}
VOLUNTEER_KINDS = {"snacks", "present"}
EVENT_TYPES = {"meeting", "zoo", "fundraiser", "team_visit", "outreach", "competition", "other"}
MAX_MEETINGS = 120
MAX_AWAY = 40
MAX_MENTORS = 20
MAX_HOURS = 300
# Project board (fll-projects.html)
PM_AREAS = {  # same four areas as the team's "Road to States" plan
    "robot": "Robot", "project": "Innovation Project", "team": "Team & Core Values", "logistics": "Logistics",
}
PM_STATUS = {"not_started", "in_progress", "blocked", "done", "abandoned"}
PM_CODE_RE = re.compile(r"^T\d{2,3}$")
MAX_PM_NOTES = 30
PM_PRIORITY = {"low", "normal", "high"}
MAX_PM_TASKS = 400
MAX_PM_POSTS = 80
PM_MAX_SPOTS = 20
# Logins that are not real team members (left out of availability counts and grids).
TEAM_EXCLUDE = {"demo"}
TEAM_TZ = "America/New_York"
TEAM_PAGE_URL = "https://www.abhijitvshinde.com/fll-team.html"
TEAM_HUB_URL = "https://www.mechanicalmasters67741.com/team-hub.html"
EMAIL_RE = re.compile(r"^[^@\s<>,;\"]{1,64}@[A-Za-z0-9.-]{1,180}\.[A-Za-z]{2,24}$")
MAX_NOTIFY_EMAILS = 100
REMIND_DAYS = 21
FORM_TYPES = {"short", "long", "choice", "checks", "dropdown", "scale", "date"}
FORM_AUDIENCE = {"everyone", "students", "parents", "mentors"}
FORM_MAX = 100
AGENDA_SECTIONS = {"agenda", "bring", "reminders", "website", "forms", "closing"}
FORM_MAX_QUESTIONS = 40
FORM_MAX_OPTIONS = 15
MAX_PARENT_ADDED = 60

# team chat
CHAT_DEFAULT_CHANNELS = [
    {"id": "general", "name": "general", "topic": "Anything about the team"},
    {"id": "announce", "name": "announcements", "topic": "News from the coach and mentors", "readonly": True},
    {"id": "robot", "name": "robot-game", "topic": "Robot runs, missions, attachments and code"},
    {"id": "project", "name": "innovation-project", "topic": "Our BIOGLOW innovation project"},
    {"id": "random", "name": "random", "topic": "Fun stuff (keep it kind!)"},
]
CHAT_EMOJI = ["👍", "❤️", "😂", "🎉", "😮", "🤖",
              "🔥", "✅", "👀", "🙌"]
CHAT_MAX_TEXT = 2000
CHAT_MAX_IMG = 240_000        # data: URL characters (the page shrinks photos first)
CHAT_PAGE = 80                # newest top-level messages sent per channel
CHAT_KEEP = 1000              # top-level messages kept per channel
CHAT_TTL = 365 * 86400
CHAT_IMG_TTL = 180 * 86400
# File attachments: sent in pieces (each request stays under the body limit), kept like photos.
CHAT_FILE_MAX = 4 * 1024 * 1024
CHAT_FILE_CHUNK = 180_000                # raw bytes per piece (about 240 KB as base64)
CHAT_FILE_BLOCKED = {"exe", "bat", "cmd", "com", "msi", "scr", "ps1", "vbs", "js", "jar", "sh", "apk", "dmg",
                     "app", "html", "htm", "svg", "hta", "lnk", "reg", "dll"}
CHAT_POLL_MAX = 6
CHAT_PINS_MAX = 20
CHAT_MENTIONS_KEEP = 30
CHAT_SEARCH_MAX = 40
CHAT_RATE_PER_MIN = 20
CHAT_MAX_CHANNELS = 60          # public channels + group chats
CHAT_GROUPS_PER_USER = 8
NOTIFY_FROM_DEFAULT = "Mechanical Masters <team@mechanicalmasters67741.com>"


def presence_gaps(meeting, people):
    """Parts of the meeting ([from, to] "HH:MM" pairs) with no parent present.
    Without meeting times it is all-or-nothing: one gap ["", ""] when nobody signed up."""
    start, end = meeting.get("start", ""), meeting.get("end", "")
    if not (start and end and end > start):
        return [] if people else [["", ""]]
    spans = sorted((p.get("from") or start, p.get("to") or end) for p in people)
    gaps, cur = [], start
    for a, b in spans:
        if a > cur:
            gaps.append([cur, min(a, end)])
        cur = max(cur, b)
        if cur >= end:
            break
    if cur < end:
        gaps.append([cur, end])
    return [g for g in gaps if g[0] < g[1]]


# ---------------------------------------------------------------- storage

class StoreError(Exception):
    pass


class RedisStore:
    """Minimal Upstash Redis REST client (no third-party packages)."""

    def __init__(self, url, token):
        self.url = url.rstrip("/")
        self.token = token

    def _post(self, path, body):
        req = urllib.request.Request(
            self.url + path,
            data=json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                return json.loads(r.read().decode())
        except Exception as e:  # network / auth problems
            raise StoreError(str(e))

    def cmd(self, *args):
        out = self._post("", [str(a) for a in args])
        if "error" in out:
            raise StoreError(out["error"])
        return out.get("result")

    def pipeline(self, commands):
        if not commands:
            return []
        out = self._post("/pipeline", [[str(a) for a in c] for c in commands])
        return [o.get("result") for o in out]


class FileStore:
    """JSON-file stand-in for Redis, for local testing only."""

    _lock = threading.Lock()

    def __init__(self, path):
        self.path = path

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return {"kv": {}, "sets": {}, "exp": {}}

    def _save(self, db):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(db, f)

    def _expire(self, db, key):
        exp = db["exp"].get(key)
        if exp and exp < time.time():
            db["kv"].pop(key, None)
            db["exp"].pop(key, None)

    def cmd(self, op, *args):
        with self._lock:
            db = self._load()
            op = op.upper()
            if args:
                self._expire(db, args[0])
            res = None
            if op == "GET":
                res = db["kv"].get(args[0])
            elif op == "MGET":
                for k in args:
                    self._expire(db, k)
                res = [db["kv"].get(k) for k in args]
            elif op == "SET":
                db["kv"][args[0]] = args[1]
                res = "OK"
            elif op == "DEL":
                res = 0
                for k in args:
                    res += int(db["kv"].pop(k, None) is not None or db["sets"].pop(k, None) is not None)
            elif op == "INCR":
                v = int(db["kv"].get(args[0], 0)) + 1
                db["kv"][args[0]] = str(v)
                res = v
            elif op == "EXPIRE":
                db["exp"][args[0]] = time.time() + int(args[1])
                res = 1
            elif op == "SADD":
                s = set(db["sets"].get(args[0], []))
                before = len(s)
                s.update(args[1:])
                db["sets"][args[0]] = sorted(s)
                res = len(s) - before
            elif op == "SREM":
                s = set(db["sets"].get(args[0], []))
                before = len(s)
                s.difference_update(args[1:])
                db["sets"][args[0]] = sorted(s)
                res = before - len(s)
            elif op == "SMEMBERS":
                res = list(db["sets"].get(args[0], []))
            elif op == "RPUSH":
                lst = db.setdefault("lists", {}).setdefault(args[0], [])
                lst.extend(str(a) for a in args[1:])
                res = len(lst)
            elif op in ("LRANGE", "LTRIM"):
                lst = db.setdefault("lists", {}).get(args[0], [])
                n = len(lst)
                start, stop = int(args[1]), int(args[2])
                start = max(0, start + n if start < 0 else start)
                stop = stop + n if stop < 0 else stop
                part = lst[start:stop + 1]
                if op == "LRANGE":
                    res = part
                else:
                    db["lists"][args[0]] = part
                    res = "OK"
            else:
                raise StoreError("unsupported op " + op)
            self._save(db)
            return res

    def pipeline(self, commands):
        return [self.cmd(*c) for c in commands]


def redis_env():
    """Find the Upstash REST URL/token whatever prefix the Vercel integration used."""
    url = os.environ.get("KV_REST_API_URL") or os.environ.get("UPSTASH_REDIS_REST_URL")
    token = os.environ.get("KV_REST_API_TOKEN") or os.environ.get("UPSTASH_REDIS_REST_TOKEN")
    if not (url and token):
        for key, value in os.environ.items():
            if key.endswith("_REST_API_URL") and value:
                other = os.environ.get(key[: -len("URL")] + "TOKEN")
                if other:
                    return value, other
    return url, token


def get_store():
    url, token = redis_env()
    if url and token:
        return RedisStore(url, token)
    dev = os.environ.get("FLL_DEV_STORE")
    if dev:
        return FileStore(dev)
    return None



# ---------------------------------------------------------------- web push (chat notifications)
# Standard Web Push (RFC 8030/8291/8292): payload encrypted with aes128gcm, VAPID (ES256) auth.
# Needs the "cryptography" package (requirements.txt); imported lazily so everything else
# keeps working without it.

PUSH_HOSTS = ("fcm.googleapis.com", "push.services.mozilla.com", "push.apple.com",
              "notify.windows.com", "updates.push.services.mozilla.com")
PUSH_MAX_DEVICES = 6


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64u_dec(s):
    return base64.urlsafe_b64decode(str(s) + "=" * (-len(str(s)) % 4))


def push_endpoint_ok(endpoint):
    """Only real browser push services (never let a client point the server at another host)."""
    try:
        u = urllib.parse.urlparse(endpoint)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in PUSH_HOSTS)


def push_encrypt(sub, payload):
    """aes128gcm body for one subscription (RFC 8291)."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives import serialization
    ua_pub = b64u_dec(sub["keys"]["p256dh"])
    auth = b64u_dec(sub["keys"]["auth"])
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub)
    as_priv = ec.generate_private_key(ec.SECP256R1())
    as_pub = as_priv.public_key().public_bytes(serialization.Encoding.X962,
                                               serialization.PublicFormat.UncompressedPoint)
    shared = as_priv.exchange(ec.ECDH(), ua_key)

    def hm(key, data):
        return hmac.new(key, data, hashlib.sha256).digest()
    ikm = hm(hm(auth, shared), b"WebPush: info\x00" + ua_pub + as_pub + b"\x01")
    salt = secrets.token_bytes(16)
    prk = hm(salt, ikm)
    cek = hm(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = hm(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    cipher = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    return salt + (4096).to_bytes(4, "big") + bytes([len(as_pub)]) + as_pub + cipher


def push_vapid_header(endpoint, priv_value, pub_b64):
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    u = urllib.parse.urlparse(endpoint)
    head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
    claims = b64u(json.dumps({"aud": f"{u.scheme}://{u.netloc}", "exp": int(time.time()) + 12 * 3600,
                              "sub": "https://www.mechanicalmasters67741.com"}).encode())
    signing = f"{head}.{claims}".encode()
    key = ec.derive_private_key(priv_value, ec.SECP256R1())
    r, s = decode_dss_signature(key.sign(signing, ec.ECDSA(hashes.SHA256())))
    jwt = signing.decode() + "." + b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={jwt}, k={pub_b64}"


def push_send(sub, payload, priv_value, pub_b64):
    """POST one notification. Returns the HTTP status (0 on network error)."""
    body = push_encrypt(sub, payload)
    req = urllib.request.Request(sub["endpoint"], data=body, method="POST", headers={
        "Content-Type": "application/octet-stream", "Content-Encoding": "aes128gcm",
        "TTL": "86400", "Urgency": "normal",
        "Authorization": push_vapid_header(sub["endpoint"], priv_value, pub_b64)})
    try:
        with urllib.request.urlopen(req, timeout=6) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


# ---------------------------------------------------------------- auth helpers

def b64e(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hash_password(password, salt_hex=None):
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return salt.hex(), digest.hex()


def admin_version():
    # Changing ADMIN_PASSWORD logs the coach out everywhere.
    return hashlib.sha256(os.environ.get("ADMIN_PASSWORD", "").encode()).hexdigest()[:10]


def session_key():
    explicit = os.environ.get("SESSION_SECRET")
    if explicit:
        return explicit.encode()
    token = redis_env()[1] or ""
    return hashlib.sha256(("fll-session:" + token).encode()).digest()


def sign(payload):
    secret = session_key()
    body = b64e(json.dumps(payload, separators=(",", ":")).encode())
    sig = b64e(hmac.new(secret, body.encode(), hashlib.sha256).digest())
    return body + "." + sig


def verify(token):
    try:
        body, sig = token.split(".", 1)
        secret = session_key()
        good = b64e(hmac.new(secret, body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(good, sig):
            return None
        data = json.loads(b64d(body))
        if data.get("exp", 0) < time.time():
            return None
        return data
    except Exception:
        return None


def clean_text(value, limit):
    if not isinstance(value, str):
        return ""
    value = re.sub(r"[\x00-\x1f\x7f]", " ", value).strip()
    return value[:limit]


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------------------------------------------------------------- handler

class handler(BaseHTTPRequestHandler):

    # --- plumbing

    def log_message(self, *args):  # keep Vercel logs quiet
        pass

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _send_text(self, body, content_type, filename=None):
        body = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "public, max-age=900")
        self.send_header("X-Content-Type-Options", "nosniff")
        if filename:
            self.send_header("Content-Disposition", f'inline; filename="{filename}"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send(self, status, data, cookie=None):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _cookie(self, value, max_age):
        secure = "" if os.environ.get("FLL_DEV_INSECURE_COOKIE") else "; Secure"
        return f"{COOKIE}={value}; Path=/api; HttpOnly; SameSite=Strict; Max-Age={max_age}{secure}"

    def _json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_SKETCH_BYTES + 10_000:
            raise ApiError(413, "That is too big to save.")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode() or "{}")
        except json.JSONDecodeError:
            raise ApiError(400, "Bad request.")
        if not isinstance(data, dict):
            raise ApiError(400, "Bad request.")
        return data

    def _session(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE and value:
                return verify(value)
        return None

    def _client_ip(self):
        fwd = self.headers.get("X-Forwarded-For") or ""
        return fwd.split(",")[0].strip() or (self.client_address[0] if self.client_address else "?")

    def _dispatch(self, method):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        action = (query.get("action") or [""])[0]
        self.query = {k: v[0] for k, v in query.items()}
        self.body = {}
        try:
            if action == "status":
                return self._send(200, {"ready": self._configured()})
            if not self._configured():
                raise ApiError(503, "The game server is not set up yet. Ask your coach.")
            self.store = get_store()
            if method == "POST":
                # Simple CSRF guard: browsers cannot send this header cross-site without CORS approval.
                if self.headers.get("X-FLL-Request") != "1":
                    raise ApiError(403, "Forbidden.")
                self.body = self._json_body()
            routes = {
                ("POST", "login"): self.login,
                ("POST", "login_poll"): self.login_poll,
                ("POST", "team_login_approval"): self.team_login_approval,
                ("POST", "login_cancel"): self.login_cancel,
                ("POST", "login_approve"): self.login_approve,
                ("GET", "login_approve_info"): self.login_approve_info,
                ("GET", "login_qr"): self.login_qr,
                ("POST", "logout"): self.logout,
                ("GET", "me"): self.me,
                ("GET", "progress"): self.get_progress,
                ("POST", "progress"): self.save_progress,
                ("GET", "sketch"): self.get_sketch,
                ("POST", "sketch"): self.save_sketch,
                ("GET", "users"): self.list_users,
                ("POST", "create_user"): self.create_user,
                ("POST", "reset_password"): self.reset_password,
                ("POST", "delete_user"): self.delete_user,
                ("POST", "suspend_user"): self.suspend_user,
                ("GET", "user_progress"): self.user_progress,
                ("GET", "robot"): self.get_robot,
                ("POST", "robot"): self.save_robot,
                ("POST", "robot_score"): self.save_robot_score,
                ("GET", "team"): self.get_team,
                ("GET", "team_public"): self.team_public,
                ("GET", "team_ics"): self.team_ics,
                ("POST", "team_avail"): self.team_avail,
                ("POST", "team_away"): self.team_away,
                ("POST", "team_volunteer"): self.team_volunteer,
                ("POST", "team_parent"): self.team_parent,
                ("POST", "team_meeting"): self.team_meeting,
                ("POST", "team_emails"): self.team_emails,
                ("POST", "team_email_test"): self.team_email_test,
                ("POST", "team_family_email"): self.team_family_email,
                ("POST", "team_reminder"): self.team_reminder,
                ("POST", "team_email_kids"): self.team_email_kids,
                ("POST", "team_my_email"): self.team_my_email,
                ("POST", "team_parent_email_remove"): self.team_parent_email_remove,
                ("GET", "reminder_cron"): self.reminder_cron,
                ("GET", "chat_sync"): self.chat_sync,
                ("GET", "chat_channel"): self.chat_channel,
                ("GET", "chat_thread"): self.chat_thread,
                ("GET", "chat_members"): self.chat_members,
                ("GET", "chat_img"): self.chat_img,
                ("GET", "chat_file"): self.chat_file,
                ("POST", "chat_file_start"): self.chat_file_start,
                ("POST", "chat_file_chunk"): self.chat_file_chunk,
                ("GET", "chat_mentions"): self.chat_mentions,
                ("GET", "chat_search"): self.chat_search,
                ("GET", "chat_admin_state"): self.chat_admin_state,
                ("POST", "chat_post"): self.chat_post,
                ("POST", "chat_edit"): self.chat_edit,
                ("POST", "chat_admin"): self.chat_admin,
                ("POST", "chat_group"): self.chat_group,
                ("GET", "forms_list"): self.forms_list,
                ("GET", "agenda_state"): self.agenda_state,
                ("POST", "agenda_send"): self.agenda_send,
                ("GET", "form_get"): self.form_get,
                ("GET", "form_results"): self.form_results,
                ("POST", "form_save"): self.form_save,
                ("POST", "form_respond"): self.form_respond,
                ("POST", "form_response_delete"): self.form_response_delete,
                ("GET", "chat_push_state"): self.chat_push_state,
                ("POST", "chat_push"): self.chat_push,
                ("POST", "team_mentor"): self.team_mentor,
                ("POST", "mentor_avail"): self.mentor_avail,
                ("POST", "mentor_away"): self.mentor_away,
                ("GET", "hours"): self.get_hours,
                ("POST", "hours"): self.save_hours,
                ("POST", "hours_decide"): self.hours_decide,
                ("GET", "pm"): self.get_pm,
                ("POST", "pm_task"): self.pm_task,
                ("POST", "pm_post"): self.pm_post,
            }
            fn = routes.get((method, action))
            if not fn:
                raise ApiError(404, "Unknown action.")
            fn()
        except ApiError as e:
            self._send(e.status, {"error": e.message})
        except StoreError:
            self._send(502, {"error": "Could not reach the save server. Try again in a minute."})
        except Exception:
            import traceback
            traceback.print_exc()  # shows up in Vercel function logs
            self._send(500, {"error": "Something went wrong on the server."})

    def _configured(self):
        # With Redis the signing key falls back to the (secret) Redis token; the local
        # dev store has no token, so it needs SESSION_SECRET (tools/dev_server.py sets one).
        has_key = os.environ.get("SESSION_SECRET") or redis_env()[1]
        return bool(
            has_key
            and os.environ.get("ADMIN_USERNAME")
            and os.environ.get("ADMIN_PASSWORD")
            and get_store()
        )

    # --- data helpers

    def _get_json(self, key):
        raw = self.store.cmd("GET", PREFIX + key)
        return json.loads(raw) if raw else None

    def _set_json(self, key, value):
        self.store.cmd("SET", PREFIX + key, json.dumps(value, separators=(",", ":")))

    def _require(self, role):
        sess = self._session()
        if not sess:
            raise ApiError(401, "Please log in.")
        if sess.get("r") == "coach":
            if sess.get("v") != admin_version():
                raise ApiError(401, "Please log in again.")
            if role not in ("coach", "any"):
                raise ApiError(403, "Coach accounts don't play — log in as a student."
                               if role != "mentor" else "Mentors only.")
            return sess, None
        if sess.get("r") == "mentor":
            # Mentors only use the Team Corner. Never let them reach "any" routes, where
            # user None means coach.
            rec = self._get_json("mentoruser:" + sess.get("u", ""))
            if not rec or rec.get("ver") != sess.get("v"):
                raise ApiError(401, "Please log in again.")
            if role != "mentor":
                raise ApiError(403, "Mentor logins can only use the Team Corner page.")
            mentor = next((m for m in self._get_json("team:mentors") or [] if m["id"] == rec["mentorId"]), None)
            if not mentor:
                raise ApiError(401, "This mentor login was removed. Ask the coach.")
            return sess, mentor
        user = self._get_json("user:" + sess.get("u", ""))
        if not user or user.get("ver") != sess.get("v"):
            raise ApiError(401, "Please log in again.")
        if user.get("suspended"):
            raise ApiError(401, "This account is paused for now. Please talk to your coach.")
        if role in ("coach", "mentor"):
            raise ApiError(403, "Coach only." if role == "coach" else "Mentors only.")
        return sess, user

    def _role(self):
        sess = self._session()
        return (sess or {}).get("r")

    def _public_user(self, user):
        return {"username": user["username"], "name": user["name"], "team": user.get("team", ""), "role": "kid"}

    # --- public

    # --- parent approval for student logins: after the right password, the server emails the
    #     child's linked parent(s) a QR code / button. The login page waits (login_poll) and only
    #     gets its session once a parent approves on the page the QR opens (fll-approve.html).
    #   login:pend:<pid>   the waiting login (pid is known only to the browser that logged in)
    #   login:appr:<tok>   approval token from the email -> pid (single use)

    def _send_bytes(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _device_label(self):
        ua = self.headers.get("User-Agent") or ""
        dev = ("iPhone" if "iPhone" in ua else "iPad" if "iPad" in ua else "Android phone/tablet" if "Android" in ua
               else "Chromebook" if "CrOS" in ua else "Windows computer" if "Windows" in ua
               else "Mac" if "Macintosh" in ua else "Linux computer" if "Linux" in ua else "device")
        br = ("Edge" if "Edg/" in ua else "Chrome" if "Chrome/" in ua else "Firefox" if "Firefox/" in ua
              else "Safari" if "Safari/" in ua else "browser")
        return br + " on " + dev

    def _start_login_approval(self, user, payload):
        """Called by login() for a student after the right password. Emails the parents."""
        mapping = self._get_json("team:email_kids") or {}
        emails = [e for e, k in mapping.items() if k == user["username"]]
        if not emails:
            raise ApiError(403, "Before " + user["name"] + " can log in, a parent email must be linked to this account. "
                                "Please ask the coach to add it (Team Corner → Reminders → Parent emails).")
        rl = PREFIX + "login:rl:" + user["username"]
        n = int(self.store.cmd("INCR", rl) or 0)
        if n == 1:
            self.store.cmd("EXPIRE", rl, 3600)
        if n > LOGIN_APPROVALS_PER_HOUR:
            raise ApiError(429, "Too many login requests for this account. Try again in an hour.")
        pid, tok = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        rec = {"u": user["username"], "name": user["name"], "v": payload["v"], "status": "pending",
               "at": int(time.time()), "device": self._device_label(), "tok": tok}
        self.store.cmd("SET", PREFIX + "login:pend:" + pid, json.dumps(rec), "EX", LOGIN_APPROVAL_TTL)
        self.store.cmd("SET", PREFIX + "login:appr:" + tok, pid, "EX", LOGIN_APPROVAL_TTL)
        sent = self._email_login_approval(rec, emails)
        if "error" in sent:
            self.store.cmd("DEL", PREFIX + "login:pend:" + pid, PREFIX + "login:appr:" + tok)
            raise ApiError(503, "We couldn't email the parent approval right now. Please try again in a minute.")
        self._send(200, {"pending": pid, "to": [self._mask_email(e) for e in emails], "name": user["name"],
                         "expires": LOGIN_APPROVAL_TTL})

    def _email_login_approval(self, rec, emails):
        from html import escape as E
        site = "https://www.mechanicalmasters67741.com"
        link = site + "/apps/fll-approve.html?t=" + rec["tok"]
        qr = site + "/api/fll?action=login_qr&t=" + rec["tok"]
        when = time.strftime("%I:%M %p", time.localtime(rec["at"])).lstrip("0")
        text = ("Someone just logged in to " + rec["name"] + "'s Mechanical Masters account (" + rec["device"] + ").\n\n"
                "If this is " + rec["name"] + " (or you), approve it here within 10 minutes:\n" + link + "\n\n"
                "If you didn't expect this, open the link and tap Deny, and tell the coach.\n\n"
                "Mechanical Masters #67741 – please don't reply to this email.")
        page = ('<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.5;color:#0f172a;max-width:560px">'
                "<h2 style=\"margin:0 0 6px\">Approve login for " + E(rec["name"]) + "?</h2>"
                '<p style="margin:0 0 14px;color:#475569">' + E(rec["device"]) + " &middot; just now &middot; expires in 10 minutes</p>"
                '<p>Scan this QR code with your phone camera, or tap the button:</p>'
                '<p><img src="' + qr + '" width="220" height="220" alt="QR code to approve the login" '
                'style="border:1px solid #e2e8f0;border-radius:8px"></p>'
                '<p><a href="' + link + '" style="display:inline-block;padding:12px 20px;border-radius:8px;background:#a3e635;'
                'color:#020617;text-decoration:none;font-weight:700">Approve or deny this login</a></p>'
                '<p style="color:#64748b;font-size:13px">If you didn&#8217;t expect this, open the link and tap <b>Deny</b>, '
                "and tell the coach. Mechanical Masters #67741 &middot; please don&#8217;t reply to this email.</p></div>")
        return self._resend_batch([{"to": emails, "subject": "Approve login for " + rec["name"] + " – Mechanical Masters",
                                    "text": text, "html": page}])

    def team_login_approval(self):
        """Coach: {on: bool} - require a parent's QR approval for every student login."""
        self._require("coach")
        on = bool(self.body.get("on"))
        if on:
            mapping = self._get_json("team:email_kids") or {}
            linked = set(mapping.values())
            missing = []
            for k in self._team_members():
                if k not in linked:
                    u = self._get_json("user:" + k) or {}
                    missing.append(u.get("name", k))
            if missing and not self.body.get("force"):
                raise ApiError(409, "These students have no parent email linked yet and could not log in: " +
                               ", ".join(missing) + ". Link their parents' emails below first.")
        self._set_json("team:login_approval", {"on": on, "at": int(time.time())})
        self._send(200, {"ok": True, "on": on})

    def login_poll(self):
        """POST {pid}: the waiting login page asks whether a parent approved yet."""
        pid = str(self.body.get("pid") or "")[:64]
        key = PREFIX + "login:pend:" + pid
        rec = self._get_json("login:pend:" + pid) if pid else None
        if not rec:
            raise ApiError(410, "This login request expired. Please log in again.")
        if rec["status"] == "denied":
            self.store.cmd("DEL", key)
            raise ApiError(403, "A parent didn't approve this login.")
        if rec["status"] != "approved":
            return self._send(200, {"pending": True})
        user = self._get_json("user:" + rec["u"])
        if not user or user.get("ver") != rec["v"] or user.get("suspended"):
            self.store.cmd("DEL", key)
            raise ApiError(403, "This account changed. Please log in again.")
        self.store.cmd("DEL", key)
        payload = {"u": rec["u"], "r": "kid", "v": rec["v"], "exp": int(time.time()) + SESSION_DAYS * 86400}
        self._send(200, {"user": self._public_user(user)}, cookie=self._cookie(sign(payload), SESSION_DAYS * 86400))

    def login_cancel(self):
        pid = str(self.body.get("pid") or "")[:64]
        rec = self._get_json("login:pend:" + pid) if pid else None
        if rec:
            self.store.cmd("DEL", PREFIX + "login:pend:" + pid, PREFIX + "login:appr:" + rec.get("tok", ""))
        self._send(200, {"ok": True})

    def _approval(self, tok):
        tok = str(tok or "")[:64]
        pid = self.store.cmd("GET", PREFIX + "login:appr:" + tok) if tok else None
        rec = self._get_json("login:pend:" + pid) if pid else None
        if not rec or rec.get("tok") != tok:
            raise ApiError(410, "This approval link has expired or was already used.")
        return pid, rec

    def login_approve_info(self):
        """GET ?t=: what the parent is approving (no login needed: the emailed link is the key)."""
        _, rec = self._approval(self.query.get("t"))
        self._send(200, {"name": rec["name"], "device": rec["device"], "at": rec["at"], "status": rec["status"],
                         "left": max(0, LOGIN_APPROVAL_TTL - (int(time.time()) - rec["at"]))})

    def login_approve(self):
        """POST {t, approve: true|false}: the parent's decision (link works once)."""
        tok = self.body.get("t")
        pid, rec = self._approval(tok)
        rec["status"] = "approved" if self.body.get("approve") else "denied"
        left = max(30, LOGIN_APPROVAL_TTL - (int(time.time()) - rec["at"]))
        self.store.cmd("SET", PREFIX + "login:pend:" + pid, json.dumps(rec), "EX", left)
        self.store.cmd("DEL", PREFIX + "login:appr:" + str(tok))
        self._send(200, {"ok": True, "status": rec["status"], "name": rec["name"]})

    def login_qr(self):
        """GET ?t=: PNG QR code of the approval link (for the email)."""
        tok = str(self.query.get("t") or "")[:64]
        if not tok or not self.store.cmd("GET", PREFIX + "login:appr:" + tok):
            raise ApiError(410, "Expired.")
        import io
        import segno
        buf = io.BytesIO()
        segno.make("https://www.mechanicalmasters67741.com/apps/fll-approve.html?t=" + tok, error="m").save(
            buf, kind="png", scale=8, border=2)
        self._send_bytes(buf.getvalue(), "image/png")

    def login(self):
        username = clean_text(self.body.get("username"), 40).lower()
        password = self.body.get("password") or ""
        if not username or not isinstance(password, str) or not password:
            raise ApiError(400, "Type your username and password.")

        ip_key = PREFIX + "fail:ip:" + self._client_ip()
        user_key = PREFIX + "fail:user:" + username
        fails = self.store.pipeline([["GET", ip_key], ["GET", user_key]])
        if int(fails[0] or 0) >= 30 or int(fails[1] or 0) >= 8:
            raise ApiError(429, "Too many tries. Wait 15 minutes, or ask your coach.")

        admin_user = os.environ["ADMIN_USERNAME"].strip().lower()
        payload = None
        reply = None
        if hmac.compare_digest(username, admin_user):
            if hmac.compare_digest(password.encode(), os.environ["ADMIN_PASSWORD"].encode()):
                payload = {"u": admin_user, "r": "coach", "v": admin_version()}
                reply = {"user": {"username": admin_user, "name": "Coach", "role": "coach"}}
        else:
            user = self._get_json("user:" + username)
            mrec = None if user else self._get_json("mentoruser:" + username)
            if user:
                _, digest = hash_password(password, user["salt"])
                if hmac.compare_digest(digest, user["hash"]):
                    if user.get("suspended"):
                        raise ApiError(403, "This account is paused for now. Please talk to your coach.")
                    payload = {"u": username, "r": "kid", "v": user["ver"]}
                    reply = {"user": self._public_user(user)}
                    # When the coach has switched it on, a parent must approve every student login
                    # (QR code emailed to the parent).
                    if (self._get_json("team:login_approval") or {}).get("on"):
                        self.store.cmd("DEL", user_key)
                        return self._start_login_approval(user, payload)
            elif mrec:
                _, digest = hash_password(password, mrec["salt"])
                mentor = next((m for m in self._get_json("team:mentors") or [] if m["id"] == mrec["mentorId"]), None)
                if mentor and hmac.compare_digest(digest, mrec["hash"]):
                    payload = {"u": username, "r": "mentor", "v": mrec["ver"]}
                    reply = {"user": self._mentor_user(username, mentor)}
            else:
                hash_password(password)  # same timing whether or not the user exists

        if not payload:
            self.store.pipeline([
                ["INCR", ip_key], ["EXPIRE", ip_key, 900],
                ["INCR", user_key], ["EXPIRE", user_key, 900],
            ])
            raise ApiError(401, "That username and password don't match. Check with your coach.")

        self.store.cmd("DEL", user_key)
        payload["exp"] = int(time.time()) + SESSION_DAYS * 86400
        self._send(200, reply, cookie=self._cookie(sign(payload), SESSION_DAYS * 86400))

    def logout(self):
        self._send(200, {"ok": True}, cookie=self._cookie("", 0))

    def _mentor_user(self, username, mentor):
        return {"username": username, "name": mentor["name"], "role": "mentor", "mentorId": mentor["id"]}

    def me(self):
        if self._role() == "mentor":
            sess, mentor = self._require("mentor")
            return self._send(200, {"user": self._mentor_user(sess["u"], mentor)})
        sess, user = self._require("any")
        if user is None:
            return self._send(200, {"user": {"username": sess["u"], "name": "Coach", "role": "coach"}})
        self._send(200, {"user": self._public_user(user)})

    # --- kid

    def get_progress(self):
        sess, _ = self._require("kid")
        self._send(200, {"progress": self._get_json("progress:" + sess["u"]) or {}})

    def save_progress(self):
        sess, _ = self._require("kid")
        progress = self.body.get("progress")
        if not isinstance(progress, dict):
            raise ApiError(400, "Bad progress data.")
        progress["savedAt"] = int(time.time())
        if len(json.dumps(progress)) > MAX_PROGRESS_BYTES:
            raise ApiError(413, "Your notes are too long to save. Make some shorter.")
        self._set_json("progress:" + sess["u"], progress)
        self.store.cmd("SET", PREFIX + "seen:" + sess["u"], str(int(time.time())))
        self._send(200, {"ok": True, "savedAt": progress["savedAt"]})

    def _mission_param(self, value):
        if not isinstance(value, str) or not MISSION_RE.match(value):
            raise ApiError(400, "Unknown mission.")
        return value

    def get_sketch(self):
        sess, user = self._require("any")
        mission = self._mission_param(self.query.get("mission"))
        username = sess["u"] if user is not None else clean_text(self.query.get("username"), 40).lower()
        image = self.store.cmd("GET", PREFIX + f"sketch:{username}:{mission}")
        self._send(200, {"image": image})

    def save_sketch(self):
        sess, _ = self._require("kid")
        mission = self._mission_param(self.body.get("mission"))
        image = self.body.get("image")
        if image in (None, ""):
            self.store.cmd("DEL", PREFIX + f"sketch:{sess['u']}:{mission}")
            return self._send(200, {"ok": True})
        if not isinstance(image, str) or not re.match(r"^data:image/(png|jpeg);base64,[A-Za-z0-9+/=]+$", image):
            raise ApiError(400, "Bad picture.")
        if len(image) > MAX_SKETCH_BYTES:
            raise ApiError(413, "That drawing is too big to save. Try clearing some of it.")
        self.store.cmd("SET", PREFIX + f"sketch:{sess['u']}:{mission}", image)
        self._send(200, {"ok": True})

    # --- Pybricks Robot Lab (kid)

    def _map_id(self, value):
        if not isinstance(value, str) or not MAP_ID_RE.match(value):
            raise ApiError(400, "Unknown map.")
        return value

    def _clean_setup(self, raw):
        if not isinstance(raw, dict):
            raise ApiError(400, "Bad robot setup.")
        out = {}
        for key, kind in ROBOT_SETUP_KEYS.items():
            v = raw.get(key)
            ok = isinstance(v, str) and (v in "ABCDEF" and len(v) == 1 or (kind == "sensor" and v == "none"))
            if not ok:
                raise ApiError(400, "Bad robot setup.")
            out[key] = v
        out["mirrored"] = "right" if raw.get("mirrored") == "right" else "left"
        out["armUp"] = -1 if raw.get("armUp") == -1 else 1
        try:
            out["wheel"] = float(raw.get("wheel"))
            out["track"] = float(raw.get("track"))
        except (TypeError, ValueError):
            raise ApiError(400, "Bad robot setup.")
        if not (20 <= out["wheel"] <= 150 and 60 <= out["track"] <= 250):
            raise ApiError(400, "Bad robot setup.")
        return out

    def get_robot(self):
        sess, _ = self._require("kid")
        self._send(200, {
            "robot": self._get_json("robot:" + sess["u"]) or {},
            "scores": self._get_json("robotscore:" + sess["u"]) or {},
        })

    def save_robot(self):
        """Save the robot setup and/or one map's program: {setup?, mapId?, code?}."""
        sess, _ = self._require("kid")
        doc = self._get_json("robot:" + sess["u"]) or {}
        if "setup" in self.body:
            doc["setup"] = self._clean_setup(self.body.get("setup"))
        if "mapId" in self.body:
            map_id = self._map_id(self.body.get("mapId"))
            code = self.body.get("code")
            if not isinstance(code, str):
                raise ApiError(400, "Bad program.")
            if len(code) > MAX_ROBOT_CODE:
                raise ApiError(413, "That program is too long to save.")
            doc.setdefault("code", {})[map_id] = code
        doc["savedAt"] = int(time.time())
        if len(json.dumps(doc)) > MAX_ROBOT_BYTES:
            raise ApiError(413, "Your programs are too long to save. Make some shorter.")
        self._set_json("robot:" + sess["u"], doc)
        self.store.cmd("SET", PREFIX + "seen:" + sess["u"], str(int(time.time())))
        self._send(200, {"ok": True, "savedAt": doc["savedAt"]})

    def save_robot_score(self):
        """Record one finished run: {mapId, mapName, score, total, missions: [ids]}. Keeps the best."""
        sess, _ = self._require("kid")
        map_id = self._map_id(self.body.get("mapId"))
        try:
            score = int(self.body.get("score"))
            total = int(self.body.get("total"))
        except (TypeError, ValueError):
            raise ApiError(400, "Bad score.")
        if not (0 <= score <= total <= 1000):
            raise ApiError(400, "Bad score.")
        missions = self.body.get("missions") or []
        if not isinstance(missions, list):
            raise ApiError(400, "Bad score.")
        missions = [clean_text(m, 24) for m in missions[:20] if isinstance(m, str)]
        scores = self._get_json("robotscore:" + sess["u"]) or {}
        rec = scores.get(map_id) or {"best": 0, "runs": 0}
        now = int(time.time())
        rec["runs"] = int(rec.get("runs", 0)) + 1
        rec["last"] = score
        rec["lastAt"] = now
        rec["total"] = total
        rec["name"] = clean_text(self.body.get("mapName"), 40) or map_id
        if score >= int(rec.get("best", 0)):
            if score > int(rec.get("best", 0)) or not rec.get("bestAt"):
                rec["bestAt"] = now
            rec["best"] = score
            rec["missions"] = missions
        scores[map_id] = rec
        self._set_json("robotscore:" + sess["u"], scores)
        self.store.cmd("SET", PREFIX + "seen:" + sess["u"], str(now))
        self._send(200, {"ok": True, "best": rec["best"]})

    # --- coach

    def list_users(self):
        self._require("coach")
        names = sorted(self.store.cmd("SMEMBERS", PREFIX + "users") or [])
        users = []
        if names:
            keys = []
            for n in names:
                keys += [PREFIX + "user:" + n, PREFIX + "progress:" + n, PREFIX + "seen:" + n,
                         PREFIX + "robotscore:" + n]
            raw = self.store.cmd("MGET", *keys)
            for i, n in enumerate(names):
                user_raw, prog_raw, seen, robot_raw = raw[4 * i: 4 * i + 4]
                if not user_raw:
                    continue
                user = json.loads(user_raw)
                prog = json.loads(prog_raw) if prog_raw else {}
                users.append({
                    "username": n,
                    "name": user["name"],
                    "team": user.get("team", ""),
                    "created": user.get("created"),
                    "suspended": bool(user.get("suspended")),
                    "lastActive": int(seen) if seen else None,
                    "missions": {
                        mid: {"status": m.get("status", "new"), "updated": m.get("updated")}
                        for mid, m in (prog.get("missions") or {}).items()
                        if isinstance(m, dict)
                    },
                    "robot": json.loads(robot_raw) if robot_raw else {},
                })
        self._send(200, {"users": users})

    def _new_password(self):
        password = self.body.get("password") or ""
        if not isinstance(password, str) or not (6 <= len(password) <= 64):
            raise ApiError(400, "Passwords must be 6 to 64 characters.")
        return password

    def create_user(self):
        self._require("coach")
        name = clean_text(self.body.get("name"), 40)
        team = clean_text(self.body.get("team"), 40)
        username = clean_text(self.body.get("username"), 24).lower()
        password = self._new_password()
        if not name:
            raise ApiError(400, "Type the student's name.")
        if not USERNAME_RE.match(username):
            raise ApiError(400, "Usernames are 3-24 letters/numbers (dots, dashes and underscores are OK).")
        if username == os.environ["ADMIN_USERNAME"].strip().lower():
            raise ApiError(400, "That username is taken.")
        if self._get_json("user:" + username) or self._get_json("mentoruser:" + username):
            raise ApiError(409, "That username is taken. Try another.")
        salt, digest = hash_password(password)
        user = {
            "username": username, "name": name, "team": team,
            "salt": salt, "hash": digest, "ver": secrets.token_hex(4),
            "created": int(time.time()),
        }
        self._set_json("user:" + username, user)
        self.store.cmd("SADD", PREFIX + "users", username)
        self._send(200, {"user": self._public_user(user)})

    def _target_user(self):
        username = clean_text(self.body.get("username") or self.query.get("username") or "", 40).lower()
        user = self._get_json("user:" + username)
        if not user:
            raise ApiError(404, "No student with that username.")
        return user

    def reset_password(self):
        self._require("coach")
        user = self._target_user()
        user["salt"], user["hash"] = hash_password(self._new_password())
        user["ver"] = secrets.token_hex(4)  # logs the student out on other devices
        self._set_json("user:" + user["username"], user)
        self._send(200, {"ok": True})

    def suspend_user(self):
        """Coach: {username, suspended: true|false}. A paused student can't log in or use anything;
        all their work is kept. Pausing also logs them out everywhere."""
        self._require("coach")
        user = self._target_user()
        user["suspended"] = bool(self.body.get("suspended"))
        if user["suspended"]:
            user["ver"] = secrets.token_hex(4)
        self._set_json("user:" + user["username"], user)
        self._send(200, {"ok": True, "suspended": user["suspended"]})

    def delete_user(self):
        self._require("coach")
        user = self._target_user()
        u = user["username"]
        keys = [PREFIX + k for k in (f"user:{u}", f"progress:{u}", f"seen:{u}", f"robot:{u}", f"robotscore:{u}",
                                     f"team:avail:{u}", f"team:away:{u}", f"team:parents:{u}")]
        keys += [PREFIX + f"sketch:{u}:M{i:02d}" for i in range(1, 16)]
        self.store.pipeline([["DEL", *keys], ["SREM", PREFIX + "users", u]])
        self._send(200, {"ok": True})

    def user_progress(self):
        self._require("coach")
        user = self._target_user()
        progress = self._get_json("progress:" + user["username"]) or {}
        self._send(200, {
            "user": self._public_user(user), "progress": progress,
            "robot": self._get_json("robot:" + user["username"]) or {},
            "robotScores": self._get_json("robotscore:" + user["username"]) or {},
        })

    # --- Team page: meeting availability + parent volunteer sign-up

    def _parent(self):
        parent = self.body.get("parent")
        if parent not in PARENTS:
            raise ApiError(400, "Tell us if you are the mother, father or the student first.")
        return PARENTS[parent]

    def _signer(self, username):
        """(role label, parent's saved name) for stamping an answer: ("Mother", "Priya")."""
        by = self._parent()
        if self.body.get("parent") == "self":
            user = self._get_json("user:" + username) or {}
            return by, user.get("name", "")
        names = self._get_json("team:parents:" + username) or {}
        return by, names.get(self.body.get("parent"), "")

    def _date(self, value, what="date"):
        if not isinstance(value, str) or not DATE_RE.match(value):
            raise ApiError(400, f"Pick a {what}.")
        return value

    def _time(self, value):
        if value in (None, ""):
            return ""
        if not isinstance(value, str) or not TIME_RE.match(value):
            raise ApiError(400, "Bad time.")
        return value

    def _id(self, value, what="item"):
        if not isinstance(value, str) or not ID_RE.match(value):
            raise ApiError(400, f"Unknown {what}.")
        return value

    def _meetings(self):
        return self._get_json("team:meetings") or []

    def _meeting(self, meeting_id):
        meeting_id = self._id(meeting_id, "meeting")
        for m in self._meetings():
            if m["id"] == meeting_id:
                return m
        raise ApiError(404, "That meeting no longer exists.")

    def _away_entry(self, by, name=""):
        start = self._date(self.body.get("from"), "start date")
        end = self._date(self.body.get("to"), "end date")
        if end < start:
            raise ApiError(400, "The end date is before the start date.")
        return {"id": secrets.token_hex(4), "from": start, "to": end,
                "note": clean_text(self.body.get("note"), 80), "by": by, "name": name}

    def _counts(self, meetings):
        """Per meeting: kids coming (everyone, unless a parent/coach said No or the date is in
        their time away), maybe, absent; and mentors who said yes / maybe."""
        names = self._team_members()
        keys = []
        for n in names:
            keys += [PREFIX + "team:avail:" + n, PREFIX + "team:away:" + n]
        raw = self.store.cmd("MGET", *keys) if keys else []
        kids = [(json.loads(raw[2 * i]) if raw[2 * i] else {}, json.loads(raw[2 * i + 1]) if raw[2 * i + 1] else [])
                for i in range(len(names))]
        mentors = self._get_json("team:mentors") or []
        out = {}
        for m in meetings:
            absent = maybe = 0
            for avail, away in kids:
                s = (avail.get(m["id"]) or {}).get("s")
                if s == "no" or (not s and any(a["from"] <= m["date"] <= a["to"] for a in away)):
                    absent += 1
                elif s == "maybe":
                    maybe += 1
            ms = [(mt.get("avail", {}).get(m["id"]) or {}).get("s") for mt in mentors]
            out[m["id"]] = {
                "kids": {"coming": len(kids) - absent, "maybe": maybe, "absent": absent, "total": len(kids)},
                "mentors": {"coming": ms.count("yes"), "maybe": ms.count("maybe"), "total": len(mentors)},
            }
        return out

    def get_team(self):
        meetings = self._meetings()
        if self._role() == "mentor":
            sess, mentor = self._require("mentor")
            vol_raw = self.store.cmd("MGET", *[PREFIX + "team:vol:" + m["id"] for m in meetings]) if meetings else []
            return self._send(200, {
                "meetings": meetings,
                "volunteers": {m["id"]: json.loads(v) for m, v in zip(meetings, vol_raw) if v},
                "counts": self._counts(meetings),
                "mentor": {"avail": mentor.get("avail", {}), "away": mentor.get("away", [])},
            })
        sess, user = self._require("any")
        vol_raw = self.store.cmd("MGET", *[PREFIX + "team:vol:" + m["id"] for m in meetings]) if meetings else []
        volunteers = {m["id"]: json.loads(v) for m, v in zip(meetings, vol_raw) if v}
        out = {"meetings": meetings, "volunteers": volunteers, "counts": self._counts(meetings)}
        if user is not None:
            out["mine"] = {
                "avail": self._get_json("team:avail:" + sess["u"]) or {},
                "away": self._get_json("team:away:" + sess["u"]) or [],
                "parents": self._get_json("team:parents:" + sess["u"]) or {},
            }
            out["emailChoices"] = self._email_choices(sess["u"])
            posts = self._get_json("pm:posts") or []
            out["captain"] = any(p["username"] == sess["u"] and p["area"] == "all" for p in posts)
            if out["captain"]:
                out["canEmail"] = bool(os.environ.get("RESEND_API_KEY", "").strip())
                # Captain / Vice Captain: read-only list of who will be away (dates + note only).
                names = self._team_members()
                raw = self.store.cmd("MGET", *[PREFIX + k + n for n in names for k in ("user:", "team:away:")]) if names else []
                team_away = []
                for i, n in enumerate(names):
                    u_raw, w_raw = raw[2 * i], raw[2 * i + 1]
                    away = json.loads(w_raw) if w_raw else []
                    if u_raw and away:
                        team_away.append({"name": json.loads(u_raw)["name"],
                                          "away": [{"from": a["from"], "to": a["to"], "note": a.get("note", "")} for a in away]})
                out["teamAway"] = team_away
            return self._send(200, out)
        # coach: everyone's availability and time away
        names = self._team_members()
        kids = []
        if names:
            keys = []
            for n in names:
                keys += [PREFIX + "user:" + n, PREFIX + "team:avail:" + n, PREFIX + "team:away:" + n,
                         PREFIX + "team:parents:" + n]
            raw = self.store.cmd("MGET", *keys)
            for i, n in enumerate(names):
                u_raw, a_raw, w_raw, p_raw = raw[4 * i: 4 * i + 4]
                if not u_raw:
                    continue
                kids.append({
                    "username": n, "name": json.loads(u_raw)["name"],
                    "avail": json.loads(a_raw) if a_raw else {},
                    "away": json.loads(w_raw) if w_raw else [],
                    "parents": json.loads(p_raw) if p_raw else {},
                })
        out["kids"] = kids
        out["mentors"] = self._get_json("team:mentors") or []
        out["parentEmails"] = self._parent_emails()
        out["emailKids"] = self._get_json("team:email_kids") or {}
        out["parentAdded"] = self._get_json("team:parent_emails_added") or []
        out["loginApproval"] = bool((self._get_json("team:login_approval") or {}).get("on"))
        out["reminder"] = self._get_json("team:reminder") or {"weekday": -1}
        out["notifyEmails"] = self._get_json("team:notify_emails") or []
        out["canEmail"] = bool(os.environ.get("RESEND_API_KEY", "").strip())
        self._send(200, out)

    def _team_members(self):
        """Kid usernames on the team, without test logins such as "demo"."""
        names = self.store.cmd("SMEMBERS", PREFIX + "users") or []
        return sorted(n for n in names if n.lower() not in TEAM_EXCLUDE)

    def team_ics(self):
        """No login: iCalendar feed of team events for Google / Apple Calendar subscriptions.
        Same privacy as team_public: event names and times only, no place, notes or names."""
        def esc(text):
            return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
                    .replace("\r", "").replace("\n", "\\n"))

        def fold(line):  # RFC 5545: lines over 75 octets continue with a leading space
            out, raw = [], line.encode()
            while len(raw) > 75:
                cut = 75
                while cut > 0 and (raw[cut] & 0xC0) == 0x80:  # don't split a UTF-8 character
                    cut -= 1
                out.append(raw[:cut].decode())
                raw = b" " + raw[cut:]
            out.append(raw.decode())
            return "\r\n".join(out)

        labels = {"meeting": "Team meeting", "zoo": "Zoo visit", "fundraiser": "Fundraiser",
                  "team_visit": "Visit another team", "outreach": "Outreach / demo",
                  "competition": "Competition", "other": "Team activity"}
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        lines = [
            "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Mechanical Masters FLL//Team Corner//EN",
            "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
            "X-WR-CALNAME:Mechanical Masters FLL", "X-WR-TIMEZONE:" + TEAM_TZ,
            "REFRESH-INTERVAL;VALUE=DURATION:PT6H", "X-PUBLISHED-TTL:PT6H",
            # US Eastern time rules, so times show correctly in every calendar app
            "BEGIN:VTIMEZONE", "TZID:" + TEAM_TZ,
            "BEGIN:DAYLIGHT", "TZOFFSETFROM:-0500", "TZOFFSETTO:-0400", "TZNAME:EDT",
            "DTSTART:19700308T020000", "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU", "END:DAYLIGHT",
            "BEGIN:STANDARD", "TZOFFSETFROM:-0400", "TZOFFSETTO:-0500", "TZNAME:EST",
            "DTSTART:19701101T020000", "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU", "END:STANDARD",
            "END:VTIMEZONE",
        ]
        for m in self._meetings():
            status = m.get("status", "proposed")
            day = m["date"].replace("-", "")
            name = m.get("title") or labels.get(m.get("type"), "Team meeting")
            if status == "proposed":
                name += " (proposed)"
            lines += ["BEGIN:VEVENT", "UID:" + m["id"] + "@mechanical-masters-fll", "DTSTAMP:" + stamp,
                      "SUMMARY:" + esc("FLL: " + name)]
            if m.get("start"):
                end = m.get("end") if m.get("end") and m["end"] > m["start"] else None
                if not end:  # no (valid) end time: assume one hour
                    hh, mm = map(int, m["start"].split(":"))
                    end = f"{min(hh + 1, 23):02d}:{mm:02d}"
                lines += [f"DTSTART;TZID={TEAM_TZ}:{day}T{m['start'].replace(':', '')}00",
                          f"DTEND;TZID={TEAM_TZ}:{day}T{end.replace(':', '')}00"]
            else:
                import datetime
                nxt = (datetime.date.fromisoformat(m["date"]) + datetime.timedelta(days=1)).strftime("%Y%m%d")
                lines += ["DTSTART;VALUE=DATE:" + day, "DTEND;VALUE=DATE:" + nxt]
            lines += ["STATUS:" + {"scheduled": "CONFIRMED", "cancelled": "CANCELLED"}.get(status, "TENTATIVE"),
                      "DESCRIPTION:" + esc("Place, details and sign-ups: " + TEAM_PAGE_URL),
                      "URL:" + TEAM_PAGE_URL, "END:VEVENT"]
        lines.append("END:VCALENDAR")
        self._send_text("\r\n".join(fold(l) for l in lines) + "\r\n", "text/calendar; charset=utf-8", "mechanical-masters-fll.ics")

    def team_public(self):
        """No login needed: the calendar shown on the Team Corner login screen.
        Counts only — no kid, parent or volunteer names, and no place or notes."""
        meetings = self._meetings()
        counts = self._counts(meetings)
        raw = self.store.cmd("MGET", *[PREFIX + "team:vol:" + m["id"] for m in meetings]) if meetings else []
        vols = [json.loads(v) if v else {} for v in raw]
        out = []
        for m, vol in zip(meetings, vols):
            item = {
                "id": m["id"], "type": m.get("type", "meeting"), "title": m.get("title", ""),
                "date": m["date"], "start": m.get("start", ""), "end": m.get("end", ""),
                "status": m.get("status", "proposed"),
                "kids": counts[m["id"]]["kids"], "mentors": counts[m["id"]]["mentors"],
            }
            if item["status"] == "scheduled":
                slots = m.get("slots") or {}
                present = vol.get("present") or []
                item["volunteers"] = {
                    "snacks": {"filled": len(vol.get("snacks") or []), "slots": int(slots.get("snacks", 1))},
                    "present": {"count": len(present), "gaps": presence_gaps(m, present)},
                }
            out.append(item)
        self._send(200, {"meetings": out})

    def _team_target(self):
        """Whose answers to change, and who is signing: a parent (kid login) for their own
        child, or the coach for any kid ({username} in the body; stamped "Coach")."""
        sess, user = self._require("any")
        if user is not None:
            return (sess["u"],) + self._signer(sess["u"])
        return self._target_user()["username"], "Coach", ""

    def team_avail(self):
        """Kid login (used by a parent): {meetingId, status: yes|maybe|no|'', parent}.
        Coach: same plus {username}."""
        u, by, name = self._team_target()
        meeting = self._meeting(self.body.get("meetingId"))
        status = self.body.get("status") or ""
        if status and status not in AVAIL:
            raise ApiError(400, "Bad answer.")
        avail = self._get_json("team:avail:" + u) or {}
        if status:
            avail[meeting["id"]] = {"s": status, "by": by, "name": name, "at": int(time.time())}
        else:
            avail.pop(meeting["id"], None)
        self._set_json("team:avail:" + u, avail)
        self._send(200, {"ok": True, "avail": avail})

    def team_away(self):
        """Kid login: {op: add, from, to, note, parent} or {op: remove, id}. Coach: same plus {username}."""
        u, by, name = self._team_target()
        away = self._get_json("team:away:" + u) or []
        op = self.body.get("op")
        if op == "add":
            if len(away) >= MAX_AWAY:
                raise ApiError(400, "That is a lot of trips! Remove an old one first.")
            away.append(self._away_entry(by, name))
            away.sort(key=lambda a: a["from"])
        elif op == "remove":
            away_id = self._id(self.body.get("id"), "trip")
            away = [a for a in away if a["id"] != away_id]
        else:
            raise ApiError(400, "Bad request.")
        self._set_json("team:away:" + u, away)
        self._send(200, {"ok": True, "away": away})

    def team_volunteer(self):
        """Kid login: {meetingId, kind: snacks|present, join: bool, parent}."""
        sess, user = self._require("kid")
        by, name = self._signer(sess["u"])
        if by == "Self":
            raise ApiError(403, "Volunteer sign-ups are for parents.")
        meeting = self._meeting(self.body.get("meetingId"))
        kind = self.body.get("kind")
        if kind not in VOLUNTEER_KINDS:
            raise ApiError(400, "Bad request.")
        key = "team:vol:" + meeting["id"]
        vol = self._get_json(key) or {}
        people = [p for p in vol.get(kind, []) if not (p["u"] == sess["u"] and p["by"] == by)]
        if self.body.get("join"):
            if meeting.get("status") != "scheduled":
                raise ApiError(400, "Sign-up opens once the coach confirms this meeting.")
            entry = {"u": sess["u"], "kid": user["name"], "by": by, "name": name, "at": int(time.time())}
            if kind == "present":
                # No spot limit: each parent says which part of the meeting they can be there for.
                start, end = meeting.get("start", ""), meeting.get("end", "")
                t_from = self._time(self.body.get("from")) or start
                t_to = self._time(self.body.get("to")) or end
                if t_from and t_to:
                    if t_to <= t_from:
                        raise ApiError(400, "The end time must be after the start time.")
                    if start and end and (t_from < start or t_to > end):
                        raise ApiError(400, "Pick a time inside the meeting time.")
                entry["from"], entry["to"] = t_from, t_to
            else:
                slots = int(meeting.get("slots", {}).get(kind, 1))
                if len(people) >= slots:
                    raise ApiError(409, "Sorry, that spot was just taken.")
            people.append(entry)
            people.sort(key=lambda p: p.get("from", ""))
        vol[kind] = people
        self._set_json(key, vol)
        self._send(200, {"ok": True, "volunteers": vol})

    def team_parent(self):
        """Kid login: remember the parents' names for this child: {parent: mother|father, name}."""
        sess, _ = self._require("kid")
        if self._parent() == "Self":
            raise ApiError(400, "Pick Mother or Father to save a parent's name.")
        name = clean_text(self.body.get("name"), 40)
        if not name:
            raise ApiError(400, "Type your name.")
        names = self._get_json("team:parents:" + sess["u"]) or {}
        names[self.body["parent"]] = name
        self._set_json("team:parents:" + sess["u"], names)
        self._send(200, {"ok": True, "parents": names})

    def _captain(self):
        """The logged-in kid if they hold a Captain / Vice Captain post (area "all"), else None."""
        sess, user = self._require("kid")
        posts = self._get_json("pm:posts") or []
        if any(p["username"] == sess["u"] and p["area"] == "all" for p in posts):
            return {"username": sess["u"], "name": user["name"]}
        return None

    def team_meeting(self):
        """Coach: {op: add|update|remove, id?, type, title, date, start, end, place, note, status, slots}.
        type: meeting (default) or an activity such as zoo, fundraiser, team_visit.
        Captain / Vice Captain (kid with an "all" post on the project board) may add sessions and
        change or remove the ones they added."""
        captain = None
        if self._role() == "coach":
            self._require("coach")
        else:
            captain = self._captain()
            if not captain:
                raise ApiError(403, "Only the coach, captain or vice captain can plan sessions.")
        meetings = self._meetings()
        op = self.body.get("op")
        changed_to = None

        def find(meeting_id):
            meeting = next((m for m in meetings if m["id"] == meeting_id), None)
            if not meeting:
                raise ApiError(404, "That meeting no longer exists.")
            if captain and meeting.get("by") != captain["username"]:
                raise ApiError(403, "Captains can only change sessions they added. Ask the coach.")
            return meeting

        if op == "remove":
            meeting_id = self._id(self.body.get("id"), "meeting")
            find(meeting_id)
            meetings = [m for m in meetings if m["id"] != meeting_id]
            self.store.cmd("DEL", PREFIX + "team:vol:" + meeting_id)
        elif op in ("add", "update"):
            if op == "add":
                if len(meetings) >= MAX_MEETINGS:
                    raise ApiError(400, "Too many meetings. Remove some old ones first.")
                kind = self.body.get("type") or "meeting"
                meeting = {"id": secrets.token_hex(4), "status": "proposed", "type": "meeting",
                           "slots": {"snacks": 1, "present": 1 if kind == "meeting" else 0}}
                if captain:
                    meeting["by"] = captain["username"]
                    meeting["byName"] = captain["name"]
                meetings.append(meeting)
            else:
                meeting = find(self._id(self.body.get("id"), "meeting"))
            if op == "add" or "date" in self.body:
                meeting["date"] = self._date(self.body.get("date"))
            for field in ("start", "end"):
                if op == "add" or field in self.body:
                    meeting[field] = self._time(self.body.get(field))
            if op == "add" or "type" in self.body:
                kind = self.body.get("type") or "meeting"
                if kind not in EVENT_TYPES:
                    raise ApiError(400, "Unknown activity type.")
                meeting["type"] = kind
            for field, limit in (("title", 60), ("place", 60), ("note", 120)):
                if op == "add" or field in self.body:
                    meeting[field] = clean_text(self.body.get(field), limit)
            if "status" in self.body:
                if self.body["status"] not in ("proposed", "scheduled", "cancelled"):
                    raise ApiError(400, "Bad status.")
                if meeting.get("status") != self.body["status"] and self.body["status"] != "proposed":
                    changed_to = self.body["status"]
                meeting["status"] = self.body["status"]
            if "slots" in self.body:
                slots = self.body.get("slots")
                if not isinstance(slots, dict):
                    raise ApiError(400, "Bad slots.")
                for kind in VOLUNTEER_KINDS:
                    try:
                        n = int(slots.get(kind, meeting["slots"].get(kind, 1)))
                    except (TypeError, ValueError):
                        raise ApiError(400, "Bad slots.")
                    meeting["slots"][kind] = max(0, min(n, 10))
        else:
            raise ApiError(400, "Bad request.")
        meetings.sort(key=lambda m: (m["date"], m.get("start", "")))
        self._set_json("team:meetings", meetings)
        reply = {"ok": True, "meetings": meetings}
        if self.body.get("notify") and (op == "add" or changed_to):
            reply["notified"] = self._notify_parents(meeting, "new" if op == "add" else changed_to,
                                                     captain["name"] if captain else "Coach")
        self._send(200, reply)

    # --- parent emails about sessions (sent through Resend)

    def team_emails(self):
        """Coach: {emails: [..]} replaces the extra email list (the PARENT_EMAILS parents are
        always emailed as well)."""
        self._require("coach")
        raw = self.body.get("emails")
        if not isinstance(raw, list):
            raise ApiError(400, "Bad request.")
        emails, bad = [], []
        for e in raw:
            e = str(e).strip().strip(",;").strip()
            if not e:
                continue
            if len(e) > 254 or not EMAIL_RE.match(e):
                bad.append(e[:60])
            elif e.lower() not in {x.lower() for x in emails}:
                emails.append(e)
        if bad:
            raise ApiError(400, "These don't look like email addresses: " + ", ".join(bad[:5]))
        if len(emails) > MAX_NOTIFY_EMAILS:
            raise ApiError(400, "Too many emails (the limit is %d)." % MAX_NOTIFY_EMAILS)
        self._set_json("team:notify_emails", emails)
        self._send(200, {"ok": True, "emails": emails})

    def _parent_emails(self):
        """Always emailed: PARENT_EMAILS from the environment (kept out of the public repo)
        plus emails parents added themselves in Team Corner."""
        raw = re.split(r"[\s,;]+", os.environ.get("PARENT_EMAILS", ""))
        out, seen = [], set()
        for e in [e for e in raw if e and EMAIL_RE.match(e)] + (self._get_json("team:parent_emails_added") or []):
            if e.lower() not in seen:
                seen.add(e.lower())
                out.append(e)
        return out[:MAX_NOTIFY_EMAILS]

    @staticmethod
    def _email_id(email):
        return hashlib.sha256(("fll-email:" + email.lower()).encode()).hexdigest()[:12]

    @staticmethod
    def _mask_email(email):
        user, _, domain = email.partition("@")
        return user[:2] + "*" * max(3, min(6, len(user) - 2)) + "@" + domain

    def _email_choices(self, kid_u):
        """For a family: the parent list with addresses partly hidden, marked if theirs."""
        mapping = self._get_json("team:email_kids") or {}
        out = []
        for e in self._parent_emails():
            owner = mapping.get(e.lower())
            out.append({"id": self._email_id(e), "masked": self._mask_email(e),
                        "mine": owner == kid_u, "taken": bool(owner) and owner != kid_u})
        return out

    def team_my_email(self):
        """Kid login used by a parent: {op: pick | unpick, id} or {op: add, email}.
        Links a parent email to this child (for the personal reminder); add also puts a new
        email on the permanent parent list."""
        sess, user = self._require("kid")
        if self._parent() == "Self":
            raise ApiError(403, "Ask a parent to do this part.")
        kid_u = sess["u"]
        mapping = self._get_json("team:email_kids") or {}
        op = self.body.get("op")
        if op in ("pick", "unpick"):
            email = next((e for e in self._parent_emails() if self._email_id(e) == self.body.get("id")), None)
            if not email:
                raise ApiError(404, "That email is no longer on the list.")
            owner = mapping.get(email.lower())
            if op == "pick":
                if owner and owner != kid_u:
                    raise ApiError(409, "That email is already linked to another child. Ask the coach if it's yours.")
                mapping[email.lower()] = kid_u
            else:
                if owner != kid_u:
                    raise ApiError(400, "That email isn't linked to " + user["name"] + ".")
                mapping.pop(email.lower(), None)
        elif op == "add":
            email = str(self.body.get("email") or "").strip()
            if len(email) > 254 or not EMAIL_RE.match(email):
                raise ApiError(400, "That doesn't look like an email address.")
            existing = {e.lower() for e in self._parent_emails()}
            if email.lower() not in existing:
                added = self._get_json("team:parent_emails_added") or []
                if len(added) >= MAX_PARENT_ADDED:
                    raise ApiError(400, "The parent list is full. Ask the coach.")
                added.append(email)
                self._set_json("team:parent_emails_added", added)
            owner = mapping.get(email.lower())
            if owner and owner != kid_u:
                raise ApiError(409, "That email is already linked to another child. Ask the coach if it's yours.")
            mapping[email.lower()] = kid_u
        else:
            raise ApiError(400, "Bad request.")
        self._set_json("team:email_kids", mapping)
        self._send(200, {"ok": True, "emailChoices": self._email_choices(kid_u)})

    def team_parent_email_remove(self):
        """Coach: {email} takes a parent-added email off the permanent list."""
        self._require("coach")
        email = str(self.body.get("email") or "").lower()
        added = [e for e in (self._get_json("team:parent_emails_added") or []) if e.lower() != email]
        self._set_json("team:parent_emails_added", added)
        mapping = self._get_json("team:email_kids") or {}
        mapping.pop(email, None)
        self._set_json("team:email_kids", mapping)
        self._send(200, {"ok": True, "parentEmails": self._parent_emails(), "parentAdded": added, "emailKids": mapping})

    def _notify_emails(self):
        """Everyone who gets session emails: the parent list plus the coach's extra emails."""
        out, seen = [], set()
        for e in self._parent_emails() + (self._get_json("team:notify_emails") or []):
            if e.lower() not in seen:
                seen.add(e.lower())
                out.append(e)
        return out[:MAX_NOTIFY_EMAILS]

    def team_email_test(self):
        """Coach: {to} sends a sample session email to that one address (not to parents)."""
        self._require("coach")
        to = str(self.body.get("to") or "").strip()
        if not EMAIL_RE.match(to):
            raise ApiError(400, "Type the email address to send the test to.")
        sample = {"type": "meeting", "title": "Test session (not real)", "status": "proposed",
                  "date": time.strftime("%Y-%m-%d"), "start": "16:00", "end": "18:00",
                  "place": "Test only", "note": "This is a test email from Team Corner"}
        self._send(200, {"ok": True, "notified": self._notify_parents(sample, "new", "Coach", [to])})

    def team_family_email(self):
        """Coach: {kid, subject, text} emails ONLY that child's linked parent emails (private,
        e.g. a Secret Santa pick). op=preview returns the recipients without sending."""
        from html import escape as E
        self._require("coach")
        kid = str(self.body.get("kid") or "").strip().lower()
        mapping = self._get_json("team:email_kids") or {}
        to = sorted(e for e, k in mapping.items() if k == kid)
        if not kid or not to:
            raise ApiError(400, "No parent email is linked to that student yet.")
        if self.body.get("op") == "preview":
            return self._send(200, {"ok": True, "to": to})
        subject = clean_text(self.body.get("subject"), 150)
        body = self._chat_text(self.body.get("text"), 8000)
        if not subject or not body:
            raise ApiError(400, "Write a subject and a message.")
        foot = "Mechanical Masters #67741 – please don't reply to this email; contact the coach directly."
        page = ('<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.5;color:#0f172a;max-width:640px">'
                '<div style="white-space:pre-wrap">' + E(body) + '</div>'
                '<p style="color:#64748b;font-size:12px">' + E(foot) + '</p></div>')
        result = self._resend_batch([{"to": to, "subject": subject, "text": body + "\n\n" + foot, "html": page}])
        self._send(200, {"ok": True, "to": to, "result": result})

    # --- weekly reminder email to parents: upcoming sessions, volunteer spots, and per family
    #     "can your child come?" + vacation dates. Coach previews / sends; optional weekly auto
    #     send by Vercel cron (/api/reminder-cron), at most once every 5 days.

    def _team_today(self):
        import datetime
        try:
            from zoneinfo import ZoneInfo
            return datetime.datetime.now(ZoneInfo(TEAM_TZ)).date()
        except Exception:
            return (datetime.datetime.utcnow() - datetime.timedelta(hours=5)).date()

    def _reminder_data(self):
        import datetime
        today = self._team_today()
        until = (today + datetime.timedelta(days=REMIND_DAYS)).isoformat()
        meetings = [m for m in self._meetings() if m.get("status") != "cancelled" and today.isoformat() <= m["date"] <= until]
        vols = {}
        if meetings:
            raw = self.store.cmd("MGET", *[PREFIX + "team:vol:" + m["id"] for m in meetings])
            vols = {m["id"]: json.loads(r) for m, r in zip(meetings, raw) if r}
        names = self._team_members()
        kids = {}
        if names:
            keys = []
            for n in names:
                keys += [PREFIX + "user:" + n, PREFIX + "team:avail:" + n, PREFIX + "team:away:" + n]
            raw = self.store.cmd("MGET", *keys)
            for i, n in enumerate(names):
                u_raw, a_raw, w_raw = raw[3 * i: 3 * i + 3]
                if u_raw:
                    kids[n] = {"name": json.loads(u_raw)["name"], "avail": json.loads(a_raw) if a_raw else {},
                               "away": json.loads(w_raw) if w_raw else []}
        return {"today": today.isoformat(), "meetings": meetings, "vols": vols,
                "tasks": [t for t in (self._get_json("pm:tasks") or []) if t.get("status") not in ("done", "abandoned")],
                "counts": self._counts(meetings) if meetings else {}, "kids": kids}

    @staticmethod
    def _fmt_day(date):
        import datetime
        d = datetime.date.fromisoformat(date)
        return d.strftime("%a %b ") + str(d.day)

    @staticmethod
    def _fmt_t(t):
        if not t:
            return ""
        hh, mm = map(int, t.split(":"))
        return "%d:%02d %s" % ((hh - 1) % 12 + 1, mm, "AM" if hh < 12 else "PM")

    def _kid_answer(self, kid, m):
        s = (kid["avail"].get(m["id"]) or {}).get("s")
        if s:
            return {"yes": "Yes", "maybe": "Maybe", "no": "No"}[s]
        if any(a["from"] <= m["date"] <= a["to"] for a in kid["away"]):
            return "Away"
        return ""

    def _reminder_email(self, data, kid_u=None):
        """(subject, text, html) for the general list, or for one family when kid_u is given."""
        from html import escape as E
        labels = {"meeting": "Team meeting", "zoo": "Zoo visit", "fundraiser": "Fundraiser",
                  "team_visit": "Visit another team", "outreach": "Outreach", "competition": "Competition",
                  "other": "Activity"}
        team_url = "https://www.mechanicalmasters67741.com/apps/fll-team.html"
        ics = "webcal://www.mechanicalmasters67741.com/fll-team.ics"
        gcal = "https://calendar.google.com/calendar/r?cid=" + urllib.parse.quote(ics, safe="")
        kid = data["kids"].get(kid_u) if kid_u else None
        text, html = [], []
        green, red, muted = "#3f7d00", "#b91c1c", "#64748b"

        def who(p):
            rel = {"Mother": "mom", "Father": "dad"}.get(p.get("by"), "")
            base = p.get("name") or (p.get("by") or "Parent")
            return base + (" (" + p.get("kid", "") + "'s " + rel + ")" if rel and p.get("kid") else "")

        open_spots = 0
        if kid:
            text += ["Hi " + kid["name"] + "'s family,", ""]
            html.append("<p>Hi " + E(kid["name"]) + "&#8217;s family,</p>")
        else:
            text += ["Hi Mechanical Masters families,", ""]
            html.append("<p>Hi Mechanical Masters families,</p>")
        intro = "Here are our sessions for the next 3 weeks, with the volunteer spots that are still open."
        text += [intro, ""]
        html.append("<p>" + intro + "</p>")

        if kid and data["meetings"]:
            missing = [m for m in data["meetings"] if not self._kid_answer(kid, m)]
            text.append("CAN " + kid["name"].upper() + " COME?")
            html.append('<h3 style="margin:18px 0 6px">Can ' + E(kid["name"]) + " come?</h3><ul style=\"padding-left:18px;margin:0\">")
            for m in data["meetings"]:
                ans = self._kid_answer(kid, m)
                label = self._fmt_day(m["date"]) + " – " + (m.get("title") or labels.get(m.get("type"), "Team meeting"))
                text.append("  " + label + ": " + (ans or "NOT ANSWERED YET"))
                html.append("<li>" + E(label) + ": " + ('<b>' + E(ans) + "</b>" if ans else
                            '<b style="color:' + red + '">not answered yet</b>') + "</li>")
            html.append("</ul>")
            if missing:
                tip = "Please answer for the dates marked \"not answered yet\" so we can plan (log in with " + kid["name"] + "'s FLL login)."
                text.append(tip)
                html.append('<p style="color:' + red + '">' + E(tip) + "</p>")
            ahead = [a for a in kid["away"] if a["to"] >= data["today"]]
            if ahead:
                trips = ", ".join(self._fmt_day(a["from"]) + ("–" + self._fmt_day(a["to"]) if a["to"] != a["from"] else "") for a in ahead)
                line = "Vacation / time away on file: " + trips + "."
            else:
                line = "No vacation dates on file. If " + kid["name"] + " will be away (trips, holidays, other events), please add the dates."
            text += [line, ""]
            html.append("<p>" + E(line) + "</p>")

        if kid:
            mine = [t for t in data.get("tasks", []) if "parent:" + kid_u in t.get("assignees", [])]
            if mine:
                text.append("YOUR TEAM TASKS")
                html.append('<h3 style="margin:18px 0 6px">Your team tasks</h3><ul style="padding-left:18px;margin:0">')
                for t in mine:
                    late = t["end"] < data["today"]
                    line = t["title"] + " – due " + self._fmt_day(t["end"]) + (" (overdue)" if late else "")
                    text.append("  " + line)
                    html.append("<li>" + E(line) + "</li>")
                text.append("")
                html.append("</ul><p>Mark them done in Team Corner → Tasks.</p>")

        text.append("UPCOMING SESSIONS")
        html.append('<h3 style="margin:18px 0 6px">Upcoming sessions</h3>')
        if not data["meetings"]:
            text.append("No sessions planned in the next 3 weeks yet.")
            html.append("<p>No sessions planned in the next 3 weeks yet.</p>")
        for m in data["meetings"]:
            name = m.get("title") or labels.get(m.get("type"), "Team meeting")
            when = self._fmt_day(m["date"]) + (", " + self._fmt_t(m["start"]) + ("–" + self._fmt_t(m["end"]) if m.get("end") else "") if m.get("start") else "")
            confirmed = m.get("status") == "scheduled"
            status = "Confirmed" if confirmed else "Proposed – please answer if your child can come"
            c = data["counts"].get(m["id"], {}).get("kids", {})
            vol = data["vols"].get(m["id"], {})
            text += ["", when + " – " + name + (" @ " + m["place"] if m.get("place") else "") + " (" + status + ")"]
            if m.get("note"):
                text.append("  Note: " + m["note"])
            if c:
                text.append("  Kids: %d coming, %d maybe, %d can't" % (c.get("coming", 0) - c.get("maybe", 0), c.get("maybe", 0), c.get("absent", 0)))
            rows = []
            if confirmed:
                snacks = vol.get("snacks", [])
                slots = int(m.get("slots", {}).get("snacks", 1))
                free = max(0, slots - len(snacks))
                open_spots += free
                s_txt = ", ".join(who(p) for p in snacks)
                rows.append(("Snacks", s_txt, ("%d spot%s OPEN" % (free, "" if free == 1 else "s")) if free else ""))
                if int(m.get("slots", {}).get("present", 1)) > 0:
                    present = vol.get("present", [])
                    gaps = presence_gaps(m, present)
                    p_txt = ", ".join(who(p) + (" " + self._fmt_t(p["from"]) + "–" + self._fmt_t(p["to"]) if p.get("from") and p.get("to") else "") for p in present)
                    if gaps:
                        open_spots += 1
                        need = "whole session" if gaps == [["", ""]] or (len(gaps) == 1 and gaps[0] == [m.get("start"), m.get("end")]) else \
                            ", ".join(self._fmt_t(a) + "–" + self._fmt_t(b) for a, b in gaps)
                        g_txt = "OPEN: need a parent " + need
                    else:
                        g_txt = ""
                    rows.append(("Parent present", p_txt, g_txt))
            else:
                rows.append(("Volunteers", "", "sign-up opens once the session is confirmed"))
            for label, names_txt, open_txt in rows:
                text.append("  " + label + ": " + (names_txt or "nobody yet") + (" – " + open_txt if open_txt else ""))
            html.append('<div style="border:1px solid #e2e8f0;border-radius:10px;padding:10px 12px;margin:8px 0">'
                        '<div style="font-weight:700">' + E(when) + " &middot; " + E(name) + "</div>"
                        '<div style="color:' + (green if confirmed else muted) + ';font-size:13px">' + E(status) +
                        (" &middot; " + E(m["place"]) if m.get("place") else "") + "</div>" +
                        ('<div style="font-size:13px;color:' + muted + '">' + E(m["note"]) + "</div>" if m.get("note") else "") +
                        ('<div style="font-size:13px;margin-top:4px">Kids: %d coming, %d maybe, %d can&#8217;t</div>'
                         % (c.get("coming", 0) - c.get("maybe", 0), c.get("maybe", 0), c.get("absent", 0)) if c else "") +
                        "".join('<div style="font-size:14px;margin-top:4px"><b>' + E(label) + ":</b> " + (E(names_txt) or '<span style="color:' + muted + '">nobody yet</span>') +
                                (' &middot; <b style="color:' + (red if "OPEN" in open_txt else muted) + '">' + E(open_txt) + "</b>" if open_txt else "") + "</div>"
                                for label, names_txt, open_txt in rows) + "</div>")

        if not kid:
            pending = []
            for k in data["kids"].values():
                n = sum(1 for m in data["meetings"] if not self._kid_answer(k, m))
                if n:
                    pending.append("%s (%d)" % (k["name"], n))
            if pending:
                line = "Still waiting for answers for: " + ", ".join(pending) + ". Parents, please log in with your child's FLL login and answer, and add any vacation dates."
                text += ["", line]
                html.append('<p style="color:' + red + '">' + E(line) + "</p>")
        ask = ("Please sign up if you can help: %d volunteer spot%s still open." % (open_spots, "" if open_spots == 1 else "s")) if open_spots else "All volunteer spots are covered – thank you!"
        text += ["", ask, "Answer, sign up and add vacation dates: " + team_url,
                 "Add the team calendar to your phone: " + ics, "Google Calendar: " + gcal, "",
                 "Thank you! – Coach, Mechanical Masters #67741",
                 "Please don't reply to this email; contact the coach directly."]
        btn = 'display:inline-block;padding:10px 16px;border-radius:8px;text-decoration:none;font-weight:700;margin:4px 6px 4px 0;'
        html.append("<p><b>" + E(ask) + "</b></p>"
                    '<p><a href="' + team_url + '" style="' + btn + 'background:#a3e635;color:#020617">Answer &amp; sign up</a>'
                    '<a href="' + gcal + '" style="' + btn + 'background:#e2e8f0;color:#0f172a">Add to Google Calendar</a>'
                    '<a href="' + ics.replace("webcal://", "https://") + '" style="' + btn + 'background:#e2e8f0;color:#0f172a">Calendar file (iPhone / Outlook)</a></p>'
                    '<p style="color:' + muted + ';font-size:12px">Log in with your child&#8217;s FLL login. Please don&#8217;t reply to this email; contact the coach directly.</p>')
        subject = ("Mechanical Masters: " + ("%d volunteer spot%s open – " % (open_spots, "" if open_spots == 1 else "s") if open_spots else "") +
                   "sessions for the next 3 weeks")
        if kid and any(not self._kid_answer(kid, m) for m in data["meetings"]):
            subject = "Can " + kid["name"] + " come? " + subject
        page = ('<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.5;color:#0f172a;max-width:640px">'
                + "".join(html) + "</div>")
        return subject, "\n".join(text), page

    def _reminder_messages(self, data):
        """One personal email per parent mapped to a child; one BCC email for the rest."""
        mapping = self._get_json("team:email_kids") or {}
        emails = self._notify_emails()
        personal, rest = [], []
        for e in emails:
            k = mapping.get(e.lower())
            (personal if k in data["kids"] else rest).append((e, k))
        msgs = []
        for e, k in personal:
            subj, text, page = self._reminder_email(data, k)
            msgs.append({"to": [e], "subject": subj, "text": text, "html": page})
        if rest:
            subj, text, page = self._reminder_email(data)
            msgs.append({"bcc": [e for e, _ in rest], "subject": subj, "text": text, "html": page})
        return msgs

    def _resend_batch(self, msgs):
        """Send several emails in one Resend call. Returns {sent} or {error}."""
        key = os.environ.get("RESEND_API_KEY", "").strip()
        if not key:
            return {"error": "Email is not set up yet (no RESEND_API_KEY)."}
        sender = os.environ.get("NOTIFY_FROM", "").strip() or NOTIFY_FROM_DEFAULT
        own = sender.split("<")[-1].rstrip(">")
        out = []
        for m in msgs:
            for i in range(0, len(m.get("bcc", [None])), 49):
                item = {"from": sender, "subject": m["subject"], "text": m["text"], "html": m["html"]}
                if m.get("bcc"):
                    item.update({"to": [own], "bcc": m["bcc"][i:i + 49]})
                else:
                    item["to"] = m["to"]
                out.append(item)
        url = os.environ.get("RESEND_API_URL", "https://api.resend.com/emails").rstrip("/") + "/batch"
        try:
            req = urllib.request.Request(url, data=json.dumps(out).encode(), method="POST", headers={
                "Authorization": "Bearer " + key, "Content-Type": "application/json",
                "User-Agent": "mechanical-masters-team/1.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                r.read()
        except urllib.error.HTTPError as e:
            return {"error": "Email failed (%d): %s" % (e.code, e.read()[:200].decode("utf-8", "replace"))}
        except Exception as e:
            return {"error": "Email failed: " + type(e).__name__}
        return {"sent": sum(len(x["to"]) - (1 if x.get("bcc") else 0) + len(x.get("bcc", [])) for x in out)}

    def _send_reminder(self, by):
        data = self._reminder_data()
        msgs = self._reminder_messages(data)
        if not msgs:
            return {"error": "No parent emails saved yet."}
        result = self._resend_batch(msgs)
        state = self._get_json("team:reminder") or {}
        if "sent" in result:
            state.update({"lastSent": int(time.time()), "lastBy": by, "lastCount": result["sent"]})
            self._set_json("team:reminder", state)
        return result

    def team_reminder(self):
        """Coach: {op: preview (kid?) | send | settings (weekday: -1 off, 0 Mon .. 6 Sun)}."""
        self._require("coach")
        op = self.body.get("op")
        state = self._get_json("team:reminder") or {"weekday": -1}
        if op == "preview":
            data = self._reminder_data()
            kid = self.body.get("kid") if self.body.get("kid") in data["kids"] else None
            subj, text, page = self._reminder_email(data, kid)
            mapping = self._get_json("team:email_kids") or {}
            emails = self._notify_emails()
            return self._send(200, {"subject": subj, "html": page, "recipients": len(emails),
                                    "personal": sum(1 for e in emails if mapping.get(e.lower()) in data["kids"])})
        if op == "send":
            result = self._send_reminder("Coach")
            return self._send(200, {"ok": True, "result": result, "state": self._get_json("team:reminder") or state})
        if op == "settings":
            try:
                wd = int(self.body.get("weekday"))
            except (TypeError, ValueError):
                raise ApiError(400, "Pick a day.")
            if wd < -1 or wd > 6:
                raise ApiError(400, "Pick a day.")
            state["weekday"] = wd
            self._set_json("team:reminder", state)
            return self._send(200, {"ok": True, "state": state})
        raise ApiError(400, "Bad request.")

    def team_email_kids(self):
        """Coach: {map: {email: kid username or ""}} - which child each parent email belongs to."""
        self._require("coach")
        raw = self.body.get("map")
        if not isinstance(raw, dict):
            raise ApiError(400, "Bad request.")
        kids = set(self._team_members())
        allowed = {e.lower() for e in self._notify_emails()}
        mapping = self._get_json("team:email_kids") or {}
        for e, k in raw.items():
            e = str(e).lower()
            if e not in allowed:
                continue
            if k in kids:
                mapping[e] = k
            else:
                mapping.pop(e, None)
        self._set_json("team:email_kids", mapping)
        self._send(200, {"ok": True, "map": mapping})

    def reminder_cron(self):
        """No login (Vercel cron, daily). Sends the weekly reminder on the coach's chosen day,
        at most once every 5 days, so calling it early or twice can't spam parents."""
        state = self._get_json("team:reminder") or {}
        wd = int(state.get("weekday", -1))
        today = self._team_today()
        if wd < 0 or today.weekday() != wd:
            return self._send(200, {"ok": True, "sent": False, "why": "not today"})
        if time.time() - int(state.get("lastSent", 0)) < 5 * 86400:
            return self._send(200, {"ok": True, "sent": False, "why": "already sent"})
        result = self._send_reminder("Weekly reminder")
        self._send(200, {"ok": True, "sent": "sent" in result})

    def _notify_parents(self, m, kind, by, recipients=None):
        """Email every parent on the list about a session. Returns {sent} or {error}; never raises,
        so a mail problem never loses the saved session."""
        key = os.environ.get("RESEND_API_KEY", "").strip()
        emails = recipients if recipients is not None else self._notify_emails()
        if not key:
            return {"error": "Email is not set up yet (no RESEND_API_KEY)."}
        if not emails:
            return {"error": "No parent emails saved yet."}
        import datetime
        labels = {"meeting": "Team meeting", "zoo": "Zoo visit", "fundraiser": "Fundraiser",
                  "team_visit": "Team visit", "outreach": "Outreach", "competition": "Competition",
                  "other": "Activity"}
        name = m.get("title") or labels.get(m.get("type"), "Team meeting")
        d = datetime.date.fromisoformat(m["date"])
        day = d.strftime("%A, %B ") + str(d.day)

        def t12(t):
            hh, mm = map(int, t.split(":"))
            return "%d:%02d %s" % ((hh - 1) % 12 + 1, mm, "AM" if hh < 12 else "PM")
        when = day + (", " + t12(m["start"]) + (" to " + t12(m["end"]) if m.get("end") else "")
                      if m.get("start") else "")
        head = {"new": ("New session", "A new session has been added" +
                        (" (proposed, please answer if your child can come)" if m.get("status") == "proposed" else "")),
                "scheduled": ("Confirmed", "This session is confirmed and happening"),
                "cancelled": ("Cancelled", "This session has been cancelled")}[kind]
        subject = "%s: %s on %s" % (head[0], name, d.strftime("%a %b ") + str(d.day))
        lines = [head[1] + ".", "", name, when]
        if m.get("place"):
            lines.append("Place: " + m["place"])
        if m.get("note"):
            lines.append("Note: " + m["note"])
        lines += ["", {"new": "Added by ", "scheduled": "Confirmed by ", "cancelled": "Cancelled by "}.get(kind, "Updated by ") + by + ".",
                  "See all sessions and answer for your child: " + TEAM_HUB_URL, "",
                  "Mechanical Masters, FIRST LEGO League team #67741",
                  "You get these emails because the coach added you to the parent list. "
                  "Please don't reply to this email; ask the coach if you'd like to stop."]
        sender = os.environ.get("NOTIFY_FROM", "").strip() or NOTIFY_FROM_DEFAULT
        url = os.environ.get("RESEND_API_URL", "https://api.resend.com/emails")
        sent = 0
        try:
            for i in range(0, len(emails), 49):
                body = json.dumps({"from": sender, "to": [sender.split("<")[-1].rstrip(">")],
                                   "bcc": emails[i:i + 49], "subject": subject,
                                   "text": "\n".join(lines)}).encode()
                req = urllib.request.Request(url, data=body, method="POST", headers={
                    "Authorization": "Bearer " + key, "Content-Type": "application/json",
                    "User-Agent": "mechanical-masters-team/1.0"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    r.read()
                sent += len(emails[i:i + 49])
        except urllib.error.HTTPError as e:
            detail = e.read()[:200].decode("utf-8", "replace")
            return {"error": "Email failed (%d): %s" % (e.code, detail), "sent": sent}
        except Exception as e:  # network trouble
            return {"error": "Email failed: " + type(e).__name__, "sent": sent}
        return {"sent": sent}

    def team_mentor(self):
        """Coach manages mentors (they have no logins):
        {op: add, name} | {op: remove, id} | {op: avail, id, meetingId, status}
        | {op: away_add, id, from, to, note} | {op: away_remove, id, awayId}"""
        self._require("coach")
        mentors = self._get_json("team:mentors") or []
        op = self.body.get("op")
        if op == "add":
            name = clean_text(self.body.get("name"), 40)
            if not name:
                raise ApiError(400, "Type the mentor's name.")
            if len(mentors) >= MAX_MENTORS:
                raise ApiError(400, "Too many mentors.")
            mentors.append({"id": secrets.token_hex(4), "name": name, "avail": {}, "away": []})
        else:
            mentor_id = self._id(self.body.get("id"), "mentor")
            mentor = next((m for m in mentors if m["id"] == mentor_id), None)
            if not mentor:
                raise ApiError(404, "That mentor no longer exists.")
            if op == "remove":
                mentors.remove(mentor)
                keys = [PREFIX + "team:hours:" + mentor["id"]]
                if mentor.get("login"):
                    keys.append(PREFIX + "mentoruser:" + mentor["login"])
                self.store.cmd("DEL", *keys)
            elif op == "login":
                # Coach sets (or resets) the mentor's username and password.
                username = clean_text(self.body.get("username"), 24).lower()
                password = self._new_password()
                if not USERNAME_RE.match(username):
                    raise ApiError(400, "Usernames are 3-24 letters/numbers (dots, dashes and underscores are OK).")
                other = self._get_json("mentoruser:" + username)
                if (username == os.environ["ADMIN_USERNAME"].strip().lower() or self._get_json("user:" + username)
                        or (other and other.get("mentorId") != mentor["id"])):
                    raise ApiError(409, "That username is taken. Try another.")
                if mentor.get("login") and mentor["login"] != username:
                    self.store.cmd("DEL", PREFIX + "mentoruser:" + mentor["login"])
                salt, digest = hash_password(password)
                self._set_json("mentoruser:" + username, {
                    "username": username, "mentorId": mentor["id"], "salt": salt, "hash": digest,
                    "ver": secrets.token_hex(4), "created": int(time.time())})
                mentor["login"] = username
            elif op == "avail":
                meeting = self._meeting(self.body.get("meetingId"))
                status = self.body.get("status") or ""
                if status and status not in AVAIL:
                    raise ApiError(400, "Bad answer.")
                if status:
                    mentor["avail"][meeting["id"]] = {"s": status, "by": "Coach", "at": int(time.time())}
                else:
                    mentor["avail"].pop(meeting["id"], None)
            elif op == "away_add":
                if len(mentor["away"]) >= MAX_AWAY:
                    raise ApiError(400, "Remove an old trip first.")
                mentor["away"].append(self._away_entry("Coach"))
                mentor["away"].sort(key=lambda a: a["from"])
            elif op == "away_remove":
                away_id = self._id(self.body.get("awayId"), "trip")
                mentor["away"] = [a for a in mentor["away"] if a["id"] != away_id]
            else:
                raise ApiError(400, "Bad request.")
        self._set_json("team:mentors", mentors)
        self._send(200, {"ok": True, "mentors": mentors})

    # --- mentor login: their own availability, time away and volunteer hours

    def _save_mentor(self, mentor):
        mentors = self._get_json("team:mentors") or []
        for i, m in enumerate(mentors):
            if m["id"] == mentor["id"]:
                mentors[i] = mentor
        self._set_json("team:mentors", mentors)

    def mentor_avail(self):
        """Mentor: {meetingId, status: yes|maybe|no|''}."""
        _, mentor = self._require("mentor")
        meeting = self._meeting(self.body.get("meetingId"))
        status = self.body.get("status") or ""
        if status and status not in AVAIL:
            raise ApiError(400, "Bad answer.")
        mentor.setdefault("avail", {})
        if status:
            mentor["avail"][meeting["id"]] = {"s": status, "by": mentor["name"], "at": int(time.time())}
        else:
            mentor["avail"].pop(meeting["id"], None)
        self._save_mentor(mentor)
        self._send(200, {"ok": True, "avail": mentor["avail"]})

    def mentor_away(self):
        """Mentor: {op: add, from, to, note} or {op: remove, id}."""
        _, mentor = self._require("mentor")
        away = mentor.setdefault("away", [])
        op = self.body.get("op")
        if op == "add":
            if len(away) >= MAX_AWAY:
                raise ApiError(400, "Remove an old trip first.")
            away.append(self._away_entry(mentor["name"]))
            away.sort(key=lambda a: a["from"])
        elif op == "remove":
            away_id = self._id(self.body.get("id"), "trip")
            mentor["away"] = [a for a in away if a["id"] != away_id]
        else:
            raise ApiError(400, "Bad request.")
        self._save_mentor(mentor)
        self._send(200, {"ok": True, "away": mentor["away"]})

    def get_hours(self):
        """Mentor: their own hours sheet. Coach: every mentor's sheet."""
        if self._role() == "mentor":
            _, mentor = self._require("mentor")
            return self._send(200, {"sheets": [{"id": mentor["id"], "name": mentor["name"],
                                                "hours": self._get_json("team:hours:" + mentor["id"]) or []}]})
        self._require("coach")
        mentors = self._get_json("team:mentors") or []
        raw = self.store.cmd("MGET", *[PREFIX + "team:hours:" + m["id"] for m in mentors]) if mentors else []
        self._send(200, {"sheets": [{"id": m["id"], "name": m["name"], "hours": json.loads(r) if r else []}
                                    for m, r in zip(mentors, raw)]})

    def save_hours(self):
        """Mentor: {op: add, date, start, end, note} or {op: remove, id} (only while still pending)."""
        _, mentor = self._require("mentor")
        key = "team:hours:" + mentor["id"]
        hours = self._get_json(key) or []
        op = self.body.get("op")
        if op == "add":
            if len(hours) >= MAX_HOURS:
                raise ApiError(400, "The sheet is full. Ask the coach to clear old entries.")
            day = self._date(self.body.get("date"))
            start, end = self._time(self.body.get("start")), self._time(self.body.get("end"))
            if not start or not end:
                raise ApiError(400, "Pick the start and end time.")
            if end <= start:
                raise ApiError(400, "The end time must be after the start time.")
            if day > time.strftime("%Y-%m-%d", time.gmtime(time.time() + 86400)):
                raise ApiError(400, "You can only log hours you have already volunteered.")
            (h1, m1), (h2, m2) = map(int, start.split(":")), map(int, end.split(":"))
            hours.append({"id": secrets.token_hex(4), "date": day, "start": start, "end": end,
                          "hours": round(((h2 * 60 + m2) - (h1 * 60 + m1)) / 60, 2),
                          "note": clean_text(self.body.get("note"), 80), "status": "pending", "at": int(time.time())})
            hours.sort(key=lambda e: (e["date"], e["start"]))
        elif op == "remove":
            entry_id = self._id(self.body.get("id"), "entry")
            entry = next((e for e in hours if e["id"] == entry_id), None)
            if entry and entry["status"] != "pending":
                raise ApiError(400, "The coach already checked this entry, so it can't be removed.")
            hours = [e for e in hours if e["id"] != entry_id]
        else:
            raise ApiError(400, "Bad request.")
        self._set_json(key, hours)
        self._send(200, {"ok": True, "hours": hours})

    def hours_decide(self):
        """Coach: {mentorId, id, status: approved|rejected|pending}."""
        self._require("coach")
        mentor_id = self._id(self.body.get("mentorId"), "mentor")
        status = self.body.get("status")
        if status not in ("approved", "rejected", "pending"):
            raise ApiError(400, "Bad status.")
        key = "team:hours:" + mentor_id
        hours = self._get_json(key) or []
        entry = next((e for e in hours if e["id"] == self._id(self.body.get("id"), "entry")), None)
        if not entry:
            raise ApiError(404, "That entry no longer exists.")
        entry["status"] = status
        entry["decidedAt"] = int(time.time()) if status != "pending" else None
        self._set_json(key, hours)
        self._send(200, {"ok": True, "hours": hours})

    # --- team chat (fll-chat.html): Slack-style channels for kids, coach and mentors.
    #
    # No private messages: everything is in channels the whole team (and the coach) can read.
    # Storage (all under PREFIX):
    #   chat:seq            INCR counter -> message ids (monotonic, so "newer" = bigger id)
    #   chat:m:<id>         message JSON (expires after a year)
    #   chat:ch:<ch>        list of top-level message ids in a channel (last CHAT_KEEP kept)
    #   chat:th:<root>      list of reply ids in a thread
    #   chat:rev:<ch>       INCR on every change in the channel (clients poll these cheaply)
    #   chat:last:<ch>      id of the newest message (for unread dots)
    #   chat:pins:<ch>      JSON list of pinned ids
    #   chat:img:<id>       photo as a data: URL (expires after 180 days)
    #   chat:menc:<user>    mention counter, chat:men:<user> list of recent mention ids
    #   chat:channels       JSON list of channels, chat:muted set of muted kid usernames

    def _chat_actor(self):
        """(role, username, display name, extra) for the logged-in kid, mentor or coach."""
        if self._role() == "mentor":
            sess, mentor = self._require("mentor")
            return {"role": "mentor", "u": sess["u"], "name": mentor["name"]}
        sess, user = self._require("any")
        if user is None:
            return {"role": "coach", "u": "coach", "name": "Coach"}
        return {"role": "kid", "u": sess["u"], "name": user["name"]}

    def _chat_channels(self):
        chans = self._get_json("chat:channels")
        if chans is None:
            chans = [dict(c) for c in CHAT_DEFAULT_CHANNELS]
            self._set_json("chat:channels", chans)
        return chans

    @staticmethod
    def _chat_sees(ch, actor):
        """Public channels: everyone. Group chats: their members, and the coach always."""
        if ch.get("archived"):
            return False
        members = ch.get("members")
        return members is None or actor["role"] == "coach" or actor["u"] in members

    def _chat_channel(self, ch_id, actor, posting=False):
        ch = next((c for c in self._chat_channels() if c["id"] == ch_id), None)
        if not ch or not self._chat_sees(ch, actor):
            raise ApiError(404, "That channel doesn't exist.")
        if posting and actor:
            # Announcement channels: only the coach, Captain and Vice Captain post (thread replies are fine).
            if ch.get("readonly") and not self.body.get("parent") and not self._chat_can_plan(actor):
                raise ApiError(403, "Only the coach, captain and vice captain post in #" + ch["name"] +
                               ". You can react or reply in a thread.")
            if actor["role"] == "kid" and actor["u"] in (self.store.cmd("SMEMBERS", PREFIX + "chat:muted") or []):
                raise ApiError(403, "The coach has paused your chat for now.")
        return ch

    def _chat_text(self, value, limit=CHAT_MAX_TEXT):
        if not isinstance(value, str):
            return ""
        value = re.sub(r"[\x00-\x09\x0b-\x1f\x7f]", " ", value).strip()
        value = re.sub(r"\n{4,}", "\n\n\n", value)
        return value[:limit]

    def _chat_msgs(self, ids):
        ids = [i for i in ids if i]
        if not ids:
            return []
        raw = self.store.cmd("MGET", *[PREFIX + "chat:m:" + str(i) for i in ids])
        return [json.loads(r) for r in raw if r]

    def _chat_msg(self, msg_id):
        try:
            msg_id = int(msg_id)
        except (TypeError, ValueError):
            raise ApiError(400, "Bad message.")
        msg = self._get_json("chat:m:%d" % msg_id)
        if not msg:
            raise ApiError(404, "That message no longer exists.")
        return msg

    def _chat_save(self, msg):
        self.store.cmd("SET", PREFIX + "chat:m:%d" % msg["id"], json.dumps(msg), "EX", CHAT_TTL)

    def _chat_bump(self, ch_id):
        self.store.cmd("INCR", PREFIX + "chat:rev:" + ch_id)

    def _chat_can_moderate(self, actor):
        return actor["role"] in ("coach", "mentor")

    def _chat_can_pin(self, actor):
        if actor["role"] in ("coach", "mentor"):
            return True
        posts = self._get_json("pm:posts") or []
        return any(p["username"] == actor["u"] and p["area"] == "all" for p in posts)

    def _chat_can_plan(self, actor):
        """Coach, Captain or Vice Captain (project-board post with area "all")."""
        if actor["role"] == "coach":
            return True
        if actor["role"] != "kid":
            return False
        posts = self._get_json("pm:posts") or []
        return any(p["username"] == actor["u"] and p["area"] == "all" for p in posts)

    def _slot_label(self, date, start, end):
        import datetime
        d = datetime.date.fromisoformat(date)

        def t12(t):
            hh, mm = map(int, t.split(":"))
            return "%d:%02d %s" % ((hh - 1) % 12 + 1, mm, "AM" if hh < 12 else "PM")
        label = d.strftime("%a %b ") + str(d.day)
        if start:
            label += ", " + t12(start) + ("\u2013" + t12(end) if end else "")
        return label

    def _chat_members(self):
        """Everyone who can be @mentioned: [{u, name, role}]."""
        out = [{"u": "coach", "name": "Coach", "role": "coach"}]
        names = self._team_members()
        if names:
            raw = self.store.cmd("MGET", *[PREFIX + "user:" + n for n in names])
            out += [{"u": n, "name": json.loads(r)["name"], "role": "kid"} for n, r in zip(names, raw) if r]
        for m in self._get_json("team:mentors") or []:
            if m.get("login"):
                out.append({"u": m["login"], "name": m["name"], "role": "mentor"})
        return out

    def chat_sync(self):
        """GET: cheap poll. Channel list with change counters and newest ids, plus my mention count."""
        actor = self._chat_actor()
        chans = [c for c in self._chat_channels() if self._chat_sees(c, actor)]
        if self.query.get("vis") == "1":   # the chat is open on screen: no push for this person
            self.store.cmd("SET", PREFIX + "chat:active:" + actor["u"], "1", "EX", 20)
        keys = [PREFIX + "chat:rev:" + c["id"] for c in chans] + [PREFIX + "chat:last:" + c["id"] for c in chans]
        keys.append(PREFIX + "chat:menc:" + actor["u"])
        raw = self.store.cmd("MGET", *keys)
        n = len(chans)
        self._send(200, {
            "me": dict(actor, canModerate=self._chat_can_moderate(actor), canPlan=self._chat_can_plan(actor)),
            "channels": [dict(c, rev=int(raw[i] or 0), last=int(raw[n + i] or 0)) for i, c in enumerate(chans)],
            "mentions": int(raw[2 * n] or 0),
        })

    def chat_channel(self):
        """GET ?ch=<id>: the newest messages of a channel and its pinned messages.
        &before=<message id>: the page of messages just before that one.
        &from=<message id>: everything from that message on (a reader who loaded older ones)."""
        actor = self._chat_actor()
        ch = self._chat_channel(self.query.get("ch"), actor)
        key = PREFIX + "chat:ch:" + ch["id"]
        try:
            before, since = int(self.query.get("before") or 0), int(self.query.get("from") or 0)
        except ValueError:
            raise ApiError(400, "Bad message.")
        if before:
            older = [i for i in self.store.cmd("LRANGE", key, 0, -1) or [] if int(i) < before]
            return self._send(200, {"messages": self._chat_msgs(older[-CHAT_PAGE:]), "more": len(older) > CHAT_PAGE})
        if since:
            all_ids = self.store.cmd("LRANGE", key, 0, -1) or []
            count = max(CHAT_PAGE, sum(1 for i in all_ids if int(i) >= since))
        else:
            all_ids, count = self.store.cmd("LRANGE", key, -CHAT_PAGE - 1, -1) or [], CHAT_PAGE
        ids, more = all_ids[-count:], len(all_ids) > count
        pins = self._get_json("chat:pins:" + ch["id"]) or []
        msgs = self._chat_msgs(ids)
        pinned = self._chat_msgs(pins)
        self._send(200, {"channel": ch, "messages": msgs, "pinned": pinned, "more": more,
                         "canPin": self._chat_can_pin(actor), "me": actor["u"]})

    def chat_thread(self):
        """GET ?id=<root>: a message and all its replies."""
        actor = self._chat_actor()
        root = self._chat_msg(self.query.get("id"))
        self._chat_channel(root["ch"], actor)
        ids = self.store.cmd("LRANGE", PREFIX + "chat:th:%d" % root["id"], 0, -1) or []
        self._send(200, {"root": root, "replies": self._chat_msgs(ids)})

    def chat_members(self):
        self._chat_actor()
        self._send(200, {"members": self._chat_members()})

    def chat_img(self):
        """GET ?id=<message id>: the photo as a data: URL."""
        actor = self._chat_actor()
        msg = self._chat_msg(self.query.get("id"))
        self._chat_channel(msg["ch"], actor)
        data = self.store.cmd("GET", PREFIX + "chat:img:%d" % msg["id"]) if msg.get("img") else None
        if not data:
            raise ApiError(404, "That photo is no longer available.")
        self._send(200, {"data": data})

    # --- file attachments (any document type except programs / web pages)

    def chat_file_start(self):
        """POST {name, size, type}: start an upload. Returns {fid, chunks, chunkSize}."""
        actor = self._chat_actor()
        if actor["role"] == "kid" and actor["u"] in (self.store.cmd("SMEMBERS", PREFIX + "chat:muted") or []):
            raise ApiError(403, "The coach has paused your chat for now.")
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", clean_text(self.body.get("name"), 120)).strip(" .") or "file"
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext in CHAT_FILE_BLOCKED:
            raise ApiError(400, "For safety, ." + ext + " files can't be shared. Try a PDF, document, picture or ZIP.")
        try:
            size = int(self.body.get("size"))
        except (TypeError, ValueError):
            raise ApiError(400, "Bad file.")
        if size <= 0:
            raise ApiError(400, "That file is empty.")
        if size > CHAT_FILE_MAX:
            raise ApiError(413, "That file is too big (the limit is 4 MB).")
        ftype = clean_text(self.body.get("type"), 100) or "application/octet-stream"
        if not re.match(r"^[\w.+-]+/[\w.+-]+$", ftype) or "html" in ftype or "javascript" in ftype or "svg" in ftype:
            ftype = "application/octet-stream"
        fid = secrets.token_hex(8)
        chunks = (size + CHAT_FILE_CHUNK - 1) // CHAT_FILE_CHUNK
        meta = {"fid": fid, "name": name, "size": size, "type": ftype, "chunks": chunks, "u": actor["u"], "at": int(time.time())}
        self.store.cmd("SET", PREFIX + "chat:file:" + fid, json.dumps(meta), "EX", 86400)
        self._send(200, {"fid": fid, "chunks": chunks, "chunkSize": CHAT_FILE_CHUNK})

    def _chat_file_meta(self, fid):
        if not isinstance(fid, str) or not re.match(r"^[a-f0-9]{16}$", fid):
            raise ApiError(400, "Bad file.")
        meta = self._get_json("chat:file:" + fid)
        if not meta:
            raise ApiError(404, "That file is no longer available.")
        return meta

    def chat_file_chunk(self):
        """POST {fid, i, data (base64)}: one piece of an upload."""
        actor = self._chat_actor()
        meta = self._chat_file_meta(self.body.get("fid"))
        if meta["u"] != actor["u"] or meta.get("msg"):
            raise ApiError(403, "That upload isn't yours.")
        try:
            i = int(self.body.get("i"))
        except (TypeError, ValueError):
            raise ApiError(400, "Bad piece.")
        data = self.body.get("data")
        if not (0 <= i < meta["chunks"]) or not isinstance(data, str) or not re.match(r"^[A-Za-z0-9+/=]+$", data):
            raise ApiError(400, "Bad piece.")
        if len(data) > (CHAT_FILE_CHUNK + 2) // 3 * 4:
            raise ApiError(413, "Piece too big.")
        self.store.cmd("SET", PREFIX + "chat:fc:%s:%d" % (meta["fid"], i), data, "EX", 86400)
        self.store.cmd("SADD", PREFIX + "chat:fparts:" + meta["fid"], str(i))
        self._send(200, {"ok": True})

    def chat_file(self):
        """GET ?id=<message id>&i=<piece>: one piece of a shared file (base64) and its details."""
        actor = self._chat_actor()
        msg = self._chat_msg(self.query.get("id"))
        self._chat_channel(msg["ch"], actor)
        f = msg.get("file")
        if not f:
            raise ApiError(404, "That file is no longer available.")
        try:
            i = int(self.query.get("i") or 0)
        except ValueError:
            raise ApiError(400, "Bad piece.")
        if not 0 <= i < f["chunks"]:
            raise ApiError(400, "Bad piece.")
        data = self.store.cmd("GET", PREFIX + "chat:fc:%s:%d" % (f["fid"], i))
        if not data:
            raise ApiError(404, "That file is no longer available.")
        self._send(200, {"data": data, "chunks": f["chunks"], "name": f["name"], "type": f["type"]})

    def _chat_file_drop(self, f):
        keys = [PREFIX + "chat:fc:%s:%d" % (f["fid"], i) for i in range(int(f.get("chunks", 0)))]
        if keys:
            self.store.cmd("DEL", *keys)
        self.store.cmd("DEL", PREFIX + "chat:file:" + f["fid"], PREFIX + "chat:fparts:" + f["fid"])

    def chat_mentions(self):
        """GET: recent messages that @mention me."""
        actor = self._chat_actor()
        ids = self.store.cmd("LRANGE", PREFIX + "chat:men:" + actor["u"], 0, -1) or []
        seen = {c["id"] for c in self._chat_channels() if self._chat_sees(c, actor)}
        msgs = [m for m in self._chat_msgs(list(reversed(ids))) if not m.get("deleted") and m["ch"] in seen]
        self._send(200, {"messages": msgs})

    def chat_search(self):
        """GET ?q=words: newest matching messages (text and poll questions) across channels."""
        actor = self._chat_actor()
        words = [w for w in (self.query.get("q") or "").lower().split() if w][:5]
        if not words:
            raise ApiError(400, "Type something to search for.")
        hits = []
        for ch in self._chat_channels():
            if not self._chat_sees(ch, actor):
                continue
            ids = self.store.cmd("LRANGE", PREFIX + "chat:ch:" + ch["id"], 0, -1) or []
            roots = self._chat_msgs(ids)
            reply_ids = []
            for r in roots:
                if r.get("replies"):
                    reply_ids += self.store.cmd("LRANGE", PREFIX + "chat:th:%d" % r["id"], 0, -1) or []
            for m in roots + self._chat_msgs(reply_ids):
                if m.get("deleted"):
                    continue
                hay = (m.get("text", "") + " " + (m.get("poll") or {}).get("q", "") + " " + m.get("name", "") + " " +
                       (m.get("file") or {}).get("name", "")).lower()
                if all(w in hay for w in words):
                    hits.append(m)
        hits.sort(key=lambda m: -m["id"])
        self._send(200, {"messages": hits[:CHAT_SEARCH_MAX]})

    def chat_post(self):
        """POST {ch, text, parent?, img?, poll?: {q, options:[...]}}: a new message or thread reply."""
        actor = self._chat_actor()
        ch = self._chat_channel(self.body.get("ch"), actor, posting=True)
        rl = PREFIX + "chat:rl:" + actor["u"]
        sent = int(self.store.cmd("INCR", rl) or 0)
        if sent == 1:
            self.store.cmd("EXPIRE", rl, 60)
        if sent > CHAT_RATE_PER_MIN:
            raise ApiError(429, "Slow down a little! Try again in a minute.")
        text = self._chat_text(self.body.get("text"))
        img = self.body.get("img")
        poll = self.body.get("poll")
        fmeta = None
        if self.body.get("file"):
            fmeta = self._chat_file_meta((self.body.get("file") or {}).get("fid"))
            if fmeta["u"] != actor["u"] or fmeta.get("msg"):
                raise ApiError(403, "That upload isn't yours.")
            got = self.store.cmd("SMEMBERS", PREFIX + "chat:fparts:" + fmeta["fid"]) or []
            if len(set(got)) != fmeta["chunks"]:
                raise ApiError(400, "The file didn't finish uploading. Try again.")
        parent = None
        if self.body.get("parent"):
            parent = self._chat_msg(self.body.get("parent"))
            if parent.get("ch") != ch["id"] or parent.get("parent"):
                raise ApiError(400, "Bad thread.")
        msg = {"ch": ch["id"], "u": actor["u"], "name": actor["name"], "role": actor["role"],
               "text": text, "ts": int(time.time()), "reactions": {}}
        if img is not None:
            if not (isinstance(img, str) and re.match(r"^data:image/(jpeg|png|webp);base64,[A-Za-z0-9+/=]+$", img)):
                raise ApiError(400, "That photo couldn't be read. Try a JPG or PNG.")
            if len(img) > CHAT_MAX_IMG:
                raise ApiError(413, "That photo is too big.")
            msg["img"] = True
        if poll is not None:
            if parent:
                raise ApiError(400, "Polls go in the channel, not in a thread.")
            if not isinstance(poll, dict):
                raise ApiError(400, "Bad poll.")
            q = self._chat_text(poll.get("q"), 200)
            session = poll.get("session")
            if session is not None:
                # Session poll: choices are dates/times for a team session; the coach or a captain
                # later confirms the winner, which adds it to Team Corner and emails parents.
                if not self._chat_can_plan(actor):
                    raise ApiError(403, "Only the coach, captain or vice captain can start a session poll.")
                if not isinstance(session, dict):
                    raise ApiError(400, "Bad session poll.")
                kind = session.get("type") or "meeting"
                if kind not in EVENT_TYPES:
                    raise ApiError(400, "Unknown activity type.")
                slots = []
                for o in (poll.get("options") or [])[:CHAT_POLL_MAX]:
                    if not isinstance(o, dict):
                        raise ApiError(400, "Bad choice.")
                    date = self._date(o.get("date"))
                    start, end = self._time(o.get("start")), self._time(o.get("end"))
                    if start and end and end <= start:
                        raise ApiError(400, "Each end time must be after its start time.")
                    slots.append({"t": self._slot_label(date, start, end), "date": date, "start": start,
                                  "end": end, "votes": []})
                if len(slots) < 2:
                    raise ApiError(400, "Add at least 2 dates to choose from.")
                title = clean_text(session.get("title"), 60)
                q = q or "When should we have our next " + (title or "team session") + "?"
                msg["poll"] = {"q": q, "options": slots, "session": {
                    "type": kind, "title": title, "place": clean_text(session.get("place"), 60),
                    "note": clean_text(session.get("note"), 120)}}
            else:
                opts = [self._chat_text(o, 80) for o in (poll.get("options") or []) if isinstance(o, str)]
                opts = [o for o in opts if o][:CHAT_POLL_MAX]
                if not q or len(opts) < 2:
                    raise ApiError(400, "A poll needs a question and at least 2 choices.")
                msg["poll"] = {"q": q, "options": [{"t": o, "votes": []} for o in opts]}
        if fmeta:
            msg["file"] = {k: fmeta[k] for k in ("fid", "name", "size", "type", "chunks")}
        if not (text or img or poll or fmeta):
            raise ApiError(400, "Type a message first.")
        msg["id"] = int(self.store.cmd("INCR", PREFIX + "chat:seq"))
        if fmeta:
            # keep the pieces as long as photos, and mark the upload as used
            fmeta["msg"] = msg["id"]
            self.store.cmd("SET", PREFIX + "chat:file:" + fmeta["fid"], json.dumps(fmeta), "EX", CHAT_IMG_TTL)
            for i in range(fmeta["chunks"]):
                self.store.cmd("EXPIRE", PREFIX + "chat:fc:%s:%d" % (fmeta["fid"], i), CHAT_IMG_TTL)
        if img:
            self.store.cmd("SET", PREFIX + "chat:img:%d" % msg["id"], img, "EX", CHAT_IMG_TTL)
        if parent:
            msg["parent"] = parent["id"]
            self._chat_save(msg)
            self.store.cmd("RPUSH", PREFIX + "chat:th:%d" % parent["id"], msg["id"])
            parent["replies"] = int(parent.get("replies", 0)) + 1
            parent["lastReply"] = msg["ts"]
            people = parent.get("replyBy") or []
            if actor["name"] not in people:
                parent["replyBy"] = (people + [actor["name"]])[-5:]
            self._chat_save(parent)
        else:
            self._chat_save(msg)
            key = PREFIX + "chat:ch:" + ch["id"]
            self.store.cmd("RPUSH", key, msg["id"])
            self.store.cmd("LTRIM", key, -CHAT_KEEP, -1)
            self.store.cmd("SET", PREFIX + "chat:last:" + ch["id"], msg["id"])
        # @mentions (only people on the team; never yourself)
        members = {m["u"].lower() for m in self._chat_members()}
        if ch.get("members") is not None:
            members &= {u.lower() for u in ch["members"]} | {"coach"}
        handles = {h.lower() for h in re.findall(r"@([A-Za-z0-9_.-]{2,24})", text)}
        targets = set()
        if handles:
            everyone = "here" in handles or "team" in handles
            if everyone and actor["role"] == "kid" and ch.get("members") is None:
                everyone = False  # in public channels only coach / mentors can ping everyone
            targets = (members if everyone else (handles & members)) - {actor["u"].lower()}
            for u in sorted(targets):
                self.store.cmd("INCR", PREFIX + "chat:menc:" + u)
                self.store.cmd("RPUSH", PREFIX + "chat:men:" + u, msg["id"])
                self.store.cmd("LTRIM", PREFIX + "chat:men:" + u, -CHAT_MENTIONS_KEEP, -1)
        self._chat_bump(ch["id"])
        try:
            self._chat_push(ch, msg, members - {actor["u"].lower()}, targets, parent)
        except Exception:  # a push problem never loses the message
            pass
        reply = {"ok": True, "message": msg}
        if ch.get("readonly") and ch.get("members") is None and not parent:
            try:
                reply["emailed"] = self._email_announcement(ch, msg)
            except Exception as e:  # an email problem never loses the message
                reply["emailed"] = {"error": "Email failed: " + type(e).__name__}
        self._send(200, reply)

    def _email_announcement(self, ch, msg):
        """New post in an announcements channel: email every parent (BCC)."""
        from html import escape as E
        emails = self._notify_emails()
        if not emails:
            return {"error": "No parent emails saved yet."}
        chat_url = "https://www.mechanicalmasters67741.com/apps/fll-chat.html?ch=" + ch["id"]
        body = msg.get("text") or ""
        first = re.sub(r"\s+", " ", body.split("\n")[0]).strip()
        if msg.get("poll"):
            first = first or ("Poll: " + msg["poll"]["q"])
        subject = "Mechanical Masters announcement: " + ((first[:70] + "…") if len(first) > 70 else (first or "new photo"))
        lines = [msg["name"] + " posted in #" + ch["name"] + ":", ""]
        if body:
            lines.append(body)
        if msg.get("poll"):
            lines += ["", "Poll: " + msg["poll"]["q"]] + ["  - " + o["t"] for o in msg["poll"]["options"]]
            lines.append("Vote in Team Chat.")
        if msg.get("img"):
            lines += ["", "(Includes a photo – see it in Team Chat.)"]
        if msg.get("file"):
            lines += ["", "(Includes a file: " + msg["file"]["name"] + " – download it in Team Chat.)"]
        lines += ["", "Open Team Chat (log in with your child's FLL login): " + chat_url, "",
                  "Mechanical Masters #67741 – please don't reply to this email; contact the coach directly."]
        text = "\n".join(lines)
        page = ('<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.5;color:#0f172a;max-width:640px">'
                '<p style="color:#64748b;margin:0 0 6px">' + E(msg["name"]) + " posted in <b>#" + E(ch["name"]) + "</b>:</p>"
                '<div style="border-left:4px solid #a3e635;padding:8px 14px;background:#f8fafc;border-radius:6px;white-space:pre-wrap">'
                + E(body or "") +
                ("<p><b>Poll: " + E(msg["poll"]["q"]) + "</b></p><ul>" + "".join("<li>" + E(o["t"]) + "</li>" for o in msg["poll"]["options"]) + "</ul>"
                 if msg.get("poll") else "") +
                ("<p><i>Includes a photo – see it in Team Chat.</i></p>" if msg.get("img") else "") + "</div>"
                '<p><a href="' + chat_url + '" style="display:inline-block;padding:10px 16px;border-radius:8px;background:#a3e635;color:#020617;'
                'text-decoration:none;font-weight:700">Open Team Chat</a></p>'
                '<p style="color:#64748b;font-size:12px">Log in with your child&#8217;s FLL login. Please don&#8217;t reply to this email; contact the coach directly.</p></div>')
        return self._resend_batch([{"bcc": emails, "subject": subject, "text": text, "html": page}])

    # --- group chats: anyone can start one with chosen people; the coach is always in it

    def chat_group(self):
        """POST {op: create (name, members) | edit (id, name, members) | leave (id) | archive (id)
        | dm (u): coach only - open (or reuse) a one-to-one conversation with u}."""
        actor = self._chat_actor()
        if actor["role"] == "kid" and actor["u"] in (self.store.cmd("SMEMBERS", PREFIX + "chat:muted") or []):
            raise ApiError(403, "The coach has paused your chat for now.")
        op = self.body.get("op")
        chans = self._chat_channels()
        known = {m["u"]: m for m in self._chat_members() if m["u"] != "coach"}

        def pick_members():
            raw = self.body.get("members")
            if not isinstance(raw, list):
                raise ApiError(400, "Pick who is in the group.")
            chosen = {str(u).lower() for u in raw if str(u).lower() in known}
            if actor["role"] != "coach":
                chosen.add(actor["u"])
            if len(chosen - {actor["u"]}) < 1:
                raise ApiError(400, "Pick at least one other person for the group.")
            return sorted(chosen)

        def name_of():
            name = clean_text(self.body.get("name"), 30)
            if not name:
                raise ApiError(400, "Give the group a name, e.g. Robot squad.")
            return name

        if op == "dm":
            # Direct message: a two-person conversation the coach starts with one student or mentor.
            # Students can reply but can't start DMs, so there are still no private kid-to-kid chats.
            if actor["role"] != "coach":
                raise ApiError(403, "Only the coach can start a direct message.")
            who = str(self.body.get("u") or "").lower()
            if who not in known:
                raise ApiError(400, "Pick someone on the team.")
            ch = next((c for c in chans if c.get("dm") and not c.get("archived") and c.get("members") == [who]), None)
            if not ch:
                if len([c for c in chans if not c.get("archived")]) >= CHAT_MAX_CHANNELS:
                    raise ApiError(400, "There are too many channels. Archive old ones first.")
                ch = {"id": secrets.token_hex(4), "name": known[who]["name"], "topic": "", "members": [who], "dm": True,
                      "createdBy": "coach", "createdByName": "Coach", "at": int(time.time())}
                chans.append(ch)
                self._set_json("chat:channels", chans)
            return self._send(200, {"ok": True, "channel": ch})

        if op == "create":
            mine = [c for c in chans if c.get("members") is not None and c.get("createdBy") == actor["u"] and not c.get("archived")]
            if actor["role"] != "coach" and len(mine) >= CHAT_GROUPS_PER_USER:
                raise ApiError(400, "You already have %d groups. Archive one first." % CHAT_GROUPS_PER_USER)
            if len([c for c in chans if not c.get("archived")]) >= CHAT_MAX_CHANNELS:
                raise ApiError(400, "There are too many channels. Ask the coach to archive old ones.")
            ch = {"id": secrets.token_hex(4), "name": name_of(), "topic": "", "members": pick_members(),
                  "createdBy": actor["u"], "createdByName": actor["name"], "at": int(time.time())}
            chans.append(ch)
        else:
            ch = next((c for c in chans if c["id"] == self.body.get("id") and c.get("members") is not None), None)
            if not ch or not self._chat_sees(ch, actor):
                raise ApiError(404, "That group doesn't exist.")
            owner = actor["role"] == "coach" or ch.get("createdBy") == actor["u"]
            if op == "edit" and ch.get("dm"):
                raise ApiError(400, "Direct messages can't be changed. Start a group chat instead.")
            if op == "edit":
                if not owner:
                    raise ApiError(403, "Only the person who made the group (or the coach) can change it.")
                ch["name"] = name_of()
                members = pick_members()
                if ch.get("createdBy") in known and ch["createdBy"] not in members and actor["role"] != "coach":
                    members.append(ch["createdBy"])
                ch["members"] = sorted(set(members))
            elif op == "leave":
                if actor["u"] not in ch["members"]:
                    raise ApiError(400, "You're not in this group.")
                ch["members"] = [u for u in ch["members"] if u != actor["u"]]
                if not ch["members"]:
                    ch["archived"] = True
            elif op == "archive":
                if not owner:
                    raise ApiError(403, "Only the person who made the group (or the coach) can archive it.")
                ch["archived"] = True
            else:
                raise ApiError(400, "Bad request.")
        self._set_json("chat:channels", chans)
        self._chat_bump(ch["id"])
        self._send(200, {"ok": True, "channel": ch})

    # --- push notifications (laptops, phones, iPads)

    def _push_vapid(self):
        rec = self._get_json("push:vapid")
        if not rec:
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives import serialization
            key = ec.generate_private_key(ec.SECP256R1())
            pub = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
            rec = {"priv": b64u(key.private_numbers().private_value.to_bytes(32, "big")), "pub": b64u(pub)}
            self.store.cmd("SET", PREFIX + "push:vapid", json.dumps(rec), "NX")
            rec = self._get_json("push:vapid") or rec
        return int.from_bytes(b64u_dec(rec["priv"]), "big"), rec["pub"]

    def chat_push_state(self):
        """GET: the server's public key and my notification settings."""
        actor = self._chat_actor()
        try:
            _, pub = self._push_vapid()
        except ImportError:
            pub = None
        rec = self._get_json("push:subs:" + actor["u"]) or {}
        self._send(200, {"key": pub, "mode": rec.get("mode", "all"), "devices": len(rec.get("subs", []))})

    def chat_push(self):
        """POST {op: subscribe (sub, mode) | unsubscribe (endpoint) | mode (mode) | test}."""
        actor = self._chat_actor()
        key = "push:subs:" + actor["u"]
        rec = self._get_json(key) or {"mode": "all", "subs": []}
        op = self.body.get("op")
        if op == "subscribe":
            sub = self.body.get("sub")
            try:
                endpoint = sub["endpoint"]
                keys = {"p256dh": str(sub["keys"]["p256dh"])[:200], "auth": str(sub["keys"]["auth"])[:100]}
            except (TypeError, KeyError):
                raise ApiError(400, "Bad subscription.")
            if not (isinstance(endpoint, str) and len(endpoint) < 1000 and push_endpoint_ok(endpoint)):
                raise ApiError(400, "This browser's push service isn't supported.")
            rec["subs"] = [x for x in rec["subs"] if x["endpoint"] != endpoint][-(PUSH_MAX_DEVICES - 1):]
            rec["subs"].append({"endpoint": endpoint, "keys": keys, "at": int(time.time()),
                                "ua": clean_text(self.headers.get("User-Agent"), 120)})
        elif op == "unsubscribe":
            rec["subs"] = [x for x in rec["subs"] if x["endpoint"] != self.body.get("endpoint")]
        elif op != "mode" and op != "test":
            raise ApiError(400, "Bad request.")
        if op in ("subscribe", "mode") and self.body.get("mode") in ("all", "mentions", "off"):
            rec["mode"] = self.body["mode"]
        self._set_json(key, rec)
        sent = None
        if op == "test":
            if not rec["subs"]:
                raise ApiError(400, "Turn on notifications on this device first.")
            sent = self._push_to({actor["u"]: rec}, {"title": "Team Chat", "body": "Notifications are working! \U0001F389",
                                                     "url": "fll-chat.html", "tag": "test"})
        self._send(200, {"ok": True, "mode": rec["mode"], "devices": len(rec["subs"]), "sent": sent})

    def _push_to(self, recs, note):
        """Send one notification to every device in {user: record}. Drops dead subscriptions."""
        try:
            priv, pub = self._push_vapid()
        except ImportError:
            return 0
        payload = json.dumps(note).encode()[:3000]
        jobs = [(u, sub) for u, rec in recs.items() for sub in rec.get("subs", [])]
        if not jobs:
            return 0
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(10, len(jobs))) as pool:
            results = list(pool.map(lambda j: (j[0], j[1]["endpoint"], push_send(j[1], payload, priv, pub)), jobs))
        dead = {}
        for u, endpoint, status in results:
            if status in (404, 410):
                dead.setdefault(u, set()).add(endpoint)
        for u, gone in dead.items():
            rec = recs[u]
            rec["subs"] = [x for x in rec["subs"] if x["endpoint"] not in gone]
            self._set_json("push:subs:" + u, rec)
        return sum(1 for _, _, status in results if 200 <= status < 300)

    def _chat_push(self, ch, msg, people, mentioned, parent):
        """Notify everyone who can see the channel (except people with the chat open right now)."""
        people = sorted(people)
        if not people:
            return
        raw = self.store.cmd("MGET", *([PREFIX + "push:subs:" + u for u in people] +
                                        [PREFIX + "chat:active:" + u for u in people]))
        n = len(people)
        recs = {}
        group = ch.get("members") is not None
        for i, u in enumerate(people):
            if not raw[i] or raw[n + i]:
                continue
            rec = json.loads(raw[i])
            mode = rec.get("mode", "all")
            if mode == "off" or (mode == "mentions" and not (u in mentioned or group)):
                continue
            if rec.get("subs"):
                recs[u] = rec
        if not recs:
            return
        where = ch["name"] if group else "#" + ch["name"]
        if msg.get("poll"):
            body = "\U0001F4CA " + msg["poll"]["q"]
        elif msg.get("text"):
            body = msg["text"]
        elif msg.get("file"):
            body = "\U0001F4CE " + msg["file"]["name"]
        else:
            body = "\U0001F4F7 Photo"
        if parent:
            body = "(in a thread) " + body
        self._push_to(recs, {"title": msg["name"] + " in " + where, "body": body[:180],
                             "url": "fll-chat.html?ch=" + ch["id"] + ("&t=%d" % parent["id"] if parent else ""),
                             "tag": "ch-" + ch["id"]})

    def chat_edit(self):
        """POST {id, op: edit (text) | delete | react (emoji) | vote (option) | pin | unpin}."""
        actor = self._chat_actor()
        msg = self._chat_msg(self.body.get("id"))
        ch = self._chat_channel(msg["ch"], actor)
        op = self.body.get("op")
        mine = msg["u"] == actor["u"]
        if msg.get("deleted") and op != "unpin":
            raise ApiError(400, "That message was deleted.")
        if op == "edit":
            if not mine:
                raise ApiError(403, "You can only edit your own messages.")
            text = self._chat_text(self.body.get("text"))
            if not text and not msg.get("img") and not msg.get("poll") and not msg.get("file"):
                raise ApiError(400, "Type a message, or delete it instead.")
            msg["text"] = text
            msg["edited"] = int(time.time())
        elif op == "delete":
            if not (mine or self._chat_can_moderate(actor)):
                raise ApiError(403, "You can only delete your own messages.")
            if msg.get("img"):
                self.store.cmd("DEL", PREFIX + "chat:img:%d" % msg["id"])
            if msg.get("file"):
                self._chat_file_drop(msg["file"])
            msg.update({"deleted": True, "text": "", "img": False, "poll": None, "file": None, "reactions": {},
                        "deletedBy": "" if mine else actor["name"]})
        elif op == "react":
            emoji = self.body.get("emoji")
            if emoji not in CHAT_EMOJI:
                raise ApiError(400, "Pick one of the emoji.")
            who = msg.setdefault("reactions", {}).setdefault(emoji, [])
            if actor["u"] in who:
                who.remove(actor["u"])
            else:
                who.append(actor["u"])
            if not who:
                del msg["reactions"][emoji]
        elif op == "vote":
            poll = msg.get("poll")
            if not poll:
                raise ApiError(400, "That message has no poll.")
            if poll.get("decided"):
                raise ApiError(400, "This poll is closed: the session is already confirmed.")
            try:
                k = int(self.body.get("option"))
                opt = poll["options"][k]
            except (TypeError, ValueError, IndexError):
                raise ApiError(400, "Pick a choice.")
            had = actor["u"] in opt["votes"]
            for o in poll["options"]:
                if actor["u"] in o["votes"]:
                    o["votes"].remove(actor["u"])
            if not had:
                opt["votes"].append(actor["u"])
        elif op == "decide":
            poll = msg.get("poll") or {}
            if not poll.get("session"):
                raise ApiError(400, "That isn't a session poll.")
            if not self._chat_can_plan(actor):
                raise ApiError(403, "Only the coach, captain or vice captain can confirm the session.")
            if poll.get("decided"):
                raise ApiError(400, "This session is already confirmed.")
            try:
                opt = poll["options"][int(self.body.get("option"))]
            except (TypeError, ValueError, IndexError):
                raise ApiError(400, "Pick a choice.")
            meetings = self._meetings()
            if len(meetings) >= MAX_MEETINGS:
                raise ApiError(400, "Too many meetings in Team Corner. Ask the coach to remove old ones.")
            sess = poll["session"]
            meeting = {"id": secrets.token_hex(4), "status": "scheduled", "type": sess["type"],
                       "title": sess.get("title", ""), "date": opt["date"], "start": opt.get("start", ""),
                       "end": opt.get("end", ""), "place": sess.get("place", ""), "note": sess.get("note", ""),
                       "slots": {"snacks": 1, "present": 1 if sess["type"] == "meeting" else 0},
                       "fromPoll": msg["id"]}
            if actor["role"] == "kid":
                meeting["by"], meeting["byName"] = actor["u"], actor["name"]
            meetings.append(meeting)
            meetings.sort(key=lambda m: (m["date"], m.get("start", "")))
            self._set_json("team:meetings", meetings)
            notified = self._notify_parents(meeting, "scheduled", actor["name"]) if self.body.get("notify", True) else None
            poll["decided"] = {"option": poll["options"].index(opt), "meetingId": meeting["id"], "by": actor["name"],
                               "at": int(time.time()), "emailed": (notified or {}).get("sent", 0),
                               "emailError": (notified or {}).get("error", "")}
        elif op in ("pin", "unpin"):
            if not self._chat_can_pin(actor):
                raise ApiError(403, "Only the coach, mentors and captains can pin messages.")
            if msg.get("parent"):
                raise ApiError(400, "Pin the first message of the thread instead.")
            pins = [p for p in (self._get_json("chat:pins:" + ch["id"]) or []) if p != msg["id"]]
            if op == "pin":
                pins = ([msg["id"]] + pins)[:CHAT_PINS_MAX]
            self._set_json("chat:pins:" + ch["id"], pins)
            msg["pinned"] = op == "pin"
        else:
            raise ApiError(400, "Bad request.")
        self._chat_save(msg)
        if msg.get("parent") and op == "delete":
            root = self._get_json("chat:m:%d" % msg["parent"])
            if root:
                root["replies"] = max(0, int(root.get("replies", 1)) - 1)
                self._chat_save(root)
        self._chat_bump(ch["id"])
        self._send(200, {"ok": True, "message": msg})

    def chat_admin(self):
        """Coach: {op: add_channel (name, topic, readonly) | edit_channel (id, name, topic, readonly)
        | archive_channel (id) | mute (u) | unmute (u)}. GET-free; the coach sees mutes in chat_admin_state."""
        self._require("coach")
        op = self.body.get("op")
        chans = self._chat_channels()
        if op in ("add_channel", "edit_channel"):
            name = re.sub(r"[^a-z0-9-]+", "-", clean_text(self.body.get("name"), 30).lower()).strip("-")
            if not name:
                raise ApiError(400, "Type a channel name, e.g. robot-runs.")
            if any(c["name"] == name and c["id"] != self.body.get("id") and not c.get("archived") for c in chans):
                raise ApiError(409, "There's already a #" + name + " channel.")
            if op == "add_channel":
                if len([c for c in chans if not c.get("archived")]) >= CHAT_MAX_CHANNELS:
                    raise ApiError(400, "Too many channels. Archive one first.")
                ch = {"id": secrets.token_hex(4)}
                chans.append(ch)
            else:
                ch = next((c for c in chans if c["id"] == self.body.get("id")), None)
                if not ch:
                    raise ApiError(404, "That channel doesn't exist.")
            ch.update({"name": name, "topic": clean_text(self.body.get("topic"), 120),
                       "readonly": bool(self.body.get("readonly"))})
            self._set_json("chat:channels", chans)
        elif op == "archive_channel":
            ch = next((c for c in chans if c["id"] == self.body.get("id")), None)
            if not ch:
                raise ApiError(404, "That channel doesn't exist.")
            if len([c for c in chans if not c.get("archived")]) <= 1:
                raise ApiError(400, "Keep at least one channel.")
            ch["archived"] = True
            self._set_json("chat:channels", chans)
        elif op == "posters":
            # Announcement-style channel: which students may post there besides coach and mentors.
            ch = next((c for c in chans if c["id"] == self.body.get("id")), None)
            if not ch:
                raise ApiError(404, "That channel doesn't exist.")
            raw = self.body.get("posters")
            if not isinstance(raw, list):
                raise ApiError(400, "Bad request.")
            kids = set(self._team_members())
            ch["posters"] = sorted({str(u).lower() for u in raw} & kids)
            self._set_json("chat:channels", chans)
        elif op in ("mute", "unmute"):
            u = clean_text(self.body.get("u"), 40).lower()
            if u not in self._team_members():
                raise ApiError(400, "Pick a team member.")
            self.store.cmd("SADD" if op == "mute" else "SREM", PREFIX + "chat:muted", u)
        else:
            raise ApiError(400, "Bad request.")
        self._send(200, {"ok": True, "channels": [c for c in chans if not c.get("archived")],
                         "muted": self.store.cmd("SMEMBERS", PREFIX + "chat:muted") or []})

    def chat_admin_state(self):
        self._require("coach")
        self._send(200, {"muted": self.store.cmd("SMEMBERS", PREFIX + "chat:muted") or []})

    # --- forms (fll-forms.html): Google-Forms style questions for the team.
    #     Created by the coach, Captain or Vice Captain. Anyone logged in answers (students,
    #     parents through their child's login, mentors). Results: the coach always; the
    #     Captain / Vice Captain for their own forms, and for the coach's forms only when
    #     the coach chose to share them.
    #   forms:index          JSON list of form ids (newest first)
    #   form:<id>            the form (questions, settings)
    #   form:rs:<id>         set of response keys ("<login>|<who>")
    #   form:r:<id>:<key>    one response

    def _form_actor(self):
        actor = self._chat_actor()
        actor["canCreate"] = self._chat_can_plan(actor)
        return actor

    def _form_sees_results(self, form, actor):
        if actor["role"] == "coach":
            return True
        if not actor.get("canCreate") or form.get("coachOnly"):
            return False
        return form.get("byRole") != "coach" or bool(form.get("shareResults"))

    def _form_can_edit(self, form, actor):
        return actor["role"] == "coach" or (actor.get("canCreate") and form.get("byRole") != "coach"
                                            and not form.get("coachOnly"))

    def _form_get(self, form_id):
        if not isinstance(form_id, str) or not ID_RE.match(form_id):
            raise ApiError(400, "Bad form.")
        form = self._get_json("form:" + form_id)
        if not form or form.get("deleted"):
            raise ApiError(404, "That form no longer exists.")
        return form

    def _form_clean(self, raw):
        """Validate the builder's questions."""
        if not isinstance(raw, list) or not raw:
            raise ApiError(400, "Add at least one question.")
        if len(raw) > FORM_MAX_QUESTIONS:
            raise ApiError(400, "Too many questions (the limit is %d)." % FORM_MAX_QUESTIONS)
        out, seen = [], set()
        for q in raw:
            if not isinstance(q, dict):
                raise ApiError(400, "Bad question.")
            kind = q.get("type")
            if kind not in FORM_TYPES:
                raise ApiError(400, "Unknown question type.")
            label = clean_text(q.get("label"), 200)
            if not label:
                raise ApiError(400, "Every question needs a title.")
            qid = q.get("id") if isinstance(q.get("id"), str) and ID_RE.match(q.get("id")) else secrets.token_hex(4)
            if qid in seen:
                qid = secrets.token_hex(4)
            seen.add(qid)
            item = {"id": qid, "type": kind, "label": label, "help": clean_text(q.get("help"), 200),
                    "required": bool(q.get("required"))}
            if kind in ("choice", "checks", "dropdown"):
                opts = [clean_text(o, 100) for o in (q.get("options") or []) if isinstance(o, str)]
                opts = list(dict.fromkeys(o for o in opts if o))[:FORM_MAX_OPTIONS]
                if len(opts) < 2:
                    raise ApiError(400, "“" + label[:40] + "” needs at least 2 choices.")
                item["options"] = opts
            out.append(item)
        return out

    def _form_public(self, form, actor, counts=None):
        """What a list / fill view needs (no other people's answers)."""
        return {k: form.get(k) for k in ("id", "title", "desc", "audience", "closes", "status", "byName", "byRole",
                                         "created", "questions", "shareResults", "coachOnly")} | {
            "canEdit": self._form_can_edit(form, actor), "canResults": self._form_sees_results(form, actor),
            "responses": counts}

    def _form_open(self, form):
        if form.get("status") != "open":
            return False
        closes = form.get("closes")
        return not closes or self._team_today().isoformat() <= closes

    def forms_list(self):
        """GET: forms I can answer (open), plus forms I manage or can see results for."""
        actor = self._form_actor()
        ids = self._get_json("forms:index") or []
        raw = self.store.cmd("MGET", *[PREFIX + "form:" + i for i in ids]) if ids else []
        forms = [json.loads(r) for r in raw if r]
        forms = [f for f in forms if not f.get("deleted")]
        whos = ["self", "mother", "father"] if actor["role"] == "kid" else ["self"]
        mine_keys = [PREFIX + "form:r:%s:%s|%s" % (f["id"], actor["u"], w) for f in forms for w in whos]
        got = self.store.cmd("MGET", *mine_keys) if mine_keys else []
        mine_raw = [any(got[i * len(whos):(i + 1) * len(whos)]) for i in range(len(forms))]
        out = []
        for f, mr in zip(forms, mine_raw):
            visible = f.get("status") != "draft" or self._form_can_edit(f, actor)
            if not visible:
                continue
            n = None
            if self._form_sees_results(f, actor):
                n = len(self.store.cmd("SMEMBERS", PREFIX + "form:rs:" + f["id"]) or [])
            item = self._form_public(f, actor, n)
            item.pop("questions", None)
            item["open"] = self._form_open(f)
            item["answered"] = bool(mr)
            out.append(item)
        self._send(200, {"forms": out, "me": {"role": actor["role"], "name": actor["name"], "u": actor["u"],
                                               "canCreate": actor["canCreate"]}})

    def form_get(self):
        """GET ?id=: the form and my earlier answers (per "who": self / mother / father)."""
        actor = self._form_actor()
        form = self._form_get(self.query.get("id"))
        if form.get("status") == "draft" and not self._form_can_edit(form, actor):
            raise ApiError(404, "That form no longer exists.")
        whos = ["self", "mother", "father"] if actor["role"] == "kid" else ["self"]
        raw = self.store.cmd("MGET", *[PREFIX + "form:r:%s:%s|%s" % (form["id"], actor["u"], w) for w in whos])
        mine = {w: json.loads(r)["answers"] for w, r in zip(whos, raw) if r}
        out = self._form_public(form, actor)
        out["open"] = self._form_open(form)
        self._send(200, {"form": out, "mine": mine})

    def form_save(self):
        """POST {op: create | update | status (status) | delete, id?, title, desc, audience, closes,
        questions, shareResults (coach only), announce}."""
        actor = self._form_actor()
        if not actor["canCreate"]:
            raise ApiError(403, "Only the coach, captain and vice captain can make forms.")
        op = self.body.get("op")
        ids = self._get_json("forms:index") or []
        if op == "create":
            if len(ids) >= FORM_MAX:
                raise ApiError(400, "Too many forms. Delete old ones first.")
            form = {"id": secrets.token_hex(4), "by": actor["u"], "byName": actor["name"], "byRole": actor["role"],
                    "created": int(time.time()), "status": "draft"}
        else:
            form = self._form_get(self.body.get("id"))
            if not self._form_can_edit(form, actor):
                raise ApiError(403, "Only the coach can change the coach's forms.")
        was_open = form.get("status") == "open"
        if op in ("create", "update"):
            title = clean_text(self.body.get("title"), 100)
            if not title:
                raise ApiError(400, "Give the form a title.")
            audience = self.body.get("audience") or "everyone"
            if audience not in FORM_AUDIENCE:
                raise ApiError(400, "Pick who the form is for.")
            closes = self.body.get("closes") or ""
            if closes:
                closes = self._date(closes, "closing date")
            form.update({"title": title, "desc": clean_text(self.body.get("desc"), 600), "audience": audience,
                         "closes": closes, "questions": self._form_clean(self.body.get("questions")),
                         "updated": int(time.time())})
            if actor["role"] == "coach" and form.get("byRole") == "coach":
                form["shareResults"] = bool(self.body.get("shareResults"))
            if self.body.get("publish"):
                form["status"] = "open"
        elif op == "lock":
            # Coach: keep a student-made form's answers (e.g. Secret Santa) to the coach only.
            if actor["role"] != "coach":
                raise ApiError(403, "Only the coach can lock a form's results.")
            form["coachOnly"] = bool(self.body.get("locked"))
        elif op == "status":
            st = self.body.get("status")
            if st not in ("open", "closed", "draft"):
                raise ApiError(400, "Bad status.")
            form["status"] = st
        elif op == "delete":
            form["deleted"] = True
            ids = [i for i in ids if i != form["id"]]
        else:
            raise ApiError(400, "Bad request.")
        self._set_json("form:" + form["id"], form)
        if op == "create":
            ids.insert(0, form["id"])
        self._set_json("forms:index", ids)
        reply = {"ok": True, "form": self._form_public(form, actor)}
        if form.get("status") == "open" and not was_open and self.body.get("announce") and not form.get("deleted"):
            reply["announced"] = self._form_announce(form, actor)
        self._send(200, reply)

    def _form_announce(self, form, actor):
        """Post the form link in #announcements (which also emails parents)."""
        ch = next((c for c in self._chat_channels() if c.get("readonly") and c.get("members") is None
                   and not c.get("archived")), None)
        if not ch:
            return {"error": "No announcements channel."}
        who = {"students": "students", "parents": "parents", "mentors": "mentors"}.get(form.get("audience"), "everyone")
        text = ("\U0001F4DD New form for " + who + ": " + form["title"] +
                (" (please answer by " + self._fmt_day(form["closes"]) + ")" if form.get("closes") else "") +
                "\nFill it in here: https://www.mechanicalmasters67741.com/apps/fll-forms.html?f=" + form["id"])
        msg = {"ch": ch["id"], "u": actor["u"], "name": actor["name"], "role": actor["role"], "text": text,
               "ts": int(time.time()), "reactions": {}, "id": int(self.store.cmd("INCR", PREFIX + "chat:seq"))}
        self._chat_save(msg)
        key = PREFIX + "chat:ch:" + ch["id"]
        self.store.cmd("RPUSH", key, msg["id"])
        self.store.cmd("LTRIM", key, -CHAT_KEEP, -1)
        self.store.cmd("SET", PREFIX + "chat:last:" + ch["id"], msg["id"])
        self._chat_bump(ch["id"])
        try:
            members = {m["u"].lower() for m in self._chat_members()} - {actor["u"].lower()}
            self._chat_push(ch, msg, members, set(), None)
        except Exception:
            pass
        out = {"posted": True}
        try:
            out["emailed"] = self._email_announcement(ch, msg)
        except Exception as e:
            out["emailed"] = {"error": type(e).__name__}
        return out

    # --- meeting agenda (Team Corner → Agenda): coach / Captain / Vice Captain draft the
    #     weekly agenda (sections saved for next time), edit the full text, then email all
    #     parents and/or post it in #announcements.

    def agenda_state(self):
        actor = self._chat_actor()
        if not self._chat_can_plan(actor):
            raise ApiError(403, "Only the coach, captain and vice captain can send the agenda.")
        ids = self._get_json("forms:index") or []
        raw = self.store.cmd("MGET", *[PREFIX + "form:" + i for i in ids]) if ids else []
        forms = []
        for r in raw:
            f = json.loads(r) if r else None
            if f and not f.get("deleted") and self._form_open(f):
                forms.append({"title": f["title"], "audience": f.get("audience"),
                              "url": "https://www.mechanicalmasters67741.com/apps/fll-forms.html?f=" + f["id"]})
        self._send(200, {"sections": self._get_json("agenda:sections"), "last": self._get_json("agenda:last"),
                         "forms": forms, "parents": len(self._notify_emails())})

    def agenda_send(self):
        """POST {op: save | send, sections, subject, text, email, post}."""
        actor = self._chat_actor()
        if not self._chat_can_plan(actor):
            raise ApiError(403, "Only the coach, captain and vice captain can send the agenda.")
        sections = self.body.get("sections")
        if isinstance(sections, dict):
            clean = {k: self._chat_text(v, 4000) for k, v in sections.items()
                     if k in AGENDA_SECTIONS and isinstance(v, str)}
            self._set_json("agenda:sections", clean)
        if self.body.get("op") == "save":
            return self._send(200, {"ok": True})
        text = self._chat_text(self.body.get("text"), 12000)
        subject = clean_text(self.body.get("subject"), 150) or "Mechanical Masters team agenda"
        if not text:
            raise ApiError(400, "The agenda is empty.")
        want_email, want_post = bool(self.body.get("email")), bool(self.body.get("post"))
        if not (want_email or want_post):
            raise ApiError(400, "Pick email, Team Chat, or both.")
        out = {"ok": True}
        if want_post:
            ch = next((c for c in self._chat_channels() if c.get("readonly") and c.get("members") is None
                       and not c.get("archived")), None)
            if not ch:
                out["post"] = {"error": "No announcements channel."}
            else:
                # Team Chat formatting uses *bold*; the agenda uses **bold**.
                chat_text = re.sub(r"\*\*([^*\n]+)\*\*", r"*\1*", text)[:CHAT_MAX_TEXT * 3]
                msg = {"ch": ch["id"], "u": actor["u"], "name": actor["name"], "role": actor["role"], "text": chat_text,
                       "ts": int(time.time()), "reactions": {}, "id": int(self.store.cmd("INCR", PREFIX + "chat:seq"))}
                self._chat_save(msg)
                key = PREFIX + "chat:ch:" + ch["id"]
                self.store.cmd("RPUSH", key, msg["id"])
                self.store.cmd("LTRIM", key, -CHAT_KEEP, -1)
                self.store.cmd("SET", PREFIX + "chat:last:" + ch["id"], msg["id"])
                self._chat_bump(ch["id"])
                try:
                    members = {m["u"].lower() for m in self._chat_members()} - {actor["u"].lower()}
                    self._chat_push(ch, dict(msg, text=subject), members, set(), None)
                except Exception:
                    pass
                out["post"] = {"posted": True}
        if want_email:
            emails = self._notify_emails()
            if not emails:
                out["email"] = {"error": "No parent emails saved yet."}
            else:
                out["email"] = self._resend_batch([{"bcc": emails, "subject": subject,
                                                    "text": re.sub(r"\*\*([^*\n]+)\*\*", r"\1", text),
                                                    "html": self._agenda_html(text)}])
        self._set_json("agenda:last", {"at": int(time.time()), "by": actor["name"], "subject": subject,
                                       "email": out.get("email"), "post": out.get("post")})
        self._send(200, out)

    @staticmethod
    def _agenda_html(text):
        from html import escape as E
        lines = []
        for line in text.split("\n"):
            s = E(line)
            s = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", s)
            s = re.sub(r"(https?://[^\s<]+)", r'<a href="\1">\1</a>', s)
            lines.append(s)
        return ('<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.55;color:#0f172a;max-width:680px">'
                + "<br>".join(lines) +
                '<p style="color:#64748b;font-size:12px;margin-top:18px">Mechanical Masters #67741 &middot; '
                '<a href="https://www.mechanicalmasters67741.com">mechanicalmasters67741.com</a> &middot; '
                "please don&#8217;t reply to this email; contact the coach directly.</p></div>")

    def form_respond(self):
        """POST {id, who: self|mother|father, answers: {questionId: value}}."""
        actor = self._form_actor()
        form = self._form_get(self.body.get("id"))
        if not self._form_open(form):
            raise ApiError(400, "This form is closed.")
        who = self.body.get("who") or "self"
        if who not in ("self", "mother", "father") or (who != "self" and actor["role"] != "kid"):
            raise ApiError(400, "Bad request.")
        raw = self.body.get("answers")
        if not isinstance(raw, dict):
            raise ApiError(400, "Bad answers.")
        answers = {}
        for q in form["questions"]:
            v = raw.get(q["id"])
            kind = q["type"]
            if kind in ("short", "long"):
                v = self._chat_text(v, 300 if kind == "short" else 3000) if isinstance(v, str) else ""
            elif kind in ("choice", "dropdown"):
                v = v if v in q["options"] else ""
            elif kind == "checks":
                v = [o for o in q["options"] if isinstance(v, list) and o in v]
            elif kind == "scale":
                v = int(v) if str(v) in ("1", "2", "3", "4", "5") else ""
            elif kind == "date":
                v = v if isinstance(v, str) and DATE_RE.match(v) else ""
            if q.get("required") and (v == "" or v == []):
                raise ApiError(400, "Please answer “" + q["label"][:60] + "”.")
            if v not in ("", []):
                answers[q["id"]] = v
        name = actor["name"]
        if actor["role"] == "kid" and who != "self":
            parents = self._get_json("team:parents:" + actor["u"]) or {}
            name = (parents.get(who) or ("Mother" if who == "mother" else "Father")) + " (" + actor["name"] + "'s " + ("mom" if who == "mother" else "dad") + ")"
        rkey = "%s|%s" % (actor["u"], who)
        self._set_json("form:r:%s:%s" % (form["id"], rkey), {"u": actor["u"], "who": who, "role": actor["role"],
                                                             "name": name, "at": int(time.time()), "answers": answers})
        self.store.cmd("SADD", PREFIX + "form:rs:" + form["id"], rkey)
        self._send(200, {"ok": True})

    def form_results(self):
        """GET ?id=: every response (only for people allowed to see results)."""
        actor = self._form_actor()
        form = self._form_get(self.query.get("id"))
        if not self._form_sees_results(form, actor):
            raise ApiError(403, "The coach hasn't shared this form's results.")
        keys = sorted(self.store.cmd("SMEMBERS", PREFIX + "form:rs:" + form["id"]) or [])
        raw = self.store.cmd("MGET", *[PREFIX + "form:r:%s:%s" % (form["id"], k) for k in keys]) if keys else []
        responses = sorted((json.loads(r) for r in raw if r), key=lambda r: r["at"])
        for r in responses:
            r["key"] = "%s|%s" % (r["u"], r["who"])
        self._send(200, {"form": self._form_public(form, actor, len(responses)), "responses": responses,
                         "canDelete": self._form_can_delete_response(form, actor)})

    def _form_can_delete_response(self, form, actor):
        # Coach always; Captain / Vice Captain (canCreate) on forms whose results they can see.
        return actor["role"] == "coach" or (bool(actor.get("canCreate")) and self._form_sees_results(form, actor))

    def form_response_delete(self):
        """POST {id, key: "<username>|<self|mother|father>"}: remove one person's response."""
        actor = self._form_actor()
        form = self._form_get(self.body.get("id"))
        if not self._form_can_delete_response(form, actor):
            raise ApiError(403, "Only the coach, captain and vice captain can delete responses.")
        key = str(self.body.get("key") or "")
        if not re.match(r"^[a-z0-9][a-z0-9_.-]{1,23}\|(self|mother|father)$", key):
            raise ApiError(400, "Bad response.")
        self.store.cmd("DEL", PREFIX + "form:r:%s:%s" % (form["id"], key))
        self.store.cmd("SREM", PREFIX + "form:rs:" + form["id"], key)
        self._send(200, {"ok": True})

    # --- project board (fll-projects.html): posts (team roles) and tasks with a timeline
    #
    # Only the coach and the Captain / Vice Captain (posts with area "all") may add, edit or
    # delete tasks. Parents may change the status of tasks their family has ("parent:<kid>"
    # assigned or signed up). Area posts (Innovation Lead...) are titles only. "assign": True
    # also lets a kid hand out area posts; only the coach can create those. Everyone logged in
    # (kids, mentors, coach) can see the board and add notes.

    def _pm_actor(self):
        """(role, username, display name). Mentors may look but not change anything."""
        if self._role() == "mentor":
            sess, mentor = self._require("mentor")
            return "mentor", sess["u"], mentor["name"]
        sess, user = self._require("any")
        if user is None:
            return "coach", sess["u"], "Coach"
        return "kid", sess["u"], user["name"]

    def _pm_rights(self, role, username, posts):
        if role == "coach":
            return {"areas": sorted(PM_AREAS), "all": True, "assign": True, "coach": True}
        if role != "kid":
            return {"areas": [], "all": False, "assign": False, "coach": False}
        mine = [p for p in posts if p["username"] == username]
        every = any(p["area"] == "all" for p in mine)
        return {"areas": sorted(PM_AREAS) if every else [], "all": every, "assign": any(p.get("assign") for p in mine), "coach": False}

    def get_pm(self):
        role, username, name = self._pm_actor()
        posts = self._get_json("pm:posts") or []
        names = self._team_members()
        raw = self.store.cmd("MGET", *[PREFIX + "user:" + n for n in names]) if names else []
        kids = [{"username": n, "name": json.loads(r)["name"]} for n, r in zip(names, raw) if r]
        known = {k["username"] for k in kids}
        self._send(200, {
            "areas": PM_AREAS,
            "posts": [p for p in posts if p["username"] in known],
            "tasks": self._get_json("pm:tasks") or [],
            "kids": kids,
            "me": {"role": role, "username": username, "name": name,
                   "rights": self._pm_rights(role, username, posts)},
        })

    def pm_task(self):
        """{op: add, area, title, desc, assignees, start, end, status, priority}
        | {op: update, id, ...same fields} | {op: status, id, status} | {op: remove, id}."""
        role, username, name = self._pm_actor()
        posts = self._get_json("pm:posts") or []
        rights = self._pm_rights(role, username, posts)
        tasks = self._get_json("pm:tasks") or []
        op = self.body.get("op")

        def need_area(area):
            if area not in rights["areas"]:
                raise ApiError(403, "Only the coach, captain and vice captain can change tasks.")

        if op == "add":
            if len(tasks) >= MAX_PM_TASKS:
                raise ApiError(400, "Too many tasks. Remove old ones first.")
            used = {t.get("code") for t in tasks}
            code = self.body.get("code")
            if not (isinstance(code, str) and PM_CODE_RE.match(code) and code not in used):
                n = max([int(c[1:]) for c in used if c and PM_CODE_RE.match(c)] + [0]) + 1
                code = f"T{n:02d}"
            task = {"id": secrets.token_hex(4), "code": code, "createdBy": name, "created": int(time.time()),
                    "status": "not_started", "notes": []}
            tasks.append(task)
        else:
            task_id = self._id(self.body.get("id"), "task")
            task = next((t for t in tasks if t["id"] == task_id), None)
            if not task:
                raise ApiError(404, "That task no longer exists.")

        if op == "remove":
            need_area(task["area"])
            tasks.remove(task)
        elif op == "note":
            # Follow-up notes: anyone on the team can add one; you (or coach / captains) can delete yours.
            notes = task.setdefault("notes", [])
            if self.body.get("remove"):
                note_id = self._id(self.body.get("noteId"), "note")
                note = next((n for n in notes if n["id"] == note_id), None)
                if note and note.get("u") != username and task["area"] not in rights["areas"]:
                    raise ApiError(403, "You can only delete your own notes.")
                task["notes"] = [n for n in notes if n["id"] != note_id]
            else:
                text = clean_text(self.body.get("text"), 300)
                if not text:
                    raise ApiError(400, "Type the note first.")
                if len(notes) >= MAX_PM_NOTES:
                    notes.pop(0)
                notes.append({"id": secrets.token_hex(4), "u": username, "by": name, "text": text, "at": int(time.time())})
        elif op == "status":
            # Coach / captains: any task. Parents (child's login, as Mother/Father): only tasks
            # assigned to them or that they signed up for. Students can't.
            family = (role == "kid" and self.body.get("parent") in ("mother", "father")
                      and ("parent:" + username) in task.get("assignees", []))
            if not family and task["area"] not in rights["areas"]:
                raise ApiError(403, "Only the coach, captain, vice captain, or the parents on this task can change its status.")
            status = self.body.get("status")
            if status not in PM_STATUS:
                raise ApiError(400, "Bad status.")
            task["status"] = status
        elif op == "signup":
            # Parent sign-up task: a family (child's login, as Mother/Father) takes or gives up a spot.
            if role != "kid":
                raise ApiError(403, "Parents sign up with their child's login.")
            if self.body.get("parent") not in ("mother", "father"):
                raise ApiError(400, "Pick Mother or Father first (tap “change” at the top).")
            spots = int(task.get("spots") or 0)
            if spots < 1:
                raise ApiError(400, "This task isn't open for parent sign-up.")
            me = "parent:" + username
            people = list(task.get("assignees", []))
            if self.body.get("join"):
                if me not in people:
                    if sum(1 for a in people if a.startswith("parent:")) >= spots:
                        raise ApiError(409, "Sorry, all spots on this task are taken.")
                    people.append(me)
            else:
                people = [a for a in people if a != me]
            task["assignees"] = sorted(set(people))
        elif op in ("add", "update"):
            if op == "update":
                need_area(task["area"])
            area = self.body.get("area")
            if area not in PM_AREAS:
                raise ApiError(400, "Pick an area.")
            need_area(area)
            title = clean_text(self.body.get("title"), 80)
            if not title:
                raise ApiError(400, "Give the task a name.")
            start = self._date(self.body.get("start"), "start date")
            end = self._date(self.body.get("end"), "end date")
            if end < start:
                raise ApiError(400, "The end date is before the start date.")
            kids = self._team_members()
            members = set(kids) | {"parent:" + k for k in kids}   # "parent:<kid>" = that child's parents
            assignees = self.body.get("assignees") or []
            if not isinstance(assignees, list) or any(a not in members for a in assignees):
                raise ApiError(400, "Unknown team member.")
            before = set(task.get("assignees", []))
            status = self.body.get("status") or task.get("status", "not_started")
            if status not in PM_STATUS:
                raise ApiError(400, "Bad status.")
            priority = self.body.get("priority") or "normal"
            if priority not in PM_PRIORITY:
                raise ApiError(400, "Bad priority.")
            # Parent sign-up spots: 0 = not a sign-up task; otherwise at least 1 (max PM_MAX_SPOTS).
            try:
                spots = int(self.body.get("spots") or 0)
            except (TypeError, ValueError):
                raise ApiError(400, "Bad number of spots.")
            spots = max(0, min(spots, PM_MAX_SPOTS))
            if spots and sum(1 for a in assignees if str(a).startswith("parent:")) > spots:
                raise ApiError(400, "More families are on this task than spots. Add spots or remove a family.")
            task.update({"area": area, "title": title, "desc": clean_text(self.body.get("desc"), 400),
                         "assignees": sorted(set(assignees)), "start": start, "end": end,
                         "status": status, "priority": priority, "key": bool(self.body.get("key")), "spots": spots})
        else:
            raise ApiError(400, "Bad request.")
        if op != "remove":
            task["updated"] = int(time.time())
            task["updatedBy"] = name
        tasks.sort(key=lambda t: (t["end"], t["start"], t.get("code", "")))
        self._set_json("pm:tasks", tasks)
        reply = {"ok": True, "tasks": tasks}
        if op in ("add", "update"):
            new_families = sorted(a[7:] for a in set(task["assignees"]) - before if a.startswith("parent:"))
            if new_families:
                reply["emailed"] = self._email_task_families(task, new_families, name)
        self._send(200, reply)

    def _email_task_families(self, task, kids, by):
        """Tell each family (their linked emails) about a task assigned to them."""
        key = os.environ.get("RESEND_API_KEY", "").strip()
        mapping = self._get_json("team:email_kids") or {}
        if not key:
            return {"error": "Email is not set up yet."}
        sender = os.environ.get("NOTIFY_FROM", "").strip() or NOTIFY_FROM_DEFAULT
        out, sent, missing = [], 0, []
        names = {}
        for k in kids:
            u = self._get_json("user:" + k) or {}
            names[k] = u.get("name", k)
            emails = [e for e, kid in mapping.items() if kid == k]
            if not emails:
                missing.append(names[k])
                continue
            lines = ["Hi " + names[k] + "'s family,", "",
                     by + " assigned a team task to you:", "",
                     task["title"] + " (" + task.get("code", "") + ")",
                     "Area: " + PM_AREAS.get(task.get("area"), task.get("area", "")),
                     "Due: " + self._fmt_day(task["end"]) + " (start " + self._fmt_day(task["start"]) + ")"]
            if task.get("desc"):
                lines += ["", task["desc"]]
            lines += ["", "See it and mark it done in Team Corner → Tasks (log in with " + names[k] + "'s FLL login):",
                      "https://www.mechanicalmasters67741.com/apps/fll-team.html", "",
                      "Thank you! – Mechanical Masters #67741", "Please don't reply to this email; contact the coach directly."]
            out.append({"from": sender, "to": emails, "subject": "Team task for you: " + task["title"], "text": "\n".join(lines)})
            sent += len(emails)
        if out:
            url = os.environ.get("RESEND_API_URL", "https://api.resend.com/emails").rstrip("/") + "/batch"
            try:
                req = urllib.request.Request(url, data=json.dumps(out).encode(), method="POST", headers={
                    "Authorization": "Bearer " + key, "Content-Type": "application/json",
                    "User-Agent": "mechanical-masters-team/1.0"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    r.read()
            except Exception as e:
                return {"error": "Email failed: " + type(e).__name__, "noEmail": missing}
        return {"sent": sent, "noEmail": missing}

    def pm_post(self):
        """Hand out team posts. {op: add, username, title, area (area key or "all"), assign}
        | {op: remove, id}. Coach: anything. Kids with an "assign" post (captain / vice captain):
        area posts only (not "all", not "assign")."""
        role, username, name = self._pm_actor()
        posts = self._get_json("pm:posts") or []
        rights = self._pm_rights(role, username, posts)
        if not rights["assign"]:
            raise ApiError(403, "Only the coach, captain or vice captain can hand out posts.")
        op = self.body.get("op")
        if op == "add":
            if len(posts) >= MAX_PM_POSTS:
                raise ApiError(400, "Too many posts.")
            who = clean_text(self.body.get("username"), 40).lower()
            if who not in self._team_members():
                raise ApiError(400, "Pick a team member.")
            area = self.body.get("area")
            if area != "all" and area not in PM_AREAS:
                raise ApiError(400, "Pick an area.")
            assign = bool(self.body.get("assign"))
            if not rights["coach"] and (area == "all" or assign):
                raise ApiError(403, "Only the coach can make captains.")
            title = clean_text(self.body.get("title"), 40)
            if not title:
                raise ApiError(400, "Type the title, e.g. Innovation Lead.")
            posts.append({"id": secrets.token_hex(4), "username": who, "title": title, "area": area,
                          "assign": assign, "by": name, "at": int(time.time())})
        elif op == "remove":
            post_id = self._id(self.body.get("id"), "post")
            post = next((p for p in posts if p["id"] == post_id), None)
            if not post:
                raise ApiError(404, "That post no longer exists.")
            if not rights["coach"] and (post["area"] == "all" or post.get("assign")):
                raise ApiError(403, "Only the coach can change captains.")
            posts.remove(post)
        else:
            raise ApiError(400, "Bad request.")
        self._set_json("pm:posts", posts)
        self._send(200, {"ok": True, "posts": posts})
