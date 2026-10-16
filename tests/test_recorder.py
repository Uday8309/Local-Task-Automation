"""Tests for Teach-by-Demonstration recording (no real browser used).

The recorder's capture pipeline is exercised by feeding the same payload
structures the injected browser script produces through the binding
callback, plus direct calls to the event handlers the Playwright thread
invokes. The browser thread itself is stubbed out.
"""

from __future__ import annotations

import threading

import pytest

from automation.recorder import (
    RECORDER_SERVICE,
    STATUS_BROWSER_CLOSED,
    STATUS_IDLE,
    STATUS_PAUSED,
    STATUS_RECORDING,
    STATUS_STOPPED,
    CapturedAction,
    RecorderService,
)


def make_recording_service(record_values: bool = False) -> RecorderService:
    """A service in 'recording' state without launching a browser."""
    service = RecorderService()
    service._status = STATUS_RECORDING
    service._record_values = record_values
    service._thread = None
    return service


def click_payload(**overrides):
    payload = {
        "kind": "click", "tag": "BUTTON", "role": "button",
        "accessible_name": "Download report", "label": "", "placeholder": "",
        "name_attr": "", "element_id": "", "testid": "", "input_type": "",
        "autocomplete": "", "text": "Download report", "url": "https://x.example/a",
        "target_blank": False, "selector_count": 1, "ts": 0,
    }
    payload.update(overrides)
    return payload


def fill_payload(**overrides):
    payload = click_payload(kind="fill", tag="INPUT", role="textbox",
                            accessible_name="Email", label="Email",
                            input_type="text", value="user@example.com")
    payload.update(overrides)
    return payload


def test_action_recording_with_metadata():
    service = make_recording_service(record_values=True)
    service._on_payload(None, click_payload())
    snap = service.snapshot()
    assert snap["count"] == 1
    action = snap["actions"][0]
    assert action["kind"] == "click"
    assert action["role"] == "button"
    assert action["accessible_name"] == "Download report"
    assert action["page_url"] == "https://x.example/a"
    assert action["timestamp"]


def test_pause_and_resume():
    service = make_recording_service(record_values=True)
    service.pause()
    assert service.snapshot()["status"] == STATUS_PAUSED
    service._on_payload(None, click_payload())
    assert service.snapshot()["count"] == 0  # paused: dropped
    service._record_navigate("https://x.example/other")
    assert service.snapshot()["count"] == 0
    service.resume()
    service._on_payload(None, click_payload())
    assert service.snapshot()["count"] == 1


def test_sensitive_field_value_is_never_stored():
    service = make_recording_service(record_values=True)
    # Case 1: injected script already masked it.
    service._on_payload(None, fill_payload(kind="fill", accessible_name="Password",
                                           label="Password", input_type="password",
                                           sensitive=True))
    # Case 2: defence in depth - script missed it, Python detects the name.
    service._on_payload(None, fill_payload(accessible_name="API token",
                                           label="api_token"))
    actions = service.snapshot()["actions"]
    assert all(a["value"] == "" for a in actions)
    assert all(a["sensitive"] for a in actions)
    assert all(not a["value_recorded"] for a in actions)
    with pytest.raises(ValueError):
        service.update_action(actions[0]["action_id"], value="hunter2")


def test_non_sensitive_values_respect_permission():
    denied = make_recording_service(record_values=False)
    denied._on_payload(None, fill_payload())
    action = denied.snapshot()["actions"][0]
    assert action["value"] == ""
    assert not action["value_recorded"]
    assert "withheld" in action["warning"]

    allowed = make_recording_service(record_values=True)
    allowed._on_payload(None, fill_payload())
    action = allowed.snapshot()["actions"][0]
    assert action["value"] == "user@example.com"
    assert action["value_recorded"]


def test_select_check_uncheck_mapping():
    service = make_recording_service(record_values=True)
    service._on_payload(None, fill_payload(kind="select", tag="SELECT",
                                           role="combobox", accessible_name="Color",
                                           value="blue"))
    service._on_payload(None, fill_payload(kind="check", tag="INPUT",
                                           accessible_name="Agree", input_type="checkbox",
                                           checked=True))
    service._on_payload(None, fill_payload(kind="uncheck", tag="INPUT",
                                           accessible_name="Newsletter",
                                           input_type="checkbox", checked=False))
    kinds = [a["kind"] for a in service.snapshot()["actions"]]
    assert kinds == ["select", "check", "uncheck"]


def test_navigation_grace_deduplicates_click_navigation():
    service = make_recording_service()
    # Direct navigation (user typed a URL) -> recorded.
    service._record_navigate("https://x.example/start")
    # Click on a link, then the navigation it caused -> NOT recorded again.
    service._on_payload(None, click_payload(kind="click", tag="A", role="link",
                                            accessible_name="Next page"))
    service._record_navigate("https://x.example/next")
    kinds = [a["kind"] for a in service.snapshot()["actions"]]
    assert kinds == ["navigate", "click"]
    # after grace period a fresh navigation records again
    service._last_interactive = 0.0
    service._record_navigate("https://x.example/late")
    assert [a["kind"] for a in service.snapshot()["actions"]][-1] == "navigate"


def test_about_blank_navigation_ignored():
    service = make_recording_service()
    service._record_navigate("about:blank")
    assert service.snapshot()["count"] == 0


def test_browser_closure_preserves_actions_and_recovers():
    service = make_recording_service(record_values=True)
    service._on_payload(None, click_payload())
    service._on_context_close(object())
    snap = service.snapshot()
    assert snap["status"] == STATUS_BROWSER_CLOSED
    assert snap["count"] == 1  # captured actions survive
    assert any("closed" in w.lower() for w in snap["warnings"])
    # Capture stops: further events are dropped, no exception raised.
    service._on_payload(None, click_payload())
    assert service.snapshot()["count"] == 1
    # A later navigation on the dead page must not raise.
    service._record_navigate("https://x.example/after-close")
    assert service.snapshot()["count"] == 1


def test_stop_keeps_actions_and_discard_clears():
    service = make_recording_service()
    service._on_payload(None, click_payload())
    service.stop()
    snap = service.snapshot()
    assert snap["status"] == STATUS_STOPPED
    assert snap["count"] == 1
    service.discard()
    snap = service.snapshot()
    assert snap["status"] == STATUS_IDLE
    assert snap["count"] == 0


def test_edit_remove_reorder_actions():
    service = make_recording_service(record_values=True)
    service._on_payload(None, click_payload())
    service._on_payload(None, fill_payload())
    service._on_payload(None, click_payload())
    snap = service.snapshot()
    ids = [a["action_id"] for a in snap["actions"]]

    service.update_action(ids[1], annotation="email field", value="a@b.c")
    service.move_action(ids[1], -1)
    service.remove_action(ids[2])
    snap = service.snapshot()
    assert [a["action_id"] for a in snap["actions"]] == [ids[1], ids[0]]
    assert snap["actions"][0]["annotation"] == "email field"
    assert snap["actions"][0]["value"] == "a@b.c"
    with pytest.raises(ValueError):
        service.move_action(ids[1], -1)  # already at the top
    assert service.remove_action("missing") is False


def test_download_metadata_recorded():
    class FakeDownload:
        suggested_filename = "report.pdf"
        url = "https://x.example/report.pdf"

        def cancel(self):
            pass

    service = make_recording_service()
    service._on_download(FakeDownload())
    action = service.snapshot()["actions"][0]
    assert action["kind"] == "download"
    assert action["text"] == "report.pdf"


def test_unsupported_event_warns_and_is_ignored():
    service = make_recording_service()
    service._on_payload(None, {"kind": "dragstart"})
    snap = service.snapshot()
    assert snap["count"] == 0
    assert any("Unsupported" in w for w in snap["warnings"])


def test_start_rejects_invalid_url_and_double_start(monkeypatch):
    service = RecorderService()
    with pytest.raises(ValueError):
        service.start("T", "", _FakeSettings(), start_url="javascript:alert(1)")
    assert service.snapshot()["status"] == STATUS_IDLE

    # Stub the browser thread so no real browser is launched.
    started = threading.Event()

    def fake_run(settings, start_url):
        started.set()
        # Simulate the pump loop until stopped.
        service._stop_event.wait(timeout=5)

    monkeypatch.setattr(RecorderService, "_run", lambda s, st_, su: fake_run(st_, su))
    service.start("T", "desc", _FakeSettings(), start_url="https://example.com")
    assert started.wait(timeout=5)
    with pytest.raises(ValueError):
        service.start("T2", "", _FakeSettings())
    service.stop()


class _FakeSettings:
    browser_engine = "chromium"
    data_dir = None  # unused because _run is stubbed

