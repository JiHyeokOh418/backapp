from sqlalchemy import exists
from sqlalchemy.orm import aliased

from app.models.doctor_profile_model import DoctorProfile
from app.models.hospital_model import Hospital
from app.models.suspension_model import Suspension
from app.enums.admin_enum import SuspensionTargetType


# "활동 중인 의사·병원" 공통 조건 (NOT EXISTS 서브쿼리)
# - 다른 쿼리에 .where(...)로 붙여 쓴다. 인자로 바깥 쿼리의 id 칼럼을 넘기면 그 칼럼과 연결(correlate)된다.
# - suspensions에 진행 중 정지(lifted_at IS NULL)가 없으면 항상 참이라, 정지 기능을 쓰지 않는 동안 결과가 바뀌지 않는다.
# - 관리자·오너 API에서 쓴다. get_current_doctor(의사 전용 API)는 doctor_suspended·hospital_suspended로 정지 의사를 403으로 막는다.
# - 진료 요청 매칭(병원·의사 검색)에는 아직 연결하지 않았다(별도 작업).


# 대상의 진행 중 정지가 있는지 (EXISTS)
def _active_suspension(target_type: SuspensionTargetType, target_id_column):
    return exists().where(
        Suspension.target_type == target_type,
        Suspension.target_id == target_id_column,
        Suspension.lifted_at.is_(None)
    )


# 병원이 정지 중인지 (EXISTS) - 목록에서 isSuspended를 계산할 때
def hospital_suspended(hospital_id_column=Hospital.hospital_id):
    return _active_suspension(SuspensionTargetType.HOSPITAL, hospital_id_column)


# 의사 본인이 정지 중인지 (EXISTS)
def doctor_suspended(user_id_column):
    return _active_suspension(SuspensionTargetType.DOCTOR, user_id_column)


# 활동 중인 병원: 그 병원의 진행 중 정지가 없다
def active_hospital_condition(hospital_id_column=Hospital.hospital_id):
    return ~hospital_suspended(hospital_id_column)


# 활동 중인 의사: doctor_profiles가 있고, 의사 본인·소속 병원의 진행 중 정지가 없다
# - user_id_column: 바깥 쿼리의 회원 id 칼럼 (예: User.id, HospitalOwner.user_id, DoctorProfile.user_id)
# - 바깥 쿼리가 doctor_profiles를 직접 쓰더라도 섞이지 않게 별칭(profile)으로 조회한다.
def active_doctor_condition(user_id_column=DoctorProfile.user_id):
    profile = aliased(DoctorProfile)
    return exists().where(
        profile.user_id == user_id_column,
        ~doctor_suspended(profile.user_id),
        ~hospital_suspended(profile.hospital_id)
    )
