import logging
import re
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from fastapi import Depends, HTTPException, UploadFile, status
from sqlalchemy.exc import IntegrityError
from app.repository.doctor_verification_repository import (
    DoctorVerificationRepository, get_doctor_verification_repository, VerificationRow
)
from app.enums.admin_enum import VerificationRequestType, MemberActorType
from app.enums.notification_enum import NotificationType
from app.enums.user_enum import UserRole
from app.enums.doctor_verification_enum import DoctorVerificationStatus, VerificationFileKind
from app.infrastructure import s3 as s3_infra
from app.infrastructure.s3 import get_s3_client
from app.schema.s3_schema import FileUploadResponseDTO
from app.enums.consent_enum import ConsentType
from app.service.consent_service import CONSENT_POLICIES
from app.schema.user_schema import UserClaimDTO
from app.schema.doctor_verification_schema import (
    HospitalResponseDTO,
    DoctorVerificationCreateDTO,
    DoctorVerificationResponseDTO,
    MyVerificationResponseDTO,
    VerificationDetailResponseDTO,
    VerificationHospitalDTO,
)

KST = timezone(timedelta(hours=9)) # UTC+9

logger = logging.getLogger(__name__)

# 승인 신청 서류 업로드 (면허증·재직증명서)
UPLOAD_MAX_BYTES = 10 * 1024 * 1024  # 10MB (프론트와 같은 기준)
# 파일 앞부분(매직 바이트) -> (확장자, content-type). content-type 헤더만 믿지 않는다.
FILE_SIGNATURES = (
    (b"\xff\xd8\xff", "jpg", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "png", "image/png"),
    (b"%PDF", "pdf", "application/pdf"),
)
VIEW_URL_EXPIRES_SECONDS = 600  # 서류 보기용 서명 URL 유효 시간 (10분)


# 의사 승인 흐름 (결정: 관리자가 면허 확인 후 승인 -> role=doctor, 승인 후 재로그인)
# 예외처리, 트랜잭션 관리
class DoctorVerificationService:

    # - s3: app.state.s3 클라이언트, bucket: S3_BUCKET_NAME (없으면 업로드 502, 보기 주소 null)
    def __init__(self, repo: DoctorVerificationRepository, s3=None, bucket: str | None = None):
        self.repo = repo
        self.s3 = s3
        self.bucket = bucket


    # ORM -> 응답 DTO (신청자·병원 이름을 채운다)
    # - row: (신청, 재직증명서 경로). 재직증명서가 있으면(owner_applications 행) 오너 신청이다.
    @staticmethod
    def _to_response(row: VerificationRow) -> DoctorVerificationResponseDTO:
        verification, employment_file_url = row
        return DoctorVerificationResponseDTO(
            id=verification.id,
            user_id=verification.user_id,
            user_name=verification.user.name if verification.user else None,
            user_email=verification.user.email if verification.user else None,
            hospital_id=verification.hospital_id,
            hospital_name=verification.hospital.name if verification.hospital else None,
            request_type=(
                VerificationRequestType.OWNER if employment_file_url is not None else VerificationRequestType.DOCTOR
            ),
            license_number=verification.license_number,
            specialty=verification.specialty,
            license_file_url=verification.license_file_url,
            employment_file_url=employment_file_url,
            status=verification.status,
            reject_reason=verification.reject_reason,
            reviewed_at=verification.reviewed_at,
            created_at=verification.created_at
        )


    # 관리자인지 확인 -> 관리자 id (아니면 403)
    async def _get_admin_id(self, user_id: int) -> int:
        admin_id = await self.repo.find_admin_id(user_id)

        if admin_id is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="관리자만 사용할 수 있습니다."
            )

        return admin_id


    # 1. 병원 검색
    async def search_hospitals(self, keyword: str, limit: int) -> list[HospitalResponseDTO]:
        hospitals = await self.repo.find_hospitals(keyword, limit)
        return [
            HospitalResponseDTO.model_validate(hospital).model_copy(update={"has_owner": has_owner})
            for hospital, has_owner in hospitals
        ]


    # 2. 의사 승인 신청
    # - 의사 면허 정보 수집·이용 동의(license_consent)가 없으면 400
    # - 이미 의사이거나 대기 중인 신청이 있으면 409
    # - 동의 행(DOCTOR_LICENSE)은 신청 저장과 같은 트랜잭션으로 user_consents에 기록한다.
    # - 오너 신청(request_type=owner): 재직증명서가 없으면 400, 이미 오너가 있는 병원이면 409.
    #   오너 신청 정보(owner_applications)도 같은 트랜잭션으로 저장한다.
    # - 일반 신청(doctor)은 오너가 없는 병원이어도 받는다 (오너가 생기면 그 오너의 승인 목록에 나타난다).
    async def apply(self, current_user: UserClaimDTO, verification: DoctorVerificationCreateDTO) -> DoctorVerificationResponseDTO:
        now = datetime.now(KST)
        await self._check_application(current_user, verification)
        is_owner_request = verification.request_type == VerificationRequestType.OWNER

        pending_conflict = HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="승인 대기 중인 신청이 이미 있습니다."
        )
        if await self.repo.exists_pending(current_user.id):
            raise pending_conflict

        try:
            # license_consent·request_type·employment_file_url은 doctor_verifications 컬럼이 아니므로 신청 데이터에서 뺀다.
            consent_row = {
                "consent_type": ConsentType.DOCTOR_LICENSE,
                "version": CONSENT_POLICIES[ConsentType.DOCTOR_LICENSE]["version"],
                "agreed": True,
                "created_at": now
            }
            verification_id = await self.repo.create_verification(
                current_user.id,
                verification.model_dump(exclude={"license_consent", "request_type", "employment_file_url"}),
                consent_row,
                employment_file_url=verification.employment_file_url if is_owner_request else None
            )
        except IntegrityError:
            # 동시에 두 번 신청한 경우 (pending 부분 유니크 인덱스)
            raise pending_conflict

        created = await self.repo.find_verification_by_id(verification_id)
        return self._to_response(created)


    # 2-0. 신청·수정 공통 검사 (순서대로)
    # - 동의 없음 400, 오너인데 재직증명서 없음 400, 서류 키가 내 업로드 키가 아님 400,
    #   이미 의사 409, 병원 없음 404, 오너 신청인데 이미 오너 있는 병원 409
    async def _check_application(self, current_user: UserClaimDTO, verification: DoctorVerificationCreateDTO) -> None:
        if verification.license_consent is not True:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="의사 면허 정보 수집·이용 동의가 필요합니다."
            )

        is_owner_request = verification.request_type == VerificationRequestType.OWNER
        if is_owner_request and not verification.employment_file_url:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="오너 신청에는 재직증명서가 필요합니다."
            )

        # 서류는 내가 업로드한 키만 받는다 (반려 뒤 예전 키를 다시 써도 된다)
        self._check_file_key(current_user.id, VerificationFileKind.LICENSE, verification.license_file_url)
        if is_owner_request:
            self._check_file_key(current_user.id, VerificationFileKind.EMPLOYMENT, verification.employment_file_url)

        if current_user.role == UserRole.DOCTOR:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="이미 의사로 승인된 계정입니다."
            )

        if not await self.repo.exists_hospital(verification.hospital_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="병원이 존재하지 않습니다."
            )

        if is_owner_request and await self.repo.exists_owner(verification.hospital_id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="이미 오너가 있는 병원입니다."
            )


    # 2-2. 승인 대기 중 신청 수정 (PUT /doctor/verifications/me)
    # - 내 최신 신청이 없으면 404, 대기(pending)가 아니면 409, 신청 종류(일반·오너)를 바꾸면 400 (결정 4)
    # - 검사는 신청과 같다 (_check_application). 동의(user_consents)는 다시 저장하지 않는다.
    # - status='pending' 조건으로 UPDATE해서 그사이 승인·반려됐으면 409
    async def update_pending(
        self, current_user: UserClaimDTO, verification: DoctorVerificationCreateDTO
    ) -> DoctorVerificationResponseDTO:
        latest = await self.repo.find_latest_verification(current_user.id)
        if not latest:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="신청이 존재하지 않습니다."
            )

        not_pending = HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="승인 대기 중인 신청만 수정할 수 있습니다."
        )
        current, employment_file_url = latest
        if current.status != DoctorVerificationStatus.PENDING:
            raise not_pending

        current_type = VerificationRequestType.OWNER if employment_file_url is not None else VerificationRequestType.DOCTOR
        if verification.request_type != current_type:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="신청 종류는 바꿀 수 없습니다."
            )

        await self._check_application(current_user, verification)

        updated = await self.repo.update_pending_verification(
            current.id,
            verification.model_dump(exclude={"license_consent", "request_type", "employment_file_url"}),
            employment_file_url=verification.employment_file_url if current_type == VerificationRequestType.OWNER else None
        )
        if not updated:
            raise not_pending

        return self._to_response(await self.repo.find_verification_by_id(current.id))


    # 2-1. 서류 업로드 -> S3 키 (승인 신청 때 licenseFileUrl·employmentFileUrl로 보낸다)
    # - JPG·PNG·PDF만 (매직 바이트와 content-type이 모두 맞아야 함, 아니면 415), 10MB 이하(413), 빈 파일 400
    # - 키: verifications/{user_id}/{kind}/{uuid4}.{확장자}. 원래 파일 이름은 키에 넣지 않는다 (한글·특수문자).
    # - 버킷은 공개하지 않으므로 file_url은 null. 보기는 상세 조회의 서명 URL로 한다.
    # TODO: 업로드만 하고 신청하지 않은 파일(고아 파일)은 지우지 않는다.
    #       나중에 배치로 7일 넘게 doctor_verifications·owner_applications에서 참조되지 않는
    #       verifications/ 객체를 지운다. (S3 수명 주기 규칙은 정상 파일까지 지우므로 쓰지 않는다)
    async def upload_file(self, user_id: int, kind: VerificationFileKind, file: UploadFile) -> FileUploadResponseDTO:
        # 끝까지 읽지 않고 한도+1바이트까지만 읽어 크기를 판단한다.
        data = await file.read(UPLOAD_MAX_BYTES + 1)

        if not data:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="빈 파일은 올릴 수 없습니다."
            )

        if len(data) > UPLOAD_MAX_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="파일은 10MB 이하만 올릴 수 있습니다."
            )

        matched = next(((ext, ctype) for sig, ext, ctype in FILE_SIGNATURES if data.startswith(sig)), None)
        if matched is None or file.content_type != matched[1]:
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail="JPG, PNG, PDF 파일만 올릴 수 있습니다."
            )
        ext, content_type = matched

        key = f"verifications/{user_id}/{kind.value}/{uuid4()}.{ext}"
        save_failed = HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="파일을 저장하지 못했습니다."
        )

        if not self.bucket:
            logger.error("S3_BUCKET_NAME이 없어 서류를 저장하지 못함 (key=%s)", key)
            raise save_failed

        try:
            await self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type)
        except Exception as e:
            # 파일 내용은 로그에 남기지 않는다 (키·오류만)
            logger.error("서류 S3 저장 실패 (key=%s, error=%r)", key, e)
            raise save_failed

        return FileUploadResponseDTO(file_key=key, original_filename=file.filename)


    # 서류 키 검사: 업로드 API가 만든 내 키(verifications/{user_id}/{kind}/{uuid}.{ext})가 아니면 400
    # - 다른 사람의 키, 파일 이름만 있는 문자열, 면허증 자리에 재직증명서 키를 넣은 경우를 막는다.
    # - S3에 실제로 있는지(head_object)는 확인하지 않는다. 형식이 맞는데 없는 키는 신청자 본인만 손해다.
    @staticmethod
    def _check_file_key(user_id: int, kind: VerificationFileKind, key: str) -> None:
        if not re.fullmatch(rf"verifications/{user_id}/{kind.value}/[0-9a-f-]{{36}}\.(jpg|png|pdf)", key):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="파일을 다시 올려 주세요."
            )


    # 서류 보기용 서명 URL (GET, 10분). 응답에만 넣고 DB에는 저장하지 않는다.
    # - verifications/ 키일 때만 만든다. 예전 데이터(파일 이름만 있는 행)·버킷 없음·생성 실패는 null
    async def _view_url(self, key: str | None) -> str | None:
        if not key or not key.startswith("verifications/") or not self.bucket:
            return None

        try:
            return await self.s3.generate_presigned_url(
                "get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=VIEW_URL_EXPIRES_SECONDS
            )
        except Exception as e:
            logger.warning("서류 서명 URL 생성 실패 (key=%s, error=%r)", key, e)
            return None


    # 3. 내 신청 상태 (D-04)
    async def get_my_verification(self, current_user: UserClaimDTO) -> MyVerificationResponseDTO:
        latest = await self.repo.find_latest_verification(current_user.id)

        if not latest:
            return MyVerificationResponseDTO()

        return MyVerificationResponseDTO(
            verification=self._to_response(latest),
            relogin_required=(
                latest[0].status == DoctorVerificationStatus.APPROVED and current_user.role != UserRole.DOCTOR
            ),
            hospital_has_owner=await self.repo.exists_owner(latest[0].hospital_id)
        )


    # 4. 신청 목록 (관리자)
    # - request_type, keyword(병원 이름)는 선택값. 안 주면 기존과 같은 결과(배열).
    async def get_verifications(
        self, user_id: int, verification_status: DoctorVerificationStatus | None,
        request_type: VerificationRequestType | None = None, keyword: str | None = None
    ) -> list[DoctorVerificationResponseDTO]:
        await self._get_admin_id(user_id)
        verifications = await self.repo.find_verifications(verification_status, request_type, keyword)
        return [self._to_response(row) for row in verifications]


    # 4-1. 신청 상세 (관리자 C3) -> 신청 + 같은 회원의 이전 신청 + 병원 정보
    async def get_verification_detail(self, user_id: int, verification_id: int) -> VerificationDetailResponseDTO:
        await self._get_admin_id(user_id)
        row = await self.repo.find_verification_by_id(verification_id)
        if not row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="신청이 존재하지 않습니다."
            )

        detail = await self.build_detail(row)
        hospital = row[0].hospital
        detail.hospital = VerificationHospitalDTO(
            hospital_id=hospital.hospital_id,
            name=hospital.name,
            address=hospital.address,
            owner_id=await self.repo.find_owner_user_id(hospital.hospital_id)
        )
        return detail


    # 신청 상세 공통 (관리자 C3·오너 B2): 신청 + 서류 보기 주소 + 이전 신청
    async def build_detail(self, row: VerificationRow) -> VerificationDetailResponseDTO:
        verification, employment_file_url = row
        history = await self.repo.find_user_history(verification.user_id, verification.id)
        return VerificationDetailResponseDTO(
            verification=self._to_response(row),
            license_file_view_url=await self._view_url(verification.license_file_url),
            employment_file_view_url=await self._view_url(employment_file_url),
            history=[self._to_response(item) for item in history]
        )


    # 대기 중인 신청인지 확인 (승인·반려 실패 시 404/409 구분)
    async def _raise_not_pending(self, verification_id: int) -> None:
        if not await self.repo.find_verification_by_id(verification_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="신청이 존재하지 않습니다."
            )

        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="이미 처리된 신청입니다."
        )


    # 승인·반려 결과를 신청자에게 알린다 (system 알림 1건)
    # - 알림 저장이 실패해도 승인·반려는 이미 commit됐으므로 취소하지 않고 로그만 남긴다.
    async def _notify_result(self, row: VerificationRow) -> None:
        verification = row[0]
        hospital_name = verification.hospital.name if verification.hospital else "병원"

        if verification.status == DoctorVerificationStatus.APPROVED:
            title = "의사 승인이 완료됐어요"
            content = f"{hospital_name} 소속 의사로 승인됐어요. 다시 로그인하면 의사 기능을 쓸 수 있어요."
        else:
            title = "의사 승인이 반려됐어요"
            content = "반려 사유를 확인하고 내용을 고쳐 다시 신청해 주세요."

        try:
            await self.repo.create_notification({
                "user_id": verification.user_id,
                "notification_type": NotificationType.SYSTEM,
                "title": title,
                "content": content,
                "sent_at": datetime.now(KST),
            })
        except Exception:
            logger.exception("의사 승인 결과 알림 저장 실패 (verification_id=%s)", verification.id)


    # 승인 공통 (관리자·오너)
    # - 처리자: actor_user_id, actor_type, admin_id(관리자일 때만. 오너면 None -> reviewed_by NULL)
    # - 오너 신청 승인 시 병원에 이미 오너가 있거나 신청자가 다른 병원 오너면 409 (전체 롤백)
    # - 신청자의 토큰은 아직 patient다. 다시 로그인해야 의사 기능을 쓸 수 있다.
    async def approve_by(
        self, verification_id: int, actor_user_id: int, actor_type: MemberActorType, admin_id: int | None
    ) -> DoctorVerificationResponseDTO:
        try:
            approved = await self.repo.approve_verification(verification_id, actor_user_id, actor_type, admin_id)
        except IntegrityError:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="이미 오너가 있는 병원이거나, 신청자가 다른 병원의 오너입니다."
            )

        if not approved:
            await self._raise_not_pending(verification_id)

        row = await self.repo.find_verification_by_id(verification_id)
        await self._notify_result(row)
        return self._to_response(row)


    # 반려 공통 (관리자·오너)
    async def reject_by(
        self, verification_id: int, actor_user_id: int, actor_type: MemberActorType, admin_id: int | None,
        reject_reason: str
    ) -> DoctorVerificationResponseDTO:
        if not await self.repo.reject_verification(verification_id, actor_user_id, actor_type, admin_id, reject_reason):
            await self._raise_not_pending(verification_id)

        row = await self.repo.find_verification_by_id(verification_id)
        await self._notify_result(row)
        return self._to_response(row)


    # 5. 승인 (관리자) -> role=doctor, doctor_profiles 생성 (오너 신청이면 hospital_owners도)
    async def approve(self, user_id: int, verification_id: int) -> DoctorVerificationResponseDTO:
        admin_id = await self._get_admin_id(user_id)
        return await self.approve_by(verification_id, user_id, MemberActorType.ADMIN, admin_id)


    # 6. 반려 (관리자)
    async def reject(self, user_id: int, verification_id: int, reject_reason: str) -> DoctorVerificationResponseDTO:
        admin_id = await self._get_admin_id(user_id)
        return await self.reject_by(verification_id, user_id, MemberActorType.ADMIN, admin_id, reject_reason)



# 레포지토리 주입 팩토리 함수
def get_doctor_verification_service(
    repo: DoctorVerificationRepository = Depends(get_doctor_verification_repository),
    s3=Depends(get_s3_client)
):
    return DoctorVerificationService(repo, s3, s3_infra.S3_BUCKET_NAME)
