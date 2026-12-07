-- ============================================================================
-- flopi_sync_auto : 링크 스키마 전체를 한 번에 동기화하는 일괄 래퍼
--
-- 테이블별로 아래 우선순위로 자동 판단·폴백한다 (한 테이블 실패가 전체를 멈추지 않음):
--   ① upsert(원격PK)   : flopi_sync_link 그대로 — 원격 PK 자동 탐지
--   ② upsert(id지정)   : ①이 "원격 PK 없음"으로 실패 + 링크에 id 컬럼이 있으면
--                        ARRAY['id']로 재시도 (id 중복/NULL이면 ③으로)
--   ③ 최초적재(CTAS)   : 로컬에 테이블이 없으면 통째 생성·적재 (PK 없이)
--      증분(시각컬럼)   : 로컬에 있고 create_at/created_at 컬럼이 timestamp·date
--                        타입일 때만 마지막 시각 이후분 추가 (text 시각컬럼은 사전순
--                        비교의 조용한 누락 위험 — 증분 제외하고 게이트로 보냄)
--      전체교체         : 둘 다 아니면 TRUNCATE 후 전량 재적재
--                        ★기본 차단(SKIP 보고) — p_allow_replace=true 명시 시에만 실행
--                        (원격 PK 소실 등으로 경로가 바뀌어도 로컬 데이터가 자동 소실되지 않게)
--
-- 전제: flopi_sync_link 함수가 같은 DB에 설치되어 있을 것 (flopi_sync_link.sql)
--
-- 사용:
--   SELECT * FROM flopi_sync_auto('remote_link', 'dev');                          -- 전체
--   SELECT * FROM flopi_sync_auto('remote_link', 'dev', true);                    -- prune 적용
--   SELECT * FROM flopi_sync_auto('remote_link', 'dev', false,
--                                 ARRAY['activity_log','t1']);                   -- ★지정 테이블만
--   SELECT * FROM flopi_sync_auto('remote_link', 'dev', false, NULL, true);      -- 전체교체 허용
--
-- 반환: tbl(테이블) / method(적용 방식) / affected(반영 행수) / note(비고·에러)
--   → method='ERROR' 행만 골라 개별 조치하면 된다.
--
-- 한계(알고 쓸 것):
--   - 증분·전체교체 방식은 원격의 "행 수정"을 감지하지 못한다(증분) 또는
--     매번 전량 전송한다(전체교체). 정밀 동기화가 필요한 테이블은
--     원격에 PK(또는 유일 인덱스)를 만들어 ①/② 경로로 태우는 것이 정도(正道).
--   - id 지정 upsert는 "id가 불변 식별자"라는 전제 — 재사용되는 번호면 오염 위험.
--   - 실행 계정: 대상 스키마에 쓰기 권한 + 링크 USAGE/매핑 필요 (flopi_dev 권장 —
--     생성되는 테이블 소유가 dev가 됨. search_path에 public 포함 필요)
-- ============================================================================

-- 구버전 시그니처 제거 — 오버로드 중복 호출 모호성 방지
DROP FUNCTION IF EXISTS flopi_sync_auto(text, text, boolean);
DROP FUNCTION IF EXISTS flopi_sync_auto(text, text, boolean, text[]);

CREATE OR REPLACE FUNCTION flopi_sync_auto(
    p_link_schema text,
    p_tgt_schema  text    DEFAULT current_schema(),
    p_prune       boolean DEFAULT false,
    p_tables      text[]  DEFAULT NULL,   -- NULL=전체 / 배열 지정 시 해당 테이블만
    p_allow_replace boolean DEFAULT false  -- ★전체교체(TRUNCATE) 실행 허용 — 기본은 SKIP 보고만
) RETURNS TABLE (tbl text, method text, affected bigint, note text)
LANGUAGE plpgsql
AS $$
DECLARE
    r            record;
    v_has_id     boolean;
    v_has_ts     boolean;
    v_ts_col     text;
    v_tgt_exists boolean;
BEGIN
    FOR r IN
        SELECT foreign_table_name AS t
        FROM information_schema.foreign_tables
        WHERE foreign_table_schema = p_link_schema
          AND (p_tables IS NULL OR foreign_table_name = ANY(p_tables))
        ORDER BY 1
    LOOP
        tbl := r.t;  method := NULL;  affected := NULL;  note := NULL;

        -- ── ① upsert (원격 PK 자동 탐지) ────────────────────────────────
        BEGIN
            SELECT s.affected_rows INTO affected
            FROM flopi_sync_link(p_link_schema, r.t, p_tgt_schema, NULL, p_prune) s;
            method := 'upsert(원격PK)';
            RETURN NEXT;  CONTINUE;
        EXCEPTION WHEN OTHERS THEN
            IF SQLERRM NOT LIKE '%원격 PK 를 찾지 못했%' THEN
                -- dblink 확장/search_path 문제('원격 PK 자동 탐지에는 dblink…')는
                -- PK 없음이 아니라 환경 결함 — 폴백으로 덮지 않고 ERROR로 드러낸다
                -- PK 문제 이외의 실패(타입 불일치 등)는 폴백하지 않고 보고 —
                -- 아래로 내려가 전체교체로 덮으면 원인이 은폐되기 때문
                method := 'ERROR';  note := SQLERRM;
                RETURN NEXT;  CONTINUE;
            END IF;
        END;

        -- ── ② upsert (id 컬럼 지정 폴백) ────────────────────────────────
        SELECT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = p_link_schema
              AND table_name   = r.t
              AND column_name  = 'id'
        ) INTO v_has_id;

        IF v_has_id THEN
            BEGIN
                SELECT s.affected_rows INTO affected
                FROM flopi_sync_link(p_link_schema, r.t, p_tgt_schema,
                                     ARRAY['id'], p_prune) s;
                method := 'upsert(id지정)';
                RETURN NEXT;  CONTINUE;
            EXCEPTION WHEN OTHERS THEN
                note := 'id 지정 실패(' || SQLERRM || ') → 폴백; ';
            END;
        END IF;

        -- ── ③ 최초적재 / 증분 / 전체교체 ────────────────────────────────
        SELECT column_name INTO v_ts_col
        FROM information_schema.columns
        WHERE table_schema = p_link_schema
          AND table_name   = r.t
          AND column_name  IN ('create_at', 'created_at')
          AND data_type    IN ('timestamp without time zone',
                               'timestamp with time zone', 'date')
        ORDER BY CASE column_name WHEN 'create_at' THEN 1 ELSE 2 END
        LIMIT 1;
        v_has_ts := v_ts_col IS NOT NULL;

        v_tgt_exists := to_regclass(format('%I.%I', p_tgt_schema, r.t)) IS NOT NULL;

        BEGIN
            IF NOT v_tgt_exists THEN
                EXECUTE format('CREATE TABLE %I.%I AS SELECT * FROM %I.%I',
                               p_tgt_schema, r.t, p_link_schema, r.t);
                GET DIAGNOSTICS affected = ROW_COUNT;
                method := '최초적재(CTAS)';
            ELSIF v_has_ts THEN
                EXECUTE format(
                    'INSERT INTO %I.%I SELECT * FROM %I.%I r
                      WHERE r.%I > (SELECT COALESCE(max(%I), ''-infinity'')
                                             FROM %I.%I)',
                    p_tgt_schema, r.t, p_link_schema, r.t,
                    v_ts_col, v_ts_col, p_tgt_schema, r.t);
                GET DIAGNOSTICS affected = ROW_COUNT;
                method := '증분(' || v_ts_col || ')';
            ELSIF NOT p_allow_replace THEN
                method := 'SKIP(전체교체 필요)';
                note   := COALESCE(note, '') ||
                          '로컬 데이터 소실 방지를 위해 기본 차단 — 확인 후 p_allow_replace=true로 명시 실행';
            ELSE
                EXECUTE format('TRUNCATE %I.%I', p_tgt_schema, r.t);
                EXECUTE format('INSERT INTO %I.%I SELECT * FROM %I.%I',
                               p_tgt_schema, r.t, p_link_schema, r.t);
                GET DIAGNOSTICS affected = ROW_COUNT;
                method := '전체교체';
            END IF;
            RETURN NEXT;
        EXCEPTION WHEN OTHERS THEN
            method := 'ERROR';
            note   := COALESCE(note, '') || SQLERRM;
            RETURN NEXT;
        END;
    END LOOP;

    -- p_tables에 지정했으나 링크 스키마에 없는 이름 보고 (조용한 누락 방지)
    IF p_tables IS NOT NULL THEN
        FOR r IN
            SELECT x.t FROM unnest(p_tables) AS x(t)
            EXCEPT
            SELECT foreign_table_name FROM information_schema.foreign_tables
            WHERE foreign_table_schema = p_link_schema
        LOOP
            tbl := r.t;  method := 'NOT_FOUND';  affected := NULL;
            note := '링크 스키마에 해당 외부 테이블 없음 — 이름 확인 또는 IMPORT 필요';
            RETURN NEXT;
        END LOOP;
    END IF;
END;
$$;

COMMENT ON FUNCTION flopi_sync_auto(text, text, boolean, text[], boolean) IS
'링크 스키마 일괄 동기화 래퍼: upsert(원격PK)→upsert(id)→CTAS/증분 자동 폴백. 전체교체(TRUNCATE)는 p_allow_replace=true일 때만 실행(기본 SKIP 보고). 실패는 method=ERROR로 보고하고 계속 진행';
