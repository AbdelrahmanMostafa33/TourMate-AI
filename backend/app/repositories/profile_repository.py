"""Repository for per-trip traveler profiles."""

from sqlalchemy import select

from app.models.profile import TripProfile
from app.repositories.base_repository import BaseRepository


class ProfileRepository(BaseRepository):
    """Repository for trip_profiles table operations."""

    async def get_by_trip_id(self, trip_id: str) -> TripProfile | None:
        """Fetch a trip profile by trip_id."""
        result = await self.session.execute(
            select(TripProfile).where(TripProfile.trip_id == trip_id)
        )
        return result.scalar_one_or_none()

    async def update(self, trip_id: str, data: dict) -> TripProfile | None:
        """Update an existing trip profile."""
        profile = await self.get_by_trip_id(trip_id)
        if not profile:
            return None

        for key, value in data.items():
            if hasattr(profile, key) and value is not None:
                setattr(profile, key, value)

        await self.session.commit()
        await self.session.refresh(profile)
        return profile
