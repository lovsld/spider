"""Unit tests for the captcha human-queue (park / list / summary)."""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "collector"))

import collect as collect_mod  # noqa: E402


def _write_state(directory: Path, name: str, state: dict) -> Path:
    path = directory / name
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return path


def test_mark_needs_human_parks_and_releases_claim():
    with tempfile.TemporaryDirectory() as tmp:
        state_path = _write_state(Path(tmp), "a.state.json", {
            "status": "running-ish",
            "claimed_by": "worker-1",
            "heartbeat_ts": 9999999999,
            "records": 3,
            "custom": "keep-me",
        })
        state = collect_mod.mark_needs_human(
            state_path, worker="worker-1", profile="playwright_profile_worker-1",
            records=7, complete=5,
            source_query={"qualification": "建筑工程施工总承包一级", "city": "济南市"},
        )
        assert state["needs_human"] is True
        assert state["blocked_reason"] == "captcha"
        assert state["blocked_by_worker"] == "worker-1"
        assert state["blocked_profile"] == "playwright_profile_worker-1"
        assert state["blocked_at"]
        assert state["records"] == 7 and state["complete"] == 5
        assert state["source_query"]["city"] == "济南市"
        # Claim released so --attend / another worker can take over.
        assert state["claimed_by"] == "" and state["heartbeat_ts"] == 0
        assert not collect_mod.claim_is_fresh(state)
        # Unrelated prior fields survive the park.
        assert state["custom"] == "keep-me"
        on_disk = json.loads(state_path.read_text(encoding="utf-8"))
        assert on_disk["needs_human"] is True


def test_human_queue_entries_filters_and_sorts():
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        _write_state(d, "b.state.json", {
            "needs_human": True, "blocked_at": "2026-11-29T11:00:00+00:00",
            "records": 2, "source_query": {"qualification": "乙", "city": "青岛市"},
        })
        _write_state(d, "a.state.json", {
            "needs_human": True, "blocked_at": "2026-11-29T09:30:00+00:00",
            "records": 5, "source_query": {"qualification": "甲", "city": "济南市"},
        })
        _write_state(d, "c.state.json", {"status": "complete", "records": 15})
        entries = collect_mod.human_queue_entries(d)
        assert len(entries) == 2
        assert entries[0]["source_query"]["qualification"] == "甲"  # oldest first
        assert entries[1]["source_query"]["qualification"] == "乙"
        assert entries[0]["records"] == 5


def test_summarize_states_counts_needs_human():
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        _write_state(d, "a.state.json", {"needs_human": True, "records": 1})
        _write_state(d, "b.state.json", {"status": "complete", "records": 10})
        _write_state(d, "c.state.json", {"records": 0})
        summary = collect_mod.summarize_states(d)
        assert summary["needs_human"] == 1
        assert summary["complete"] == 1
        assert summary["pending"] == 1
        assert summary["combos"] == 3
