# flopi_sync_link 사용 가이드

PostgreSQL **DB 링크(postgres_fdw)** 로 연결된 원격 테이블을 로컬로 **완전 동기화**하는
plpgsql 함수. 테이블이 없으면 생성하고, 있으면 upsert 하며, 옵션으로 삭제 미러·중복
스킵·PK 시퀀스 보정까지 한 번의 호출로 처리한다.

| 기능 | 설명 |
|------|------|
| 테이블 자동 생성 | 로컬에 없으면 링크 구조 복사 + PK 생성 (원격 PK 를 dblink 로 자동 탐지, 복합 PK 지원) |
| upsert | PK 기준 — 없는 행 INSERT, **값이 달라진 행만** UPDATE (`IS DISTINCT FROM`) |
| prune (옵션) | 원격에 없는 행을 로컬에서 삭제. **upsert 보다 먼저** 실행되어 재키잉 구행의 UNIQUE 충돌을 방지 |
| 중복 스킵 (옵션) | PK·보조 UNIQUE 중복 행을 조용히 건너뛰고 계속 진행 |
| 시퀀스 보정 | PK 에 연결된 시퀀스(SERIAL/IDENTITY)를 최댓값으로 `setval` |

전체가 **단일 트랜잭션** — 중간 실패 시 생성·삭제·적재 모두 롤백된다.

---

## 1. 사전 준비 (최초 1회)

대상(로컬) PostgreSQL 에서 실행한다.

```sql
-- ① 확장 설치 (superuser 필요)
CREATE EXTENSION IF NOT EXISTS postgres_fdw;
CREATE EXTENSION IF NOT EXISTS dblink;      -- 원격 PK 자동 탐지에 사용

-- ② 링크(서버) 정의
CREATE SERVER remote_srv FOREIGN DATA WRAPPER postgres_fdw
  OPTIONS (host '<원격IP>', port '5432', dbname '<원격DB명>');

-- ③ 계정 매핑 (원격 서버에 "실제 존재하는" 계정이어야 함)
CREATE USER MAPPING FOR flopi_adm SERVER remote_srv
  OPTIONS (user '<원격계정>', password '<비밀번호>');

-- ④ 원격 테이블을 링크 스키마로 매핑
CREATE SCHEMA IF NOT EXISTS remote_link;
IMPORT FOREIGN SCHEMA <원격스키마> FROM SERVER remote_srv INTO remote_link;

-- ⑤ 함수 설치
\i sql/flopi_sync_link.sql
--  (또는) psql -h <호스트> -U flopi_adm -d <DB> -f sql/flopi_sync_link.sql
```

설치 확인:
```sql
\df flopi_sync_link
SELECT * FROM remote_link.<아무테이블> LIMIT 1;   -- 링크 연결 테스트
```

> `dblink` 를 설치할 수 없는 환경이면 함수는 그대로 쓰되, 테이블 신규 생성 시에만
> PK 를 수동 지정(`p_pk_cols`)하면 된다. (§3 참고)

---

## 2. 함수 시그니처

```sql
flopi_sync_link(
    p_link_schema  text,                       -- ① 링크(외부 테이블) 스키마명   [필수]
    p_table        text,                       -- ② 동기화 대상 테이블명          [필수]
    p_tgt_schema   text    DEFAULT 현재스키마,  -- ③ 로컬 대상 스키마
    p_pk_cols      text[]  DEFAULT NULL,       -- ④ PK 수동 지정 (자동 탐지 시 생략)
    p_prune        boolean DEFAULT false,      -- ⑤ true = 원격에 없는 행 삭제
    p_skip_dup     boolean DEFAULT false       -- ⑥ true = 중복 행 스킵
)
RETURNS TABLE (created boolean, affected_rows bigint,
               pruned_rows bigint, sequences jsonb)
```

### 반환값

| 컬럼 | 의미 |
|------|------|
| `created` | 이번 호출에서 테이블을 새로 생성했는지 |
| `affected_rows` | INSERT + **실제 변경된** UPDATE 행 수 (값이 같은 행은 미포함) |
| `pruned_rows` | 삭제된 행 수 (`p_prune=false` 면 항상 0) |
| `sequences` | 보정된 시퀀스 `{컬럼: 새 last_value}` (시퀀스 없으면 `{}`) |

---

## 3. 사용 예시

```sql
-- 1) 기본 — 테이블 없으면 생성(PK 자동 탐지), 있으면 upsert
SELECT * FROM flopi_sync_link('remote_link', 'ds_tools', 'flopi_adm');

-- 2) 완전 미러 — 원격에서 삭제된 행도 로컬에서 제거
SELECT * FROM flopi_sync_link('remote_link', 'ds_tools', 'flopi_adm', NULL, true);

-- 3) 중복 스킵 — PK·보조 UNIQUE 중복 행은 건너뛰고 신규만 INSERT
--    (이 모드에선 기존 행 UPDATE 를 하지 않음)
SELECT * FROM flopi_sync_link('remote_link', 'ds_tools', 'flopi_adm', NULL, false, true);

-- 4) dblink 없이 신규 생성 — PK 수동 지정 (생성 이후 호출부터는 생략 가능)
SELECT * FROM flopi_sync_link('remote_link', 'ds_tools', 'flopi_adm', ARRAY['id']);

-- 5) 복합 PK
SELECT * FROM flopi_sync_link('remote_link', 'pair_t', 'flopi_adm', ARRAY['a','b']);

-- 6) 여러 테이블 일괄
SELECT t.tbl, s.*
FROM unnest(ARRAY['ds_tools','chat_scenarios']) AS t(tbl),
     LATERAL flopi_sync_link('remote_link', t.tbl, 'flopi_adm') s;
```

### 모드 선택 가이드

| 목적 | 호출 |
|------|------|
| 조회용 사본 최신화 (변경 반영) | 기본 호출 (upsert) |
| 완전 미러 (삭제까지 반영) | `p_prune = true` |
| 신규만 쌓기, 중복 걱정 없이 | `p_skip_dup = true` |

> `p_prune` 과 `p_skip_dup` 은 함께 쓸 수 있다: "삭제 반영 + 신규 추가 + 중복 스킵"
> (단 skip_dup 이 켜져 있으면 기존 행 값 변경은 반영되지 않음)

---

## 4. 정기 실행 (cron)

```cron
# 매시 10분, 완전 미러 + 결과 로그
10 * * * * psql -h <PG호스트> -U flopi_adm -d <DB> -c \
  "SELECT * FROM flopi_sync_link('remote_link','ds_tools','flopi_adm', NULL, true);" \
  >> /var/log/link-sync.log 2>&1
```

비밀번호는 `~/.pgpass` 파일로 관리한다 (`chmod 600`):
```
<호스트>:<포트>:<DB>:flopi_adm:<비밀번호>
```

---

## 5. 원격에 테이블/컬럼이 새로 생긴 경우

외부 테이블 매핑은 **IMPORT 시점의 스냅샷**이라 자동 갱신되지 않는다.

```sql
-- 새 테이블: 해당 테이블만 링크 스키마에 추가 (링크 자체는 재사용)
IMPORT FOREIGN SCHEMA <원격스키마> LIMIT TO (new_table)
  FROM SERVER remote_srv INTO remote_link;

-- 컬럼이 바뀐 테이블: 매핑을 지우고 다시 가져온다 (원격 데이터는 무관)
DROP FOREIGN TABLE remote_link.ds_tools;
IMPORT FOREIGN SCHEMA <원격스키마> LIMIT TO (ds_tools)
  FROM SERVER remote_srv INTO remote_link;
```

---

## 6. 트러블슈팅

| 에러 메시지 | 원인 | 해결 |
|-------------|------|------|
| `링크 테이블이 없습니다: remote_link.xxx` | 해당 테이블이 링크 스키마에 매핑 안 됨 (IMPORT 이후 생성된 테이블 등) | §5 처럼 `IMPORT ... LIMIT TO` 로 매핑 추가 |
| `dblink 확장이 필요합니다` | dblink 미설치 상태에서 신규 생성 시도 | `CREATE EXTENSION dblink;` 또는 `p_pk_cols` 수동 지정 |
| `원격 PK 를 찾지 못했습니다` | 원격 테이블에 PK 없음 | 원격에 PK 생성, 또는 `p_pk_cols` 지정 |
| `schema "..." does not exist` | 대상 스키마가 그 DB 에 없음 | `\dn` 으로 확인 후 `CREATE SCHEMA` 또는 올바른 스키마명 사용 |
| `role "..." does not exist` (원격발) | USER MAPPING 의 계정이 원격 서버에 없음 | 원격의 실제 계정으로 `ALTER USER MAPPING ... OPTIONS (SET user ...)` |
| `duplicate key ... unique constraint` | 로컬 보조 UNIQUE 충돌 | 재키잉이면 `p_prune=true`, 원격 자체 중복이면 `p_skip_dup=true` 또는 제약 재검토 |
| `password authentication failed` (원격발) | USER MAPPING 비밀번호 불일치 | `ALTER USER MAPPING ... OPTIONS (SET password ...)` |

진단에 유용한 쿼리:
```sql
-- 링크 스키마에 매핑된 테이블 목록
SELECT foreign_table_name FROM information_schema.foreign_tables
WHERE foreign_table_schema = 'remote_link';

-- 링크 서버/계정 매핑 확인
SELECT srvname, srvoptions FROM pg_foreign_server;
SELECT * FROM pg_user_mappings;
```

---

## 7. 주의 사항

- **prune 은 삭제를 수행한다** — 원격이 부분 적재 상태일 때 돌리면 정상 데이터가
  삭제될 수 있으니 적재 완료 후 실행. 로컬 테이블에 `ON DELETE CASCADE` FK 가
  걸려 있으면 자식 행도 연쇄 삭제된다.
- **skip_dup 모드는 UPDATE 를 하지 않는다** — 기존 행의 값 변경이 필요하면
  기본(upsert) 모드를 사용.
- 자동 생성되는 테이블은 **컬럼 + 타입 + PK 까지만** 재현한다. 보조 UNIQUE,
  인덱스, IDENTITY, FK 등은 필요 시 DBA 가 별도 보강한다.
- 대용량 테이블은 매 호출마다 원격 전체를 읽는다. 잦은 실행이면
  `ALTER SERVER remote_srv OPTIONS (ADD fetch_size '10000');` 등 튜닝을 검토.
- 함수 재설치는 같은 파일을 다시 실행하면 된다 (`CREATE OR REPLACE` + 구버전
  시그니처 자동 DROP 포함).

---

## 8. 관련 도구와의 역할 분담

| 구간 | 도구 |
|------|------|
| SQLite → PostgreSQL | `flopi-sync` (파이썬 CLI, 이 저장소의 메인 도구) |
| PostgreSQL ↔ PostgreSQL | **`flopi_sync_link`** (이 함수) |
