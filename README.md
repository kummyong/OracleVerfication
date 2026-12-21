# Oracle DB 데이터 동기화 검증 프로그램

소스(Source) DB와 타겟(Target) DB 간의 데이터 동기화 상태를 지연 시간(Lag)을 고려한 반개구간(`[Start, End)`)으로 검증하는 파이썬 도구입니다.
`python-oracledb`(Thin 모드, Instant Client 불필요)와 로컬 테스트용 **SQLite** 엔진을 모두 지원합니다.

## 1. 주요 기능
*   **지연 완충 검증 구간**: `[now - lag - gap, now - lag)` 반개구간으로 경계값 중복/누락 없이 건수(`COUNT(*)`) 검증
*   **PK 불일치 정밀 대조**: 건수가 다르거나 `--check-keys` 지정 시 `primary_keys` 기준으로 `Source Only` / `Target Only` 키 추출
*   **Oracle 인덱스 힌트 & 보안**: `hint_index_column` 지원, 모든 SQL 식별자 정규식 화이트리스트 검증
*   **검증 이력 저장 및 종료 코드**: `last_sync_times.json`에 최신 검증 결과를 기록하고, 연결 실패/불일치 시 exit code `1` 반환(배치/cron 연동)
*   **`.env` 기반 설정 분리**: DB 비밀번호를 코드에 평문 저장하지 않고 환경 변수로 관리

## 2. 설치 및 설정

### 라이브러리 설치
```bash
pip install -r requirements.txt
```

### 환경 변수 설정
`.env.example` 파일을 복사하여 `.env` 파일을 생성하고 접속 정보를 입력합니다.
```bash
cp .env.example .env
```

```env
DB_ENGINE=oracle
ORACLE_SOURCE_USER=your_source_user
ORACLE_SOURCE_PASSWORD=your_source_password
ORACLE_SOURCE_DSN=localhost:1521/ORCL

ORACLE_TARGET_USER=your_target_user
ORACLE_TARGET_PASSWORD=your_target_password
ORACLE_TARGET_DSN=localhost:1521/ORCL_TGT

VERIFICATION_LAG_SECONDS=60
```

### 테이블 명세 설정 (`tables_config.json`)
```json
[
    {
        "table_name": "SALES",
        "primary_keys": ["ID"],
        "date_column": "SALE_TIMESTAMP",
        "hint_index_column": "REG_DT",
        "index_scan_gap_minutes": 720
    }
]
```

## 3. 실행 및 테스트

```bash
# Oracle 검증 실행
python verify_sync.py

# 건수가 같아도 PK 단위 누락/상쇄 여부까지 정밀 대조
python verify_sync.py --check-keys

# 로컬 SQLite 테스트 모드로 실행
python verify_sync.py --engine sqlite

# 단위/통합 테스트 실행
pytest -v
```
