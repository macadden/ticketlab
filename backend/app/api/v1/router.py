from fastapi import APIRouter

from app.api.v1 import events, health, me, organizer, reservations

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(health.router)
api_router.include_router(me.router)
api_router.include_router(events.router)
api_router.include_router(organizer.router)
api_router.include_router(reservations.router)
