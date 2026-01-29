# Oracle DB 데이터 동기화 검증 프로그램

이 프로젝트는 소스(Source) Oracle DB와 타겟(Target) Oracle DB 간의 데이터 동기화 상태를 검증하는 파이썬 프로그램입니다.

## 1. 개요 및 개발 상세

### 검증 로직
데이터 동기화의 지연 시간(Lag)을 고려하여, **특정 과거 시점의 기간(Window)** 을 기준으로 데이터의 정합성을 검증합니다.

*   **검증 기준 시간(End Time)**: `현재 시간` - `VERIFICATION_LAG_SECONDS` (기본 60초)
    *   동기화 프로세스가 데이터를 전송하고 반영하는 데 걸리는 시간을 버퍼로 둡니다.
*   **검증 시작 시간(Start Time)**: `검증 기준 시간` - `index_scan_gap_minutes` (테이블별 설정, 기본 12시간)
*   **검증 방법**:
    *   산출된 기간 (`Start Time` ~ `End Time`) 동안 `date_column` (생성/수정일)에 해당하는 데이터의 **행 수(Count)**를 조회합니다.
    *   Source DB의 행 수와 Target DB의 행 수가 일치하면 **[일치]**, 다르면 **[불일치]**로 판단합니다.

### 주요 파일 구성
*   `verify_sync.py`: 메인 실행 파일. DB 연결 및 검증 로직 수행.
*   `config.py`: DB 접속 정보 및 전역 설정 관리.
*   `tables_config.json`: 검증 대상 테이블 및 컬럼 정보 설정.

## 2. 사용법 (Usage)

### 사전 준비 사항
1.  **Python 라이브러리 설치**:
    ```bash
    pip install cx_Oracle
    ```
2.  **Oracle Instant Client**:
    *   `cx_Oracle` 구동을 위해 시스템에 Oracle Instant Client가 설치 및 환경변수 설정이 되어 있어야 합니다.

### 설정 (Configuration)

1.  **DB 접속 정보 설정**:
    `config.py` 파일을 열어 Source와 Target DB 정보를 수정합니다.
    ```python
    SOURCE_DB_CONFIG_ORACLE = {
        'user': '사용자명',
        'password': '비밀번호',
        'dsn': 'IP:PORT/SERVICE_NAME'
    }
    TARGET_DB_CONFIG_ORACLE = { ... }
    ```

2.  **테이블 명세 설정**:
    `tables_config.json` 파일에 검증할 테이블 정보를 정의합니다.
    ```json
    [
        {
            "table_name": "SALES",
            "date_column": "REG_DT",
            "index_scan_gap_minutes": 720  // 검증할 기간 (분 단위, 예: 12시간)
        }
    ]
    ```

### 실행 (Run)

터미널에서 다음 명령어를 실행합니다.

```bash
python verify_sync.py
```

### 결과 예시

```text
=== Oracle DB 데이터 동기화 검증 프로그램 시작 ===

[DB 연결 성공]
기준 시간(현재 - 60초): 2024-01-29 09:30:00

[SALES] 검증 시작
  - 검증 구간: 2024-01-28 21:30:00 ~ 2024-01-29 09:30:00
  - Source 건수: 1500
  - Target 건수: 1500
  -> 결과: [일치]
```
