"""When the catalog is read: only a process with no catalog waits for /models before a request."""

from __future__ import annotations

import importlib
import threading
import time

from catalogs import CHAT, catalog, model, sample_catalog
from test_chat import chunk, stream_text

session_module = importlib.import_module("copilot_compat.session")
SAMPLE_LEVELS = ("low", "medium", "high", "xhigh", "max")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_a_process_with_no_catalog_reads_it_before_its_first_request(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_chunks = [chunk({"content": "x"}, "stop")]

    stream_text(h.client)

    assert [seen.path for seen in fake.seen if seen.path != "/copilot_internal/v2/token"] == ["/models", "/chat/completions"]


def test_an_old_catalog_answers_at_once_while_the_new_one_is_read_in_the_background(harness, fake):
    clock = Clock()
    h = harness(sample_catalog(), clock=clock)
    fake.scenario.chat_chunks = [chunk({"content": "x"}, "stop")]
    stream_text(h.client)
    clock.now += 300
    fake.scenario.models_gate = gate = threading.Event()
    fake.scenario.catalog = catalog(model("claude-haiku-5.5", CHAT))

    started = time.monotonic()
    try:
        answer = stream_text(h.client, reasoning_effort="max")
        elapsed = time.monotonic() - started
        sent = fake.requests("POST", "/chat/completions")[-1].body
    finally:
        gate.set()
    h.catalogs.wait_for_renewal(10)

    assert answer == "x" and elapsed < 2
    assert sent["reasoning_effort"] == "max"
    assert len(fake.requests("GET", "/models")) == 2
    assert h.catalogs.latest().efforts("claude-haiku-5.5") == ()
    assert "copilot-compat-catalog" not in [thread.name for thread in threading.enumerate()]


def test_one_renewal_runs_at_a_time_and_a_failed_one_keeps_the_old_catalog(harness, fake):
    clock = Clock()
    h = harness(sample_catalog(), clock=clock)
    fake.scenario.chat_chunks = [chunk({"content": "x"}, "stop")]
    stream_text(h.client)
    clock.now += 300
    fake.scenario.models_gate = gate = threading.Event()
    fake.scenario.models_status = 500

    try:
        stream_text(h.client)
        stream_text(h.client)
    finally:
        gate.set()
    h.catalogs.wait_for_renewal(10)

    assert len(fake.requests("GET", "/models")) == 2
    assert h.catalogs.latest().efforts("claude-haiku-5.5") == SAMPLE_LEVELS


def renewals() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == "copilot-compat-catalog"]


def wait_for(condition, seconds=5.0) -> bool:
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > end:
            return False
        time.sleep(0.02)
    return True


def held_renewal(harness, fake):
    """A client whose catalog is due, with the renewal it started waiting on a /models that does not answer."""
    clock = Clock()
    h = harness(sample_catalog(), clock=clock)
    fake.scenario.chat_chunks = [chunk({"content": "x"}, "stop")]
    stream_text(h.client)
    clock.now += 300
    fake.scenario.models_gate = threading.Event()
    stream_text(h.client)
    assert wait_for(lambda: len(fake.requests("GET", "/models")) == 2), "the renewal never reached /models"
    return h, fake.scenario.models_gate


def test_closing_the_client_stops_its_renewal_at_once_and_the_next_client_may_renew(harness, fake):
    h, gate = held_renewal(harness, fake)
    try:
        threads = renewals()
        started = time.monotonic()
        h.client.close()
        closed_in = time.monotonic() - started
        stopped = wait_for(lambda: not any(thread.is_alive() for thread in threads), 2.0)
    finally:
        gate.set()

    assert threads and all(thread.daemon for thread in threads)
    assert closed_in < 1 and stopped
    assert h.catalogs.latest().efforts("claude-haiku-5.5") == SAMPLE_LEVELS
    assert h.catalogs.due()


def test_a_renewal_past_its_deadline_is_stopped_and_counts_as_a_failure(harness, fake, monkeypatch):
    monkeypatch.setattr(session_module, "CATALOG_DEADLINE_SECONDS", 0.5, raising=False)
    h, gate = held_renewal(harness, fake)
    try:
        threads = renewals()
        stopped = wait_for(lambda: not any(thread.is_alive() for thread in threads), 3.0)
    finally:
        gate.set()

    assert threads and stopped
    assert h.catalogs.latest().efforts("claude-haiku-5.5") == SAMPLE_LEVELS
    assert not h.catalogs.due()
