-- users.profile_image 추가 (마이페이지 프로필 그림 고르기)
-- 값은 모바일 앱 그림 목록의 key (예: mascot-flower). NULL이면 기본 그림을 보여 준다.
-- 서버의 create_all은 이미 있는 테이블의 칼럼을 바꾸지 않으므로, 기존 DB에는 이 SQL을 한 번 실행한다.
-- 여러 번 실행해도 결과는 같다.

BEGIN;

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS profile_image VARCHAR(50);

COMMIT;
