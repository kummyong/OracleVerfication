"""Source vs Target DB sync verification tool (python-oracledb & SQLite)."""

import argparse
import datetime
import json
import os
import re
import sqlite3
import sys

import config

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$#]*(?:\.[A-Za-z_][A-Za-z0-9_$#]*)?$")


def validate_identifier(name: str, label: str = "identifier") -> str:
    """Validate SQL identifier (table/column/index name) to prevent SQL injection."""
    if not isinstance(name, str) or not _IDENTIFIER_RE.match(name):
        raise ValueError(f"유효하지 않은 SQL {label}: {name!r}")
    return name


def load_tables_config(config_path: str = None) -> list:
    """Load table verification specs from JSON."""
    path = config_path or config.TABLES_CONFIG_FILE
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            raise ValueError("테이블 설정 JSON의 최상위 구조는 배열(list)이어야 합니다.")
        return data
    except FileNotFoundError:
        print(f"[오류] 테이블 설정 파일을 찾을 수 없습니다: {path}")
        sys.exit(1)
    except (json.JSONDecodeError, ValueError) as e:
        print(f"[오류] 테이블 설정 파일 형식이 올바르지 않습니다 ({path}): {e}")
        sys.exit(1)


def get_connection(db_config: dict, engine: str = "oracle"):
    """Open DB connection for Oracle (python-oracledb Thin mode) or SQLite."""
    engine = engine.lower()
    if engine == "sqlite":
        db_file = db_config.get("db_file")
        if not db_file:
            print("[오류] SQLite 설정에 'db_file' 경로가 없습니다.")
            return None
        try:
            return sqlite3.connect(db_file)
        except sqlite3.Error as e:
            print(f"[오류] SQLite 연결 실패 ({db_file}): {e}")
            return None

    try:
        import oracledb
    except ImportError:
        print(
            "[오류] 'oracledb' 패키지가 설치되어 있지 않습니다. "
            "'pip install oracledb'로 설치해 주세요."
        )
        return None

    user = db_config.get("user")
    password = db_config.get("password")
    dsn = db_config.get("dsn")
    if not user or not password or not dsn:
        print(
            "[오류] Oracle 접속 정보가 누락되었습니다. "
            ".env 또는 환경 변수(ORACLE_*_USER/PASSWORD/DSN)를 설정해 주세요."
        )
        return None

    try:
        return oracledb.connect(user=user, password=password, dsn=dsn)
    except Exception as e:
        print(f"[오류] Oracle DB 연결 실패 ({dsn}): {e}")
        return None


def _execute_scalar(conn, query: str, params, engine: str):
    if engine == "sqlite":
        cur = conn.cursor()
        try:
            cur.execute(query, params)
            row = cur.fetchone()
            return row[0] if row else 0
        finally:
            cur.close()

    with conn.cursor() as cur:
        cur.execute(query, params)
        row = cur.fetchone()
        return row[0] if row else 0


def _fetch_keys(conn, query: str, params, engine: str) -> set:
    if engine == "sqlite":
        cur = conn.cursor()
        try:
            cur.execute(query, params)
            return {tuple(row) for row in cur.fetchall()}
        finally:
            cur.close()

    with conn.cursor() as cur:
        cur.arraysize = 5000
        cur.execute(query, params)
        return {tuple(row) for row in cur.fetchall()}


TABLE_ALIAS = "t"


def _build_where_clause(date_column: str, hint_index_column: str = None) -> str:
    """Half-open window [start_time, end_time) on date_column.

    hint_index_column이 date_column과 다르면, 인덱스 범위 스캔이 가능하도록
    해당 컬럼에도 여유 구간 [hint_start, hint_end) 조건을 추가합니다.
    """
    a = TABLE_ALIAS
    where = f"{a}.{date_column} >= :start_time AND {a}.{date_column} < :end_time"
    if hint_index_column and hint_index_column != date_column:
        where += (
            f" AND {a}.{hint_index_column} >= :hint_start"
            f" AND {a}.{hint_index_column} < :hint_end"
        )
    return where


def _build_hint(engine: str, hint_index_column: str = None) -> str:
    if engine == "sqlite" or not hint_index_column:
        return ""
    # Oracle 힌트는 스키마명을 인식하지 못하므로 테이블 별칭으로 지정
    return f"/*+ INDEX({TABLE_ALIAS} ({hint_index_column})) */ "


def _build_count_query(
    table_name: str,
    date_column: str,
    engine: str,
    hint_index_column: str = None,
) -> str:
    """Build half-open interval count query [start_time, end_time)."""
    return (
        f"SELECT {_build_hint(engine, hint_index_column)}COUNT(*) "
        f"FROM {table_name} {TABLE_ALIAS} "
        f"WHERE {_build_where_clause(date_column, hint_index_column)}"
    )


def _build_pk_query(
    table_name: str,
    date_column: str,
    primary_keys: list,
    engine: str,
    hint_index_column: str = None,
) -> str:
    pk_cols = ", ".join(f"{TABLE_ALIAS}.{pk}" for pk in primary_keys)
    return (
        f"SELECT {_build_hint(engine, hint_index_column)}{pk_cols} "
        f"FROM {table_name} {TABLE_ALIAS} "
        f"WHERE {_build_where_clause(date_column, hint_index_column)}"
    )


def validate_table_spec(table_config) -> dict:
    """Validate one table spec and return normalized values (raises ValueError)."""
    if not isinstance(table_config, dict):
        raise ValueError(f"테이블 설정 항목은 객체(dict)여야 합니다: {table_config!r}")
    for key in ("table_name", "date_column"):
        if key not in table_config:
            raise ValueError(f"필수 설정 '{key}'가 없습니다: {table_config!r}")

    try:
        gap_minutes = int(table_config.get("index_scan_gap_minutes", 720))
        hint_margin = int(table_config.get("hint_margin_minutes", 60))
    except (TypeError, ValueError):
        raise ValueError(
            "index_scan_gap_minutes / hint_margin_minutes는 정수여야 합니다: "
            f"{table_config!r}"
        )
    if gap_minutes <= 0 or hint_margin < 0:
        raise ValueError(
            "index_scan_gap_minutes는 양수, hint_margin_minutes는 0 이상이어야 합니다: "
            f"{table_config!r}"
        )

    primary_keys = table_config.get("primary_keys", [])
    if not isinstance(primary_keys, list):
        raise ValueError(f"primary_keys는 배열이어야 합니다: {primary_keys!r}")

    hint_index_column = table_config.get("hint_index_column")
    return {
        "table_name": validate_identifier(table_config["table_name"], "table_name"),
        "date_column": validate_identifier(table_config["date_column"], "date_column"),
        "gap_minutes": gap_minutes,
        "hint_index_column": (
            validate_identifier(hint_index_column, "hint_index_column")
            if hint_index_column
            else None
        ),
        "hint_margin_minutes": hint_margin,
        "primary_keys": [validate_identifier(pk, "primary_key") for pk in primary_keys],
    }


def _format_bind_time(dt: datetime.datetime, engine: str):
    if engine == "sqlite":
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    return dt


def verify_table(
    source_conn,
    target_conn,
    table_config: dict,
    check_end_time: datetime.datetime,
    engine: str = "oracle",
    check_keys: bool = False,
    max_pk_rows: int = None,
) -> dict:
    """Verify row count (and optionally primary key sets) for a single table."""
    spec = validate_table_spec(table_config)
    table_name = spec["table_name"]
    date_column = spec["date_column"]
    hint_index_column = spec["hint_index_column"]
    primary_keys = spec["primary_keys"]
    if max_pk_rows is None:
        max_pk_rows = config.MAX_PK_COMPARE_ROWS

    check_start_time = check_end_time - datetime.timedelta(minutes=spec["gap_minutes"])

    print(f"\n[{table_name}] 검증 시작")
    print(f"  - 검증 구간: {check_start_time} <= {date_column} < {check_end_time}")

    query = _build_count_query(table_name, date_column, engine, hint_index_column)
    bind_vars = {
        "start_time": _format_bind_time(check_start_time, engine),
        "end_time": _format_bind_time(check_end_time, engine),
    }
    if hint_index_column and hint_index_column != date_column:
        margin = datetime.timedelta(minutes=spec["hint_margin_minutes"])
        bind_vars["hint_start"] = _format_bind_time(check_start_time - margin, engine)
        bind_vars["hint_end"] = _format_bind_time(check_end_time + margin, engine)
        print(
            f"  - 인덱스 보조 조건: {hint_index_column} "
            f"(검증 구간 ± {spec['hint_margin_minutes']}분)"
        )

    result = {
        "table_name": table_name,
        "window_start": check_start_time.isoformat(),
        "window_end": check_end_time.isoformat(),
        "status": "ERROR",
        "source_count": None,
        "target_count": None,
    }

    try:
        source_count = _execute_scalar(source_conn, query, bind_vars, engine)
        target_count = _execute_scalar(target_conn, query, bind_vars, engine)

        result["source_count"] = source_count
        result["target_count"] = target_count

        print(f"  - Source 건수: {source_count}")
        print(f"  - Target 건수: {target_count}")

        pk_mismatch = False
        if primary_keys and (check_keys or source_count != target_count):
            if max(source_count, target_count) > max_pk_rows:
                result["pk_check"] = "SKIPPED"
                print(
                    f"  - PK 대조 생략: 건수가 상한({max_pk_rows}건)을 초과합니다. "
                    "index_scan_gap_minutes를 줄이거나 MAX_PK_COMPARE_ROWS를 조정하세요."
                )
            else:
                pk_query = _build_pk_query(
                    table_name, date_column, primary_keys, engine, hint_index_column
                )
                src_keys = _fetch_keys(source_conn, pk_query, bind_vars, engine)
                tgt_keys = _fetch_keys(target_conn, pk_query, bind_vars, engine)
                missing_in_tgt = sorted(src_keys - tgt_keys)
                extra_in_tgt = sorted(tgt_keys - src_keys)
                result["pk_check"] = "DONE"

                if missing_in_tgt or extra_in_tgt:
                    pk_mismatch = True
                    result["source_only_count"] = len(missing_in_tgt)
                    result["target_only_count"] = len(extra_in_tgt)
                    result["source_only_keys"] = [list(k) for k in missing_in_tgt[:100]]
                    result["target_only_keys"] = [list(k) for k in extra_in_tgt[:100]]
                    print(
                        f"  - PK 차이: Source Only {len(missing_in_tgt)}건, "
                        f"Target Only {len(extra_in_tgt)}건"
                    )

        if source_count == target_count and not pk_mismatch:
            print("  -> 결과: [일치]")
            result["status"] = "MATCH"
        else:
            diff = source_count - target_count
            print(f"  -> 결과: [불일치] (건수 차이: {diff})")
            result["status"] = "MISMATCH"
    except Exception as e:
        print(f"  -> [오류] 쿼리 실행 중 에러 발생: {e}")
        result["error"] = str(e)

    return result


def save_last_sync_times(results: list, output_path: str = None):
    """Persist latest verification results to last_sync_times.json."""
    path = output_path or config.LAST_SYNC_TIME_FILE
    existing = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = {}

    for item in results:
        existing[item["table_name"]] = item

    with open(path, "w", encoding="utf-8") as f:
        json.dump(existing, f, indent=2, ensure_ascii=False)


def _close_quietly(conn):
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Oracle/SQLite 데이터 동기화 검증 도구")
    parser.add_argument(
        "--engine",
        choices=["oracle", "sqlite"],
        default=config.DB_ENGINE,
        help="사용할 DB 엔진 (기본: config.DB_ENGINE)",
    )
    parser.add_argument(
        "--config",
        dest="tables_config",
        default=None,
        help="테이블 명세 JSON 파일 경로",
    )
    parser.add_argument(
        "--check-keys",
        action="store_true",
        help="건수가 같아도 primary_keys 기준으로 누락/초과 행을 정밀 대조",
    )
    parser.add_argument(
        "--now",
        dest="now_iso",
        default=None,
        help="기준 현재 시각 수동 지정 (ISO 형식, 예: 2026-12-20T09:30:00)",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    engine = args.engine

    print(f"=== DB 데이터 동기화 검증 프로그램 시작 (engine: {engine}) ===")

    if args.now_iso:
        try:
            now = datetime.datetime.fromisoformat(args.now_iso)
        except ValueError:
            print(f"[오류] --now 값이 ISO 형식이 아닙니다: {args.now_iso!r}")
            return 2
    else:
        now = datetime.datetime.now()

    tables_config = load_tables_config(args.tables_config)

    if engine == "sqlite":
        src_cfg = config.SOURCE_DB_CONFIG_SQLITE
        tgt_cfg = config.TARGET_DB_CONFIG_SQLITE
    else:
        src_cfg = config.SOURCE_DB_CONFIG_ORACLE
        tgt_cfg = config.TARGET_DB_CONFIG_ORACLE

    print("\n[DB 연결 중...]")
    source_conn = None
    target_conn = None
    try:
        source_conn = get_connection(src_cfg, engine=engine)
        target_conn = get_connection(tgt_cfg, engine=engine)
        if not source_conn or not target_conn:
            print("[심각] DB 연결에 실패하여 프로그램을 종료합니다.")
            return 1

        print("[DB 연결 성공]")

        lag_seconds = config.VERIFICATION_LAG_SECONDS
        check_end_time = now - datetime.timedelta(seconds=lag_seconds)
        print(f"기준 시간(현재 - {lag_seconds}초): {check_end_time}")

        results = []
        for table in tables_config:
            try:
                res = verify_table(
                    source_conn,
                    target_conn,
                    table,
                    check_end_time,
                    engine=engine,
                    check_keys=args.check_keys,
                )
            except Exception as e:
                print(f"\n[오류] 테이블 설정 검증 실패: {e}")
                name = table.get("table_name") if isinstance(table, dict) else None
                res = {
                    "table_name": str(name or "<unknown>"),
                    "status": "ERROR",
                    "error": str(e),
                }
            results.append(res)
    finally:
        _close_quietly(target_conn)
        _close_quietly(source_conn)

    save_last_sync_times(results)

    success_count = sum(1 for r in results if r["status"] == "MATCH")
    fail_count = len(results) - success_count
    print("\n=== 검증 완료 ===")
    print(f"총 {len(results)}개 테이블 중: 성공 {success_count}, 실패 {fail_count}")
    return 0 if fail_count == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
