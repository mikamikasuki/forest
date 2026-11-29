import json
import subprocess

import pytest

from runners import container
from runners.container import ContainerRunner

T1 = "2026-01-01T00:00:01.000000000Z"
T2 = "2026-01-01T00:00:02.000000000Z"
T3 = "2026-01-01T00:00:03.000000000Z"


def _runner(monkeypatch, records):
    """Return a runner whose `docker logs` replays timestamped records.

    Like Docker, `--since` is inclusive, so records sharing the cursor's
    timestamp are emitted again and must be skipped by the cursor count.
    """
    runner = ContainerRunner({})
    runner.docker = "docker"
    monkeypatch.setattr(runner, "_verified", lambda job: {"State": {"Running": True}})

    def fake_run(args, stdout=None, stderr=None, timeout=None):
        since = args[args.index("--since") + 1] if "--since" in args else ""
        for stamp, payload in records:
            if stamp >= since:
                stdout.write(stamp.encode() + b" " + payload)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(container.subprocess, "run", fake_run)
    return runner


def _drain(runner, limit, cursor=None):
    chunks = []
    for _ in range(1000):
        chunk = runner.output({"container_id": "c"}, cursor, limit=limit)
        # The worker saves the cursor as JSON between polls and restarts.
        cursor = json.loads(json.dumps(chunk["cursor"]))
        if not chunk["text"]:
            return chunks, cursor
        chunks.append(chunk["text"])
    raise AssertionError("output did not reach the end of the log")


def test_single_long_record_is_returned_within_the_byte_limit(monkeypatch):
    line = b"X" * 1500 + b"\n"
    runner = _runner(monkeypatch, [(T1, line)])

    chunks, cursor = _drain(runner, limit=100)

    assert all(len(chunk.encode()) <= 100 for chunk in chunks)
    assert "".join(chunks).encode() == line
    assert cursor == {"timestamp": T1, "same_timestamp_lines": 1}


def test_long_record_resumes_among_records_with_the_same_timestamp(monkeypatch):
    records = [(T1, b"first\n"), (T1, b"L" * 250 + b"\n"), (T1, b"third\n"), (T2, b"next\n")]
    runner = _runner(monkeypatch, records)

    chunks, cursor = _drain(runner, limit=100)

    assert all(len(chunk.encode()) <= 100 for chunk in chunks)
    assert "".join(chunks).encode() == b"".join(payload for _, payload in records)
    assert cursor == {"timestamp": T2, "same_timestamp_lines": 1}


def test_records_after_the_cursor_are_unchanged_when_they_fit(monkeypatch):
    records = [(T1, b"a\n"), (T2, b"b\n"), (T3, b"c\n")]
    runner = _runner(monkeypatch, records)

    first = runner.output({"container_id": "c"}, None, limit=1000)
    records.append((T3, b"d\n"))
    second = runner.output({"container_id": "c"}, first["cursor"], limit=1000)

    assert first == {"text": "a\nb\nc\n", "cursor": {"timestamp": T3, "same_timestamp_lines": 1}}
    assert second == {"text": "d\n", "cursor": {"timestamp": T3, "same_timestamp_lines": 2}}


def test_split_record_keeps_multibyte_characters_whole(monkeypatch):
    line = ("é" * 120 + "\n").encode()
    runner = _runner(monkeypatch, [(T1, line)])

    chunks, _ = _drain(runner, limit=101)

    assert all(len(chunk.encode()) <= 101 for chunk in chunks)
    assert "�" not in "".join(chunks)
    assert "".join(chunks).encode() == line


def test_cursor_without_partial_bytes_keeps_its_meaning(monkeypatch):
    runner = _runner(monkeypatch, [(T1, b"old\n"), (T2, b"new\n")])

    chunk = runner.output({"container_id": "c"}, {"timestamp": T1, "same_timestamp_lines": 1})

    assert chunk == {"text": "new\n", "cursor": {"timestamp": T2, "same_timestamp_lines": 1}}


@pytest.mark.parametrize("limit", [0, 1])
def test_minimum_limit_still_makes_progress(monkeypatch, limit):
    runner = _runner(monkeypatch, [(T1, "ab€\n".encode())])

    chunks, _ = _drain(runner, limit=limit)

    assert "".join(chunks) == "ab€\n"
