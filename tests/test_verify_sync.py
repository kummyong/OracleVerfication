import datetime
import json
import os
import sqlite3
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import config
import verify_sync


def _make_db(path: str, rows: list):
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE SALES (ID INTEGER PRIMARY KEY, SALE_TIMESTAMP TEXT, AMOUNT REAL)")
        conn.executemany("INSERT INTO SALES (ID, SALE_TIMESTAMP, AMOUNT) VALUES (?, ?, ?)", rows)
        conn.commit()


def test_validate_identifier():
    assert verify_sync.validate_identifier("SALES") == "SALES"
    assert verify_sync.validate_identifier("SCHEMA_A.SALES_2026") == "SCHEMA_A.SALES_2026"
    with pytest.raises(ValueError):
        verify_sync.validate_identifier("SALES; DROP TABLE USERS")
    with pytest.raises(ValueError):
        verify_sync.validate_identifier("SALE_TIMESTAMP OR 1=1")


def test_build_count_query_half_open_and_oracle_hint():
    sql_ora = verify_sync._build_count_query("SCOTT.SALES", "SALE_TIMESTAMP", "oracle", "REG_DT")
    # 힌트는 스키마명이 아닌 별칭으로 지정
    assert "/*+ INDEX(t (REG_DT)) */" in sql_ora
    assert "FROM SCOTT.SALES t " in sql_ora
    assert "t.SALE_TIMESTAMP >= :start_time AND t.SALE_TIMESTAMP < :end_time" in sql_ora
    # 힌트 컬럼에 범위 조건이 있어야 인덱스 범위 스캔이 가능
    assert "t.REG_DT >= :hint_start AND t.REG_DT < :hint_end" in sql_ora

    sql_lite = verify_sync._build_count_query("SALES", "SALE_TIMESTAMP", "sqlite", "REG_DT")
    assert "/*+ INDEX" not in sql_lite
    assert "t.SALE_TIMESTAMP >= :start_time AND t.SALE_TIMESTAMP < :end_time" in sql_lite


def test_hint_on_date_column_adds_no_extra_predicate():
    sql = verify_sync._build_count_query("SALES", "REG_DT", "oracle", "REG_DT")
    assert "/*+ INDEX(t (REG_DT)) */" in sql
    assert ":hint_start" not in sql


def test_pk_query_uses_same_hint_and_window():
    sql = verify_sync._build_pk_query("SALES", "SALE_TIMESTAMP", ["ID", "SEQ"], "oracle", "REG_DT")
    assert sql.startswith("SELECT /*+ INDEX(t (REG_DT)) */ t.ID, t.SEQ FROM SALES t ")
    assert ":hint_start" in sql


def test_verify_table_match_and_half_open_boundary():
    src = sqlite3.connect(":memory:")
    tgt = sqlite3.connect(":memory:")
    try:
        for conn in (src, tgt):
            conn.execute("CREATE TABLE SALES (ID INTEGER PRIMARY KEY, SALE_TIMESTAMP TEXT)")
            conn.executemany(
                "INSERT INTO SALES VALUES (?, ?)",
                [
                    (1, "2026-12-20 08:00:00"),
                    (2, "2026-12-20 09:29:00"),  # exact end_time -> excluded
                ],
            )
            conn.commit()

        spec = {
            "table_name": "SALES",
            "primary_keys": ["ID"],
            "date_column": "SALE_TIMESTAMP",
            "index_scan_gap_minutes": 120,
        }
        res = verify_sync.verify_table(
            src,
            tgt,
            spec,
            datetime.datetime(2026, 12, 20, 9, 29, 0),
            engine="sqlite",
            check_keys=True,
        )
        assert res["status"] == "MATCH"
        assert res["source_count"] == 1
        assert res["target_count"] == 1
    finally:
        src.close()
        tgt.close()


def test_verify_table_detects_pk_mismatch_even_with_equal_counts():
    src = sqlite3.connect(":memory:")
    tgt = sqlite3.connect(":memory:")
    try:
        src.execute("CREATE TABLE SALES (ID INTEGER PRIMARY KEY, SALE_TIMESTAMP TEXT)")
        src.execute("INSERT INTO SALES VALUES (1, '2026-12-20 08:30:00')")
        src.commit()

        tgt.execute("CREATE TABLE SALES (ID INTEGER PRIMARY KEY, SALE_TIMESTAMP TEXT)")
        tgt.execute("INSERT INTO SALES VALUES (2, '2026-12-20 08:30:00')")
        tgt.commit()

        spec = {
            "table_name": "SALES",
            "primary_keys": ["ID"],
            "date_column": "SALE_TIMESTAMP",
            "index_scan_gap_minutes": 120,
        }
        res = verify_sync.verify_table(
            src,
            tgt,
            spec,
            datetime.datetime(2026, 12, 20, 9, 29, 0),
            engine="sqlite",
            check_keys=True,
        )
        assert res["status"] == "MISMATCH"
        assert res["source_count"] == 1
        assert res["target_count"] == 1
        assert res["source_only_keys"] == [[1]]
        assert res["target_only_keys"] == [[2]]
    finally:
        src.close()
        tgt.close()


def test_main_sqlite_exit_codes_and_last_sync_times(tmp_path, monkeypatch):
    src_db = str(tmp_path / "src.db")
    tgt_db = str(tmp_path / "tgt.db")
    cfg_json = str(tmp_path / "tables.json")
    last_sync = str(tmp_path / "last_sync_times.json")

    with open(cfg_json, "w", encoding="utf-8") as f:
        json.dump(
            [
                {
                    "table_name": "SALES",
                    "primary_keys": ["ID"],
                    "date_column": "SALE_TIMESTAMP",
                    "index_scan_gap_minutes": 120,
                }
            ],
            f,
        )

    _make_db(src_db, [(1, "2026-12-20 08:30:00", 100.0), (2, "2026-12-20 08:45:00", 200.0)])
    _make_db(tgt_db, [(1, "2026-12-20 08:30:00", 100.0)])

    monkeypatch.setattr(config, "SOURCE_DB_CONFIG_SQLITE", {"db_file": src_db})
    monkeypatch.setattr(config, "TARGET_DB_CONFIG_SQLITE", {"db_file": tgt_db})
    monkeypatch.setattr(config, "LAST_SYNC_TIME_FILE", last_sync)

    rc = verify_sync.main(
        ["--engine", "sqlite", "--config", cfg_json, "--now", "2026-12-20T09:30:00"]
    )
    assert rc == 1

    with open(last_sync, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["SALES"]["status"] == "MISMATCH"
    assert saved["SALES"]["source_only_keys"] == [[2]]


def _two_tables(src_rows, tgt_rows, with_reg_dt=False):
    src = sqlite3.connect(":memory:")
    tgt = sqlite3.connect(":memory:")
    cols = "ID INTEGER PRIMARY KEY, SALE_TIMESTAMP TEXT" + (", REG_DT TEXT" if with_reg_dt else "")
    marks = "?, ?, ?" if with_reg_dt else "?, ?"
    for conn, rows in ((src, src_rows), (tgt, tgt_rows)):
        conn.execute(f"CREATE TABLE SALES ({cols})")
        conn.executemany(f"INSERT INTO SALES VALUES ({marks})", rows)
        conn.commit()
    return src, tgt


def test_hint_column_margin_filters_rows():
    # REG_DT가 검증 구간 ± 60분 밖인 행(ID 2)은 보조 조건으로 제외됨
    rows = [
        (1, "2026-12-20 08:30:00", "2026-12-20 08:30:05"),
        (2, "2026-12-20 08:40:00", "2026-12-20 12:00:00"),
    ]
    src, tgt = _two_tables(rows, rows[:1], with_reg_dt=True)
    try:
        spec = {
            "table_name": "SALES",
            "date_column": "SALE_TIMESTAMP",
            "hint_index_column": "REG_DT",
            "hint_margin_minutes": 60,
            "index_scan_gap_minutes": 120,
        }
        res = verify_sync.verify_table(
            src, tgt, spec, datetime.datetime(2026, 12, 20, 9, 29), engine="sqlite"
        )
        assert res["status"] == "MATCH"
        assert res["source_count"] == 1
    finally:
        src.close()
        tgt.close()


def test_pk_compare_skipped_over_limit():
    src, tgt = _two_tables(
        [(1, "2026-12-20 08:30:00"), (2, "2026-12-20 08:31:00")],
        [(1, "2026-12-20 08:30:00")],
    )
    try:
        spec = {
            "table_name": "SALES",
            "primary_keys": ["ID"],
            "date_column": "SALE_TIMESTAMP",
            "index_scan_gap_minutes": 120,
        }
        res = verify_sync.verify_table(
            src, tgt, spec, datetime.datetime(2026, 12, 20, 9, 29),
            engine="sqlite", max_pk_rows=1,
        )
        assert res["status"] == "MISMATCH"
        assert res["pk_check"] == "SKIPPED"
        assert "source_only_keys" not in res
    finally:
        src.close()
        tgt.close()


@pytest.mark.parametrize(
    "bad_spec",
    [
        {"table_name": "SALES"},                       # date_column 누락
        {"date_column": "SALE_TIMESTAMP"},             # table_name 누락
        {"table_name": "SALES", "date_column": "SALE_TIMESTAMP", "index_scan_gap_minutes": "abc"},
        {"table_name": "SALES", "date_column": "SALE_TIMESTAMP", "primary_keys": "ID"},
        "SALES",                                       # dict 아님
    ],
)
def test_validate_table_spec_rejects_bad_config(bad_spec):
    with pytest.raises(ValueError):
        verify_sync.validate_table_spec(bad_spec)


def test_main_continues_after_bad_table_spec(tmp_path, monkeypatch):
    src_db = str(tmp_path / "src.db")
    tgt_db = str(tmp_path / "tgt.db")
    cfg_json = str(tmp_path / "tables.json")
    last_sync = str(tmp_path / "last_sync_times.json")

    with open(cfg_json, "w", encoding="utf-8") as f:
        json.dump(
            [
                {"table_name": "BROKEN"},
                {"table_name": "SALES", "date_column": "SALE_TIMESTAMP", "index_scan_gap_minutes": 120},
            ],
            f,
        )
    _make_db(src_db, [(1, "2026-12-20 08:30:00", 100.0)])
    _make_db(tgt_db, [(1, "2026-12-20 08:30:00", 100.0)])

    monkeypatch.setattr(config, "SOURCE_DB_CONFIG_SQLITE", {"db_file": src_db})
    monkeypatch.setattr(config, "TARGET_DB_CONFIG_SQLITE", {"db_file": tgt_db})
    monkeypatch.setattr(config, "LAST_SYNC_TIME_FILE", last_sync)

    rc = verify_sync.main(
        ["--engine", "sqlite", "--config", cfg_json, "--now", "2026-12-20T09:30:00"]
    )
    assert rc == 1
    with open(last_sync, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["BROKEN"]["status"] == "ERROR"
    assert saved["SALES"]["status"] == "MATCH"


def test_main_rejects_invalid_now():
    assert verify_sync.main(["--engine", "sqlite", "--now", "not-a-date"]) == 2
