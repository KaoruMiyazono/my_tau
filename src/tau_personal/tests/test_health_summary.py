import csv
import json
from pathlib import Path

import pytest

import tau_personal.extensions.health_summary as summary_module
from tau_personal.extensions.health_summary import LIMIT, NO_DATA, health_summary
from tau_personal.extensions.watch_data import NO_ROOT
from tau_personal.tests.test_watch_status import snapshot

DAY = "2026-12-04"
COLUMNS = [
    "message_id",
    "user_id",
    "mac",
    "verification",
    "received_utc",
    "received_local",
    "run_id",
    "topic",
    "retained",
    "dup",
    "qos",
    "device_time_raw",
    "heart",
    "spo2",
    "step",
    "calorie",
    "battery",
    "isWear",
    "celsius",
    "celsius_raw",
    "systolic",
    "diastolic",
    "rri",
    "hrv",
    "stress",
    "fatigue",
    "stress_res",
    "adj_ability",
    "csq",
    "band",
    "net_mode",
    "valid_fields",
]


def make_csv(root, rows, *, uid="u1", hour="08", day=DAY):
    path = root / "users" / uid / day / "health" / f"{hour}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=COLUMNS)
        writer.writeheader()
        for i, values in enumerate(rows):
            row = dict.fromkeys(COLUMNS, "")
            row.update(
                user_id=uid,
                message_id=str(i),
                received_local=day + f"T{hour}:00:00+08:00",
                mac="SYNTHETIC_MAC",
                verification="SYNTHETIC_CREDENTIAL",
                topic="SYNTHETIC_TOPIC",
                valid_fields={"heart": True, "spo2": True, "step": True},
            )
            row.update(values)
            if isinstance(row["valid_fields"], dict):
                row["valid_fields"] = json.dumps(row["valid_fields"])
            writer.writerow(row)
    return path


def test_bom_hourly_numbers_and_valid_fields_with_zero_source_writes(tmp_path):
    make_csv(
        tmp_path,
        [
            dict(
                heart=60,
                spo2=94,
                step=100,
                calorie=10,
                stress=20,
                hrv=30,
                celsius=36.2,
                systolic=110,
                diastolic=70,
                battery=50,
            )
        ],
    )
    make_csv(
        tmp_path,
        [
            dict(
                heart=80,
                spo2=98,
                step=200,
                calorie=20,
                stress=40,
                hrv=50,
                celsius=36.8,
                systolic=130,
                diastolic=90,
                battery=49,
            )
        ],
        hour="10",
    )
    path = make_csv(
        tmp_path,
        [
            dict(
                heart=999,
                spo2=1,
                step=9999,
                valid_fields={"heart": False, "spo2": False, "step": False},
            )
        ],
        hour="09",
    )
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    before = snapshot(tmp_path)
    text = health_summary(tmp_path, DAY)
    for expected in [
        "心率：有效样本 2；最小/平均/最大 60/70/80 次/分",
        "血氧：有效样本 2；最小/平均/最大 94/96/98 %",
        "步数最新有效累计读数：200 步",
        "卡路里最新有效累计读数：20 原始上报单位",
        "观测期间读数净增量：100 步",
        "观测期间读数净增量：10 原始上报单位",
        "压力：样本 2；最小/平均/最大 20/30/40",
        "HRV：样本 2；最小/平均/最大 30/40/50",
        "体温：样本 2；最小/平均/最大 36.2/36.5/36.8 ℃",
        "血压收缩：样本 2；最小/平均/最大 110/120/130",
        "血压舒张：样本 2；最小/平均/最大 70/80/90",
        "电量最后值：49 %",
        "08:00:00 ～ 2026-12-04T10:00:00",
        "received_local=2026-12-04T10:00:00+08:00",
        "不逐条相加",
        "假定计数连续",
    ]:
        assert expected in text
    assert "SYNTHETIC" not in text and str(tmp_path) not in text
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("tail", [b'truncated,"', b'"unterminated\n', b"not,enough,columns\r\n"])
def test_incomplete_or_bad_tail_keeps_complete_records(tmp_path, tail):
    path = make_csv(tmp_path, [dict(heart=72)])
    with path.open("ab") as stream:
        stream.write(tail)
    before = snapshot(tmp_path)
    text = health_summary(tmp_path, DAY)
    assert "有效样本 1" in text and "已跳过" in text
    assert "Traceback" not in text and snapshot(tmp_path) == before


def test_json_true_only_and_nonfinite_values_never_aggregate(tmp_path):
    make_csv(
        tmp_path,
        [
            dict(
                heart=999, spo2=999, step=0, valid_fields={"heart": 1, "spo2": "true", "step": True}
            ),
            dict(heart="NaN", spo2="inf", step="1E+1000000000", calorie="-inf"),
            dict(heart=75, valid_fields="{broken"),
        ],
    )
    text = health_summary(tmp_path, DAY)
    assert "心率：无可统计样本" in text and "血氧：无可统计样本" in text
    assert "步数最新有效累计读数：0 步" in text and "有效上报 1 条" in text
    assert "NaN" not in text and "inf" not in text and "999" not in text and "已跳过" in text


def test_last_battery_uses_received_local_not_csv_row_position(tmp_path):
    make_csv(
        tmp_path,
        [
            dict(battery=40, received_local=DAY + "T08:30:00+08:00"),
            dict(battery=49, received_local=DAY + "T08:00:00+08:00"),
        ],
    )
    text = health_summary(tmp_path, DAY)
    assert "电量最后值：40 %" in text and "received_local=" + DAY + "T08:30:00+08:00" in text


def test_multiuser_requires_selection_and_explicit_user_is_isolated(tmp_path):
    make_csv(tmp_path, [dict(step=10)], uid="u1")
    make_csv(tmp_path, [dict(step=999)], uid="u2")
    text = health_summary(tmp_path, DAY)
    assert "存在多个用户" in text and "u1、u2" in text and "最新有效累计读数" not in text
    assert "步数最新有效累计读数：10 步" in health_summary(tmp_path, DAY, "u1")
    assert "999" not in health_summary(tmp_path, DAY, "u1")


@pytest.mark.parametrize("day", ["2026-02-30", "20261204", "../config", "２０２６-12-04"])
def test_invalid_date_is_rejected_before_any_source_open(tmp_path, day, monkeypatch):
    monkeypatch.setattr(Path, "open", lambda *a, **k: pytest.fail("Unexpected source open"))
    assert "有效日期" in health_summary(tmp_path, day)


@pytest.mark.parametrize("uid", ["../u1", "/config", "u\\1", "u/1", "u\x1b"])
def test_unsafe_user_rejected_without_reads(tmp_path, uid, monkeypatch):
    monkeypatch.setattr(Path, "open", lambda *a, **k: pytest.fail("Unexpected source open"))
    assert "用户编号格式不正确" in health_summary(tmp_path, DAY, uid)


def test_missing_root_empty_tree_missing_day_and_bad_header_are_friendly(tmp_path):
    assert health_summary(None, DAY) == NO_ROOT
    assert health_summary(tmp_path, DAY) == NO_DATA
    path = make_csv(tmp_path, [])
    assert health_summary(tmp_path, "2026-12-03") == NO_DATA
    path.write_text("broken,header\n", encoding="utf-8")
    assert "该日期数据暂不可用" in health_summary(tmp_path, DAY)


def test_mixed_user_wrong_date_bad_utf8_and_symlink_never_contaminate(tmp_path):
    make_csv(
        tmp_path,
        [
            dict(heart=70),
            dict(heart=999, user_id="u2"),
            dict(heart=999, received_local="2026-12-03T08:00:00+08:00"),
        ],
    )
    bad = make_csv(tmp_path, [], hour="09")
    bad.write_bytes(b"\xff invalid\n")
    private = tmp_path / "config.json"
    private.write_text("SYNTHETIC_NEVER_READ")
    (bad.parent / "10.csv").symlink_to(private)
    text = health_summary(tmp_path, DAY)
    assert "心率：有效样本 1；最小/平均/最大 70/70/70" in text
    assert "已跳过" in text and "999" not in text and "SYNTHETIC" not in text


def test_summary_opens_only_hourly_csv_never_config_or_database(tmp_path, monkeypatch):
    path = make_csv(tmp_path, [dict(heart=70)])
    forbidden = tmp_path / "users/u1" / DAY / "raw.sqlite3"
    forbidden.write_text("SYNTHETIC_NEVER_READ")
    config = tmp_path / "config"
    config.mkdir()
    (config / "accounts.json").write_text("SYNTHETIC_NEVER_READ")
    before = snapshot(tmp_path)
    original = Path.open
    opened = []

    def guard(file, *args, **kwargs):
        assert file == path and args[0] == "rb"
        opened.append(file)
        return original(file, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", guard)
        assert "有效样本 1" in health_summary(tmp_path, DAY)
    assert opened == [path] and snapshot(tmp_path) == before


def test_records_with_no_usable_metrics_are_not_fabricated_as_zero(tmp_path):
    make_csv(tmp_path, [dict(heart=999, valid_fields={"heart": False})])
    text = health_summary(tmp_path, DAY)
    assert "该日期有记录" in text and "缺失不等于 0" in text


def test_unreadable_files_are_not_claimed_to_be_absent(tmp_path, monkeypatch):
    make_csv(tmp_path, [dict(heart=70)])

    def denied(*args, **kwargs):
        raise PermissionError("SYNTHETIC_SECRET")

    monkeypatch.setattr(Path, "open", denied)
    text = health_summary(tmp_path, DAY)
    assert "数据暂不可用" in text and "不能据此认定没有采集" in text
    assert "SYNTHETIC" not in text and "Traceback" not in text


@pytest.mark.parametrize("bound", ["bytes", "records"])
def test_scan_limit_refuses_full_day_claim_instead_of_partial_totals(tmp_path, monkeypatch, bound):
    make_csv(tmp_path, [dict(step=10), dict(step=20)])
    if bound == "bytes":
        monkeypatch.setattr(summary_module, "MAX_DAY_BYTES", 20)
    else:
        monkeypatch.setattr(summary_module, "MAX_RECORDS", 1)
    assert health_summary(tmp_path, DAY) == LIMIT
