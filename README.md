# Oracle DB 데이터 동기화 검증 프로그램

소스(Source) DB와 타겟(Target) DB 간의 데이터 동기화 상태를 지연 시간(Lag)을 고려한 반개구간(`[Start, End)`)으로 검증하는 파이썬 도구입니다.
`python-oracledb`(기본 Thin 모드, 필요하면 Thick 모드)와 로컬 테스트용 **SQLite** 엔진을 모두 지원합니다.

> **기본 실행은 최근 12시간의 건수만 비교합니다.** 마이그레이션 결과를 확인할 때는 아래처럼 전체 행의 값까지 비교하세요.
>
> ```bash
> python verify_sync.py --all --check-values
> ```
>
> 대상에 다른 사이트의 데이터처럼 원본에 없는 행이 원래 있었다면 `--allow-target-extra`를 함께 붙입니다.

## 1. 주요 기능
*   **지연 완충 검증 구간**: `[now - lag - gap, now - lag)` 반개구간으로 경계값 중복/누락 없이 건수(`COUNT(*)`) 검증. 기준 시각은 원본 DB의 현재 시각
*   **전체·기간 지정 검증**: `--all`(전체 행) 또는 `--start`/`--end`
*   **컬럼 값 비교**: `--check-values` 지정 시 키가 같은 행의 나머지 값까지 비교
*   **PK 불일치 정밀 대조**: 건수가 다르거나 `--check-keys` 지정 시 `primary_keys` 기준으로 `Source Only` / `Target Only` 키 추출
*   **Oracle 인덱스 힌트 & 보안**: `hint_index_column` 지원(테이블 별칭 기반 힌트 + 보조 범위 조건), 모든 SQL 식별자 정규식 화이트리스트 검증
*   **PK 대조 상한**: 한쪽 건수가 `MAX_PK_COMPARE_ROWS`(기본 100,000)를 넘으면 메모리 보호를 위해 PK 대조를 생략(`pk_check: "SKIPPED"`)
*   **검증 결과 저장 및 종료 코드**: `last_sync_times.json`에 테이블별 최신 검증 결과를 기록하고, 연결 실패/불일치 시 exit code `1` 반환(배치/cron 연동)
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

### Thin 모드로 접속할 수 없을 때 (Thick 모드)
`DPY-3010`(12.1보다 오래된 DB), `DPY-3015`(오래된 비밀번호 방식), `DPY-3001`·`ORA-12660`(네트워크 암호화) 오류가 나면 Oracle Client를 쓰는 Thick 모드로 바꿔야 합니다. `.env`에 `oci.dll`이 들어 있는 폴더를 적습니다.

```env
ORACLE_CLIENT_LIB_DIR=C:\oracle\instantclient_19_28
```

*   설치형 Oracle Client는 보통 설치 폴더 아래의 `bin`입니다. Windows에서는 `where.exe oci.dll`로 찾을 수 있습니다.
*   `PATH`에 등록된 Oracle Client를 그대로 쓰려면 `auto`로 지정합니다.
*   파이썬과 Oracle Client가 모두 64비트여야 합니다. 11.2 DB에는 19 버전 Client를 쓰세요. (21은 12.1 이상, 23은 19 이상만 접속)

### 테이블 명세 설정 (`tables_config.json`)
```json
[
    {
        "table_name": "SALES",
        "primary_keys": ["ID"],
        "date_column": "SALE_TIMESTAMP",
        "hint_index_column": "REG_DT",
        "hint_margin_minutes": 60,
        "verify_window_minutes": 720
    }
]
```

| 항목 | 필수 | 설명 |
|---|---|---|
| `table_name` | O | 검증 대상 테이블 (`SCHEMA.TABLE` 형식 가능) |
| `date_column` | O | 검증 구간을 거는 생성/수정 일시 컬럼 (`--all`에서는 없어도 됨) |
| `enabled` | | `false`면 검증하지 않음 |
| `verify_window_minutes` | | 검증 구간 길이(분), 기본 720. 예전 이름 `index_scan_gap_minutes`도 읽음 |
| `primary_keys` | | PK 컬럼 목록. 지정 시 PK 단위 누락/초과 대조. `--check-values`와 `--allow-target-extra`에는 필수 |
| `hint_index_column` | | Oracle `INDEX` 힌트를 줄 인덱스 컬럼 |
| `hint_margin_minutes` | | 기본 60. 아래 참고 |

**`hint_index_column` 동작**
*   `date_column`과 같으면: 힌트만 추가합니다.
*   `date_column`과 다르면: 힌트와 함께 `hint_index_column`에 `[검증 시작 - margin, 검증 종료 + margin)` 범위 조건을 추가해 인덱스 범위 스캔이 되도록 합니다.
    *   ⚠️ 두 컬럼 값의 차이가 `hint_margin_minutes`를 넘는 행은 검증에서 **제외**됩니다. 두 컬럼의 최대 시차보다 넉넉하게 설정하세요.

**OracleMigration의 설정 파일 함께 쓰기**

`python verify_sync.py --config ../OracleMigration/tables_config.json`처럼 그대로 읽을 수 있습니다. 다만 `index_scan_gap_minutes`는 두 도구에서 뜻이 다릅니다. OracleMigration에서는 인덱스 조회 여유 시간이고, 여기서는 검증 구간 길이입니다. 이 값이 있는 테이블은 `verify_window_minutes`를 따로 적거나 `--all`, `--start`로 검증하세요. `primary_keys`가 `null`이면 키가 없는 것으로 처리합니다.

설정 항목에 오류(필수 키 누락, 잘못된 타입 등)가 있으면 해당 테이블만 `ERROR`로 기록하고 나머지 테이블 검증은 계속합니다.

## 3. 실행 및 테스트

```bash
# Oracle 검증 실행
python verify_sync.py

# 건수가 같아도 PK 단위 누락/상쇄 여부까지 정밀 대조
python verify_sync.py --check-keys

# 전체 행을 값까지 비교 (날짜가 NULL인 행 포함)
python verify_sync.py --all --check-values

# 대상에만 있는 행은 허용하고, 원본 행이 모두 같은 값으로 들어갔는지 확인
python verify_sync.py --all --check-values --allow-target-extra

# 기간 지정 (시작 포함, 종료 미포함, DB 시각 기준)
python verify_sync.py --start 2026-01-01 --end 2026-02-01 --check-values

# 로컬 SQLite 테스트 모드로 실행
python verify_sync.py --engine sqlite

# 단위/통합 테스트 실행
pytest -v
```

### 결과 상태
| 상태 | 의미 |
|---|---|
| `MATCH` | 요청한 범위에서 일치. 화면에 `건수`, `건수·키`, `건수·키·값` 중 무엇을 비교했는지 표시 |
| `MISMATCH` | 건수, 키 또는 값이 다름 |
| `INCOMPLETE` | 요청한 비교를 하지 못해 판단할 수 없음 (`primary_keys`가 없거나 중복됨, 건수가 `MAX_PK_COMPARE_ROWS` 초과) |
| `ERROR` | 설정 또는 쿼리 오류 |

*   값 차이는 키와 컬럼 이름만 기록하고 **값 자체는 남기지 않습니다.** 키 값은 결과 파일에 남으니, 키에 개인정보가 있으면 파일 관리에 주의하세요.
*   한쪽에만 있는 컬럼은 비교하지 않고 화면과 결과에 표시합니다. 객체 타입 컬럼은 비교할 수 없어 `ERROR`가 됩니다.
*   대상 테이블의 트리거가 수정 일시 등을 바꾸면 값 차이로 나옵니다.
*   `--all`은 지연 시간을 두지 않습니다. 동기화가 진행 중이면 방금 바뀐 행이 불일치로 나올 수 있으니 멈춘 뒤 실행하세요.

### 종료 코드
| 코드 | 의미 |
|---|---|
| 0 | 모든 테이블 일치 |
| 1 | 불일치, 확인 불가, 쿼리/설정 오류, 검증할 테이블 없음, 결과 저장 실패 또는 DB 연결 실패 |
| 2 | 잘못된 실행 인자 (예: `--now` 형식 오류, 시작이 종료보다 늦음) |
