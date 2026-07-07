from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.enums import BookingProvider
from app.schemas.flight import FlightBookConfirmRequest, FlightBookInitiateRequest, FlightSearchRequest
from app.services.flight_service import FlightService, stripe_amount_in_minor_units


def _offer(passenger_count: int = 1) -> dict:
    return {
        "id": "off_test",
        "total_amount": "420.00",
        "total_currency": "USD",
        "base_amount": "390.00",
        "passengers": [{"id": f"pas_{idx}"} for idx in range(passenger_count)],
        "owner": {"name": "Duffel Airways", "iata_code": "ZZ"},
        "slices": [{
            "duration": "PT4H",
            "segments": [{
                "departing_at": "2027-01-03T08:00:00",
                "arriving_at": "2027-01-03T12:00:00",
                "origin": {"iata_code": "DXB"},
                "destination": {"iata_code": "CAI"},
                "marketing_carrier_flight_number": "ZZ101",
                "operating_carrier": {"name": "Duffel Airways", "iata_code": "ZZ"},
                "passengers": [{"cabin_class": "economy"}],
            }],
        }],
    }


@pytest.mark.asyncio
async def test_search_flights_uses_duffel_and_parses_offer():
    db = MagicMock()
    service = FlightService(db)
    data = FlightSearchRequest(
        origin="DXB",
        destination="CAI",
        departure_date=date(2027, 1, 3),
        return_date=date(2027, 1, 6),
    )

    with patch("app.services.flight_service.duffel_client.search_flights", return_value=[_offer()]) as search:
        offers = await service.search_flights(data)

    search.assert_called_once_with(
        origin="DXB",
        destination="CAI",
        departure_date="2027-01-03",
        adults=1,
        max_results=5,
        return_date="2027-01-06",
    )
    assert offers[0].airline_name == "Duffel Airways"
    assert offers[0].total_price == 420
    assert offers[0].raw_offer["id"] == "off_test"


def test_refresh_offer_reads_current_price_and_rejects_multiple_passengers():
    service = FlightService(MagicMock())
    with patch("app.services.flight_service.duffel_client.get_offer", return_value=_offer()) as get_offer:
        offer, summary = service.refresh_offer({"id": "off_test", "total_amount": "1.00"})
    get_offer.assert_called_once_with("off_test")
    assert offer["total_amount"] == "420.00"
    assert summary.total_price == 420

    with patch("app.services.flight_service.duffel_client.get_offer", return_value=_offer(2)):
        with pytest.raises(ValueError, match="one adult passenger"):
            service.refresh_offer({"id": "off_test"})


@pytest.mark.asyncio
async def test_initiate_refreshes_offer_before_creating_stripe_intent():
    service = FlightService(MagicMock())
    data = FlightBookInitiateRequest(raw_offer={"id": "off_test"}, trip_id="trip_test")
    intent = {
        "id": "pi_test",
        "client_secret": "pi_test_secret",
    }

    with (
        patch("app.core.config.settings.STRIPE_SECRET_KEY", "sk_test_example"),
        patch("app.services.flight_service.duffel_client.get_offer", return_value=_offer()),
        patch("stripe.PaymentIntent.create", return_value=intent) as create_intent,
    ):
        result = await service.initiate_flight_booking(data)

    kwargs = create_intent.call_args.kwargs
    assert kwargs["amount"] == 42000
    assert kwargs["currency"] == "usd"
    assert kwargs["metadata"]["flight_offer_id"] == "off_test"
    assert result.priced_offer["total_amount"] == "420.00"


@pytest.mark.asyncio
async def test_confirm_creates_duffel_order_and_duffel_booking_record():
    db = MagicMock()
    service = FlightService(db)
    data = FlightBookConfirmRequest(
        payment_intent_id="pi_test",
        priced_offer={"id": "off_test"},
        trip_id="trip_test",
        traveler_first_name="Test",
        traveler_last_name="Traveler",
        traveler_date_of_birth=date(1990, 1, 1),
        traveler_gender="male",
        traveler_email="traveler@example.com",
        traveler_phone="+201000000000",
    )
    intent = MagicMock(status="succeeded")
    intent.get.return_value = {
        "flight_offer_id": "off_test",
        "flight_amount": "420.00",
        "flight_currency": "USD",
    }
    order = {"id": "ord_test", "booking_reference": "ABC123"}

    with (
        patch("app.core.config.settings.STRIPE_SECRET_KEY", "sk_test_example"),
        patch("stripe.PaymentIntent.retrieve", return_value=intent),
        patch("app.services.flight_service.duffel_client.get_offer", return_value=_offer()),
        patch("app.services.flight_service.duffel_client.create_order", return_value=order) as create_order,
    ):
        booking = await service.confirm_flight_booking("user_test", data)

    passenger = create_order.call_args.kwargs["passengers"][0]
    assert passenger["id"] == "pas_0"
    assert passenger["given_name"] == "Test"
    assert booking.provider == BookingProvider.duffel
    assert booking.provider_reference == "ord_test"
    assert booking.confirmation_number == "ABC123"
    assert booking.raw_response["duffel_order_id"] == "ord_test"
    assert db.add.call_count == 3


def test_stripe_amount_conversion_handles_zero_decimal_currency():
    assert stripe_amount_in_minor_units("420.00", "USD") == 42000
    assert stripe_amount_in_minor_units("420", "JPY") == 420
    assert stripe_amount_in_minor_units("5", "UGX") == 500
    assert stripe_amount_in_minor_units("5", "ISK") == 500
