import io
import logging
import tempfile
import time
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError
from pypdf import PdfWriter

from app import aws_clients, pdf_extraction

KEY = "c1/uploads/j1/secret-merger.pdf"
JOB_ID = "j1"


def _serve_bytes(data: bytes):
    def fake_head_object(Bucket, Key):
        return {"ContentLength": len(data)}

    def fake_download_fileobj(bucket, key, fileobj):
        fileobj.write(data)

    return fake_head_object, fake_download_fileobj


def _extract(data: bytes) -> str:
    fake_head, fake_download = _serve_bytes(data)
    with (
        patch.object(aws_clients.s3, "head_object", side_effect=fake_head),
        patch.object(aws_clients.s3, "download_fileobj", side_effect=fake_download),
    ):
        return pdf_extraction.extract_text_from_s3_pdf("test-bucket", KEY, JOB_ID)


def _blank_pdf_bytes(num_pages: int = 1, password: str | None = None) -> bytes:
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=200, height=200)
    if password:
        writer.encrypt(password)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_valid_pdf_extracts_without_error():
    data = _blank_pdf_bytes(num_pages=2)

    text = _extract(data)

    assert isinstance(text, str)


def test_encrypted_pdf_is_rejected():
    data = _blank_pdf_bytes(num_pages=1, password="secret")

    with pytest.raises(ValueError, match="password protected or encrypted"):
        _extract(data)


def test_zero_page_pdf_is_rejected():
    data = _blank_pdf_bytes(num_pages=0)

    with pytest.raises(ValueError, match="empty or contains no readable pages"):
        _extract(data)


def test_truncated_pdf_is_rejected_as_corrupted():
    full = _blank_pdf_bytes(num_pages=1)
    truncated = full[: len(full) // 2]

    with pytest.raises(ValueError, match="corrupted"):
        _extract(truncated)


class _SlowPage:
    def extract_text(self):
        time.sleep(5)
        return "slow text"


class _SlowPdfReader:
    def __init__(self, path):
        self.is_encrypted = False
        self.pages = [_SlowPage()]


def test_extraction_timeout_interrupts_slow_parsing(monkeypatch):
    monkeypatch.setattr(pdf_extraction.settings, "PDF_EXTRACTION_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(pdf_extraction, "PdfReader", _SlowPdfReader)

    fake_head, fake_download = _serve_bytes(b"%PDF-1.4 fake content")

    start = time.time()
    with (
        patch.object(aws_clients.s3, "head_object", side_effect=fake_head),
        patch.object(aws_clients.s3, "download_fileobj", side_effect=fake_download),
        pytest.raises(ValueError, match="time limit"),
    ):
        pdf_extraction.extract_text_from_s3_pdf("test-bucket", KEY, JOB_ID)
    elapsed = time.time() - start

    # The alarm should fire at ~1s, well before the page's 5s sleep completes.
    assert elapsed < 4


class _SwallowingPage:
    """Mimics pypdf's many `except Exception` sites eating the one-shot alarm."""

    def extract_text(self):
        try:
            time.sleep(5)
        except Exception:  # noqa: BLE001
            return ""
        return "text"


class _SwallowingPdfReader:
    def __init__(self, path):
        self.is_encrypted = False
        self.pages = [_SwallowingPage()]


def _run_with_reader(monkeypatch, reader_cls, data=b"%PDF-1.4 fake"):
    monkeypatch.setattr(pdf_extraction.settings, "PDF_EXTRACTION_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(pdf_extraction, "PdfReader", reader_cls)
    fake_head, fake_download = _serve_bytes(data)
    with (
        patch.object(aws_clients.s3, "head_object", side_effect=fake_head),
        patch.object(aws_clients.s3, "download_fileobj", side_effect=fake_download),
    ):
        return pdf_extraction.extract_text_from_s3_pdf("test-bucket", KEY, JOB_ID)


def test_timeout_is_not_swallowed_by_except_exception_in_parser(monkeypatch):
    start = time.time()
    with pytest.raises(ValueError, match="time limit"):
        _run_with_reader(monkeypatch, _SwallowingPdfReader)

    assert time.time() - start < 4


def test_sigalrm_handler_is_restored_after_success_and_timeout(monkeypatch):
    import signal

    def sentinel(signum, frame):
        pass

    previous = signal.signal(signal.SIGALRM, sentinel)
    try:
        with pytest.raises(ValueError, match="time limit"):
            _run_with_reader(monkeypatch, _SwallowingPdfReader)
        assert signal.getsignal(signal.SIGALRM) is sentinel

        class _QuickReader:
            def __init__(self, path):
                self.is_encrypted = False
                self.pages = []

        with pytest.raises(ValueError, match="no readable pages"):
            _run_with_reader(monkeypatch, _QuickReader)
        assert signal.getsignal(signal.SIGALRM) is sentinel
    finally:
        signal.signal(signal.SIGALRM, previous)


def test_alarm_is_cancelled_before_pdf_read_error_is_logged(monkeypatch):
    import signal

    from pypdf.errors import PdfReadError

    class _BadReader:
        def __init__(self, path):
            raise PdfReadError("broken")

    remaining_at_log = []
    real_exception = pdf_extraction.logger.exception

    def spy(*args, **kwargs):
        remaining_at_log.append(signal.alarm(0))
        return real_exception(*args, **kwargs)

    monkeypatch.setattr(pdf_extraction.logger, "exception", spy)

    with pytest.raises(ValueError, match="corrupted"):
        _run_with_reader(monkeypatch, _BadReader)

    assert remaining_at_log == [0]


def test_temp_file_is_removed_when_download_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    error = ClientError({"Error": {"Code": "500"}}, "GetObject")

    with (
        patch.object(aws_clients.s3, "head_object", return_value={"ContentLength": 1}),
        patch.object(aws_clients.s3, "download_fileobj", side_effect=error),
        pytest.raises(ClientError),
    ):
        pdf_extraction.extract_text_from_s3_pdf("test-bucket", KEY, JOB_ID)

    assert list(tmp_path.iterdir()) == []


def _assert_logs_job_id_only(caplog, expected):
    assert expected in caplog.text
    assert "secret-merger" not in caplog.text


def test_download_logs_have_job_id_not_key(caplog):
    caplog.set_level(logging.INFO)
    error = ClientError({"Error": {"Code": "500"}}, "GetObject")

    with (
        patch.object(aws_clients.s3, "head_object", return_value={"ContentLength": 1}),
        patch.object(aws_clients.s3, "download_fileobj", side_effect=error),
        pytest.raises(ClientError),
    ):
        pdf_extraction.extract_text_from_s3_pdf("test-bucket", KEY, JOB_ID)

    _assert_logs_job_id_only(caplog, "Downloading the document for job j1.")
    _assert_logs_job_id_only(caplog, "Failed to download or process")


@pytest.mark.parametrize(
    "data,expected",
    [
        (_blank_pdf_bytes(password="secret"), "Document for job j1 is encrypted."),
        (_blank_pdf_bytes()[:100], "PdfReadError for job j1."),
    ],
    ids=["encrypted", "corrupt"],
)
def test_rejection_logs_have_job_id_not_key(caplog, data, expected):
    with pytest.raises(ValueError):
        _extract(data)

    _assert_logs_job_id_only(caplog, expected)


def test_timeout_log_has_job_id_not_key(monkeypatch, caplog):
    with pytest.raises(ValueError, match="time limit"):
        _run_with_reader(monkeypatch, _SlowPdfReader)

    _assert_logs_job_id_only(caplog, "PDF parsing timed out for job j1.")
