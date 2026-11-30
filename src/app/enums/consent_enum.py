from enum import Enum


# 회원 정보제공 동의 항목 (user_consents.consent_type)
# - 항목 이름·민감정보 여부·동의서 버전은 app/service/consent_service.py의 CONSENT_POLICIES에서 관리한다.
class ConsentType(str, Enum):
    TERMS_OF_SERVICE = "terms_of_service"                  # 서비스 이용약관 (필수)
    PRIVACY_COLLECTION = "privacy_collection"              # 개인정보 수집·이용 (필수)
    HEALTH_INFO = "health_info"                            # 건강정보 수집·이용 (민감, 환자 필수 / 의사 선택)
    MEDICAL_STAFF_SHARING = "medical_staff_sharing"        # 의료진 제공 (민감, 선택. 위기 신호 시 담당 의료진 알림 포함)
    AI_ANALYSIS = "ai_analysis"                            # AI 분석 (민감, 선택. 일기·상담 대화)
    AGE_14_OVER = "age_14_over"                            # 만 14세 이상 확인 (필수)
    LOCATION = "location"                                  # 위치정보 수집·이용 (선택. 진료 요청 시 근처 병원 검색)
    NEARBY_HOSPITAL_SHARING = "nearby_hospital_sharing"    # 진료 요청 시 근처 병원에 정보 제공 (민감, 선택)
    OVERSEAS_TRANSFER = "overseas_transfer"                # 국외 이전 (민감, 선택. 해외 AI API로 일기·상담 대화 전송)
    DOCTOR_LICENSE = "doctor_license"                      # 의사 면허 정보 수집·이용 (의사 인증 신청 시 필수)
