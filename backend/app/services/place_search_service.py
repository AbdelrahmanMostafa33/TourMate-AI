"""Place search service for AI Engine integration."""

from typing import List, Optional
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.place_repository import PlaceRepository


class PlaceSearchService:
    """
    Service layer for place search operations.
    Handles business logic between API routes and repository.
    """

    def __init__(self, db: AsyncSession):
        self.db = db
        self.repository = PlaceRepository(db)

    async def search_places(
        self,
        city: Optional[str] = None,
        country: Optional[str] = None,
        categories: Optional[List[str]] = None,
        min_rating: Optional[float] = None,
        min_price_level: Optional[int] = None,
        max_price_level: Optional[int] = None,
        interests: Optional[List[str]] = None,
        lat: Optional[float] = None,
        lng: Optional[float] = None,
        accommodation_type: Optional[str] = None,
        max_distance_km: Optional[float] = None,
        limit: int = 50,
        offset: int = 0,
        sort_by: str = "popularity_score",
        sort_desc: bool = True,
    ) -> dict:
        """
        Search places with filters and return in AI engine format.

        Returns dict with:
            - places: List of place dicts
            - total: Total matching count
            - filters_applied: Dict of applied filters
        """
        places, total = await self.repository.search_places(
            city=city,
            country=country,
            categories=categories,
            min_rating=min_rating,
            min_price_level=min_price_level,
            max_price_level=max_price_level,
            interests=interests,
            lat=lat,
            lng=lng,
            accommodation_type=accommodation_type,
            max_distance_km=max_distance_km,
            limit=limit,
            offset=offset,
            sort_by=sort_by,
            sort_desc=sort_desc,
        )

        filters_applied = {}
        if city:
            filters_applied["city"] = city
        if country:
            filters_applied["country"] = country
        if categories:
            filters_applied["categories"] = categories
        if min_rating is not None:
            filters_applied["min_rating"] = min_rating
        if interests:
            filters_applied["interests"] = interests

        return {
            "places": places,
            "total": total,
            "filters_applied": filters_applied,
        }

    # Small explicit mapping from common interest terms to sub_category /
    # cuisine_type values that exist in the Place model (no interest_tags field).
    _INTEREST_MAP: dict[str, set[str]] = {
        "history": {"historical landmark", "museum", "archaeological site", "archaeological museum"},
        "culture": {"museum", "historical landmark", "orthodox church", "mosque", "catholic church",
                    "performing arts theater", "tourist attraction"},
        "nightlife": {"bar", "lounge bar"},
        "food": {"restaurant", "cafe", "coffee", "koshari", "sushi", "pizza", "italian", "egyptian",
                 "seafood", "bakery", "fast food", "barbecue", "fish", "lebanese", "turkish",
                 "syrian", "burger", "ice cream", "patisserie", "pastry shop", "candy store",
                 "confectionery store", "juice shop", "sandwich shop", "food court", "pasta shop"},
        "nature": {"beach", "park", "garden", "public beach", "beach pavillion"},
        "shopping": {"shopping mall", "market"},
    }

    async def get_places_for_city(
        self, city: str, interests: Optional[List[str]] = None
    ) -> List[dict]:
        """
        Simple city-based retrieval (backward compatible).
        Used by AI engine's places_tool replacement.
        """
        places = await self.repository.get_places_by_city(city)

        if interests:
            interests_lower = [i.lower().strip() for i in interests]
            matched: list[dict] = []
            for p in places:
                sub = (p.get("sub_category") or "").lower()
                cuisine = (p.get("cuisine_type") or "").lower()
                place_fields = {sub, cuisine} - {""}
                hit = False
                for interest in interests_lower:
                    # Check explicit mapping first
                    mapped = self._INTEREST_MAP.get(interest)
                    if mapped and (place_fields & mapped):
                        hit = True
                        break
                    # Fall back to direct case-insensitive match on sub_category / cuisine_type
                    if interest in place_fields:
                        hit = True
                        break
                if hit:
                    matched.append(p)
            places = matched
            # Safety fallback
            if not places:
                places = await self.repository.get_places_by_city(city)

        return places

    async def get_explore_filters(self, q: Optional[str] = None) -> dict:
        """
        Get location suggestions and category options from the database.
        Used by the explore/filters endpoint to populate the mobile app
        location picker and category tabs.
        """
        return await self.repository.get_explore_filters(q=q)
