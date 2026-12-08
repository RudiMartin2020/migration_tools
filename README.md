# flopi-sync

**SQLite 또는 PostgreSQL 원본 DB를 PostgreSQL로 동기화**하는 리눅스 단독 실행 도구.
테이블명을 인자로 받아 **PRIMARY KEY 기준**으로 없는 행은 `INSERT`, 값이 바뀐 행만
`UPDATE` 하며, 옵션으로 삭제 미러(`--prune`)·컬럼 자동 추가(`--add-columns`)·증분
동기화·시퀀스 보정까지 지원한다. (웹 프레임워크 없이 CLI 단독 동작)

```
원본 (SOURCE_TYPE)                         대상
┌─ SQLite 파일 (기본) ────┐   flopi-sync   ┌──────────────┐
│  또는                   ├──────────────▶│  PostgreSQL  │
└─ PostgreSQL (접속정보) ─┘   읽기전용      └──────────────┘
```

## 프로젝트 구성

```
├── src/flopi_db_sync/        # 파이썬 동기화 도구 본체
│   ├── cli.py                #   CLI 진입점 (flopi-sync 명령)
│   ├── sync.py               #   동기화 핵심 로직
│   ├── config.py             #   .env 설정 로딩
│   └── state.py              #   증분 워터마크 상태 파일
├── sync.sh                   # 실행 래퍼 (로그 적재·종료코드)
├── setup.sh                  # 최초 설치 (uv sync + .env 준비)
├── cron-sync.sh              # cron 이 호출하는 정기 동기화 작업
├── cron-install.sh           # crontab 등록/해제 (멱등)
├── sql/                      # PG 안에서 쓰는 plpgsql 함수 (도구와 별개 경로)
│   ├── flopi_sync_link.sql   #   DB 링크(fdw)/스키마 간 완전 동기화 함수
│   ├── flopi_sync_link.md    #   위 함수 사용 가이드
│   └── flopi_sync_auto.sql   #   링크 스키마 일괄 동기화 래퍼
├── tools/sqlite_query.py     # SQLite 읽기전용 조회 도구 (의존성 0)
├── docs/                     # PG 운영 참고 쿼리 (테이블스페이스/파티션)
├── service-template/         # FastAPI start/stop/status 스크립트 템플릿 (별개)
├── pyproject.toml            # uv 프로젝트 정의 (사내 Nexus 인덱스 포함)
└── .env.example              # 설정 템플릿 (.env 로 복사해 사용)
```

## 요구 환경
- Linux (CentOS Stream 9 컨테이너에서 검증 / 타깃 Stream 10)
- Python >= 3.9
- [uv](https://docs.astral.sh/uv/)
- 사내 Nexus PyPI 인덱스 접근 (아래 참고)

## 패키지 저장소 (사내 Nexus)

의존성은 인터넷 PyPI가 아닌 **사내 Nexus**에서 받도록 `pyproject.toml` 에
설정되어 있다. (`default = true` 이므로 PyPI를 대체한다.)

```toml
[[tool.uv.index]]
name = "nexus"
url = "https://scpnexus.itplatform.samsundisplay.net:8081/nexus/repository/pypi/simple"
default = true
```

별도 설정 없이 `uv sync` 하면 위 인덱스에서 패키지를 내려받는다.

> ⚠️ `default = true` 이므로 **인터넷 PyPI로 폴백하지 않는다.** 운영 서버가
> 사내망(Nexus 접근 가능)이어야 설치된다. 사내망 밖에서 테스트할 때만
> `UV_DEFAULT_INDEX=https://pypi.org/simple uv sync` 로 임시 우회.

**인증이 필요한 Nexus라면** 자격증명을 환경변수로 전달한다 (URL에 비밀번호 하드코딩 금지):
```bash
export UV_INDEX_NEXUS_USERNAME="사번/계정"
export UV_INDEX_NEXUS_PASSWORD="비밀번호"
```

**사내 인증서(사설 CA)로 TLS 오류가 나는 경우**:
```bash
export UV_NATIVE_TLS=true                 # OS 신뢰 저장소 사용
# 또는 사내 CA 번들 지정
export SSL_CERT_FILE=/etc/pki/tls/certs/company-ca.pem
```

## 빠른 시작 (쉘 스크립트) — 리눅스 권장

```bash
# 실행 권한 부여 (최초 1회)
chmod +x setup.sh sync.sh cron-sync.sh cron-install.sh

# 최초 설치: 의존성(uv sync) + .env 준비
./setup.sh
vi .env                       # 접속정보 입력

# 동기화 실행 — 인자는 테이블명
./sync.sh ds_tools                                        # 전체
./sync.sh ds_tools --incremental updated_at               # 증분
./sync.sh ds_tools chat_scenarios --incremental updated_at -v   # 여러 테이블
```

- 어느 위치에서 실행해도 스크립트 폴더 기준으로 동작 (cron 안전)
- 로그: `logs/flopi-sync-YYYYMMDD.log` 에 자동 기록
- 종료코드: `0` 정상 / `1` 일부 실패 / `2` 설정·인자 오류 / `127` uv 없음

> Windows에서 받은 스크립트라 줄바꿈 오류(`\r`)가 나면: `sed -i 's/\r$//' *.sh`

## 정기 실행 (cron)

동봉된 스크립트로 등록하는 것을 권장한다 — 대상 테이블·옵션은
[cron-sync.sh](cron-sync.sh) 상단에서, 주기는 [cron-install.sh](cron-install.sh)의
`SCHEDULE` 에서 수정한다.

```bash
vi cron-sync.sh        # TABLES / INCREMENTAL_COL / 실행 옵션 수정
vi cron-install.sh     # SCHEDULE 수정 (기본: 매시 정각)
./cron-install.sh      # crontab 등록 (중복 없이 갱신됨)
crontab -l             # 확인
./cron-install.sh remove   # 해제
```

직접 등록하려면:
```cron
0 * * * * /opt/flopi-sync/cron-sync.sh >> /opt/flopi-sync/logs/cron.log 2>&1
```
> cron 은 PATH 가 빈약하다 — cron-sync.sh 가 uv 경로 보강을 포함하고 있으므로
> 가급적 cron-sync.sh 를 경유해 호출한다.

## CLI 옵션

```bash
uv run flopi-sync <테이블명> [테이블명...] [옵션]       # 직접 실행
./sync.sh        <테이블명> [테이블명...] [옵션]       # 래퍼 (동일 옵션 전달)
```

| 옵션 | 설명 |
|------|------|
| `--incremental COL` | `COL` 워터마크 기준 변경분만 전송 (전체 스캔 회피). 경계 비교는 `>=` 라 같은 시각 행도 누락되지 않음 |
| `--full-refresh` | 저장된 워터마크 무시하고 전체 재동기화 |
| `--prune` | 원본에 없는 행을 대상에서 정리(삭제) — 단방향 미러. **`.env` `ALLOW_PRUNE=true` 일 때만 동작** (아니면 종료코드 2 차단). upsert 보다 **먼저** 실행되어 재키잉 구행의 UNIQUE 충돌을 방지 |
| `--insert-only` | 중복 행(**PK·보조 UNIQUE 모두**)은 스킵하고 신규만 INSERT — 변경분 UPDATE 안 함. `.env` `INSERT_ONLY=true` 로도 가능 |
| `--add-columns` | 원본에 있고 대상에 없는 컬럼을 `ALTER ADD COLUMN` 으로 자동 추가. 타입은 SQLite→PG 자동 매핑(`DATETIME→timestamp` 등) 또는 PG 원본 타입 그대로. `.env` `ADD_COLUMNS=true` 로도 가능 |
| `--migrate-dry-run` | `ADD COLUMN` DDL 만 출력하고 **어떤 변경·동기화도 하지 않음** (`--add-columns` 와 함께) |
| `--sync-sequence` | 동기화 후 PK 시퀀스(SERIAL/IDENTITY)를 최댓값으로 보정. 탐지는 항상 수행되고 보정만 옵션(또는 `.env` `SYNC_SEQUENCE=true`) |
| `-v, --verbose` | 상세 로그 |

```bash
# 전체 upsert + 삭제 미러
./sync.sh ds_tools --prune

# 증분 + 삭제 미러 (운영 기본형)
./sync.sh ds_tools --incremental updated_at --prune

# 원본에 컬럼이 추가된 직후 — DDL 미리보기 후 전체 1회로 백필
./sync.sh ds_tools --add-columns --migrate-dry-run
./sync.sh ds_tools --add-columns

# 워터마크 리셋 후 전체 재동기화
./sync.sh ds_tools --incremental updated_at --full-refresh
```

## 설정 (.env)

| 변수 | 설명 |
|------|------|
| `SOURCE_TYPE` | 원본 DB 종류: `sqlite`(기본) / `postgres`. postgres 면 fdw 링크 없이 접속정보만으로 PG→PG 동기화 |
| `SQLITE_PATH` | (`sqlite`) 원본 DB **파일** 경로 — 디렉터리 아님, 파일명까지 포함. 없으면 에러로 중단 |
| `SRC_PG_HOST` `SRC_PG_PORT` `SRC_PG_USER` `SRC_PG_PASSWORD` `SRC_PG_DB` `SRC_PG_SCHEMA` | (`postgres`) 원본 PostgreSQL 접속정보 |
| `PG_HOST` / `PG_PORT` | **대상** PostgreSQL 호스트 / 포트 |
| `PG_USER` / `PG_PASSWORD` | 대상 접속 계정 |
| `PG_DB` / `PG_SCHEMA` | 대상 DB / 스키마 (스키마 기본 public) |
| `BATCH_SIZE` | 배치 처리 행 수 (기본 1000) |
| `STATE_FILE` | 증분 워터마크 상태 파일 (기본 `.flopi_db_sync_state.json`, cron 운영 시 절대경로 권장) |
| `ALLOW_PRUNE` | `--prune` 허용 여부 (기본 `false` = 차단, 실수 방지 이중 잠금) |
| `INSERT_ONLY` | 중복 스킵·신규만 INSERT 상시 적용 (기본 `false`) |
| `ADD_COLUMNS` | 원본 신규 컬럼 자동 `ALTER ADD COLUMN` 상시 적용 (기본 `false`) |
| `SYNC_SEQUENCE` | 동기화 후 PK 시퀀스 자동 보정 상시 적용 (기본 `false`) |

`.env` 운영값 예시:
```dotenv
# ── 원본 ──
SOURCE_TYPE=sqlite
SQLITE_PATH=/path/to/source/simulator.db
# SOURCE_TYPE=postgres 일 때는 SRC_PG_* 6종을 대신 설정

# ── 대상 ──
PG_HOST=<PG_호스트_또는_VIP>
PG_PORT=5432
PG_USER=<계정>
PG_PASSWORD=********
PG_DB=<데이터베이스명>
PG_SCHEMA=<스키마>

# ── 동작 ──
BATCH_SIZE=1000
STATE_FILE=/opt/flopi-sync/.flopi_db_sync_state.json
ALLOW_PRUNE=false
INSERT_ONLY=false
ADD_COLUMNS=false
SYNC_SEQUENCE=false
```

## 동작 방식

1. **원본을 읽기전용으로** 열어 컬럼·PK 를 읽는다 — 원본은 어떤 경우에도 변경되지 않음.
   - SQLite: `mode=ro` + `PRAGMA table_info`
   - PostgreSQL: `default_transaction_read_only=on` + `information_schema`/`pg_index`,
     대용량은 server-side 커서로 스트리밍
2. 대상 `information_schema` 로 컬럼 타입을 읽어 **안전 변환**한다
   (boolean ← 0/1, bytea ← bytes 등 / 컬럼 누락·테이블 부재 시 사전 차단).
   `--add-columns` 시 원본에만 있는 신규 컬럼은 `ALTER ADD COLUMN`(nullable,
   `IF NOT EXISTS` 멱등)으로 대상에 추가한다. 테이블 생성·컬럼 삭제·타입 변경은
   하지 않고 경고만 남긴다.
3. `--prune` 시 원본 PK 전체를 임시 테이블(COPY)에 적재한 뒤 anti-join `DELETE` 로
   대상의 잉여행을 제거한다 — **upsert 보다 먼저** 실행되어, 원본에서 PK 가 바뀌어
   재등록된 행의 구행이 보조 UNIQUE 제약과 충돌하는 것을 방지한다.
4. `INSERT ... ON CONFLICT (pk) DO UPDATE SET ... WHERE IS DISTINCT FROM` 단일 문으로
   upsert 한다 — PK 제외 **전 컬럼을 비교**해 하나라도 다르면 그 행을 갱신, 전부
   같으면 건드리지 않는다(NULL 변경도 정확히 감지, 불필요한 쓰기·트리거 방지).
   `--insert-only` 면 충돌 대상 미지정 `ON CONFLICT DO NOTHING` 으로 바뀌어
   모든 중복을 조용히 스킵한다.
5. `--incremental` 시 워터마크 컬럼 `>= 직전값` 행만 읽어 전송하고, 커밋 성공 후
   새 최댓값을 `STATE_FILE` 에 저장한다.
6. PK 시퀀스(SERIAL/IDENTITY)를 **항상 탐지**해 로그로 알리고, `--sync-sequence` 시
   동기화 후 `setval(max)` 로 보정한다.
7. 테이블 단위 단일 트랜잭션 — 중간 실패 시 해당 테이블 전체 롤백, 다른 테이블에
   영향 없음. 제약 위반 시 **제약명·충돌 키값·배치 PK 목록**을 로그로 남긴다.

## 종료 코드 (배치/모니터링 연동)

| 코드 | 의미 |
|------|------|
| `0` | 전체 테이블 정상 동기화 |
| `1` | 일부 테이블 실패 (로그에 테이블별 사유, 나머지는 계속 진행) |
| `2` | 설정·정책 오류 (필수 환경변수 누락, ALLOW_PRUNE 미허용 등) — 실행 전 중단 |

## 운영 팁

- **첫 증분 실행**은 워터마크가 없어 전체를 한 번 읽는다(이후부터 변경분만).
- **워터마크 리셋**이 필요하면 `--full-refresh` 또는 `STATE_FILE` 삭제 후 재실행.
- **`--prune` 주의**: 원본이 부분 적재 상태일 때 실행하면 정상 데이터가 삭제될 수
  있다 → 원본 적재 완료 후 실행. 대상 테이블에 `ON DELETE CASCADE` FK 가 있으면
  자식 행도 연쇄 삭제된다.
- **중복 키 에러가 나면** 로그의 제약명을 확인한다 — `..._pkey` 면 시퀀스 문제
  (`--sync-sequence`), 그 외(`..._key` 등 보조 UNIQUE)면 재키잉(`--prune` 으로 해소)
  또는 원본 자체 중복(`--insert-only` 로 스킵, 혹은 대상 제약 재검토).
- **원본에 컬럼이 추가**되면 `--add-columns` 로 자동 반영된다. 단 증분 모드에선
  기존 미변경 행이 NULL 로 남으므로, 추가 직후 **전체 동기화 1회로 백필** 후 평소
  증분으로 복귀. 적용 전 `--migrate-dry-run` 으로 DDL 확인 가능.
- 여러 테이블에 FK 의존성이 있으면 **부모 테이블 먼저** 인자 순서를 잡는다.
- **시퀀스 기반 PK + 앱이 대상에 직접 INSERT** 하는 테이블은 `--sync-sequence` 로
  보정해야 이후 nextval 충돌을 막는다.

## 전제 조건

- 원본 테이블에 **PRIMARY KEY 가 정의**되어 있어야 한다.
- 대상 테이블이 **동일한 컬럼·PK 제약**으로 미리 존재해야 한다 — `ON CONFLICT` 가
  동작하려면 대상에 PK/UNIQUE 제약이 필수다(없으면 `no unique or exclusion
  constraint matching the ON CONFLICT specification` 에러). 이 도구는 테이블을
  생성하지 않는다(컬럼 추가만 `--add-columns` 로 가능).
- 컬럼명은 원본과 대상이 동일하다고 가정한다 (이름 기준 매칭).
- 원본은 읽기전용으로 열려 **절대 변경되지 않는다**.

## 부가 도구

### sql/ — PostgreSQL 안에서 쓰는 동기화 함수 (도구와 별개 경로)
PG↔PG 를 **DB 링크(postgres_fdw)** 나 **같은 DB 의 스키마 간**에 동기화할 때 쓴다.

| 파일 | 내용 |
|------|------|
| [sql/flopi_sync_link.sql](sql/flopi_sync_link.sql) | 단일 테이블 완전 동기화 함수 — 테이블 없으면 생성(원격 PK 를 dblink 로 자동 탐지), 있으면 upsert(변경분만), 옵션 prune·중복스킵·시퀀스 보정 |
| [sql/flopi_sync_link.md](sql/flopi_sync_link.md) | 설치·사용·트러블슈팅 가이드 |
| [sql/flopi_sync_auto.sql](sql/flopi_sync_auto.sql) | 링크 스키마 **전체 일괄** 동기화 래퍼 — 테이블별 upsert→id 지정→CTAS/증분 자동 폴백, 결과를 테이블별로 보고 |

```sql
-- 설치 (flopi_sync_link 먼저)
\i sql/flopi_sync_link.sql
\i sql/flopi_sync_auto.sql

-- 단일 테이블
SELECT * FROM flopi_sync_link('remote_link', 'ds_tools', 'flopi_adm');
-- 링크 스키마 일괄
SELECT * FROM flopi_sync_auto('remote_link', 'flopi_adm');
```

역할 분담: **원본이 SQLite 이거나 링크를 쓸 수 없으면 파이썬 도구**(접속정보만 필요),
**PG 끼리 링크가 구성돼 있으면 SQL 함수**가 간편하다.

### tools/sqlite_query.py — SQLite 조회 도구
의존성 없는 단일 파일. 원본 SQLite 를 **읽기전용**으로 열어 조회한다.
```bash
python3 tools/sqlite_query.py simulator.db -t                  # 테이블 목록
python3 tools/sqlite_query.py simulator.db -c "SELECT ..."     # 단발 쿼리
python3 tools/sqlite_query.py simulator.db                     # 대화형 (.tables/.schema/.count)
```

### docs/ — PG 운영 참고 쿼리
테이블스페이스 크기([docs/pg_tablespace_size.txt](docs/pg_tablespace_size.txt)),
파티션 조회([docs/pg_partition_query.txt](docs/pg_partition_query.txt)).

### service-template/ — FastAPI 서비스 제어 템플릿
여러 FastAPI 프로젝트에서 재사용 가능한 `start.sh`/`stop.sh`/`status.sh`
(이 동기화 도구와는 별개). 해당 폴더 README 참고.
