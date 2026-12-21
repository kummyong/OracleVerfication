# Oracle DB 데이터 동기화 검증 프로그램

소스(Source) DB와 타겟(Target) DB 간의 데이터 동기화 상태를 지연 시간(Lag)을 고려한 반개구간(`[Start, End)`)으로 검증하는 파이썬 도구입니다.
`python-oracledb`(Thin 모드, Instant Client 불필요)와 로컬 테스트용 **SQLite** 엔진을 모두 지원합니다.

## 1. 주요 기능
*   **지연 완충 검증 구간**: `[now - lag - gap, now - lag)` 반개구간으로 경계값 중복/누락 없이 건수(`COUNT(*)`) 검증
*   **PK 불일치 정밀 대조**: 건수가 다르거나 `--check-keys` 지정 시 `primary_keys` 기준으로 `Source Only` / `Target Only` 키 추출
*   **Oracle 인덱스 힌트 & 보안**: `hint_index_column` 지원(테이블 별칭 기반 힌트 + 보조 범위 조건), 모든 SQL 식별자 정규식 화이트리스트 검증
*   **PK 대조 상한**: 한쪽 건수가 `MAX_PK_COMPARE_ROWS`(기본 100,000)를 넘으면 메모리 보호를 위해 PK 대조를 생략(`pk_check: "SKIPPED"`)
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
        "hint_margin_minutes": 60,
        "index_scan_gap_minutes": 720
    }
]
```

| 항목 | 필수 | 설명 |
|---|---|---|
| `table_name` | O | 검증 대상 테이블 (`SCHEMA.TABLE` 형식 가능) |
| `date_column` | O | 검증 구간을 거는 생성/수정 일시 컬럼 |
| `index_scan_gap_minutes` | | 검증 구간 길이(분), 기본 720 |
| `primary_keys` | | PK 컬럼 목록. 지정 시 PK 단위 누락/초과 대조 |
| `hint_index_column` | | Oracle `INDEX` 힌트를 줄 인덱스 컬럼 |
| `hint_margin_minutes` | | 기본 60. 아래 참고 |

**`hint_index_column` 동작**
*   `date_column`과 같으면: 힌트만 추가합니다.
*   `date_column`과 다르면: 힌트와 함께 `hint_index_column`에 `[검증 시작 - margin, 검증 종료 + margin)` 범위 조건을 추가해 인덱스 범위 스캔이 되도록 합니다.
    *   ⚠️ 두 컬럼 값의 차이가 `hint_margin_minutes`를 넘는 행은 검증에서 **제외**됩니다. 두 컬럼의 최대 시차보다 넉넉하게 설정하세요.

설정 항목에 오류(필수 키 누락, 잘못된 타입 등)가 있으면 해당 테이블만 `ERROR`로 기록하고 나머지 테이블 검증은 계속합니다.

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

### 종료 코드
| 코드 | 의미 |
|---|---|
| 0 | 모든 테이블 일치 |
| 1 | 불일치, 쿼리/설정 오류 또는 DB 연결 실패 |
| 2 | 잘못된 실행 인자 (예: `--now` 형식 오류) |
