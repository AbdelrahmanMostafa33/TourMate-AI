"""Unit tests for the Duffel flights API adapter."""

from unittest.mock import MagicMock, patch

import pytest

from app.external.duffel_client import DuffelAPIError, DuffelClient, DuffelConfigurationError


def _response(body: dict, *, status_code: int = 200) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.is_error = status_code >= 400
    response.json.return_value = body
    return response


def test_search_flights_sends_round_trip_offer_request():
    offer = {"id": "off_test"}
    response = _response({"data": {"offers": [offer]}})
    client = DuffelClient("test-token")

    with patch("app.external.duffel_client.httpx.request", return_value=response) as request:
        results = client.search_flights(
            origin="dxb",
            destination="cai",
            departure_date="2027-01-03",
            return_date="2027-01-06",
            adults=2,
            travel_class="PREMIUM_ECONOMY",
            max_results=5,
        )

    assert results == [offer]
    args, kwargs = request.call_args
    assert args[:2] == ("POST", "https://api.duffel.com/air/offer_requests")
    assert kwargs["headers"]["Duffel-Version"] == "v2"
    assert kwargs["headers"]["Authorization"] == "Bearer test-token"
    assert kwargs["params"]["return_offers"] == "true"
    payload = kwargs["json"]["data"]
    assert payload["cabin_class"] == "premium_economy"
    assert payload["slices"] == [
        {"origin": "DXB", "destination": "CAI", "departure_date": "2027-01-03"},
        {"origin": "CAI", "destination": "DXB", "departure_date": "2027-01-06"},
    ]
    assert payload["passengers"] == [{"type": "adult"}, {"type": "adult"}]


def test_search_places_returns_provider_data():
    place = {"type": "city", "name": "Cairo", "iata_code": "CAI"}
    client = DuffelClient("test-token")
    response = _response({"data": [place]})

    with patch("app.external.duffel_client.httpx.request", return_value=response):
        assert client.search_places("Cairo") == [place]


def test_missing_token_is_reported_without_network_call():
    client = DuffelClient("")

    with patch("app.external.duffel_client.httpx.request") as request:
        with pytest.raises(DuffelConfigurationError, match="DUFFEL_ACCESS_TOKEN"):
            client.search_flights("DXB", "CAI", "2027-01-03")

    request.assert_not_called()


def test_provider_error_is_returned_without_logging_credentials(caplog):
    response = _response(
        {"errors": [{"code": "invalid_access_token", "title": "Unauthorized", "message": "Invalid token"}]},
        status_code=401,
    )
    client = DuffelClient("test-token")

    with patch("app.external.duffel_client.httpx.request", return_value=response):
        with pytest.raises(DuffelAPIError, match="Invalid token"):
            client.search_flights("DXB", "CAI", "2027-01-03")

    assert "test-token" not in caplog.text


def test_create_order_sends_instant_balance_payment():
    response = _response({"data": {"id": "ord_test", "booking_reference": "ABC123"}})
    client = DuffelClient("test-token")
    passenger = {
        "id": "pas_test",
        "given_name": "Test",
        "family_name": "Traveler",
    }

    with patch("app.external.duffel_client.httpx.request", return_value=response) as request:
        result = client.create_order("off_test", [passenger], "USD", "420.00")

    assert result["id"] == "ord_test"
    args, kwargs = request.call_args
    assert args[:2] == ("POST", "https://api.duffel.com/air/orders")
    assert kwargs["json"]["data"] == {
        "type": "instant",
        "selected_offers": ["off_test"],
        "passengers": [passenger],
        "payments": [{"type": "balance", "currency": "USD", "amount": "420.00"}],
    }


def test_provider_error_keeps_http_status_for_route_mapping():
    response = _response(
        {"errors": [{"code": "rate_limit_exceeded", "title": "Too Many Requests"}]},
        status_code=429,
    )
    client = DuffelClient("test-token")

    with patch("app.external.duffel_client.httpx.request", return_value=response):
        with pytest.raises(DuffelAPIError) as error:
            client.search_places("Cairo")

    assert error.value.status_code == 429
