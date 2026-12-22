import os

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

# 스크립트가 실행되는 디렉토리의 절대 경로
SCRIPT_DIR = os.path.abspath(os.path.dirname(__file__))

# 실행 엔진: 'oracle' 또는 'sqlite' (기본값: 'oracle')
DB_ENGINE = os.environ.get("DB_ENGINE", "oracle").lower()

# SQLite 관련 설정 (로컬 테스트용)
SOURCE_DB_CONFIG_SQLITE = {
    "db_file": os.environ.get("SOURCE_SQLITE_PATH", os.path.join(SCRIPT_DIR, "source.db"))
}
TARGET_DB_CONFIG_SQLITE = {
    "db_file": os.environ.get("TARGET_SQLITE_PATH", os.path.join(SCRIPT_DIR, "target.db"))
}

# Oracle 관련 설정 (환경 변수 또는 .env 파일에서 로드)
SOURCE_DB_CONFIG_ORACLE = {
    "user": os.environ.get("ORACLE_SOURCE_USER", ""),
    "password": os.environ.get("ORACLE_SOURCE_PASSWORD", ""),
    "dsn": os.environ.get("ORACLE_SOURCE_DSN", ""),
}
TARGET_DB_CONFIG_ORACLE = {
    "user": os.environ.get("ORACLE_TARGET_USER", ""),
    "password": os.environ.get("ORACLE_TARGET_PASSWORD", ""),
    "dsn": os.environ.get("ORACLE_TARGET_DSN", ""),
}

# Thick 모드에 쓸 Oracle Client 폴더 (oci.dll이 있는 폴더, 'auto'면 PATH에서 찾음). 비우면 Thin 모드
ORACLE_CLIENT_LIB_DIR = os.environ.get("ORACLE_CLIENT_LIB_DIR", "")

# 현재 활성 엔진에 따른 기본 설정
if DB_ENGINE == "sqlite":
    SOURCE_DB_CONFIG = SOURCE_DB_CONFIG_SQLITE
    TARGET_DB_CONFIG = TARGET_DB_CONFIG_SQLITE
else:
    SOURCE_DB_CONFIG = SOURCE_DB_CONFIG_ORACLE
    TARGET_DB_CONFIG = TARGET_DB_CONFIG_ORACLE

# 테이블 설정 파일 경로
TABLES_CONFIG_FILE = os.environ.get(
    "TABLES_CONFIG_FILE", os.path.join(SCRIPT_DIR, "tables_config.json")
)

# 마지막 동기화 검증 시간 기록 파일 경로
LAST_SYNC_TIME_FILE = os.environ.get(
    "LAST_SYNC_TIME_FILE", os.path.join(SCRIPT_DIR, "last_sync_times.json")
)

# 검증 딜레이 시간 (초 단위)
VERIFICATION_LAG_SECONDS = int(os.environ.get("VERIFICATION_LAG_SECONDS", "60"))

# PK 정밀 대조 시 한쪽에서 가져올 최대 행 수 (초과 시 PK 대조 생략)
MAX_PK_COMPARE_ROWS = int(os.environ.get("MAX_PK_COMPARE_ROWS", "100000"))
