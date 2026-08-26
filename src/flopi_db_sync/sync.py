"""SQLite -> PostgreSQL 테이블 동기화 핵심 로직.

지원 기능
  - PK 기준 upsert: 없는 행 INSERT / 변경된 행만 UPDATE
  - 타입 변환 계층(#1): PG information_schema 타입 기준 안전 변환(boolean/bytea 등)
  - 정리 동기화(#7): --prune 시 원본에 없는 행을 PG에서 제거(미러)
  - 증분 동기화(#6): --incremental COL 워터마크 기준 변경분만 전송
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Callable, Optional

import psycopg
from psycopg import sql

from .config import Settings
from . import state as state_mod

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# 식별자 / 메타데이터
# --------------------------------------------------------------------------- #
def _q(ident: str) -> str:
    """SQLite/PG 공용 식별자 더블쿼팅."""
    return '"' + ident.replace('"', '""') + '"'


def _validate_identifier(name: str) -> None:
    if not name or not all(c.isalnum() or c == "_" for c in name):
        raise ValueError(f"허용되지 않는 식별자: {name!r} (영숫자/언더스코어만)")


def _wm_gt(a, b) -> bool:
    """워터마크 비교. 타입이 다르면(예: PG datetime vs 상태파일 문자열) ISO 문자열로 비교."""
    try:
        return a > b
    except TypeError:
        return str(a) > str(b)


@dataclass
class TableMeta:
    columns: list[str]
    pk: list[str]
    types: dict[str, str]  # 컬럼 → SQLite 선언 타입 문자열


@dataclass
class SyncResult:
    table: str
    mode: str
    read_rows: int       # 원본에서 읽어 전송한 행 수
    affected_rows: int   # INSERT + 실제 UPDATE 된 행 수
    deleted_rows: int    # 삭제 동기화로 제거된 행 수
    pk_sequences: dict = field(default_factory=dict)  # 탐지된 PK 시퀀스 {컬럼: 시퀀스명}
    sequence_synced: bool = False                     # 시퀀스 보정 수행 여부
    added_columns: dict = field(default_factory=dict)  # ALTER 로 추가된 {컬럼: PG타입}
    dry_run: bool = False                              # 마이그레이션 dry-run 여부


def _read_meta(scur: sqlite3.Cursor, table: str) -> TableMeta:
    scur.execute(f"PRAGMA table_info({_q(table)})")
    info = scur.fetchall()  # (cid, name, type, notnull, dflt, pk)
    if not info:
        raise ValueError(f"SQLite에 테이블이 존재하지 않습니다: {table}")
    columns = [row[1] for row in info]
    types = {row[1]: (row[2] or "") for row in info}
    pk_rows = sorted((row for row in info if row[5] > 0), key=lambda r: r[5])
    pk = [row[1] for row in pk_rows]
    if not pk:
        raise ValueError(f"PRIMARY KEY가 없어 동기화할 수 없습니다: {table}")
    return TableMeta(columns=columns, pk=pk, types=types)


def _read_meta_pg(scur, schema: str, table: str) -> TableMeta:
    """원본이 PostgreSQL 일 때: information_schema/pg_index 로 컬럼·타입·PK 조회."""
    scur.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
        (schema, table),
    )
    info = scur.fetchall()
    if not info:
        raise ValueError(f"원본 PostgreSQL에 테이블이 존재하지 않습니다: {schema}.{table}")
    columns = [row[0] for row in info]
    types = {row[0]: row[1] for row in info}

    scur.execute(
        "SELECT a.attname FROM pg_index i "
        "JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS x(attnum, ord) ON true "
        "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = x.attnum "
        "WHERE i.indrelid = %s::regclass AND i.indisprimary ORDER BY x.ord",
        (f"{_q(schema)}.{_q(table)}",),
    )
    pk = [row[0] for row in scur.fetchall()]
    if not pk:
        raise ValueError(f"PRIMARY KEY가 없어 동기화할 수 없습니다: {schema}.{table}")
    return TableMeta(columns=columns, pk=pk, types=types)


# --------------------------------------------------------------------------- #
# 타입 변환 계층 (#1)
# --------------------------------------------------------------------------- #
_BOOL_TRUE = {"1", "t", "true", "y", "yes", "on"}


def _to_bool(v):
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return v.strip().lower() in _BOOL_TRUE
    return bool(v)


def _to_bytea(v):
    if v is None or isinstance(v, (bytes, bytearray, memoryview)):
        return None if v is None else bytes(v)
    if isinstance(v, str):
        return v.encode("utf-8")
    return v


def _converter_for(pg_type: str) -> Optional[Callable]:
    t = pg_type.lower()
    if t == "boolean":
        return _to_bool
    if t == "bytea":
        return _to_bytea
    return None  # 그 외는 psycopg/PG 기본 어댑팅에 위임 (identity)


def _pg_column_types(pcur, schema: str, table: str) -> dict[str, str]:
    pcur.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s",
        (schema, table),
    )
    types = {row[0]: row[1] for row in pcur.fetchall()}
    if not types:
        raise ValueError(
            f"PostgreSQL에 대상 테이블이 없습니다: {schema}.{table} "
            "(대상 테이블/스키마를 먼저 생성하세요)"
        )
    return types


def _build_converters(meta: TableMeta, pg_types: dict[str, str]) -> list[Optional[Callable]]:
    missing = [c for c in meta.columns if c not in pg_types]
    if missing:
        raise ValueError(
            f"PG 대상 테이블에 없는 컬럼: {missing} (스키마 불일치)"
        )
    return [_converter_for(pg_types[c]) for c in meta.columns]


def _convert_row(row, converters: list[Optional[Callable]]):
    return tuple(conv(val) if conv else val for conv, val in zip(converters, row))


# --------------------------------------------------------------------------- #
# 스키마 자동 반영 (ALTER ADD COLUMN) — SQLite 신규 컬럼을 PG에 추가
# --------------------------------------------------------------------------- #
def _sqlite_type_to_pg(decl: str) -> str:
    """SQLite 선언 타입 문자열 → PostgreSQL 타입 (2단계: 키워드 정밀 → affinity 폴백)."""
    t = (decl or "").upper()
    if "BOOL" in t:
        return "boolean"
    if "DATETIME" in t or "TIMESTAMP" in t:
        return "timestamp"
    if "DATE" in t:
        return "date"
    if "DECIMAL" in t or "NUMERIC" in t:
        m = re.search(r"\(\s*(\d+)\s*,\s*(\d+)\s*\)", t)
        return f"numeric({m.group(1)},{m.group(2)})" if m else "numeric"
    if any(k in t for k in ("CHAR", "CLOB", "TEXT")):
        return "text"
    if "INT" in t:
        return "bigint"
    if any(k in t for k in ("REAL", "FLOA", "DOUB")):
        return "double precision"
    if "BLOB" in t:
        return "bytea"
    if not t:
        return "text"  # 미선언 컬럼은 안전하게 text
    return "numeric"


def _add_missing_columns(
    pcur, schema: str, table: str, missing: list[str],
    src_types: dict[str, str], dry_run: bool,
    type_mapper=_sqlite_type_to_pg,
) -> dict[str, str]:
    """누락 컬럼을 PG에 ALTER ADD COLUMN (nullable, IF NOT EXISTS). dry_run 시 DDL만 로깅.

    type_mapper: 원본 선언 타입 → PG 타입 변환기.
      - SQLite 원본: _sqlite_type_to_pg (기본)
      - PG 원본: 타입 문자열 그대로 사용
    """
    added: dict[str, str] = {}
    for col in missing:
        pg_type = type_mapper(src_types.get(col, ""))
        stmt = sql.SQL(
            "ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} " + pg_type
        ).format(tbl=sql.Identifier(schema, table), col=sql.Identifier(col))
        ddl = stmt.as_string(pcur)
        if dry_run:
            logger.info("[dry-run] %s", ddl)
        else:
            logger.info("컬럼 추가: %s", ddl)
            pcur.execute(stmt)
        added[col] = pg_type
    return added


def _warn_schema_diff(pcur, schema: str, table: str, meta: TableMeta,
                      pg_types: dict[str, str]) -> None:
    """파괴적/모호 변경은 자동 반영하지 않고 경고만 남긴다."""
    # PG에는 있는데 원본에 없는 컬럼 (삭제 후보) — 삭제하지 않음
    extra = [c for c in pg_types if c not in meta.columns]
    if extra:
        logger.warning("PG에만 있는 컬럼(원본에 없음, 삭제 안 함): %s", extra)


# --------------------------------------------------------------------------- #
# Upsert 문 생성
# --------------------------------------------------------------------------- #
def _build_upsert(
    schema: str, table: str, meta: TableMeta, insert_only: bool = False
) -> sql.Composed:
    table_ident = sql.Identifier(schema, table)
    col_idents = [sql.Identifier(c) for c in meta.columns]
    non_pk = [c for c in meta.columns if c not in meta.pk]

    cols = sql.SQL(", ").join(col_idents)
    placeholders = sql.SQL(", ").join(sql.Placeholder() for _ in meta.columns)
    conflict = sql.SQL(", ").join(sql.Identifier(c) for c in meta.pk)

    # insert_only: 충돌 대상 미지정 DO NOTHING
    #   → PK 중복이든 보조 UNIQUE 중복이든 해당 행만 스킵하고 계속 진행
    if insert_only:
        return sql.SQL(
            "INSERT INTO {tbl} ({cols}) VALUES ({vals}) "
            "ON CONFLICT DO NOTHING"
        ).format(tbl=table_ident, cols=cols, vals=placeholders)

    # PK 외 컬럼이 없으면 갱신할 것이 없음 → PK 중복은 무시
    if not non_pk:
        return sql.SQL(
            "INSERT INTO {tbl} ({cols}) VALUES ({vals}) "
            "ON CONFLICT ({conflict}) DO NOTHING"
        ).format(tbl=table_ident, cols=cols, vals=placeholders, conflict=conflict)

    updates = sql.SQL(", ").join(
        sql.SQL("{c} = EXCLUDED.{c}").format(c=sql.Identifier(c)) for c in non_pk
    )
    distinct = sql.SQL(" OR ").join(
        sql.SQL("{t}.{c} IS DISTINCT FROM EXCLUDED.{c}").format(
            t=sql.Identifier(table), c=sql.Identifier(c)
        )
        for c in non_pk
    )
    return sql.SQL(
        "INSERT INTO {tbl} ({cols}) VALUES ({vals}) "
        "ON CONFLICT ({conflict}) DO UPDATE SET {updates} WHERE {distinct}"
    ).format(
        tbl=table_ident, cols=cols, vals=placeholders,
        conflict=conflict, updates=updates, distinct=distinct,
    )


# --------------------------------------------------------------------------- #
# 삭제 동기화 (#7)
# --------------------------------------------------------------------------- #
def _sync_deletes(
    sconn, pcur, settings: Settings,
    table: str, meta: TableMeta, pg_types: dict[str, str],
    src_ref: str,
) -> int:
    """원본 PK 전체를 temp 테이블로 적재 후 anti-join 으로 PG 잉여행 삭제.

    src_ref: 이미 quoting 된 원본 테이블 참조 (sqlite: "t" / PG: "schema"."t")
    """
    pk_defs = ", ".join(f"{_q(c)} {pg_types[c]}" for c in meta.pk)
    pk_cols = ", ".join(_q(c) for c in meta.pk)
    pcur.execute(f"CREATE TEMP TABLE _flopi_src_pk ({pk_defs}) ON COMMIT DROP")

    pk_conv = [_converter_for(pg_types[c]) for c in meta.pk]
    if isinstance(sconn, sqlite3.Connection):
        scur = sconn.cursor()
    else:  # PG 원본 — server-side 커서로 스트리밍
        scur = sconn.cursor(name="_flopi_src_pk_stream")
    scur.execute(f"SELECT {pk_cols} FROM {src_ref}")
    copy_sql = f"COPY _flopi_src_pk ({pk_cols}) FROM STDIN"
    with pcur.copy(copy_sql) as cp:
        while True:
            batch = scur.fetchmany(settings.batch_size)
            if not batch:
                break
            for r in batch:
                cp.write_row(_convert_row(r, pk_conv))

    cond = " AND ".join(f"s.{_q(c)} = t.{_q(c)}" for c in meta.pk)
    pcur.execute(
        f"DELETE FROM {_q(settings.pg_schema)}.{_q(table)} t "
        f"WHERE NOT EXISTS (SELECT 1 FROM _flopi_src_pk s WHERE {cond})"
    )
    return pcur.rowcount or 0


# --------------------------------------------------------------------------- #
# 시퀀스(SERIAL/IDENTITY) 탐지 & 보정
# --------------------------------------------------------------------------- #
def _pk_sequences(pcur, schema: str, table: str, pk: list[str]) -> dict[str, str]:
    """PK 컬럼에 연결된 시퀀스명을 반환 (SERIAL/IDENTITY 자동 탐지, 읽기전용).

    pg_get_serial_sequence 가 NULL 이면 시퀀스 없는 컬럼이므로 결과에서 제외한다.
    """
    seqs: dict[str, str] = {}
    for col in pk:
        pcur.execute(
            "SELECT pg_get_serial_sequence(%s, %s)", (f"{schema}.{table}", col)
        )
        seq = pcur.fetchone()[0]
        if seq:
            seqs[col] = seq
    return seqs


def _sync_sequences(pcur, schema: str, table: str, seqs: dict[str, str]) -> dict[str, int]:
    """각 시퀀스를 해당 컬럼 현재 최댓값으로 보정 → 다음 nextval 충돌 방지."""
    result: dict[str, int] = {}
    for col, seq in seqs.items():
        pcur.execute(
            sql.SQL(
                "SELECT setval(%s, (SELECT COALESCE(MAX({col}), 1) FROM {tbl}))"
            ).format(col=sql.Identifier(col), tbl=sql.Identifier(schema, table)),
            (seq,),
        )
        result[col] = pcur.fetchone()[0]
    return result


# --------------------------------------------------------------------------- #
# 메인 동기화
# --------------------------------------------------------------------------- #
def sync_table(
    table: str,
    settings: Settings,
    *,
    incremental_col: Optional[str] = None,
    prune: bool = False,
    full_refresh: bool = False,
    sync_sequence: bool = False,
    insert_only: bool = False,
    add_columns: bool = False,
    migrate_dry_run: bool = False,
) -> SyncResult:
    _validate_identifier(table)
    if incremental_col:
        _validate_identifier(incremental_col)
    if prune and not settings.allow_prune:
        raise PermissionError(
            "정리 동기화가 비활성화되어 있습니다 (.env ALLOW_PRUNE=true 필요)"
        )
    src_is_pg = settings.source_type == "postgres"
    if not src_is_pg:
        # SQLITE_PATH 는 실제 DB '파일'이어야 한다 (없으면 빈 DB 자동생성 방지)
        if not os.path.isfile(settings.sqlite_path):
            raise FileNotFoundError(
                f"SQLite DB 파일을 찾을 수 없습니다: {settings.sqlite_path} "
                "(SQLITE_PATH 에 디렉터리가 아닌 파일명까지 포함한 경로를 지정하세요)"
            )

    read_rows = 0
    affected = 0
    deleted = 0
    pk_seqs: dict[str, str] = {}
    seq_synced = False
    added_cols: dict[str, str] = {}
    mode = "incremental" if incremental_col else "full"

    # 원본은 항상 읽기전용으로 연다 (원본 무결성 보장)
    if src_is_pg:
        sconn = psycopg.connect(
            settings.src_pg_conninfo,
            application_name="flopi-sync-src",
            options="-c default_transaction_read_only=on",
        )
        src_ref = f"{_q(settings.src_pg_schema)}.{_q(table)}"   # "schema"."table"
        ph = "%s"                                                # 파라미터 플레이스홀더
    else:
        sconn = sqlite3.connect(f"file:{settings.sqlite_path}?mode=ro", uri=True)
        src_ref = _q(table)
        ph = "?"
    try:
        scur = sconn.cursor()
        if src_is_pg:
            meta = _read_meta_pg(scur, settings.src_pg_schema, table)
        else:
            meta = _read_meta(scur, table)
        if incremental_col and incremental_col not in meta.columns:
            raise ValueError(f"증분 기준 컬럼이 테이블에 없습니다: {incremental_col}")
        logger.info("테이블 %s | 컬럼 %d | PK %s | 모드 %s%s",
                    table, len(meta.columns), meta.pk, mode,
                    " +prune" if prune else "")

        # 증분 워터마크 로딩
        st = {}
        last_wm = None
        if incremental_col:
            st = state_mod.load_state(settings.state_file)
            if not full_refresh:
                last_wm = state_mod.get_watermark(st, table, incremental_col)
            logger.info("증분 기준=%s, 직전 워터마크=%r%s",
                        incremental_col, last_wm,
                        " (full-refresh)" if full_refresh else "")

        with psycopg.connect(settings.pg_conninfo, application_name="flopi-sync") as pconn:
            with pconn.cursor() as pcur:
                pg_types = _pg_column_types(pcur, settings.pg_schema, table)

                # 스키마 자동 반영: 원본에 있고 PG에 없는 컬럼 처리
                missing = [c for c in meta.columns if c not in pg_types]
                if missing and add_columns:
                    added_cols = _add_missing_columns(
                        pcur, settings.pg_schema, table, missing, meta.types,
                        migrate_dry_run,
                        # PG 원본이면 타입 문자열을 그대로 사용 (이미 PG 타입)
                        type_mapper=(lambda t: t or "text") if src_is_pg
                                    else _sqlite_type_to_pg,
                    )
                    if not migrate_dry_run:
                        pg_types = _pg_column_types(pcur, settings.pg_schema, table)  # 재조회

                # dry-run 은 어떤 경우에도 데이터 동기화를 수행하지 않는다
                # (누락 컬럼이 없거나 add_columns 미지정이어도 안전하게 종료)
                if migrate_dry_run:
                    pconn.rollback()
                    if not (missing and add_columns):
                        logger.info("[dry-run] 추가할 컬럼 없음")
                    logger.info("[dry-run] 데이터 동기화는 수행하지 않음")
                    return SyncResult(
                        table=table, mode=mode, read_rows=0, affected_rows=0,
                        deleted_rows=0, added_columns=added_cols, dry_run=True,
                    )

                _warn_schema_diff(pcur, settings.pg_schema, table, meta, pg_types)

                converters = _build_converters(meta, pg_types)
                upsert = _build_upsert(settings.pg_schema, table, meta, insert_only)
                if insert_only:
                    logger.info("insert-only 모드: 중복(PK·UNIQUE)은 스킵, 신규만 INSERT")

                # PK 시퀀스(SERIAL/IDENTITY) 탐지 — 읽기전용, 항상 수행
                pk_seqs = _pk_sequences(pcur, settings.pg_schema, table, meta.pk)
                if pk_seqs:
                    logger.info("PK 시퀀스 감지: %s", pk_seqs)
                else:
                    logger.info("PK 시퀀스 없음 (시퀀스 보정 불필요)")

                # 정리 동기화 — upsert 보다 먼저 실행 (같은 트랜잭션):
                # 원본에서 PK 가 바뀌어 재등록된 행의 구행이 남아 있으면
                # 보조 UNIQUE 제약에서 신행 INSERT 와 충돌하므로 먼저 지운다.
                if prune:
                    deleted = _sync_deletes(sconn, pcur, settings, table, meta,
                                            pg_types, src_ref)
                    logger.info("정리 동기화: %d행 제거", deleted)

                # 원본 SELECT (증분 필터 + 정렬) — sqlite/PG 공용
                # 경계값을 '>=' 로 재처리: 같은 시각(초 단위) 행 누락 방지.
                # upsert 가 멱등이므로 경계 행 재전송은 무해하다.
                col_list = ", ".join(_q(c) for c in meta.columns)
                select = f"SELECT {col_list} FROM {src_ref}"
                params: list = []
                if incremental_col and last_wm is not None:
                    select += f" WHERE {_q(incremental_col)} >= {ph}"
                    params.append(last_wm)
                if incremental_col:
                    select += f" ORDER BY {_q(incremental_col)}"
                if src_is_pg:
                    # server-side 커서로 스트리밍 (대용량 시 메모리 보호)
                    scur = sconn.cursor(name="_flopi_src_stream")
                scur.execute(select, params)

                inc_idx = meta.columns.index(incremental_col) if incremental_col else None
                max_wm = last_wm

                while True:
                    rows = scur.fetchmany(settings.batch_size)
                    if not rows:
                        break
                    if inc_idx is not None:
                        for r in rows:
                            v = r[inc_idx]
                            if v is not None and (max_wm is None or _wm_gt(v, max_wm)):
                                max_wm = v
                    converted = [_convert_row(r, converters) for r in rows]
                    try:
                        pcur.executemany(upsert, converted)
                    except psycopg.errors.IntegrityError as exc:
                        # 어느 키/제약에서 막혔는지 추적 가능하게 상세 로깅
                        d = exc.diag
                        logger.error(
                            "제약 위반: 테이블 %s | 제약 %s | %s | 배치 %d~%d행 (PK %s)",
                            table,
                            d.constraint_name or "?",
                            d.message_detail or exc,
                            read_rows + 1,
                            read_rows + len(rows),
                            [tuple(r[meta.columns.index(k)] for k in meta.pk) for r in rows][:20],
                        )
                        raise
                    read_rows += len(rows)
                    if pcur.rowcount and pcur.rowcount > 0:
                        affected += pcur.rowcount
                    logger.info("진행: %d행 전송", read_rows)

            pconn.commit()

            # 커밋 후 시퀀스 보정 (옵션) — 시퀀스가 있을 때만
            if sync_sequence and pk_seqs:
                with pconn.cursor() as scur2:
                    res = _sync_sequences(scur2, settings.pg_schema, table, pk_seqs)
                pconn.commit()
                seq_synced = True
                logger.info("시퀀스 보정 완료: %s", res)
            elif sync_sequence and not pk_seqs:
                logger.info("시퀀스 보정 건너뜀 (PK에 연결된 시퀀스 없음)")

        # 커밋 성공 후 워터마크 저장
        if incremental_col and max_wm is not None:
            state_mod.set_watermark(st, table, incremental_col, max_wm)
            state_mod.save_state(settings.state_file, st)
            logger.info("워터마크 저장: %s=%r", incremental_col, max_wm)
    finally:
        sconn.close()

    return SyncResult(
        table=table, mode=mode, read_rows=read_rows,
        affected_rows=affected, deleted_rows=deleted,
        pk_sequences=pk_seqs, sequence_synced=seq_synced,
        added_columns=added_cols,
    )
