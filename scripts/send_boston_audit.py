#!/usr/bin/env python3
"""Send the Boston Metro audit email."""

import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

# Read the HTML report
with open("boston_audit_report.html", "r") as f:
    email_html = f.read()

gmail_address = os.environ.get("GMAIL_ADDRESS")
gmail_password = os.environ.get("GMAIL_APP_PASSWORD")
admin_email = os.environ.get("ADMIN_EMAIL", "aaron.guggenheim@gmail.com")

if not gmail_address or not gmail_password:
    print("✗ Gmail credentials not configured")
    print("Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD environment variables")
    exit(1)

print(f"Sending Boston Metro audit report to {admin_email}...")

try:
    msg = MIMEMultipart("alternative")
    msg["From"] = gmail_address
    msg["To"] = admin_email
    msg["Subject"] = "Boston Metro Districts - Audit Report"
    msg.attach(MIMEText(email_html, "html"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(gmail_address, gmail_password)
        server.sendmail(gmail_address, admin_email, msg.as_string())

    print("✓ Audit report sent!")
except Exception as exc:
    print(f"✗ Failed to send email: {exc}")
