import os
import json
import sqlite3
import secrets
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Depends, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, field_validator
from passlib.context import CryptContext
from jose import JWTError, jwt

# ── Config ────────────────────────────────────────────────────────────────────
DB_PATH          = Path(os.environ.get("DB_PATH", "/data/portal.db"))
JWT_SECRET       = os.environ.get("JWT_SECRET", secrets.token_hex(32))
JWT_ALG          = "HS256"
JWT_EXPIRE       = 30  # days
BREVO_API_KEY    = os.environ.get("BREVO_API_KEY", "")
PORTAL_BASE_URL  = os.environ.get("PORTAL_BASE_URL", "https://portal.swu.guru")
RESET_EXPIRE_MIN = 60

# ── Crypto ────────────────────────────────────────────────────────────────────
pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")
bearer  = HTTPBearer(auto_error=False)

# ── Database ──────────────────────────────────────────────────────────────────
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
    finally:
        conn.close()

def _init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        username     TEXT UNIQUE NOT NULL COLLATE NOCASE,
        password_hash TEXT NOT NULL,
        email        TEXT,
        created_at   TEXT DEFAULT (datetime('now'))
    );
    CREATE TABLE IF NOT EXISTS devices (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        mac        TEXT UNIQUE NOT NULL,
        name       TEXT NOT NULL DEFAULT 'My Counter',
        user_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
        claimed_at TEXT,
        last_seen  TEXT,
        fw_version TEXT
    );
    CREATE TABLE IF NOT EXISTS password_reset_tokens (
        token      TEXT PRIMARY KEY,
        user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        expires_at TEXT NOT NULL,
        used       INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS device_config (
        device_id   INTEGER PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
        intro_en    INTEGER DEFAULT 1,
        intro_style INTEGER DEFAULT 2,
        sound       INTEGER DEFAULT 1,
        stream      INTEGER DEFAULT 1,
        wifi        INTEGER DEFAULT 1,
        bright      INTEGER DEFAULT 2,
        sleep       INTEGER DEFAULT 2,
        players     INTEGER DEFAULT 1,
        p1_bg       TEXT DEFAULT '0f3b7a',
        p1_txt      TEXT DEFAULT '4db3ff',
        p2_bg       TEXT DEFAULT '7a1212',
        p2_txt      TEXT DEFAULT 'ff4d3d',
        updated_at  TEXT DEFAULT (datetime('now'))
    );
    """)
    conn.commit()
    # migrations
    for migration in [
        "ALTER TABLE devices ADD COLUMN fw_version TEXT",
        "ALTER TABLE users ADD COLUMN email TEXT",
        """CREATE TABLE IF NOT EXISTS password_reset_tokens (
            token TEXT PRIMARY KEY, user_id INTEGER NOT NULL
            REFERENCES users(id) ON DELETE CASCADE,
            expires_at TEXT NOT NULL, used INTEGER DEFAULT 0)""",
    ]:
        try:
            conn.execute(migration)
            conn.commit()
        except Exception:
            pass
    conn.close()

_init_db()

# ── Auth helpers ──────────────────────────────────────────────────────────────
def _make_token(user_id: int) -> str:
    exp = datetime.now(timezone.utc) + timedelta(days=JWT_EXPIRE)
    return jwt.encode({"sub": str(user_id), "exp": exp}, JWT_SECRET, algorithm=JWT_ALG)

def _require_user(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer),
    db: sqlite3.Connection = Depends(get_db),
) -> sqlite3.Row:
    if not creds:
        raise HTTPException(401, "Not authenticated")
    try:
        payload = jwt.decode(creds.credentials, JWT_SECRET, algorithms=[JWT_ALG])
        user_id = int(payload["sub"])
    except (JWTError, KeyError, ValueError):
        raise HTTPException(401, "Invalid token")
    row = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(401, "User not found")
    return row

# ── Pydantic models ───────────────────────────────────────────────────────────
class AuthRequest(BaseModel):
    username: str
    password: str

    @field_validator("username")
    @classmethod
    def _clean_username(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 2 or len(v) > 32:
            raise ValueError("Username must be 2–32 characters")
        return v

    @field_validator("password")
    @classmethod
    def _clean_password(cls, v: str) -> str:
        if len(v) < 6 or len(v) > 128:
            raise ValueError("Password must be 6–128 characters")
        return v

class RegisterRequest(AuthRequest):
    email: Optional[str] = None

    @field_validator("email")
    @classmethod
    def _clean_email(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if len(v) > 254 or "@" not in v or v.startswith("@") or v.endswith("@"):
            raise ValueError("Invalid email address")
        return v.lower()

class ClaimRequest(BaseModel):
    device_id: str   # last-4 hex chars (case-insensitive)
    name: str = "My Counter"

    @field_validator("device_id")
    @classmethod
    def _clean_id(cls, v: str) -> str:
        v = v.strip().lower().replace(":", "")
        if len(v) not in (4, 12):
            raise ValueError("Device ID must be 4 or 12 hex characters")
        try:
            int(v, 16)
        except ValueError:
            raise ValueError("Device ID must be hex characters")
        return v

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        v = v.strip()
        if not v or len(v) > 48:
            raise ValueError("Name must be 1–48 characters")
        return v

class ConfigUpdate(BaseModel):
    name:        Optional[str]  = None
    intro_en:    Optional[int]  = None   # 0 or 1
    intro_style: Optional[int]  = None   # 1=hyperspace 2=saber 3=aces
    sound:       Optional[int]  = None
    stream:      Optional[int]  = None
    bright:      Optional[int]  = None   # 0-3
    sleep:       Optional[int]  = None   # 0-3
    players:     Optional[int]  = None   # 1 or 2
    p1_bg:       Optional[str]  = None   # 6-char hex
    p1_txt:      Optional[str]  = None
    p2_bg:       Optional[str]  = None
    p2_txt:      Optional[str]  = None

class ForgotRequest(BaseModel):
    email: str

    @field_validator("email")
    @classmethod
    def _clean(cls, v: str) -> str:
        v = v.strip().lower()
        if "@" not in v or v.startswith("@") or v.endswith("@"):
            raise ValueError("Invalid email address")
        return v

class ResetRequest(BaseModel):
    token: str
    password: str

    @field_validator("password")
    @classmethod
    def _clean(cls, v: str) -> str:
        if len(v) < 6 or len(v) > 128:
            raise ValueError("Password must be 6–128 characters")
        return v

def _send_reset_email(to_email: str, reset_link: str):
    if not BREVO_API_KEY:
        raise HTTPException(503, "Email delivery not configured")
    payload = json.dumps({
        "sender": {"name": "SWU Counter Portal", "email": "noreply@swu.guru"},
        "to": [{"email": to_email}],
        "subject": "Reset your SWU Counter password",
        "htmlContent": (
            "<p>Hi,</p>"
            "<p>Someone requested a password reset for your SWU Counter Portal account.</p>"
            f'<p><a href="{reset_link}">Click here to reset your password</a></p>'
            f"<p>Or copy this link: {reset_link}</p>"
            "<p>This link expires in 1 hour. If you didn't request this, ignore this email.</p>"
        ),
    }).encode()
    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=payload,
        headers={"api-key": BREVO_API_KEY, "Content-Type": "application/json", "accept": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=10)
    except urllib.error.HTTPError as e:
        raise HTTPException(502, f"Email delivery failed: {e.code}")

def _hex_color(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    v = v.strip().lstrip("#").lower()
    if len(v) != 6:
        raise ValueError("Color must be 6 hex characters")
    int(v, 16)
    return v

# ── FastAPI app ───────────────────────────────────────────────────────────────
app = FastAPI(docs_url=None, redoc_url=None)

# ── Device config endpoint (no auth — polled by firmware) ─────────────────────
@app.get("/config/{mac}", response_class=PlainTextResponse)
def device_config(mac: str, v: Optional[str] = None, db: sqlite3.Connection = Depends(get_db)):
    mac = mac.strip().lower().replace(":", "")
    if len(mac) != 12 or not mac.isalnum() or not all(c in '0123456789abcdef' for c in mac):
        raise HTTPException(400, "Invalid MAC")
    fw = v[:32].strip() if v and v.strip() else None
    dev = db.execute("SELECT * FROM devices WHERE mac = ?", (mac,)).fetchone()
    if not dev or dev["user_id"] is None:
        # auto-register device as unclaimed so it shows up for claiming
        try:
            db.execute("INSERT OR IGNORE INTO devices (mac, last_seen) VALUES (?, datetime('now'))", (mac,))
            db.execute("UPDATE devices SET last_seen = datetime('now'), fw_version = COALESCE(?, fw_version) WHERE mac = ?", (fw, mac))
            db.commit()
        except Exception:
            pass
        raise HTTPException(404, "Device not registered")
    db.execute("UPDATE devices SET last_seen = datetime('now'), fw_version = COALESCE(?, fw_version) WHERE mac = ?", (fw, mac))
    db.commit()
    cfg = db.execute("SELECT * FROM device_config WHERE device_id = ?", (dev["id"],)).fetchone()
    if not cfg:
        # device is claimed but config row is missing — return defaults
        lines = [
            "intro_en=1", "intros=2", "sound=1", "stream=1",
            "bright=2", "sleep=2", "players=1",
            "p1_bg=0f3b7a", "p1_txt=4db3ff", "p2_bg=7a1212", "p2_txt=ff4d3d",
        ]
    else:
        lines = [
            f"intro_en={cfg['intro_en']}",
            f"intros={cfg['intro_style']}",
            f"sound={cfg['sound']}",
            f"stream={cfg['stream']}",
            f"bright={cfg['bright']}",
            f"sleep={cfg['sleep']}",
            f"players={cfg['players']}",
            f"p1_bg={cfg['p1_bg']}",
            f"p1_txt={cfg['p1_txt']}",
            f"p2_bg={cfg['p2_bg']}",
            f"p2_txt={cfg['p2_txt']}",
        ]
    return "\n".join(lines) + "\n"

# ── Auth ──────────────────────────────────────────────────────────────────────
@app.post("/api/register")
def register(req: RegisterRequest, db: sqlite3.Connection = Depends(get_db)):
    existing = db.execute("SELECT id FROM users WHERE username = ?", (req.username,)).fetchone()
    if existing:
        raise HTTPException(409, "Username already taken")
    hashed = pwd_ctx.hash(req.password)
    cur = db.execute(
        "INSERT INTO users (username, password_hash, email) VALUES (?, ?, ?)",
        (req.username, hashed, req.email),
    )
    db.commit()
    return {"token": _make_token(cur.lastrowid), "username": req.username}

@app.post("/api/login")
def login(req: AuthRequest, db: sqlite3.Connection = Depends(get_db)):
    row = db.execute("SELECT * FROM users WHERE username = ?", (req.username,)).fetchone()
    if not row or not pwd_ctx.verify(req.password, row["password_hash"]):
        raise HTTPException(401, "Invalid username or password")
    return {"token": _make_token(row["id"]), "username": row["username"]}

@app.post("/api/forgot-password")
def forgot_password(req: ForgotRequest, db: sqlite3.Connection = Depends(get_db)):
    user = db.execute("SELECT * FROM users WHERE email = ?", (req.email,)).fetchone()
    # Always return 200 to avoid leaking which emails are registered
    if user:
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(minutes=RESET_EXPIRE_MIN)).isoformat()
        db.execute(
            "INSERT INTO password_reset_tokens (token, user_id, expires_at) VALUES (?, ?, ?)",
            (token, user["id"], expires),
        )
        db.commit()
        reset_link = f"{PORTAL_BASE_URL}/?token={token}"
        _send_reset_email(req.email, reset_link)
    return {"ok": True}

@app.post("/api/reset-password")
def reset_password(req: ResetRequest, db: sqlite3.Connection = Depends(get_db)):
    row = db.execute(
        "SELECT * FROM password_reset_tokens WHERE token = ? AND used = 0",
        (req.token,),
    ).fetchone()
    if not row:
        raise HTTPException(400, "Invalid or already-used reset link")
    expires = datetime.fromisoformat(row["expires_at"])
    if datetime.now(timezone.utc) > expires:
        raise HTTPException(400, "Reset link has expired — please request a new one")
    hashed = pwd_ctx.hash(req.password)
    db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hashed, row["user_id"]))
    db.execute("UPDATE password_reset_tokens SET used = 1 WHERE token = ?", (req.token,))
    db.commit()
    return {"ok": True}

@app.get("/api/me")
def me(user: sqlite3.Row = Depends(_require_user)):
    return {"id": user["id"], "username": user["username"], "email": user["email"]}

# ── Devices ───────────────────────────────────────────────────────────────────
@app.get("/api/devices")
def list_devices(
    user: sqlite3.Row = Depends(_require_user),
    db: sqlite3.Connection = Depends(get_db),
):
    rows = db.execute("""
        SELECT d.id, d.mac, d.name, d.claimed_at, d.last_seen,
               c.intro_en, c.intro_style, c.sound, c.stream, c.wifi,
               c.bright, c.sleep, c.players,
               c.p1_bg, c.p1_txt, c.p2_bg, c.p2_txt
        FROM devices d
        LEFT JOIN device_config c ON c.device_id = d.id
        WHERE d.user_id = ?
        ORDER BY d.claimed_at DESC
    """, (user["id"],)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["device_id"] = d["mac"][-4:].upper()
        out.append(d)
    return out

@app.post("/api/devices/claim")
def claim_device(
    req: ClaimRequest,
    user: sqlite3.Row = Depends(_require_user),
    db: sqlite3.Connection = Depends(get_db),
):
    # Match by last 4 chars or full mac
    if len(req.device_id) == 4:
        rows = db.execute("SELECT * FROM devices WHERE mac LIKE ?", (f"%{req.device_id}",)).fetchall()
    else:
        rows = db.execute("SELECT * FROM devices WHERE mac = ?", (req.device_id,)).fetchall()

    if len(rows) == 0:
        if len(req.device_id) == 4:
            raise HTTPException(404, "Device not found. Make sure it has connected to Wi-Fi at least once, then try again.")
        # Full MAC provided but device hasn't connected yet — create it
        try:
            cur = db.execute(
                "INSERT INTO devices (mac, name, user_id, claimed_at) VALUES (?, ?, ?, datetime('now'))",
                (req.device_id, req.name, user["id"])
            )
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Device is already claimed.")
        device_id = cur.lastrowid
        db.execute("INSERT INTO device_config (device_id) VALUES (?)", (device_id,))
        db.commit()
        mac = db.execute("SELECT mac FROM devices WHERE id = ?", (device_id,)).fetchone()["mac"]
        return {"mac": mac, "device_id": mac[-4:].upper(), "name": req.name}

    if len(rows) > 1:
        raise HTTPException(409, f"Multiple devices match '{req.device_id.upper()}'. Use the full 12-character MAC.")

    dev = rows[0]
    if dev["user_id"] is not None and dev["user_id"] != user["id"]:
        raise HTTPException(409, "Device is already claimed by another account")

    db.execute(
        "UPDATE devices SET user_id = ?, name = ?, claimed_at = datetime('now') WHERE id = ?",
        (user["id"], req.name, dev["id"])
    )
    # Ensure config row exists
    db.execute("INSERT OR IGNORE INTO device_config (device_id) VALUES (?)", (dev["id"],))
    db.commit()
    return {"mac": dev["mac"], "device_id": dev["mac"][-4:].upper(), "name": req.name}

@app.put("/api/devices/{mac}/config")
def update_config(
    mac: str,
    req: ConfigUpdate,
    user: sqlite3.Row = Depends(_require_user),
    db: sqlite3.Connection = Depends(get_db),
):
    mac = mac.strip().lower().replace(":", "")
    dev = db.execute("SELECT * FROM devices WHERE mac = ? AND user_id = ?", (mac, user["id"])).fetchone()
    if not dev:
        raise HTTPException(404, "Device not found")

    db.execute("INSERT OR IGNORE INTO device_config (device_id) VALUES (?)", (dev["id"],))

    updates: list[tuple] = []
    if req.name is not None:
        n = req.name.strip()
        if n:
            db.execute("UPDATE devices SET name = ? WHERE id = ?", (n[:48], dev["id"]))

    fields = {
        "intro_en":    (req.intro_en,    lambda v: v in (0, 1)),
        "intro_style": (req.intro_style, lambda v: v in (1, 2, 3)),
        "sound":       (req.sound,       lambda v: v in (0, 1)),
        "stream":      (req.stream,      lambda v: v in (0, 1)),
        "bright":      (req.bright,      lambda v: 0 <= v <= 3),
        "sleep":       (req.sleep,       lambda v: 0 <= v <= 3),
        "players":     (req.players,     lambda v: v in (1, 2)),
        "p1_bg":       (_hex_color(req.p1_bg),  lambda v: True),
        "p1_txt":      (_hex_color(req.p1_txt), lambda v: True),
        "p2_bg":       (_hex_color(req.p2_bg),  lambda v: True),
        "p2_txt":      (_hex_color(req.p2_txt), lambda v: True),
    }
    for col, (val, check) in fields.items():
        if val is None:
            continue
        if not check(val):
            raise HTTPException(400, f"Invalid value for {col}")
        updates.append((col, val))

    for col, val in updates:
        db.execute(f"UPDATE device_config SET {col} = ?, updated_at = datetime('now') WHERE device_id = ?", (val, dev["id"]))

    db.commit()
    return {"ok": True}

@app.delete("/api/devices/{mac}")
def unclaim_device(
    mac: str,
    user: sqlite3.Row = Depends(_require_user),
    db: sqlite3.Connection = Depends(get_db),
):
    mac = mac.strip().lower().replace(":", "")
    dev = db.execute("SELECT * FROM devices WHERE mac = ? AND user_id = ?", (mac, user["id"])).fetchone()
    if not dev:
        raise HTTPException(404, "Device not found")
    db.execute("UPDATE devices SET user_id = NULL, claimed_at = NULL WHERE id = ?", (dev["id"],))
    db.commit()
    return {"ok": True}

# ── Admin ─────────────────────────────────────────────────────────────────────
ADMIN_SECRET = os.environ.get("PORTAL_ADMIN_SECRET", "")

def _require_admin(request: Request):
    if not ADMIN_SECRET:
        raise HTTPException(503, "Admin access not configured")
    key = request.headers.get("X-Admin-Key", "")
    if not key or not secrets.compare_digest(key, ADMIN_SECRET):
        raise HTTPException(403, "Forbidden")

@app.get("/admin/api/stats")
def admin_stats(
    _: None = Depends(_require_admin),
    db: sqlite3.Connection = Depends(get_db),
):
    users = db.execute("""
        SELECT u.id, u.username, u.email, u.created_at,
               COUNT(d.id) as device_count
        FROM users u
        LEFT JOIN devices d ON d.user_id = u.id
        GROUP BY u.id
        ORDER BY u.created_at DESC
    """).fetchall()

    devices = db.execute("""
        SELECT d.id, d.mac, d.name, d.claimed_at, d.last_seen, d.fw_version,
               u.username AS owner,
               c.intro_en, c.intro_style, c.sound, c.stream,
               c.bright, c.sleep, c.players,
               c.p1_bg, c.p1_txt, c.p2_bg, c.p2_txt, c.updated_at
        FROM devices d
        LEFT JOIN users u ON u.id = d.user_id
        LEFT JOIN device_config c ON c.device_id = d.id
        ORDER BY CASE WHEN d.last_seen IS NULL THEN 1 ELSE 0 END, d.last_seen DESC
    """).fetchall()

    return {
        "users": [dict(r) for r in users],
        "devices": [{**dict(r), "device_id": r["mac"][-4:].upper()} for r in devices],
    }

@app.delete("/admin/api/devices/{mac}")
def admin_delete_device(
    mac: str,
    _: None = Depends(_require_admin),
    db: sqlite3.Connection = Depends(get_db),
):
    mac = mac.strip().lower().replace(":", "")
    dev = db.execute("SELECT id FROM devices WHERE mac = ?", (mac,)).fetchone()
    if not dev:
        raise HTTPException(404, "Device not found")
    db.execute("DELETE FROM devices WHERE id = ?", (dev["id"],))
    db.commit()
    return {"ok": True}

@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    if not ADMIN_SECRET:
        return HTMLResponse("<h1 style='font-family:sans-serif;padding:40px'>Admin access is not configured (set PORTAL_ADMIN_SECRET).</h1>", status_code=503)
    return _ADMIN_HTML

# ── Health ────────────────────────────────────────────────────────────────────
@app.get("/health")
def health():
    return "ok"

# ── Admin SPA ─────────────────────────────────────────────────────────────────
_ADMIN_HTML = r"""<!doctype html><html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SWU Admin</title>
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#070b14;--surface:#0f1624;--surface2:#172035;--surface3:#1e2a42;
  --accent:#3e7de8;--accent2:#c54040;--green:#2ea043;
  --text:#e6e2da;--muted:#7a8ba0;--border:rgba(255,255,255,0.09);
  --radius:10px
}
html,body{min-height:100%;background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,sans-serif;font-size:14px;line-height:1.5}
a{color:var(--accent)}
button{cursor:pointer;border:none;border-radius:7px;font-size:13px;font-weight:600;padding:8px 16px;transition:opacity .15s}
button:disabled{opacity:.5;cursor:not-allowed}
input{padding:9px 12px;background:var(--surface3);border:1px solid var(--border);border-radius:7px;color:var(--text);font-size:14px;outline:none}
input:focus{border-color:var(--accent)}
.btn-primary{background:var(--accent);color:#fff}.btn-primary:hover{opacity:.88}
.btn-danger{background:transparent;border:1px solid rgba(197,64,64,.4);color:var(--accent2)}.btn-danger:hover{border-color:var(--accent2)}
#wrap{max-width:1100px;margin:0 auto;padding:24px 16px 60px}
/* lock screen */
#lock{display:flex;flex-direction:column;align-items:center;justify-content:center;min-height:60vh;gap:16px}
#lock h1{font-size:20px;letter-spacing:.05em}#lock h1 span{color:var(--accent)}
#lock-row{display:flex;gap:8px}#lock-row input{width:260px}
#lock-err{color:var(--accent2);font-size:13px;min-height:18px;text-align:center}
/* header */
#admin-header{display:flex;align-items:center;gap:14px;margin-bottom:24px}
#admin-header h1{font-size:18px;flex:1}#admin-header h1 span{color:var(--accent)}
/* tabs */
.tabs{display:flex;gap:2px;background:var(--surface2);border-radius:9px;padding:3px;width:fit-content;margin-bottom:20px}
.tab{padding:8px 20px;border-radius:7px;cursor:pointer;font-size:13px;font-weight:600;color:var(--muted);transition:all .15s}
.tab.active{background:var(--surface3);color:var(--text)}
/* panel */
.panel{display:none}.panel.active{display:block}
.panel-header{display:flex;align-items:center;gap:12px;margin-bottom:14px}
.panel-header h2{font-size:15px;font-weight:700}
.count-badge{background:var(--surface3);border:1px solid var(--border);border-radius:12px;padding:2px 10px;font-size:12px;color:var(--muted)}
/* table */
.tbl-wrap{overflow-x:auto;border-radius:var(--radius);border:1px solid var(--border)}
table{width:100%;border-collapse:collapse;white-space:nowrap}
th{background:var(--surface2);color:var(--muted);font-size:11px;font-weight:700;letter-spacing:.07em;text-transform:uppercase;padding:10px 12px;text-align:left;position:sticky;top:0}
td{padding:9px 12px;border-top:1px solid var(--border);vertical-align:middle}
tr:hover td{background:rgba(255,255,255,.025)}
/* cells */
.badge{display:inline-block;font-size:11px;font-weight:700;letter-spacing:.08em;background:var(--surface3);border:1px solid var(--border);border-radius:5px;padding:1px 7px;color:var(--accent)}
.chip{display:inline-block;font-size:11px;padding:2px 7px;border-radius:4px;font-weight:600}
.chip-on{background:rgba(46,160,67,.18);color:#4bba5b}
.chip-off{background:rgba(255,255,255,.06);color:var(--muted)}
.swatch{display:inline-block;width:16px;height:16px;border-radius:3px;border:1px solid rgba(255,255,255,.15);vertical-align:middle}
.swatch-pair{display:inline-flex;gap:3px;align-items:center}
.muted{color:var(--muted)}
.mono{font-family:monospace;font-size:12px}
/* spinner */
.spinner{display:inline-block;width:14px;height:14px;border:2px solid rgba(255,255,255,.2);border-top-color:var(--accent);border-radius:50%;animation:spin .6s linear infinite;vertical-align:middle;margin-right:6px}
@keyframes spin{to{transform:rotate(360deg)}}
/* toast */
#toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%) translateY(16px);background:var(--surface2);border:1px solid var(--border);border-radius:8px;padding:9px 16px;font-size:13px;opacity:0;transition:all .25s;pointer-events:none;z-index:200}
#toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
#toast.err{background:#2a1414;border-color:rgba(197,64,64,.4);color:var(--accent2)}
</style>
</head><body>
<div id="wrap">
  <div id="lock">
    <h1>SWU <span>Admin</span></h1>
    <div id="lock-row">
      <input type="password" id="secret-input" placeholder="Admin secret" autocomplete="off">
      <button class="btn-primary" onclick="unlock()">Unlock</button>
    </div>
    <div id="lock-err"></div>
  </div>

  <div id="admin-ui" style="display:none">
    <div id="admin-header">
      <h1>SWU <span>Admin</span></h1>
      <button class="btn-danger" onclick="lock()">Lock</button>
      <button onclick="refresh()" style="background:var(--surface2);border:1px solid var(--border);color:var(--muted)">↻ Refresh</button>
    </div>

    <div class="tabs">
      <div class="tab active" id="tab-users"   onclick="showTab('users')">Users</div>
      <div class="tab"        id="tab-devices" onclick="showTab('devices')">Devices</div>
    </div>

    <!-- USERS -->
    <div class="panel active" id="panel-users">
      <div class="panel-header">
        <h2>Users</h2><span class="count-badge" id="user-count">–</span>
      </div>
      <div class="tbl-wrap">
        <table>
          <thead><tr>
            <th>ID</th><th>Username</th><th>Email</th><th>Registered</th><th>Devices</th>
          </tr></thead>
          <tbody id="user-tbody"></tbody>
        </table>
      </div>
    </div>

    <!-- DEVICES -->
    <div class="panel" id="panel-devices">
      <div class="panel-header">
        <h2>Devices</h2><span class="count-badge" id="device-count">–</span>
      </div>
      <div class="tbl-wrap">
        <table>
          <thead><tr>
            <th>ID</th><th>Name</th><th>MAC</th><th>Owner</th><th>Last Seen</th><th>Firmware</th>
            <th>Intro</th><th>Sound</th><th>Stream</th><th>Bright</th><th>Sleep</th><th>Players</th>
            <th>P1</th><th>P2</th><th></th>
          </tr></thead>
          <tbody id="device-tbody"></tbody>
        </table>
      </div>
    </div>
  </div>
</div>
<div id="toast"></div>

<script>
var KEY = sessionStorage.getItem('swu_admin_key') || '';
var currentTab = 'users';
var INTRO_STYLES = {1:'Hyper', 2:'Saber', 3:'Aces'};
var SLEEP_LABELS = {0:'1m', 1:'3m', 2:'5m', 3:'Off'};
var BRIGHT_LABELS = {0:'Dim', 1:'Low', 2:'Med', 3:'High'};

if (KEY) tryUnlock();

function unlock() {
  KEY = document.getElementById('secret-input').value.trim();
  if (!KEY) return;
  tryUnlock();
}
function tryUnlock() {
  adminFetch('GET', '/admin/api/stats').then(function(r) {
    if (r.ok) {
      sessionStorage.setItem('swu_admin_key', KEY);
      document.getElementById('lock').style.display = 'none';
      document.getElementById('admin-ui').style.display = 'block';
      renderStats(r.data);
    } else {
      KEY = '';
      sessionStorage.removeItem('swu_admin_key');
      document.getElementById('lock-err').textContent = r.data.detail || 'Invalid secret';
    }
  });
}
function lock() {
  KEY = '';
  sessionStorage.removeItem('swu_admin_key');
  document.getElementById('admin-ui').style.display = 'none';
  document.getElementById('lock').style.display = 'flex';
  document.getElementById('secret-input').value = '';
  document.getElementById('lock-err').textContent = '';
}
function refresh() {
  adminFetch('GET', '/admin/api/stats').then(function(r) {
    if (r.ok) renderStats(r.data);
    else toast('Refresh failed', true);
  });
}

function showTab(name) {
  currentTab = name;
  ['users','devices'].forEach(function(t) {
    document.getElementById('tab-'+t).classList.toggle('active', t === name);
    document.getElementById('panel-'+t).classList.toggle('active', t === name);
  });
}

function renderStats(data) {
  document.getElementById('user-count').textContent = data.users.length;
  document.getElementById('device-count').textContent = data.devices.length;

  // Users table
  var utb = document.getElementById('user-tbody');
  utb.innerHTML = '';
  data.users.forEach(function(u) {
    var tr = document.createElement('tr');
    tr.innerHTML = '<td class="muted mono">' + u.id + '</td>'
      + '<td><strong>' + esc(u.username) + '</strong></td>'
      + '<td class="muted">' + (u.email ? esc(u.email) : '<span style="opacity:.4">—</span>') + '</td>'
      + '<td class="muted">' + fmtDate(u.created_at) + '</td>'
      + '<td>' + (u.device_count || '<span class="muted">0</span>') + '</td>';
    utb.appendChild(tr);
  });

  // Devices table
  var dtb = document.getElementById('device-tbody');
  dtb.innerHTML = '';
  data.devices.forEach(function(d) {
    var introTxt = d.intro_en === 0 ? '<span class="chip chip-off">Off</span>'
      : '<span class="chip chip-on">' + (INTRO_STYLES[d.intro_style] || '?') + '</span>';
    var p1 = swatch(d.p1_bg, d.p1_txt);
    var p2 = swatch(d.p2_bg, d.p2_txt);
    var tr = document.createElement('tr');
    tr.innerHTML = '<td><span class="badge">' + esc(d.device_id) + '</span></td>'
      + '<td>' + esc(d.name || '—') + '</td>'
      + '<td class="mono muted">' + esc(d.mac) + '</td>'
      + '<td>' + (d.owner ? esc(d.owner) : '<span class="muted">Unclaimed</span>') + '</td>'
      + '<td class="muted">' + (d.last_seen ? fmtTime(d.last_seen) : '<span class="muted">Never</span>') + '</td>'
      + '<td class="mono" style="font-size:11px">' + (d.fw_version ? esc(d.fw_version) : '<span class="muted">—</span>') + '</td>'
      + '<td>' + introTxt + '</td>'
      + '<td>' + chip(d.sound) + '</td>'
      + '<td>' + chip(d.stream) + '</td>'
      + '<td class="muted">' + (BRIGHT_LABELS[d.bright] != null ? BRIGHT_LABELS[d.bright] : '—') + '</td>'
      + '<td class="muted">' + (SLEEP_LABELS[d.sleep] != null ? SLEEP_LABELS[d.sleep] : '—') + '</td>'
      + '<td class="muted">' + (d.players || '—') + '</td>'
      + '<td>' + p1 + '</td>'
      + '<td>' + p2 + '</td>'
      + '<td><button class="btn-danger" style="padding:4px 10px;font-size:12px" onclick="deleteDevice(\'' + esc(d.mac) + '\',\'' + esc(d.name||d.device_id) + '\')">Delete</button></td>';
    dtb.appendChild(tr);
  });
}

function chip(val) {
  return val ? '<span class="chip chip-on">On</span>' : '<span class="chip chip-off">Off</span>';
}
function swatch(bg, txt) {
  return '<span class="swatch-pair">'
    + '<span class="swatch" style="background:#' + (bg||'000') + '" title="bg #' + (bg||'') + '"></span>'
    + '<span class="swatch" style="background:#' + (txt||'fff') + '" title="text #' + (txt||'') + '"></span>'
    + '</span>';
}
function deleteDevice(mac, name) {
  if (!confirm('Delete device "' + name + '" (' + mac + ')?\nThis removes it from the database permanently.')) return;
  adminFetch('DELETE', '/admin/api/devices/' + mac).then(function(r) {
    if (r.ok) { toast('Deleted ' + mac); refresh(); }
    else toast(r.data.detail || 'Error', true);
  });
}

function adminFetch(method, path, body) {
  var opts = {method: method, headers: {'X-Admin-Key': KEY, 'Content-Type': 'application/json'}};
  if (body) opts.body = JSON.stringify(body);
  return fetch(path, opts).then(function(r) {
    return r.json().then(function(d){ return {ok: r.ok, data: d}; }).catch(function(){ return {ok: r.ok, data: {}}; });
  }).catch(function(){ return {ok: false, data: {detail: 'Network error'}}; });
}
function esc(s) { return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }
function fmtDate(iso) {
  if (!iso) return '—';
  return new Date(iso + 'Z').toLocaleDateString(undefined, {year:'numeric',month:'short',day:'numeric'});
}
function fmtTime(iso) {
  if (!iso) return '—';
  var d = new Date(iso + 'Z'), now = new Date(), diff = (now - d) / 1000;
  if (diff < 60) return 'just now';
  if (diff < 3600) return Math.floor(diff/60) + 'm ago';
  if (diff < 86400) return Math.floor(diff/3600) + 'h ago';
  if (diff < 86400*7) return Math.floor(diff/86400) + 'd ago';
  return d.toLocaleDateString(undefined, {month:'short',day:'numeric'});
}
var _toastTimer;
function toast(msg, err) {
  var el = document.getElementById('toast');
  el.textContent = msg;
  el.className = 'show' + (err ? ' err' : '');
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(function(){ el.className = ''; }, 2500);
}

document.getElementById('secret-input').addEventListener('keydown', function(e){ if (e.key === 'Enter') unlock(); });
</script>
</body></html>"""

# ── SPA ───────────────────────────────────────────────────────────────────────
_HTML = r"""<!doctype html><html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>SWU Counter Portal</title>
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#070b14;--surface:#0f1624;--surface2:#172035;--surface3:#1e2a42;
  --accent:#3e7de8;--accent2:#c54040;
  --text:#e6e2da;--muted:#7a8ba0;--border:rgba(255,255,255,0.09);
  --radius:12px;--gap:14px
}
html,body{min-height:100%;background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,sans-serif;font-size:15px;line-height:1.5}
body{padding:env(safe-area-inset-top,0) env(safe-area-inset-right,0) env(safe-area-inset-bottom,0) env(safe-area-inset-left,0)}
a{color:var(--accent);text-decoration:none}
button{cursor:pointer;border:none;border-radius:8px;font-size:15px;font-weight:600;padding:11px 20px;transition:opacity .15s}
button:disabled{opacity:.5;cursor:not-allowed}
input[type=text],input[type=password],input[type=email]{width:100%;padding:11px 14px;background:var(--surface3);border:1px solid var(--border);border-radius:8px;color:var(--text);font-size:15px;outline:none}
input[type=text]:focus,input[type=password]:focus,input[type=email]:focus{border-color:var(--accent)}
.btn-primary{background:var(--accent);color:#fff}
.btn-primary:hover{opacity:.88}
.btn-ghost{background:transparent;border:1px solid var(--border);color:var(--muted)}
.btn-ghost:hover{border-color:var(--accent);color:var(--text)}
.btn-danger{background:transparent;border:1px solid rgba(197,64,64,.4);color:var(--accent2)}
.btn-danger:hover{border-color:var(--accent2)}
.btn-sm{padding:7px 14px;font-size:13px;border-radius:6px}
/* layout */
#app{max-width:460px;margin:0 auto;padding:24px 16px 60px}
.screen{display:none}.screen.active{display:block}
/* header */
.site-header{text-align:center;padding:28px 0 32px}
.site-header h1{font-size:22px;letter-spacing:.06em;color:var(--text)}
.site-header h1 span{color:var(--accent)}
.site-header p{color:var(--muted);font-size:13px;margin-top:4px}
/* card */
.card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:20px}
.card+.card{margin-top:var(--gap)}
/* tabs */
.tabs{display:flex;gap:2px;margin-bottom:20px;background:var(--surface2);border-radius:9px;padding:3px}
.tab{flex:1;text-align:center;padding:9px;border-radius:7px;cursor:pointer;font-size:14px;font-weight:600;color:var(--muted);transition:all .15s}
.tab.active{background:var(--surface3);color:var(--text)}
/* form */
.form-group{margin-bottom:16px}
.form-group label{display:block;font-size:12px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);margin-bottom:6px}
.form-err{color:var(--accent2);font-size:13px;margin-top:8px;display:none}
.form-err.show{display:block}
/* device list */
.device-card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:16px 18px;display:flex;align-items:center;gap:14px;cursor:pointer;transition:border-color .15s}
.device-card:hover{border-color:var(--accent)}
.device-card+.device-card{margin-top:10px}
.dev-icon{width:44px;height:44px;border-radius:50%;background:var(--surface2);border:2px solid var(--border);display:flex;align-items:center;justify-content:center;font-size:20px;flex-shrink:0}
.dev-info{flex:1;min-width:0}
.dev-name{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.dev-meta{font-size:12px;color:var(--muted);margin-top:2px}
.dev-id-badge{font-size:11px;font-weight:700;letter-spacing:.1em;background:var(--surface2);border:1px solid var(--border);border-radius:5px;padding:2px 7px;color:var(--accent);flex-shrink:0}
/* action bar */
.action-bar{display:flex;gap:10px;margin-bottom:20px;align-items:center}
.action-bar h2{flex:1;font-size:18px}
/* settings sections */
.settings-header{display:flex;align-items:center;gap:12px;margin-bottom:22px}
.settings-header .back-btn{font-size:20px;cursor:pointer;color:var(--muted);padding:4px;line-height:1}
.settings-header .back-btn:hover{color:var(--text)}
.settings-header h2{font-size:18px;flex:1}
.settings-header .dev-id-sm{font-size:12px;color:var(--muted)}
.section{margin-bottom:24px}
.section-title{font-size:11px;font-weight:700;letter-spacing:.1em;text-transform:uppercase;color:var(--muted);margin-bottom:12px;padding-bottom:8px;border-bottom:1px solid var(--border)}
/* segment */
.segment{display:flex;gap:2px;background:var(--surface2);border-radius:8px;padding:3px}
.seg-btn{flex:1;text-align:center;padding:8px 4px;border-radius:6px;cursor:pointer;font-size:13px;font-weight:600;color:var(--muted);transition:all .15s;border:none;background:transparent}
.seg-btn.active{background:var(--surface3);color:var(--text)}
/* toggle */
.toggle-row{display:flex;align-items:center;justify-content:space-between;padding:10px 0}
.toggle-row+.toggle-row{border-top:1px solid var(--border)}
.toggle-label{font-size:14px}
.toggle-desc{font-size:12px;color:var(--muted);margin-top:1px}
.toggle{position:relative;display:inline-block;width:46px;height:26px;flex-shrink:0}
.toggle input{opacity:0;width:0;height:0}
.toggle-slider{position:absolute;inset:0;background:var(--surface3);border-radius:13px;cursor:pointer;transition:background .2s}
.toggle-slider::before{content:'';position:absolute;width:20px;height:20px;border-radius:50%;background:#fff;top:3px;left:3px;transition:transform .2s}
.toggle input:checked+.toggle-slider{background:var(--accent)}
.toggle input:checked+.toggle-slider::before{transform:translateX(20px)}
/* color row */
.color-row{display:flex;align-items:center;justify-content:space-between;padding:10px 0}
.color-row+.color-row{border-top:1px solid var(--border)}
.color-swatch-wrap{display:flex;gap:8px;align-items:center}
.color-swatch-wrap label{font-size:12px;color:var(--muted)}
input[type=color]{width:36px;height:36px;border:2px solid var(--border);border-radius:6px;padding:2px;background:var(--surface3);cursor:pointer}
/* modal */
.modal-backdrop{position:fixed;inset:0;background:rgba(0,0,0,.7);display:flex;align-items:center;justify-content:center;z-index:100;padding:16px;display:none}
.modal-backdrop.open{display:flex}
.modal{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:24px;width:100%;max-width:360px}
.modal h3{font-size:17px;margin-bottom:16px}
.modal-hint{font-size:13px;color:var(--muted);margin-bottom:16px}
/* last seen */
.last-seen{font-size:12px;color:var(--muted);text-align:center;margin:12px 0}
/* save btn row */
.save-row{margin-top:28px;display:flex;flex-direction:column;gap:10px}
/* spinner */
.spinner{display:inline-block;width:16px;height:16px;border:2px solid rgba(255,255,255,.3);border-top-color:#fff;border-radius:50%;animation:spin .6s linear infinite;vertical-align:middle;margin-right:6px}
@keyframes spin{to{transform:rotate(360deg)}}
/* toast */
#toast{position:fixed;bottom:24px;left:50%;transform:translateX(-50%) translateY(20px);background:#1e2a42;border:1px solid var(--border);border-radius:8px;padding:10px 18px;font-size:14px;opacity:0;transition:all .3s;pointer-events:none;white-space:nowrap;z-index:200}
#toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
#toast.err{background:#2a1414;border-color:rgba(197,64,64,.4);color:var(--accent2)}
</style>
</head><body>
<div id="app">
  <!-- AUTH -->
  <div id="screen-auth" class="screen active">
    <div class="site-header">
      <h1>SWU <span>Counter</span></h1>
      <p>Device configuration portal</p>
    </div>
    <div class="card">
      <div class="tabs" id="auth-tabs">
        <div class="tab active" id="tab-login" onclick="showTab('login')">Sign in</div>
        <div class="tab" id="tab-register" onclick="showTab('register')">Register</div>
      </div>
      <form id="auth-form" onsubmit="submitAuth(event)">
        <div class="form-group"><label>Username</label><input type="text" id="auth-user" autocomplete="username" autocapitalize="none"></div>
        <div class="form-group"><label>Password</label><input type="password" id="auth-pass" autocomplete="current-password"></div>
        <div class="form-group" id="reg-confirm-wrap" style="display:none"><label>Confirm password</label><input type="password" id="auth-pass2" autocomplete="new-password"></div>
        <div class="form-group" id="reg-email-wrap" style="display:none"><label>Email <span style="color:var(--muted);font-weight:400">(optional — for account recovery)</span></label><input type="email" id="auth-email" autocomplete="email" placeholder="you@example.com"></div>
        <div class="form-err" id="auth-err"></div>
        <button type="submit" class="btn-primary" style="width:100%;margin-top:6px" id="auth-btn">Sign in</button>
        <div id="forgot-link-wrap" style="text-align:center;margin-top:12px"><a href="#" onclick="showForgot();return false" style="font-size:13px;color:var(--muted)">Forgot password?</a></div>
      </form>

      <!-- FORGOT PASSWORD -->
      <div id="forgot-form" style="display:none">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:18px">
          <a href="#" onclick="showAuthView();return false" style="color:var(--muted);font-size:18px;line-height:1">←</a>
          <span style="font-weight:600">Reset password</span>
        </div>
        <p style="font-size:13px;color:var(--muted);margin-bottom:16px">Enter the email address on your account and we'll send you a reset link.</p>
        <div class="form-group"><label>Email</label><input type="email" id="forgot-email" autocomplete="email" placeholder="you@example.com"></div>
        <div class="form-err" id="forgot-err"></div>
        <div id="forgot-ok" style="display:none;color:#4bba5b;font-size:13px;margin-bottom:8px">Check your email for a reset link.</div>
        <button class="btn-primary" style="width:100%" onclick="submitForgot()" id="forgot-btn">Send reset link</button>
      </div>

      <!-- RESET PASSWORD -->
      <div id="reset-form" style="display:none">
        <div style="font-weight:600;margin-bottom:18px">Choose a new password</div>
        <div class="form-group"><label>New password</label><input type="password" id="reset-pass" autocomplete="new-password"></div>
        <div class="form-group"><label>Confirm password</label><input type="password" id="reset-pass2" autocomplete="new-password"></div>
        <div class="form-err" id="reset-err"></div>
        <button class="btn-primary" style="width:100%" onclick="submitReset()" id="reset-btn">Set new password</button>
      </div>
    </div>
  </div>

  <!-- DEVICES -->
  <div id="screen-devices" class="screen">
    <div class="action-bar">
      <h2>Your Devices</h2>
      <button class="btn-ghost btn-sm" onclick="showClaim()">+ Claim</button>
      <button class="btn-ghost btn-sm" onclick="logout()">Sign out</button>
    </div>
    <div id="device-list"><div style="color:var(--muted);text-align:center;padding:40px 0">Loading...</div></div>
  </div>

  <!-- SETTINGS -->
  <div id="screen-settings" class="screen">
    <div class="settings-header">
      <div class="back-btn" onclick="showDevices()">←</div>
      <div style="flex:1;min-width:0">
        <h2 id="set-name" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis">Device</h2>
        <div class="dev-id-sm" id="set-devid"></div>
      </div>
    </div>
    <div id="last-seen-row" class="last-seen"></div>

    <!-- INTRO -->
    <div class="section">
      <div class="section-title">Startup Animation</div>
      <div class="toggle-row">
        <div><div class="toggle-label">Enable intro animation</div></div>
        <label class="toggle"><input type="checkbox" id="cfg-intro-en" onchange="saveCfg()"><span class="toggle-slider"></span></label>
      </div>
      <div id="intro-style-wrap" style="margin-top:12px">
        <div class="form-group" style="margin-bottom:0"><label>Style</label>
          <div class="segment">
            <button class="seg-btn" data-val="2" onclick="selectSeg(this,'intro-style')">Lightsaber</button>
            <button class="seg-btn" data-val="1" onclick="selectSeg(this,'intro-style')">Hyperspace</button>
            <button class="seg-btn" data-val="3" onclick="selectSeg(this,'intro-style')">Aces</button>
          </div>
        </div>
      </div>
    </div>

    <!-- SOUND / OVERLAY -->
    <div class="section">
      <div class="section-title">Sound &amp; Connectivity</div>
      <div class="toggle-row">
        <div><div class="toggle-label">Startup sound</div><div class="toggle-desc">718 board only (has speaker)</div></div>
        <label class="toggle"><input type="checkbox" id="cfg-sound" onchange="saveCfg()"><span class="toggle-slider"></span></label>
      </div>
      <div class="toggle-row">
        <div><div class="toggle-label">OBS overlay server</div><div class="toggle-desc">Shows option in device menu</div></div>
        <label class="toggle"><input type="checkbox" id="cfg-stream" onchange="saveCfg()"><span class="toggle-slider"></span></label>
      </div>
    </div>

    <!-- DISPLAY -->
    <div class="section">
      <div class="section-title">Display</div>
      <div class="form-group">
        <label>Brightness</label>
        <div class="segment">
          <button class="seg-btn" data-val="0" onclick="selectSeg(this,'bright')">Dim</button>
          <button class="seg-btn" data-val="1" onclick="selectSeg(this,'bright')">Low</button>
          <button class="seg-btn" data-val="2" onclick="selectSeg(this,'bright')">Med</button>
          <button class="seg-btn" data-val="3" onclick="selectSeg(this,'bright')">High</button>
        </div>
      </div>
      <div class="form-group" style="margin-bottom:0">
        <label>Sleep timeout</label>
        <div class="segment">
          <button class="seg-btn" data-val="0" onclick="selectSeg(this,'sleep')">1 min</button>
          <button class="seg-btn" data-val="1" onclick="selectSeg(this,'sleep')">3 min</button>
          <button class="seg-btn" data-val="2" onclick="selectSeg(this,'sleep')">5 min</button>
          <button class="seg-btn" data-val="3" onclick="selectSeg(this,'sleep')">Off</button>
        </div>
      </div>
    </div>

    <!-- GAME -->
    <div class="section">
      <div class="section-title">Game</div>
      <div class="form-group" style="margin-bottom:0">
        <label>Default players</label>
        <div class="segment">
          <button class="seg-btn" data-val="1" onclick="selectSeg(this,'players')">1 Player</button>
          <button class="seg-btn" data-val="2" onclick="selectSeg(this,'players')">2 Players</button>
        </div>
      </div>
    </div>

    <!-- COLORS -->
    <div class="section">
      <div class="section-title">Colors</div>
      <div class="color-row">
        <div class="toggle-label">Player 1</div>
        <div class="color-swatch-wrap">
          <label>Background<br><input type="color" id="cfg-p1-bg" onchange="saveCfg()"></label>
          <label>Number<br><input type="color" id="cfg-p1-txt" onchange="saveCfg()"></label>
        </div>
      </div>
      <div class="color-row">
        <div class="toggle-label">Player 2</div>
        <div class="color-swatch-wrap">
          <label>Background<br><input type="color" id="cfg-p2-bg" onchange="saveCfg()"></label>
          <label>Number<br><input type="color" id="cfg-p2-txt" onchange="saveCfg()"></label>
        </div>
      </div>
    </div>

    <!-- DEVICE NAME / UNCLAIM -->
    <div class="section">
      <div class="section-title">Device</div>
      <div class="form-group">
        <label>Display name</label>
        <input type="text" id="cfg-name" maxlength="48" placeholder="My Counter">
      </div>
      <div class="save-row">
        <button class="btn-primary" onclick="saveName()">Save name</button>
        <button class="btn-danger" onclick="confirmUnclaim()">Unclaim device</button>
      </div>
      <p style="font-size:12px;color:var(--muted);margin-top:16px;text-align:center">Settings apply on next device restart or manual update check.</p>
    </div>
  </div>
</div>

<!-- CLAIM MODAL -->
<div class="modal-backdrop" id="claim-modal">
  <div class="modal">
    <h3>Claim a Device</h3>
    <p class="modal-hint">Enter the Device ID shown on your counter's Settings screen (last 4 characters of its Wi-Fi address).</p>
    <div class="form-group"><label>Device ID</label><input type="text" id="claim-id" maxlength="12" placeholder="E2F4" autocapitalize="characters" autocorrect="off" spellcheck="false"></div>
    <div class="form-group"><label>Name</label><input type="text" id="claim-name" maxlength="48" placeholder="My Counter"></div>
    <div class="form-err" id="claim-err"></div>
    <div style="display:flex;gap:10px;margin-top:4px">
      <button class="btn-ghost" style="flex:1" onclick="closeClaim()">Cancel</button>
      <button class="btn-primary" style="flex:1" onclick="submitClaim()">Claim</button>
    </div>
  </div>
</div>

<div id="toast"></div>

<script>
var TOKEN = localStorage.getItem('swu_token');
var USERNAME = localStorage.getItem('swu_user');
var currentMac = null;
var currentTab = 'login';
var segVals = {};  // segment field -> current value
var resetToken = new URLSearchParams(location.search).get('token');

// ── Startup ──────────────────────────────────────────────────────────────────
if (resetToken) {
  showAuth('login');
  showResetForm();
} else if (TOKEN) {
  api('GET', '/api/me').then(function(r) {
    if (r.ok) showDevices();
    else { localStorage.removeItem('swu_token'); showAuth('login'); }
  });
} else {
  showAuth('register');
}

// ── Screen navigation ────────────────────────────────────────────────────────
function showAuth(tab) {
  document.querySelectorAll('.screen').forEach(function(s){s.classList.remove('active')});
  document.getElementById('screen-auth').classList.add('active');
  showAuthView();
  if (tab) showTab(tab);
}
function showDevices() {
  document.querySelectorAll('.screen').forEach(function(s){s.classList.remove('active')});
  document.getElementById('screen-devices').classList.add('active');
  loadDevices();
}
function showSettings(dev) {
  currentMac = dev.mac;
  document.querySelectorAll('.screen').forEach(function(s){s.classList.remove('active')});
  document.getElementById('screen-settings').classList.add('active');
  document.getElementById('set-name').textContent = dev.name || 'Device';
  document.getElementById('set-devid').textContent = 'Device ID: ' + (dev.mac ? dev.mac.slice(-4).toUpperCase() : '');
  var ls = document.getElementById('last-seen-row');
  ls.textContent = dev.last_seen ? 'Last seen: ' + fmtTime(dev.last_seen) : 'Never connected';

  // populate fields
  setCheck('cfg-intro-en', dev.intro_en !== 0);
  setCheck('cfg-sound',    dev.sound    !== 0);
  setCheck('cfg-stream',   dev.stream   !== 0);
  setSeg('intro-style', dev.intro_style != null ? dev.intro_style : 2);
  setSeg('bright',      dev.bright      != null ? dev.bright      : 2);
  setSeg('sleep',       dev.sleep       != null ? dev.sleep       : 2);
  setSeg('players',     dev.players     != null ? dev.players     : 1);
  document.getElementById('cfg-p1-bg').value  = '#' + (dev.p1_bg  || '0f3b7a');
  document.getElementById('cfg-p1-txt').value = '#' + (dev.p1_txt || '4db3ff');
  document.getElementById('cfg-p2-bg').value  = '#' + (dev.p2_bg  || '7a1212');
  document.getElementById('cfg-p2-txt').value = '#' + (dev.p2_txt || 'ff4d3d');
  document.getElementById('cfg-name').value   = dev.name || '';
}

// ── Auth ──────────────────────────────────────────────────────────────────────
function showTab(tab) {
  currentTab = tab;
  var isReg = tab === 'register';
  document.getElementById('tab-login').classList.toggle('active', tab === 'login');
  document.getElementById('tab-register').classList.toggle('active', isReg);
  document.getElementById('auth-btn').textContent = isReg ? 'Create account' : 'Sign in';
  document.getElementById('auth-err').classList.remove('show');
  document.getElementById('auth-pass').setAttribute('autocomplete', isReg ? 'new-password' : 'current-password');
  document.getElementById('reg-confirm-wrap').style.display = isReg ? '' : 'none';
  document.getElementById('reg-email-wrap').style.display    = isReg ? '' : 'none';
  if (!isReg) { document.getElementById('auth-pass2').value = ''; document.getElementById('auth-email').value = ''; }
}
function submitAuth(e) {
  e.preventDefault();
  var user = document.getElementById('auth-user').value.trim();
  var pass = document.getElementById('auth-pass').value;
  var isReg = currentTab === 'register';
  var err = document.getElementById('auth-err');

  if (isReg) {
    var pass2 = document.getElementById('auth-pass2').value;
    if (pass !== pass2) {
      err.textContent = 'Passwords do not match';
      err.classList.add('show');
      return;
    }
  }

  var endpoint = isReg ? '/api/register' : '/api/login';
  var body = {username: user, password: pass};
  if (isReg) {
    var email = document.getElementById('auth-email').value.trim();
    if (email) body.email = email;
  }

  var btn = document.getElementById('auth-btn');
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span>';
  api('POST', endpoint, body).then(function(r) {
    btn.disabled = false;
    btn.textContent = isReg ? 'Create account' : 'Sign in';
    if (r.ok) {
      TOKEN = r.data.token;
      USERNAME = r.data.username;
      localStorage.setItem('swu_token', TOKEN);
      localStorage.setItem('swu_user', USERNAME);
      showDevices();
    } else {
      err.textContent = r.data.detail || 'Error';
      err.classList.add('show');
    }
  });
}
function logout() {
  TOKEN = null; USERNAME = null;
  localStorage.removeItem('swu_token'); localStorage.removeItem('swu_user');
  showAuth('login');
}

// ── Forgot / Reset ────────────────────────────────────────────────────────────
function showAuthView() {
  document.getElementById('auth-tabs').style.display = '';
  document.getElementById('auth-form').style.display = '';
  document.getElementById('forgot-form').style.display = 'none';
  document.getElementById('reset-form').style.display = 'none';
}
function showForgot() {
  document.getElementById('auth-tabs').style.display = 'none';
  document.getElementById('auth-form').style.display = 'none';
  document.getElementById('forgot-form').style.display = '';
  document.getElementById('reset-form').style.display = 'none';
  document.getElementById('forgot-email').focus();
}
function showResetForm() {
  document.getElementById('auth-tabs').style.display = 'none';
  document.getElementById('auth-form').style.display = 'none';
  document.getElementById('forgot-form').style.display = 'none';
  document.getElementById('reset-form').style.display = '';
}
function submitForgot() {
  var email = document.getElementById('forgot-email').value.trim();
  var err = document.getElementById('forgot-err');
  var ok  = document.getElementById('forgot-ok');
  err.classList.remove('show'); ok.style.display = 'none';
  if (!email) { err.textContent = 'Enter your email address'; err.classList.add('show'); return; }
  var btn = document.getElementById('forgot-btn');
  btn.disabled = true; btn.innerHTML = '<span class="spinner"></span>';
  api('POST', '/api/forgot-password', {email: email}).then(function(r) {
    btn.disabled = false; btn.textContent = 'Send reset link';
    if (r.ok) {
      ok.style.display = 'block';
      document.getElementById('forgot-email').value = '';
    } else {
      err.textContent = r.data.detail || 'Error sending email';
      err.classList.add('show');
    }
  });
}
function submitReset() {
  var pass  = document.getElementById('reset-pass').value;
  var pass2 = document.getElementById('reset-pass2').value;
  var err   = document.getElementById('reset-err');
  err.classList.remove('show');
  if (pass !== pass2) { err.textContent = 'Passwords do not match'; err.classList.add('show'); return; }
  if (pass.length < 6) { err.textContent = 'Password must be at least 6 characters'; err.classList.add('show'); return; }
  var btn = document.getElementById('reset-btn');
  btn.disabled = true; btn.innerHTML = '<span class="spinner"></span>';
  api('POST', '/api/reset-password', {token: resetToken, password: pass}).then(function(r) {
    btn.disabled = false; btn.textContent = 'Set new password';
    if (r.ok) {
      // strip token from URL, go to login with a success toast
      history.replaceState(null, '', location.pathname);
      resetToken = null;
      showAuthView();
      showTab('login');
      toast('Password updated — sign in with your new password');
    } else {
      err.textContent = r.data.detail || 'Error';
      err.classList.add('show');
    }
  });
}

// ── Device list ───────────────────────────────────────────────────────────────
function loadDevices() {
  var el = document.getElementById('device-list');
  el.innerHTML = '<div style="color:var(--muted);text-align:center;padding:40px 0">Loading...</div>';
  api('GET', '/api/devices').then(function(r) {
    if (!r.ok) { el.innerHTML = '<div style="color:var(--accent2);text-align:center;padding:20px">Error loading devices</div>'; return; }
    var devs = r.data;
    if (!devs.length) {
      el.innerHTML = '<div style="color:var(--muted);text-align:center;padding:40px 0">No devices yet.<br><br>Click <b>+ Claim</b> to link your counter.</div>';
      return;
    }
    el.innerHTML = '';
    devs.forEach(function(dev) {
      var card = document.createElement('div');
      card.className = 'device-card';
      card.innerHTML = '<div class="dev-icon">🎮</div>'
        + '<div class="dev-info"><div class="dev-name">' + esc(dev.name) + '</div>'
        + '<div class="dev-meta">' + (dev.last_seen ? 'Last seen ' + fmtTime(dev.last_seen) : 'Never connected') + '</div></div>'
        + '<div class="dev-id-badge">' + esc(dev.device_id) + '</div>';
      card.onclick = function(){ showSettings(dev); };
      el.appendChild(card);
    });
  });
}

// ── Claim modal ───────────────────────────────────────────────────────────────
function showClaim() {
  document.getElementById('claim-id').value = '';
  document.getElementById('claim-name').value = '';
  document.getElementById('claim-err').classList.remove('show');
  document.getElementById('claim-modal').classList.add('open');
  document.getElementById('claim-id').focus();
}
function closeClaim() { document.getElementById('claim-modal').classList.remove('open'); }
function submitClaim() {
  var id = document.getElementById('claim-id').value.trim();
  var name = document.getElementById('claim-name').value.trim() || 'My Counter';
  var err = document.getElementById('claim-err');
  api('POST', '/api/devices/claim', {device_id: id, name: name}).then(function(r) {
    if (r.ok) {
      closeClaim();
      toast('Device claimed!');
      showDevices();
    } else {
      err.textContent = r.data.detail || 'Error';
      err.classList.add('show');
    }
  });
}

// ── Settings ──────────────────────────────────────────────────────────────────
function saveCfg() {
  if (!currentMac) return;
  var payload = {
    intro_en:    getCheck('cfg-intro-en') ? 1 : 0,
    intro_style: segVals['intro-style'] || 2,
    sound:       getCheck('cfg-sound')   ? 1 : 0,
    stream:      getCheck('cfg-stream')  ? 1 : 0,
    bright:      segVals['bright']  != null ? segVals['bright']  : 2,
    sleep:       segVals['sleep']   != null ? segVals['sleep']   : 2,
    players:     segVals['players'] != null ? segVals['players'] : 1,
    p1_bg:       document.getElementById('cfg-p1-bg').value.replace('#',''),
    p1_txt:      document.getElementById('cfg-p1-txt').value.replace('#',''),
    p2_bg:       document.getElementById('cfg-p2-bg').value.replace('#',''),
    p2_txt:      document.getElementById('cfg-p2-txt').value.replace('#',''),
  };
  api('PUT', '/api/devices/' + currentMac + '/config', payload).then(function(r) {
    if (r.ok) toast('Saved'); else toast(r.data.detail || 'Error saving', true);
  });
}
function saveName() {
  if (!currentMac) return;
  var name = document.getElementById('cfg-name').value.trim();
  if (!name) { toast('Enter a name', true); return; }
  api('PUT', '/api/devices/' + currentMac + '/config', {name: name}).then(function(r) {
    if (r.ok) {
      document.getElementById('set-name').textContent = name;
      toast('Name saved');
    } else toast(r.data.detail || 'Error', true);
  });
}
function confirmUnclaim() {
  if (!confirm('Unclaim this device? It will no longer receive your settings.')) return;
  api('DELETE', '/api/devices/' + currentMac).then(function(r) {
    if (r.ok) { toast('Device unclaimed'); showDevices(); }
    else toast(r.data.detail || 'Error', true);
  });
}

// ── Helpers ───────────────────────────────────────────────────────────────────
function selectSeg(btn, field) {
  var parent = btn.closest('.segment');
  parent.querySelectorAll('.seg-btn').forEach(function(b){ b.classList.remove('active'); });
  btn.classList.add('active');
  segVals[field] = parseInt(btn.dataset.val, 10);
  saveCfg();
}
function setSeg(field, val) {
  segVals[field] = val;
  document.querySelectorAll('.seg-btn[data-val]').forEach(function(b) {
    var container = b.closest('.segment');
    if (!container) return;
    // find which field this segment belongs to by checking surrounding label
    var label = container.closest('.form-group');
    if (!label) return;
    // determine field by checking which seg group: use onclick attribute
    var onclick = b.getAttribute('onclick');
    if (onclick && onclick.includes("'" + field + "'")) {
      b.classList.toggle('active', parseInt(b.dataset.val,10) === val);
    }
  });
}
function setCheck(id, val) { document.getElementById(id).checked = !!val; }
function getCheck(id) { return document.getElementById(id).checked; }
function esc(s) { return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }
function fmtTime(iso) {
  if (!iso) return 'never';
  var d = new Date(iso + 'Z'), now = new Date(), diff = (now - d) / 1000;
  if (diff < 60) return 'just now';
  if (diff < 3600) return Math.floor(diff/60) + 'm ago';
  if (diff < 86400) return Math.floor(diff/3600) + 'h ago';
  return Math.floor(diff/86400) + 'd ago';
}
var _toastTimer;
function toast(msg, err) {
  var el = document.getElementById('toast');
  el.textContent = msg;
  el.className = 'show' + (err ? ' err' : '');
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(function(){ el.className = ''; }, 2500);
}
function api(method, path, body) {
  var opts = { method: method, headers: {'Content-Type':'application/json'} };
  if (TOKEN) opts.headers['Authorization'] = 'Bearer ' + TOKEN;
  if (body) opts.body = JSON.stringify(body);
  return fetch(path, opts).then(function(r) {
    return r.json().then(function(data){ return {ok: r.ok, data: data}; }).catch(function(){ return {ok: r.ok, data: {}}; });
  }).catch(function(){ return {ok: false, data: {detail: 'Network error'}}; });
}

// Close claim modal on backdrop click
document.getElementById('claim-modal').addEventListener('click', function(e){
  if (e.target === this) closeClaim();
});

// Intro enable toggle — hide/show style selector
document.getElementById('cfg-intro-en').addEventListener('change', function(){
  document.getElementById('intro-style-wrap').style.opacity = this.checked ? '1' : '0.4';
});
</script>
</body></html>"""

@app.get("/", response_class=HTMLResponse)
def index():
    return _HTML
