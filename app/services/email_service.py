import base64
import json
import os
import re
import smtplib
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from dotenv import load_dotenv

load_dotenv(override=True)  # .env always wins, so changes apply after a restart

# ---------------------------------------------------------------------------
# Email safety net
#   * Every email is tried straight away.
#   * If it fails, it is saved in the email_outbox table and tried again
#     5, 10 and 15 minutes later (EMAIL_RETRY_MINUTES in .env).
#   * If it still fails, the admin bell shows "Email could not be sent",
#     linked to the order, so it can be re-sent with "Resend".
#   * Logs only ever say "sent" when the email really went out.
# Optional: BREVO_API_KEY in .env sends through Brevo instead of Gmail
# (needed on hosts that block Gmail sending). Gmail is used if Brevo fails.
# ---------------------------------------------------------------------------

RETRY_MINUTES = [5, 10, 15]


def _retry_minutes():
    raw = os.getenv("EMAIL_RETRY_MINUTES", "")
    try:
        mins = [int(x) for x in raw.split(",") if x.strip()]
        return mins or RETRY_MINUTES
    except ValueError:
        return RETRY_MINUTES


class EmailService:
    def __init__(self, host=None, port=None, username=None, password=None, from_email=None, from_name=None):
        self.host = host or os.getenv("EMAIL_HOST", "smtp.gmail.com")
        self.port = int(port or os.getenv("EMAIL_PORT", 587))
        self.username = (username or os.getenv("EMAIL_USERNAME") or "").strip() or None
        # Gmail app passwords never contain spaces - ignore any that were typed in
        self.password = (password or os.getenv("EMAIL_PASSWORD") or "").replace(" ", "") or None
        self.from_email = from_email or os.getenv("EMAIL_FROM", "ephymucira@gmail.com")
        self.from_name = from_name or os.getenv("EMAIL_FROM_NAME", "HoneyBiz")
        # Where customer replies go (can differ from the sending address)
        self.reply_to = (os.getenv("REPLY_TO_EMAIL") or "").strip()
        self.brevo_key = (os.getenv("BREVO_API_KEY") or "").strip()
        self.last_error = None

        if not self.brevo_key and (not self.username or not self.password):
            print("Warning: EMAIL_USERNAME or EMAIL_PASSWORD not set. Email sending will fail.")

    # ------------------------------------------------------------ delivery
    def _send_smtp(self, to_email, subject, body, is_html, attachments):
        msg = MIMEMultipart()
        msg['From'] = f"{self.from_name} <{self.from_email}>"
        msg['To'] = to_email
        msg['Subject'] = subject
        if self.reply_to:
            msg['Reply-To'] = self.reply_to
        msg.attach(MIMEText(body, "html" if is_html else "plain"))
        for filename, data, subtype in (attachments or []):
            part = MIMEApplication(data, _subtype=subtype)
            part.add_header("Content-Disposition", "attachment", filename=filename)
            msg.attach(part)
        with smtplib.SMTP(self.host, self.port, timeout=30) as server:
            server.starttls()
            # pyrefly: ignore [bad-argument-type]
            server.login(self.username, self.password)
            server.send_message(msg)

    def _send_brevo(self, to_email, subject, body, is_html, attachments):
        payload = {
            "sender": {"name": self.from_name, "email": self.from_email},
            "to": [{"email": to_email}],
            "subject": subject,
            ("htmlContent" if is_html else "textContent"): body,
        }
        if self.reply_to:
            payload["replyTo"] = {"email": self.reply_to}
        if attachments:
            payload["attachment"] = [
                {"name": filename, "content": base64.b64encode(data).decode()}
                for filename, data, _subtype in attachments
            ]
        req = urllib.request.Request(
            "https://api.brevo.com/v3/smtp/email",
            data=json.dumps(payload).encode(),
            headers={"api-key": self.brevo_key, "Content-Type": "application/json",
                     "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                if resp.status >= 300:
                    raise RuntimeError(f"Brevo answered {resp.status}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:200]
            raise RuntimeError(f"Brevo answered {e.code}: {detail}")

    def _deliver(self, to_email, subject, body, is_html, attachments):
        """One attempt (Brevo first if set up, then Gmail). True if it went out."""
        errors = []
        if self.brevo_key:
            try:
                self._send_brevo(to_email, subject, body, is_html, attachments)
                return True
            except Exception as e:
                errors.append(f"Brevo: {e}")
        if self.username and self.password:
            try:
                self._send_smtp(to_email, subject, body, is_html, attachments)
                return True
            except Exception as e:
                errors.append(f"Gmail: {e}")
        elif not self.brevo_key:
            errors.append("no email settings (EMAIL_USERNAME / EMAIL_PASSWORD)")
        self.last_error = "; ".join(errors) or "unknown error"
        return False

    # ------------------------------------------------------------ public API
    def send_email(self, to_email, subject, body, is_html=False, attachments=None, retry=True):
        """attachments: optional list of (filename, bytes, subtype) e.g. ('receipt.pdf', data, 'pdf').
        Returns True only if the email really went out now. A failed email is
        saved and retried automatically (retry=False skips that)."""
        if self._deliver(to_email, subject, body, is_html, attachments):
            print(f"Email sent successfully to {to_email}: {subject}")
            return True
        print(f"Failed to send email to {to_email} ({subject}): {self.last_error}")
        if retry:
            _save_for_retry(to_email, subject, body, is_html, attachments, self.last_error)
        return False

    def send_html_email(self, to_email, subject, html_body, attachments=None, retry=True):
        return self.send_email(to_email, subject, html_body, is_html=True, attachments=attachments, retry=retry)


# ---------------------------------------------------------------------------
# Outbox (failed emails waiting to be retried)
# ---------------------------------------------------------------------------

def _session():
    from app.database import get_db
    gen = get_db()
    return gen, next(gen)


def _text(sql):
    from sqlalchemy import text
    return text(sql)


def _save_for_retry(to_email, subject, body, is_html, attachments, error):
    gen = db = None
    try:
        gen, db = _session()
        att = json.dumps([[f, base64.b64encode(d).decode(), s] for f, d, s in (attachments or [])])
        db.execute(_text(
            "INSERT INTO email_outbox (to_email, subject, body, is_html, attachments, attempts, "
            "status, last_error, created_at, next_try_at) VALUES (:to, :subject, :body, :html, :att, 1, "
            "'retrying', :err, :now, :next)"),
            {"to": to_email, "subject": subject, "body": body, "html": 1 if is_html else 0,
             "att": att, "err": (error or "")[:500], "now": datetime.utcnow(),
             "next": datetime.utcnow() + timedelta(minutes=_retry_minutes()[0])})
        db.commit()
        print(f"[Email] Saved for retry: {to_email} ({subject})")
    except Exception as e:
        print(f"[Email] Could not save failed email for retry: {e}")
        try:
            db and db.rollback()
        except Exception:
            pass
    finally:
        if gen:
            gen.close()


def _order_id_in(subject):
    m = re.search(r"\bORD-[A-Z0-9]{6,}\b", subject or "")
    return m.group(0) if m else None


def _tell_admin(db, to_email, subject, error):
    """Bell notification for an email that could not be sent at all."""
    try:
        from app.services.notification_service import NotificationService
        order_id = _order_id_in(subject)
        NotificationService(db).create_notification(
            title="Email could not be sent" + (f" - {order_id}" if order_id else ""),
            message=(f'"{subject}" to {to_email} failed after several tries ({(error or "")[:150]}). '
                     + ("Open the order and click Resend confirmation email once email works."
                        if order_id else "Please contact the recipient directly.")),
            notification_type="email_failed",
            priority="high",
            related_entity="Order" if order_id else None,
            related_id=order_id,
        )
    except Exception as e:
        print(f"[Email] Could not create the failed-email notification: {e}")


def retry_pending_emails():
    """Try every saved email whose time has come. Returns (sent, gave_up)."""
    sent = gave_up = 0
    gen = db = None
    try:
        gen, db = _session()
        rows = db.execute(_text(
            "SELECT id, to_email, subject, body, is_html, attachments, attempts FROM email_outbox "
            "WHERE status = 'retrying' AND next_try_at <= :now ORDER BY id"),
            {"now": datetime.utcnow()}).fetchall()
        if not rows:
            return 0, 0
        service = EmailService()
        plan = _retry_minutes()
        for row in rows:
            oid, to_email, subject, body, is_html, att, attempts = row
            # claim the row first, so two app processes never send the same email twice
            claimed = db.execute(_text("UPDATE email_outbox SET status='sending' "
                                       "WHERE id=:id AND status='retrying'"), {"id": oid})
            db.commit()
            if claimed.rowcount != 1:
                continue
            attachments = [(f, base64.b64decode(d), s) for f, d, s in json.loads(att or "[]")]
            attempts = int(attempts or 0) + 1
            if service._deliver(to_email, subject, body, bool(is_html), attachments):
                db.execute(_text("UPDATE email_outbox SET status='sent', attempts=:a, sent_at=:now "
                                 "WHERE id=:id"), {"a": attempts, "now": datetime.utcnow(), "id": oid})
                db.commit()
                sent += 1
                print(f"[Email] Retry worked - email sent to {to_email}: {subject}")
            elif attempts > len(plan):
                db.execute(_text("UPDATE email_outbox SET status='failed', attempts=:a, last_error=:e "
                                 "WHERE id=:id"), {"a": attempts, "e": (service.last_error or "")[:500], "id": oid})
                db.commit()
                gave_up += 1
                print(f"[Email] Gave up on email to {to_email} ({subject}) after {attempts} tries")
                _tell_admin(db, to_email, subject, service.last_error)
            else:
                wait = plan[min(attempts - 1, len(plan) - 1)]
                db.execute(_text("UPDATE email_outbox SET status='retrying', attempts=:a, last_error=:e, "
                                 "next_try_at=:n WHERE id=:id"),
                           {"a": attempts, "e": (service.last_error or "")[:500],
                            "n": datetime.utcnow() + timedelta(minutes=wait), "id": oid})
                db.commit()
                print(f"[Email] Retry {attempts - 1} failed for {to_email}; next try in {wait} min")
    except Exception as e:
        print(f"[Email] Retry run failed: {e}")
        try:
            db and db.rollback()
        except Exception:
            pass
    finally:
        if gen:
            gen.close()
    return sent, gave_up


def _release_stuck():
    """Emails left half-way ('sending') by a restart go back in the queue."""
    gen = None
    try:
        gen, db = _session()
        db.execute(_text("UPDATE email_outbox SET status='retrying' WHERE status='sending'"))
        db.commit()
    except Exception as e:
        print(f"[Email] Could not release stuck emails: {e}")
    finally:
        if gen:
            gen.close()


_worker_started = False


def start_retry_worker(check_every_seconds=60):
    """Background thread that retries failed emails. Started once by the app."""
    global _worker_started
    if _worker_started or os.getenv("EMAIL_RETRY_WORKER", "on").lower() in ("off", "0", "false", "no"):
        return
    _worker_started = True

    def loop():
        time.sleep(30)
        _release_stuck()
        while True:
            retry_pending_emails()
            time.sleep(check_every_seconds)

    threading.Thread(target=loop, name="email-retry", daemon=True).start()
    print("[Email] Retry worker started")


# Start retrying failed emails as soon as the app loads this module
start_retry_worker()
