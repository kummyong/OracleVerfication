import os

# 스크립트가 실행되는 디렉토리의 절대 경로
SCRIPT_DIR = os.path.abspath(os.path.dirname(__file__))

# SQLite 관련 설정 (테스트용)
SOURCE_DB_CONFIG_SQLITE = {'db_file': os.path.join(SCRIPT_DIR, 'source.db')}
TARGET_DB_CONFIG_SQLITE = {'db_file': os.path.join(SCRIPT_DIR, 'target.db')}

# Oracle 관련 설정 (플레이스홀더)
# 실제 Oracle 연결 정보로 대체해야 합니다.
SOURCE_DB_CONFIG_ORACLE = {
    'user': 'your_oracle_source_user',
    'password': 'your_oracle_source_password',
    'dsn': 'your_oracle_source_dsn' # 예: 'localhost:1521/ORCL'
}
TARGET_DB_CONFIG_ORACLE = {
    'user': 'your_oracle_target_user',
    'password': 'your_oracle_target_password',
    'dsn': 'your_oracle_target_dsn' # 예: 'localhost:1521/ORCL'
}

# 기본적으로 SQLite 설정을 사용하도록 정의 (테스트용)
SOURCE_DB_CONFIG = SOURCE_DB_CONFIG_SQLITE
TARGET_DB_CONFIG = TARGET_DB_CONFIG_SQLITE

# 테이블 설정 파일 경로
TABLES_CONFIG_FILE = os.path.join(SCRIPT_DIR, 'tables_config.json')

# 마지막 동기화 시간 기록 파일 경로
LAST_SYNC_TIME_FILE = os.path.join(SCRIPT_DIR, 'last_sync_times.json')

# 대시보드 HTML 파일 경로
DASHBOARD_FILE = 'dashboard.html'

# 검증 딜레이 시간 (초 단위)
# 동기화가 완료되기를 기다리는 완충 시간 (예: 60초)
VERIFICATION_LAG_SECONDS = 60