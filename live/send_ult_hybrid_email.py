"""
send_ult_hybrid_email.py - Gmail sender for the Ult-Hybrid notification.

Cross-platform (works in the ult-hybrid-paper Docker container on the NAS
and on Windows). Uses Python's stdlib smtplib - no extra dependencies.

Credentials are read from the EMAIL_APP_PASS environment variable, falling
back to live/.env (git-ignored, same pattern as the Alpaca keys). When no
password is configured the script exits 2 (not configured) instead of
failing the monthly run.

Usage:
    python live/send_ult_hybrid_email.py
"""

import os
import smtplib
import sys
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "live"))

import alpaca_paper as ap  # noqa: E402  (load_env + LOG_DIR)

LOG_DIR = ap.LOG_DIR
FROM = "richtopia@gmail.com"
TO = "richtopia@gmail.com"
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587


def log(msg, level="INFO"):
    line = "%s [%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                           level, msg)
    print(line)
    with open(LOG_DIR / "email.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def main():
    ap.load_env()
    password = os.environ.get("EMAIL_APP_PASS")
    if not password:
        log("EMAIL_APP_PASS not configured - add it to live/.env (git-"
            "ignored) or set it as an environment variable", "WARN")
        return 2

    html_file = LOG_DIR / "ult_hybrid_email.html"
    txt_file = LOG_DIR / "ult_hybrid_email.txt"
    subject_file = LOG_DIR / "ult_hybrid_email_subject.txt"
    if not html_file.exists():
        log("no email content at %s - run ult_hybrid_email.py first"
            % html_file, "ERROR")
        return 1
    subject = (subject_file.read_text(encoding="utf-8").strip()
               if subject_file.exists() else "Ult-Hybrid Update")
    html = html_file.read_text(encoding="utf-8")
    text = (txt_file.read_text(encoding="utf-8")
            if txt_file.exists() else subject)

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = FROM
    msg["To"] = TO
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))

    try:
        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30)
        server.ehlo()
        server.starttls()
        server.ehlo()
        server.login(FROM, password)
        server.sendmail(FROM, [TO], msg.as_string())
        server.quit()
    except smtplib.SMTPAuthenticationError as exc:
        log("Gmail rejected the app password (check it was created for "
            "richtopia@gmail.com): %s" % exc, "ERROR")
        return 1
    except Exception as exc:
        log("send failed: %s" % exc, "ERROR")
        return 1

    log("email sent to %s (%s)" % (TO, subject))
    return 0


if __name__ == "__main__":
    sys.exit(main())
