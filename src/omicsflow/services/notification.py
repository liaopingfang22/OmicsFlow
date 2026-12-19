"""E-mail notification service for OmicsFlow data ingestion.

Data-ingestion module (样本表同步 / 下机数据校验 / 邮件通知). It covers the
two notifications the platform owes the sample submitter:

* ``notify_data_ready``    -- 数据下机后邮件通知送样人
* ``notify_report_issued`` -- 分析报告人工审核签发后发给送样人

Hard rules are enforced in code, not left to the caller:

* a report e-mail is refused unless the caller passes the signed-off state
  (报告必须人工审核签发后才发给送样人);
* recipients come from the caller -- the operations e-mail is read from the
  sample-table e-mail column via :func:`recipients_from_sample_rows`,
  nothing is hard-coded here;
* SMTP credentials are read only from environment variables, never stored in
  code or in files committed to the repository.

The default mode is ``dry_run``: messages are rendered to ``.eml`` files plus
a JSONL send log under an outbox directory and nothing touches the network.
Real sending requires ``mode="smtp"`` plus a configured SMTP host, so tests
and laptops stay offline by default.
"""
from __future__ import annotations

import json
import logging
import os
import re
import smtplib
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Iterable, Optional, Union

logger = logging.getLogger("omicsflow.notification")

ENV_MODE = "OMICSFLOW_NOTIFY_MODE"
ENV_OUTBOX = "OMICSFLOW_NOTIFY_OUTBOX"
ENV_SMTP_HOST = "OMICSFLOW_SMTP_HOST"
ENV_SMTP_PORT = "OMICSFLOW_SMTP_PORT"
ENV_SMTP_USER = "OMICSFLOW_SMTP_USER"
ENV_SMTP_PASSWORD = "OMICSFLOW_SMTP_PASSWORD"
ENV_SENDER = "OMICSFLOW_NOTIFY_SENDER"

#: The single report state for which a submitter e-mail may leave the system.
REPORT_STATUS_APPROVED = "approved"

MODE_DRY_RUN = "dry_run"
MODE_SMTP = "smtp"

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

DEFAULT_SMTP_PORT = 25
SMTP_TIMEOUT_SECONDS = 30
SEND_LOG_FILENAME = "send_log.jsonl"


class NotificationError(Exception):
    """Invalid input, a forbidden send, or a failed delivery."""


# --------------------------------------------------------------------- templates

DATA_READY_SUBJECT = "【OmicsFlow】下机数据就绪通知：{run_name}"
DATA_READY_BODY = """尊敬的送样人：

您送检样本的下机数据已就绪，即将进入分析流程。

  运行名称：{run_name}
  测序平台：{sequencer_model}
  样本/文件数：{sample_count}
  数据目录：{run_dir}
  备注：{note}

如以上信息有误，请及时联系运营负责人。
本邮件由 OmicsFlow 自动发送，请勿直接回复。
"""

REPORT_ISSUED_SUBJECT = "【OmicsFlow】分析报告已签发：{project_name}"
REPORT_ISSUED_BODY = """尊敬的送样人：

您委托项目「{project_name}」的分析报告已完成人工审核并正式签发。

  报告编号：{report_id}
  审核人：{reviewer}
  签发时间：{issued_at}
  报告路径：{report_path}

如需查看或下载报告，请联系运营负责人。
本邮件由 OmicsFlow 自动发送，请勿直接回复。
"""


def render_template(template: str, mapping: dict) -> str:
    """Substitute ``{name}`` placeholders; unknown placeholders are an error."""
    missing = sorted(set(_PLACEHOLDER_RE.findall(template)) - set(mapping))
    if missing:
        raise NotificationError(f"missing template fields: {missing}")
    return _PLACEHOLDER_RE.sub(lambda m: str(mapping[m.group(1)]), template)


def validate_email(address: str) -> bool:
    """True when ``address`` is a plausible single e-mail address."""
    return bool(EMAIL_RE.match(address.strip()))


def _split_addresses(raw: Union[str, Iterable[str]], field: str) -> list:
    if isinstance(raw, str):
        tokens = re.split(r"[,;\s]+", raw.strip())
    else:
        tokens = []
        for item in raw:
            tokens.extend(re.split(r"[,;\s]+", str(item).strip()))
    addresses = []
    for token in tokens:
        if not token:
            continue
        if not EMAIL_RE.match(token):
            raise NotificationError(f"invalid e-mail address in {field}: {token!r}")
        if token not in addresses:
            addresses.append(token)
    if not addresses:
        raise NotificationError(f"{field}: no valid e-mail address given")
    return addresses


def recipients_from_sample_rows(rows: Iterable[dict], column: str = "email") -> list:
    """Collect recipient addresses from sample-table rows (运营负责人邮箱列).

    ``rows`` are plain mappings as read from the MySQL sample table or a CSV
    export. Blank cells are skipped, duplicates removed preserving order, and
    an invalid address raises so that a data-entry error surfaces instead of
    silently dropping a submitter.
    """
    addresses = []
    for row_no, row in enumerate(rows, start=1):
        raw = row.get(column) if isinstance(row, dict) else None
        if raw is None or not str(raw).strip():
            continue
        for token in re.split(r"[,;\s]+", str(raw).strip()):
            if not token:
                continue
            if not EMAIL_RE.match(token):
                raise NotificationError(
                    f"invalid e-mail in sample-table column {column!r} (row {row_no}): {token!r}"
                )
            if token not in addresses:
                addresses.append(token)
    if not addresses:
        raise NotificationError(f"no e-mail found in sample-table column {column!r}")
    return addresses


@dataclass
class SendRecord:
    """One attempted notification, as returned by the notifier and logged."""

    kind: str
    status: str  # "dry_run" | "sent"
    recipients: list
    cc: list
    subject: str
    detail: str
    path: str
    timestamp: str

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "status": self.status,
            "recipients": self.recipients,
            "cc": self.cc,
            "subject": self.subject,
            "detail": self.detail,
            "path": self.path,
            "timestamp": self.timestamp,
        }


class EmailNotifier:
    """Render and deliver notification e-mails, offline by default.

    ``mode="dry_run"`` (the default) writes rendered messages to
    ``outbox_dir`` as ``.eml`` files and appends one JSONL line per attempt to
    ``send_log.jsonl`` -- no network access happens. ``mode="smtp"`` sends
    through the configured server and requires host and sender to be set.
    """

    def __init__(
        self,
        *,
        mode: Optional[str] = None,
        outbox_dir: Optional[Union[str, Path]] = None,
        smtp_host: Optional[str] = None,
        smtp_port: Optional[int] = None,
        smtp_user: Optional[str] = None,
        smtp_password: Optional[str] = None,
        sender: Optional[str] = None,
    ) -> None:
        self.mode = mode or os.environ.get(ENV_MODE, MODE_DRY_RUN)
        if self.mode not in (MODE_DRY_RUN, MODE_SMTP):
            raise NotificationError(
                f"unknown notify mode {self.mode!r}; use {MODE_DRY_RUN!r} or {MODE_SMTP!r}"
            )
        self.outbox_dir = Path(
            outbox_dir
            or os.environ.get(ENV_OUTBOX)
            or _default_outbox_dir()
        )
        self.smtp_host = smtp_host or os.environ.get(ENV_SMTP_HOST, "")
        if smtp_port is not None:
            self.smtp_port = int(smtp_port)
        else:
            self.smtp_port = int(os.environ.get(ENV_SMTP_PORT) or 0) or DEFAULT_SMTP_PORT
        self.smtp_user = smtp_user or os.environ.get(ENV_SMTP_USER, "")
        self.smtp_password = smtp_password or os.environ.get(ENV_SMTP_PASSWORD, "")
        self.sender = sender or os.environ.get(ENV_SENDER, "")
        if self.mode == MODE_SMTP and (not self.smtp_host or not self.sender):
            raise NotificationError(
                "smtp mode requires OMICSFLOW_SMTP_HOST and OMICSFLOW_NOTIFY_SENDER "
                "(or explicit smtp_host=/sender= arguments)"
            )

    # ------------------------------------------------------------------ api

    def notify_data_ready(
        self,
        *,
        recipients: Union[str, Iterable[str]],
        run_name: str,
        sequencer_model: str = "",
        sample_count: int = 0,
        run_dir: str = "",
        note: str = "",
    ) -> dict:
        """数据下机后通知送样人。Recipients are the submitter addresses."""
        if not str(run_name).strip():
            raise NotificationError("notify_data_ready: run_name is required")
        mapping = {
            "run_name": str(run_name).strip(),
            "sequencer_model": str(sequencer_model).strip() or "-",
            "sample_count": int(sample_count),
            "run_dir": str(run_dir).strip() or "-",
            "note": str(note).strip() or "-",
        }
        return self.send(
            subject=render_template(DATA_READY_SUBJECT, mapping),
            body=render_template(DATA_READY_BODY, mapping),
            recipients=recipients,
            kind="data_ready",
        )

    def notify_report_issued(
        self,
        *,
        recipients: Union[str, Iterable[str]],
        project_name: str,
        report_id: str,
        reviewer: str,
        issued_at: str,
        report_path: str = "",
        report_status: str = "",
    ) -> dict:
        """Send the signed-off report notice.

        The manual sign-off rule (报告必须人工审核签发后才发给送样人) is
        enforced here: anything other than ``report_status="approved"`` is
        refused before a message is even rendered.
        """
        if report_status != REPORT_STATUS_APPROVED:
            raise NotificationError(
                "report e-mail forbidden: report_status must be "
                f"{REPORT_STATUS_APPROVED!r} (报告须人工审核签发后才能发送), got {report_status!r}"
            )
        for field, value in (
            ("project_name", project_name),
            ("report_id", report_id),
            ("reviewer", reviewer),
            ("issued_at", issued_at),
        ):
            if not str(value).strip():
                raise NotificationError(f"notify_report_issued: {field} is required")
        mapping = {
            "project_name": str(project_name).strip(),
            "report_id": str(report_id).strip(),
            "reviewer": str(reviewer).strip(),
            "issued_at": str(issued_at).strip(),
            "report_path": str(report_path).strip() or "-",
        }
        return self.send(
            subject=render_template(REPORT_ISSUED_SUBJECT, mapping),
            body=render_template(REPORT_ISSUED_BODY, mapping),
            recipients=recipients,
            kind="report_issued",
        )

    def send(
        self,
        *,
        subject: str,
        body: str,
        recipients: Union[str, Iterable[str]],
        kind: str = "generic",
        cc: Optional[Union[str, Iterable[str]]] = None,
    ) -> dict:
        """Build and deliver one message; returns a :class:`SendRecord` dict."""
        recips = _split_addresses(recipients, "recipients")
        ccs = _split_addresses(cc, "cc") if cc else []
        if not subject.strip():
            raise NotificationError("subject is required")
        if not body.strip():
            raise NotificationError("body is required")

        message = EmailMessage()
        message["From"] = self.sender
        message["To"] = ", ".join(recips)
        if ccs:
            message["Cc"] = ", ".join(ccs)
        message["Subject"] = subject.strip()
        message.set_content(body, charset="utf-8")

        if self.mode == MODE_DRY_RUN:
            path = self._write_dry_run(message, kind)
            record = SendRecord(
                kind=kind,
                status=MODE_DRY_RUN,
                recipients=recips,
                cc=ccs,
                subject=message["Subject"],
                detail=f"wrote {path.name} to outbox {self.outbox_dir}",
                path=str(path),
                timestamp=_now_iso(),
            )
        else:
            detail = self._smtp_send(message, recips + ccs)
            record = SendRecord(
                kind=kind,
                status="sent",
                recipients=recips,
                cc=ccs,
                subject=message["Subject"],
                detail=detail,
                path="",
                timestamp=_now_iso(),
            )
        self._append_log(record)
        logger.info("notification %s -> %s (%s)", kind, recips, record.status)
        return record.as_dict()

    def read_send_log(self, limit: Optional[int] = None) -> list:
        """Return logged send attempts (last ``limit`` entries, newest last)."""
        log_path = self.outbox_dir / SEND_LOG_FILENAME
        if not log_path.exists():
            return []
        lines = log_path.read_text(encoding="utf-8").splitlines()
        if limit is not None:
            lines = lines[-int(limit):]
        records = []
        for line in lines:
            if line.strip():
                records.append(json.loads(line))
        return records

    # ------------------------------------------------------------- internals

    def _write_dry_run(self, message: EmailMessage, kind: str) -> Path:
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", kind) or "mail"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = self.outbox_dir / f"{stamp}_{slug}_{uuid.uuid4().hex[:8]}.eml"
        path.write_bytes(message.as_bytes())
        return path

    def _append_log(self, record: SendRecord) -> None:
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.outbox_dir / SEND_LOG_FILENAME
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record.as_dict(), ensure_ascii=False) + "\n")

    def _smtp_send(self, message: EmailMessage, recipients: list) -> str:
        payload = message.as_bytes()
        try:
            if self.smtp_port == 465:
                client = smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=SMTP_TIMEOUT_SECONDS)
            else:
                client = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=SMTP_TIMEOUT_SECONDS)
                client.starttls()
            with client:
                if self.smtp_user and self.smtp_password:
                    client.login(self.smtp_user, self.smtp_password)
                refused = client.sendmail(self.sender, recipients, payload)
        except (smtplib.SMTPException, OSError) as exc:
            raise NotificationError(f"smtp delivery failed: {exc}") from exc
        detail = f"accepted by {self.smtp_host}:{self.smtp_port}"
        if refused:
            detail += f"; refused: {sorted(refused)}"
        return detail


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_outbox_dir() -> Path:
    from omicsflow import paths

    return paths.data_dir() / "notify_outbox"
