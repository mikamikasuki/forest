import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from research.literature import sources
from services.api.config import settings

ROOT = Path(__file__).resolve().parents[1]
EMPTY_FEED = '<feed xmlns="http://www.w3.org/2005/Atom"></feed>'


def test_arxiv_multiword_search_prioritizes_title_phrase_and_deduplicates(monkeypatch):
    phrase_match = {"arxiv_id": "1706.03762v7", "title": "Attention Is All You Need"}
    keyword_match = {"arxiv_id": "2104.04692v3", "title": "Not All Attention Is All You Need"}
    older_duplicate = {"arxiv_id": "1706.03762v6", "title": "Attention Is All You Need"}
    calls = []

    def fake_arxiv(params):
        calls.append(params)
        return [phrase_match] if len(calls) == 1 else [older_duplicate, keyword_match]

    monkeypatch.setattr(sources, "_arxiv", fake_arxiv)

    results = sources.search('"Attention Is All You Need"', source="arxiv", limit=2)

    assert [record["arxiv_id"] for record in results] == ["1706.03762v7", "2104.04692v3"]
    assert [call["search_query"] for call in calls] == [
        'ti:"Attention Is All You Need"',
        "all:Attention AND all:Is AND all:All AND all:You AND all:Need",
    ]
    assert all(call["max_results"] == 2 for call in calls)


def test_arxiv_single_word_search_keeps_existing_query(monkeypatch):
    calls = []
    monkeypatch.setattr(sources, "_arxiv", lambda params: calls.append(params) or [])

    assert sources.search("transformer", source="arxiv", limit=4) == []
    assert len(calls) == 1
    assert calls[0]["search_query"] == "all:transformer"


def test_arxiv_title_phrase_skips_fallback_when_it_fills_page(monkeypatch):
    calls = []
    matches = [
        {"arxiv_id": "1706.03762v7", "title": "Attention Is All You Need"},
        {"arxiv_id": "2104.04692v3", "title": "Not All Attention Is All You Need"},
    ]
    monkeypatch.setattr(sources, "_arxiv", lambda params: calls.append(params) or matches)

    results = sources.search("Attention Is All You Need", source="arxiv", limit=2)

    assert results == matches
    assert len(calls) == 1
    assert calls[0]["search_query"] == 'ti:"Attention Is All You Need"'


class _FeedResponse:
    text = EMPTY_FEED


def _recording_get(calls, duration=0.05):
    lock = threading.Lock()

    def fake_get(url, params=None, accept=None):
        start = time.time()
        time.sleep(duration)
        with lock:
            calls.append((start, time.time()))
        return _FeedResponse()

    return fake_get


def test_concurrent_arxiv_requests_are_serialized_with_interval(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(sources, "_ARXIV_INTERVAL", 0.3)
    calls = []
    monkeypatch.setattr(sources, "_get", _recording_get(calls))
    barrier = threading.Barrier(3)

    def search():
        barrier.wait()
        sources._arxiv({"search_query": "all:test"})

    threads = [threading.Thread(target=search) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    calls.sort()
    assert len(calls) == 3
    for (_, previous_end), (next_start, _) in zip(calls, calls[1:]):
        assert next_start - previous_end >= 0.3 - 0.01


def test_arxiv_gate_waits_for_a_request_held_by_another_process(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(sources, "_ARXIV_INTERVAL", 0.3)
    calls = []
    monkeypatch.setattr(sources, "_get", _recording_get(calls, duration=0))
    holder = (
        "import time\n"
        "from research.literature import sources\n"
        "sources._ARXIV_INTERVAL = 0.3\n"
        "with sources._arxiv_gate():\n"
        "    print('held', flush=True)\n"
        "    time.sleep(0.6)\n"
    )
    pythonpath = os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")]))
    env = {**os.environ, "FOREST_DATA_DIR": str(tmp_path), "PYTHONPATH": pythonpath}
    child = subprocess.Popen([sys.executable, "-c", holder], cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "held"
        requested = time.time()
        sources._arxiv({"search_query": "all:test"})
    finally:
        assert child.wait(timeout=10) == 0

    # The child holds the gate for 0.6 s, then the interval adds 0.3 s.
    assert calls[0][0] - requested >= 0.6 + 0.3 - 0.05


def test_arxiv_gate_records_the_finish_time_after_a_failed_request(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(sources, "_ARXIV_INTERVAL", 0.3)

    def failing_get(url, params=None, accept=None):
        raise OSError("connection reset")

    monkeypatch.setattr(sources, "_get", failing_get)
    try:
        sources._arxiv({"search_query": "all:test"})
    except OSError:
        pass
    failed_at = time.time()
    calls = []
    monkeypatch.setattr(sources, "_get", _recording_get(calls, duration=0))

    sources._arxiv({"search_query": "all:test"})

    assert calls[0][0] - failed_at >= 0.3 - 0.05
