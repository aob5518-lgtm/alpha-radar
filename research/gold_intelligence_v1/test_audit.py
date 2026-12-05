"""Synthetic fixtures only: no invented fixture is used in published market statistics."""

import hashlib
import io
import json
import zipfile
from pathlib import Path
from typing import cast

import pytest
from audit import ARCHIVE, Entry, Fetcher, audit_rows, market_stats, timestamp

BASE = 1765440300000


def candle(offset: int = 0, close: str = "101") -> list[str]:
    return [
        str(BASE + offset),
        "100",
        "102",
        "99",
        close,
        "10",
        str(BASE + offset + 59999),
        "1000",
        "10",
        "5",
        "500",
        "0",
    ]


def cache(root: Path, url: str, body: bytes) -> None:
    key = hashlib.sha256(url.encode()).hexdigest()
    (root / key).write_bytes(body)
    (root / (key + ".json")).write_text(
        json.dumps(
            {
                "url": url,
                "status": "ok",
                "sha256": hashlib.sha256(body).hexdigest(),
                "fetched_at": "2026-01-01T00:00:00+00:00",
                "bytes": len(body),
            }
        )
    )


def test_missing_duplicate_and_order_are_separate() -> None:
    result = audit_rows([candle(120000), candle(), candle()], "klines", 60)
    assert result["missing_slots_within_observed_span"] == 1
    assert result["missing_ratio"] == 1 / 3
    assert result["duplicate_identities"] == 1
    assert result["out_of_order"] == 1


def test_bad_ohlc_nonfinite_volume_and_symbol_are_rejected() -> None:
    bad = candle()
    bad[9] = "11"
    assert (
        audit_rows([candle(close="103"), candle(close="NaN"), bad], "klines")["invalid_records"]
        == 3
    )
    assert (
        audit_rows([["2026-01-01 00:00:00", "XAUTUSDT", "1", "1"]], "metrics")["invalid_records"]
        == 1
    )


def test_negative_premium_is_valid_but_negative_price_is_not() -> None:
    row = candle()
    row[1:5] = ["-0.001", "0", "-0.002", "-0.001"]
    assert audit_rows([row], "premiumIndexKlines")["invalid_records"] == 0
    assert audit_rows([row], "markPriceKlines")["invalid_records"] == 1


def test_event_data_has_no_fabricated_missing_ratio() -> None:
    rows = [
        ["1", "100", "1", "1", "1", str(BASE), "true"],
        ["3", "100", "1", "3", "3", str(BASE), "false"],
    ]
    result = audit_rows(rows, "aggTrades")
    assert result["trade_id_gaps"] == 1
    assert result["missing_ratio"] is None
    assert result["duplicate_identities"] == 0


def test_empty_sample_is_unknown_not_zero_missing() -> None:
    result = audit_rows([], "klines", 60)
    assert result["earliest"] is None
    assert result["missing_ratio"] is None


def test_off_grid_does_not_fill_missing_slot() -> None:
    result = audit_rows([candle(), candle(30000), candle(120000)], "klines", 60)
    assert result["missing_slots_within_observed_span"] == 1
    assert result["off_grid_records"] == 1


def test_timestamp_units_and_utc() -> None:
    assert timestamp("2026-01-01 00:00:00") == 1767225600000
    with pytest.raises(ValueError):
        timestamp("1767225600000000")


def test_no_correlation_across_gaps_or_conditioned_signs() -> None:
    result = market_stats([candle(), candle(120000), candle(240000)])
    assert cast(dict[str, object], result["all"])["lag1_correlation"] is None
    assert cast(dict[str, object], result["positive"])["same_sign_fraction"] is None


def test_offline_cache_and_tamper_detection(tmp_path: Path) -> None:
    url = ARCHIVE + "fixture"
    cache(tmp_path, url, b"fixture")
    fetch = Fetcher(tmp_path, True)
    assert fetch.get(url) == b"fixture"
    assert fetch.requests == 0
    (tmp_path / hashlib.sha256(url.encode()).hexdigest()).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="hash mismatch"):
        fetch.get(url)
    with pytest.raises(ValueError, match="Offline cache miss"):
        fetch.get(ARCHIVE + "missing")
    with pytest.raises(ValueError, match="reviewed public hosts"):
        fetch.get("https://example.com/")


def test_official_checksum_required(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("test.csv", "time,rate\n1767225600000,0\n")
    data = buffer.getvalue()
    entry: Entry = {"key": "test.zip", "size": len(data), "last_modified": ""}
    cache(tmp_path, ARCHIVE + "test.zip", data)
    cache(tmp_path, ARCHIVE + "test.zip.CHECKSUM", b"wrong test.zip")
    with pytest.raises(ValueError, match="Official checksum mismatch"):
        Fetcher(tmp_path, True).rows(entry)


def test_listing_pagination_and_checksums_excluded(tmp_path: Path) -> None:
    import urllib.parse

    from audit import BUCKET

    prefix = "data/futures/um/daily/metrics/XAUUSDT/"
    for marker, contents, truncated in [
        ("", "a.zip", "true"),
        ("a.zip", "b.zip.CHECKSUM", "false"),
    ]:
        url = (
            BUCKET
            + "?"
            + urllib.parse.urlencode({"prefix": prefix, "max-keys": 1000, "marker": marker})
        )
        body = (
            '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<IsTruncated>{truncated}</IsTruncated><Contents><Key>{contents}</Key>"
            "<Size>10</Size><LastModified>2026-01-01</LastModified></Contents></ListBucketResult>"
        )
        cache(tmp_path, url, body.encode())
    assert [e["key"] for e in Fetcher(tmp_path, True).listing(prefix)] == ["a.zip"]
