-- items.daily_refill 제거, items.is_unlimited 추가 (기본 먹이기·기본 씻기기 = 써도 줄지 않는 무제한 아이템)
-- 서버의 create_all은 이미 있는 테이블의 칼럼을 바꾸지 않으므로, 기존 DB에는 이 SQL을 한 번 실행한다.
-- 여러 번 실행해도 결과는 같다. 실행 후 tests/seed_base_data.py로 아이템 값을 채운다.

BEGIN;

ALTER TABLE items
    ADD COLUMN IF NOT EXISTS is_unlimited BOOLEAN NOT NULL DEFAULT false;

ALTER TABLE items
    DROP COLUMN IF EXISTS daily_refill;

COMMIT;
