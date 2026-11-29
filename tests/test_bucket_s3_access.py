from __future__ import annotations

import pytest

import rebase as rb
from rebase.client import RebaseWorkflowError

S3_ENV = {
    "REBASE_BUCKET_MNWC": "s3://rb-rebase-wind-mnwc-abc",
    "REBASE_S3_ENDPOINT": "https://fsn1.your-objectstorage.com",
    "REBASE_S3_REGION": "fsn1",
    "REBASE_S3_ACCESS_KEY_ID": "ACCESSKEY",
    "REBASE_S3_SECRET_ACCESS_KEY": "SECRET",
}


def test_s3_bucket_storage_options_come_from_the_run_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in S3_ENV.items():
        monkeypatch.setenv(key, value)
    bucket = rb.Bucket.from_name("mnwc")
    assert bucket.uri == "s3://rb-rebase-wind-mnwc-abc"
    assert bucket.storage_options == {
        "key": "ACCESSKEY",
        "secret": "SECRET",
        "client_kwargs": {"endpoint_url": "https://fsn1.your-objectstorage.com", "region_name": "fsn1"},
    }


def test_s3_bucket_without_credentials_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REBASE_BUCKET_MNWC", S3_ENV["REBASE_BUCKET_MNWC"])
    for key in ("REBASE_S3_ENDPOINT", "REBASE_S3_REGION", "REBASE_S3_ACCESS_KEY_ID", "REBASE_S3_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(RebaseWorkflowError, match="REBASE_S3_ENDPOINT"):
        _ = rb.Bucket.from_name("mnwc").storage_options


def test_gs_bucket_needs_no_storage_options(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REBASE_BUCKET_OLD", "gs://rb-old")
    assert rb.Bucket.from_name("old").storage_options == {}
