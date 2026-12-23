#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""发邮件: python sendmail.py --to x@y --subject S --body B
SMTP 配置走环境变量 SMTP_HOST/SMTP_PORT/SMTP_USER/SMTP_PASS (腾讯企业邮箱 smtp.exmail.qq.com:465)
未配置 SMTP_USER/SMTP_PASS 时静默跳过(返回 rc=0)。
"""
import argparse, os, smtplib, ssl, sys
from email.header import Header
from email.mime.text import MIMEText


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--to", required=True)
    ap.add_argument("--subject", required=True)
    ap.add_argument("--body", required=True)
    a = ap.parse_args()
    if not os.getenv("SMTP_USER") or not os.getenv("SMTP_PASS"):
        print("smtp not configured, skip", flush=True)
        return
    deliver(a.to, a.subject, a.body)
    print("email sent to", a.to, flush=True)


class MailRejected(RuntimeError):
    pass


def deliver(to, subject, body, *, before_send=lambda: None, message_id=None):
    """Report missing configuration or explicit rejection. Never retry ambiguous DATA."""
    host = os.getenv("SMTP_HOST") or "smtp.exmail.qq.com"
    port = int(os.getenv("SMTP_PORT") or "465")
    user, pwd = os.getenv("SMTP_USER"), os.getenv("SMTP_PASS")
    if not user or not pwd:
        raise ValueError("未配置物流发信邮箱 SMTP_USER / SMTP_PASS")
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = user
    msg["To"] = to
    if message_id:
        msg["Message-ID"] = f"<{message_id}@{user.rsplit('@', 1)[-1]}>"
    raw = msg.as_string()
    with smtplib.SMTP_SSL(host, port, timeout=30, context=ssl.create_default_context()) as client:
        client.login(user, pwd)
        before_send()
        try:
            if client.sendmail(user, [to], raw):
                raise MailRejected("SMTP rejected recipient")
        except (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused) as exc:
            raise MailRejected("SMTP rejected notification") from exc


if __name__ == "__main__":
    main()
