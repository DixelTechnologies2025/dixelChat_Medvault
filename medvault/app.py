import csv
import io
import os
import re
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta
from functools import wraps

import boto3
import psycopg2
import psycopg2.extras
from botocore.config import Config
from dotenv import load_dotenv
from flask import (Flask, g, render_template, request, redirect, url_for,
                   session, flash, abort, Response)
from flask import (Flask, g, render_template, request, redirect, url_for,
                   session, flash, abort)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.serving import WSGIRequestHandler
from werkzeug.security import generate_password_hash, check_password_hash

import sso

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

IS_PROD = bool(os.environ.get("RENDER"))
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
LOCAL_MODE = not DATABASE_URL
if LOCAL_MODE and IS_PROD:
    raise RuntimeError("DATABASE_URL must be set in production.")
S3_ENDPOINT = os.environ.get("AWS_ENDPOINT_URL_S3")
if not LOCAL_MODE and not S3_ENDPOINT:
    raise RuntimeError("AWS_ENDPOINT_URL_S3 must be set when using PostgreSQL storage.")
S3_BUCKET = os.environ.get("S3_BUCKET", "medvault-files")
DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
LOCAL_DB_PATH = os.environ.get("MEDVAULT_DB_PATH", os.path.join(DATA_DIR, "medvault.db"))
LOCAL_STORAGE_PATH = os.environ.get("MEDVAULT_STORAGE_PATH", os.path.join(DATA_DIR, "files"))

ALLOWED = {"csv", "xls", "xlsx", "pdf", "doc", "docx", "ppt", "pptx",
           "png", "jpg", "jpeg", "webp", "heic"}
MIME_TYPES = {
    "csv": {"text/csv", "application/csv", "application/vnd.ms-excel"},
    "xls": {"application/vnd.ms-excel"},
    "xlsx": {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
    "pdf": {"application/pdf"},
    "doc": {"application/msword"},
    "docx": {"application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
    "ppt": {"application/vnd.ms-powerpoint"},
    "pptx": {"application/vnd.openxmlformats-officedocument.presentationml.presentation"},
    "png": {"image/png"},
    "jpg": {"image/jpeg"},
    "jpeg": {"image/jpeg"},
    "webp": {"image/webp"},
    "heic": {"image/heic", "image/heif"},
}
CATEGORIES = {
    "prescription": ("pill", "Prescription"),
    "lab": ("clip", "Lab Report"),
    "scan": ("layers", "Scan"),
    "xray": ("image", "X-Ray"),
    "other": ("file", "Other"),
}


def redact_request_target(target):
    if target.startswith("/sso?"):
        return "/sso?<redacted>"
    return re.sub(r"^(/s/)[^/?]+", r"\1[redacted]", target)


class RedactingRequestHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        original_path = self.path
        self.path = redact_request_target(original_path)
        try:
            super().log_request(code, size)
        finally:
            self.path = original_path


app = Flask(__name__)
# Runs behind the Dixel chat server, which serves MedVault under /medvault
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.config["MAX_CONTENT_LENGTH"] = 30 * 1024 * 1024  # 30 MB per upload
app.secret_key = os.environ.get("SECRET_KEY") or (
    secrets.token_hex(32) if not IS_PROD else (_ for _ in ()).throw(RuntimeError("SECRET_KEY not set")))
app.config.update(
    SESSION_COOKIE_NAME="medvault_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="None" if IS_PROD else "Lax",
    SESSION_COOKIE_SECURE=IS_PROD or os.environ.get("COOKIE_SECURE", "").lower() in ("1", "true"),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
)


@app.after_request
def allow_chat_iframe(response):
    response.headers.pop("X-Frame-Options", None)
    response.headers["Content-Security-Policy"] = (
        "frame-ancestors 'self' https://dixelchat-medvault.onrender.com;"
    )
    return response
csrf = CSRFProtect(app)
limiter = Limiter(get_remote_address, app=app, default_limits=[], storage_uri="memory://")

class LocalFileBody:
    def __init__(self, path):
        self.path = path

    def iter_chunks(self, chunk_size=65536):
        with open(self.path, "rb") as file:
            while chunk := file.read(chunk_size):
                yield chunk


class LocalObjectStorage:
    def __init__(self, root):
        self.root = os.path.realpath(root)
        os.makedirs(self.root, exist_ok=True)

    def _path(self, key):
        parts = str(key).replace("\\", "/").split("/")
        if not parts or any(part in {"", ".", ".."} for part in parts):
            raise ValueError("Invalid local storage key.")
        path = os.path.realpath(os.path.join(self.root, *parts))
        if os.path.commonpath((self.root, path)) != self.root:
            raise ValueError("Invalid local storage key.")
        return path

    def put_object(self, Bucket, Key, Body, ContentType=None):
        path = self._path(Key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as file:
            file.write(Body)

    def get_object(self, Bucket, Key):
        path = self._path(Key)
        return {"Body": LocalFileBody(path), "ContentLength": os.path.getsize(path)}


if LOCAL_MODE:
    s3 = LocalObjectStorage(LOCAL_STORAGE_PATH)
else:
    s3 = boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        region_name=os.environ.get("AWS_REGION", "ap-southeast-1"),
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )  # access key + secret are read from AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY


def signed_url(key, seconds=300):
    return s3.generate_presigned_url("get_object", Params={"Bucket": S3_BUCKET, "Key": key}, ExpiresIn=seconds)


def extract_file_content(data, ext):
    """Extract text from supported document formats before the normal save flow."""
    stream = io.BytesIO(data)
    if ext == "csv":
        rows = csv.reader(io.StringIO(data.decode("utf-8-sig", errors="replace")))
        return "\n".join("\t".join(row) for row in rows)
    if ext in {"xls", "xlsx"}:
        if ext == "xls":
            import xlrd
            book = xlrd.open_workbook(file_contents=data)
            sheets = (book.sheet_by_index(i) for i in range(book.nsheets))
            return "\n".join("\t".join(str(v) for v in row) for sheet in sheets
                             for row in sheet.get_rows())
        import openpyxl
        book = openpyxl.load_workbook(stream, read_only=True, data_only=True)
        return "\n".join("\t".join("" if v is None else str(v) for v in row)
                         for sheet in book.worksheets for row in sheet.iter_rows(values_only=True))
    if ext == "pdf":
        from pypdf import PdfReader
        return "\n".join(page.extract_text() or "" for page in PdfReader(stream).pages)
    if ext == "docx":
        from docx import Document
        document = Document(stream)
        parts = [p.text for p in document.paragraphs]
        parts.extend(cell.text for table in document.tables for row in table.rows for cell in row.cells)
        return "\n".join(parts)
    if ext == "pptx":
        from pptx import Presentation
        presentation = Presentation(stream)
        return "\n".join(shape.text for slide in presentation.slides
                         for shape in slide.shapes if hasattr(shape, "text"))
    if ext in {"doc", "ppt"}:
        import olefile
        ole = olefile.OleFileIO(stream)
        chunks = []
        for name in ole.listdir(streams=True, storages=False):
            raw = ole.openstream(name).read()
            if any(32 <= c < 127 for c in raw):
                chunks.append(raw.decode("utf-16le", errors="ignore"))
                chunks.append(raw.decode("latin-1", errors="ignore"))
        return "\n".join(chunks)
    return ""



def valid_upload(f, ext):
    mime = (f.mimetype or "").lower().split(";", 1)[0].strip()
    return ext in ALLOWED and (not mime or mime == "application/octet-stream" or
                               mime in MIME_TYPES.get(ext, set()))


# ---------- Database (PostgreSQL) ----------
class DB:
    """Tiny wrapper so queries can keep using ? placeholders."""
    def __init__(self):
        if LOCAL_MODE:
            os.makedirs(os.path.dirname(os.path.abspath(LOCAL_DB_PATH)), exist_ok=True)
            self.conn = sqlite3.connect(LOCAL_DB_PATH, timeout=30)
            self.conn.row_factory = lambda cursor, row: {
                column[0]: row[index] for index, column in enumerate(cursor.description)
            }
            self.conn.execute("PRAGMA busy_timeout = 30000")
        else:
            self.conn = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)

    def execute(self, sql, args=()):
        cur = self.conn.cursor()
        cur.execute(sql if LOCAL_MODE else sql.replace("?", "%s"), args)
        return cur

    def commit(self):
        self.conn.commit()


def db():
    if "db" not in g:
        g.db = DB()
    return g.db


@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d:
        d.conn.close()


def init_db():
    d = DB()
    if LOCAL_MODE:
        for statement in (
            """CREATE TABLE IF NOT EXISTS patients(
              id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, phone TEXT UNIQUE,
              pw TEXT, chat_email TEXT UNIQUE)""",
            """CREATE TABLE IF NOT EXISTS records(
              id INTEGER PRIMARY KEY AUTOINCREMENT, patient_id INTEGER, category TEXT,
              title TEXT, hospital TEXT, rec_date TEXT, stored TEXT, orig TEXT,
              created TEXT, deleted_at TEXT)""",
            """CREATE TABLE IF NOT EXISTS shares(
              id INTEGER PRIMARY KEY AUTOINCREMENT, patient_id INTEGER, token TEXT UNIQUE,
              label TEXT, expires TEXT, revoked INTEGER DEFAULT 0, created TEXT)""",
            """CREATE TABLE IF NOT EXISTS audit(
              id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, patient_id INTEGER,
              action TEXT, detail TEXT, ip TEXT)""",
        ):
            d.execute(statement)
    else:
        d.execute("""
        CREATE TABLE IF NOT EXISTS patients(
          id SERIAL PRIMARY KEY, name TEXT, phone TEXT UNIQUE, pw TEXT);
        ALTER TABLE patients ADD COLUMN IF NOT EXISTS chat_email TEXT UNIQUE;
        CREATE TABLE IF NOT EXISTS records(
          id SERIAL PRIMARY KEY, patient_id INTEGER, category TEXT, title TEXT,
          hospital TEXT, rec_date TEXT, stored TEXT, orig TEXT, created TEXT, deleted_at TEXT);
        CREATE TABLE IF NOT EXISTS shares(
          id SERIAL PRIMARY KEY, patient_id INTEGER, token TEXT UNIQUE,
          label TEXT, expires TEXT, revoked INTEGER DEFAULT 0, created TEXT);
        CREATE TABLE IF NOT EXISTS audit(
          id SERIAL PRIMARY KEY, at TEXT, patient_id INTEGER, action TEXT, detail TEXT, ip TEXT);
        """)
    d.commit(); d.conn.close()


def audit(pid, action, detail=""):
    db().execute("INSERT INTO audit(at,patient_id,action,detail,ip) VALUES(?,?,?,?,?)",
                 (datetime.now().isoformat(), pid, action, detail, request.remote_addr))


def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if "pid" not in session:
            return redirect(request.script_root + "/")  # chat server signs the user in
        return f(*a, **k)
    return w


def me():
    return db().execute("SELECT * FROM patients WHERE id=?", (session["pid"],)).fetchone()


# ---------- Auth ----------
@app.route("/")
def home():
    return redirect(url_for("dashboard" if "pid" in session else "login"))


@app.route("/sso")
@limiter.limit("30 per minute")
def sso_login():
    """Sign in with the chat account. The chat server signs the token; no separate MedVault login."""
    secret = os.environ.get("MEDVAULT_SSO_SECRET", "")
    who = sso.verify(request.args.get("t", ""), secret) if secret else None
    if not who:
        return redirect(request.script_root + "/")
    d = db()
    p = d.execute("SELECT id FROM patients WHERE chat_email=?", (who["email"],)).fetchone()
    if p:
        pid = p["id"]
    else:
        pid = d.execute("INSERT INTO patients(name,chat_email) VALUES(?,?) RETURNING id",
                        (who["name"], who["email"])).fetchone()["id"]
        audit(pid, "register", "via chat account")
    session.clear(); session.permanent = True; session["pid"] = pid
    audit(pid, "login", "via chat account"); d.commit()
    return redirect(url_for("dashboard"))


@app.route("/register", methods=["GET", "POST"])
@limiter.limit("10 per hour", methods=["POST"])
def register():
    return redirect(request.script_root + "/")
    if request.method == "POST":
        name = request.form["name"].strip()
        phone = "".join(ch for ch in request.form["phone"] if ch.isdigit())
        pw = request.form.get("password", "")
        if not name or len(phone) < 10:
            flash("Please enter your name and a valid 10-digit phone number.", "err")
        elif len(pw) < 8:
            flash("Password must be at least 8 characters.", "err")
        elif db().execute("SELECT 1 FROM patients WHERE phone=?", (phone,)).fetchone():
            flash("This phone number is already registered. Please sign in.", "err")
        else:
            cur = db().execute("INSERT INTO patients(name,phone,pw) VALUES(?,?,?) RETURNING id",
                               (name, phone, generate_password_hash(pw)))
            pid = cur.fetchone()["id"]
            audit(pid, "register")
            db().commit()
            session.clear()
            flash("Account created successfully. Please sign in.", "ok")
            return redirect(url_for("login"))
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per minute", methods=["POST"])
def login():
    return redirect(request.script_root + "/")
    if request.method == "POST":
        phone = "".join(ch for ch in request.form["phone"] if ch.isdigit())
        p = db().execute("SELECT * FROM patients WHERE phone=?", (phone,)).fetchone()
        if p and p["pw"] and check_password_hash(p["pw"], request.form.get("password", "")):
            session.clear(); session.permanent = True; session["pid"] = p["id"]
            audit(p["id"], "login"); db().commit()
            return redirect(url_for("dashboard"))
        flash("Invalid phone number or password.", "err")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("closed"))


# ---------- Patient area (private) ----------
@app.route("/dashboard")
@login_required
def dashboard():
    cat = request.args.get("cat", "")
    q = "SELECT * FROM records WHERE patient_id=? AND deleted_at IS NULL"
    args = [session["pid"]]
    if cat in CATEGORIES:
        q += " AND category=?"; args.append(cat)
    rows = db().execute(q + " ORDER BY rec_date DESC, id DESC", args).fetchall()
    total = db().execute("SELECT COUNT(*) AS n FROM records WHERE patient_id=? AND deleted_at IS NULL",
                         (session["pid"],)).fetchone()["n"]
    active = db().execute("SELECT COUNT(*) AS n FROM shares WHERE patient_id=? AND revoked=0 AND expires>?",
                          (session["pid"], datetime.now().isoformat())).fetchone()["n"]
    return render_template("dashboard.html", p=me(), rows=rows, cats=CATEGORIES, cat=cat, total=total, active=active)


@app.route("/upload", methods=["GET", "POST"])
@login_required
def upload():
    if request.method == "POST":
        files = [f for f in request.files.getlist("files") if f and f.filename]
        category = request.form.get("category", "other")
        if category not in CATEGORIES or not files:
            flash("Please choose a type and at least one file.", "err")
            return redirect(url_for("upload"))
        n = 0
        for f in files:
            ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
            if not valid_upload(f, ext):
                flash(f"'{f.filename}' skipped. This file type is not supported.", "err")
                continue
            data = f.read()
            try:
                extract_file_content(data, ext)
            except Exception:
                flash(f"'{f.filename}' skipped. The file could not be parsed.", "err")
                continue
            stored = uuid.uuid4().hex + "." + ext
            s3.put_object(Bucket=S3_BUCKET, Key=f"{session['pid']}/{stored}", Body=data,
                          ContentType=f.mimetype or "application/octet-stream")
            title = request.form.get("title", "").strip() or CATEGORIES[category][1]
            db().execute(
                "INSERT INTO records(patient_id,category,title,hospital,rec_date,stored,orig,created) VALUES(?,?,?,?,?,?,?,?)",
                (session["pid"], category, title, request.form.get("hospital", "").strip(),
                 request.form.get("rec_date") or datetime.now().strftime("%Y-%m-%d"),
                 stored, f.filename, datetime.now().isoformat()))
            audit(session["pid"], "upload", stored)
            n += 1
        db().commit()
        if n:
            flash(f"{n} file(s) saved successfully.", "ok")
            return redirect(url_for("dashboard"))
    return render_template("upload.html", cats=CATEGORIES, today=datetime.now().strftime("%Y-%m-%d"))


def open_record(r, who):
    audit(r["patient_id"], "view", f"record {r['id']} by {who}")
    db().commit()
    obj = s3.get_object(Bucket=S3_BUCKET, Key=f"{r['patient_id']}/{r['stored']}")
    ext = r["stored"].rsplit(".", 1)[-1].lower()
    inline = ext in {"pdf", "png", "jpg", "jpeg", "webp"}
    ctype = next(iter(MIME_TYPES[ext])) if inline else "application/octet-stream"
    name = re.sub(r"[^A-Za-z0-9._-]", "_", r["orig"] or r["stored"])
    return Response(
        obj["Body"].iter_chunks(chunk_size=65536),
        mimetype=ctype,
        headers={
            "Content-Length": str(obj["ContentLength"]),
            "Content-Disposition": f'{"inline" if inline else "attachment"}; filename="{name}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@app.route("/file/<int:rid>")
@login_required
def my_file(rid):
    r = db().execute("SELECT * FROM records WHERE id=? AND patient_id=? AND deleted_at IS NULL",
                     (rid, session["pid"])).fetchone()
    if not r:
        abort(404)
    return open_record(r, "patient")


@app.route("/delete/<int:rid>", methods=["POST"])
@login_required
def delete(rid):
    # Soft delete: the file stays in the bucket so it can be recovered.
    r = db().execute("SELECT * FROM records WHERE id=? AND patient_id=? AND deleted_at IS NULL",
                     (rid, session["pid"])).fetchone()
    if r:
        db().execute("UPDATE records SET deleted_at=? WHERE id=?", (datetime.now().isoformat(), rid))
        audit(session["pid"], "delete", f"record {rid}")
        db().commit()
        flash("Record deleted.", "ok")
    return redirect(url_for("dashboard"))


# ---------- Sharing with doctor ----------
@app.route("/share", methods=["GET", "POST"])
@login_required
def share():
    if request.method == "POST":
        days = min(max(int(request.form.get("days", 7)), 1), 30)
        token = secrets.token_urlsafe(16)
        exp = (datetime.now() + timedelta(days=days)).isoformat()
        db().execute("INSERT INTO shares(patient_id,token,label,expires,created) VALUES(?,?,?,?,?)",
                     (session["pid"], token, request.form.get("label", "").strip() or "Doctor",
                      exp, datetime.now().isoformat()))
        audit(session["pid"], "share_create", f"{days} days")
        db().commit()
        flash("Link created. You can now send it to your doctor.", "ok")
        return redirect(url_for("share"))
    rows = db().execute("SELECT * FROM shares WHERE patient_id=? ORDER BY id DESC", (session["pid"],)).fetchall()
    out = []
    for s in rows:
        expired = datetime.fromisoformat(s["expires"]) < datetime.now()
        out.append(dict(s, expired=expired, active=not expired and not s["revoked"],
                        url=url_for("doctor_view", token=s["token"], _external=True)))
    return render_template("share.html", shares=out)


@app.route("/share/stop/<int:sid>", methods=["POST"])
@login_required
def stop_share(sid):
    db().execute("UPDATE shares SET revoked=1 WHERE id=? AND patient_id=?", (sid, session["pid"]))
    audit(session["pid"], "share_stop", str(sid))
    db().commit()
    flash("Access stopped. Doctor cannot open this link now.", "ok")
    return redirect(url_for("share"))


def valid_share(token):
    s = db().execute("SELECT * FROM shares WHERE token=?", (token,)).fetchone()
    if not s or s["revoked"] or datetime.fromisoformat(s["expires"]) < datetime.now():
        return None
    return s


# ---------- Doctor area (read-only) ----------
@app.route("/s/<token>")
@limiter.limit("60 per minute")
def doctor_view(token):
    s = valid_share(token)
    if not s:
        return render_template("expired.html"), 410
    p = db().execute("SELECT * FROM patients WHERE id=?", (s["patient_id"],)).fetchone()
    cat = request.args.get("cat", "")
    q, args = "SELECT * FROM records WHERE patient_id=? AND deleted_at IS NULL", [s["patient_id"]]
    if cat in CATEGORIES:
        q += " AND category=?"; args.append(cat)
    rows = db().execute(q + " ORDER BY rec_date DESC, id DESC", args).fetchall()
    return render_template("doctor.html", p=p, rows=rows, cats=CATEGORIES, cat=cat, token=token, s=s)


@app.route("/s/<token>/file/<int:rid>")
@limiter.limit("60 per minute")
def doctor_file(token, rid):
    s = valid_share(token)
    if not s:
        abort(410)
    r = db().execute("SELECT * FROM records WHERE id=? AND patient_id=? AND deleted_at IS NULL",
                     (rid, s["patient_id"])).fetchone()
    if not r:
        abort(404)
    return open_record(r, f"doctor link {s['id']}")


@app.route("/s/<token>/status")
def doctor_status(token):
    return {"active": bool(valid_share(token))}


@app.route("/closed")
def closed():
    return render_template("closed.html")


@app.errorhandler(410)
def gone(_):
    return render_template("expired.html"), 410


@app.template_filter("pretty")
def pretty(d):
    try: return datetime.strptime(d, "%Y-%m-%d").strftime("%d %b %Y")
    except Exception: return d


init_db()

if __name__ == "__main__":
    if LOCAL_MODE:
        app.logger.warning("Using local SQLite and filesystem storage (development only).")
    app.run(host="127.0.0.1", port=5000, debug=False, request_handler=RedactingRequestHandler)
