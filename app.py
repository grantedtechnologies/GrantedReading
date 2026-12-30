import base64
import html
import io
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from flask import Flask, abort, g, jsonify, redirect, render_template, request, send_file, session
from flask_login import LoginManager, UserMixin, current_user, login_required, login_user, logout_user
from itsdangerous import URLSafeTimedSerializer
from redis.exceptions import RedisError
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash
from user_agents import parse as parse_user_agent
import requests
import stripe
from requests.exceptions import Timeout as RequestsTimeout

import llm
import llm_pipeline
import billing
import blobStorage
import cache
import db
import events
import file
import adjust_client
import image_gen
import places
from reading_client import ReadingLevelError

# E2E sets GRANTED_ENV_FILE=.env.test so the child process does not pick up
# conflicting values from a local .env (e.g. RUNPOD_WEBHOOK_SECRET / Redis).
# Re-apply after imports: llm.py / blobStorage.py call load_dotenv(override=True).
_granted_env = (os.getenv("GRANTED_ENV_FILE") or "").strip()
if _granted_env:
    load_dotenv(_granted_env, override=True)
else:
    load_dotenv()

from ai_fixtures import assert_mock_ai_safe_to_start, verify_runpod_signature

if _granted_env:
    load_dotenv(_granted_env, override=True)
    # Drop cached Redis client so it reconnects with the E2E URL.
    try:
        from stateless.redis_client import reset_client

        reset_client()
    except Exception:
        pass

assert_mock_ai_safe_to_start()
llm.require_foundry_config()

# Gunicorn doesn't configure Python logging, so without this the pipeline's
# INFO lines (generate.*, image timing) are dropped.
# No-op when something (pytest, `python app.py`) already set up logging.
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
# The Azure SDK logs every Cosmos HTTP request/response at INFO; keep it quiet.
logging.getLogger("azure").setLevel(logging.WARNING)

CONFIRM_SALT = "email-confirm"
CONFIRM_MAX_AGE = 24 * 60 * 60
RESET_SALT = "password-reset"
RESET_MAX_AGE = 60 * 60
EMAIL_SEND_FAILED = (
    "We could not send the confirmation email. Your account is not verified yet, "
    "so you can try again."
)


def _env_text(name, default=""):
    return (os.getenv(name) or default).strip().strip("'\"")


MAILTRAP_SEND_URL = "https://send.api.mailtrap.io/api/send"
MAIL_SEND_TIMEOUT = 15


def _mail_sender():
    """From address Mailtrap will accept: a verified sending domain.

    A bare MAIL_DEFAULT_SENDER email becomes (display name, email).
    'Name <email>' is split the same way.
    """
    raw = (app.config.get("MAIL_DEFAULT_SENDER") or "").strip()
    match = re.fullmatch(r'"?([^"<]+?)"?\s*<([^>]+)>', raw)
    if match:
        return (match.group(1).strip(), match.group(2).strip())
    if raw:
        return ("Granted Reading", raw)
    return ("Granted Reading", "noreply@grantedreading.test")


def _send_mailtrap(subject, text, to_email, category="email_verification", html=None):
    """Send via Mailtrap's HTTPS API. Raises on network or API failure."""
    token = app.config.get("MAIL_PASSWORD") or ""
    if not token:
        raise RuntimeError("MAIL_PASSWORD is not set.")
    name, email = _mail_sender()
    payload = {
        "from": {"email": email, "name": name},
        "to": [{"email": to_email}],
        "subject": subject,
        "text": text,
        "category": category,
    }
    if html:
        payload["html"] = html
    response = requests.post(
        MAILTRAP_SEND_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            # Mailtrap edge protection can reject clients with no User-Agent.
            "User-Agent": "GrantedReading/1.0 (Mailtrap)",
        },
        json=payload,
        timeout=MAIL_SEND_TIMEOUT,
    )
    response.raise_for_status()
    return response


def _send_smtp(subject, text, to_email, category="email_verification", html=None):
    """Send through SMTP (Mailpit in tests). Raises on failure."""
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    del category  # Mailpit does not need Mailtrap categories.
    host = app.config.get("SMTP_HOST") or "localhost"
    port = int(app.config.get("SMTP_PORT") or 1025)
    name, email = _mail_sender()
    message = MIMEMultipart("alternative")
    message["Subject"] = subject
    message["From"] = f"{name} <{email}>"
    message["To"] = to_email
    message.attach(MIMEText(text or "", "plain", "utf-8"))
    if html:
        message.attach(MIMEText(html, "html", "utf-8"))
    with smtplib.SMTP(host, port, timeout=MAIL_SEND_TIMEOUT) as smtp:
        smtp.sendmail(email, [to_email], message.as_string())
    return True


def send_email(subject, text, to_email, category="email_verification", html=None):
    """Single email entry point. EMAIL_BACKEND=api (default) or smtp."""
    backend = (app.config.get("EMAIL_BACKEND") or "api").strip().lower()
    if backend == "smtp":
        return _send_smtp(subject, text, to_email, category=category, html=html)
    if backend != "api":
        raise RuntimeError(f"Unknown EMAIL_BACKEND: {backend}")
    return _send_mailtrap(subject, text, to_email, category=category, html=html)


app = Flask(__name__)
# SECRET_KEY signs the Flask session cookie and email verify / reset links.
_secret_key = (os.getenv("SECRET_KEY") or "").strip()
if not _secret_key:
    raise RuntimeError("SECRET_KEY must be set")
app.secret_key = _secret_key
# Sliding inactivity window: a permanent cookie whose expiry refreshes each request.
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(
    seconds=int(os.getenv("SESSION_IDLE_SECONDS") or "1800")
)
app.config["SESSION_REFRESH_EACH_REQUEST"] = True
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SECURE"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "login_page"
app.config["MAIL_PASSWORD"] = _env_text("MAIL_PASSWORD")
app.config["MAIL_DEFAULT_SENDER"] = _env_text(
    "MAIL_DEFAULT_SENDER",
    "Granted Reading <noreply@grantedreading.test>",
)
app.config["EMAIL_BACKEND"] = _env_text("EMAIL_BACKEND", "api") or "api"
app.config["SMTP_HOST"] = _env_text("SMTP_HOST", "localhost")
app.config["SMTP_PORT"] = _env_text("SMTP_PORT", "1025") or "1025"
APP_VERSION = _env_text("APP_VERSION", "dev")
# Railway (and similar) terminate TLS at the proxy. Without this, email links and
# Stripe return URLs become http://… and may use the wrong host.
if _env_text("RAILWAY_ENVIRONMENT") or _env_text("RAILWAY_PROJECT_ID") or _env_text("TRUST_PROXY"):
    from werkzeug.middleware.proxy_fix import ProxyFix

    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

from perf_audit import (
    PERF_AUDIT_ENABLED,
    ensure_tracemalloc_started,
    measure,
    sum_stage_cpu_ms,
    sum_stage_duration_ms,
)

ensure_tracemalloc_started()


def generate_confirmation_token(email):
    serializer = URLSafeTimedSerializer(app.secret_key)
    return serializer.dumps(email, salt=CONFIRM_SALT)


def confirm_token(token, max_age=CONFIRM_MAX_AGE):
    serializer = URLSafeTimedSerializer(app.secret_key)
    try:
        return serializer.loads(token, salt=CONFIRM_SALT, max_age=max_age)
    except Exception:
        return None


def generate_reset_token(email):
    serializer = URLSafeTimedSerializer(app.secret_key)
    return serializer.dumps(email, salt=RESET_SALT)


def read_reset_token(token, max_age=RESET_MAX_AGE):
    serializer = URLSafeTimedSerializer(app.secret_key)
    try:
        return serializer.loads(token, salt=RESET_SALT, max_age=max_age)
    except Exception:
        return None

OUTPUT_DIR = "worksheets"

def save_worksheet_pdf(pdf_bytes, title):
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    safe_title = re.sub(r"[^\w\s-]", "", title).strip().replace(" ", "_") or "worksheet"
    filename = f"{safe_title}_{int(time.time())}.pdf"
    path = os.path.join(OUTPUT_DIR, filename)
    with open(path, "wb") as f:
        f.write(pdf_bytes)
    return path


# A second click that arrives while the first save is still uploading waits
# this long for the first one to finish before giving up.
SAVE_WAIT_SECONDS = 20
FEEDBACK_MAX_CHARS = 5000
RATING_MIN, RATING_MAX = 1, 5
GENERATION_ID_PATTERN = re.compile(r"[0-9a-f]{32}")


def _json_error(exc, *, resource="foundry", status=500, log="Request failed"):
    app.logger.exception(log)
    return jsonify({"error": llm.user_error_message(exc, resource)}), status


def _normalize_image_base64(raw):
    """Accept raw base64 or a data:image/...;base64, URL from the upload UI."""
    value = str(raw or "").strip()
    if not value:
        return ""
    if value.startswith("data:"):
        match = re.match(r"data:image/[\w+.-]+;base64,(.+)", value, re.DOTALL | re.I)
        if not match:
            return ""
        value = match.group(1)
    # Reject obviously non-base64 payloads early (keeps request bodies sane).
    compact = re.sub(r"\s+", "", value)
    if len(compact) < 32 or not re.fullmatch(r"[A-Za-z0-9+/]+=*", compact):
        return ""
    return compact


def _phonics_value(raw):
    """The letter pattern actually used, or None when none was given."""
    pattern = llm_pipeline.parse_focus_phonics(raw)
    return pattern[:255] or None


def _level_number(value):
    raw = "" if value is None else str(value).strip().upper()
    if raw in ("K", "KINDERGARTEN"):
        return 0
    try:
        return int(float(raw))
    except ValueError:
        return None


def _measured_level(estimated_grade):
    return max(0, int(round(float(estimated_grade))))


def _optional_student_id(teacher_id, raw):
    if raw in (None, ""):
        return None
    try:
        student_id = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("Choose a valid student.") from exc
    if not db.student_belongs_to_teacher(teacher_id, student_id):
        raise ValueError("That student is not on your account.")
    return student_id


def _optional_vocab_list_id(teacher_id, raw):
    if raw in (None, ""):
        return None
    try:
        vocab_list_id = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("Choose a valid vocab list.") from exc
    if not db.vocab_list_belongs_to_teacher(teacher_id, vocab_list_id):
        raise ValueError("That vocab is not on your account.")
    return vocab_list_id


def _worksheet_vocab(sheet):
    name = (sheet.get("vocab_list_name") or "").strip()
    words = (sheet.get("vocab_words") or "").strip()
    typed = (sheet.get("focus_vocabulary") or "").strip()
    if typed in ("null", "None"):
        typed = ""
    if name and words:
        return f"{name} · {words}"
    if words:
        return words
    if name:
        return name
    return typed


def _pdf_filename(title):
    safe = re.sub(r"[^\w\s-]", "", title or "").strip().replace(" ", "_")
    return f"{safe or 'worksheet'}.pdf"


def _pdf_response(pdf_bytes, title, as_attachment):
    response = send_file(
        io.BytesIO(pdf_bytes),
        mimetype="application/pdf",
        as_attachment=as_attachment,
        download_name=_pdf_filename(title),
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _wait_for_saved_sheet(teacher_id, generation_id):
    deadline = time.monotonic() + SAVE_WAIT_SECONDS
    while time.monotonic() < deadline:
        sheet = db.find_worksheet_by_generation(teacher_id, generation_id)
        if sheet is not None:
            return sheet
        time.sleep(0.5)
    return None


def _pdf_from_version_content(content):
    data = json.loads(content) if isinstance(content, str) else (content or {})
    title = data.get("title") or "Worksheet"
    if data.get("blocks"):
        return file.generate_blocks_pdf(title, data["blocks"])
    model = {
        "title": title,
        "story": data.get("story") or "",
        "questions": data.get("questions") or {},
    }
    if not model["story"] and not model["questions"]:
        raise LookupError("empty content")
    return file.generate_worksheet_pdf(llm_pipeline.normalize_model_output(model))


def _load_version_pdf(teacher_id, sheet, pending_bytes=None):
    """Return PDF bytes for a saved version. Uploads missing blobs."""
    if pending_bytes is not None:
        pdf_bytes = pending_bytes
    else:
        pdf_bytes = None
        if sheet.get("pdfBlobKey"):
            try:
                return blobStorage.download_pdf(sheet["pdfBlobKey"])
            except Exception:
                pdf_bytes = None
        if pdf_bytes is None:
            pdf_bytes = _pdf_from_version_content(sheet.get("content"))
    key = blobStorage.worksheet_key(teacher_id, sheet["sheetid"], sheet["generationid"])
    try:
        blobStorage.upload_pdf(key, pdf_bytes)
        db.set_version_blob_keys(
            teacher_id,
            sheet["generationid"],
            key,
            title=sheet.get("title") or sheet.get("worksheet_title"),
        )
    except Exception:
        app.logger.exception("Could not store PDF for generation %s", sheet["generationid"])
    return pdf_bytes


def _save_generation(teacher_id, generation_id):
    """Return (sheet, pdf_bytes) for a persisted version and upload the blob.

    Versions are written on generate, edit, and image regen. Download only
    stores the PDF and records the download. Redis-only leftovers still
    insert here so an interrupted persist can finish.

    Raises LookupError when the generation is unknown, expired, or belongs
    to another teacher.
    """
    pending = cache.load_pending_worksheet(generation_id)
    if pending is not None and pending["teacher_id"] != teacher_id:
        pending = None

    existing = db.find_worksheet_by_generation(teacher_id, generation_id)
    if existing is None and pending is not None:
        if not cache.acquire_save_lock(generation_id):
            existing = _wait_for_saved_sheet(teacher_id, generation_id)
            if existing is None:
                raise RuntimeError("Another save for this worksheet did not finish.")
        else:
            try:
                existing = db.find_worksheet_by_generation(teacher_id, generation_id)
                if existing is None:
                    inserted = False
                    try:
                        existing = db.insert_worksheet(
                            teacher_id, generation_id, pending["record"]
                        )
                        inserted = True
                    except IntegrityError:
                        existing = db.find_worksheet_by_generation(
                            teacher_id, generation_id
                        )
                        if existing is None:
                            raise
                    source = (pending["record"].get("source") or "initial")
                    if inserted and existing is not None and source == "initial":
                        events.log_event(
                            events.WORKSHEET_GENERATED,
                            teacher_id=teacher_id,
                            entity="worksheet",
                            entity_id=existing["sheetid"],
                            success=True,
                            status_code=200,
                        )
            finally:
                cache.release_save_lock(generation_id)

    if existing is None:
        raise LookupError(generation_id)

    return existing, _load_version_pdf(
        teacher_id, existing, pending["pdf_bytes"] if pending else None
    )


def _dok_label(sheet):
    mix = sheet.get("dokMix") or {}
    mix_parts = [
        f"DOK {level}"
        for level in (1, 2, 3, 4)
        if mix.get(str(level), 0)
    ]
    if sheet["original"]:
        if mix_parts:
            count = ""
            if isinstance(mix.get("count"), int):
                count = f" · {mix['count']} questions"
            return "Custom: " + ", ".join(mix_parts) + count
        return f"DOK {sheet['targetDOKLevel']}" if sheet["targetDOKLevel"] else "—"
    parts = [
        f"DOK {level}: {mix.get(str(level), 0)}"
        for level in (1, 2, 3, 4)
        if mix.get(str(level), 0)
    ]
    return ", ".join(parts) if parts else "No questions detected"


def _level_label(level):
    if level is None:
        return "—"
    return "K" if int(level) == 0 else str(level)


def _perf_audit_payload(sheet_or_audit):
    """Build the non-prod audit blob, or None when gated off / empty."""
    if not PERF_AUDIT_ENABLED or not sheet_or_audit:
        return None
    if "stageMetrics" in sheet_or_audit or "coverageDetail" in sheet_or_audit:
        src = sheet_or_audit
    else:
        return None
    stages = src.get("stageMetrics") or {}
    return {
        "stageMetrics": stages,
        "initialLevel": src.get("initialLevel"),
        "rewriteApplied": src.get("rewriteApplied"),
        "adjustOutcome": src.get("adjustOutcome"),
        "adjustDetail": src.get("adjustDetail"),
        "vocabMissRate": (
            float(src["vocabMissRate"]) if src.get("vocabMissRate") is not None else None
        ),
        "phonicsMissRate": (
            float(src["phonicsMissRate"]) if src.get("phonicsMissRate") is not None else None
        ),
        "coverageDetail": src.get("coverageDetail"),
        "expectedLevel": src.get("expectedLevel"),
        "trueLevel": src.get("trueLevel"),
        "totalDurationMs": src.get("totalDurationMs")
        if src.get("totalDurationMs") is not None
        else sum_stage_duration_ms(stages),
        "totalCpuMs": src.get("totalCpuMs")
        if src.get("totalCpuMs") is not None
        else sum_stage_cpu_ms(stages),
        "correctionMode": src.get("correctionMode"),
    }


def _log_generation_perf(generation_id, audit, *, success):
    """One structured perf line per generation. Never includes PII or passage text."""
    if not PERF_AUDIT_ENABLED or not audit:
        return
    try:
        stages = audit.get("stageMetrics") or {}
        app.logger.info(
            json.dumps(
                {
                    "event": "generation_perf",
                    "generationId": generation_id,
                    "success": bool(success),
                    "correctionMode": audit.get("correctionMode"),
                    "rewriteApplied": audit.get("rewriteApplied"),
                    "totalDurationMs": audit.get("totalDurationMs"),
                    "totalCpuMs": audit.get("totalCpuMs"),
                    "stageMetrics": {
                        name: (
                            {
                                "durationMs": stage.get("durationMs"),
                                "memPeakKb": stage.get("memPeakKb"),
                                "cpuMs": stage.get("cpuMs"),
                                **(
                                    {"attempts": stage["attempts"]}
                                    if isinstance(stage, dict) and "attempts" in stage
                                    else {}
                                ),
                                **(
                                    {"succeeded": stage["succeeded"]}
                                    if isinstance(stage, dict) and "succeeded" in stage
                                    else {}
                                ),
                            }
                            if isinstance(stage, dict)
                            else None
                        )
                        for name, stage in stages.items()
                    },
                },
                default=str,
            )
        )
    except Exception:
        app.logger.exception("generation_perf log failed")


def _history_item(sheet):
    student = " ".join(
        part for part in (sheet.get("student_first_name"), sheet.get("student_last_name")) if part
    )
    last_downloaded = sheet.get("last_downloaded")
    created = sheet.get("versionCreatedAt") or sheet.get("createdAt")
    item = {
        "sheetid": sheet["sheetid"],
        "versionid": sheet.get("versionid"),
        "generation_id": sheet.get("generationid"),
        "title": sheet.get("title") or sheet.get("worksheet_title"),
        "worksheet_title": sheet.get("worksheet_title") or sheet.get("title"),
        "created_at": created.isoformat() + "Z" if created else "",
        "last_downloaded": last_downloaded.isoformat() + "Z" if last_downloaded else "",
        "download_count": int(sheet.get("download_count") or 0),
        "expected_level": _level_label(sheet["expectedLevel"]),
        "true_level": _level_label(sheet["trueLevel"]),
        "sheettype": sheet["sheettype"],
        "flow": "Generated" if sheet["original"] else "Leveled from upload",
        "dok": _dok_label(sheet),
        "phonics": sheet.get("phonics") or "",
        "informational": sheet["informational"],
        "interest": sheet["interest"] or "",
        "student": student or "General / no student assigned",
        "student_id": sheet.get("studentid") or "",
        "class_id": sheet.get("class_id") or "",
        "class_name": sheet.get("class_name") or "",
        "vocab": _worksheet_vocab(sheet),
        "feedback": sheet["feedback"] or "",
        "rating": sheet["rating"],
        "source": sheet.get("source") or "",
    }
    audit = _perf_audit_payload(sheet)
    if audit is not None:
        item["perf_audit"] = audit
    return item


def _client_device():
    agent = parse_user_agent(request.headers.get("User-Agent") or "")
    if agent.is_bot:
        device = "bot"
    elif agent.is_tablet:
        device = "tablet"
    elif agent.is_mobile:
        device = "mobile"
    elif agent.is_pc:
        device = "desktop"
    else:
        device = "unknown"
    browser = (agent.browser.family or "")[:64] or None
    os_name = (agent.os.family or "")[:64] or None
    return device, browser, os_name


class TeacherUser(UserMixin):
    """Flask-Login wrapper around the existing Teachers row."""

    def __init__(self, teacher):
        self.teacher = teacher
        self.id = str(teacher["teacher_id"])


@login_manager.user_loader
def load_user(user_id):
    try:
        teacher_id = int(user_id)
    except (TypeError, ValueError):
        return None
    teacher = db.find_teacher_by_id(teacher_id)
    if teacher is None:
        return None
    return TeacherUser(teacher)


@login_manager.unauthorized_handler
def _unauthorized():
    return _session_expired_response()


MYSQL_ACTIVITY_SECONDS = 5 * 60


def _session_idle_seconds():
    return int(app.config["PERMANENT_SESSION_LIFETIME"].total_seconds())


def _idle_session_key(mysql_session_id):
    return f"session:{mysql_session_id}"


def _write_idle_session(mysql_session_id, teacher_id):
    """Start the server-side idle window. Cookie expiry remains the fallback."""
    if not mysql_session_id:
        return
    try:
        cache.get_redis().set(
            _idle_session_key(mysql_session_id),
            str(int(teacher_id)),
            ex=_session_idle_seconds(),
        )
    except Exception:
        app.logger.exception("Could not write Redis idle session %s", mysql_session_id)


def _refresh_idle_session(mysql_session_id):
    """Slide the Redis idle window. False means the key is gone and the session expired.

    If Redis is unavailable, log and keep the cookie's existing expiry.
    """
    if not mysql_session_id:
        return True
    try:
        refreshed = cache.get_redis().expire(
            _idle_session_key(mysql_session_id),
            _session_idle_seconds(),
        )
        return bool(refreshed)
    except Exception:
        app.logger.exception("Could not refresh Redis idle session %s", mysql_session_id)
        return True


def _delete_idle_session(mysql_session_id):
    if not mysql_session_id:
        return
    try:
        cache.get_redis().delete(_idle_session_key(mysql_session_id))
    except Exception:
        app.logger.exception("Could not delete Redis idle session %s", mysql_session_id)


def _start_login_session(teacher):
    """Create the MySQL analytics row and a permanent Flask-Login session."""
    mysql_session_id = str(uuid.uuid4())
    device, browser, os_name = _client_device()
    db.create_login_session(
        mysql_session_id, teacher["teacher_id"], device, browser, os_name, APP_VERSION
    )
    login_user(TeacherUser(teacher))
    session.permanent = True
    session["mysql_session_id"] = mysql_session_id
    session["last_mysql_touch"] = int(time.time())
    g.teacher_id = int(teacher["teacher_id"])
    _write_idle_session(mysql_session_id, teacher["teacher_id"])
    return mysql_session_id


def _load_auth_session():
    """Read the signed cookie session and refresh the Redis idle timeout."""
    if not current_user.is_authenticated:
        return None
    mysql_session_id = session.get("mysql_session_id")
    if mysql_session_id and not _refresh_idle_session(mysql_session_id):
        _end_idle_session()
        return None
    try:
        last_touch = int(session.get("last_mysql_touch") or 0)
    except (TypeError, ValueError):
        last_touch = 0
    if mysql_session_id and (int(time.time()) - last_touch) >= MYSQL_ACTIVITY_SECONDS:
        try:
            db.touch_login_session(mysql_session_id)
            session["last_mysql_touch"] = int(time.time())
        except Exception:
            app.logger.exception("Could not touch MySQL session %s", mysql_session_id)
    return {
        "teacher_id": current_user.get_id(),
        "mysql_session_id": mysql_session_id,
    }


def _clear_auth_session(*, end_mysql=True):
    """Clear the signed session cookie and optionally end the MySQL analytics row."""
    mysql_id = session.get("mysql_session_id")
    _delete_idle_session(mysql_id)
    logout_user()
    session.clear()
    if end_mysql:
        try:
            db.end_login_session(mysql_id)
        except Exception:
            app.logger.exception("Could not end MySQL session %s", mysql_id)
    g.teacher_id = None


def _current_teacher_id():
    data = _load_auth_session()
    if not data:
        return None
    try:
        return int(data["teacher_id"])
    except (TypeError, ValueError, KeyError):
        return None


def _verified_teacher():
    teacher_id = _current_teacher_id()
    if not teacher_id:
        return None
    teacher = db.find_teacher_by_id(teacher_id)
    if teacher is None:
        _clear_auth_session()
        return None
    if not teacher.get("verified"):
        return None
    return teacher


def _unverified_teacher():
    teacher_id = _current_teacher_id()
    if not teacher_id:
        return None
    teacher = db.find_teacher_by_id(teacher_id)
    if teacher is None:
        return None
    if teacher.get("verified"):
        return None
    return teacher


def _end_idle_session():
    """Close an idle/expired session. This is not an explicit logout."""
    _clear_auth_session(end_mysql=True)


def _session_expired_response():
    if request.path.startswith("/api/") or request.endpoint in (
        "generate",
        "download_worksheet",
        "update_pdf",
        "create_pdf",
    ):
        return jsonify({"error": "session_expired"}), 401
    return redirect("/login?expired=1")


def _ownership_error(exc):
    """Unowned objects look missing, so the response is 404 rather than 400."""
    message = str(exc)
    missing = (
        "not on your account" in message
        or "not available" in message
        or "on your account" in message
    )
    return jsonify({"error": message}), 404 if missing else 400


def _require_teacher_id():
    if not _current_teacher_id():
        return None, _session_expired_response()
    if _unverified_teacher() is not None:
        return None, (jsonify({
            "error": "Confirm your email before using your account.",
        }), 403)
    teacher = _verified_teacher()
    if teacher is None:
        return None, _session_expired_response()
    return teacher["teacher_id"], None


@app.after_request
def _apply_auth_cookies(response):
    pending = getattr(g, "set_pending_cookie", None)
    if pending:
        cache.sessions.attach_pending_cookie(response, pending)
    if getattr(g, "clear_pending_cookie", False):
        cache.sessions.clear_pending_cookie(response)
    return response


ACCOUNT_ENDPOINTS = {
    "worksheet",
    "account",
    "api_account",
    "api_update_account",
    "api_submit_survey",
    "api_students",
    "api_classes",
    "api_create_student",
    "api_update_student",
    "api_delete_student",
    "api_class_students",
    "class_roster",
    "student_profile",
    "new_student",
    "api_create_class",
    "api_update_class",
    "api_delete_class",
    "setup",
    "api_create_vocab_list",
    "api_add_vocab_words",
    "api_update_vocab_list",
    "api_delete_vocab_list",
    "generate",
    "update_pdf",
    "create_pdf",
    "download_worksheet",
    "view_worksheet",
    "worksheet_history",
    "api_worksheet_feedback",
}

# While a survey is due within a day (or overdue), only account + survey submit stay open.
SURVEY_GATE_ALLOWED_ENDPOINTS = {
    "account",
    "api_account",
    "api_update_account",
    "api_submit_survey",
    "api_redeem_pilot",
    "billing_create_checkout_session",
    "billing_create_portal_session",
}


# Demo deployment: keep the Reading Level Corrector code, but do not serve it.
DEMO_HIDDEN_ENDPOINTS = {
    "reading_level_corrector",
    "lexile_corrector_redirect",
    "correct_reading_level",
    "segment_worksheet",
    "modulate_worksheet",
    "generate_leveled_passage",
}


@app.before_request
def _enforce_verified_account():
    if request.endpoint in (None, "static"):
        return None
    if request.endpoint in DEMO_HIDDEN_ENDPOINTS:
        abort(404)
    if request.endpoint not in ACCOUNT_ENDPOINTS:
        return None
    if not _current_teacher_id():
        _log_signed_out_attempt()
        return _session_expired_response()
    if _unverified_teacher() is not None:
        if request.path.startswith("/api/") or request.endpoint in (
            "generate",
            "download_worksheet",
            "update_pdf",
            "create_pdf",
        ):
            return jsonify({
                "error": "Confirm your email before using your account.",
            }), 403
        return redirect("/login")
    teacher = _verified_teacher()
    if teacher is None:
        _log_signed_out_attempt()
        return _session_expired_response()
    if request.endpoint in SURVEY_GATE_ALLOWED_ENDPOINTS:
        return None
    try:
        blocking = db.blocking_survey_for_teacher(teacher["teacher_id"])
    except Exception:
        app.logger.exception(
            "Could not check survey gate for teacher %s", teacher["teacher_id"]
        )
        return None
    if not blocking:
        return None
    if request.path.startswith("/api/") or request.endpoint in (
        "generate",
        "download_worksheet",
        "update_pdf",
        "create_pdf",
    ):
        return jsonify({
            "error": "Finish your survey on the Account page before continuing.",
            "survey_required": True,
            "survey_id": blocking["survey_id"],
        }), 403
    return redirect("/account?survey=required")


def _log_signed_out_attempt():
    """Session expiry is not a logout. Record it only for actions that log."""
    if request.endpoint == "generate":
        _log_generation_failure(None, 401, "session_expired")
    elif request.endpoint == "download_worksheet":
        _log_download(None, success=False, status_code=401, error_message="session_expired")


def _password_problem(password, confirm):
    if password != confirm:
        return "Those passwords do not match."
    if not re.search(r"[A-Za-z]", password) or not re.search(r"\d", password) or not re.search(r"[^A-Za-z0-9]", password):
        return "Password needs a letter, a number, and a symbol."
    return None


def _password_matches(teacher, password):
    """Check a login password against the stored hash.

    During the plaintext-to-hash transition, a matching leftover plaintext
    value is accepted once, then replaced with a hash.
    """
    stored = teacher.get("password") or ""
    try:
        if check_password_hash(stored, password):
            return True
    except (ValueError, TypeError):
        pass
    if db.password_is_hashed(stored) or stored != password:
        return False
    try:
        db.set_teacher_password(teacher["teacher_id"], password)
    except Exception:
        app.logger.exception(
            "Could not upgrade password hash for teacher %s", teacher.get("teacher_id")
        )
    return True


def _parse_grade(value, label):
    raw = "" if value is None else str(value).strip()
    if raw.upper() in ("K", "KINDERGARTEN"):
        raw = "0"
    if raw == "":
        raise ValueError(f"Choose a {label}.")
    try:
        grade = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Choose a {label}.") from exc
    if grade < 0 or grade > 12:
        raise ValueError(f"{label} must be kindergarten through 12.")
    return grade


def _parse_words(raw):
    if isinstance(raw, list):
        parts = raw
    else:
        parts = re.split(r"[\n,]", raw or "")
    words = []
    seen = set()
    for part in parts:
        word = " ".join(str(part).split())
        key = word.lower()
        if word and key not in seen:
            seen.add(key)
            words.append(word)
    return words


def _home_path_for_teacher(teacher_id):
    """Worksheet home, or Account when a survey is due within a day."""
    try:
        if teacher_id and db.blocking_survey_for_teacher(teacher_id):
            return "/account?survey=required"
    except Exception:
        app.logger.exception("Could not check survey redirect for teacher %s", teacher_id)
    return "/worksheet"


@app.route("/")
def index():
    teacher_id = _current_teacher_id()
    if teacher_id:
        return redirect(_home_path_for_teacher(teacher_id))
    pending_id = None
    try:
        pending_id = cache.sessions.load_pending_checkout(
            cache.sessions.pending_token_from_request(request)
        )
    except RedisError:
        app.logger.exception("Redis pending checkout read failed")
    return render_template(
        "login.html",
        initial_mode="signup",
        billing_canceled=request.args.get("billing") == "canceled",
        resume_checkout=request.args.get("billing") == "canceled" and bool(pending_id),
    )


@app.route("/worksheet")
@login_required
def worksheet():
    return render_template("index.html", active_page="worksheet")


@app.route("/api/students")
@login_required
def api_students():
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    return jsonify({"students": db.list_students_for_teacher(teacher_id)})


@app.route("/login")
def login_page():
    teacher_id = _current_teacher_id()
    if teacher_id:
        return redirect(_home_path_for_teacher(teacher_id))
    return render_template(
        "login.html",
        initial_mode="signin",
        session_expired=request.args.get("expired") == "1",
    )


@app.route("/login", methods=["POST"])
def login():
    body = request.get_json() or {}
    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""
    if not email or not password:
        return jsonify({"error": "Enter an email and password."}), 400

    teacher = db.find_teacher_by_email(email)
    if teacher is None:
        events.log_event(
            events.LOGIN,
            success=False,
            status_code=401,
            error_message="unknown_email",
        )
        return jsonify({"error": "That email or password is not right."}), 401
    if not _password_matches(teacher, password):
        events.log_event(
            events.LOGIN,
            teacher_id=teacher["teacher_id"],
            success=False,
            status_code=401,
            error_message="invalid_password",
        )
        return jsonify({"error": "That email or password is not right."}), 401

    if not teacher.get("verified"):
        sent = _issue_verification(teacher, request.host_url)
        events.log_event(
            events.LOGIN,
            teacher_id=teacher["teacher_id"],
            success=False,
            status_code=403 if sent else 503,
            error_message="email_not_verified" if sent else "verification_send_failed",
        )
        if sent:
            return jsonify({
                "error": "Confirm your email before signing in. We sent a new link.",
                "needs_verification": True,
                "email_sent": True,
            }), 403
        return jsonify({
            "error": EMAIL_SEND_FAILED,
            "needs_verification": True,
            "email_sent": False,
        }), 503

    _start_login_session(teacher)
    events.log_event(events.LOGIN, teacher_id=teacher["teacher_id"], success=True, status_code=200)
    return jsonify({"ok": True, "redirect": _home_path_for_teacher(teacher["teacher_id"])})


def _place_fields(body):
    country = (body.get("country") or "").strip() or places.COUNTRY
    raw_state = (body.get("state") or "").strip()
    city = (body.get("city") or "").strip()
    school = (body.get("school") or "").strip()
    # Optional: store blank string (not NULL) so older NOT NULL schemas still accept signup.
    district = (body.get("district") or "").strip()
    if not school:
        raise ValueError("Enter your school.")
    state_name, _state_code = places.normalize_state(raw_state)
    if not state_name or not city:
        raise ValueError("Choose your state and city.")
    if country.lower() not in ("united states", "us", "usa"):
        raise ValueError("Choose United States for now.")
    country = places.COUNTRY
    state = state_name
    for value in (country, state, city, school, district):
        if len(value) > 255:
            raise ValueError("Keep the country, state, city, school, and district under 255 characters.")
    return country, state, city, school, district


@app.route("/api/places/states", methods=["GET"])
def api_place_states():
    return jsonify({"country": places.COUNTRY, "states": places.list_states()})


@app.route("/api/places/cities", methods=["GET"])
def api_place_cities():
    return jsonify({
        "country": places.COUNTRY,
        "state": request.args.get("state") or "",
        "cities": places.list_cities(request.args.get("state")),
    })


@app.route("/api/districts", methods=["GET"])
def api_districts():
    return jsonify({
        "districts": db.search_districts(
            request.args.get("country"),
            request.args.get("state"),
            request.args.get("city"),
            request.args.get("q"),
        ),
    })


@app.route("/api/districts/nearby", methods=["POST"])
def api_districts_nearby():
    body = request.get_json() or {}
    try:
        rows = db.nearby_districts(body.get("latitude"), body.get("longitude"))
    except (TypeError, ValueError):
        return jsonify({"error": "That location is not valid."}), 400
    nearest = rows[0] if rows else {}
    return jsonify({
        "country": nearest.get("country"),
        "state": nearest.get("state"),
        "city": nearest.get("city"),
        "districts": rows,
    })


@app.route("/signup", methods=["POST"])
def signup():
    body = request.get_json() or {}
    first_name = (body.get("first_name") or "").strip()
    last_name = (body.get("last_name") or "").strip()
    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""
    confirm = body.get("password_confirm") or ""

    if not first_name or not last_name:
        return jsonify({"error": "Enter a first and last name."}), 400
    try:
        country, state, city, school, district = _place_fields(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not email or not password:
        return jsonify({"error": "Enter an email and password."}), 400
    problem = _password_problem(password, confirm)
    if problem:
        return jsonify({"error": problem}), 400
    plan = (body.get("membership") or body.get("plan") or "standard").strip().lower()
    if plan not in ("standard", "pro", "pilot"):
        return jsonify({"error": "Choose Standard, Pro, or Pilot."}), 400
    pilot, pilot_error = (None, None)
    if plan == "pilot":
        pilot, pilot_error = _pilot_for_place(body.get("pilot_code"), state)
        if pilot_error:
            return jsonify({"error": pilot_error, "field": "pilot_code"}), 400
        if pilot is None:
            return jsonify({"error": "Enter your pilot code.", "field": "pilot_code"}), 400

    existing = db.find_teacher_by_email(email)
    if existing and existing.get("verified"):
        return jsonify({"error": "That email is already in use. Sign in instead."}), 409
    try:
        if existing and pilot:
            teacher = db.refresh_unverified_teacher_with_pilot(
                existing["teacher_id"], first_name, last_name, password,
                school, district, country, state, city, pilot,
            )
        elif existing:
            teacher = db.refresh_unverified_teacher(
                existing["teacher_id"], first_name, last_name, password,
                school, district, country, state, city,
            )
        elif pilot:
            teacher = db.create_teacher_with_pilot(
                first_name, last_name, email, password,
                school, district, country, state, city, pilot,
            )
        else:
            teacher = db.create_teacher(
                first_name, last_name, email, password,
                school, district, country, state, city,
            )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409

    # Standard confirms by email only. Pro and Pilot both go to Stripe next
    # (pilot still gets the code applied; payment is the paid Pro subscription).
    if plan == "standard" or billing.is_paid_pro(teacher["teacher_id"]):
        sent = _issue_verification(teacher, request.host_url)
        if not sent:
            return jsonify({
                "error": EMAIL_SEND_FAILED,
                "needs_verification": True,
                "email_sent": False,
            }), 503
        return jsonify({"ok": True, "needs_verification": True, "email_sent": True})

    # Pro/Pilot: Checkout first, then the check-your-email screen after payment.
    try:
        g.set_pending_cookie = cache.sessions.create_pending_checkout(teacher["teacher_id"])
    except RedisError:
        app.logger.exception("Redis pending checkout store failed")
        return jsonify({"error": "Could not start checkout. Try again."}), 503
    base = request.host_url.rstrip("/")
    try:
        checkout_url = billing.create_checkout_session(
            teacher,
            request.host_url,
            success_url=f"{base}/signup/paid?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{base}/?billing=canceled",
        )
    except billing.BillingNotConfigured:
        app.logger.exception("Billing is not configured")
        return jsonify({"error": "Billing is not set up yet."}), 503
    except stripe.StripeError:
        app.logger.exception("Stripe Checkout session failed for new teacher %s", teacher["teacher_id"])
        return jsonify({"error": "Could not reach Stripe. Try again."}), 502
    return jsonify({"ok": True, "checkout_url": checkout_url})


@app.route("/signup/checkout", methods=["POST"])
def signup_resume_checkout():
    try:
        teacher_id = cache.sessions.load_pending_checkout(
            cache.sessions.pending_token_from_request(request)
        )
    except RedisError:
        app.logger.exception("Redis pending checkout read failed")
        return jsonify({"error": "Could not resume checkout. Try again."}), 503
    teacher = db.find_teacher_by_id(teacher_id) if teacher_id else None
    if teacher is None or teacher.get("verified"):
        return jsonify({"error": "Start signup again."}), 400
    base = request.host_url.rstrip("/")
    try:
        checkout_url = billing.create_checkout_session(
            teacher,
            request.host_url,
            success_url=f"{base}/signup/paid?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{base}/?billing=canceled",
        )
    except billing.BillingNotConfigured:
        app.logger.exception("Billing is not configured")
        return jsonify({"error": "Billing is not set up yet."}), 503
    except stripe.StripeError:
        app.logger.exception("Stripe Checkout session failed for teacher %s", teacher_id)
        return jsonify({"error": "Could not reach Stripe. Try again."}), 502
    return jsonify({"checkout_url": checkout_url})


@app.route("/signup/paid")
def signup_paid():
    session_id = (request.args.get("session_id") or "").strip()
    teacher_id = None
    if session_id:
        try:
            teacher_id = billing.record_checkout(session_id)
        except billing.BillingNotConfigured:
            app.logger.exception("Billing is not configured")
            return render_template("login.html", initial_mode="signin", verify_error=True)
        except stripe.StripeError:
            app.logger.exception("Could not read Checkout session %s", session_id)
            return redirect("/?billing=canceled")
    if not teacher_id:
        return redirect("/?billing=canceled")
    try:
        teacher = db.find_teacher_by_id(int(teacher_id))
    except (TypeError, ValueError):
        teacher = None
    if teacher is None:
        return redirect("/")
    pending_token = cache.sessions.pending_token_from_request(request)
    try:
        cache.sessions.clear_pending_checkout(pending_token)
    except RedisError:
        app.logger.exception("Redis pending checkout clear failed")
    g.clear_pending_cookie = True
    email_sent = True
    if not teacher.get("verified"):
        email_sent = _issue_verification(teacher, request.host_url)
    return render_template(
        "login.html",
        initial_mode="signin",
        show_check_email=True,
        pending_email=teacher["email"],
        email_send_failed=not email_sent,
    )


def _public_base_url(fallback=None):
    """Absolute site origin for links in email (and Stripe when needed).

    Prefer PUBLIC_BASE_URL in production so reset/verify links never point at an
    internal host. Otherwise use the request URL (ProxyFix makes this https on Railway).
    """
    configured = _env_text("PUBLIC_BASE_URL")
    if configured:
        return configured.rstrip("/")
    if fallback:
        return str(fallback).rstrip("/")
    try:
        return request.url_root.rstrip("/")
    except RuntimeError:
        return ""


def _email_bodies(greeting, intro, link, expires):
    text = (
        f"Hi {greeting},\n\n"
        f"{intro}\n\n"
        f"{link}\n\n"
        f"{expires}\n"
    )
    safe_greeting = html.escape(str(greeting or ""), quote=True)
    safe_intro = html.escape(str(intro or ""), quote=True)
    safe_expires = html.escape(str(expires or ""), quote=True)
    safe_link = html.escape(str(link or ""), quote=True)
    html_body = (
        f"<p>Hi {safe_greeting},</p>"
        f"<p>{safe_intro}</p>"
        f'<p><a href="{safe_link}">Open this link</a></p>'
        f"<p>{safe_expires}</p>"
        f"<p style=\"word-break:break-all;color:#6b7280;font-size:13px\">{safe_link}</p>"
    )
    return text, html_body


def _issue_verification(teacher, host_url):
    """Send the confirm-email link. Returns False when Mailtrap does not accept it."""
    token = generate_confirmation_token(teacher["email"])
    link = f"{_public_base_url(host_url)}/verify?token={token}"
    greeting = teacher.get("first_name") or "there"
    text, html = _email_bodies(
        greeting,
        "Confirm your Granted Reading email by opening this link:",
        link,
        "This link expires in 24 hours.",
    )
    try:
        send_email(
            "Confirm your Granted Reading account",
            text,
            teacher["email"],
            html=html,
        )
    except Exception:
        app.logger.exception("Could not send verification email to %s", teacher["email"])
        app.logger.info("Verification link for %s: %s", teacher["email"], link)
        return False
    app.logger.info("Verification link for %s: %s", teacher["email"], link)
    return True


@app.route("/verify")
def verify():
    token = (request.args.get("token") or "").strip()
    email = confirm_token(token) if token else None
    teacher = db.find_teacher_by_email(email) if email else None
    if teacher is None:
        return render_template("login.html", initial_mode="signin", verify_error=True)
    db.mark_teacher_verified(teacher["teacher_id"])
    teacher["verified"] = 1
    _start_login_session(teacher)
    if db.blocking_survey_for_teacher(teacher["teacher_id"]):
        return redirect("/account?survey=required")
    if db.list_classes_for_teacher(teacher["teacher_id"]):
        return redirect("/worksheet")
    return redirect("/setup")


def _issue_password_reset(teacher, host_url):
    """Send the reset link. Returns False when Mailtrap does not accept it."""
    token = generate_reset_token(teacher["email"])
    link = f"{_public_base_url(host_url)}/reset?token={token}"
    greeting = teacher.get("first_name") or "there"
    text, html = _email_bodies(
        greeting,
        "Choose a new Granted Reading password by opening this link:",
        link,
        "This link expires in 1 hour.",
    )
    try:
        send_email(
            "Reset your Granted Reading password",
            text,
            teacher["email"],
            category="password_reset",
            html=html,
        )
    except Exception:
        app.logger.exception("Could not send password reset email to %s", teacher["email"])
        app.logger.info("Password reset link for %s: %s", teacher["email"], link)
        return False
    app.logger.info("Password reset link for %s: %s", teacher["email"], link)
    return True


@app.route("/forgot-password", methods=["POST"])
def forgot_password():
    body = request.get_json() or {}
    email = (body.get("email") or "").strip().lower()
    if not email:
        return jsonify({"error": "Enter your email."}), 400
    teacher = db.find_teacher_by_email(email)
    if teacher is None:
        return jsonify({"ok": True, "email_sent": True})
    sent = _issue_password_reset(teacher, _public_base_url())
    if not sent:
        return jsonify({
            "error": "We could not send the reset email. Try again.",
            "email_sent": False,
        }), 503
    return jsonify({"ok": True, "email_sent": True})


@app.route("/reset")
def reset_password_page():
    token = (request.args.get("token") or "").strip()
    email = read_reset_token(token) if token else None
    teacher = db.find_teacher_by_email(email) if email else None
    if teacher is None:
        return render_template("login.html", initial_mode="signin", reset_error=True)
    return render_template("login.html", initial_mode="reset", reset_token=token)


@app.route("/reset", methods=["POST"])
def reset_password():
    body = request.get_json() or {}
    token = (body.get("token") or "").strip()
    password = body.get("password") or ""
    confirm = body.get("password_confirm") or ""
    email = read_reset_token(token) if token else None
    teacher = db.find_teacher_by_email(email) if email else None
    if teacher is None:
        return jsonify({"error": "That reset link is invalid or expired. Ask for a new one."}), 400
    problem = _password_problem(password, confirm)
    if problem:
        return jsonify({"error": problem}), 400
    db.set_teacher_password(teacher["teacher_id"], password)
    _clear_auth_session()
    return jsonify({"ok": True})


@app.route("/resend-verification", methods=["POST"])
def resend_verification():
    body = request.get_json() or {}
    email = (body.get("email") or "").strip().lower()
    if not email:
        return jsonify({"error": "Enter the email you signed up with."}), 400
    teacher = db.find_teacher_by_email(email)
    if teacher is None or teacher.get("verified"):
        return jsonify({"ok": True, "email_sent": True})
    sent = _issue_verification(teacher, request.host_url)
    if not sent:
        return jsonify({"error": EMAIL_SEND_FAILED, "email_sent": False}), 503
    return jsonify({"ok": True, "needs_verification": True, "email_sent": True})


@app.route("/api/session/activity", methods=["POST"])
@login_required
def api_session_activity():
    """Any authenticated request refreshes the signed cookie idle timeout."""
    if not _current_teacher_id():
        return jsonify({"error": "session_expired"}), 401
    return jsonify({"ok": True})


# Warm-up throttle. In-memory, so each gunicorn process keeps its own copy.
WARMUP_PER_USER_S = 300
WARMUP_GLOBAL_S = 60
_warmup_lock = threading.Lock()
_warmup_last_by_teacher = {}
_warmup_last_global = 0.0


def _claim_warmup_slot(teacher_id) -> bool:
    """True if this call may send a warm-up (and records it); False if throttled."""
    global _warmup_last_global
    now = time.monotonic()
    with _warmup_lock:
        last_user = _warmup_last_by_teacher.get(teacher_id)
        if last_user is not None and now - last_user < WARMUP_PER_USER_S:
            return False
        if _warmup_last_global and now - _warmup_last_global < WARMUP_GLOBAL_S:
            return False
        _warmup_last_by_teacher[teacher_id] = now
        _warmup_last_global = now
        return True


@app.route("/api/warmup", methods=["POST"])
@login_required
def api_warmup():
    """Start a RunPod image worker when a student is picked, before generate.

    Always 202 for signed-in users, even when throttled, so the page never
    has anything to handle.
    """
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    if _claim_warmup_slot(teacher_id):
        threading.Thread(target=image_gen.warm_image_generator, daemon=True).start()
        # Also wake the rewrite microservice (loads its models, wakes Qwen).
        adjust_client.warm_async()
    return jsonify({"status": "accepted"}), 202


@app.route("/api/session/idle", methods=["POST"])
def api_session_idle():
    """End the session after idle timeout. Not a logout event."""
    if _current_teacher_id():
        _end_idle_session()
    return jsonify({"ok": True})


@app.route("/logout")
def logout():
    teacher_id = _current_teacher_id()
    _clear_auth_session(end_mysql=True)
    events.log_event(events.LOGOUT, teacher_id=teacher_id, success=True, status_code=200)
    # Query flag tells the PostHog snippet to call reset() on the next page.
    return redirect("/login?ph_reset=1")


@app.route("/account")
@login_required
def account():
    teacher_id = _current_teacher_id()
    if not teacher_id:
        return redirect("/login")
    teacher = db.find_teacher_by_id(teacher_id)
    if teacher is None:
        _clear_auth_session()
        return redirect("/login")
    session_id = (request.args.get("session_id") or "").strip()
    if session_id or request.args.get("billing") == "success":
        try:
            if session_id:
                billing.record_checkout(session_id, teacher_id)
            elif not billing.is_paid_pro(teacher_id):
                billing.sync_teacher_from_stripe(teacher)
        except billing.BillingNotConfigured:
            app.logger.exception("Billing is not configured")
        except stripe.StripeError:
            app.logger.exception("Could not record the subscription for teacher %s", teacher_id)
    return render_template("account.html", active_page="account")


@app.route("/api/account")
@login_required
def api_account():
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    teacher = db.find_teacher_by_id(teacher_id)
    if teacher is None:
        _clear_auth_session()
        return jsonify({"error": "Sign in to continue."}), 401
    try:
        subscription = db.latest_subscription(teacher_id)
        pilot = db.active_pilot_for_teacher(teacher_id)
        billing_state = {
            "is_pro": billing.has_pro_access(teacher_id),
            "is_paid_pro": billing.is_paid_pro(teacher_id),
            # Portal whenever Stripe has a customer on file (upgrade/downgrade).
            "can_manage": bool(
                subscription and subscription.get("stripe_customer_id")
            ),
            "plan_name": billing.PLAN_NAME,
            "price_cents": billing.PLAN_PRICE_CENTS,
            "interval": billing.PLAN_INTERVAL,
            "pilot": (
                {
                    "name": pilot["name"],
                    "code": pilot.get("code") or "",
                    "ends": pilot["endTime"].date().isoformat(),
                }
                if pilot
                else None
            ),
        }
    except Exception:
        app.logger.exception("Could not read billing status for teacher %s", teacher_id)
        billing_state = None
    surveys = []
    survey_required = False
    try:
        surveys = db.list_surveys_for_teacher(teacher_id)
        survey_required = db.blocking_survey_for_teacher(teacher_id) is not None
    except Exception:
        app.logger.exception("Could not load surveys for teacher %s", teacher_id)
    return jsonify({
        "teacher": teacher,
        "classes": db.list_classes_for_teacher(teacher_id),
        "students": db.list_students_for_teacher(teacher_id),
        "billing": billing_state,
        "surveys": surveys,
        "survey_required": survey_required,
    })


@app.route("/api/account/surveys/<int:survey_id>", methods=["POST"])
@login_required
def api_submit_survey(survey_id):
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    body = request.get_json() or {}
    raw_answers = body.get("answers") or {}
    if not isinstance(raw_answers, dict):
        return jsonify({"error": "Send answers as a map of question id to text."}), 400
    answers = {}
    for key, value in raw_answers.items():
        try:
            answers[int(key)] = value
        except (TypeError, ValueError):
            return jsonify({"error": "Each answer needs a question id."}), 400
    try:
        db.save_survey_answers(teacher_id, survey_id, answers)
    except ValueError as exc:
        return _ownership_error(exc)
    except Exception:
        app.logger.exception(
            "Could not save survey %s for teacher %s", survey_id, teacher_id
        )
        return jsonify({"error": "Could not save that survey."}), 500
    surveys = db.list_surveys_for_teacher(teacher_id)
    return jsonify({
        "ok": True,
        "surveys": surveys,
        "survey_required": db.blocking_survey_for_teacher(teacher_id) is not None,
        "pending_count": db.pending_survey_count(teacher_id),
    })


@app.route("/api/account", methods=["POST"])
@login_required
def api_update_account():
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    body = request.get_json() or {}
    first_name = (body.get("first_name") or "").strip()
    last_name = (body.get("last_name") or "").strip()
    if not first_name or not last_name:
        return jsonify({"error": "Enter a first and last name."}), 400
    try:
        country, state, city, school, district = _place_fields(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    teacher = db.update_teacher(
        teacher_id, first_name, last_name, school, district, country, state, city
    )
    return jsonify({"ok": True, "teacher": teacher})


@app.route("/api/account/pilot-code", methods=["POST"])
@login_required
def api_redeem_pilot():
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    body = request.get_json() or {}
    teacher = db.find_teacher_by_id(teacher_id)
    if teacher is None:
        return jsonify({"error": "Sign in again."}), 401
    pilot, pilot_error = _pilot_for_place(body.get("pilot_code"), teacher.get("state"))
    if pilot_error:
        return jsonify({"error": pilot_error}), 400
    if pilot is None:
        return jsonify({"error": "Enter a pilot code."}), 400
    db.join_pilot(teacher_id, pilot)
    payload = {
        "ok": True,
        "pilot": {
            "name": pilot["name"],
            "code": pilot.get("code") or "",
            "ends": pilot["endTime"].date().isoformat(),
        },
    }
    # Same as signup: after a code, still send them to Stripe for Pro so they
    # can enter the matching promotion code for 100% off. Already-paid teachers
    # skip Checkout (a second subscription is not allowed).
    if billing.is_paid_pro(teacher_id):
        payload["already_paid"] = True
        return jsonify(payload)
    try:
        payload["checkout_url"] = billing.create_checkout_session(
            teacher, request.host_url
        )
    except billing.BillingNotConfigured:
        app.logger.exception("Billing is not configured")
        return jsonify({"error": "Billing is not set up yet."}), 503
    except stripe.StripeError:
        app.logger.exception(
            "Stripe Checkout session failed after pilot redeem for teacher %s",
            teacher_id,
        )
        return jsonify({"error": "Could not reach Stripe. Try again."}), 502
    return jsonify(payload)


@app.route("/billing/create-checkout-session", methods=["POST"])
@login_required
def billing_create_checkout_session():
    teacher = _verified_teacher()
    if teacher is None:
        return jsonify({"error": "Confirm your email before using your account."}), 403
    try:
        if billing.is_paid_pro(teacher["teacher_id"]):
            return jsonify({
                "error": f"You already have {billing.PLAN_NAME}. Choose Standard to manage or cancel it.",
            }), 409
        url = billing.create_checkout_session(teacher, request.host_url)
    except billing.BillingNotConfigured:
        app.logger.exception("Billing is not configured")
        return jsonify({"error": "Billing is not set up yet."}), 503
    except stripe.StripeError:
        app.logger.exception("Stripe Checkout session failed for teacher %s", teacher["teacher_id"])
        return jsonify({"error": "Could not reach Stripe. Try again."}), 502
    return jsonify({"url": url})


@app.route("/billing/create-portal-session", methods=["POST"])
@login_required
def billing_create_portal_session():
    """Open Stripe Billing Portal so a paid subscriber can cancel / downgrade."""
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    subscription = db.latest_subscription(teacher_id)
    customer_id = (subscription or {}).get("stripe_customer_id")
    if not customer_id:
        return jsonify({"error": "You do not have a Stripe subscription to manage yet."}), 404
    try:
        url = billing.create_portal_session(
            customer_id,
            request.host_url.rstrip("/") + "/account",
        )
    except billing.BillingNotConfigured:
        app.logger.exception("Billing is not configured")
        return jsonify({"error": "Billing is not set up yet."}), 503
    except stripe.StripeError:
        app.logger.exception("Stripe portal session failed for teacher %s", teacher_id)
        return jsonify({"error": "Could not reach Stripe. Try again."}), 502
    return jsonify({"url": url})


@app.route("/webhook", methods=["POST"])
def stripe_webhook():
    try:
        event = billing.parse_event(
            request.get_data(),
            request.headers.get("Stripe-Signature"),
        )
    except billing.BillingNotConfigured:
        app.logger.exception("Stripe webhook secret is missing")
        return jsonify({"error": "Webhook is not configured."}), 500
    except (ValueError, stripe.SignatureVerificationError):
        app.logger.warning("Rejected a Stripe webhook with a bad signature or payload")
        return jsonify({"error": "Invalid signature."}), 400
    try:
        outcome = billing.handle_event(event)
    except Exception:
        # A 500 makes Stripe retry. The event id is only recorded when its
        # change commits, so the retry is not skipped as a duplicate.
        app.logger.exception("Stripe webhook %s (%s) failed", event.get("id"), event.get("type"))
        return jsonify({"error": "Could not process event."}), 500
    app.logger.info("Stripe webhook %s (%s): %s", event["id"], event["type"], outcome)
    return jsonify({"received": True})


@app.route("/webhooks/runpod", methods=["POST"])
def runpod_webhook():
    """Signed Runpod job callback. Production image gen still polls; MOCK_AI
    and tests post here to exercise signature checks and event dedup.
    """
    secret = _env_text("RUNPOD_WEBHOOK_SECRET")
    if not secret:
        return jsonify({"error": "Runpod webhook is not configured."}), 500
    body = request.get_data()
    if not verify_runpod_signature(body, request.headers.get("X-Runpod-Signature"), secret=secret):
        app.logger.warning("Rejected a Runpod webhook with a bad signature")
        return jsonify({"error": "Invalid signature."}), 400
    try:
        payload = request.get_json(force=True, silent=False) or {}
    except Exception:
        return jsonify({"error": "Invalid JSON."}), 400
    job_id = str(payload.get("id") or payload.get("job_id") or "").strip()
    if not job_id:
        return jsonify({"error": "Missing job id."}), 400
    event_id = f"runpod:{job_id}"
    event_type = f"runpod.{(payload.get('status') or 'completed')}".lower()
    try:
        with db.engine.begin() as conn:
            if not db.claim_webhook_event(conn, event_id, event_type):
                app.logger.info("Runpod webhook duplicate for job %s", job_id)
                return jsonify({"received": True, "duplicate": True})
    except Exception:
        app.logger.exception("Runpod webhook claim failed for job %s", job_id)
        return jsonify({"error": "Could not process event."}), 500
    app.logger.info("Runpod webhook accepted for job %s status=%s", job_id, payload.get("status"))
    return jsonify({"received": True, "duplicate": False, "job_id": job_id})


def _pilot_from_code(raw):
    code = (raw or "").strip()
    if not code:
        return None, None
    pilot = db.find_pilot_by_code(code)
    if pilot is None:
        return None, "That pilot code does not exist."
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    start = pilot["startTime"]
    end = pilot["endTime"]
    if now < start:
        return None, "This pilot code has not started yet."
    if now > end:
        return None, "That pilot is no longer active."
    return pilot, None


def _state_matches_pilot(state, pilot):
    return places.state_matches(
        state,
        pilot.get("state") or pilot.get("district_state"),
        pilot.get("state_code") or pilot.get("district_state_code"),
    )


def _pilot_for_place(raw, state):
    """A live code is usable only by a teacher in that pilot's state."""
    pilot, error = _pilot_from_code(raw)
    if error or pilot is None:
        return pilot, error
    if not _state_matches_pilot(state, pilot):
        name = pilot.get("state") or "another state"
        return None, f"That pilot is only for {name}."
    return pilot, None


CLASS_TYPES = {
    "standard": "Standard",
    "special-education": "Special education",
    "excelerated/AP": "Accelerated/AP",
}


def _class_fields(body):
    name = (body.get("name") or "").strip()
    subject = (body.get("subject") or "").strip()
    school_year = (body.get("school_year") or "").strip()
    class_type = (body.get("class_type") or "").strip()
    if not name or not subject:
        raise ValueError("Enter a class name and subject.")
    if len(name) > 255 or len(subject) > 255:
        raise ValueError("Keep the class name and subject under 255 characters.")
    if class_type not in CLASS_TYPES:
        raise ValueError("Choose Standard, Special education, or Accelerated/AP.")
    match = re.fullmatch(r"(\d{4})-(\d{4})", school_year)
    if match is None or int(match.group(2)) != int(match.group(1)) + 1:
        raise ValueError("Choose a school year like 2026-2027.")
    grade_level = _parse_grade(body.get("grade_level"), "grade level")
    return name, subject, grade_level, school_year, class_type


def _split_student_name(raw):
    parts = (raw or "").split()
    if not parts:
        raise ValueError("Enter the student's name.")
    if len(parts) == 1:
        return parts[0], parts[0]
    return parts[0], " ".join(parts[1:])


def _student_fields(body):
    first_name = (body.get("first_name") or "").strip()
    last_name = (body.get("last_name") or "").strip()
    full_name = (body.get("name") or "").strip()
    if full_name and not first_name and not last_name:
        first_name, last_name = _split_student_name(full_name)
    notes = (body.get("notes") or "").strip()
    if not first_name or not last_name:
        raise ValueError("Enter the student's name.")
    classroom_grade = _parse_grade(body.get("classroom_grade"), "classroom grade")
    reading_level = _parse_grade(body.get("reading_level"), "reading level")
    return first_name, last_name, classroom_grade, reading_level, notes


def _student_display_name(student):
    first = (student.get("first_name") or "").strip()
    last = (student.get("last_name") or "").strip()
    if not last or last == first:
        return first
    return f"{first} {last}".strip()


def _class_page(teacher_id, class_id, student=None, is_new=False):
    classroom = db.find_class_for_teacher(teacher_id, class_id)
    if classroom is None:
        return None
    students = db.list_students_for_class(teacher_id, class_id)
    selected_name = _student_display_name(student) if student else ""
    return render_template(
        "class.html",
        active_page="classes",
        classroom=classroom,
        students=students,
        selected_student=student,
        selected_name=selected_name,
        is_new=is_new,
        classroom_id=classroom["class_id"],
    )


@app.route("/setup")
@login_required
def setup():
    if not _current_teacher_id():
        return redirect("/login")
    from_account = (request.args.get("next") or "").strip() == "account"
    return render_template(
        "setup.html",
        active_page="account",
        after_setup="/account" if from_account else "/worksheet",
        after_label="Back to account" if from_account else "Continue to worksheets",
        from_account=from_account,
    )


@app.route("/api/classes")
@login_required
def api_classes():
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    return jsonify({"classes": db.list_classes_for_teacher(teacher_id)})


@app.route("/api/classes", methods=["POST"])
@login_required
def api_create_class():
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    try:
        name, subject, grade_level, school_year, class_type = _class_fields(request.get_json() or {})
    except ValueError as exc:
        events.log_event(
            events.CLASS_CREATED,
            teacher_id=teacher_id,
            success=False,
            status_code=400,
            error_message="invalid_class",
        )
        return jsonify({"error": str(exc)}), 400
    try:
        classroom = db.create_class(
            teacher_id, name, subject, grade_level, school_year, class_type
        )
    except Exception:
        app.logger.exception("Could not create class for teacher %s", teacher_id)
        events.log_event(
            events.CLASS_CREATED,
            teacher_id=teacher_id,
            success=False,
            status_code=500,
            error_message="database_error",
        )
        return jsonify({"error": "Could not create that class."}), 500
    events.log_event(
        events.CLASS_CREATED,
        teacher_id=teacher_id,
        entity="class",
        entity_id=classroom["class_id"],
        success=True,
        status_code=200,
    )
    return jsonify({"ok": True, "class": classroom})


@app.route("/api/classes/<int:class_id>", methods=["PATCH"])
@login_required
def api_update_class(class_id):
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    body = request.get_json() or {}
    name = (body.get("name") or "").strip()
    if not name:
        events.log_event(
            events.CLASS_UPDATED,
            teacher_id=teacher_id,
            entity="class",
            entity_id=class_id,
            success=False,
            status_code=400,
            error_message="invalid_class",
        )
        return jsonify({"error": "Enter a class name."}), 400
    if len(name) > 255:
        return jsonify({"error": "Keep the class name under 255 characters."}), 400
    try:
        classroom = db.update_class_name(teacher_id, class_id, name)
    except ValueError as exc:
        return _ownership_error(exc)
    except Exception:
        app.logger.exception("Could not rename class %s for teacher %s", class_id, teacher_id)
        events.log_event(
            events.CLASS_UPDATED,
            teacher_id=teacher_id,
            entity="class",
            entity_id=class_id,
            success=False,
            status_code=500,
            error_message="database_error",
        )
        return jsonify({"error": "Could not rename that class."}), 500
    events.log_event(
        events.CLASS_UPDATED,
        teacher_id=teacher_id,
        entity="class",
        entity_id=classroom["class_id"],
        success=True,
        status_code=200,
    )
    return jsonify({"ok": True, "class": classroom})


@app.route("/api/classes/<int:class_id>", methods=["DELETE"])
@login_required
def api_delete_class(class_id):
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    try:
        db.delete_class(teacher_id, class_id)
    except ValueError as exc:
        return _ownership_error(exc)
    return jsonify({"ok": True})


@app.route("/classes/<int:class_id>")
@login_required
def class_roster(class_id):
    teacher = _verified_teacher()
    if teacher is None:
        return redirect("/login")
    page = _class_page(teacher["teacher_id"], class_id)
    if page is None:
        abort(404)
    return page


@app.route("/classes/<int:class_id>/students/new")
@login_required
def new_student(class_id):
    teacher = _verified_teacher()
    if teacher is None:
        return redirect("/login")
    page = _class_page(teacher["teacher_id"], class_id, is_new=True)
    if page is None:
        abort(404)
    return page


@app.route("/classes/<int:class_id>/students/<int:student_id>")
@login_required
def student_profile(class_id, student_id):
    teacher = _verified_teacher()
    if teacher is None:
        return redirect("/login")
    student = db.find_student_for_teacher(teacher["teacher_id"], student_id)
    if student is None:
        abort(404)
    if int(student["class_id"]) != class_id:
        return redirect(f"/classes/{class_id}")
    page = _class_page(teacher["teacher_id"], class_id, student=student)
    if page is None:
        abort(404)
    return page


@app.route("/api/classes/<int:class_id>/students")
@login_required
def api_class_students(class_id):
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    classroom = db.find_class_for_teacher(teacher_id, class_id)
    if classroom is None:
        return jsonify({"error": "That class is not on your account."}), 404
    return jsonify({
        "class": classroom,
        "students": db.list_students_for_class(teacher_id, class_id),
    })


@app.route("/api/students", methods=["POST"])
@login_required
def api_create_student():
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    body = request.get_json() or {}
    try:
        class_id = int(body.get("class_id"))
    except (TypeError, ValueError):
        events.log_event(
            events.STUDENT_CREATED,
            teacher_id=teacher_id,
            success=False,
            status_code=400,
            error_message="invalid_student",
        )
        return jsonify({"error": "Choose a class for this student."}), 400
    try:
        first_name, last_name, classroom_grade, reading_level, notes = _student_fields(body)
        student = db.create_student(
            teacher_id,
            class_id,
            first_name,
            last_name,
            classroom_grade,
            reading_level,
            notes=notes,
        )
    except ValueError as exc:
        response, status = _ownership_error(exc)
        events.log_event(
            events.STUDENT_CREATED,
            teacher_id=teacher_id,
            success=False,
            status_code=status,
            error_message="not_found" if status == 404 else "invalid_student",
        )
        return response, status
    except Exception:
        app.logger.exception("Could not create student for teacher %s", teacher_id)
        events.log_event(
            events.STUDENT_CREATED,
            teacher_id=teacher_id,
            success=False,
            status_code=500,
            error_message="database_error",
        )
        return jsonify({"error": "Could not create that student."}), 500
    events.log_event(
        events.STUDENT_CREATED,
        teacher_id=teacher_id,
        entity="student",
        entity_id=student["student_id"],
        success=True,
        status_code=200,
    )
    return jsonify({"ok": True, "student": student})


@app.route("/api/students/<int:student_id>", methods=["POST"])
@login_required
def api_update_student(student_id):
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    body = request.get_json() or {}
    try:
        first_name, last_name, classroom_grade, reading_level, notes = _student_fields(body)
        student = db.update_student(
            teacher_id,
            student_id,
            first_name,
            last_name,
            classroom_grade,
            reading_level,
            notes=notes,
        )
    except ValueError as exc:
        return _ownership_error(exc)
    return jsonify({"ok": True, "student": student})


@app.route("/api/students/<int:student_id>", methods=["DELETE"])
@login_required
def api_delete_student(student_id):
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    try:
        db.delete_student(teacher_id, student_id)
    except ValueError as exc:
        return _ownership_error(exc)
    return jsonify({"ok": True})


@app.route("/api/vocab-lists", methods=["POST"])
@login_required
def api_create_vocab_list():
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    body = request.get_json() or {}
    list_name = (body.get("list_name") or "").strip()
    description = (body.get("description") or "").strip()
    words = _parse_words(body.get("words"))
    try:
        student_id = int(body.get("student_id"))
    except (TypeError, ValueError):
        events.log_event(
            events.VOCAB_LIST_CREATED,
            teacher_id=teacher_id,
            success=False,
            status_code=400,
            error_message="invalid_vocab",
        )
        return jsonify({"error": "Choose a student for this vocab."}), 400
    if not list_name:
        events.log_event(
            events.VOCAB_LIST_CREATED,
            teacher_id=teacher_id,
            success=False,
            status_code=400,
            error_message="invalid_vocab",
        )
        return jsonify({"error": "Enter a name."}), 400
    if not words:
        events.log_event(
            events.VOCAB_LIST_CREATED,
            teacher_id=teacher_id,
            success=False,
            status_code=400,
            error_message="invalid_vocab",
        )
        return jsonify({"error": "Add at least one word."}), 400
    try:
        vocab_list = db.create_vocab_list(
            teacher_id, student_id, list_name, description, words
        )
    except ValueError as exc:
        response, status = _ownership_error(exc)
        events.log_event(
            events.VOCAB_LIST_CREATED,
            teacher_id=teacher_id,
            success=False,
            status_code=status,
            error_message="not_found" if status == 404 else "invalid_vocab",
        )
        return response, status
    except Exception:
        app.logger.exception("Could not create vocab list for teacher %s", teacher_id)
        events.log_event(
            events.VOCAB_LIST_CREATED,
            teacher_id=teacher_id,
            success=False,
            status_code=500,
            error_message="database_error",
        )
        return jsonify({"error": "Could not create that vocab."}), 500
    events.log_event(
        events.VOCAB_LIST_CREATED,
        teacher_id=teacher_id,
        entity="vocabList",
        entity_id=vocab_list["vocab_list_id"],
        success=True,
        status_code=200,
    )
    return jsonify({"ok": True, "vocab_list": vocab_list})


@app.route("/api/vocab-lists/<int:vocab_list_id>/words", methods=["POST"])
@login_required
def api_add_vocab_words(vocab_list_id):
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    body = request.get_json() or {}
    words = _parse_words(body.get("words"))
    if not words:
        events.log_event(
            events.VOCAB_LIST_UPDATED,
            teacher_id=teacher_id,
            entity="vocabList",
            entity_id=vocab_list_id,
            success=False,
            status_code=400,
            error_message="invalid_vocab",
        )
        return jsonify({"error": "Add at least one word."}), 400
    try:
        added = db.add_words_to_list(teacher_id, vocab_list_id, words)
    except ValueError as exc:
        response, status = _ownership_error(exc)
        events.log_event(
            events.VOCAB_LIST_UPDATED,
            teacher_id=teacher_id,
            entity="vocabList",
            entity_id=vocab_list_id,
            success=False,
            status_code=status,
            error_message="not_found" if status == 404 else "invalid_vocab",
        )
        return response, status
    events.log_event(
        events.VOCAB_LIST_UPDATED,
        teacher_id=teacher_id,
        entity="vocabList",
        entity_id=vocab_list_id,
        success=True,
        status_code=200,
    )
    return jsonify({"ok": True, "words": added})


@app.route("/api/vocab-lists/<int:vocab_list_id>", methods=["PUT"])
@login_required
def api_update_vocab_list(vocab_list_id):
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    body = request.get_json() or {}
    list_name = (body.get("list_name") or "").strip()
    description = (body.get("description") or "").strip()
    words = _parse_words(body.get("words"))
    if not list_name or not words:
        events.log_event(
            events.VOCAB_LIST_UPDATED,
            teacher_id=teacher_id,
            entity="vocabList",
            entity_id=vocab_list_id,
            success=False,
            status_code=400,
            error_message="invalid_vocab",
        )
        if not list_name:
            return jsonify({"error": "Enter a name."}), 400
        return jsonify({"error": "Add at least one word."}), 400
    try:
        vocab_list = db.update_vocab_list(
            teacher_id, vocab_list_id, list_name, description, words
        )
    except ValueError as exc:
        response, status = _ownership_error(exc)
        events.log_event(
            events.VOCAB_LIST_UPDATED,
            teacher_id=teacher_id,
            entity="vocabList",
            entity_id=vocab_list_id,
            success=False,
            status_code=status,
            error_message="not_found" if status == 404 else "invalid_vocab",
        )
        return response, status
    events.log_event(
        events.VOCAB_LIST_UPDATED,
        teacher_id=teacher_id,
        entity="vocabList",
        entity_id=vocab_list_id,
        success=True,
        status_code=200,
    )
    return jsonify({"ok": True, "vocab_list": vocab_list})


@app.route("/api/vocab-lists/<int:vocab_list_id>", methods=["DELETE"])
@login_required
def api_delete_vocab_list(vocab_list_id):
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    try:
        db.delete_vocab_list(teacher_id, vocab_list_id)
    except ValueError as exc:
        response, status = _ownership_error(exc)
        events.log_event(
            events.VOCAB_LIST_DELETED,
            teacher_id=teacher_id,
            entity="vocabList",
            entity_id=vocab_list_id,
            success=False,
            status_code=status,
            error_message="not_found" if status == 404 else "invalid_vocab",
        )
        return response, status
    except Exception:
        app.logger.exception("Could not delete vocab list %s", vocab_list_id)
        events.log_event(
            events.VOCAB_LIST_DELETED,
            teacher_id=teacher_id,
            entity="vocabList",
            entity_id=vocab_list_id,
            success=False,
            status_code=500,
            error_message="database_error",
        )
        return jsonify({"error": "Could not delete that vocab."}), 500
    events.log_event(
        events.VOCAB_LIST_DELETED,
        teacher_id=teacher_id,
        entity="vocabList",
        entity_id=vocab_list_id,
        success=True,
        status_code=200,
    )
    return jsonify({"ok": True})


@app.route("/reading-level-corrector")
def reading_level_corrector():
    return render_template(
        "reading_level_corrector.html", active_page="reading_level"
    )


@app.route("/how-reading-level-works")
def how_reading_level_works():
    return render_template(
        "how_reading_level_works.html", active_page="how_reading_level"
    )


@app.route("/lexile-corrector")
def lexile_corrector_redirect():
    return redirect("/reading-level-corrector", code=301)


@app.route("/correct-reading-level", methods=["POST"])
def correct_reading_level():
    """Measure and repair pasted text.

    Deterministic by default: no model call unless `allow_rewrite` is set, in
    which case a failing passage escalates to the LLM rewrite pass. Unlike the
    generation route this never returns an error for a passage it could not fix
    -- a teacher is reading the output here, and a partial improvement plus an
    honest "still above band" flag is more useful than a refusal.
    """
    body = request.get_json() or {}

    text = (body.get("text") or "").strip()
    target_grade = body.get("target_grade")
    allow_rewrite = bool(body.get("allow_rewrite"))
    # Left as None when the form does not say. correct_with_rewrite treats that
    # as "assume the strict tier and warn" rather than picking the permissive
    # one, since nothing about pasted text reveals whether it is a story.
    passage_type = body.get("passage_type") or None
    protected_terms = [
        term.strip()
        for term in (body.get("protected_terms") or "").split(",")
        if term.strip()
    ]

    if not text:
        return jsonify({"error": "Enter some text to correct."}), 400
    if target_grade in (None, ""):
        return jsonify({"error": "Choose a target grade level."}), 400

    try:
        outcome = llm_pipeline.correct_with_rewrite(
            text,
            target_grade,
            protected_terms=protected_terms,
            allow_rewrite=allow_rewrite,
            passage_type=passage_type,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except ReadingLevelError as exc:
        return _json_error(exc, log="Reading level analysis is unavailable")
    except Exception as exc:
        return _json_error(exc, log="Reading level correction failed")

    result = outcome.correction
    payload = {
        "corrected_text": outcome.text,
        "reading_level": {
            "estimated_grade": round(outcome.final_score.estimated_grade, 2),
            "target_band": result.target_band.display,
            "in_band": outcome.gate_passed,
            "confidence": outcome.final_score.confidence,
        },
        "initial_reading_level": {
            "estimated_grade": round(result.initial_score.estimated_grade, 2),
            "confidence": result.initial_score.confidence,
        },
        "gate_passed": outcome.gate_passed,
        "failure_reason": outcome.failure_reason,
        "llm_rewrite_applied": outcome.llm_rewrite_applied,
    }
    if outcome.failure_reason == "rewrite_call_failed":
        payload["error"] = llm.FOUNDRY_DOWN
    return jsonify(payload)


@app.route("/segment-worksheet", methods=["POST"])
def segment_worksheet():
    """Split an uploaded worksheet into typed blocks for teacher review."""
    upload = request.files.get("worksheet")
    if upload is None or not upload.filename:
        return jsonify({"error": "Upload a .docx or .pdf worksheet."}), 400
    data = upload.read()
    if not data:
        return jsonify({"error": "That file was empty."}), 400
    use_llm = (request.form.get("use_llm") or "false").lower() == "true"
    try:
        blocks = llm_pipeline.segment_worksheet(data, upload.filename, use_llm=use_llm)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        if use_llm:
            return _json_error(exc, log="Worksheet segmentation failed")
        app.logger.exception("Worksheet segmentation failed")
        return jsonify({"error": "Could not read that worksheet."}), 500
    return jsonify({
        "blocks": [block.to_dict() for block in blocks],
        "filename": upload.filename,
    })


@app.route("/modulate-worksheet", methods=["POST"])
def modulate_worksheet():
    """Level a confirmed worksheet (passages, questions, answer choices)."""
    body = request.get_json() or {}
    blocks = body.get("blocks") or []
    target_grade = body.get("target_grade")
    worksheet_kind = (body.get("worksheet_kind") or "practice").strip().lower()
    source_material = body.get("source_material") or ""
    protected_terms = [
        term.strip()
        for term in (body.get("protected_terms") or "").split(",")
        if term.strip()
    ]
    dok_mix = body.get("dok_mix")
    if dok_mix is not None:
        try:
            dok_mix = {int(level): int(share) for level, share in dok_mix.items()}
        except (TypeError, ValueError):
            return jsonify({"error": "Custom DOK mix must be four whole percents."}), 400
        if sum(dok_mix.get(level, 0) for level in (1, 2, 3, 4)) != 100:
            return jsonify({"error": "Custom DOK mix must sum to 100."}), 400

    if not blocks:
        return jsonify({"error": "Confirm the detected blocks before continuing."}), 400
    if target_grade in (None, ""):
        return jsonify({"error": "Choose a target grade level."}), 400

    teacher = _verified_teacher()
    student_id = None
    if teacher is not None:
        try:
            student_id = _optional_student_id(teacher["teacher_id"], body.get("student_id"))
        except ValueError as exc:
            return _ownership_error(exc)

    try:
        result = llm_pipeline.modulate_worksheet(
            blocks,
            target_grade,
            source_material=source_material,
            worksheet_kind=worksheet_kind,
            dok_mix=dok_mix,
            protected_terms=protected_terms,
            allow_rewrite=bool(body.get("allow_rewrite", True)),
            passage_type=body.get("passage_type") or None,
            convert_questions=bool(body.get("convert_questions")),
            title=body.get("title") or "Worksheet",
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except ReadingLevelError as exc:
        return _json_error(exc, log="Worksheet modulation failed")
    except Exception as exc:
        return _json_error(exc, log="Worksheet modulation failed")

    if teacher is not None:
        try:
            result["generation_id"] = _stash_modulated_worksheet(
                teacher["teacher_id"], result, body, target_grade, student_id
            )
        except Exception:
            app.logger.exception("Could not hold the leveled worksheet for saving")
            result["generation_id"] = None
    return jsonify(result)


def _stash_modulated_worksheet(teacher_id, result, body, target_grade, student_id):
    expected_level = _level_number(target_grade)
    passage_grades = [row["final_grade"] for row in result.get("passages") or []]
    if passage_grades:
        true_level = _measured_level(sum(passage_grades) / len(passage_grades))
    else:
        true_level = expected_level
    achieved = result["dok"]["achieved_counts"]
    blocks = [
        {key: value for key, value in block.items() if key != "asset_base64"}
        for block in result.get("blocks") or []
    ]
    return _persist_and_stash(
        teacher_id,
        base64.b64decode(result["pdf_base64"]),
        {
            "original": False,
            "sheettype": "worksheet",
            "title": (result.get("title") or "Worksheet")[:255],
            "expectedLevel": expected_level,
            "trueLevel": true_level,
            "targetDOKLevel": None,
            "dokMix": {str(level): int(achieved.get(level, 0)) for level in (1, 2, 3, 4)},
            "phonics": None,
            "informational": (body.get("passage_type") or "") == "informational",
            "interest": "",
            "studentid": student_id,
            "vocabListid": None,
            "sourceurl": None,
            "source": "initial",
            "content": json.dumps({
                "title": result.get("title"),
                "worksheet_kind": body.get("worksheet_kind") or "practice",
                "blocks": blocks,
                "dok_after": result["dok"]["after"],
            }),
        },
    )


@app.route("/generate-leveled-passage", methods=["POST"])
def generate_leveled_passage():
    """Generate a passage and gate it on measured reading level."""
    body = request.get_json() or {}

    topic = (body.get("topic") or "").strip()
    target_grade = body.get("target_grade")
    student_interest = (body.get("student_interest") or "").strip() or None
    protected_terms = [
        term.strip()
        for term in (body.get("protected_terms") or "").split(",")
        if term.strip()
    ]

    if not topic:
        return jsonify({"error": "Enter a topic."}), 400
    if target_grade in (None, ""):
        return jsonify({"error": "Choose a target grade level."}), 400

    try:
        result = llm_pipeline.generate_leveled_passage(
            topic,
            target_grade,
            protected_terms=protected_terms,
            student_interest=student_interest,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except ReadingLevelError as exc:
        # A content-quality failure, not a server fault.
        status = 422 if exc.reason else 500
        return jsonify({"error": str(exc), "reason": exc.reason}), status
    except Exception as exc:
        return _json_error(exc, log="Leveled passage generation failed")

    return jsonify({
        "title": result["title"],
        "passage": result["passage"],
        "questions": result["questions"],
        "question_levels": result["question_levels"],
        "reading_level": result["reading_level"],
        "corrections_applied": result["corrections_applied"],
        "protected_terms_preserved": result["protected_terms_preserved"],
        "llm_rewrite_applied": result.get("llm_rewrite_applied", False),
        "naturalness": result.get("naturalness"),
    })


def _persist_and_stash(teacher_id, pdf_bytes, record):
    """Write the version now. Blob keys stay NULL until the first download."""
    generation_id = uuid.uuid4().hex
    persisted = False
    try:
        db.insert_worksheet(teacher_id, generation_id, record)
        persisted = True
    except IntegrityError:
        if db.find_worksheet_by_generation(teacher_id, generation_id) is None:
            raise
        persisted = True
    except Exception:
        app.logger.exception("Could not persist worksheet version")
        generation_id = None

    try:
        return cache.stash_pending_worksheet(
            teacher_id, pdf_bytes, record, generation_id=generation_id
        )
    except Exception:
        app.logger.exception("Could not hold the generated worksheet for saving")
        return generation_id if persisted else None


def _stash_or_none(teacher_id, pdf_bytes, record):
    return _persist_and_stash(teacher_id, pdf_bytes, record)


def _log_generation_failure(teacher_id, status_code, error_message):
    """Failed /generate. No worksheet row yet, so entity and entity id stay empty."""
    events.log_event(
        events.WORKSHEET_GENERATED,
        teacher_id=teacher_id,
        success=False,
        status_code=status_code,
        error_message=error_message,
    )


def _log_update_failure(teacher_id, status_code, error_message):
    """Failed /update-pdf. Entity stays empty when no new version was saved."""
    events.log_event(
        events.WORKSHEET_UPDATED,
        teacher_id=teacher_id,
        success=False,
        status_code=status_code,
        error_message=error_message,
    )


@app.route("/generate", methods=["POST"])
@login_required
def generate():
    teacher_id, error = _require_teacher_id()
    if error:
        return error

    is_pro = billing.has_pro_access(teacher_id)
    if not is_pro:
        try:
            if cache.worksheet_quota_used(teacher_id):
                _log_generation_failure(teacher_id, 429, "quota_exceeded")
                return jsonify({
                    "error": "Standard includes one worksheet a day. Upgrade to Pro for more.",
                }), 429
        except Exception:
            app.logger.exception("Redis quota check failed")
            _log_generation_failure(teacher_id, 503, "generation_failed")
            return jsonify({"error": "Could not check your daily worksheet limit."}), 503

    body = request.get_json() or {}

    grade = body.get("grade", "")
    reading_level = body.get("reading_level", "")
    interests = body.get("interests", "")
    focus_vocabulary = body.get("focus_vocabulary", "")
    focus_phonics = body.get("focus_phonics", "")
    dok_raw = body.get("dok_level", 1)
    question_count = llm_pipeline.parse_question_count(body.get("question_count", 5))
    if body.get("question_count") not in (None, ""):
        try:
            requested = int(body.get("question_count"))
        except (TypeError, ValueError):
            _log_generation_failure(teacher_id, 400, "invalid_request")
            return jsonify({"error": "Choose how many questions you want."}), 400
        if requested < 1 or requested > llm_pipeline.MAX_WORKSHEET_QUESTIONS:
            _log_generation_failure(teacher_id, 400, "invalid_request")
            return jsonify({"error": "Choose 1 to 8 questions."}), 400
        question_count = requested
    dok_counts = None
    dok_slots = None
    if str(dok_raw).strip().lower() == "custom":
        try:
            dok_slots = llm_pipeline.parse_dok_slots(body.get("dok_slots"), question_count)
        except ValueError as exc:
            _log_generation_failure(teacher_id, 400, "invalid_request")
            return jsonify({"error": str(exc)}), 400
        dok_counts = {level: dok_slots.count(level) for level in (1, 2, 3, 4)}
        dok_levels = [level for level in (1, 2, 3, 4) if dok_counts.get(level)]
    else:
        dok_levels = [llm_pipeline.parse_dok_level(dok_raw)]

    expected_level = _level_number(reading_level)
    if expected_level is None:
        _log_generation_failure(teacher_id, 400, "invalid_request")
        return jsonify({"error": "Please select a reading level."}), 400
    try:
        student_id = _optional_student_id(teacher_id, body.get("student_id"))
        vocab_list_id = _optional_vocab_list_id(teacher_id, body.get("vocab_list_id"))
    except ValueError as exc:
        response, status = _ownership_error(exc)
        _log_generation_failure(teacher_id, status, "not_found" if status == 404 else "invalid_request")
        return response, status

    include_image = body.get("include_image")
    if include_image is None:
        include_image = True
    else:
        include_image = bool(include_image)
    uploaded_image = _normalize_image_base64(body.get("image_base64"))
    if uploaded_image and not include_image:
        include_image = True
    if include_image and body.get("image_base64") and not uploaded_image:
        _log_generation_failure(teacher_id, 400, "invalid_request")
        return jsonify({"error": "That image upload looks invalid. Try a PNG, JPG, WEBP, or GIF."}), 400

    try:
        (
            model_data,
            pdf_bytes,
            image_base64,
            _,
            leveling,
            image_failed,
            image_error,
            audit,
        ) = llm_pipeline.generate_full_worksheet(
            grade,
            reading_level,
            interests,
            focus_vocabulary=focus_vocabulary,
            focus_phonics=focus_phonics,
            dok_level=dok_levels[0],
            question_count=question_count,
            dok_levels=dok_levels,
            dok_counts=dok_counts,
            dok_slots=dok_slots,
            include_image=include_image,
            existing_image_base64=uploaded_image or None,
        )
        if not is_pro:
            cache.mark_worksheet_used(teacher_id)

        custom = str(dok_raw).strip().lower() == "custom"
        custom_mix = (
            {str(level): dok_counts.get(level, 0) for level in (1, 2, 3, 4) if dok_counts.get(level)}
            | {"count": question_count}
            if custom
            else None
        )
        record = {
            "original": True,
            "sheettype": "worksheet",
            "title": (model_data.get("title") or "Worksheet")[:255],
            "expectedLevel": expected_level,
            "trueLevel": _measured_level(leveling["final"]["estimated_grade"]),
            "targetDOKLevel": "custom" if custom else model_data["dok_level"],
            "dokRequest": custom_mix,
            "dokMix": custom_mix,
            "phonics": _phonics_value(focus_phonics),
            "informational": False,
            "interest": (interests or "")[:255],
            "studentid": student_id,
            "vocabListid": vocab_list_id,
            "sourceurl": None,
            "source": "initial",
            "studentGradeAtGeneration": _level_number(grade),
            "content": json.dumps({
                "title": model_data.get("title"),
                "story": model_data.get("story"),
                "questions": model_data.get("questions"),
                "grade": grade,
                "reading_level": reading_level,
                "dok_level": model_data["dok_level"],
                "dok_levels": dok_levels,
                "dok_counts": dok_counts,
                "dok_slots": dok_slots,
                "question_count": question_count,
                "phonics": _phonics_value(focus_phonics),
                "focus_vocabulary": (focus_vocabulary or "").strip(),
            }),
        }
        if PERF_AUDIT_ENABLED and audit:
            record["stageMetrics"] = audit.get("stageMetrics")
            record["initialLevel"] = audit.get("initialLevel")
            record["rewriteApplied"] = audit.get("rewriteApplied")
            record["vocabMissRate"] = audit.get("vocabMissRate")
            record["phonicsMissRate"] = audit.get("phonicsMissRate")
            record["coverageDetail"] = audit.get("coverageDetail")
        generation_id = _stash_or_none(teacher_id, pdf_bytes, record)

        sheet = (
            db.find_worksheet_by_generation(teacher_id, generation_id)
            if generation_id
            else None
        )
        gen_metrics = (audit or {}).get("stageMetrics") or {}
        # Sum stage durations for the Events row when audit is on.
        total_ms = None
        total_mem = None
        if PERF_AUDIT_ENABLED and gen_metrics:
            total_ms = sum_stage_duration_ms(gen_metrics)
            for stage in gen_metrics.values():
                if isinstance(stage, dict):
                    peak = stage.get("memPeakKb")
                    if peak is not None:
                        total_mem = max(total_mem or 0, int(peak))
        if sheet is not None:
            events.log_event(
                events.WORKSHEET_GENERATED,
                teacher_id=teacher_id,
                entity="worksheet",
                entity_id=sheet["sheetid"],
                success=True,
                status_code=200,
                duration_ms=total_ms,
                mem_peak_kb=total_mem,
            )

        payload = {
            "content": model_data,
            "image_base64": image_base64,
            "pdf_base64": base64.b64encode(pdf_bytes).decode(),
            "reading_level": leveling,
            "generation_id": generation_id,
            "include_image": include_image,
            "image_failed": bool(image_failed),
            "image_error": image_error,
        }
        if PERF_AUDIT_ENABLED and audit:
            payload["perf_audit"] = {
                **audit,
                "expectedLevel": expected_level,
                "trueLevel": record["trueLevel"],
            }
            _log_generation_perf(
                generation_id,
                payload["perf_audit"],
                success=not image_failed,
            )
        return jsonify(payload)
    except Exception as exc:
        timed_out = isinstance(exc, (TimeoutError, RequestsTimeout)) or "timeout" in str(type(exc).__name__).lower()
        if timed_out:
            _log_generation_failure(teacher_id, 504, "llm_timeout")
            return jsonify({"error": llm.user_error_message(exc)}), 504
        _log_generation_failure(teacher_id, 500, "generation_failed")
        return _json_error(exc, log="Worksheet generation failed")


@app.route("/create-pdf", methods=["POST"])
@login_required
def create_pdf():
    _teacher_id, error = _require_teacher_id()
    if error:
        return error
    body = request.get_json() or {}

    try:
        llm_pipeline.validate_structure(body)
        pdf_bytes, _image = llm_pipeline.build_pdf_bytes(body, grade=body.get("grade"))
        pdf_data = llm_pipeline.normalize_model_output(body)
        pdf_path = save_worksheet_pdf(pdf_bytes, pdf_data["Title"])

        return send_file(
            pdf_path,
            mimetype="application/pdf",
            as_attachment=False,
            download_name=f"{pdf_data['Title']}.pdf",
        )
    except Exception as exc:
        return _json_error(exc, log="PDF create failed")


def _ensure_parent_version(teacher_id, generation_id, pending):
    """Return the parent version row, persisting a Redis-only leftover first."""
    parent = db.find_worksheet_by_generation(teacher_id, generation_id)
    if parent is not None:
        return parent
    if pending is None or pending.get("teacher_id") != teacher_id:
        return None
    try:
        return db.insert_worksheet(teacher_id, generation_id, pending["record"])
    except IntegrityError:
        return db.find_worksheet_by_generation(teacher_id, generation_id)
    except Exception:
        app.logger.exception("Could not persist parent worksheet version")
        return None


def _restash_edited_generation(body, pdf_bytes, source, audit=None):
    """PDF edits and image regen each write a new version row."""
    generation_id = (body.get("generation_id") or "").strip()
    teacher = _verified_teacher()
    if teacher is None or not GENERATION_ID_PATTERN.fullmatch(generation_id):
        return None
    teacher_id = teacher["teacher_id"]
    try:
        pending = cache.load_pending_worksheet(generation_id)
    except Exception:
        app.logger.exception("Could not read the pending worksheet")
        pending = None
    parent = _ensure_parent_version(teacher_id, generation_id, pending)
    if parent is None and (pending is None or pending.get("teacher_id") != teacher_id):
        return None
    record = dict((pending or {}).get("record") or {})
    if parent is not None:
        record.setdefault("expectedLevel", parent["expectedLevel"])
        record.setdefault("trueLevel", parent["trueLevel"])
        record.setdefault("targetDOKLevel", parent.get("targetDOKLevel"))
        record.setdefault("dokRequest", parent.get("dokRequest"))
        record.setdefault("sheettype", parent["sheettype"])
        record.setdefault("original", parent["original"])
        record.setdefault("informational", parent["informational"])
        record.setdefault("interest", parent.get("interest") or "")
        record.setdefault("phonics", parent.get("phonics"))
        record.setdefault("studentid", parent.get("studentid"))
        record.setdefault("vocabListid", parent.get("vocabListid"))
        record.setdefault("content", parent.get("content") or "{}")
        record["sheetid"] = parent["sheetid"]
        record["parentVersionid"] = parent["versionid"]
    content = json.loads(record.get("content") or "{}")
    old_questions = content.get("questions")
    old_story = content.get("story")
    content.update({
        "title": body.get("title"),
        "story": body.get("story"),
        "questions": body.get("questions"),
    })
    record["title"] = (body.get("title") or record.get("title") or "Worksheet")[:255]
    record["content"] = json.dumps(content)
    record["source"] = source
    if old_questions != body.get("questions"):
        record["dokMix"] = None
    if body.get("story") and body.get("story") != old_story:
        try:
            from reading_client import score_text
            record["trueLevel"] = _measured_level(score_text(body["story"]).estimated_grade)
        except Exception:
            pass
    if PERF_AUDIT_ENABLED and audit:
        record["stageMetrics"] = audit.get("stageMetrics")
        # Edits/regens do not re-run the vocab/phonics rewrite path; leave
        # coverage fields unset so charts can distinguish initial vs edit.
    return _persist_and_stash(teacher_id, pdf_bytes, record)


@app.route("/update-pdf", methods=["POST"])
@login_required
def update_pdf():
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    body = request.get_json() or {}
    image_feedback = (body.get("image_feedback") or "").strip()
    force_new_image = bool(body.get("force_new_image"))
    include_image = body.get("include_image")
    if include_image is None:
        include_image = True
    else:
        include_image = bool(include_image)
    source = "regen_image" if (image_feedback or force_new_image) else "edit"
    # Standard's daily quota is only for /generate. Edits and illustration
    # regenerations on the worksheet they already have are unlimited.

    try:
        llm_pipeline.validate_structure(body)
        existing_image = _normalize_image_base64(body.get("image_base64"))
        if body.get("image_base64") and not existing_image and not (image_feedback or force_new_image):
            _log_update_failure(teacher_id, 400, "invalid_request")
            return jsonify({"error": "That image upload looks invalid. Try a PNG, JPG, WEBP, or GIF."}), 400
        if force_new_image:
            existing_image = ""

        audit = {"stageMetrics": {}} if PERF_AUDIT_ENABLED else None
        try:
            pdf_bytes, image_base64 = llm_pipeline.build_pdf_bytes(
                body,
                image_feedback=image_feedback or None,
                existing_image_base64=existing_image or None,
                grade=body.get("grade"),
                include_image=include_image,
                audit=audit,
            )
            image_failed = False
            image_error = None
        except Exception as image_exc:
            # Keep the edited text; ask the UI whether to ship without art.
            if not include_image or source == "edit":
                raise
            app.logger.exception("Illustration failed during PDF update")
            failed_stage = getattr(image_exc, "perf_audit_image_stage", None)
            if audit is not None and failed_stage is not None:
                audit.setdefault("stageMetrics", {})["image"] = failed_stage
            pdf_bytes, image_base64 = llm_pipeline.build_pdf_bytes(
                body,
                existing_image_base64=None,
                grade=body.get("grade"),
                include_image=False,
                audit=audit,
            )
            image_failed = True
            image_error = llm.user_error_message(image_exc, "flux")

        generation_id = _restash_edited_generation(body, pdf_bytes, source, audit=audit)
        payload = {
            "content": body,
            "image_base64": image_base64,
            "pdf_base64": base64.b64encode(pdf_bytes).decode(),
            "generation_id": generation_id,
            "include_image": include_image,
            "image_failed": bool(image_failed),
            "image_error": image_error,
        }
        if PERF_AUDIT_ENABLED and audit:
            payload["perf_audit"] = audit
        return jsonify(payload)
    except Exception as exc:
        timed_out = isinstance(exc, (TimeoutError, RequestsTimeout)) or "timeout" in str(type(exc).__name__).lower()
        if timed_out:
            _log_update_failure(teacher_id, 504, "llm_timeout")
            return jsonify({"error": llm.user_error_message(exc)}), 504
        _log_update_failure(teacher_id, 500, "update_failed")
        hitting_flux = bool((body.get("image_feedback") or "").strip()) or bool(
            body.get("force_new_image")
        ) or not bool((body.get("image_base64") or "").strip())
        return _json_error(
            exc,
            resource="flux" if hitting_flux else "foundry",
            log="PDF update failed",
        )


def _log_download(teacher_id, *, success, status_code, error_message=None, version_id=None):
    events.log_event(
        events.WORKSHEET_DOWNLOADED,
        teacher_id=teacher_id,
        entity="version" if version_id is not None else None,
        entity_id=version_id,
        success=success,
        status_code=status_code,
        error_message=error_message,
    )


@app.route("/worksheets/download/<generation_id>", methods=["POST"])
@login_required
def download_worksheet(generation_id):
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    if not GENERATION_ID_PATTERN.fullmatch(generation_id):
        _log_download(teacher_id, success=False, status_code=404, error_message="not_found")
        return jsonify({"error": "Worksheet not found."}), 404
    try:
        sheet, pdf_bytes = _save_generation(teacher_id, generation_id)
    except LookupError:
        _log_download(teacher_id, success=False, status_code=404, error_message="not_found")
        return jsonify({
            "error": "This worksheet is no longer available. Generate it again to download.",
        }), 404
    except Exception as exc:
        _log_download(teacher_id, success=False, status_code=503, error_message="download_failed")
        return _json_error(
            exc,
            resource="storage",
            status=503,
            log="Worksheet save failed",
        )
    response = _pdf_response(pdf_bytes, sheet["title"], as_attachment=True)
    response.headers["X-Worksheet-Id"] = str(sheet["sheetid"])
    try:
        db.insert_download(sheet["versionid"])
    except Exception:
        app.logger.exception("Could not record download for version %s", sheet.get("versionid"))
        _log_download(
            teacher_id,
            success=False,
            status_code=500,
            error_message="download_failed",
            version_id=sheet.get("versionid"),
        )
        return response
    _log_download(
        teacher_id,
        success=True,
        status_code=200,
        version_id=sheet["versionid"],
    )
    return response


@app.route("/worksheets/<int:sheet_id>/view")
@login_required
def view_worksheet(sheet_id):
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    raw_version = (request.args.get("version") or "").strip()
    version_id = None
    if raw_version:
        try:
            version_id = int(raw_version)
        except ValueError:
            return jsonify({"error": "Choose a valid version."}), 400
    sheet = db.find_worksheet(teacher_id, sheet_id, version_id=version_id)
    if sheet is None:
        return jsonify({"error": "Worksheet not found."}), 404
    try:
        pdf_bytes = _load_version_pdf(teacher_id, sheet)
    except LookupError:
        return jsonify({
            "error": "This worksheet is no longer available. Generate it again to download.",
        }), 404
    except Exception as exc:
        return _json_error(
            exc,
            resource="storage",
            status=503,
            log=f"Worksheet blob read failed for sheet {sheet_id}",
        )
    return _pdf_response(pdf_bytes, sheet["title"], as_attachment=False)


@app.route("/worksheets/history")
@login_required
def worksheet_history():
    teacher_id, error = _require_teacher_id()
    if error:
        return redirect("/login")
    raw = [_history_item(sheet) for sheet in db.list_worksheets_for_teacher(teacher_id)]
    groups = {}
    order = []
    for item in raw:
        key = item["sheetid"]
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(item)
    for key in order:
        groups[key].sort(key=lambda row: int(row.get("versionid") or 0), reverse=True)
    sheets = [item for key in order for item in groups[key]]
    return render_template(
        "worksheet_history.html",
        active_page="history",
        worksheets=sheets,
        classes=db.list_classes_for_teacher(teacher_id),
        students=db.list_students_for_teacher(teacher_id),
        rating_min=RATING_MIN,
        rating_max=RATING_MAX,
        feedback_max=FEEDBACK_MAX_CHARS,
    )


@app.route("/api/worksheets/<int:sheet_id>/feedback", methods=["POST"])
@login_required
def api_worksheet_feedback(sheet_id):
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    body = request.get_json() or {}
    feedback = (body.get("feedback") or "").strip() or None
    if feedback and len(feedback) > FEEDBACK_MAX_CHARS:
        return jsonify({
            "error": f"Keep feedback under {FEEDBACK_MAX_CHARS} characters.",
        }), 400
    raw_rating = body.get("rating")
    rating = None
    if raw_rating not in (None, ""):
        try:
            rating = int(raw_rating)
        except (TypeError, ValueError):
            rating = 0
        if not RATING_MIN <= rating <= RATING_MAX:
            return jsonify({
                "error": f"Rating must be {RATING_MIN} through {RATING_MAX}.",
            }), 400
    generation_id = (body.get("generation_id") or "").strip() or None
    version_id = body.get("version_id") or body.get("versionid")
    defaulted = False
    if generation_id:
        version = db.find_worksheet_by_generation(teacher_id, generation_id)
        if version is None or int(version["sheetid"]) != int(sheet_id):
            return jsonify({"error": "Worksheet not found."}), 404
        version_id = version["versionid"]
    elif version_id not in (None, ""):
        try:
            version_id = int(version_id)
        except (TypeError, ValueError):
            return jsonify({"error": "Choose a valid version."}), 400
    else:
        version = db.latest_downloaded_version(teacher_id, sheet_id)
        if version is None:
            return jsonify({"error": "Worksheet not found."}), 404
        version_id = version["versionid"]
        defaulted = True
    sheet = db.update_worksheet_feedback(
        teacher_id, sheet_id, feedback, rating, version_id=version_id
    )
    if sheet is None:
        return jsonify({"error": "Worksheet not found."}), 404
    return jsonify({
        "ok": True,
        "feedback": sheet["feedback"] or "",
        "rating": sheet["rating"],
        "generation_id": sheet.get("generationid"),
        "defaulted_to_latest_download": defaulted,
    })


def _posthog_template_vars():
    """Browser PostHog snippet config. Empty key disables the snippet."""
    key = (os.getenv("POSTHOG_KEY") or "").strip()
    host = (os.getenv("POSTHOG_HOST") or "https://us.i.posthog.com").strip()
    vars_ = {
        "posthog_key": key or None,
        "posthog_host": host,
        "posthog_distinct_id": None,
        "posthog_email": None,
        "posthog_name": None,
        "posthog_reset": request.args.get("ph_reset") == "1",
    }
    data = _load_auth_session()
    if data:
        vars_["posthog_distinct_id"] = str(data.get("teacher_id"))
        vars_["posthog_email"] = data.get("teacher_email") or None
        vars_["posthog_name"] = data.get("teacher_name") or None
        vars_["posthog_reset"] = False
    return vars_


@app.context_processor
def inject_nav():
    """Nav + account chrome. Teacher fields come from Redis auth, not Flask session."""
    data = _load_auth_session()
    teacher_id = None
    teacher_name = ""
    if data:
        try:
            teacher_id = int(data.get("teacher_id") or 0) or None
        except (TypeError, ValueError):
            teacher_id = None
        teacher_name = (data.get("teacher_name") or "").strip()
    empty = {
        "teacher_id": None,
        "teacher_name": "",
        "nav_recent": [],
        "nav_classes": [],
        "has_pro_access": False,
        "is_paid_pro": False,
        "pilot_badge": None,
        "survey_pending_count": 0,
        **_posthog_template_vars(),
    }
    if not teacher_id:
        return empty
    if not teacher_name:
        try:
            teacher = db.find_teacher_by_id(teacher_id)
            if teacher:
                teacher_name = f"{teacher['first_name']} {teacher['last_name']}".strip()
        except Exception:
            app.logger.exception("Could not load teacher name for nav %s", teacher_id)
    recent = []
    classes = []
    has_pro = False
    paid = False
    badge = None
    survey_pending = 0
    try:
        recent = [_history_item(sheet) for sheet in db.list_downloaded_versions(teacher_id, limit=5)]
    except Exception:
        app.logger.exception("Could not load recent worksheets for teacher %s", teacher_id)
    try:
        classes = db.list_classes_for_teacher(teacher_id)
    except Exception:
        app.logger.exception("Could not load classes for teacher %s", teacher_id)
    try:
        has_pro = billing.has_pro_access(teacher_id)
        paid = billing.is_paid_pro(teacher_id)
        pilot = db.active_pilot_for_teacher(teacher_id)
        if pilot:
            ends = pilot["endTime"].date().isoformat()
            badge = f"Pilot: {pilot['name']} · through {ends}"
    except Exception:
        app.logger.exception("Could not load access for teacher %s", teacher_id)
    try:
        survey_pending = db.pending_survey_count(teacher_id)
    except Exception:
        app.logger.exception("Could not load survey badge for teacher %s", teacher_id)
    return {
        "teacher_id": teacher_id,
        "teacher_name": teacher_name,
        "nav_recent": recent,
        "nav_classes": classes,
        "has_pro_access": has_pro,
        "is_paid_pro": paid,
        "pilot_badge": badge,
        "survey_pending_count": survey_pending,
        **_posthog_template_vars(),
    }


@app.route("/api/admin/events")
@login_required
def api_admin_events():
    """Admin Events list including durationMs / memPeakKb (non-prod useful)."""
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    # No separate admin role yet — verified teachers can inspect; gate metrics
    # display via PERF_AUDIT_ENABLED on the client/consumer.
    import admin_metrics

    try:
        limit = min(int(request.args.get("limit") or 100), 500)
        offset = max(int(request.args.get("offset") or 0), 0)
    except ValueError:
        return jsonify({"error": "Invalid limit or offset."}), 400
    rows = admin_metrics.list_events_with_timing(limit=limit, offset=offset)
    if not PERF_AUDIT_ENABLED:
        for row in rows:
            row.pop("durationMs", None)
            row.pop("memPeakKb", None)
    return jsonify({"events": rows, "perf_audit_enabled": PERF_AUDIT_ENABLED})


@app.route("/api/admin/versions/<int:version_id>/perf")
@login_required
def api_admin_version_perf(version_id):
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    import admin_metrics

    detail = admin_metrics.version_perf_detail(version_id)
    if detail is None:
        return jsonify({"error": "Version not found."}), 404
    if not PERF_AUDIT_ENABLED:
        return jsonify({"perf_audit_enabled": False, "version": None})
    return jsonify({"perf_audit_enabled": True, "version": detail})


@app.route("/api/admin/perf/charts")
@login_required
def api_admin_perf_charts():
    teacher_id, error = _require_teacher_id()
    if error:
        return error
    import admin_metrics

    filters = {
        "date_from": request.args.get("from"),
        "date_to": request.args.get("to"),
        "app_version": request.args.get("app_version"),
    }
    return jsonify(admin_metrics.charts_bundle(**filters))


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    port = int(os.getenv("PORT", "5000"))
    debug = os.getenv("FLASK_DEBUG", "true").lower() == "true"
    app.run(host="0.0.0.0", debug=debug, port=port)
