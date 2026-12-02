-- users.signup_channel 추가 (가입한 곳: app = 환자 앱만, web = 의사 웹만)
-- 서버의 create_all은 이미 있는 테이블에 칼럼을 추가하지 않으므로, 기존 DB에는 이 SQL을 한 번 실행한다.
-- 여러 번 실행해도 결과는 같다.

BEGIN;

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS signup_channel VARCHAR(3) NOT NULL DEFAULT 'app';

-- 기존 회원: 의사, 의사 신청 기록이 있는 회원, 관리자 -> web / 나머지 -> app (기본값)
UPDATE users
SET signup_channel = 'web'
WHERE role = 'doctor'
   OR id IN (SELECT user_id FROM doctor_verifications)
   OR id IN (SELECT user_id FROM admins);

COMMIT;
