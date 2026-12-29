"""Live CSV localisation source: following, restarts, mapping, engine contract."""
import collections
import os
import time

import pytest

from ingestion.csv_location_source import (
    CsvLocationSource, CsvSourceConfig, sniff_csv)
from ingestion.mqtt_parser import route_message


@pytest.fixture
def follow(tmp_path):
    """Start a source on a temp file; returns (path, published rows, source)."""
    running = []

    def _start(initial=None, **cfg):
        path = tmp_path / "loc.csv"
        if initial is not None:
            path.write_bytes(initial.encode())
        got = []
        src = CsvLocationSource(
            CsvSourceConfig(path=str(path), poll_interval=0.01, **cfg),
            publish=lambda topic, row: got.append(row))
        src.start()
        running.append(src)
        time.sleep(0.1)
        return path, got, src

    yield _start
    for s in running:
        s.stop()


def append(path, text):
    with open(path, "ab") as fh:
        fh.write(text.encode())
    time.sleep(0.1)


def pairs(rows):
    return [(r[0], r[1]) for r in rows]


HEADER = "asset_id,sensor_id\n"


def test_new_rows_only_by_default(follow):
    path, got, _ = follow(HEADER + "OLD,S01\n")
    append(path, "W01,S03\n")
    assert pairs(got) == [("W01", "S03")]


def test_waits_for_missing_file_then_reads_all_of_it(follow):
    path, got, _ = follow(None)
    append(path, HEADER + "W01,S03\n")
    assert pairs(got) == [("W01", "S03")]


def test_partial_row_is_held(follow):
    path, got, _ = follow(HEADER)
    append(path, "W01,S1")
    assert got == []
    append(path, "5\n")
    assert pairs(got) == [("W01", "S15")]


def test_fast_writer_publishes_each_row_exactly_once(follow):
    path, got, src = follow(HEADER)
    with open(path, "a") as fh:
        for i in range(2000):
            fh.write(f"A{i},S01\n")
            fh.flush()
            if i % 10 == 0:
                time.sleep(0.0005)
    time.sleep(0.3)
    assert [r[0] for r in got] == [f"A{i}" for i in range(2000)]
    assert src.stats.reopens == 0


@pytest.mark.parametrize("new", [
    "W77,S07\n",                          # same length as before
    "W7,S7\n",                            # shorter
    "W77,S07\nW78,S08\nW79,S09\n",        # longer
])
def test_restarted_run_is_reread(follow, new):
    path, got, src = follow(HEADER + "W01,S01\n", from_start=True)
    path.write_text(HEADER + new)
    time.sleep(0.15)
    assert got[1][0] in ("W77", "W7")
    assert src.stats.reopens == 1


def test_save_by_replace_does_not_republish(follow, tmp_path):
    path, got, _ = follow(HEADER + "W01,S01\n", from_start=True)
    other = tmp_path / "tmp"
    other.write_text(HEADER + "W01,S01\nW02,S02\n")
    os.replace(other, path)
    time.sleep(0.15)
    assert pairs(got) == [("W01", "S01"), ("W02", "S02")]


def test_touching_the_file_publishes_nothing(follow):
    path, got, _ = follow(HEADER + "W01,S01\n", from_start=True)
    os.utime(path)
    time.sleep(0.1)
    assert len(got) == 1


@pytest.mark.parametrize("ts", ["0.0", "0.5", "12", "1.5E-3", "", "2026-01-01T00:00:00Z"])
def test_every_timestamp_is_accepted_by_the_engine(follow, ts):
    path, got, _ = follow("time,node,cell\n", asset_column="node",
                          sensor_column="cell", timestamp_column="time")
    append(path, f"{ts},W01,S07\n")
    kind, msg = route_message("wsn/location", got[0])
    assert (kind, msg["asset_id"], msg["sensor_id"]) == ("location", "W01", "S07")


def test_xy_mapping(follow):
    cfg = dict(position_mode="xy", asset_column="n", from_start=True)
    data = "n,x,y\nA,5,5\nB,55,5\nC,5,45\nD,999,-999\n"
    _, got, src = follow(data, **cfg)
    assert [r[1] for r in got] == ["S01", "S06", "S25", "S06"]
    assert src.stats.clamped == 1
    _, up, _ = follow(data, invert_y=True, **cfg)
    assert [r[1] for r in up][:3] == ["S25", "S30", "S01"]


def test_semicolon_crlf_and_bom_from_windows(follow):
    _, got, _ = follow("\ufeffasset_id;sensor_id\r\nW01;7\r\n", from_start=True)
    assert pairs(got) == [("W01", "S07")]


def test_headerless_positional_columns(follow):
    _, got, _ = follow("W01,S03\nW02,S04\n", from_start=True, has_header=False,
                       asset_column="0", sensor_column="1")
    assert pairs(got) == [("W01", "S03"), ("W02", "S04")]


def test_bad_rows_are_counted_not_fatal(follow):
    _, got, src = follow(HEADER + "W01,S01\njunk\nW02,S99\nW03,nan\nW04,S04\n",
                         from_start=True)
    assert pairs(got) == [("W01", "S01"), ("W04", "S04")]
    assert src.stats.errors == 3
    assert src.running


def test_counts_by_asset_survive_large_replay(follow):
    rows = "".join(f"W{i % 5},S01\n" for i in range(20000))
    _, got, _ = follow(HEADER + rows, from_start=True)
    time.sleep(0.5)
    assert collections.Counter(r[0] for r in got) == {f"W{i}": 4000 for i in range(5)}


@pytest.mark.parametrize("text, header, columns, delimiter", [
    ("time,node,x,y\n", True, ["time", "node", "x", "y"], ","),
    ("asset_id;sensor_id\nW01;S01\n", True, ["asset_id", "sensor_id"], ";"),
    ("W01,S03\nW02,S04\n", False, ["0", "1"], ","),
    ("0.5\tW01\t12.5\t3\n", False, ["0", "1", "2", "3"], "\t"),
])
def test_sniff(tmp_path, text, header, columns, delimiter):
    f = tmp_path / "s.csv"
    f.write_text(text)
    info = sniff_csv(f)
    assert (info["has_header"], info["columns"], info["delimiter"]) == (
        header, columns, delimiter)


def test_api_confines_csv_paths(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from api.routes import simulator as sim
    data = tmp_path / "data"
    data.mkdir()
    (data / "link.csv").symlink_to("/etc/passwd")
    monkeypatch.setattr(sim, "DATA_DIR", data.resolve())
    assert sim.resolve_csv_path("run.csv") == data.resolve() / "run.csv"
    for bad in ("../x.csv", "/etc/passwd", "link.csv", ""):
        with pytest.raises(HTTPException):
            sim.resolve_csv_path(bad)
