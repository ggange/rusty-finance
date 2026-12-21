"""Incremental refresh, seam detection and provider selection (api.marketdata)."""

import pytest

from api import marketdata as md


def bar(d: str, close: float) -> dict:
    return {"date": d, "open": close, "high": close, "low": close, "close": close, "volume": 100}


class FakeProvider:
    """Serves bars from an in-memory 'true' history, as a provider would."""

    name = "fake"

    def __init__(self, history: list[dict], fail: Exception | None = None):
        self.history = history
        self.fail = fail
        self.calls: list[tuple[str, str, str | None]] = []

    def fetch_daily(self, symbol, start, end=None):
        self.calls.append((symbol, start, end))
        if self.fail:
            raise self.fail
        return [b for b in self.history if b["date"] >= start and (end is None or b["date"] <= end)]


def stored(tmp_path, bars, sym="AAA"):
    md.write_csv(tmp_path / f"{sym}.csv", bars)
    return tmp_path / f"{sym}.csv"


# ─── CSV and merge ────────────────────────────────────────────────────────────

def test_csv_round_trip(tmp_path):
    bars = [bar("2024-01-02", 10.5), bar("2024-01-03", 11.0)]
    path = stored(tmp_path, bars)
    assert md.read_csv(path) == bars
    assert path.read_text().splitlines()[0] == "Date,Open,High,Low,Close,Volume"


def test_read_csv_of_missing_or_garbage_file_is_empty(tmp_path):
    assert md.read_csv(tmp_path / "nope.csv") == []
    (tmp_path / "bad.csv").write_text("not,a,dataset\n1,2,3\n")
    assert md.read_csv(tmp_path / "bad.csv") == []


def test_one_parser_reads_lowercase_headers_and_a_missing_volume(tmp_path):
    """Two readers used to disagree: the catalog's accepted lowercase headers,
    the refresh's returned [] for them — and so re-fetched the whole history."""
    path = tmp_path / "low.csv"
    path.write_text("date,open,high,low,close\n2024-01-02,1,2,0.5,1.5\n")
    expected = [{"date": "2024-01-02", "open": 1.0, "high": 2.0, "low": 0.5,
                 "close": 1.5, "volume": 0}]
    assert md.parse_csv(path) == expected
    assert md.read_csv(path) == expected


def test_the_strict_parser_names_the_file_and_line_of_a_bad_row(tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text("Date,Open,High,Low,Close,Volume\n"
                    "2024-01-02,1,1,1,1,10\n"
                    "2024-01-03,1,,1,1,10\n")
    with pytest.raises(ValueError, match=r"bad\.csv line 3: missing High"):
        md.parse_csv(path)
    assert md.read_csv(path) == []  # the lenient reader still degrades to empty


def test_merge_dedupes_with_the_new_bar_winning_and_sorts():
    old = [bar("2024-01-02", 10), bar("2024-01-03", 11)]
    new = [bar("2024-01-04", 12), bar("2024-01-03", 11.5)]
    merged = md.merge_bars(old, new)
    assert [b["date"] for b in merged] == ["2024-01-02", "2024-01-03", "2024-01-04"]
    assert merged[1]["close"] == 11.5


# ─── Incremental refresh ──────────────────────────────────────────────────────

def test_appends_only_new_bars_requesting_from_the_last_stored_date(tmp_path):
    stored(tmp_path, [bar("2024-01-02", 10), bar("2024-01-03", 11)])
    p = FakeProvider([bar("2024-01-02", 10), bar("2024-01-03", 11), bar("2024-01-04", 12)])

    res = md.fetch_incremental("aaa", tmp_path, p)

    assert res["status"] == "ok" and res["added"] == 1 and res["total"] == 3
    assert p.calls == [("AAA", "2024-01-03", None)]


def test_no_new_bars_is_ok_and_leaves_the_file_alone(tmp_path):
    path = stored(tmp_path, [bar("2024-01-02", 10), bar("2024-01-03", 11)])
    res = md.fetch_incremental("AAA", tmp_path, FakeProvider([bar("2024-01-03", 11)]))
    assert res["status"] == "ok" and res["added"] == 0
    assert len(md.read_csv(path)) == 2


def test_backfills_from_default_start_when_no_csv(tmp_path):
    p = FakeProvider([bar("2020-01-02", 1), bar("2020-01-03", 2)])
    res = md.fetch_incremental("AAA", tmp_path, p)
    assert res["status"] == "ok" and res["total"] == 2
    assert p.calls[0][1] == md.DEFAULT_START


def test_empty_response_keeps_existing_data(tmp_path):
    path = stored(tmp_path, [bar("2024-01-02", 10)])
    res = md.fetch_incremental("AAA", tmp_path, FakeProvider([]))
    assert res["status"] == "no_data" and res["total"] == 1
    assert len(md.read_csv(path)) == 1


def test_provider_error_keeps_existing_data_and_reports_it(tmp_path):
    path = stored(tmp_path, [bar("2024-01-02", 10)])
    res = md.fetch_incremental("AAA", tmp_path, FakeProvider([], fail=ConnectionError("down")))
    assert res["status"] == "error" and "down" in res["error"]
    assert len(md.read_csv(path)) == 1


# ─── Seams: adjusted history that moved ───────────────────────────────────────

def test_a_split_triggers_a_full_refetch_instead_of_a_fake_crash(tmp_path):
    # Stored pre-split: ~1000. After a 10:1 split the provider re-expresses all
    # of history at ~100. Appending would show a 90 % one-day drop.
    path = stored(tmp_path, [bar("2024-06-06", 1200), bar("2024-06-07", 1210)])
    adjusted = [bar("2024-06-06", 120), bar("2024-06-07", 121), bar("2024-06-10", 122)]
    p = FakeProvider(adjusted)

    res = md.fetch_incremental("AAA", tmp_path, p)

    assert res["status"] == "refetched"
    closes = [b["close"] for b in md.read_csv(path)]
    assert closes == [120, 121, 122]
    # The refetch covered the stored range from its first date.
    assert p.calls[-1][1] == "2024-06-06"


def test_a_dividend_readjustment_also_refetches(tmp_path):
    stored(tmp_path, [bar("2024-01-02", 100.0), bar("2024-01-03", 100.0)])
    p = FakeProvider([bar("2024-01-02", 99.5), bar("2024-01-03", 99.5), bar("2024-01-04", 99.7)])
    assert md.fetch_incremental("AAA", tmp_path, p)["status"] == "refetched"


def test_float_noise_on_the_overlap_is_not_a_seam(tmp_path):
    stored(tmp_path, [bar("2024-01-02", 100.0)])
    p = FakeProvider([bar("2024-01-02", 100.0000001), bar("2024-01-03", 101.0)])
    assert md.fetch_incremental("AAA", tmp_path, p)["status"] == "ok"


def test_missing_overlap_bar_is_treated_as_unverifiable(tmp_path):
    stored(tmp_path, [bar("2024-01-02", 100.0)])
    # The provider skips the stored last date entirely (e.g. a provider switch
    # with a different calendar): continuity can't be checked, so refetch.
    p = FakeProvider([bar("2024-01-03", 101.0)])
    assert md.fetch_incremental("AAA", tmp_path, p)["status"] == "refetched"


def test_failed_refetch_keeps_the_old_history(tmp_path):
    path = stored(tmp_path, [bar("2024-01-02", 100.0)])

    class SeamThenDie(FakeProvider):
        def fetch_daily(self, symbol, start, end=None):
            if self.calls:
                raise ConnectionError("gone")
            return super().fetch_daily(symbol, start, end)

    res = md.fetch_incremental("AAA", tmp_path, SeamThenDie([bar("2024-01-02", 50.0)]))
    assert res["status"] == "error"
    assert md.read_csv(path)[0]["close"] == 100.0


# ─── Provider selection ───────────────────────────────────────────────────────

# ─── Bars still forming ───────────────────────────────────────────────────────

def _at(iso: str):
    from datetime import datetime

    return datetime.fromisoformat(iso)


def test_crypto_bar_of_the_current_utc_day_is_not_stored(tmp_path):
    """The crypto job runs at 00:05 UTC, when the provider already has a bar
    for the new day holding five minutes of trading. Stored, the strategy
    decides on it as if it were a settled daily close."""
    history = [bar("2026-01-01", 100), bar("2026-01-02", 101), bar("2026-01-03", 101.2)]
    res = md.fetch_incremental("BTC-USD", tmp_path, FakeProvider(history),
                               now=_at("2026-01-03T00:05:00+00:00"))
    assert res["status"] == "ok"
    assert md.read_csv(tmp_path / "BTC-USD.csv")[-1]["date"] == "2026-01-02"


def test_a_skipped_forming_bar_does_not_force_a_refetch_the_next_day(tmp_path):
    """A stored partial bar no longer matched the settled one a day later, so
    every crypto refresh threw away and refetched the whole history."""
    day1 = [bar("2026-01-01", 100), bar("2026-01-02", 101), bar("2026-01-03", 101.2)]
    md.fetch_incremental("BTC-USD", tmp_path, FakeProvider(day1),
                         now=_at("2026-01-03T00:05:00+00:00"))
    day2 = day1[:2] + [bar("2026-01-03", 104), bar("2026-01-04", 104.1)]
    res = md.fetch_incremental("BTC-USD", tmp_path, FakeProvider(day2),
                               now=_at("2026-01-04T00:05:00+00:00"))
    assert res["status"] == "ok"
    assert [b["date"] for b in md.read_csv(tmp_path / "BTC-USD.csv")][-2:] == [
        "2026-01-02", "2026-01-03",
    ]
    assert md.read_csv(tmp_path / "BTC-USD.csv")[-1]["close"] == 104


def test_equity_bar_of_today_is_kept_only_after_the_new_york_close(tmp_path):
    history = [bar("2026-03-02", 10), bar("2026-03-03", 11)]
    midday = md.fetch_incremental("AAA", tmp_path, FakeProvider(history),
                                  now=_at("2026-03-03T12:00:00-05:00"))
    assert midday["end"] == "2026-03-02"

    after = md.fetch_incremental("AAA", tmp_path, FakeProvider(history),
                                 now=_at("2026-03-03T16:30:00-05:00"))
    assert after["end"] == "2026-03-03"


def test_an_explicit_range_fetch_also_skips_the_forming_bar(tmp_path):
    history = [bar("2026-03-02", 10), bar("2026-03-03", 11)]
    res = md.fetch_range("AAA", tmp_path, "2026-03-01", None, FakeProvider(history),
                         now=_at("2026-03-03T12:00:00-05:00"))
    assert res["end"] == "2026-03-02"
    assert md.read_csv(tmp_path / "AAA.csv")[-1]["date"] == "2026-03-02"


def test_default_provider_is_yfinance(monkeypatch):
    monkeypatch.delenv("RUSTY_FINANCE_DATA_PROVIDER", raising=False)
    assert md.provider_from_env().name == "yfinance"


def test_unknown_provider_is_an_error_not_a_fallback(monkeypatch):
    monkeypatch.setenv("RUSTY_FINANCE_DATA_PROVIDER", "bloomberg")
    with pytest.raises(ValueError, match="bloomberg"):
        md.provider_from_env()


def test_yfinance_provider_converts_and_makes_end_inclusive(monkeypatch):
    pd = pytest.importorskip("pandas")
    yf = pytest.importorskip("yfinance")
    seen = {}

    def fake_download(sym, start, end, **kw):
        seen.update(start=start, end=end)
        idx = pd.DatetimeIndex(["2024-01-03", "2024-01-02"], name="Date")
        cols = pd.MultiIndex.from_product([["Open", "High", "Low", "Close", "Volume"], [sym]])
        return pd.DataFrame([[2, 2, 2, 2, 20], [1, 1, 1, 1, float("nan")]], index=idx, columns=cols)

    monkeypatch.setattr(yf, "download", fake_download)
    bars = md.YFinanceProvider().fetch_daily("AAA", "2024-01-02", "2024-01-03")

    assert seen == {"start": "2024-01-02", "end": "2024-01-04"}
    assert [b["date"] for b in bars] == ["2024-01-02", "2024-01-03"]
    assert bars[0]["volume"] == 0 and isinstance(bars[1]["volume"], int)
