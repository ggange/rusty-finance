"""The dataset catalog (api.datasets.list_datasets) reads each CSV only when it changed."""

import os

import pytest

from api import datasets


def write(path, n_rows: int, start_day: int = 1) -> None:
    lines = ["Date,Open,High,Low,Close,Volume"]
    lines += [f"2024-01-{start_day + i:02d},1,1,1,1,10" for i in range(n_rows)]
    path.write_text("\n".join(lines) + "\n")


@pytest.fixture()
def catalog(monkeypatch, tmp_path):
    """A data dir, and a counter of how many times each CSV is parsed."""
    monkeypatch.setenv("RUSTY_FINANCE_DATA_DIR", str(tmp_path))
    parsed: list[str] = []
    real = datasets._read_csv_candles

    def counting(path):
        parsed.append(path.name)
        return real(path)

    monkeypatch.setattr(datasets, "_read_csv_candles", counting)
    return tmp_path, parsed


def test_listing_twice_parses_each_csv_once(catalog):
    """Listing used to parse every CSV in full on every call, for three facts."""
    d, parsed = catalog
    write(d / "AAA.csv", 3)
    write(d / "BBB.csv", 5)

    first = datasets.list_datasets()
    second = datasets.list_datasets()

    assert first == second
    assert sorted(parsed) == ["AAA.csv", "BBB.csv"]


def test_a_rewritten_csv_is_parsed_again_and_only_it(catalog):
    d, parsed = catalog
    write(d / "AAA.csv", 3)
    write(d / "BBB.csv", 5)
    datasets.list_datasets()
    parsed.clear()

    write(d / "AAA.csv", 9)  # a refresh appended bars
    st = (d / "AAA.csv").stat()
    os.utime(d / "AAA.csv", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    by_name = {x["name"]: x for x in datasets.list_datasets()}
    assert parsed == ["AAA.csv"]
    assert by_name["AAA.csv"]["rows"] == 9
    assert by_name["AAA.csv"]["end"] == "2024-01-09"


def test_added_and_removed_csvs_show_up_at_once(catalog):
    d, _ = catalog
    write(d / "AAA.csv", 3)
    datasets.list_datasets()

    write(d / "CCC.csv", 2)
    (d / "AAA.csv").unlink()

    assert [x["name"] for x in datasets.list_datasets()] == ["CCC.csv"]


def test_an_unreadable_csv_is_skipped_until_it_is_fixed(catalog):
    d, _ = catalog
    (d / "BAD.csv").write_text("Date,Open\nnot-a-row,x\n")
    assert datasets.list_datasets() == []

    write(d / "BAD.csv", 4)
    st = (d / "BAD.csv").stat()
    os.utime(d / "BAD.csv", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    [entry] = datasets.list_datasets()
    assert entry["rows"] == 4
