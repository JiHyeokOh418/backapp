"""
의사 승인 서류 업로드·키 검사·보기 주소 API 통합 테스트 (실제 DB·Redis 사용, S3는 가짜 클라이언트)

대상: POST /doctor/verifications/files, POST /doctor/verifications(서류 키 검사),
     GET /admin/doctor-verifications/{id}(C3)·GET /doctor/hospital/verifications/{id}(B2)의 *FileViewUrl

실행 (backapp/src 에서):
    python ../tests/verification_file_api_test.py

흐름: 서버 시작(lifespan) -> seed_admin_test_data로 테스트 데이터 넣기 -> get_s3_client를 가짜로 바꾸고
     S3_BUCKET_NAME을 테스트 값으로 바꾼 뒤 HTTP로 호출 -> 정리. 실제 S3에는 올리지 않는다.
"""
import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402
from sqlalchemy import text  # noqa: E402
from doctor_api_test import app, AsyncSessionLocal, results, check, token_for, scalar  # noqa: E402
from app.infrastructure import s3 as s3_infra  # noqa: E402
from app.infrastructure.s3 import get_s3_client  # noqa: E402
import seed_admin_test_data as seed_module  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
PDF = b"%PDF-1.4\n" + b"\x00" * 32
TXT = "그냥 글자입니다".encode()
MAX = 10 * 1024 * 1024
BUCKET = "test-verification-bucket"


# 가짜 S3: 올린 객체를 메모리에 두고, 서명 URL은 형식만 흉내 낸다. fail=True면 모든 호출이 실패한다.
class FakeS3:
    def __init__(self):
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.fail = False

    async def put_object(self, Bucket, Key, Body, ContentType):
        if self.fail:
            raise RuntimeError("fake s3 down")
        self.objects[Key] = (Body, ContentType)

    async def generate_presigned_url(self, operation, Params, ExpiresIn):
        if self.fail:
            raise RuntimeError("fake s3 down")
        return f"https://fake-s3/{Params['Bucket']}/{Params['Key']}?op={operation}&expires={ExpiresIn}"


def cookie(user) -> dict:
    return {"access_token": token_for(user)}


async def run(c: httpx.AsyncClient, data: dict, fake: FakeS3) -> None:
    u, h = data["users"], data["hospitals"]
    ADMIN, OWNER, P = cookie(u["admin"]), cookie(u["owner_a"]), cookie(u["patient"])
    AP = {i: cookie(u[f"ap{i}"]) for i in range(1, 5)}

    async def upload(ck, content: bytes, filename: str, ctype: str, kind: str = "license"):
        r = await c.post("/doctor/verifications/files", cookies=ck,
                         files={"file": (filename, content, ctype)}, data={"kind": kind})
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        return r.status_code, body.get("data"), body.get("detail")

    async def call(method, path, body=None, cookies=ADMIN):
        r = await c.request(method, path, cookies=cookies, json=body)
        j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        return r.status_code, j.get("data"), j.get("detail")

    def apply_body(hospital_key: str, license_key, **extra) -> dict:
        b = {"hospitalId": h[hospital_key], "licenseNumber": "FILE-1", "licenseConsent": True, **extra}
        if license_key is not None:
            b["licenseFileUrl"] = license_key
        return b

    # ================= 1. 정상 업로드 (PNG·JPG·PDF) =================
    ap1 = u["ap1"].id
    keys = {}
    for name, content, ctype, ext in (("면허증.png", PNG, "image/png", "png"),
                                      ("면허증.jpg", JPG, "image/jpeg", "jpg"),
                                      ("면허증.pdf", PDF, "application/pdf", "pdf")):
        s, d, _ = await upload(AP[1], content, name, ctype)
        ok = (s == 201 and d and re.fullmatch(rf"verifications/{ap1}/license/[0-9a-f-]{{36}}\.{ext}", d["fileKey"])
              and d["fileUrl"] is None and d["originalFilename"] == name)
        check(f"1. {ext.upper()} 업로드 201, 키 verifications/{{id}}/license/{{uuid}}.{ext}, fileUrl null", ok, (s, d))
        if ok:
            keys[ext] = d["fileKey"]
            check(f"1. 가짜 S3에 저장, ContentType={ctype}", fake.objects.get(d["fileKey"]) == (content, ctype),
                  fake.objects.get(d["fileKey"], (None, None))[1])

    s, d, _ = await upload(AP[1], PDF, "재직증명서.pdf", "application/pdf", kind="employment")
    check("1. kind=employment 키는 /employment/", s == 201 and f"/{ap1}/employment/" in d["fileKey"], (s, d))
    s, _, _ = await upload(AP[1], PDF, "x.pdf", "application/pdf", kind="other")
    check("1. 없는 kind 422", s == 422, s)

    # ================= 2. 형식 =================
    s, _, detail = await upload(AP[1], TXT, "메모.txt", "text/plain")
    check("2. txt 415", s == 415 and detail == "JPG, PNG, PDF 파일만 올릴 수 있습니다.", (s, detail))
    s, _, _ = await upload(AP[1], TXT, "가짜.png", "image/png")
    check("2. 확장자·content-type만 png인 txt 415 (매직 바이트)", s == 415, s)
    s, _, _ = await upload(AP[1], PNG, "섞임.pdf", "application/pdf")
    check("2. PNG 내용인데 content-type pdf 415", s == 415, s)

    # ================= 3. 크기 =================
    s, _, detail = await upload(AP[1], PDF + b"\x00" * (MAX + 1 - len(PDF)), "큰파일.pdf", "application/pdf")
    check("3. 10MB 초과 413", s == 413 and detail == "파일은 10MB 이하만 올릴 수 있습니다.", (s, detail))
    s, _, _ = await upload(AP[1], PDF + b"\x00" * (MAX - len(PDF)), "딱10MB.pdf", "application/pdf")
    check("3. 정확히 10MB는 201", s == 201, s)
    s, _, detail = await upload(AP[1], b"", "빈파일.pdf", "application/pdf")
    check("3. 빈 파일 400", s == 400 and detail == "빈 파일은 올릴 수 없습니다.", (s, detail))

    # ================= 4. 가입 필수 동의 없음 =================
    async with AsyncSessionLocal() as db:
        await db.execute(text("delete from user_consents where user_id = :i"), {"i": u["patient"].id})
        await db.commit()
    s, _, _ = await upload(P, PNG, "a.png", "image/png")
    check("4. 필수 동의 없는 회원 업로드 403", s == 403, s)
    s, _, _ = await upload({}, PNG, "a.png", "image/png")
    check("4. 로그인 안 함 401", s == 401, s)

    # ================= 5. 승인 신청의 서류 키 검사 =================
    s, d, _ = await upload(AP[2], PNG, "남의면허.png", "image/png")
    other_key = d and d["fileKey"]
    s, _, _ = await call("POST", "/doctor/verifications", apply_body("h1", None), cookies=AP[1])
    check("5. licenseFileUrl 없음 422", s == 422, s)
    for name, key in (("남의 키", other_key), ("파일 이름만", "테스트_면허증.jpg"),
                      ("접두어만 맞는 임의 문자열", f"verifications/{ap1}/license/abc.pdf"),
                      ("재직증명서 키를 면허 자리에", f"verifications/{ap1}/employment/{'0' * 8}-{'0' * 4}-{'0' * 4}-{'0' * 4}-{'0' * 12}.pdf")):
        s, _, detail = await call("POST", "/doctor/verifications", apply_body("h1", key), cookies=AP[1])
        check(f"5. {name} 400 '파일을 다시 올려 주세요.'", s == 400 and detail == "파일을 다시 올려 주세요.", (s, detail))
    cnt = await scalar("select count(*) from doctor_verifications where user_id = :i", i=ap1)
    check("5. DB: 실패한 신청은 저장 안 됨", cnt == 0, cnt)

    s, d, _ = await call("POST", "/doctor/verifications", apply_body("h1", keys.get("png")), cookies=AP[1])
    check("5. 내 키로 신청 201, licenseFileUrl = 키", s == 201 and d["licenseFileUrl"] == keys.get("png"), (s, d))
    v_doc = d and d["id"]

    # 오너 신청: 재직증명서 자리에 면허 키 400 -> 올바른 키 201
    ap2 = u["ap2"].id
    s, d, _ = await upload(AP[2], PDF, "재직.pdf", "application/pdf", kind="employment")
    emp_key = d and d["fileKey"]
    s, _, detail = await call("POST", "/doctor/verifications",
                              apply_body("h3", other_key, requestType="owner", employmentFileUrl=other_key), cookies=AP[2])
    check("5. 오너 신청: 재직증명서 자리에 면허 키 400", s == 400 and detail == "파일을 다시 올려 주세요.", (s, detail))
    s, d, _ = await call("POST", "/doctor/verifications",
                         apply_body("h3", other_key, requestType="owner", employmentFileUrl=emp_key), cookies=AP[2])
    check("5. 오너 신청: 내 면허·재직 키 201", s == 201 and d["employmentFileUrl"] == emp_key, (s, d))
    v_owner = d and d["id"]
    s, _, detail = await call("POST", "/doctor/verifications",
                              apply_body("h1", f"verifications/{ap2}/license/x.pdf", requestType="owner"), cookies=AP[3])
    check("5. 오너 신청 재직증명서 없음은 기존 400 문구 그대로", s == 400 and detail == "오너 신청에는 재직증명서가 필요합니다.",
          (s, detail))

    # ================= 6. 상세 보기 주소 =================
    s, d, _ = await call("GET", f"/admin/doctor-verifications/{v_doc}")
    check("6. 관리자 상세(C3): licenseFileViewUrl = 서명 URL(10분), employment null",
          s == 200 and d["licenseFileViewUrl"] == f"https://fake-s3/{BUCKET}/{keys.get('png')}?op=get_object&expires=600"
          and d["employmentFileViewUrl"] is None, d)
    s, d, _ = await call("GET", f"/admin/doctor-verifications/{v_owner}")
    check("6. 관리자 상세: 오너 신청은 두 주소 모두",
          s == 200 and d["licenseFileViewUrl"].endswith(f"{other_key}?op=get_object&expires=600")
          and d["employmentFileViewUrl"].endswith(f"{emp_key}?op=get_object&expires=600"), d)
    s, d, _ = await call("GET", f"/doctor/hospital/verifications/{v_doc}", cookies=OWNER)
    check("6. 오너 상세(B2)도 licenseFileViewUrl", s == 200 and d["licenseFileViewUrl"]
          and keys.get("png") in d["licenseFileViewUrl"], d)
    s, d, _ = await call("GET", "/doctor/verifications/me", cookies=AP[1])
    check("6. 내 신청 상태(/me)에는 보기 주소 없음", s == 200 and "licenseFileViewUrl" not in str(d), d)

    # 예전 데이터: 파일 이름만 들어간 행
    async with AsyncSessionLocal() as db:
        await db.execute(text("update doctor_verifications set license_file_url = '테스트_면허증.jpg' where id = :i"),
                         {"i": v_owner})
        await db.execute(text("update owner_applications set employment_file_url = '재직.jpg' where verification_id = :i"),
                         {"i": v_owner})
        await db.commit()
    s, d, _ = await call("GET", f"/admin/doctor-verifications/{v_owner}")
    check("6. 예전 데이터(파일 이름만)는 보기 주소 null, 상세는 200",
          s == 200 and d["licenseFileViewUrl"] is None and d["employmentFileViewUrl"] is None, d)

    # 서명 URL 생성 실패 -> 상세는 200, 주소 null
    fake.fail = True
    s, d, _ = await call("GET", f"/admin/doctor-verifications/{v_doc}")
    check("6. 서명 URL 생성 실패해도 상세 200, 주소 null", s == 200 and d["licenseFileViewUrl"] is None, (s, d))
    s, _, detail = await upload(AP[1], PNG, "a.png", "image/png")
    check("6. S3 저장 실패 502 '파일을 저장하지 못했습니다.'", s == 502 and detail == "파일을 저장하지 못했습니다.", (s, detail))
    fake.fail = False

    # ================= 7. S3_BUCKET_NAME 없음 =================
    s3_infra.S3_BUCKET_NAME = None
    try:
        before = len(fake.objects)
        s, _, detail = await upload(AP[1], PNG, "a.png", "image/png")
        check("7. 버킷 없음: 업로드 502", s == 502 and detail == "파일을 저장하지 못했습니다." and len(fake.objects) == before,
              (s, detail))
        s, d, _ = await call("GET", f"/admin/doctor-verifications/{v_doc}")
        check("7. 버킷 없음: 상세 200, 보기 주소 null", s == 200 and d["licenseFileViewUrl"] is None, (s, d))
    finally:
        s3_infra.S3_BUCKET_NAME = BUCKET

    # ================= 8. 반려 뒤 예전 키로 다시 신청 =================
    s, _, _ = await call("POST", f"/admin/doctor-verifications/{v_doc}/reject", {"rejectReason": "사진이 흐림"})
    s2, d, _ = await call("POST", "/doctor/verifications", apply_body("h1", keys.get("png")), cookies=AP[1])
    check("8. 반려 뒤 예전 키 재사용 201", s == 200 and s2 == 201 and d["licenseFileUrl"] == keys.get("png"), (s, s2, d))


async def main() -> int:
    fake = FakeS3()
    original_bucket = s3_infra.S3_BUCKET_NAME
    async with app.router.lifespan_context(app):
        app.dependency_overrides[get_s3_client] = lambda: fake
        s3_infra.S3_BUCKET_NAME = BUCKET
        async with AsyncSessionLocal() as db:
            await seed_module.reset(db)
            data = await seed_module.seed(db)
        try:
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=120) as client:
                await run(client, data, fake)
        except Exception as e:  # 테스트 코드 자체가 깨져도 정리는 한다
            import traceback
            traceback.print_exc()
            check("테스트 실행 중 예외", False, repr(e))
        finally:
            app.dependency_overrides.pop(get_s3_client, None)
            s3_infra.S3_BUCKET_NAME = original_bucket
            async with AsyncSessionLocal() as db:
                await seed_module.reset(db)
            print("\n정리: 관리자 테스트 데이터 삭제")

    failed = [r for r in results if not r[1]]
    print(f"\n결과: {len(results) - len(failed)}/{len(results)} 통과, 실패 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
