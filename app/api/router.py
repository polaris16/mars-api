"""统一汇总 API 路由。"""

from fastapi import APIRouter
from app.api.endpoints.auth import router as auth_router
from app.api.endpoints.benefits import router as benefits_router  # 企业权益
from app.api.endpoints.contacts import router as contacts_router  # App 联系人入口
from app.api.endpoints.health import router as health_router
from app.api.endpoints.interests import router as interests_router
from app.api.endpoints.topics import router as topics_router
from app.api.endpoints.topics import media_router as topic_media_router
from app.api.endpoints.users import router as users_router
from app.api.endpoints.user_relationships import router as user_relationships_router
from app.api.endpoints.memories import router as memories_router
from app.api.endpoints.regional_uploads import free_recording_router as free_recording_uploads_router
from app.api.endpoints.regional_uploads import other_router as other_recording_uploads_router
from app.api.endpoints.regional_uploads import router as regional_uploads_router
from app.api.endpoints.regional_uploads import unified_router as unified_material_uploads_router
from app.api.endpoints.user_avatars import router as user_avatars_router
from app.api.endpoints.memory_extraction import router as memory_extraction_router
from app.api.endpoints.memory_processing import router as memory_processing_router
from app.api.endpoints.memory_review import router as memory_review_router
from app.api.endpoints.memory_graph import router as memory_graph_router
from app.api.endpoints.memory_interviews import router as memory_interview_router
from app.api.endpoints.memory_contributors import router as memory_contributors_router
from app.api.endpoints.memory_session_members import router as memory_session_members_router
from app.api.endpoints.product_experience import router as product_experience_router
from app.api.endpoints.youth_partners import router as youth_partners_router
from app.api.endpoints.youth_partner_calendar import router as youth_partner_calendar_router
from app.api.endpoints.chat import router as chat_router
from app.api.endpoints.family_prompts import router as family_prompts_router
from app.api.endpoints.wishes import router as wishes_router
from app.api.endpoints.notifications import router as notifications_router
from app.api.endpoints.benefit_coordination import router as benefit_coordination_router
from app.api.endpoints.benefit_coordination import user_router as order_coordination_router
from app.api.endpoints.benefit_booking_requests import router as booking_requests_router

api_router = APIRouter()
api_router.include_router(auth_router)  # 注册认证接口。
api_router.include_router(benefits_router)
api_router.include_router(health_router)
api_router.include_router(interests_router)
api_router.include_router(topics_router)    # 首页推荐话题路由。
api_router.include_router(topic_media_router)
api_router.include_router(users_router)
api_router.include_router(user_relationships_router)
api_router.include_router(contacts_router)
api_router.include_router(memories_router)  # 注册录音与素材管理路由。
# [修改] 静态上传入口在带会话 ID 的直传路由之前注册。
api_router.include_router(unified_material_uploads_router)
api_router.include_router(free_recording_uploads_router)
api_router.include_router(other_recording_uploads_router)
api_router.include_router(regional_uploads_router)
api_router.include_router(user_avatars_router)
api_router.include_router(memory_extraction_router)
api_router.include_router(memory_processing_router)
api_router.include_router(memory_review_router)  # 注册回忆录级核对与复验。
api_router.include_router(memory_graph_router)
api_router.include_router(memory_interview_router)
api_router.include_router(memory_session_members_router)
api_router.include_router(memory_contributors_router)
api_router.include_router(product_experience_router)  # 产品目录、体验和好友分享。
api_router.include_router(youth_partners_router)
api_router.include_router(youth_partner_calendar_router)
api_router.include_router(chat_router)
api_router.include_router(family_prompts_router)
api_router.include_router(wishes_router)
api_router.include_router(notifications_router)
api_router.include_router(benefit_coordination_router)
api_router.include_router(order_coordination_router)
api_router.include_router(booking_requests_router)
