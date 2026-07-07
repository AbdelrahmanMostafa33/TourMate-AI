"""
Flight Service — Duffel flight search and booking.

Reuses the existing ``Booking`` table (``booking_type=flight``,
``provider=duffel``) to store flight bookings.  Flight-specific data is
stored in the ``raw_response`` JSON column so no new tables are needed.

Flow:
  1. ``search_cities()``              → Duffel place suggestions → parsed list
  2. ``resolve_city_to_iata()``       → single city name → IATA code
  3. ``search_flights()``             → Duffel flight offers search → parsed offers
  4. ``smart_search()``               → resolve city names + search (all-in-one)
  5. ``get_trip_context()``           → trip data → pre-filled search suggestions
  6. ``initiate_flight_booking()``    → price offer + Stripe PaymentIntent (no DB save)
  7. ``confirm_flight_booking()``     → verify Stripe + book via Duffel → Booking + Payment + Receipt
  8. ``cancel_flight_booking()``      → status transition to cancelled

All service methods follow the same async patterns as ``BookingService``:
never commit inside the service, always use ``selectinload``, raise
``ValueError`` for business-logic failures.
"""

from __future__ import annotations

import re
import random
import string
import logging
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.trip import Trip
from app.models.user import User
from app.schemas.flight import (
    FlightSearchRequest,
    FlightOfferItem,
    CitySearchResult,
    SmartFlightSearchRequest,
    SmartFlightSearchResponse,
    TripFlightContext,
    FlightBookInitiateRequest,
    FlightBookInitiateResponse,
    FlightBookConfirmRequest,
)
from app.models.enums import (
    BookingType,
    BookingProvider,
    BookingStatus,
    PaymentMethod,
    PaymentProvider,
    PaymentStatus,
)
from app.models.booking import Booking, Payment, Receipt
from app.external.duffel_client import duffel_client

logger = logging.getLogger(__name__)


# ── helpers ───────────────────────────────────────────────────────────────────

def _generate_flight_booking_id() -> str:
    """Short ID like ``FL-A3F9C2``."""
    return "FL-" + "".join(random.choices(string.ascii_uppercase + string.digits, k=6))


def _generate_confirmation_number() -> str:
    """Confirmation number like ``FLT-8X2M-9K1P``."""
    def _seg() -> str:
        return "".join(random.choices(string.ascii_uppercase + string.digits, k=4))
    return f"FLT-{_seg()}-{_seg()}"


# ── flight service ────────────────────────────────────────────────────────
# Flutter stores the raw_offer and priced_offer locally on the client side.
# No server-side in-memory offer storage is needed.


_IATA_RE = re.compile(r"^[A-Z]{3}$")
_ZERO_DECIMAL_CURRENCIES = {
    "BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW", "MGA", "PYG",
    "RWF", "VND", "VUV", "XAF", "XOF", "XPF",
}


def stripe_amount_in_minor_units(amount: str | float, currency: str) -> int:
    """Convert a provider amount into Stripe's smallest currency unit."""
    exponent = 0 if currency.upper() in _ZERO_DECIMAL_CURRENCIES else 2
    factor = Decimal(10) ** exponent
    return int((Decimal(str(amount)) * factor).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _looks_like_iata_code(s: str) -> bool:
    """``True`` if the string looks like a 3-letter IATA code (e.g. ``\"CAI\"``)."""
    return bool(_IATA_RE.match(s))


def _parse_city_result(raw: dict) -> CitySearchResult:
    """Parse a Duffel place suggestion into a ``CitySearchResult``."""
    country_obj = raw.get("country")
    country = raw.get("iata_country_code") or (
        country_obj.get("name", "") if isinstance(country_obj, dict) else ""
    )
    place_type = (raw.get("type") or "airport").upper()
    name = raw.get("name", "")
    return CitySearchResult(
        iata_code=raw.get("iata_code") or raw.get("iataCode", ""),
        city_name=raw.get("city_name") or name,
        airport_name=name if place_type == "AIRPORT" else None,
        country_name=country,
        sub_type=place_type,
    )


# ── service ───────────────────────────────────────────────────────────────────
CITY_TO_IATA = {
    "cairo": "CAI",
    "istanbul": "IST",
    "london": "LHR",
    "dubai": "DXB",
    "paris": "CDG",
    "rome": "FCO",
    "amsterdam": "AMS",
    "madrid": "MAD",
    "berlin": "BER",
    "barcelona": "BCN",
    "tokyo": "NRT",
    "sydney": "SYD",
    "miami": "MIA",
}
class FlightService:
    """Business logic for flight search and booking via Duffel."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    def refresh_offer(self, raw_offer: dict) -> tuple[dict, FlightOfferItem]:
        """Reload a Duffel offer and return its validated display summary.

        The client only sends an offer ID. Prices and itinerary data are read
        again from Duffel so a stale or client-edited quote cannot be charged.
        The current traveler form supports one adult, so reject other offers
        before creating a Stripe PaymentIntent.
        """
        offer_id = raw_offer.get("id") if isinstance(raw_offer, dict) else None
        if not offer_id:
            raise ValueError("The selected flight offer is missing its Duffel ID")

        offer = duffel_client.get_offer(str(offer_id))
        passengers = offer.get("passengers") or []
        if len(passengers) != 1:
            raise ValueError("Flight checkout currently supports one adult passenger")

        summary = self._parse_offer(offer, 0)
        if summary.total_price <= 0 or not summary.currency:
            raise ValueError("Duffel returned an invalid flight price")
        return offer, summary

    # ── public helpers (used by router) ───────────────────────────────────────

    def resolve_city_to_iata(self, city_name: str) -> CitySearchResult:
        """Resolve a city name through a local map or Duffel place suggestions."""
        lower = city_name.lower().strip()
        if lower in CITY_TO_IATA:
            return CitySearchResult(
                iata_code=CITY_TO_IATA[lower],
                city_name=city_name,
                airport_name=None,
                country_name="",
                sub_type="CITY",
            )

        raw_results = duffel_client.search_places(city_name, max_results=5)
        raw_results.sort(key=lambda item: item.get("type") != "city")
        for raw in raw_results:
            if raw.get("iata_code") or raw.get("iataCode"):
                return _parse_city_result(raw)

        raise ValueError(f"Could not resolve city name '{city_name}' to an IATA code")

    # ── search_cities ─────────────────────────────────────────────────────────

    async def search_cities(self, query: str, max_results: int = 10) -> list[CitySearchResult]:
        """Autocomplete cities / airports by keyword.

        Args:
            query:       Partial city or airport name.
            max_results: Max results to return.

        Returns:
            A list of ``CitySearchResult`` objects returned by Duffel.

        Raises:
            ValueError: If the Duffel API call fails.
        """
        raw_results = duffel_client.search_places(query, max_results=max_results)
        return [
            _parse_city_result(raw)
            for raw in raw_results
            if raw.get("iata_code") or raw.get("iataCode")
        ]

    # ── search_flights ────────────────────────────────────────────────────────

    async def search_flights(self, data: FlightSearchRequest, trip_id: str | None = None) -> list[FlightOfferItem]:
        """Search for flight offers and return parsed results.

        ``origin`` and ``destination`` in the request are auto-resolved:
        if they look like city names (not 3-letter IATA codes), they will
        be converted to IATA codes via Duffel place suggestions before
        the flight search.

        **Round-trip default**: If ``return_date`` is not provided and ``trip_id``
        is given, the service automatically uses the trip's end_date as the
        return date for round-trip searches.

        Args:
            data: Search parameters including origin, destination, date.
            trip_id: Optional trip ID to derive default return_date.

        Returns:
            A list of parsed ``FlightOfferItem`` objects.

        Raises:
            ValueError: If the Duffel API call fails or a city name cannot
                       be resolved.
        """
        # ── Auto-resolve city names to IATA codes ──
        origin_iata = data.origin
        dest_iata = data.destination

        if not _looks_like_iata_code(origin_iata):
            resolved = self.resolve_city_to_iata(origin_iata)
            origin_iata = resolved.iata_code
            logger.info(
                "[FlightService] Resolved origin '%s' → IATA '%s'",
                data.origin, origin_iata,
            )

        if not _looks_like_iata_code(dest_iata):
            resolved = self.resolve_city_to_iata(dest_iata)
            dest_iata = resolved.iata_code
            logger.info(
                "[FlightService] Resolved destination '%s' → IATA '%s'",
                data.destination, dest_iata,
            )

        # ── Determine return_date (default to round-trip using trip end_date) ──
        return_date = data.return_date
        if return_date is None and trip_id:
            # Try to get trip's end_date for round-trip default
            try:
                trip_result = await self.db.execute(
                    select(Trip).where(Trip.trip_id == trip_id)
                )
                trip = trip_result.scalar_one_or_none()
                if trip and trip.end_date:
                    return_date = trip.end_date
                    logger.info(
                        "[FlightService] Using trip end_date as return_date for round-trip: %s",
                        return_date.isoformat(),
                    )
            except Exception as exc:
                logger.warning(
                    "[FlightService] Could not fetch trip for default return_date: %s",
                    exc,
                )

        raw_offers = duffel_client.search_flights(
            origin=origin_iata,
            destination=dest_iata,
            departure_date=data.departure_date.isoformat(),
            adults=data.adults,
            max_results=data.max_results,
            return_date=return_date.isoformat() if return_date else None,
        )

        if not raw_offers:
            return []

        items: list[FlightOfferItem] = []
        for idx, offer in enumerate(raw_offers):
            try:
                item = self._parse_offer(offer, idx)
                items.append(item)
            except (KeyError, IndexError, ValueError, TypeError) as exc:
                logger.warning(
                    "[FlightService] Skipping malformed offer %d: %s", idx, exc
                )
                continue

        return items

    # ── smart_search ──────────────────────────────────────────────────────────

    async def smart_search(self, data: SmartFlightSearchRequest, trip_id: str | None = None) -> SmartFlightSearchResponse:
        """Resolve city names + search flights in one call.

        This is the recommended endpoint for frontends.  It returns the
        resolved origin/destination info alongside flight offers so the
        UI can show which airports were matched.

        **Round-trip default**: If ``return_date`` is not provided and ``trip_id``
        is given, the service automatically uses the trip's end_date as the
        return date for round-trip searches.

        Args:
            data: Search by city name (not IATA code).
            trip_id: Optional trip ID to derive default return_date.

        Returns:
            Resolved origin + destination + flight offers.
        """
        origin = self.resolve_city_to_iata(data.origin_city)
        destination = self.resolve_city_to_iata(data.destination_city)

        # Build a FlightSearchRequest with resolved IATA codes
        search_req = FlightSearchRequest(
            origin=origin.iata_code,
            destination=destination.iata_code,
            departure_date=data.departure_date,
            return_date=data.return_date,
            adults=data.adults,
            max_results=data.max_results,
        )
        offers = await self.search_flights(search_req, trip_id=trip_id)

        return SmartFlightSearchResponse(
            origin=origin,
            destination=destination,
            offers=offers,
        )

    # ── get_trip_context ──────────────────────────────────────────────────────

    async def get_trip_context(self, trip_id: str, user_id: str) -> TripFlightContext:
        """Get flight search context pre-filled from an existing trip + user profile.

        Reads:
        - The **trip's** destination, start date, and traveler count
        - The **user's** home city (from their profile)

        Both destination and home city are resolved to IATA codes automatically
        so the frontend can pre-populate the entire flight search form without
        asking the user for anything they've already told us.

        The user can still click any field to change it — we're just being
        friendly and remembering what we already know.

        Args:
            trip_id: The trip to derive context from.
            user_id: The authenticated user (for ownership check).

        Returns:
            A ``TripFlightContext`` with pre-filled suggestions.

        Raises:
            ValueError: If the trip is not found or doesn't belong to this user.
        """
        # ── Fetch trip ──
        result = await self.db.execute(
            select(Trip).where(
                Trip.trip_id == trip_id,
                Trip.user_id == user_id,
            )
        )
        trip = result.scalar_one_or_none()
        if not trip:
            raise ValueError(f"Trip {trip_id} not found")

        # ── Fetch user's home city ──
        user_result = await self.db.execute(
            select(User).where(User.user_id == user_id)
        )
        user = user_result.scalar_one_or_none()
        home_city = user.home_city if user else None

        # ── Resolve home city → IATA ──
        home_iata: str | None = None
        if home_city:
            try:
                resolved = self.resolve_city_to_iata(home_city)
                home_iata = resolved.iata_code
            except (ValueError, DuffelAPIError):
                pass  # Nice-to-have, not critical

        # ── Resolve destination city → IATA ──
        dest_iata: str | None = None
        if trip.destination:
            try:
                resolved = self.resolve_city_to_iata(trip.destination)
                dest_iata = resolved.iata_code
            except (ValueError, DuffelAPIError):
                pass  # Nice-to-have, not critical

        return TripFlightContext(
            trip_id=trip.trip_id,
            trip_name=trip.trip_name,
            home_city=home_city,
            home_city_iata=home_iata,
            destination_city=trip.destination,
            destination_iata=dest_iata,
            suggested_departure_date=trip.start_date.isoformat() if trip.start_date else None,
            suggested_return_date=trip.end_date.isoformat() if trip.end_date else None,  # Default to round-trip
            suggested_adults=trip.number_of_travelers or 1,
        )

    # ── initiate_flight_booking ───────────────────────────────────────────────

    async def initiate_flight_booking(
        self,
        data: FlightBookInitiateRequest,
    ) -> FlightBookInitiateResponse:
        """Refresh a Duffel quote and create a Stripe PaymentIntent."""
        from app.core.config import settings
        if not settings.STRIPE_SECRET_KEY:
            raise ValueError("Stripe test credentials are not configured")

        flight_offer, summary = self.refresh_offer(data.raw_offer)

        import stripe
        stripe.api_key = settings.STRIPE_SECRET_KEY
        stripe.api_version = "2026-06-24.dahlia"

        intent = stripe.PaymentIntent.create(
            amount=stripe_amount_in_minor_units(summary.total_price, summary.currency),
            currency=summary.currency.lower(),
            automatic_payment_methods={"enabled": True},
            metadata={
                "trip_id": data.trip_id,
                "origin": summary.origin_iata,
                "destination": summary.destination_iata,
                "flight_number": summary.flight_number,
                "flight_offer_id": flight_offer["id"],
                "flight_amount": flight_offer["total_amount"],
                "flight_currency": flight_offer["total_currency"],
            },
        )

        logger.info(
            "[FlightService] Initiated Duffel booking (flight=%s, cost=%.2f %s, stripe_pi=%s)",
            summary.flight_number, summary.total_price, summary.currency, intent["id"],
        )

        return FlightBookInitiateResponse(
            client_secret=intent["client_secret"],
            payment_intent_id=intent["id"],
            priced_offer=flight_offer,
            amount=summary.total_price,
            currency=summary.currency,
            origin_iata=summary.origin_iata,
            destination_iata=summary.destination_iata,
            departure_at=summary.departure_at,
            arrival_at=summary.arrival_at,
            airline_name=summary.airline_name,
            flight_number=summary.flight_number,
            cabin_class=summary.cabin_class,
        )

    async def confirm_flight_booking(
        self,
        user_id: str,
        data: FlightBookConfirmRequest,
    ) -> Booking:
        """Confirm Stripe payment, create a Duffel order, then save records."""
        import stripe
        from app.core.config import settings
        stripe.api_key = settings.STRIPE_SECRET_KEY
        stripe.api_version = "2026-06-24.dahlia"

        intent = stripe.PaymentIntent.retrieve(data.payment_intent_id)
        if intent.status != "succeeded":
            raise ValueError("Payment not completed")

        try:
            offer, summary = self.refresh_offer(data.priced_offer)
            metadata = intent.get("metadata", {}) if hasattr(intent, "get") else intent.metadata
            expected_offer_id = metadata.get("flight_offer_id")
            expected_amount = metadata.get("flight_amount")
            expected_currency = metadata.get("flight_currency")
            if (
                expected_offer_id != offer["id"]
                or expected_amount is None
                or expected_currency != summary.currency
                or Decimal(str(expected_amount)) != Decimal(str(offer["total_amount"]))
            ):
                raise ValueError("The flight offer changed after payment was started")

            offer_passenger = (offer.get("passengers") or [])[0]
            passenger = {
                "id": offer_passenger["id"],
                "title": "mr" if data.traveler_gender == "MALE" else "ms",
                "given_name": data.traveler_first_name.strip(),
                "family_name": data.traveler_last_name.strip(),
                "gender": "m" if data.traveler_gender == "MALE" else "f",
                "born_on": data.traveler_date_of_birth.isoformat(),
                "email": data.traveler_email.strip(),
                "phone_number": data.traveler_phone.strip(),
            }
            order = duffel_client.create_order(
                offer_id=offer["id"],
                passengers=[passenger],
                currency=summary.currency,
                amount=str(offer["total_amount"]),
            )
        except Exception as exc:
            try:
                stripe.Refund.create(payment_intent=data.payment_intent_id)
                refund_code = "PAYMENT_RECEIVED_BOOKING_FAILED"
            except Exception as refund_exc:
                logger.error(
                    "[FlightService] Duffel booking failed and Stripe refund failed (%s)",
                    type(refund_exc).__name__,
                )
                refund_code = "PAYMENT_RECEIVED_BOOKING_FAILED_REFUND_PENDING"
            logger.warning(
                "[FlightService] Duffel order creation failed after Stripe success (%s); refund=%s",
                type(exc).__name__, refund_code,
            )
            raise ValueError(refund_code) from exc

        order_id = order.get("id")
        if not order_id:
            # Duffel must return an order reference before we can safely
            # represent the booking as confirmed.
            try:
                stripe.Refund.create(payment_intent=data.payment_intent_id)
                refund_code = "PAYMENT_RECEIVED_BOOKING_FAILED"
            except Exception as refund_exc:
                logger.error(
                    "[FlightService] Stripe refund failed after invalid Duffel order response (%s)",
                    type(refund_exc).__name__,
                )
                refund_code = "PAYMENT_RECEIVED_BOOKING_FAILED_REFUND_PENDING"
            raise ValueError(refund_code)

        booking_id = _generate_flight_booking_id()
        confirmation_number = order.get("booking_reference") or _generate_confirmation_number()
        payment_id = "PAY-" + "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
        receipt_id = "REC-" + "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
        seg1 = "".join(random.choices(string.ascii_uppercase + string.digits, k=4))
        seg2 = "".join(random.choices(string.ascii_uppercase + string.digits, k=4))
        receipt_number = f"RCPT-{seg1}-{seg2}"

        booking = Booking(
            booking_id=booking_id,
            trip_id=data.trip_id,
            user_id=user_id,
            booking_type=BookingType.flight,
            provider=BookingProvider.duffel,
            provider_reference=order_id,
            confirmation_number=confirmation_number,
            start_datetime=summary.departure_at,
            end_datetime=summary.arrival_at,
            total_cost=summary.total_price,
            currency=summary.currency,
            status=BookingStatus.confirmed,
            raw_response={
                "origin_iata": summary.origin_iata,
                "destination_iata": summary.destination_iata,
                "airline_code": summary.airline_code,
                "airline_name": summary.airline_name,
                "flight_number": summary.flight_number,
                "cabin_class": summary.cabin_class,
                "duffel_order_id": order_id,
                "duffel_offer_id": offer["id"],
                "booking_reference": confirmation_number,
                "stripe_payment_intent_id": data.payment_intent_id,
                "traveler_name": f"{data.traveler_first_name} {data.traveler_last_name}",
                "provider": "duffel",
                "test_mode": bool(offer.get("live_mode") is False),
            },
        )

        payment = Payment(
            payment_id=payment_id,
            booking_id=booking_id,
            amount=summary.total_price,
            currency=summary.currency,
            payment_method=PaymentMethod.credit_card,
            provider=PaymentProvider.stripe,
            stripe_payment_intent_id=data.payment_intent_id,
            transaction_reference=data.payment_intent_id,
            status=PaymentStatus.completed,
            raw_response={
                "stripe_status": "succeeded",
                "payment_intent_id": data.payment_intent_id,
                "duffel_order_id": order_id,
            },
        )
        receipt = Receipt(
            receipt_id=receipt_id,
            payment_id=payment_id,
            receipt_number=receipt_number,
            subtotal=summary.total_price,
            tax=0.0,
            total=summary.total_price,
            currency=summary.currency,
        )

        self.db.add(booking)
        self.db.add(payment)
        self.db.add(receipt)
        logger.info(
            "[FlightService] Confirmed Duffel booking %s (order=%s, cost=%.2f %s)",
            booking_id, order_id, summary.total_price, summary.currency,
        )
        return booking

    async def get_flight_booking(self, booking_id: str) -> Booking | None:
        """Fetch a single flight booking by ID with payment + receipt eager-loaded.

        Returns ``None`` if not found or the booking is not a flight booking.
        """
        result = await self.db.execute(
            select(Booking)
            .options(
                selectinload(Booking.payment).selectinload(Payment.receipt),
            )
            .where(
                Booking.booking_id == booking_id,
                Booking.booking_type == BookingType.flight,
            )
        )
        return result.scalar_one_or_none()

    # ── list_trip_flight_bookings ─────────────────────────────────────────────

    async def list_trip_flight_bookings(self, trip_id: str) -> list[Booking]:
        """List all flight bookings for a trip, newest first."""
        result = await self.db.execute(
            select(Booking)
            .options(
                selectinload(Booking.payment).selectinload(Payment.receipt),
            )
            .where(
                Booking.trip_id == trip_id,
                Booking.booking_type == BookingType.flight,
            )
            .order_by(Booking.created_at.desc())
        )
        return list(result.scalars().all())

    # ── cancel_flight_booking ─────────────────────────────────────────────────

    async def cancel_flight_booking(self, booking_id: str, user_id: str) -> Booking:
        """Cancel a flight booking.

        Args:
            booking_id: The flight booking ID to cancel.
            user_id:    The user requesting cancellation (must match owner).

        Returns:
            The updated ``Booking`` ORM object (not yet committed).

        Raises:
            ValueError: If not found, user mismatch, or already cancelled.
        """
        booking = await self.get_flight_booking(booking_id)
        if not booking:
            raise ValueError(f"Flight booking {booking_id} not found")
        if booking.user_id != user_id:
            raise ValueError(f"Flight booking {booking_id} does not belong to this user")
        if booking.status == BookingStatus.cancelled:
            raise ValueError(f"Flight booking {booking_id} is already cancelled")

        cancellation: dict = {}
        refund_result: dict = {"status": "not_applicable"}
        if (
            booking.provider == BookingProvider.duffel
            and booking.status == BookingStatus.confirmed
            and booking.provider_reference
            and booking.provider_reference.startswith("ord_")
        ):
            try:
                order = duffel_client.get_order(booking.provider_reference)
                if "cancel" not in (order.get("available_actions") or []):
                    raise ValueError("Duffel does not allow this order to be cancelled online")

                cancellation = duffel_client.create_order_cancellation(booking.provider_reference)
                refund_amount_raw = cancellation.get("refund_amount")
                refund_currency = cancellation.get("refund_currency")
                if refund_amount_raw is None:
                    raise ValueError("Duffel could not determine the cancellation refund")
                refund_amount = Decimal(str(refund_amount_raw))
                if (
                    refund_amount > 0
                    and booking.currency
                    and refund_currency
                    and refund_currency.upper() != booking.currency.upper()
                ):
                    raise ValueError("Duffel cancellation refund is in a different currency")

                cancellation_id = cancellation.get("id")
                if not cancellation_id:
                    raise ValueError("Duffel returned an invalid cancellation quote")
                duffel_client.confirm_order_cancellation(cancellation_id)

                if refund_amount > 0 and booking.payment and booking.payment.stripe_payment_intent_id:
                    import stripe
                    from app.core.config import settings
                    stripe.api_key = settings.STRIPE_SECRET_KEY
                    stripe.api_version = "2026-06-24.dahlia"
                    try:
                        stripe.Refund.create(
                            payment_intent=booking.payment.stripe_payment_intent_id,
                            amount=stripe_amount_in_minor_units(refund_amount_raw, refund_currency or booking.currency or "USD"),
                            metadata={"booking_id": booking.booking_id, "duffel_order_id": booking.provider_reference},
                        )
                        full_refund = refund_amount >= Decimal(str(booking.payment.amount))
                        refund_result = {"status": "refunded" if full_refund else "partially_refunded", "amount": str(refund_amount), "currency": refund_currency}
                        if full_refund:
                            booking.payment.status = PaymentStatus.refunded
                    except Exception as exc:
                        logger.error(
                            "[FlightService] Duffel order cancelled but Stripe refund failed (%s)",
                            type(exc).__name__,
                        )
                        refund_result = {"status": "pending_review", "amount": str(refund_amount), "currency": refund_currency}
            except ValueError:
                raise
            except DuffelAPIError as exc:
                raise ValueError(f"Duffel cancellation failed: {exc}") from exc

        old_status = booking.status.value
        booking.status = BookingStatus.cancelled
        booking.raw_response = {
            **(booking.raw_response or {}),
            "cancelled_at": datetime.utcnow().isoformat(),
            "cancelled_from": old_status,
            "duffel_cancellation_id": cancellation.get("id"),
            "duffel_refund_amount": cancellation.get("refund_amount"),
            "stripe_refund": refund_result,
        }

        # Legacy simulated bookings retain their previous local refund behavior.
        if booking.payment and booking.provider != BookingProvider.duffel:
            booking.payment.status = PaymentStatus.refunded
            booking.payment.raw_response = {
                **(booking.payment.raw_response or {}),
                "refunded_at": datetime.utcnow().isoformat(),
                "reason": "booking_cancelled",
            }
        elif booking.payment:
            booking.payment.raw_response = {
                **(booking.payment.raw_response or {}),
                "duffel_cancellation_id": cancellation.get("id"),
                "stripe_refund": refund_result,
            }

        logger.info("[FlightService] Cancelled flight booking %s", booking_id)
        return booking

    # ── internal helpers ──────────────────────────────────────────────────────

    @staticmethod
    def _parse_offer(
        offer: dict,
        idx: int,
        airline_names: dict[str, str] | None = None,
    ) -> FlightOfferItem:
        """Parse a Duffel offer, retaining legacy saved-offer support."""
        if "slices" in offer and "total_amount" in offer:
            return FlightService._parse_duffel_offer(offer, idx)

        airline_code = offer["validatingAirlineCodes"][0]
        itinerary = offer["itineraries"][0]
        segment = itinerary["segments"][0]
        flight_number = f"{segment['carrierCode']}{segment['number']}"

        departure_at = datetime.fromisoformat(
            segment["departure"]["at"].replace("Z", "+00:00")
        )
        arrival_at = datetime.fromisoformat(
            segment["arrival"]["at"].replace("Z", "+00:00")
        )

        cabin_class = (
            offer["travelerPricings"][0]
            ["fareDetailsBySegment"][0]
            ["cabin"]
        )

        total_price = float(offer["price"]["total"])
        currency = offer["price"]["currency"]
        price_per_adult = float(offer["price"]["base"])

        return FlightOfferItem(
            offer_index=idx,
            airline_code=airline_code,
            airline_name=(airline_names or {}).get(airline_code, airline_code),
            flight_number=flight_number,
            origin_iata=segment["departure"]["iataCode"],
            destination_iata=segment["arrival"]["iataCode"],
            departure_at=departure_at,
            arrival_at=arrival_at,
            cabin_class=cabin_class,
            total_price=total_price,
            currency=currency,
            price_per_adult=price_per_adult,
            raw_offer=offer,
        )

    @staticmethod
    def _parse_duffel_offer(offer: dict, idx: int) -> FlightOfferItem:
        """Parse Duffel's slice/segment offer representation."""
        slices = offer.get("slices") or []
        if not slices or not slices[0].get("segments"):
            raise ValueError("Duffel offer is missing outbound segments")

        segments = slices[0]["segments"]
        first_segment = segments[0]
        last_segment = segments[-1]
        carrier = (
            first_segment.get("operating_carrier")
            or first_segment.get("marketing_carrier")
            or offer.get("owner")
            or {}
        )

        def parse_datetime(value: str) -> datetime:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))

        passengers = first_segment.get("passengers") or []
        cabin_class = "economy"
        if passengers and isinstance(passengers[0], dict):
            cabin_class = passengers[0].get("cabin_class") or cabin_class

        total_amount = float(offer["total_amount"])
        passenger_count = max(1, len(offer.get("passengers") or []))
        base_amount = offer.get("base_amount")
        return FlightOfferItem(
            offer_index=idx,
            airline_code=carrier.get("iata_code") or "ZZ",
            airline_name=carrier.get("name") or carrier.get("iata_code") or "Unknown",
            flight_number=(
                first_segment.get("marketing_carrier_flight_number")
                or first_segment.get("operating_carrier_flight_number")
                or ""
            ),
            origin_iata=(first_segment.get("origin") or {}).get("iata_code", ""),
            destination_iata=(last_segment.get("destination") or {}).get("iata_code", ""),
            departure_at=parse_datetime(first_segment["departing_at"]),
            arrival_at=parse_datetime(last_segment["arriving_at"]),
            cabin_class=cabin_class,
            total_price=total_amount,
            currency=offer.get("total_currency", "USD"),
            price_per_adult=(
                float(base_amount) if base_amount is not None else total_amount / passenger_count
            ),
            raw_offer=offer,
        )
