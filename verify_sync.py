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
        cur.execute(query, params)
        return {tuple(row) for row in cur.fetchall()}


def _build_count_query(
    table_name: str,
    date_column: str,
    engine: str,
    hint_index_column: str = None,
) -> str:
    """Build half-open interval count query [start_time, end_time)."""
    if engine == "sqlite":
        return (
            f"SELECT COUNT(*) FROM {table_name} "
            f"WHERE {date_column} >= :start_time AND {date_column} < :end_time"
        )

    hint = ""
    if hint_index_column:
        validate_identifier(hint_index_column, "hint_index_column")
        # Oracle hint syntax using validated table/column names
        hint = f"/*+ INDEX({table_name} ({hint_index_column})) */ "
    return (
        f"SELECT {hint}COUNT(*) FROM {table_name} "
        f"WHERE {date_column} >= :start_time AND {date_column} < :end_time"
    )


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
) -> dict:
    """Verify row count (and optionally primary key sets) for a single table."""
    table_name = validate_identifier(table_config["table_name"], "table_name")
    date_column = validate_identifier(table_config["date_column"], "date_column")
    gap_minutes = int(table_config.get("index_scan_gap_minutes", 720))
    hint_index_column = table_config.get("hint_index_column")
    primary_keys = [
        validate_identifier(pk, "primary_key")
        for pk in table_config.get("primary_keys", [])
    ]

    check_start_time = check_end_time - datetime.timedelta(minutes=gap_minutes)

    print(f"\n[{table_name}] 검증 시작")
    print(f"  - 검증 구간: {check_start_time} <= {date_column} < {check_end_time}")

    query = _build_count_query(table_name, date_column, engine, hint_index_column)
    bind_vars = {
        "start_time": _format_bind_time(check_start_time, engine),
        "end_time": _format_bind_time(check_end_time, engine),
    }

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
            pk_cols = ", ".join(primary_keys)
            pk_query = (
                f"SELECT {pk_cols} FROM {table_name} "
                f"WHERE {date_column} >= :start_time AND {date_column} < :end_time"
            )
            src_keys = _fetch_keys(source_conn, pk_query, bind_vars, engine)
            tgt_keys = _fetch_keys(target_conn, pk_query, bind_vars, engine)
            missing_in_tgt = sorted(src_keys - tgt_keys)
            extra_in_tgt = sorted(tgt_keys - src_keys)

            if missing_in_tgt or extra_in_tgt:
                pk_mismatch = True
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

        if args.now_iso:
            now = datetime.datetime.fromisoformat(args.now_iso)
        else:
            now = datetime.datetime.now()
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
            except ValueError as e:
                print(f"\n[오류] 테이블 설정 검증 실패: {e}")
                res = {
                    "table_name": str(table.get("table_name", "<unknown>")),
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
