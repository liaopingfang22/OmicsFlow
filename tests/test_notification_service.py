"""Offline tests for the notification service (no network, dry-run first).

Covers the data-ingestion e-mail contract:

* 数据下机后邮件通知送样人 (dry-run outbox, .eml + JSONL log, no SMTP calls);
* 报告必须人工审核签发后才发给送样人 (report_status guard);
* 运营负责人邮箱从样本表邮箱列读取 (recipients_from_sample_rows);
* SMTP credentials only ever come from env vars / explicit arguments.
"""
from __future__ import annotations

import email as email_mod
import json
from email import policy

import pytest

from omicsflow.services import notification
from omicsflow.services.notification import (
    EmailNotifier,
    NotificationError,
    recipients_from_sample_rows,
    render_template,
)


def make_notifier(tmp_path, **kwargs) -> EmailNotifier:
    return EmailNotifier(mode="dry_run", outbox_dir=tmp_path / "outbox", **kwargs)


def read_eml(path) -> email_mod.message.EmailMessage:
    return email_mod.message_from_bytes(path.read_bytes(), policy=policy.default)


# --------------------------------------------------------------- dry-run data


def test_dry_run_data_ready_writes_eml_and_log(tmp_path, monkeypatch):
    def _no_network(*args, **kwargs):  # dry-run must never open a socket
        raise AssertionError("dry-run mode attempted an SMTP connection")

    monkeypatch.setattr(notification.smtplib, "SMTP", _no_network)
    monkeypatch.setattr(notification.smtplib, "SMTP_SSL", _no_network)

    notifier = make_notifier(tmp_path)
    record = notifier.notify_data_ready(
        recipients=" submitter@example.com ; c2@example.com ",
        run_name="20261219_G99_A1",
        sequencer_model="G99",
        sample_count=3,
        run_dir="/data/runs/20261219_G99_A1",
    )

    assert record["status"] == "dry_run"
    assert record["recipients"] == ["submitter@example.com", "c2@example.com"]
    outbox = tmp_path / "outbox"
    emls = sorted(outbox.glob("*.eml"))
    assert len(emls) == 1
    assert emls[0] == tmp_path / "outbox" / record["path"].split("/")[-1]

    msg = read_eml(emls[0])
    assert "20261219_G99_A1" in msg["Subject"]
    assert msg["To"] == "submitter@example.com, c2@example.com"
    body = msg.get_content()
    assert "20261219_G99_A1" in body
    assert "G99" in body

    log = json.loads((outbox / "send_log.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert log["kind"] == "data_ready"
    assert log["status"] == "dry_run"
    assert log["recipients"] == ["submitter@example.com", "c2@example.com"]


def test_chinese_subject_and_body_survive_utf8_roundtrip(tmp_path):
    notifier = make_notifier(tmp_path)
    record = notifier.notify_data_ready(
        recipients="submitter@example.com",
        run_name="运行测试-01",
        note="请核对样本清单",
    )
    msg = read_eml(tmp_path / "outbox" / record["path"].split("/")[-1])
    assert msg["Subject"] == "【OmicsFlow】下机数据就绪通知：运行测试-01"
    assert "请核对样本清单" in msg.get_content()


# ------------------------------------------------------------- report sign-off


def test_report_email_refused_unless_approved(tmp_path):
    notifier = make_notifier(tmp_path)
    for status in ("draft", "pending_review", "", "approved_by_nobody"):
        with pytest.raises(NotificationError, match="forbidden"):
            notifier.notify_report_issued(
                recipients="submitter@example.com",
                project_name="项目甲",
                report_id="RPT-001",
                reviewer="审核员",
                issued_at="2026-12-19 10:00:00",
                report_status=status,
            )
    assert not (tmp_path / "outbox").exists()  # nothing rendered or logged


def test_report_email_sent_only_after_approval(tmp_path):
    notifier = make_notifier(tmp_path)
    record = notifier.notify_report_issued(
        recipients="submitter@example.com",
        project_name="项目甲",
        report_id="RPT-2026-0001",
        reviewer="张三",
        issued_at="2026-12-19 10:00:00",
        report_path="/reports/RPT-2026-0001.pdf",
        report_status="approved",
    )
    msg = read_eml(tmp_path / "outbox" / record["path"].split("/")[-1])
    assert "项目甲" in msg["Subject"]  # 规格A(宙斯拍板): 主题=项目名, 报告编号在正文
    body = msg.get_content()
    assert "RPT-2026-0001" in body
    assert "张三" in body
    assert "2026-12-19 10:00:00" in body
    assert "/reports/RPT-2026-0001.pdf" in body


# ------------------------------------------------------------------ recipients


def test_recipients_from_sample_rows_reads_email_column():
    rows = [
        {"sample_id": "S1", "email": "ops@example.com"},
        {"sample_id": "S2", "email": None},  # blank skipped
        {"sample_id": "S3", "email": "ops@example.com; alt@example.com"},
        {"sample_id": "S4", "email": "  dup@example.com  "},
        {"sample_id": "S5", "email": "dup@example.com"},  # duplicate removed
    ]
    assert recipients_from_sample_rows(rows) == [
        "ops@example.com",
        "alt@example.com",
        "dup@example.com",
    ]


def test_recipients_from_sample_rows_rejects_bad_data():
    with pytest.raises(NotificationError, match="row 2"):
        recipients_from_sample_rows([{"email": "a@example.com"}, {"email": "bad-address"}])
    with pytest.raises(NotificationError, match="no e-mail"):
        recipients_from_sample_rows([{"email": ""}, {"email": None}, {"other": "x"}])
    with pytest.raises(NotificationError, match="phone"):
        recipients_from_sample_rows([{"phone": "13800000000"}], column="phone")


# --------------------------------------------------------------- smtp plumbing


def test_smtp_mode_requires_host_and_sender(tmp_path, monkeypatch):
    monkeypatch.delenv(notification.ENV_SMTP_HOST, raising=False)
    monkeypatch.delenv(notification.ENV_SENDER, raising=False)
    with pytest.raises(NotificationError, match="smtp mode requires"):
        EmailNotifier(mode="smtp", outbox_dir=tmp_path / "o")

    monkeypatch.setenv(notification.ENV_SMTP_HOST, "smtp.example.com")
    with pytest.raises(NotificationError, match="smtp mode requires"):
        EmailNotifier(mode="smtp", outbox_dir=tmp_path / "o")

    monkeypatch.setenv(notification.ENV_SENDER, "ops@example.com")
    notifier = EmailNotifier(mode="smtp", outbox_dir=tmp_path / "o")
    assert notifier.smtp_host == "smtp.example.com"
    assert notifier.sender == "ops@example.com"


def test_smtp_mode_sendmail_payload(tmp_path, monkeypatch):
    captured = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            captured["conn"] = (host, port)
            captured["logged_in"] = False
            captured["starttls"] = False

        def starttls(self):
            captured["starttls"] = True

        def login(self, user, password):
            captured["logged_in"] = (user, password)

        def sendmail(self, from_addr, to_addrs, payload):
            captured["from"] = from_addr
            captured["to"] = list(to_addrs)
            captured["payload"] = payload
            return {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(notification.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(notification.smtplib, "SMTP_SSL", FakeSMTP)

    notifier = EmailNotifier(
        mode="smtp",
        outbox_dir=tmp_path / "o",
        smtp_host="smtp.test.local",
        smtp_port=587,
        smtp_user="user",
        smtp_password="secret-not-in-code",
        sender="ops@example.com",
    )
    record = notifier.send(
        subject="测试主题",
        body="测试正文",
        recipients=["a@example.com", "b@example.com"],
        kind="data_ready",
    )
    assert record["status"] == "sent"
    assert captured["conn"] == ("smtp.test.local", 587)
    assert captured["starttls"] is True
    assert captured["logged_in"] == ("user", "secret-not-in-code")
    assert captured["from"] == "ops@example.com"
    assert captured["to"] == ["a@example.com", "b@example.com"]
    parsed = email_mod.message_from_bytes(captured["payload"], policy=policy.default)
    assert parsed["Subject"] == "测试主题"
    assert "测试正文" in parsed.get_content()

    # credentials live in the notifier instance, never in the payload/log
    log_line = (tmp_path / "o" / "send_log.jsonl").read_text(encoding="utf-8")
    assert "secret-not-in-code" not in log_line


def test_smtp_failure_raises_notification_error(tmp_path, monkeypatch):
    import smtplib as real_smtplib

    class BrokenSMTP:
        def __init__(self, *args, **kwargs):
            raise real_smtplib.SMTPConnectError(421, "connection refused")

    monkeypatch.setattr(notification.smtplib, "SMTP", BrokenSMTP)
    notifier = EmailNotifier(
        mode="smtp",
        outbox_dir=tmp_path / "o",
        smtp_host="smtp.test.local",
        sender="ops@example.com",
    )
    with pytest.raises(NotificationError, match="smtp delivery failed"):
        notifier.send(subject="s", body="b", recipients="a@example.com")


# ------------------------------------------------------------- config fallback


def test_env_fallback_config(tmp_path, monkeypatch):
    monkeypatch.setenv(notification.ENV_MODE, "dry_run")
    monkeypatch.setenv(notification.ENV_OUTBOX, str(tmp_path / "envout"))
    notifier = EmailNotifier()
    assert notifier.mode == "dry_run"
    assert notifier.outbox_dir == tmp_path / "envout"

    record = notifier.notify_data_ready(recipients="x@example.com", run_name="R1")
    assert (tmp_path / "envout" / record["path"].split("/")[-1]).exists()


def test_unknown_mode_rejected(tmp_path):
    with pytest.raises(NotificationError, match="unknown notify mode"):
        EmailNotifier(mode="carrier_pigeon", outbox_dir=tmp_path / "o")


# --------------------------------------------------------------- misc guards


def test_render_template_strict_placeholders():
    assert render_template("hi {name}", {"name": "张三"}) == "hi 张三"
    with pytest.raises(NotificationError, match="missing template fields"):
        render_template("hi {name} {age}", {"name": "张三"})


def test_send_validates_subject_body_and_recipients(tmp_path):
    notifier = make_notifier(tmp_path)
    with pytest.raises(NotificationError, match="subject"):
        notifier.send(subject="  ", body="b", recipients="a@example.com")
    with pytest.raises(NotificationError, match="body"):
        notifier.send(subject="s", body="", recipients="a@example.com")
    with pytest.raises(NotificationError, match="recipients"):
        notifier.send(subject="s", body="b", recipients=["not-an-email"])
    with pytest.raises(NotificationError, match="recipients"):
        notifier.send(subject="s", body="b", recipients=[])
    assert notifier.read_send_log() == []


def test_read_send_log_limit(tmp_path):
    notifier = make_notifier(tmp_path)
    for i in range(3):
        notifier.notify_data_ready(recipients="a@example.com", run_name=f"R{i}")
    records = notifier.read_send_log()
    assert len(records) == 3
    assert [r["subject"].split("：")[-1] for r in records] == ["R0", "R1", "R2"]
    assert len(notifier.read_send_log(limit=2)) == 2
    assert notifier.read_send_log(limit=2)[0]["subject"].endswith("R1")
