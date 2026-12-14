from dataclasses import replace

import pytest

from tau_personal.channels.telegram.alwayson_store import EventRow, Repeat, SessionMode
from tau_personal.runtime.turn_prompts import (
    REPEATS_HINT,
    TIMER_PROMPT,
    is_silent,
    render_turn_input,
)
from tau_personal.tests.test_alwayson_store import T0, T1, T2
from tau_personal.tests.test_timers import instant


def prompt_event(ident=1, text="synthetic", kind="prompt"):
    return EventRow(
        ident, T0, "telegram", f"telegram:{ident}", "main", kind, {"text": text}, "claimed"
    )


def timer_event(
    ident: int = 1,
    note: str = "synthetic reminder",
    mode: SessionMode = "isolated",
    repeat: Repeat = "",
) -> EventRow:
    return EventRow(
        ident,
        T1,
        "timer",
        f"timer:{ident}",
        mode,
        "timer",
        {"note": note, "set_at": T0, "due_at": T1, "zone": "+08:00", "repeat": repeat},
        "claimed",
    )


@pytest.mark.parametrize(
    "reply", [None, "", "  ", "SILENT", "silent.", "SILENT！", "。silent.!", "..."]
)
def test_silence_protocol_exact_normalization(reply):
    assert is_silent(reply)


@pytest.mark.parametrize(
    "reply", ["SILENT but alert", "not silent", '"SILENT"', "SILENT?", "警告", "```SILENT```"]
)
def test_silence_never_guesses_from_prose(reply):
    assert not is_silent(reply)


def test_plain_messages_are_joined_verbatim_without_system_template():
    assert (
        render_turn_input([prompt_event(1, "first"), prompt_event(2, "second")])
        == "first\n\nsecond"
    )
    assert render_turn_input(
        [prompt_event(text="/skill:development-workflow synthetic task")]
    ).startswith("/skill:")


@pytest.mark.parametrize("note", ["synthetic reminder", "汇总项目进展"])
def test_dynamic_timer_templates_and_repeat_hint_are_not_copied_into_note(note):
    event = timer_event(note=note, repeat="daily")
    rendered = render_turn_input([event], now=instant(T2))
    assert rendered.startswith(TIMER_PROMPT) and rendered.endswith(REPEATS_HINT)
    assert event.payload["note"] == note and event.payload["repeat"] == "daily"
    assert T0 in rendered and T1 in rendered and T2 in rendered
    assert "2026-03-27" in rendered and "2026-03-26" in rendered


@pytest.mark.parametrize("note", ["DAILY BRIEF", "每日简报 项目", "wAtCh PaTrOl", "腕表巡检"])
def test_legacy_health_timer_never_renders_a_model_turn(note: str) -> None:
    with pytest.raises(ValueError, match="Retired health timer"):
        render_turn_input([timer_event(note=note)])


def test_current_local_day_is_not_the_stale_scheduled_day():
    event = timer_event(note="项目进展")
    rendered = render_turn_input([event], now=instant("2026-03-28T20:00:00+00:00"))
    assert '"today": "2026-03-29"' in rendered
    assert '"yesterday": "2026-03-28"' in rendered
    assert REPEATS_HINT not in rendered


@pytest.mark.parametrize(
    "events",
    [
        [],
        [prompt_event(), timer_event(2)],
        [prompt_event(), prompt_event(2, kind="new")],
        [prompt_event(text="/new")],
        [prompt_event(text="/skill:development-workflow ")],
        [prompt_event(text="x" * 16001)],
        [timer_event(note="x" * 16000)],
        [replace(prompt_event(), session_mode="isolated")],
        [replace(timer_event(), payload={"note": "synthetic"})],
    ],
)
def test_invalid_or_oversized_turns_fail_closed_without_echo(events):
    with pytest.raises(ValueError) as caught:
        render_turn_input(events, now=instant(T2))
    assert "synthetic" not in str(caught.value)
