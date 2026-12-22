"""Tests for utils.state_progress."""

import pytest

from saltext.vcf.utils.state_progress import run_with_progress
from saltext.vcf.utils.state_progress import send_progress_event

BASE = {"workflow": "w", "state_id": "sid", "step": "upgrade"}


@pytest.fixture
def bus():
    sent = []
    funcs = {"event.send": lambda tag, data=None: sent.append((tag, data))}
    return funcs, sent


def _run(funcs, kwargs=None, **over):
    args = {"salt_funcs": funcs, "test": False, "dry_run_aware": False, "tag": "t/x", "base": BASE}
    args.update(over)
    return run_with_progress("sid", "mod.func", kwargs or {}, **args)


def test_start_and_end_events_surround_the_call(bus):
    funcs, sent = bus
    funcs["mod.func"] = lambda **_k: sent.append(("called", None)) or {
        "success": True,
        "comment": "done",
        "changed": True,
        "changes": {"a": 1},
        "data": {"keep": 1, "drop": 2},
    }
    ret = _run(funcs, summarize=lambda d: {"keep": d["keep"]})
    assert ret == {"name": "sid", "result": True, "changes": {"a": 1}, "comment": "done"}
    assert [e[0] for e in sent] == ["t/x/start", "called", "t/x/end"]
    start, end = sent[0][1], sent[2][1]
    assert start["workflow"] == "w" and start["phase"] == "start" and start["timestamp"]
    assert end["result"] is True and end["changed"] is True and end["comment"] == "done"
    assert end["data"] == {"keep": 1} and isinstance(end["duration"], float)


def test_exception_becomes_a_failed_result_and_an_end_event(bus):
    funcs, sent = bus

    def boom(**_k):
        raise RuntimeError("it broke")

    funcs["mod.func"] = boom
    ret = _run(funcs)
    assert ret["result"] is False and ret["comment"] == "it broke"
    assert sent[-1][0] == "t/x/end" and sent[-1][1]["result"] is False


def test_test_mode_sends_nothing_and_turns_changes_into_none(bus):
    funcs, sent = bus
    funcs["mod.func"] = lambda **k: {
        "success": True,
        "changed": True,
        "comment": f"dry={k['dry_run']}",
    }
    ret = _run(funcs, test=True, dry_run_aware=True)
    assert ret["result"] is None and ret["comment"] == "dry=True" and sent == []


def test_events_false_is_honoured_and_not_passed_to_the_module(bus):
    funcs, sent = bus
    got = {}
    funcs["mod.func"] = lambda **k: got.update(k) or {"success": True}
    _run(funcs, {"events": False, "x": 1})
    assert sent == [] and got == {"x": 1}


def test_a_broken_event_bus_never_fails_the_state(bus):
    funcs, _sent = bus

    def down(tag, data=None):
        raise OSError("no master")

    funcs["event.send"] = down
    funcs["mod.func"] = lambda **_k: {"success": True, "comment": "ok"}
    assert _run(funcs)["result"] is True
    funcs.pop("event.send")  # not even available
    assert _run(funcs)["result"] is True
    send_progress_event({}, "t", {})  # no event.send at all: still no exception
