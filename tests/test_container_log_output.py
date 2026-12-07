import json
import subprocess

import pytest

from runners import container
from runners.container import ContainerRunner

T1 = "2026-01-01T00:00:01.000000000Z"
T2 = "2026-01-01T00:00:02.000000000Z"
T3 = "2026-01-01T00:00:03.000000000Z"
DOCKER_FRAGMENT_BYTES = 16 * 1024  # Docker's log copier buffer size


def _docker_stamp_order(stamp):
    whole, _, fraction = stamp.partition(".")
    return whole.rstrip("Z"), fraction.rstrip("Z").ljust(9, "0")


def _runner(monkeypatch, records):
    """Return a runner whose `docker logs` replays timestamped records.

    This follows what Docker 29.9 does with the json-file and local drivers:
    each record is written as `<stamp> <payload>` with no newline added, and
    `--since T` skips records until the first one stamped at or after T, then
    returns every later record in log order, whatever its stamp.
    """
    runner = ContainerRunner({})
    runner.docker = "docker"
    monkeypatch.setattr(runner, "_verified", lambda job: {"State": {"Running": True}})

    def fake_run(args, stdout=None, stderr=None, timeout=None):
        since = args[args.index("--since") + 1] if "--since" in args else None
        started = since is None
        for stamp, payload in records:
            started = started or _docker_stamp_order(stamp) >= _docker_stamp_order(since)
            if started:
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


@pytest.mark.parametrize("stamp", [T1, T2])
def test_next_utf8_character_defers_to_a_new_chunk_when_it_does_not_fit(monkeypatch, stamp):
    first_line = b"a" * 98 + b"\n"
    second_line = "🧪 experiment complete\n".encode()
    runner = _runner(monkeypatch, [(T1, first_line), (stamp, second_line)])

    chunks, cursor = _drain(runner, limit=100)

    assert [chunk.encode() for chunk in chunks] == [first_line, second_line]
    assert cursor == {"timestamp": stamp, "same_timestamp_lines": 2 if stamp == T1 else 1}


def test_cursor_without_partial_bytes_keeps_its_meaning(monkeypatch):
    runner = _runner(monkeypatch, [(T1, b"old\n"), (T2, b"new\n")])

    chunk = runner.output({"container_id": "c"}, {"timestamp": T1, "same_timestamp_lines": 1})

    assert chunk == {"text": "new\n", "cursor": {"timestamp": T2, "same_timestamp_lines": 1}}


@pytest.mark.parametrize("limit", [0, 1])
def test_minimum_limit_still_makes_progress(monkeypatch, limit):
    runner = _runner(monkeypatch, [(T1, "ab€\n".encode())])

    chunks, _ = _drain(runner, limit=limit)

    assert "".join(chunks) == "ab€\n"


def _docker_line(stamp, line):
    """Split one written line into records the way Docker's log copier does."""
    size = DOCKER_FRAGMENT_BYTES
    return [(stamp, line[i:i + size]) for i in range(0, len(line), size)]


@pytest.mark.parametrize("limit", [1_000_000, 1000, 16384])
def test_fragment_timestamps_are_not_returned_as_log_text(monkeypatch, limit):
    line = b"X" * 40000 + b"\n"
    records = _docker_line(T1, line) + [(T2, b"after\n")]
    assert len(records) == 4
    runner = _runner(monkeypatch, records)

    chunks, cursor = _drain(runner, limit=limit)

    assert "".join(chunks).encode() == line + b"after\n"
    assert all(len(chunk.encode()) <= limit for chunk in chunks)
    assert cursor == {"timestamp": T2, "same_timestamp_lines": 1}


def test_unterminated_last_line_keeps_its_text(monkeypatch):
    line = b"Y" * 20000
    runner = _runner(monkeypatch, _docker_line(T1, line))

    chunks, _ = _drain(runner, limit=1_000_000)

    assert "".join(chunks).encode() == line


def test_task_text_that_looks_like_a_timestamp_is_kept(monkeypatch):
    payload = f"{T3} is when the task printed this\n".encode()
    runner = _runner(monkeypatch, [(T1, payload), (T2, b"X" * 16384), (T2, f"{T3} \n".encode())])

    chunks, _ = _drain(runner, limit=1_000_000)

    assert "".join(chunks).encode() == payload + b"X" * 16384 + f"{T3} \n".encode()


@pytest.mark.parametrize("limit", [1_000_000, 16384, 16388, 5000, 97])
def test_interleaved_stderr_between_fragments_is_read_once(monkeypatch, limit):
    # stdout writes a 40,000-byte line in two parts; stderr writes "ERR\n" in
    # between. Docker stamps every stdout fragment with the line's start time
    # (T1), so the stderr record (T2) sits between records stamped T1.
    stdout_line = b"A" * 20000 + b"B" * 20000 + b"\n"
    fragments = _docker_line(T1, stdout_line)
    records = [fragments[0], (T2, b"ERR\n"), *fragments[1:]]
    runner = _runner(monkeypatch, records)

    chunks, cursor = _drain(runner, limit=limit)

    expected = fragments[0][1] + b"ERR\n" + b"".join(payload for _, payload in fragments[1:])
    assert "".join(chunks).encode() == expected
    records.append((T3, b"later\n"))
    more, _ = _drain(runner, limit=limit, cursor=cursor)
    assert "".join(more) == "later\n"


@pytest.mark.parametrize("limit", [1_000_000, 16384, 16385, 100])
def test_character_split_across_fragments_is_returned_whole(monkeypatch, limit):
    line = b"a" * 16383 + "€".encode() + "汉字".encode() * 3000 + b"\n"
    records = _docker_line(T1, line)
    assert records[0][1].endswith(b"\xe2")  # Docker cut inside the euro sign
    runner = _runner(monkeypatch, records)

    chunks, _ = _drain(runner, limit=limit)

    assert all("\ufffd" not in chunk for chunk in chunks)
    assert "".join(chunks).encode() == line


def test_stamp_order_accounts_for_trimmed_fractions():
    key = container._stamp_key
    assert key("2026-01-01T00:00:01.5Z") > key("2026-01-01T00:00:01.33150001Z")
    assert key("2026-01-01T00:00:01Z") < key("2026-01-01T00:00:01.000000001Z")
    assert key("2026-01-01T00:00:01Z") == key("2026-01-01T00:00:01.000000000Z")


def _go_json_text(raw):
    """Decode bytes the way Docker's json-file encoder does: U+FFFD per bad byte."""
    out, i = [], 0
    while i < len(raw):
        for width in (1, 2, 3, 4):
            try:
                out.append(raw[i:i + width].decode("utf-8"))
                i += width
                break
            except UnicodeDecodeError:
                continue
        else:
            out.append("\ufffd")
            i += 1
    return "".join(out).encode()


def _docker_json_line(stamp, line):
    """Split one written line into json-file records, as `docker logs` returns them."""
    return [(stamp, _go_json_text(payload)) for _, payload in _docker_line(stamp, line)]


@pytest.mark.parametrize("limit", [1_000_000, 16384, 999])
def test_json_file_fragments_with_replaced_split_characters_stay_aligned(monkeypatch, limit):
    line = "€".encode() + "汉字".encode() * 10000 + b"\n"
    fragments = _docker_json_line(T1, line)
    lengths = [len(payload) for _, payload in fragments]
    assert lengths[0] != container._LOG_FRAGMENT_BYTES  # Docker replaced split bytes
    records = [fragments[0], (T2, b"ERR\n"), *fragments[1:], (T3, b"done\n")]
    runner = _runner(monkeypatch, records)

    chunks, cursor = _drain(runner, limit=limit)

    expected = b"".join(payload for _, payload in records)
    assert "".join(chunks).encode() == expected
    assert cursor == {"timestamp": T3, "same_timestamp_lines": 1}


def test_json_file_fragments_of_binary_output_stay_aligned(monkeypatch):
    line = bytes(range(128, 256)) * 300 + b"\n"  # no valid UTF-8 at all
    fragments = _docker_json_line(T1, line)
    assert len(fragments[0][1]) == 3 * container._LOG_FRAGMENT_BYTES
    runner = _runner(monkeypatch, [*fragments, (T2, b"next\n")])

    chunks, _ = _drain(runner, limit=1_000_000)

    assert "".join(chunks).encode() == b"".join(payload for _, payload in fragments) + b"next\n"
