import os
import sys
import json
import datetime
import config
import cx_Oracle

def load_tables_config():
    """테이블 설정 파일을 로드합니다."""
    try:
        with open(config.TABLES_CONFIG_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"[오류] 테이블 설정 파일을 찾을 수 없습니다: {config.TABLES_CONFIG_FILE}")
        sys.exit(1)
    except json.JSONDecodeError:
        print(f"[오류] 테이블 설정 파일 형식이 올바르지 않습니다: {config.TABLES_CONFIG_FILE}")
        sys.exit(1)

def get_connection(db_config):
    """Oracle 데이터베이스 연결을 생성합니다."""
    try:
        # dsn이 host:port/service_name 형식이면 cx_Oracle.makedsn 사용 불필요
        # 단순히 connect에 dsn 인자로 전달
        dsn = db_config.get('dsn')
        user = db_config.get('user')
        password = db_config.get('password')
        
        connection = cx_Oracle.connect(
            user=user,
            password=password,
            dsn=dsn
        )
        return connection
    except cx_Oracle.DatabaseError as e:
        error, = e.args
        print(f"[오류] DB 연결 실패 ({db_config.get('dsn')}): {error.message}")
        # 실제 환경에서는 여기서 프로그램을 종료하거나 해당 DB만 스킵할 수 있음
        # 일단 None 반환 후 처리
        return None

def verify_table(source_conn, target_conn, table_config, check_end_time):
    """
    단일 테이블에 대한 데이터 동기화 검증을 수행합니다.
    검증 구간: (check_end_time - index_scan_gap_minutes) ~ check_end_time
    """
    table_name = table_config['table_name']
    date_column = table_config['date_column']
    gap_minutes = table_config.get('index_scan_gap_minutes', 720) # 기본값 12시간

    # 검증 구간 계산
    check_start_time = check_end_time - datetime.timedelta(minutes=gap_minutes)

    print(f"\n[{table_name}] 검증 시작")
    print(f"  - 검증 구간: {check_start_time} ~ {check_end_time}")
    
    # 쿼리 준비 (바인딩 변수 사용)
    query = f"""
        SELECT COUNT(*)
        FROM {table_name}
        WHERE {date_column} BETWEEN :start_time AND :end_time
    """
    
    # cx_Oracle은 datetime 객체를 바인딩 변수로 바로 사용 가능
    bind_vars = {
        'start_time': check_start_time,
        'end_time': check_end_time
    }

    try:
        # Source 조회
        source_cursor = source_conn.cursor()
        source_cursor.execute(query, bind_vars)
        source_count = source_cursor.fetchone()[0]
        source_cursor.close()

        # Target 조회
        target_cursor = target_conn.cursor()
        target_cursor.execute(query, bind_vars)
        target_count = target_cursor.fetchone()[0]
        target_cursor.close()

        print(f"  - Source 건수: {source_count}")
        print(f"  - Target 건수: {target_count}")

        if source_count == target_count:
            print(f"  -> 결과: [일치]")
            return True
        else:
            diff = source_count - target_count
            print(f"  -> 결과: [불일치] (차이: {diff})")
            return False

    except cx_Oracle.DatabaseError as e:
        error, = e.args
        print(f"  -> [오류] 쿼리 실행 중 에러 발생: {error.message}")
        return False

def main():
    print("=== Oracle DB 데이터 동기화 검증 프로그램 시작 ===")
    
    # 1. 설정 로드
    tables_config = load_tables_config()
    
    # 2. DB 연결
    print("\n[DB 연결 중...]")
    # config.py의 ORACLE 설정을 가져옵니다.
    # 사용자가 아직 config.py를 수정하지 않았을 경우를 대비해 예외처리나 안내가 필요할 수 있음
    if not hasattr(config, 'SOURCE_DB_CONFIG_ORACLE') or not hasattr(config, 'TARGET_DB_CONFIG_ORACLE'):
         print("[오류] config.py에 Oracle 설정(SOURCE_DB_CONFIG_ORACLE, TARGET_DB_CONFIG_ORACLE)이 없습니다.")
         sys.exit(1)

    source_conn = get_connection(config.SOURCE_DB_CONFIG_ORACLE)
    target_conn = get_connection(config.TARGET_DB_CONFIG_ORACLE)

    if not source_conn or not target_conn:
        print("[심각] DB 연결에 실패하여 프로그램을 종료합니다.")
        return

    print("[DB 연결 성공]")

    # 3. 기준 시간 설정
    now = datetime.datetime.now()
    lag_seconds = getattr(config, 'VERIFICATION_LAG_SECONDS', 60)
    check_end_time = now - datetime.timedelta(seconds=lag_seconds)
    
    print(f"기준 시간(현재 - {lag_seconds}초): {check_end_time}")

    # 4. 각 테이블 검증 수행
    success_count = 0
    fail_count = 0
    
    for table in tables_config:
        result = verify_table(source_conn, target_conn, table, check_end_time)
        if result:
            success_count += 1
        else:
            fail_count += 1

    # 5. 종료 및 요약
    if source_conn:
        source_conn.close()
    if target_conn:
        target_conn.close()

    print(f"\n=== 검증 완료 ===")
    print(f"총 {len(tables_config)}개 테이블 중: 성공 {success_count}, 실패 {fail_count}")

if __name__ == "__main__":
    main()
