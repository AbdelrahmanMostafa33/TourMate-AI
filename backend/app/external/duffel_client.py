"""Small HTTP client for Duffel's flights API.

The chat flight flow uses Duffel's v2 Offer Requests API. Keeping the
provider adapter here keeps authentication and provider errors out of the
conversation code.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)


class DuffelError(RuntimeError):
    """Base error for Duffel API failures."""


class DuffelConfigurationError(DuffelError):
    """Raised when Duffel credentials are missing."""


class DuffelAPIError(DuffelError):
    """Raised when Duffel rejects a request or cannot be reached."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class DuffelClient:
    """Synchronous Duffel API client used by the existing async flight flow."""

    base_url = "https://api.duffel.com"
    version = "v2"
    # Duffel's supplier timeout does not include all API overhead; allow the
    # response window recommended in their API guidance.
    request_timeout_seconds = 130.0

    def __init__(self, access_token: str | None = None) -> None:
        self.access_token = (
            settings.DUFFEL_ACCESS_TOKEN if access_token is None else access_token
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str | int | bool] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any] | list[Any]:
        if not self.access_token:
            raise DuffelConfigurationError(
                "DUFFEL_ACCESS_TOKEN is not configured"
            )

        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Duffel-Version": self.version,
            "Accept": "application/json",
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"

        try:
            response = httpx.request(
                method,
                f"{self.base_url}{path}",
                headers=headers,
                params=params,
                json=payload,
                timeout=self.request_timeout_seconds,
            )
        except httpx.RequestError as exc:
            logger.error(
                "[Duffel] %s %s failed before receiving a response (%s)",
                method,
                path,
                type(exc).__name__,
            )
            raise DuffelAPIError("Duffel flight service could not be reached") from exc

        try:
            body = response.json()
        except ValueError:
            body = None

        if response.is_error:
            error = None
            if isinstance(body, dict):
                errors = body.get("errors") or []
                if errors and isinstance(errors[0], dict):
                    error = errors[0]
            code = error.get("code") if error else None
            title = error.get("title") if error else None
            detail = error.get("message") if error else None
            logger.error(
                "[Duffel] %s %s returned HTTP %s (code=%s, title=%s)",
                method,
                path,
                response.status_code,
                code or "unknown",
                title or "unknown",
            )
            raise DuffelAPIError(
                detail or title or f"Duffel request failed with HTTP {response.status_code}",
                status_code=response.status_code,
            )

        if not isinstance(body, dict) or "data" not in body:
            raise DuffelAPIError("Duffel returned an unexpected response")
        return body["data"]

    def search_places(self, query: str, max_results: int = 10) -> list[dict[str, Any]]:
        """Find city and airport places by name or IATA code."""
        data = self._request(
            "GET",
            "/places/suggestions",
            params={"query": query},
        )
        if not isinstance(data, list):
            return []
        return [place for place in data if isinstance(place, dict)][:max_results]

    def search_cities(self, query: str, max_results: int = 10) -> list[dict[str, Any]]:
        """Compatibility alias for the app's city autocomplete call sites."""
        return self.search_places(query, max_results=max_results)

    def search_flights(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        adults: int = 1,
        max_results: int = 5,
        travel_class: str | None = None,
        return_date: str | None = None,
    ) -> list[dict[str, Any]]:
        """Search one-way or return flights through Duffel Offer Requests."""
        slices = [{
            "origin": origin.upper(),
            "destination": destination.upper(),
            "departure_date": departure_date,
        }]
        if return_date:
            slices.append({
                "origin": destination.upper(),
                "destination": origin.upper(),
                "departure_date": return_date,
            })

        data: dict[str, Any] = {
            "slices": slices,
            "passengers": [{"type": "adult"} for _ in range(max(1, adults))],
        }
        if travel_class:
            data["cabin_class"] = travel_class.strip().lower().replace(" ", "_")

        result = self._request(
            "POST",
            "/air/offer_requests",
            params={"return_offers": "true", "supplier_timeout": 15000},
            payload={"data": data},
        )
        if not isinstance(result, dict):
            return []
        offers = result.get("offers") or []
        return [offer for offer in offers if isinstance(offer, dict)][:max_results]

    def get_offer(self, offer_id: str) -> dict[str, Any]:
        """Retrieve a fresh offer before booking."""
        data = self._request("GET", f"/air/offers/{quote(offer_id, safe='')}")
        if not isinstance(data, dict):
            raise DuffelAPIError("Duffel returned an invalid offer")
        return data

    def create_order(
        self,
        offer_id: str,
        passengers: list[dict[str, Any]],
        currency: str,
        amount: str,
    ) -> dict[str, Any]:
        """Create an instant order paid from the Duffel account balance."""
        data = self._request(
            "POST",
            "/air/orders",
            payload={
                "data": {
                    "type": "instant",
                    "selected_offers": [offer_id],
                    "passengers": passengers,
                    "payments": [{
                        "type": "balance",
                        "currency": currency,
                        "amount": amount,
                    }],
                },
            },
        )
        if not isinstance(data, dict):
            raise DuffelAPIError("Duffel returned an invalid order")
        return data

    def get_order(self, order_id: str) -> dict[str, Any]:
        """Retrieve an order, including its available actions."""
        data = self._request("GET", f"/air/orders/{quote(order_id, safe='')}")
        if not isinstance(data, dict):
            raise DuffelAPIError("Duffel returned an invalid order")
        return data

    def create_order_cancellation(self, order_id: str) -> dict[str, Any]:
        """Create a cancellation quote for an order."""
        data = self._request(
            "POST",
            "/air/order_cancellations",
            payload={"data": {"order_id": order_id}},
        )
        if not isinstance(data, dict):
            raise DuffelAPIError("Duffel returned an invalid cancellation")
        return data

    def confirm_order_cancellation(self, cancellation_id: str) -> dict[str, Any]:
        """Confirm the most recent cancellation quote for an order."""
        data = self._request(
            "POST",
            f"/air/order_cancellations/{quote(cancellation_id, safe='')}/actions/confirm",
        )
        if not isinstance(data, dict):
            raise DuffelAPIError("Duffel returned an invalid cancellation")
        return data


duffel_client = DuffelClient()
