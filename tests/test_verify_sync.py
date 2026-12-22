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


# --- 전체 기간·값 비교·대상에만 있는 행 ---

NOW = datetime.datetime(2026, 12, 22, 12)
IN_WINDOW = "2026-12-22 10:00:00"
CODE_SPEC = {"table_name": "CODES", "date_column": "UPD_DT", "primary_keys": ["code"]}


def _codes(rows, ddl="CODE, NAME, UPD_DT"):
    conn = sqlite3.connect(":memory:")
    conn.execute(f"CREATE TABLE CODES ({ddl})")
    conn.executemany(f"INSERT INTO CODES VALUES ({', '.join('?' * len(ddl.split(',')))})", rows)
    return conn


def _verify(src_rows, tgt_rows, spec=CODE_SPEC, **kwargs):
    return verify_sync.verify_table(
        _codes(src_rows), _codes(tgt_rows), spec, NOW, engine="sqlite", **kwargs
    )


def test_check_values_detects_changed_column_without_recording_values():
    src, tgt = [("A01", "서울창고", IN_WINDOW)], [("A01", "부산창고", IN_WINDOW)]
    assert _verify(src, tgt, check_keys=True)["status"] == "MATCH"
    res = _verify(src, tgt, check_values=True)
    assert res["status"] == "MISMATCH"
    assert res["value_diff_count"] == 1
    assert res["value_diffs"] == [{"key": ["A01"], "columns": ["NAME"]}]
    assert "서울창고" not in json.dumps(res, ensure_ascii=False)


def test_check_values_handles_null_and_long_text():
    long_a, long_b = "가" * 500, "가" * 499 + "나"
    assert _verify([("A", None, IN_WINDOW)], [("A", None, IN_WINDOW)], check_values=True)["status"] == "MATCH"
    assert _verify([("A", None, IN_WINDOW)], [("A", "x", IN_WINDOW)], check_values=True)["status"] == "MISMATCH"
    assert _verify([("A", long_a, IN_WINDOW)], [("A", long_a, IN_WINDOW)], check_values=True)["status"] == "MATCH"
    assert _verify([("A", long_a, IN_WINDOW)], [("A", long_b, IN_WINDOW)], check_values=True)["status"] == "MISMATCH"


def test_check_values_reports_columns_that_exist_on_one_side():
    src = _codes([("A", "x", IN_WINDOW, 1)], "CODE, NAME, UPD_DT, SRC_ONLY")
    tgt = _codes([("A", "x", IN_WINDOW)])
    res = verify_sync.verify_table(src, tgt, CODE_SPEC, NOW, engine="sqlite", check_values=True)
    assert res["status"] == "MATCH"
    assert res["source_only_columns"] == ["SRC_ONLY"]


def test_full_table_finds_old_and_null_date_rows():
    rows = [("OLD", "x", "2020-01-01 00:00:00"), ("NODATE", "y", None)]
    assert _verify(rows, [])["status"] == "MATCH"  # 기본 구간에는 안 들어옴
    res = _verify(rows, [], full_table=True)
    assert res["status"] == "MISMATCH"
    assert res["source_only_keys"] == [["NODATE"], ["OLD"]]
    # 날짜 컬럼을 정하지 않은 테이블도 전체 검증은 가능
    spec = {"table_name": "CODES", "date_column": "CHECK_ME", "primary_keys": ["CODE"]}
    assert _verify(rows, rows, spec, full_table=True, check_values=True)["status"] == "MATCH"
    with pytest.raises(ValueError, match="--all"):
        _verify(rows, rows, spec)


def test_allow_target_extra():
    src = [("A", "x", IN_WINDOW)]
    tgt = src + [("OTHER_SITE", "z", IN_WINDOW)]
    assert _verify(src, tgt)["status"] == "MISMATCH"
    res = _verify(src, tgt, allow_target_extra=True)
    assert res["status"] == "MATCH"
    assert res["target_only_count"] == 1
    # 대상 건수가 더 많아도 원본 행이 빠졌으면 불일치
    assert _verify(src, tgt[1:] * 2, allow_target_extra=True)["status"] == "MISMATCH"


def test_requested_check_that_cannot_run_is_not_a_match():
    rows = [("A", "x", IN_WINDOW), ("B", "x", IN_WINDOW)]
    no_pk = {**CODE_SPEC, "primary_keys": None}
    assert _verify(rows, rows, no_pk)["status"] == "MATCH"
    assert _verify(rows, rows, no_pk, check_values=True)["status"] == "INCOMPLETE"
    assert _verify(rows, rows, check_values=True, max_pk_rows=1)["status"] == "INCOMPLETE"
    assert _verify(rows, rows, check_keys=True, max_pk_rows=1)["status"] == "INCOMPLETE"
    not_unique = {**CODE_SPEC, "primary_keys": ["NAME"]}
    assert _verify(rows, rows, not_unique, check_values=True)["status"] == "INCOMPLETE"


def test_duplicate_and_null_keys_are_compared():
    row = ("A", "x", IN_WINDOW)
    res = _verify([row, row], [row], allow_target_extra=True)
    assert res["status"] == "MISMATCH"
    assert res["source_only_count"] == 1
    res = _verify([(None, "x", IN_WINDOW), (1, "x", IN_WINDOW), ("B", "x", IN_WINDOW)], [])
    assert res["status"] == "MISMATCH"
    assert res["source_only_count"] == 3


# --- 결과 저장과 설정 파일 ---

def test_save_results_with_oracle_key_types_and_keeps_history(tmp_path):
    import decimal

    path = str(tmp_path / "last.json")
    verify_sync.save_last_sync_times([{"table_name": "OLD", "status": "MATCH"}], path)
    keys = [[datetime.datetime(2026, 1, 1), decimal.Decimal("10"), decimal.Decimal("1.5"), b"\x01\xff"]]
    verify_sync.save_last_sync_times([{"table_name": "T", "source_only_keys": keys}], path)
    with open(path, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["OLD"]["status"] == "MATCH"
    assert saved["T"]["source_only_keys"] == [["2026-01-01T00:00:00", 10, "1.5", "01ff"]]


def test_corrupt_history_is_set_aside(tmp_path):
    path = tmp_path / "last.json"
    path.write_text('{"OLD": ', encoding="utf-8")
    verify_sync.save_last_sync_times([{"table_name": "T", "status": "MATCH"}], str(path))
    assert (tmp_path / "last.json.corrupt").read_text(encoding="utf-8") == '{"OLD": '
    assert json.loads(path.read_text(encoding="utf-8")) == {"T": {"table_name": "T", "status": "MATCH"}}


def test_window_setting_names():
    def gap(**extra):
        return verify_sync.validate_table_spec({**CODE_SPEC, **extra})["gap_minutes"]

    assert gap() == 720
    assert gap(index_scan_gap_minutes=0) == 720
    assert gap(index_scan_gap_minutes=60) == 60
    assert gap(index_scan_gap_minutes=60, verify_window_minutes=1440) == 1440
    with pytest.raises(ValueError):
        gap(verify_window_minutes=0)


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """(원본 행, 대상 행, 설정, 인자)로 main()을 실행하고 (종료 코드, 저장된 결과)를 돌려줍니다."""
    def run(src_rows, tgt_rows, tables, *args):
        for name, rows in (("SOURCE", src_rows), ("TARGET", tgt_rows)):
            db = tmp_path / f"{name}.db"
            db.unlink(missing_ok=True)
            _make_db(str(db), rows)
            monkeypatch.setattr(config, f"{name}_DB_CONFIG_SQLITE", {"db_file": str(db)})
        cfg = tmp_path / "tables.json"
        cfg.write_text(json.dumps(tables), encoding="utf-8-sig")  # OracleMigration 설정 파일처럼 BOM 포함
        out = tmp_path / "last.json"
        out.unlink(missing_ok=True)
        monkeypatch.setattr(config, "LAST_SYNC_TIME_FILE", str(out))
        rc = verify_sync.main(["--engine", "sqlite", "--config", str(cfg), *args])
        return rc, json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
    return run


SALES_SPEC = {"table_name": "SALES", "primary_keys": ["ID"], "date_column": "SALE_TIMESTAMP"}


def test_main_reads_migration_config_and_skips_disabled(cli):
    rows = [(1, "2020-01-01 00:00:00", 1.0)]
    tables = [
        {**SALES_SPEC, "enabled": True, "auto_schema_sync": False, "hint": None, "description": "x"},
        {"table_name": "NOT_THERE", "enabled": False, "date_column": "CHECK_ME", "primary_keys": []},
    ]
    rc, saved = cli(rows, rows, tables, "--all", "--check-values")
    assert rc == 0
    assert list(saved) == ["SALES"]
    # 검증할 테이블이 없으면 성공으로 끝내지 않음
    assert cli(rows, rows, tables[1:])[0] == 1
    assert cli(rows, rows, [])[0] == 1


def test_main_start_end_range(cli):
    src = [(1, "2026-01-01 00:00:00", 1.0), (2, "2026-02-01 00:00:00", 1.0)]
    args = ("--start", "2026-01-01", "--end", "2026-02-01")
    rc, saved = cli(src, src[:1], [SALES_SPEC], *args)
    assert rc == 0  # 종료 시각의 행(ID 2)은 포함하지 않음
    assert saved["SALES"]["source_count"] == 1
    assert cli(src, src[:1], [SALES_SPEC], "--start", "2026-01-01", "--now", "2026-03-01")[0] == 1


@pytest.mark.parametrize(
    "args",
    [
        ("--all", "--start", "2026-01-01"),
        ("--end", "2026-01-01"),
        ("--start", "2026-02-01", "--end", "2026-01-01"),
        ("--start", "2026-02-01", "--now", "2026-01-01"),
        ("--start", "bad"),
        ("--now", "2026-01-01T00:00:00+09:00"),
    ],
)
def test_main_rejects_bad_range(cli, args):
    assert cli([], [], [SALES_SPEC], *args)[0] == 2


def test_oracle_uses_source_db_clock():
    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, query, params):
            assert "SYSTIMESTAMP" in query

        def fetchone(self):
            return (NOW,)

    class Conn:
        def cursor(self):
            return Cursor()

    assert verify_sync.get_current_time(Conn(), "oracle") == NOW


def test_oracle_engine_path_with_fake_connection():
    """Oracle용 코드 경로(커서 with 구문, 힌트, 따옴표 컬럼, Decimal 건수)를 SQLite로 흉내 내 실행합니다."""
    import decimal

    queries = []

    class Cursor:
        def __init__(self, conn):
            self._cur = conn.cursor()

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self._cur.close()

        def execute(self, query, params=None):
            queries.append(query)
            binds = {k: v.strftime("%Y-%m-%d %H:%M:%S") for k, v in (params or {}).items()}
            self._cur.execute(query, binds)

        def fetchone(self):
            return tuple(decimal.Decimal(v) for v in self._cur.fetchone())

        def __iter__(self):
            return iter(self._cur)

        def __getattr__(self, name):
            return getattr(self._cur, name)

    class Conn:
        def __init__(self, conn):
            self._conn = conn

        def cursor(self):
            return Cursor(self._conn)

    spec = {**CODE_SPEC, "hint_index_column": "UPD_DT"}
    src = Conn(_codes([("A", "x", IN_WINDOW)]))
    tgt = Conn(_codes([("A", "y", IN_WINDOW)]))
    for full_table in (False, True):
        res = verify_sync.verify_table(
            src, tgt, spec, NOW, engine="oracle", check_values=True, full_table=full_table
        )
        assert res.get("error") is None
        assert res["value_diffs"] == [{"key": ["A"], "columns": ["NAME"]}]
        json.dumps(res)  # 건수가 Decimal로 남지 않음
    assert any('/*+ INDEX(t (UPD_DT)) */ t."CODE", t."NAME"' in q for q in queries)


class _FakeDriver:
    """oracledb 대신 넣어 어떤 순서로 불리는지 기록합니다."""

    def __init__(self, init_error=None, connect_error=None):
        import types

        self.calls = []
        self.defaults = types.SimpleNamespace()
        self._init_error = init_error
        self._connect_error = connect_error

    def init_oracle_client(self, **kwargs):
        self.calls.append(("init", kwargs))
        if self._init_error:
            raise self._init_error

    def is_thin_mode(self):
        return not any(c[0] == "init" for c in self.calls)

    def connect(self, **kwargs):
        self.calls.append(("connect", kwargs["dsn"]))
        if self._connect_error:
            raise self._connect_error
        return "conn"


ORACLE_CFG = {"user": "u", "password": "p", "dsn": "d"}


@pytest.mark.parametrize(
    "lib_dir, expected",
    [
        ("", [("connect", "d")]),
        ("C:/client", [("init", {"lib_dir": "C:/client"}), ("connect", "d")]),
        ("auto", [("init", {}), ("connect", "d")]),
    ],
)
def test_thick_mode_is_optional(monkeypatch, lib_dir, expected):
    driver = _FakeDriver()
    monkeypatch.setitem(sys.modules, "oracledb", driver)
    monkeypatch.setattr(config, "ORACLE_CLIENT_LIB_DIR", lib_dir)
    assert verify_sync.get_connection(ORACLE_CFG) == "conn"
    assert driver.calls == expected


def test_thick_mode_errors_are_explained(monkeypatch, capsys):
    driver = _FakeDriver(init_error=Exception("DPI-1047: not found"))
    monkeypatch.setitem(sys.modules, "oracledb", driver)
    monkeypatch.setattr(config, "ORACLE_CLIENT_LIB_DIR", "C:/wrong")
    assert verify_sync.get_connection(ORACLE_CFG) is None
    assert "C:/wrong" in capsys.readouterr().out
    assert ("connect", "d") not in driver.calls  # Thin 모드로 넘어가지 않음

    monkeypatch.setitem(sys.modules, "oracledb", _FakeDriver(connect_error=Exception("DPY-3010: old server")))
    monkeypatch.setattr(config, "ORACLE_CLIENT_LIB_DIR", "")
    assert verify_sync.get_connection(ORACLE_CFG) is None
    assert "ORACLE_CLIENT_LIB_DIR" in capsys.readouterr().out
