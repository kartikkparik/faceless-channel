"""Regression tests for workflow cache isolation and the schedule watchdog.

These guard two production hazards:
- Long-form cache must stay separate from the Daily Shorts cache.
- The watchdog must check the Tuesday build on Tuesday UTC, not Thursday.

The checks read workflow text directly (no PyYAML dependency).
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from autopost import long_video, schedule_clock

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _text(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8").replace("\r\n", "\n")


def _cache_steps(name: str) -> list[tuple[str, str]]:
    """Return (kind, step block) for every cache restore/save step."""
    steps = re.findall(r"(?ms)^      - name:.*?(?=^      - name:|\Z)", _text(name))
    out = []
    for block in steps:
        if "uses: actions/cache/restore@" in block:
            out.append(("restore", block))
        elif "uses: actions/cache/save@" in block:
            out.append(("save", block))
    return out


def _cache_step(steps: list[tuple[str, str]], kind: str) -> str:
    matches = [block for item_kind, block in steps if item_kind == kind]
    assert len(matches) == 1, (kind, len(matches))
    return matches[0]


def _scalar(block: str, field: str) -> str:
    match = re.search(rf"^\s+{field}:\s*(\S.*?)\s*$", block, re.M)
    return match.group(1).strip() if match else ""


def _list(block: str, field: str) -> set[str]:
    lines = block.splitlines()
    for i, line in enumerate(lines):
        match = re.match(rf"^(\s+){field}:\s*\|?\s*$", line)
        if not match:
            continue
        indent = len(match.group(1))
        items = []
        for nxt in lines[i + 1:]:
            if not nxt.strip():
                continue
            cur = len(nxt) - len(nxt.lstrip())
            if cur <= indent:
                break
            items.append(nxt.strip())
        return set(items)
    value = _scalar(block, field)
    return {value} if value else set()


def _paths(block: str) -> set[str]:
    return _list(block, "path")


def _restore_keys(block: str) -> set[str]:
    return _list(block, "restore-keys")


def _crons(name: str) -> list[str]:
    return re.findall(r'cron:\s*"([^"]+)"', _text(name))


# --------------------------------------------------- cache namespace isolation
def test_longform_workflows_use_only_dedicated_cache_namespace():
    for name in ("longform-build.yml", "longform-publish.yml"):
        text = _text(name)
        assert "faceless-buffer-" not in text, name
        steps = _cache_steps(name)
        restore = _cache_step(steps, "restore")
        save = _cache_step(steps, "save")
        # Cache key uses the bufkey lookup to find the latest namespace cache,
        # falling back to a run-id key. Namespace must still be present.
        assert "faceless-longform-" in _scalar(restore, "key")
        assert _restore_keys(restore) == {"faceless-longform-"}
        assert "faceless-longform-" in _scalar(save, "key")


def test_shorts_workflows_use_only_buffer_cache_namespace():
    for name in ("daily-video.yml", "instagram-retry.yml"):
        assert "faceless-longform-" not in _text(name), name
        steps = _cache_steps(name)
        assert steps, name
        for kind, block in steps:
            # Cache key uses the bufkey lookup; namespace must still be present.
            assert "faceless-buffer-" in _scalar(block, "key"), (name, kind)
            if kind == "restore":
                assert _restore_keys(block) == {"faceless-buffer-"}, (name, kind)


def test_longform_build_and_publish_share_exact_long_only_paths():
    build_steps = _cache_steps("longform-build.yml")
    publish_steps = _cache_steps("longform-publish.yml")
    blocks = {
        "build_restore": _cache_step(build_steps, "restore"),
        "build_save": _cache_step(build_steps, "save"),
        "publish_restore": _cache_step(publish_steps, "restore"),
        "publish_save": _cache_step(publish_steps, "save"),
    }
    expected = {"ready/long", "long_state.json", "topics_used_long.txt"}
    for label, block in blocks.items():
        paths = _paths(block)
        assert paths == expected, (label, paths)
        assert "ready" not in paths
        assert ".buffer_state.cache.json" not in paths
        assert "topics_used.txt" not in paths
        assert "docmachine/videos" not in paths
    # Tuesday builds and saves under a unique run-id key; Wednesday restores by
    # scanning for the latest faceless-longform- cache, then saves its own.
    assert _scalar(blocks["build_save"], "key") == "faceless-longform-${{ github.run_id }}"
    assert _scalar(blocks["publish_save"], "key") == "faceless-longform-${{ github.run_id }}"
    assert "faceless-longform-" in _scalar(blocks["publish_restore"], "key")
    assert _restore_keys(blocks["publish_restore"]) == {"faceless-longform-"}


def test_longform_cache_steps_run_in_required_order():
    publish_text = _text("longform-publish.yml")
    assert (publish_text.index("actions/cache/restore@v4")
            < publish_text.index("publish-ready"))
    build_text = _text("longform-build.yml")
    assert (build_text.index("build-ready")
            < build_text.index("actions/cache/save@v4"))


# -------------------------------------------------------- watchdog weekdays
def test_watchdog_checks_tuesday_build_and_wednesday_publish():
    text = _text("schedule-watchdog.yml")
    assert "thursday" not in text.lower()
    assert "--workflow daily-video.yml" in text
    pairs = re.findall(
        r'if \[ "\$\(date -u \+%u\)" = "(\d)" \]; then\s*\n\s*(.*?)\n\s*fi',
        text, flags=re.S)
    by_workflow = {}
    for day, body in pairs:
        match = re.search(r"--workflow\s+([\w.-]+\.yml)", body)
        if match:
            by_workflow[match.group(1)] = day
    assert by_workflow.get("longform-build.yml") == "2"
    assert by_workflow.get("longform-publish.yml") == "3"
    assert "4" not in {day for day, _ in pairs}


def test_watchdog_weekday_matches_workflow_cron_days():
    assert "30 11 * * *" in _crons("daily-video.yml")
    build_cron = _crons("longform-build.yml")
    publish_cron = _crons("longform-publish.yml")
    assert build_cron == ["30 11 * * 2"]   # Tuesday 17:00 IST
    assert publish_cron == ["30 11 * * 3"]  # Wednesday 17:00 IST
    assert "0 14 * * *" in _crons("schedule-watchdog.yml")  # 19:30 IST primary
    # At 11:30 and 14:00 UTC the IST weekday is still the same day.
    assert build_cron[0].split()[4] == "2"
    assert publish_cron[0].split()[4] == "3"


def test_schedule_check_uses_today_ist_for_build_and_publish():
    tuesday_watchdog = datetime(2026, 12, 15, 19, 30, tzinfo=schedule_clock.IST)
    build_runs = [{"event": "schedule", "created_at": "2026-12-15T11:35:00Z"}]
    ok = schedule_clock.check_schedule_runs(build_runs, now=tuesday_watchdog)
    assert ok["ok"] is True
    assert ok["expected_date_ist"] == "2026-12-15"
    missing = [{"event": "workflow_dispatch", "created_at": "2026-12-15T12:00:00Z"}]
    missed = schedule_clock.check_schedule_runs(missing, now=tuesday_watchdog)
    assert missed["ok"] is False
    assert missed["expected_date_ist"] == "2026-12-15"
    wednesday_watchdog = datetime(2026, 12, 16, 19, 30, tzinfo=schedule_clock.IST)
    publish_runs = [{"event": "schedule", "created_at": "2026-12-16T11:35:00Z"}]
    assert schedule_clock.check_schedule_runs(publish_runs, now=wednesday_watchdog)["ok"] is True
    # Tuesday's build run must not satisfy Wednesday's publish check.
    assert schedule_clock.check_schedule_runs(build_runs, now=wednesday_watchdog)["ok"] is False


def test_delayed_midnight_watchdog_checks_previous_ist_day():
    # The 18:00 UTC (23:30 IST) watchdog can start late, after IST midnight.
    # On 2026-12-28 00:08 IST it must still check 27 Dec, whose scheduled run
    # had already completed at 23:40 IST.
    now = datetime(2026, 12, 28, 0, 8, tzinfo=schedule_clock.IST)
    runs = [{"event": "schedule", "created_at": "2026-12-27T23:40:51+05:30"}]
    res = schedule_clock.check_schedule_runs(runs, now=now)
    assert res["ok"] is True
    assert res["expected_date_ist"] == "2026-12-27"
    # A truly missed 27 Dec scheduled run still fails.
    missed = schedule_clock.check_schedule_runs(
        [{"event": "workflow_dispatch", "created_at": "2026-12-27T12:00:00Z"}],
        now=now)
    assert missed["ok"] is False
    assert missed["expected_date_ist"] == "2026-12-27"
    # After the next 17:00 IST slot, the check moves to the new day.
    later = datetime(2026, 12, 28, 19, 30, tzinfo=schedule_clock.IST)
    assert schedule_clock.check_schedule_runs(runs, now=later)["ok"] is False
    today_runs = [{"event": "schedule", "created_at": "2026-12-28T17:02:00+05:30"}]
    assert schedule_clock.check_schedule_runs(today_runs, now=later)["ok"] is True


def test_delayed_midnight_watchdog_keeps_weekly_slot_day():
    # Tuesday's 23:30 IST watchdog delayed to Wednesday 00:08 IST must still
    # expect Tuesday's Long-form build, not a Wednesday build or publish.
    now = datetime(2026, 12, 16, 0, 8, tzinfo=schedule_clock.IST)  # Wednesday
    tuesday_runs = [{"event": "schedule", "created_at": "2026-12-15T17:05:00+05:30"}]
    build_days = schedule_clock.workflow_weekdays("longform-build.yml")
    publish_days = schedule_clock.workflow_weekdays("longform-publish.yml")
    build = schedule_clock.check_schedule_runs(tuesday_runs, now=now,
                                               weekdays=build_days)
    assert build["ok"] is True
    assert build["expected_date_ist"] == "2026-12-15"
    assert not schedule_clock.check_schedule_runs(
        tuesday_runs, now=now, weekdays=publish_days)["ok"]


def test_long_quality_gate_docstring_states_fail_closed_default():
    import inspect
    doc = inspect.getdoc(long_video._assert_quality_gate) or ""
    assert "fail-closed" in doc
    assert "on by default" in doc
    assert "off by default" not in doc


def test_daily_upload_now_uses_valid_scheduler_command():
    text = _text("daily-video.yml")
    assert "scheduler top_up" not in text
    start = text.index("QUALITY_GATE=0 python -m autopost.scheduler upload-now")
    assert "python -m autopost.scheduler build" in text[start:]
