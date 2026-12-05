from dataclasses import replace

import pytest

from tau_agent.messages import ToolCall, ToolResultMessage
from tau_ai import FakeProvider
from tau_personal.extensions.health_summary import health_summary
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.tests.test_health_summary import DAY, make_csv
from tau_personal.tests.test_host import done, settings
from tau_personal.tests.test_watch_status import snapshot


def row(time, **values):
    return dict(received_local=DAY + "T" + time, **values)


def test_plateaus_duplicates_do_not_sum_and_source_remains_unchanged(tmp_path):
    make_csv(
        tmp_path,
        [
            row("17:00:00+08:00", step=900, calorie=50),
            row("17:05:00+08:00", step=900, calorie=50),
            row("17:10:00+08:00", step=970, calorie=53),
            row("17:15:00+08:00", step=1050, calorie=55),
            row("17:15:00+08:00", step=1050, calorie=55),
        ],
        hour="17",
    )
    before = snapshot(tmp_path)
    text = health_summary(tmp_path, DAY)
    assert "步数最新有效累计读数：1050 步" in text
    assert "卡路里最新有效累计读数：55 原始上报单位" in text
    assert "received_local=" + DAY + "T17:15:00+08:00" in text
    assert "观测期间读数净增量：150 步" in text
    assert "观测期间读数净增量：5 原始上报单位" in text
    assert "有效上报 5 条" in text and "上报值之和" not in text
    assert "完整小时" in text and "假定计数连续" in text
    assert snapshot(tmp_path) == before


def test_unordered_rows_use_timestamp_not_last_physical_row(tmp_path):
    make_csv(
        tmp_path,
        [
            row("17:20:00+08:00", step=130),
            row("17:00:00+08:00", step=100),
            row("17:10:00+08:00", step=120),
        ],
        hour="17",
    )
    text = health_summary(tmp_path, DAY)
    assert "步数最新有效累计读数：130 步" in text
    assert "观测期间读数净增量：30 步" in text and "读数回退" not in text


@pytest.mark.parametrize("key", ["step", "calorie"])
@pytest.mark.parametrize("values", [(500, 550, 0, 30), (500, 400, 650), (50, 45)])
def test_regression_never_uses_max_or_sums_resets_to_invent_totals(tmp_path, key, values):
    make_csv(
        tmp_path,
        [row(f"17:{i * 5:02}:00+08:00", **{key: value}) for i, value in enumerate(values)],
        hour="17",
    )
    text = health_summary(tmp_path, DAY)
    label = "步数" if key == "step" else "卡路里"
    assert f"{label}最新有效累计读数：{values[-1]} " in text
    assert "观察到累计读数回退" in text and "可能重置或异常" in text
    assert "观测期间读数净增量：" not in text and "上报值之和" not in text


def test_conflicting_latest_instant_has_no_arbitrary_latest_value(tmp_path):
    make_csv(
        tmp_path,
        [
            row("17:00:00+08:00", step=100),
            row("17:05:00+08:00", step=110),
            row("17:05:00+08:00", step=115),
        ],
        hour="17",
    )
    text = health_summary(tmp_path, DAY)
    assert "无法确定唯一最新读数" in text
    assert "步数最新有效累计读数：" not in text and "观测期间读数净增量：" not in text


def test_earlier_conflict_preserves_later_unique_value_but_no_delta(tmp_path):
    make_csv(
        tmp_path,
        [
            row("17:00:00+08:00", step=100),
            row("17:00:00+08:00", step=105),
            row("17:10:00+08:00", step=120),
        ],
        hour="17",
    )
    text = health_summary(tmp_path, DAY)
    assert "步数最新有效累计读数：120 步" in text
    assert "累计值冲突" in text and "观测期间读数净增量：" not in text


@pytest.mark.parametrize("copies", [1, 3])
def test_single_instant_or_duplicate_only_cannot_claim_interval_delta(tmp_path, copies):
    make_csv(tmp_path, [row("17:00:00+08:00", step=0, calorie=0)] * copies, hour="17")
    text = health_summary(tmp_path, DAY)
    assert "步数最新有效累计读数：0 步" in text
    assert "卡路里最新有效累计读数：0 原始上报单位" in text
    assert "有效读数仅一个时刻" in text and "观测期间读数净增量：" not in text


def test_validity_and_each_metric_window_are_independent(tmp_path):
    make_csv(
        tmp_path,
        [
            row("17:00:00+08:00", step=100, calorie=10),
            row("17:05:00+08:00", step=999, calorie=12, valid_fields={"step": False}),
        ],
        hour="17",
    )
    text = health_summary(tmp_path, DAY)
    step = text.splitlines()[3]
    calorie = text.splitlines()[4]
    assert (
        "步数最新有效累计读数：100 步" in step
        and "received_local=" + DAY + "T17:00:00+08:00" in step
    )
    assert "无法计算" in step and "999" not in step
    assert "卡路里最新有效累计读数：12 原始上报单位" in calorie
    assert "观测期间读数净增量：2 原始上报单位" in calorie


def test_bad_or_negative_calorie_does_not_replace_last_valid_counter(tmp_path):
    values = [50, 60, "NaN", "inf", -1, "1e13"]
    make_csv(
        tmp_path,
        [row(f"17:{i * 5:02}:00+08:00", calorie=value) for i, value in enumerate(values)],
        hour="17",
    )
    text = health_summary(tmp_path, DAY)
    assert "卡路里最新有效累计读数：60 原始上报单位" in text
    assert "received_local=" + DAY + "T17:05:00+08:00" in text
    assert "观测期间读数净增量：10 原始上报单位" in text


def test_hours_share_counter_window_but_other_date_does_not(tmp_path):
    make_csv(tmp_path, [row("00:10:00+08:00", step=20)], hour="00")
    make_csv(tmp_path, [row("23:50:00+08:00", step=130)], hour="23")
    make_csv(tmp_path, [dict(step=9876)], day="2026-12-05", hour="00")
    text = health_summary(tmp_path, DAY)
    assert "步数最新有效累计读数：130 步" in text
    assert "观测期间读数净增量：110 步" in text and "9876" not in text
    assert DAY + "T00:10:00+08:00 ～ " + DAY + "T23:50:00+08:00" in text


def test_aware_instants_sort_in_absolute_time_not_wall_clock(tmp_path):
    make_csv(
        tmp_path, [row("17:00:00+09:00", step=100), row("16:30:00+08:00", step=110)], hour="17"
    )
    text = health_summary(tmp_path, DAY)
    assert "步数最新有效累计读数：110 步" in text
    assert "received_local=" + DAY + "T16:30:00+08:00" in text
    assert "观测期间读数净增量：10 步" in text


def test_mixed_aware_naive_times_do_not_fabricate_latest_or_delta(tmp_path):
    make_csv(tmp_path, [row("17:00:00+08:00", step=100), row("17:05:00", step=110)], hour="17")
    text = health_summary(tmp_path, DAY)
    assert "混合有/无时区" in text
    assert "步数最新有效累计读数：" not in text and "观测期间读数净增量：" not in text


@pytest.mark.anyio
async def test_native_extension_returns_new_counter_semantics_to_model(tmp_path):
    root = tmp_path / "watch"
    make_csv(
        root,
        [row("17:00:00+08:00", step=100, calorie=10), row("17:05:00+08:00", step=120, calorie=11)],
        hour="17",
    )
    before = snapshot(root)
    provider = FakeProvider(
        [
            [
                done(
                    calls=[
                        ToolCall(
                            id="h", name="health_summary", arguments={"date": DAY, "user_id": "u1"}
                        )
                    ],
                    reason="toolUse",
                )
            ],
            [done("synthetic latest counter reply")],
        ]
    )
    host = await CodingSessionHost.open(replace(settings(tmp_path), watch_data_root=root), provider)
    try:
        tool = next(t for t in host.session.tools if t.name == "health_summary")
        assert "累计" in tool.description and "上报值之和" not in tool.description
        assert (await host.execute("prompt", "合成累计读数查询")).ok
        results = [m for m in provider.calls[-1][2] if isinstance(m, ToolResultMessage)]
        assert len(results) == 1 and "步数最新有效累计读数：120 步" in results[0].text
        assert "观测期间读数净增量：20 步" in results[0].text
        assert "上报值之和" not in results[0].text and snapshot(root) == before
    finally:
        await host.aclose()
