"""Source vs Target DB sync verification tool (python-oracledb & SQLite)."""

import argparse
import collections
import datetime
import decimal
import hashlib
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
        # OracleMigration의 설정 파일처럼 BOM이 붙은 파일도 읽습니다.
        with open(path, "r", encoding="utf-8-sig") as f:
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


THICK_REQUIRED_CODES = ("DPY-3001", "DPY-3010", "DPY-3015", "ORA-12660")


def enable_thick_mode(oracledb, lib_dir: str):
    """lib_dir이 있으면 Thick 모드를 켭니다. 'auto'면 PATH에서 Oracle Client를 찾습니다."""
    lib_dir = (lib_dir or "").strip().strip('"')
    if not lib_dir:
        return
    # 같은 값으로 여러 번 불러도 처음 한 번만 적용됩니다.
    if lib_dir.lower() == "auto":
        oracledb.init_oracle_client()
    else:
        oracledb.init_oracle_client(lib_dir=lib_dir)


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
        enable_thick_mode(oracledb, config.ORACLE_CLIENT_LIB_DIR)
    except Exception as e:
        print(
            f"[오류] Oracle Client를 불러오지 못했습니다 (ORACLE_CLIENT_LIB_DIR={config.ORACLE_CLIENT_LIB_DIR!r}). "
            "oci.dll이 들어 있는 폴더인지, 파이썬과 Oracle Client가 모두 64비트인지 확인하세요."
            f" 원인: {e}"
        )
        return None

    # NUMBER를 float로 받으면 큰 수의 차이를 놓치므로 Decimal로, LOB은 내용으로 받습니다.
    oracledb.defaults.fetch_decimals = True
    oracledb.defaults.fetch_lobs = False
    try:
        return oracledb.connect(user=user, password=password, dsn=dsn)
    except Exception as e:
        print(f"[오류] Oracle DB 연결 실패 ({dsn}): {e}")
        if oracledb.is_thin_mode() and any(code in str(e) for code in THICK_REQUIRED_CODES):
            print("  -> Thin 모드로는 접속할 수 없는 DB입니다. ORACLE_CLIENT_LIB_DIR에 Oracle Client 폴더를 지정하세요.")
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


def _fetch_rows(conn, query: str, params, engine: str) -> list:
    if engine == "sqlite":
        cur = conn.cursor()
        try:
            cur.execute(query, params)
            return [tuple(_normalize_value(v) for v in row) for row in cur]
        finally:
            cur.close()

    with conn.cursor() as cur:
        cur.arraysize = 5000
        cur.execute(query, params)
        return [tuple(_normalize_value(v) for v in row) for row in cur]


def _normalize_value(value):
    """비교할 수 있는 값으로 바꿉니다. 긴 값은 메모리를 아끼려고 해시로 바꿉니다."""
    if type(value).__name__ == "DbObject":
        raise ValueError("객체 타입 컬럼은 값을 비교할 수 없습니다.")
    if value != value:  # NaN은 자기 자신과도 다르므로 같은 값으로 맞춤
        return "NaN"
    if isinstance(value, (str, bytes)) and len(value) > 200:
        raw = value.encode("utf-8", "surrogatepass") if isinstance(value, str) else value
        return f"{type(value).__name__}:sha256:{hashlib.sha256(raw).hexdigest()}"
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=_json_default)
    return value


def _fetch_columns(conn, table_name: str, engine: str) -> list:
    """Return the table's column names exactly as the DB reports them."""
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT * FROM {table_name} WHERE 1 = 0")
        return [d[0] for d in cur.description]
    finally:
        cur.close()


def _key_sort(key: tuple):
    """NULL이나 서로 다른 타입이 섞여도 정렬되게 합니다."""
    return tuple((v is None, type(v).__name__, 0 if v is None else v) for v in key)


def _json_default(value):
    if isinstance(value, decimal.Decimal):
        return int(value) if value == value.to_integral_value() else str(value)
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    return str(value)


TABLE_ALIAS = "t"
# 결과에 남길 키 목록의 최대 개수 (전체 개수는 따로 기록)
MAX_REPORTED_KEYS = 100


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
    full_table: bool = False,
) -> str:
    """Build count query for [start_time, end_time), or the whole table."""
    if full_table:
        return f"SELECT COUNT(*) FROM {table_name} {TABLE_ALIAS}"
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
    full_table: bool = False,
) -> str:
    pk_cols = ", ".join(f"{TABLE_ALIAS}.{pk}" for pk in primary_keys)
    if full_table:
        return f"SELECT {pk_cols} FROM {table_name} {TABLE_ALIAS}"
    return (
        f"SELECT {_build_hint(engine, hint_index_column)}{pk_cols} "
        f"FROM {table_name} {TABLE_ALIAS} "
        f"WHERE {_build_where_clause(date_column, hint_index_column)}"
    )


def _resolve_value_columns(source_conn, target_conn, table_name, primary_keys, engine):
    """양쪽에 모두 있는 컬럼을 (키, 나머지, 원본에만, 대상에만)으로 나눕니다."""
    src_cols = _fetch_columns(source_conn, table_name, engine)
    tgt_cols = _fetch_columns(target_conn, table_name, engine)
    common = [c for c in src_cols if c in set(tgt_cols)]
    by_upper = {c.upper(): c for c in common}
    missing = [pk for pk in primary_keys if pk.upper() not in by_upper]
    if missing:
        raise ValueError(f"양쪽 테이블에 모두 있어야 하는 키 컬럼이 없습니다: {missing}")
    keys = [by_upper[pk.upper()] for pk in primary_keys]
    others = [c for c in common if c not in set(keys)]
    return (
        keys,
        others,
        [c for c in src_cols if c not in set(tgt_cols)],
        [c for c in tgt_cols if c not in set(src_cols)],
    )


def validate_table_spec(table_config, full_table: bool = False) -> dict:
    """Validate one table spec and return normalized values (raises ValueError)."""
    if not isinstance(table_config, dict):
        raise ValueError(f"테이블 설정 항목은 객체(dict)여야 합니다: {table_config!r}")
    for key in ("table_name",) if full_table else ("table_name", "date_column"):
        if key not in table_config:
            raise ValueError(f"필수 설정 '{key}'가 없습니다: {table_config!r}")

    date_column = None
    if not full_table:
        date_column = table_config["date_column"]
        if str(date_column or "CHECK_ME").strip().upper() == "CHECK_ME":
            raise ValueError(
                f"[{table_config['table_name']}] date_column이 지정되지 않았습니다. "
                "날짜 컬럼이 없는 테이블은 --all로 검증하세요."
            )
        validate_identifier(date_column, "date_column")

    try:
        # index_scan_gap_minutes는 예전 이름입니다. OracleMigration에서는 같은 이름이 다른 뜻
        # (0이면 끔)이므로, 0이면 기본값을 쓰고 새 이름이 있으면 그것을 먼저 씁니다.
        gap_minutes = table_config.get("verify_window_minutes")
        if gap_minutes is None:
            gap_minutes = int(table_config.get("index_scan_gap_minutes") or 0) or 720
        gap_minutes = int(gap_minutes)
        hint_margin = int(table_config.get("hint_margin_minutes", 60))
    except (TypeError, ValueError):
        raise ValueError(
            "verify_window_minutes / hint_margin_minutes는 정수여야 합니다: "
            f"{table_config!r}"
        )
    if gap_minutes <= 0 or hint_margin < 0:
        raise ValueError(
            "verify_window_minutes는 양수, hint_margin_minutes는 0 이상이어야 합니다: "
            f"{table_config!r}"
        )

    primary_keys = table_config.get("primary_keys") or []
    if not isinstance(primary_keys, list):
        raise ValueError(f"primary_keys는 배열이어야 합니다: {primary_keys!r}")

    hint_index_column = table_config.get("hint_index_column")
    return {
        "table_name": validate_identifier(table_config["table_name"], "table_name"),
        "date_column": date_column,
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


def _compare_keys(result: dict, src_keys: list, tgt_keys: list, allow_target_extra: bool) -> bool:
    """키 목록을 비교해 결과에 기록하고, 불일치가 있으면 True를 반환합니다."""
    # 키가 유일하지 않은 경우의 건수 차이도 잡도록 개수까지 비교
    src_counter = collections.Counter(src_keys)
    tgt_counter = collections.Counter(tgt_keys)
    missing_in_tgt = sorted((src_counter - tgt_counter).elements(), key=_key_sort)
    extra_in_tgt = sorted((tgt_counter - src_counter).elements(), key=_key_sort)
    result["pk_check"] = "DONE"
    if missing_in_tgt or extra_in_tgt:
        result["source_only_count"] = len(missing_in_tgt)
        result["target_only_count"] = len(extra_in_tgt)
        result["source_only_keys"] = [list(k) for k in missing_in_tgt[:MAX_REPORTED_KEYS]]
        result["target_only_keys"] = [list(k) for k in extra_in_tgt[:MAX_REPORTED_KEYS]]
        print(
            f"  - PK 차이: Source Only {len(missing_in_tgt)}건, "
            f"Target Only {len(extra_in_tgt)}건"
            + (" (Target Only 허용)" if allow_target_extra else "")
        )
    return bool(missing_in_tgt or (extra_in_tgt and not allow_target_extra))


def _compare_values(result: dict, src_rows: list, tgt_rows: list, key_len: int, columns: list) -> bool:
    """키가 같은 행의 나머지 값을 비교합니다. 값 자체는 남기지 않고 키와 컬럼 이름만 기록합니다."""
    tgt_by_key = {row[:key_len]: row[key_len:] for row in tgt_rows}
    diff_count = 0
    diffs = []
    for row in src_rows:
        other = tgt_by_key.get(row[:key_len])
        if other is None or row[key_len:] == other:
            continue
        diff_count += 1
        if len(diffs) < MAX_REPORTED_KEYS:
            changed = [c for c, a, b in zip(columns, row[key_len:], other) if a != b]
            diffs.append({"key": list(row[:key_len]), "columns": changed})
    result["value_check"] = "DONE"
    result["value_diff_count"] = diff_count
    if diffs:
        result["value_diffs"] = diffs
        print(f"  - 값 차이: {diff_count}건")
        for d in diffs[:5]:
            print(f"      키 {json.dumps(d['key'], ensure_ascii=False, default=_json_default)}: {', '.join(d['columns'])}")
    return diff_count > 0


def verify_table(
    source_conn,
    target_conn,
    table_config: dict,
    check_end_time: datetime.datetime,
    engine: str = "oracle",
    check_keys: bool = False,
    max_pk_rows: int = None,
    check_values: bool = False,
    allow_target_extra: bool = False,
    check_start_time: datetime.datetime = None,
    full_table: bool = False,
) -> dict:
    """Verify row count (and optionally keys / column values) for a single table.

    status: MATCH / MISMATCH / INCOMPLETE(요청한 비교를 하지 못해 판단할 수 없음) / ERROR
    """
    spec = validate_table_spec(table_config, full_table)
    table_name = spec["table_name"]
    date_column = spec["date_column"]
    hint_index_column = spec["hint_index_column"]
    primary_keys = spec["primary_keys"]
    if max_pk_rows is None:
        max_pk_rows = config.MAX_PK_COMPARE_ROWS

    print(f"\n[{table_name}] 검증 시작")
    bind_vars = {}
    if full_table:
        print("  - 검증 구간: 전체 행 (날짜 조건 없음)")
    else:
        if check_start_time is None:
            check_start_time = check_end_time - datetime.timedelta(minutes=spec["gap_minutes"])
        print(f"  - 검증 구간: {check_start_time} <= {date_column} < {check_end_time}")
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

    query = _build_count_query(table_name, date_column, engine, hint_index_column, full_table)
    result = {
        "table_name": table_name,
        "window_start": None if full_table else check_start_time.isoformat(),
        "window_end": None if full_table else check_end_time.isoformat(),
        "status": "ERROR",
        "source_count": None,
        "target_count": None,
    }

    try:
        source_count = int(_execute_scalar(source_conn, query, bind_vars, engine))
        target_count = int(_execute_scalar(target_conn, query, bind_vars, engine))

        result["source_count"] = source_count
        result["target_count"] = target_count

        print(f"  - Source 건수: {source_count}")
        print(f"  - Target 건수: {target_count}")
        if source_count == 0 and target_count == 0:
            print("  - [주의] 양쪽 모두 0건입니다. 검증 구간이 맞는지 확인하세요.")

        mismatch = source_count != target_count and not (
            allow_target_extra and target_count > source_count
        )
        incomplete = None
        detail_requested = check_keys or check_values or allow_target_extra
        if detail_requested and not primary_keys:
            incomplete = "primary_keys가 없어 키와 값을 비교할 수 없습니다."
        elif primary_keys and (detail_requested or source_count != target_count):
            if max(source_count, target_count) > max_pk_rows:
                result["pk_check"] = "SKIPPED"
                incomplete = (
                    f"건수가 상한({max_pk_rows}건)을 초과해 키와 값을 비교하지 않았습니다. "
                    "검증 기간을 줄이거나 MAX_PK_COMPARE_ROWS를 조정하세요."
                )
            else:
                key_columns, value_columns = primary_keys, []
                if check_values:
                    keys, others, src_extra, tgt_extra = _resolve_value_columns(
                        source_conn, target_conn, table_name, primary_keys, engine
                    )
                    key_columns = [f'"{c}"' for c in keys]
                    value_columns = others
                    if src_extra or tgt_extra:
                        result["source_only_columns"] = src_extra
                        result["target_only_columns"] = tgt_extra
                        print(
                            "  - [주의] 한쪽에만 있는 컬럼은 비교하지 않습니다: "
                            f"Source {src_extra}, Target {tgt_extra}"
                        )
                row_query = _build_pk_query(
                    table_name,
                    date_column,
                    key_columns + [f'"{c}"' for c in value_columns],
                    engine,
                    hint_index_column,
                    full_table,
                )
                src_rows = _fetch_rows(source_conn, row_query, bind_vars, engine)
                tgt_rows = _fetch_rows(target_conn, row_query, bind_vars, engine)
                n = len(primary_keys)
                src_keys = [row[:n] for row in src_rows]
                tgt_keys = [row[:n] for row in tgt_rows]
                if _compare_keys(result, src_keys, tgt_keys, allow_target_extra):
                    mismatch = True
                if check_values:
                    if len(set(src_keys)) < len(src_keys) or len(set(tgt_keys)) < len(tgt_keys):
                        result["value_check"] = "SKIPPED"
                        incomplete = "primary_keys 값이 중복되어 행끼리 짝지을 수 없습니다. 설정을 확인하세요."
                    elif _compare_values(result, src_rows, tgt_rows, n, value_columns):
                        mismatch = True

        if incomplete:
            print(f"  - [주의] {incomplete}")
        if mismatch:
            print(f"  -> 결과: [불일치] (건수 차이: {source_count - target_count})")
            result["status"] = "MISMATCH"
        elif incomplete and detail_requested:
            print("  -> 결과: [확인 불가]")
            result["status"] = "INCOMPLETE"
            result["reason"] = incomplete
        else:
            if check_values:
                scope = "건수·키·값"
            else:
                scope = "건수·키" if result.get("pk_check") == "DONE" else "건수"
            print(f"  -> 결과: [일치] ({scope} 비교)")
            result["status"] = "MATCH"
    except Exception as e:
        print(f"  -> [오류] 쿼리 실행 중 에러 발생: {e}")
        result["status"] = "ERROR"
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
            if not isinstance(existing, dict):
                raise ValueError("최상위 구조가 객체가 아닙니다.")
        except ValueError as e:
            # 읽을 수 없는 이전 기록을 덮어쓰지 않도록 따로 남겨 둡니다.
            backup = path + ".corrupt"
            os.replace(path, backup)
            print(f"[주의] 이전 결과 파일을 읽지 못해 {backup}(으)로 옮겼습니다: {e}")
            existing = {}

    for item in results:
        existing[item["table_name"]] = item

    # 먼저 문자열로 만들고 임시 파일에 쓴 뒤 바꿔, 중간에 실패해도 이전 기록이 남게 합니다.
    text = json.dumps(existing, indent=2, ensure_ascii=False, default=_json_default)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp_path, path)


def _parse_time(value: str, option: str) -> datetime.datetime:
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{option} 값이 ISO 형식이 아닙니다: {value!r}")
    if parsed.tzinfo is not None:
        raise ValueError(f"{option} 값은 시간대 없이 DB 시각으로 적어 주세요: {value!r}")
    return parsed


def get_current_time(conn, engine: str) -> datetime.datetime:
    """원본 DB의 현재 시각을 반환합니다. PC와 DB의 시간대가 달라도 구간이 어긋나지 않게 합니다."""
    if engine == "sqlite":
        return datetime.datetime.now()
    return _execute_scalar(conn, "SELECT CAST(SYSTIMESTAMP AS TIMESTAMP) FROM DUAL", {}, engine)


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
        help="기준 현재 시각 수동 지정 (ISO 형식, 예: 2026-12-20T09:30:00). 기본은 원본 DB 시각",
    )
    parser.add_argument(
        "--check-values",
        action="store_true",
        help="primary_keys가 같은 행의 나머지 컬럼 값까지 비교 (--check-keys 포함)",
    )
    parser.add_argument(
        "--allow-target-extra",
        action="store_true",
        help="대상에만 있는 행을 불일치로 보지 않음 (대상에 다른 데이터가 이미 있을 때)",
    )
    parser.add_argument(
        "--all",
        dest="full_table",
        action="store_true",
        help="날짜 조건 없이 테이블 전체 검증 (날짜가 NULL인 행과 날짜 컬럼이 없는 테이블 포함)",
    )
    parser.add_argument("--start", default=None, help="검증 시작 시각 (ISO 형식, 포함)")
    parser.add_argument("--end", default=None, help="검증 종료 시각 (ISO 형식, 미포함). 기본은 현재 - 지연 시간")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    engine = args.engine

    print(f"=== DB 데이터 동기화 검증 프로그램 시작 (engine: {engine}) ===")

    try:
        now = _parse_time(args.now_iso, "--now") if args.now_iso else None
        start_time = _parse_time(args.start, "--start") if args.start else None
        end_time = _parse_time(args.end, "--end") if args.end else None
        if args.full_table and (start_time or end_time):
            raise ValueError("--all은 --start/--end와 함께 쓸 수 없습니다.")
        if end_time and not start_time:
            raise ValueError("--end는 --start와 함께 써야 합니다.")
        if start_time and end_time and start_time >= end_time:
            raise ValueError("--start는 --end보다 앞이어야 합니다.")
    except ValueError as e:
        print(f"[오류] {e}")
        return 2

    tables_config = load_tables_config(args.tables_config)

    disabled = [t for t in tables_config if isinstance(t, dict) and t.get("enabled", True) is False]
    tables_config = [t for t in tables_config if not (isinstance(t, dict) and t.get("enabled", True) is False)]
    if disabled:
        print(f"enabled가 false인 테이블 {len(disabled)}개는 검증하지 않습니다.")
    if not tables_config:
        print("[오류] 검증할 테이블이 없습니다. 테이블 설정 파일을 확인하세요.")
        return 1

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

        check_end_time = end_time
        if check_end_time is None and not args.full_table:
            if now is None:
                try:
                    now = get_current_time(source_conn, engine)
                except Exception as e:
                    print(f"[심각] 원본 DB의 현재 시각을 읽지 못해 종료합니다: {e}")
                    return 1
            lag_seconds = config.VERIFICATION_LAG_SECONDS
            check_end_time = now - datetime.timedelta(seconds=lag_seconds)
            print(f"기준 시간(현재 - {lag_seconds}초): {check_end_time}")
        if start_time and start_time >= check_end_time:
            print(f"[오류] --start가 검증 종료 시각({check_end_time})보다 앞이어야 합니다.")
            return 2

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
                    check_values=args.check_values,
                    allow_target_extra=args.allow_target_extra,
                    check_start_time=start_time,
                    full_table=args.full_table,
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

    saved = True
    try:
        save_last_sync_times(results)
    except OSError as e:
        saved = False
        print(f"[오류] 검증 결과를 파일에 저장하지 못했습니다: {e}")

    success_count = sum(1 for r in results if r["status"] == "MATCH")
    fail_count = len(results) - success_count
    print("\n=== 검증 완료 ===")
    print(f"총 {len(results)}개 테이블 중: 성공 {success_count}, 실패 {fail_count}")
    for label, status in (("불일치", "MISMATCH"), ("확인 불가", "INCOMPLETE"), ("오류", "ERROR")):
        names = [r["table_name"] for r in results if r["status"] == status]
        if names:
            print(f"  - {label}: {', '.join(names)}")
    if not args.check_values:
        print("※ 컬럼 값은 비교하지 않았습니다. 값까지 확인하려면 --check-values를 붙이세요.")
    return 0 if fail_count == 0 and saved else 1


if __name__ == "__main__":
    sys.exit(main())
