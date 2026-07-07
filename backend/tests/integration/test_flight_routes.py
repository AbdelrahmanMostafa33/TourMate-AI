"""
Integration tests for Flight API routes.

Tests all flight endpoints using FastAPI TestClient with:
- In-memory SQLite database (asyncio)
- Auth dependency override (no Firebase needed)
- Mocked Duffel client (no real API calls)

Covers public and auth-required endpoints, happy paths, and error cases.
"""

import json
from datetime import date, datetime
from unittest.mock import patch, MagicMock
from typing import AsyncGenerator

import pytest
from pytest import FixtureRequest
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import get_db
from app.core.security import get_current_user
from app.models.trip import Trip
from app.models.user import User
from app.models.booking import Booking, Payment
from app.models.enums import BookingType, BookingProvider, BookingStatus


# ═══════════════════════════════════════════════════════════════════════════════
# Shared test constants
# ═══════════════════════════════════════════════════════════════════════════════

TEST_USER_ID = "test_user_flight_001"
OTHER_USER_ID = "other_user_flight"
NONEXISTENT_ID = "nonexistent_123"
TRIP_ID = "test_trip_flight_001"
HOME_CITY = "Alexandria"
DESTINATION = "Cairo"


# ═══════════════════════════════════════════════════════════════════════════════
# Fixtures
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _cleanup_overrides():
    """Backup and restore app.dependency_overrides around each test."""
    backup = dict(app.dependency_overrides)
    yield
    app.dependency_overrides.clear()
    app.dependency_overrides.update(backup)


@pytest.fixture(autouse=True)
def _stripe_test_key():
    from app.core.config import settings

    with (
        patch.object(settings, "STRIPE_SECRET_KEY", "sk_test_flight_routes"),
        patch("stripe.Refund.create", return_value={"id": "re_test"}),
    ):
        yield


def _successful_stripe_intent(offer_id: str = "off_test"):
    intent = MagicMock(status="succeeded")
    intent.get.side_effect = lambda key, default=None: {
        "metadata": {
            "flight_offer_id": offer_id,
            "flight_amount": "150.00",
            "flight_currency": "USD",
        }
    }.get(key, default)
    return intent


def _override_get_current_user():
    return {"uid": TEST_USER_ID}


def _override_get_other_user():
    return {"uid": OTHER_USER_ID}


@pytest.fixture
def mock_duffel():
    """Mock the duffel_client singleton for all API route tests.

    Provides a consistent mock that can be extended per-test via
    ``mock_duffel.search_places.return_value = [...]`` etc.
    """
    with patch("app.services.flight_service.duffel_client") as mock:
        # Default behaviour: API reaches out but returns empty
        mock.search_places.return_value = []
        mock.search_flights.return_value = []
        mock.get_offer.return_value = _duffel_offer("off_test")
        mock.create_order.return_value = {}
        mock.get_order.return_value = {"available_actions": ["cancel"]}
        mock.create_order_cancellation.return_value = {
            "id": "can_test_001",
            "refund_amount": "150.00",
            "refund_currency": "USD",
        }
        mock.confirm_order_cancellation.return_value = {"id": "can_test_001"}
        yield mock


def _duffel_offer(offer_id: str) -> dict:
    return {
        "id": offer_id,
        "total_amount": "150.00",
        "total_currency": "USD",
        "base_amount": "130.00",
        "passengers": [{"id": "pas_test", "type": "adult"}],
        "owner": {"iata_code": "MS", "name": "EgyptAir"},
        "slices": [{
            "segments": [{
                "departing_at": "2026-08-01T08:00:00",
                "arriving_at": "2026-08-01T09:00:00",
                "origin": {"iata_code": "HBE"},
                "destination": {"iata_code": "CAI"},
                "marketing_carrier_flight_number": "MS777",
                "operating_carrier": {"iata_code": "MS", "name": "EgyptAir"},
                "passengers": [{"cabin_class": "economy"}],
            }],
        }],
        "live_mode": False,
    }


@pytest.fixture
async def seeded_db(db_session) -> None:
    """Seed the database with a test user and trip."""
    user = User(
        user_id=TEST_USER_ID,
        email="test_flight_user@tourmate.com",
        full_name="Test Flight User",
        home_city=HOME_CITY,
    )
    db_session.add(user)

    trip = Trip(
        trip_id=TRIP_ID,
        user_id=TEST_USER_ID,
        destination=DESTINATION,
        start_date=date(2026, 8, 1),
        end_date=date(2026, 8, 10),
        number_of_travelers=2,
        trip_name="Test Cairo Trip",
    )
    db_session.add(trip)
    await db_session.commit()


@pytest.fixture
def raw_offer() -> dict:
    """A synthetic Duffel flight offer for testing."""
    return _duffel_offer("off_test")


@pytest.fixture
def mock_city_data() -> list[dict]:
    """Mock Duffel location response for city autocomplete."""
    return [
        {
            "iata_code": "HBE",
            "name": "BORG EL ARAB",
            "type": "airport",
            "city_name": "Alexandria",
            "iata_country_code": "EG",
        },
        {
            "iata_code": "ALY",
            "name": "ALEXANDRIA",
            "type": "city",
            "city_name": "Alexandria",
            "iata_country_code": "EG",
        },
    ]


@pytest.fixture
def mock_offer_data() -> list[dict]:
    """Mock Duffel flight search response."""
    return [_duffel_offer("off_search_1")]


@pytest.fixture
def mock_priced_offer_data() -> dict:
    """Mock refreshed Duffel offer response."""
    return _duffel_offer("off_test")


@pytest.fixture
def mock_order_data() -> dict:
    """Mock Duffel flight order response."""
    return {"id": "ord_test_001", "booking_reference": "ABC123"}


# ═══════════════════════════════════════════════════════════════════════════════
# Helpers: set up dependency override + TestClient per test
# ═══════════════════════════════════════════════════════════════════════════════

def _make_client(db_session, user_override=None):
    """Create a TestClient with auth + db overrides."""
    overrides = {}
    if user_override is not None:
        overrides[get_current_user] = user_override
    else:
        overrides[get_current_user] = _override_get_current_user
    overrides[get_db] = lambda: db_session
    app.dependency_overrides.update(overrides)
    return TestClient(app)


# ═══════════════════════════════════════════════════════════════════════════════
# 1. Public Endpoints (no auth required)
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
class TestSearchCitiesEndpoint:
    """GET /api/v1/flights/cities — City autocomplete."""

    async def test_search_cities_returns_autocomplete_results(
        self, db_session, mock_duffel, mock_city_data,
    ):
        """Given a city keyword, return matching airports/cities with IATA."""
        mock_duffel.search_places.return_value = mock_city_data
        client = _make_client(db_session)

        response = client.get("/api/v1/flights/cities?q=alex&max=5")

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 2
        assert data[0]["iata_code"] == "HBE"
        assert data[0]["city_name"] == "Alexandria"
        assert data[0]["airport_name"] == "BORG EL ARAB"
        assert data[0]["country_name"] == "EG"
        assert data[0]["sub_type"] == "AIRPORT"

    async def test_search_cities_empty_results(
        self, db_session, mock_duffel,
    ):
        """When no matches, return empty list."""
        mock_duffel.search_places.return_value = []
        client = _make_client(db_session)

        response = client.get("/api/v1/flights/cities?q=zzzzz&max=5")

        assert response.status_code == 200
        assert response.json() == []

    async def test_search_cities_requires_query(
        self, db_session,
    ):
        """Missing query parameter should return 422."""
        client = _make_client(db_session)
        response = client.get("/api/v1/flights/cities")
        assert response.status_code == 422

    async def test_search_cities_filters_no_iata(
        self, db_session, mock_duffel,
    ):
        """Results without iataCode are filtered out."""
        mock_duffel.search_places.return_value = [
            {"name": "No IATA City", "subType": "CITY",
             "address": {"cityName": "NOWHERE", "countryName": "LAND"}},
            {"iataCode": "ABC", "name": "Real Airport", "subType": "AIRPORT",
             "address": {"cityName": "ABC", "countryName": "XYZ"}},
        ]
        client = _make_client(db_session)

        response = client.get("/api/v1/flights/cities?q=test&max=5")

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["iata_code"] == "ABC"

    async def test_search_cities_duffel_error_returns_400(
        self, db_session, mock_duffel,
    ):
        """When Duffel fails, endpoint returns 400."""
        mock_duffel.search_places.side_effect = ValueError("Duffel API error")
        client = _make_client(db_session)

        response = client.get("/api/v1/flights/cities?q=cairo&max=5")

        assert response.status_code == 400
        assert "Duffel" in response.json()["detail"]


@pytest.mark.asyncio
class TestSearchFlightsEndpoint:
    """POST /api/v1/flights/search — Flight offers search (public)."""

    async def test_search_flights_returns_offers(
        self, db_session, mock_duffel, mock_offer_data,
    ):
        """Given origin/destination/date, return parsed flight offers."""
        mock_duffel.search_flights.return_value = mock_offer_data
        mock_duffel.search_places.side_effect = ValueError(
            "No city found"  # Force direct IATA path
        )
        client = _make_client(db_session)

        response = client.post(
            "/api/v1/flights/search",
            json={
                "origin": "HBE",
                "destination": "CAI",
                "departure_date": "2026-08-01",
                "adults": 1,
                "max_results": 5,
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["airline_code"] == "MS"
        assert data[0]["flight_number"] == "MS777"
        assert data[0]["origin_iata"] == "HBE"
        assert data[0]["destination_iata"] == "CAI"
        assert data[0]["total_price"] == 150.00
        assert data[0]["currency"] == "USD"
        assert data[0]["cabin_class"] == "economy"
        assert "raw_offer" in data[0]

    async def test_search_flights_with_city_names(
        self, db_session, mock_duffel, mock_offer_data, mock_city_data,
    ):
        """City names in origin/destination are auto-resolved to IATA."""
        def mock_search_cities(keyword, max_results=5):
            if keyword.lower() == "alexandria":
                return mock_city_data
            if keyword.lower() == "cairo":
                return [{
                    "iata_code": "CAI",
                    "name": "CAIRO INTL",
                    "type": "airport",
                    "city_name": "Cairo",
                    "iata_country_code": "EG",
                }]
            return []
        mock_duffel.search_places.side_effect = mock_search_cities
        mock_duffel.search_flights.return_value = mock_offer_data
        client = _make_client(db_session)

        response = client.post(
            "/api/v1/flights/search",
            json={
                "origin": "alexandria",
                "destination": "cairo",
                "departure_date": "2026-08-01",
                "adults": 1,
                "max_results": 5,
            },
        )

        assert response.status_code == 200
        # Verify Duffel was called with resolved IATA codes
        mock_duffel.search_flights.assert_called_with(
            origin="ALY", destination="CAI",
            departure_date="2026-08-01", adults=1, max_results=5,
            return_date=None,
        )
        data = response.json()
        assert len(data) == 1

    async def test_search_flights_empty_results(
        self, db_session, mock_duffel,
    ):
        """When no flights found, return empty list."""
        mock_duffel.search_flights.return_value = []
        mock_duffel.search_places.side_effect = ValueError("No city found")
        client = _make_client(db_session)

        response = client.post(
            "/api/v1/flights/search",
            json={"origin": "HBE", "destination": "XXX",
                  "departure_date": "2026-08-01"},
        )

        assert response.status_code == 200
        assert response.json() == []

    async def test_search_flights_invalid_date(
        self, db_session,
    ):
        """Invalid date format returns 422."""
        client = _make_client(db_session)
        response = client.post(
            "/api/v1/flights/search",
            json={"origin": "HBE", "destination": "CAI",
                  "departure_date": "not-a-date"},
        )
        assert response.status_code == 422


@pytest.mark.asyncio
class TestSmartSearchFlightsEndpoint:
    """POST /api/v1/flights/smart-search — City name search (public)."""

    async def test_smart_search_returns_origin_destination_and_offers(
        self, db_session, mock_duffel, mock_offer_data, mock_city_data,
    ):
        """Given city names, returns resolved cities + flight offers."""
        def mock_search_cities(keyword, max_results=5):
            if keyword.lower() == "cairo":
                return [{
                    "iataCode": "CAI",
                    "name": "CAIRO INTL",
                    "subType": "AIRPORT",
                    "address": {"cityName": "CAIRO", "countryName": "EGYPT"},
                }]
            if keyword.lower() == "london":
                return [{
                    "iataCode": "LHR",
                    "name": "HEATHROW",
                    "subType": "AIRPORT",
                    "address": {"cityName": "LONDON", "countryName": "GB"},
                }]
            return mock_city_data
        mock_duffel.search_places.side_effect = mock_search_cities
        mock_duffel.search_flights.return_value = mock_offer_data
        client = _make_client(db_session)

        response = client.post(
            "/api/v1/flights/smart-search",
            json={
                "origin_city": "cairo",
                "destination_city": "london",
                "departure_date": "2026-08-01",
                "adults": 1,
                "max_results": 5,
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["origin"]["iata_code"] == "CAI"
        assert data["origin"]["city_name"] == "cairo"  # preserves input case
        assert data["destination"]["iata_code"] == "LHR"
        assert data["destination"]["city_name"] == "london"  # preserves input case
        assert len(data["offers"]) == 1
        assert data["offers"][0]["airline_code"] == "MS"

    async def test_smart_search_city_not_found(
        self, db_session, mock_duffel,
    ):
        """When a city name can't be resolved, return 400."""
        mock_duffel.search_places.side_effect = ValueError(
            "Could not resolve city name"
        )
        client = _make_client(db_session)

        response = client.post(
            "/api/v1/flights/smart-search",
            json={
                "origin_city": "atlantis",
                "destination_city": "cairo",
                "departure_date": "2026-08-01",
            },
        )

        assert response.status_code == 400
        assert "Could not resolve" in response.json()["detail"]


# ═══════════════════════════════════════════════════════════════════════════════
# 2. Auth-Required Endpoints — Trip Context
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
class TestTripFlightContextEndpoint:
    """GET /api/v1/flights/trip/{trip_id}/context — Pre-filled search context."""

    async def test_get_trip_context_returns_all_fields(
        self, db_session, seeded_db, mock_duffel,
    ):
        """Given a valid trip, return home_city + destination + resolved IATA."""
        def mock_search_cities(keyword, max_results=5):
            if keyword.lower() == HOME_CITY.lower():
                return [{
                    "iataCode": "HBE", "name": "BORG EL ARAB",
                    "subType": "AIRPORT",
                    "address": {"cityName": "ALEXANDRIA", "countryName": "EGYPT"},
                }]
            if keyword.lower() == DESTINATION.lower():
                return [{
                    "iataCode": "CAI", "name": "CAIRO INTL",
                    "subType": "AIRPORT",
                    "address": {"cityName": "CAIRO", "countryName": "EGYPT"},
                }]
            return []
        mock_duffel.search_places.side_effect = mock_search_cities
        client = _make_client(db_session)

        response = client.get(f"/api/v1/flights/trip/{TRIP_ID}/context")

        assert response.status_code == 200
        data = response.json()
        assert data["trip_id"] == TRIP_ID
        assert data["home_city"] == HOME_CITY
        assert data["home_city_iata"] == "HBE"
        assert data["destination_city"] == DESTINATION
        assert data["destination_iata"] == "CAI"
        assert data["suggested_departure_date"] == "2026-08-01"
        assert data["suggested_return_date"] == "2026-08-10"
        assert data["suggested_adults"] == 2

    async def test_get_trip_context_no_home_city(
        self, db_session, mock_duffel,
    ):
        """User with no home_city → home fields are None."""
        user = User(
            user_id=TEST_USER_ID,
            email="no_home@tourmate.com",
            full_name="No Home User",
        )
        db_session.add(user)
        trip = Trip(
            trip_id="trip_no_home", user_id=TEST_USER_ID,
            destination="Paris",
        )
        db_session.add(trip)
        await db_session.commit()

        mock_duffel.search_places.return_value = [{
            "iataCode": "CDG", "name": "CHARLES DE GAULLE",
            "subType": "AIRPORT",
            "address": {"cityName": "PARIS", "countryName": "FRANCE"},
        }]
        client = _make_client(db_session)

        response = client.get("/api/v1/flights/trip/trip_no_home/context")

        assert response.status_code == 200
        data = response.json()
        assert data["home_city"] is None
        assert data["home_city_iata"] is None
        assert data["destination_city"] == "Paris"
        assert data["destination_iata"] == "CDG"

    async def test_get_trip_context_trip_not_found(
        self, db_session, seeded_db,
    ):
        """Non-existent trip_id returns 404."""
        client = _make_client(db_session)
        response = client.get(
            f"/api/v1/flights/trip/{NONEXISTENT_ID}/context"
        )
        assert response.status_code == 404

    async def test_get_trip_context_wrong_user(
        self, db_session, seeded_db,
    ):
        """Trip owned by another user returns 404."""
        client = _make_client(db_session, _override_get_other_user)
        response = client.get(f"/api/v1/flights/trip/{TRIP_ID}/context")
        assert response.status_code == 404

    async def test_get_trip_context_unauthenticated(
        self, db_session, seeded_db,
    ):
        """No auth header returns 401/403/422."""
        # Clear auth override to test unauthenticated access
        app.dependency_overrides[get_db] = lambda: db_session
        if get_current_user in app.dependency_overrides:
            del app.dependency_overrides[get_current_user]
        client = TestClient(app)

        response = client.get(f"/api/v1/flights/trip/{TRIP_ID}/context")
        assert response.status_code in (401, 403, 422)


# ═══════════════════════════════════════════════════════════════════════════════
# 3. Auth-Required Endpoints — Initiate Flight Booking
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
class TestInitiateFlightBookingEndpoint:
    """POST /api/v1/flights/book/initiate — Price + Stripe PaymentIntent."""

    async def test_initiate_returns_client_secret_and_priced_offer(
        self, db_session, seeded_db, raw_offer,
        mock_duffel, mock_priced_offer_data,
    ):
        """Given raw_offer + trip_id, return client_secret and priced_offer."""
        mock_duffel.get_offer.return_value = mock_priced_offer_data
        client = _make_client(db_session)

        # Mock Stripe PaymentIntent.create
        fake_intent = {
            "id": "pi_test_123",
            "client_secret": "pi_test_123_secret_test",
            "status": "requires_payment_method",
            "amount": 15000,
            "currency": "usd",
        }

        with patch("stripe.PaymentIntent.create") as mock_create:
            mock_create.return_value = fake_intent

            response = client.post(
                "/api/v1/flights/book/initiate",
                json={
                    "trip_id": TRIP_ID,
                    "raw_offer": raw_offer,
                },
            )

        assert response.status_code == 200
        data = response.json()
        assert data["client_secret"] == "pi_test_123_secret_test"
        assert data["payment_intent_id"] == "pi_test_123"
        assert data["amount"] == 150.00
        assert data["currency"] == "USD"
        assert data["origin_iata"] == "HBE"
        assert data["destination_iata"] == "CAI"
        assert data["airline_name"] == "EgyptAir"
        assert data["flight_number"] == "MS777"
        assert data["cabin_class"] == "economy"
        assert "priced_offer" in data
        assert "departure_at" in data
        assert "arrival_at" in data

    async def test_initiate_unauthenticated(
        self, db_session, seeded_db, raw_offer,
    ):
        """No auth returns 401/403/422."""
        app.dependency_overrides[get_db] = lambda: db_session
        if get_current_user in app.dependency_overrides:
            del app.dependency_overrides[get_current_user]
        client = TestClient(app)

        response = client.post(
            "/api/v1/flights/book/initiate",
            json={"trip_id": TRIP_ID, "raw_offer": raw_offer},
        )
        assert response.status_code in (401, 403, 422)

    async def test_initiate_pricing_error_returns_400(
        self, db_session, seeded_db, raw_offer, mock_duffel,
    ):
        """When Duffel pricing fails, return 400."""
        mock_duffel.get_offer.side_effect = ValueError("Duffel pricing error")
        client = _make_client(db_session)

        response = client.post(
            "/api/v1/flights/book/initiate",
            json={"trip_id": TRIP_ID, "raw_offer": raw_offer},
        )
        assert response.status_code == 400


# ═══════════════════════════════════════════════════════════════════════════════
# 4. Auth-Required Endpoints — Confirm Flight Booking
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
class TestConfirmFlightBookingEndpoint:
    """POST /api/v1/flights/book/confirm — Confirm after Stripe success."""

    async def test_confirm_creates_confirmed_booking(
        self, db_session, seeded_db,
        mock_duffel, mock_priced_offer_data, mock_order_data,
    ):
        """Given payment_intent_id + priced_offer + traveler info, create confirmed booking."""
        mock_duffel.create_order.return_value = mock_order_data
        client = _make_client(db_session)

        with patch("stripe.PaymentIntent.retrieve") as mock_retrieve:
            mock_retrieve.return_value = _successful_stripe_intent()

            response = client.post(
                "/api/v1/flights/book/confirm",
                json={
                    "payment_intent_id": "pi_test_succeeded",
                    "priced_offer": mock_priced_offer_data,
                    "trip_id": TRIP_ID,
                    "traveler_first_name": "Ahmed",
                    "traveler_last_name": "Hassan",
                    "traveler_date_of_birth": "1995-06-15",
                    "traveler_gender": "MALE",
                    "traveler_email": "ahmed@example.com",
                    "traveler_phone": "+201234567890",
                },
            )

        assert response.status_code in (200, 201), f"Expected 200 or 201, got {response.status_code}"
        data = response.json()
        assert data["booking_id"].startswith("FL-")
        assert data["trip_id"] == TRIP_ID
        assert data["user_id"] == TEST_USER_ID
        assert data["status"] == "confirmed"
        assert data["total_cost"] == 150.00
        assert data["currency"] == "USD"
        assert data["origin_iata"] == "HBE"
        assert data["destination_iata"] == "CAI"
        assert data["airline_name"] is not None
        assert data["flight_number"] == "MS777"
        assert data["cabin_class"] == "economy"
        assert data["confirmation_number"] is not None
        assert data["duffel_order_id"] == "ord_test_001"

    async def test_confirm_invalid_gender(
        self, db_session, seeded_db, mock_priced_offer_data,
    ):
        """Invalid gender returns 422."""
        client = _make_client(db_session)
        response = client.post(
            "/api/v1/flights/book/confirm",
            json={
                "payment_intent_id": "pi_test",
                "priced_offer": mock_priced_offer_data,
                "trip_id": TRIP_ID,
                "traveler_first_name": "Ahmed",
                "traveler_last_name": "Hassan",
                "traveler_date_of_birth": "1995-06-15",
                "traveler_gender": "INVALID",
                "traveler_email": "ahmed@example.com",
                "traveler_phone": "+201234567890",
            },
        )
        assert response.status_code == 422

    async def test_confirm_stripe_payment_not_completed(
        self, db_session, seeded_db, mock_priced_offer_data,
        mock_duffel,
    ):
        """When Stripe payment has not succeeded, return 400."""
        client = _make_client(db_session)

        with patch("stripe.PaymentIntent.retrieve") as mock_retrieve:
            mock_retrieve.return_value = type("obj", (), {"status": "requires_payment_method"})()

            response = client.post(
                "/api/v1/flights/book/confirm",
                json={
                    "payment_intent_id": "pi_test_failed",
                    "priced_offer": mock_priced_offer_data,
                    "trip_id": TRIP_ID,
                    "traveler_first_name": "Ahmed",
                    "traveler_last_name": "Hassan",
                    "traveler_date_of_birth": "1995-06-15",
                    "traveler_gender": "MALE",
                    "traveler_email": "ahmed@example.com",
                    "traveler_phone": "+201234567890",
                },
            )

        assert response.status_code == 400
        assert "Payment not completed" in response.json()["detail"]

    async def test_confirm_duffel_failure_returns_402(
        self, db_session, seeded_db, mock_priced_offer_data,
        mock_duffel,
    ):
        """When Duffel booking fails after Stripe succeeded, return 402."""
        mock_duffel.create_order.side_effect = Exception("Duffel booking error")
        client = _make_client(db_session)

        with patch("stripe.PaymentIntent.retrieve") as mock_retrieve:
            mock_retrieve.return_value = _successful_stripe_intent()

            response = client.post(
                "/api/v1/flights/book/confirm",
                json={
                    "payment_intent_id": "pi_test_refund",
                    "priced_offer": mock_priced_offer_data,
                    "trip_id": TRIP_ID,
                    "traveler_first_name": "Ahmed",
                    "traveler_last_name": "Hassan",
                    "traveler_date_of_birth": "1995-06-15",
                    "traveler_gender": "MALE",
                    "traveler_email": "ahmed@example.com",
                    "traveler_phone": "+201234567890",
                },
            )

        assert response.status_code == 402
        data = response.json()
        assert "refund" in str(data["detail"]).lower()

    async def test_confirm_unauthenticated(
        self, db_session, seeded_db, mock_priced_offer_data,
    ):
        """No auth returns 401/403/422."""
        app.dependency_overrides[get_db] = lambda: db_session
        if get_current_user in app.dependency_overrides:
            del app.dependency_overrides[get_current_user]
        client = TestClient(app)

        response = client.post(
            "/api/v1/flights/book/confirm",
            json={
                "payment_intent_id": "pi_test",
                "priced_offer": mock_priced_offer_data,
                "trip_id": TRIP_ID,
                "traveler_first_name": "A",
                "traveler_last_name": "B",
                "traveler_date_of_birth": "1995-06-15",
                "traveler_gender": "MALE",
                "traveler_email": "a@b.com",
                "traveler_phone": "+201234567890",
            },
        )
        assert response.status_code in (401, 403, 422)


@pytest.mark.asyncio
class TestGetFlightBookingEndpoint:
    """GET /api/v1/flights/{booking_id} — Get booking details."""

    async def test_get_flight_booking_returns_details(
        self, db_session, seeded_db,
    ):
        """After booking, retrieve full booking details."""
        booking = Booking(
            booking_id="FL-GET001",
            trip_id=TRIP_ID,
            user_id=TEST_USER_ID,
            booking_type=BookingType.flight,
            provider=BookingProvider.amadeus,
            status=BookingStatus.confirmed,
            total_cost=150.00,
            currency="USD",
            raw_response={
                "origin_iata": "HBE",
                "destination_iata": "CAI",
                "airline_code": "MS",
                "airline_name": "EgyptAir",
                "flight_number": "MS777",
                "cabin_class": "ECONOMY",
                "duffel_order_id": "ord_test_001",
            },
        )
        db_session.add(booking)
        await db_session.commit()

        client = _make_client(db_session)
        response = client.get("/api/v1/flights/FL-GET001")

        assert response.status_code == 200
        data = response.json()
        assert data["booking_id"] == "FL-GET001"
        assert data["trip_id"] == TRIP_ID
        assert data["user_id"] == TEST_USER_ID
        assert data["status"] == "confirmed"
        assert data["origin_iata"] == "HBE"
        assert data["destination_iata"] == "CAI"

    async def test_get_flight_booking_not_found(
        self, db_session,
    ):
        """Non-existent booking_id returns 404."""
        client = _make_client(db_session)
        response = client.get("/api/v1/flights/FL-NONEXIST")
        assert response.status_code == 404

    async def test_get_flight_booking_wrong_user(
        self, db_session, seeded_db,
    ):
        """Booking owned by another user returns 404."""
        booking = Booking(
            booking_id="FL-GET002",
            trip_id=TRIP_ID,
            user_id=TEST_USER_ID,
            booking_type=BookingType.flight,
            provider=BookingProvider.amadeus,
            status=BookingStatus.confirmed,
            total_cost=150.00,
            currency="USD",
            raw_response={"origin_iata": "HBE", "destination_iata": "CAI"},
        )
        db_session.add(booking)
        await db_session.commit()

        other_client = _make_client(db_session, _override_get_other_user)
        response = other_client.get("/api/v1/flights/FL-GET002")
        assert response.status_code == 404


@pytest.mark.asyncio
class TestListTripFlightBookingsEndpoint:
    """GET /api/v1/flights/trip/{trip_id} — List trip flight bookings."""

    async def test_list_trip_flight_bookings(
        self, db_session, seeded_db,
    ):
        """List all flight bookings for a trip."""
        for i in range(2):
            booking = Booking(
                booking_id=f"FL-LIST00{i}",
                trip_id=TRIP_ID,
                user_id=TEST_USER_ID,
                booking_type=BookingType.flight,
                provider=BookingProvider.amadeus,
                status=BookingStatus.confirmed,
                total_cost=150.00,
                currency="USD",
                raw_response={"origin_iata": "HBE", "destination_iata": "CAI"},
            )
            db_session.add(booking)
        await db_session.commit()

        client = _make_client(db_session)
        response = client.get(f"/api/v1/flights/trip/{TRIP_ID}")

        assert response.status_code == 200
        data = response.json()
        assert len(data) >= 2
        assert all(b["trip_id"] == TRIP_ID for b in data)
        assert all(b["status"] == "confirmed" for b in data)

    async def test_list_trip_flight_bookings_empty(
        self, db_session, seeded_db,
    ):
        """Trip with no bookings returns empty list."""
        client = _make_client(db_session)
        response = client.get(f"/api/v1/flights/trip/{TRIP_ID}")
        assert response.status_code == 200
        assert response.json() == []


@pytest.mark.asyncio
class TestCancelFlightBookingEndpoint:
    """POST /api/v1/flights/{booking_id}/cancel — Cancel a flight booking."""

    async def test_cancel_flight_booking(
        self, db_session, seeded_db,
    ):
        """Cancel a confirmed booking → status becomes cancelled."""
        booking = Booking(
            booking_id="FL-CAN001",
            trip_id=TRIP_ID,
            user_id=TEST_USER_ID,
            booking_type=BookingType.flight,
            provider=BookingProvider.amadeus,
            status=BookingStatus.confirmed,
            total_cost=150.00,
            currency="USD",
            raw_response={"origin_iata": "HBE", "destination_iata": "CAI"},
        )
        db_session.add(booking)
        await db_session.commit()

        client = _make_client(db_session)
        cancel_resp = client.post("/api/v1/flights/FL-CAN001/cancel")

        assert cancel_resp.status_code == 200
        data = cancel_resp.json()
        assert data["status"] == "cancelled"
        assert data["booking_id"] == "FL-CAN001"

    async def test_cancel_flight_booking_already_cancelled(
        self, db_session, seeded_db,
    ):
        """Cancelling an already cancelled booking returns 400."""
        booking = Booking(
            booking_id="FL-CAN002",
            trip_id=TRIP_ID,
            user_id=TEST_USER_ID,
            booking_type=BookingType.flight,
            provider=BookingProvider.amadeus,
            status=BookingStatus.cancelled,
            total_cost=150.00,
            currency="USD",
            raw_response={"origin_iata": "HBE", "destination_iata": "CAI"},
        )
        db_session.add(booking)
        await db_session.commit()

        client = _make_client(db_session)
        cancel_resp = client.post("/api/v1/flights/FL-CAN002/cancel")

        assert cancel_resp.status_code == 400
        assert "already cancelled" in cancel_resp.json()["detail"].lower()

    async def test_cancel_flight_booking_not_found(
        self, db_session,
    ):
        """Non-existent booking returns 400."""
        client = _make_client(db_session)
        response = client.post("/api/v1/flights/FL-NONEXIST/cancel")
        assert response.status_code == 400

    async def test_cancel_flight_booking_wrong_user(
        self, db_session, seeded_db,
    ):
        """Booking owned by another user returns 400."""
        booking = Booking(
            booking_id="FL-CAN003",
            trip_id=TRIP_ID,
            user_id=TEST_USER_ID,
            booking_type=BookingType.flight,
            provider=BookingProvider.amadeus,
            status=BookingStatus.confirmed,
            total_cost=150.00,
            currency="USD",
            raw_response={"origin_iata": "HBE", "destination_iata": "CAI"},
        )
        db_session.add(booking)
        await db_session.commit()

        other_client = _make_client(db_session, _override_get_other_user)
        response = other_client.post("/api/v1/flights/FL-CAN003/cancel")
        assert response.status_code == 400


# ═══════════════════════════════════════════════════════════════════════════════
# 5. Cross-Feature: Full Booking Lifecycle (search → initiate → confirm → get → cancel)
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
class TestFullFlightLifecycle:
    """End-to-end flow: search → initiate → confirm → get → cancel."""

    async def test_full_lifecycle(
        self, db_session, seeded_db,
        mock_duffel, mock_offer_data,
        mock_priced_offer_data, mock_order_data,
    ):
        """Complete happy path for the flight booking feature."""
        client = _make_client(db_session)

        # ── 1. Search flights ──────────────────────────────────────────
        mock_duffel.search_flights.return_value = mock_offer_data
        mock_duffel.search_places.side_effect = ValueError("Direct IATA")

        search_resp = client.post(
            "/api/v1/flights/search",
            json={
                "origin": "HBE", "destination": "CAI",
                "departure_date": "2026-08-01", "adults": 1, "max_results": 5,
            },
        )
        assert search_resp.status_code == 200
        offers = search_resp.json()
        assert len(offers) == 1
        raw_offer = offers[0]["raw_offer"]

        # ── 2. Initiate booking (price + Stripe PaymentIntent) ─────────
        mock_duffel.get_offer.return_value = mock_priced_offer_data

        fake_intent = {
            "id": "pi_test_lifecycle",
            "client_secret": "pi_test_lifecycle_secret",
            "status": "requires_payment_method",
            "amount": 15000,
            "currency": "usd",
        }
        with patch("stripe.PaymentIntent.create") as mock_create:
            mock_create.return_value = fake_intent

            initiate_resp = client.post(
                "/api/v1/flights/book/initiate",
                json={"trip_id": TRIP_ID, "raw_offer": raw_offer},
            )

        assert initiate_resp.status_code == 200
        initiate_data = initiate_resp.json()
        assert initiate_data["client_secret"] == "pi_test_lifecycle_secret"
        assert initiate_data["payment_intent_id"] == "pi_test_lifecycle"
        priced_offer = initiate_data["priced_offer"]
        assert priced_offer is not None

        # ── 3. Confirm booking (verify Stripe + book via Duffel) ──────
        mock_duffel.create_order.return_value = mock_order_data

        with patch("stripe.PaymentIntent.retrieve") as mock_retrieve:
            mock_retrieve.return_value = _successful_stripe_intent()

            confirm_resp = client.post(
                "/api/v1/flights/book/confirm",
                json={
                    "payment_intent_id": "pi_test_lifecycle",
                    "priced_offer": priced_offer,
                    "trip_id": TRIP_ID,
                    "traveler_first_name": "Ahmed",
                    "traveler_last_name": "Hassan",
                    "traveler_date_of_birth": "1995-06-15",
                    "traveler_gender": "MALE",
                    "traveler_email": "ahmed@example.com",
                    "traveler_phone": "+201234567890",
                },
            )

        assert confirm_resp.status_code in (200, 201), f"Expected 200 or 201, got {confirm_resp.status_code}"
        booking_data = confirm_resp.json()
        booking_id = booking_data["booking_id"]
        assert booking_data["status"] == "confirmed"
        assert booking_data["origin_iata"] == "HBE"
        assert booking_data["total_cost"] == 150.00
        assert booking_data["duffel_order_id"] == "ord_test_001"

        # ── 4. Get booking details ─────────────────────────────────────
        get_resp = client.get(f"/api/v1/flights/{booking_id}")
        assert get_resp.status_code == 200
        assert get_resp.json()["status"] == "confirmed"

        # ── 5. Cancel booking ──────────────────────────────────────────
        cancel_resp = client.post(f"/api/v1/flights/{booking_id}/cancel")
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["status"] == "cancelled"

        # ── 6. Verify cancelled in get ─────────────────────────────────
        final_resp = client.get(f"/api/v1/flights/{booking_id}")
        assert final_resp.status_code == 200
        assert final_resp.json()["status"] == "cancelled"
