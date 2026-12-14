import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from renpho_scale import Device, Measurement, ScaleError
from renpho_scale.daemon.importer import check_import_path, import_jsonl
from renpho_scale.daemon.store import Counts, Store


def _line(day=1, **fields):
    row = {"timestamp": f"2030-01-{day:02d}T12:00:00Z", "weight": 63.12, **fields}
    return json.dumps(row).encode() + b"\n"


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "state" / "readings.sqlite", ZoneInfo("UTC")) as store:
        yield store


def test_import_resumes_at_last_complete_line_and_leaves_file_alone(tmp_path, store):
    path = tmp_path / "example.jsonl"
    complete, partial = _line(), _line(2)
    original = complete + partial[:-1]
    path.write_bytes(original)
    assert import_jsonl(path, store) == Counts(seen=1, inserted=1)
    assert path.read_bytes() == original
    assert store.import_state(path).byte_offset == len(complete)
    assert import_jsonl(path, store) == Counts()
    with path.open("ab") as file:
        file.write(partial[-1:])
    assert import_jsonl(path, store) == Counts(seen=1, inserted=1)
    assert path.read_bytes() == complete + partial


@pytest.mark.parametrize("replace", [False, True])
def test_import_restarts_after_shrink_or_replacement(tmp_path, store, replace):
    path = tmp_path / "example.jsonl"
    path.write_bytes(_line() + _line(2, ignored="synthetic padding" * 10))
    assert import_jsonl(path, store).inserted == 2
    new_contents = _line() + _line(3)
    if replace:
        replacement = tmp_path / "replacement.jsonl"
        replacement.write_bytes(new_contents + _line(4, ignored="padding" * 60))
        replacement.replace(path)
    else:
        path.write_bytes(new_contents)
    counts = import_jsonl(path, store)
    assert counts == Counts(
        seen=3 if replace else 2, inserted=2 if replace else 1, duplicate=1
    )
    assert import_jsonl(path, store) == Counts()


def test_import_units_invalid_rows_and_cross_origin_replay(tmp_path, store):
    path = tmp_path / "example.jsonl"
    at = datetime(2030, 1, 1, 12, tzinfo=UTC)
    assert store.insert_measurement(
        Measurement(Device("example", "R-A009"), 63.12, 500, at), "live"
    )
    path.write_bytes(
        _line(weight=63.12 / 0.45359237, impedance=0, ignored="unused")
        + _line(
            2,
            timestamp="2030-01-02T04:00:00-08:00",
            weight=63.12 / 0.45359237,
            impedance=0,
        )
        + b"not-json\n\xff\n[]\n"
        + _line(timestamp="2030-01-01T12:00:00")
        + _line(weight=True)
        + _line(weight=float("inf"))
        + _line(impedance=1.5)
    )
    assert import_jsonl(path, store, "lb") == Counts(
        seen=9, inserted=1, duplicate=1, invalid=7
    )
    assert import_jsonl(path, store, "lb") == Counts()
    row = store.first_reading("2030-01-02")
    assert row["weight_kg"] == pytest.approx(63.12)
    assert row["impedance_ohm"] is None
    assert row["source"] == row["origin"] == "import"
    assert not store.insert_measurement(
        Measurement(Device("example", "R-A009"), 63.12, 500, at.replace(day=2)),
        "history",
    )


def test_import_disallows_aliases_to_database_files(tmp_path, store):
    alias = tmp_path / "alias.jsonl"
    alias.hardlink_to(store.path)
    with pytest.raises(ScaleError, match="separate"):
        import_jsonl(alias, store)
    with pytest.raises(ScaleError, match="separate"):
        check_import_path(store.path, store.path.with_suffix(".sqlite-wal"))
