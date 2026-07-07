import asyncio
import logging
from fastapi import WebSocket
from typing import Dict


logger = logging.getLogger(__name__)


class ConnectionManager:

    def __init__(self):
        self.active: Dict[str, WebSocket] = {}
        self.locks:  Dict[str, asyncio.Lock] = {}
        # Active generation per key. Tokens come from a global monotonic
        # counter so removing a connection can never make an old token valid
        # again when that key reconnects.
        self._generations: Dict[str, int] = {}
        self._generation_counter = 0

    async def connect(self, key: str, websocket: WebSocket):
        """Connect new websocket (calls accept)"""
        await websocket.accept()
        return await self._register(key, websocket)

    async def connect_existing(self, key: str, websocket: WebSocket):
        """Re-key an already-accepted websocket to a new key.
           Used when /ws/chat/new transitions to a real trip_id."""
        return await self._register(key, websocket)

    async def _register(self, key: str, websocket: WebSocket) -> int:
        """Register a socket and retire the previous owner of the key."""
        previous = self.active.get(key)
        self._generation_counter += 1
        generation = self._generation_counter
        self.active[key] = websocket
        self._generations[key] = generation
        if key not in self.locks:
            self.locks[key] = asyncio.Lock()
        if previous is not None and previous is not websocket:
            try:
                await previous.close(code=4001, reason="Replaced by a newer connection")
            except Exception:
                logger.debug("[WSSend] Previous socket already closed for key=%s", key)
        logger.info(
            "[WSSend] Registered key=%s generation=%d (active=%d)",
            key, generation, len(self.active),
        )
        return generation

    def get_generation(self, key: str) -> int:
        """Return the current generation for a key (0 if never connected)."""
        return self._generations.get(key, 0)

    def is_stale(self, key: str, generation: int) -> bool:
        """Return True if the caller's generation is not the latest.

        This means the client disconnected and reconnected while a
        background task was still running for this key.
        """
        return generation != self._generations.get(key, 0)

    def disconnect(
        self,
        key: str,
        websocket: WebSocket | None = None,
        generation: int | None = None,
    ) -> bool:
        """Remove a connection only if it still owns the key.

        Route finalizers pass their socket and generation so an old handler
        cannot remove a newer connection that reused the same key.
        """
        current = self.active.get(key)
        current_generation = self._generations.get(key)
        if websocket is not None and current is not websocket:
            return False
        if generation is not None and current_generation != generation:
            return False
        if current is None and current_generation is None:
            return False

        self.active.pop(key, None)
        self.locks.pop(key, None)
        self._generations.pop(key, None)
        logger.info("[WSSend] Disconnected key=%s (active=%d)", key, len(self.active))
        return True

    def get_lock(self, key: str) -> asyncio.Lock:
        """Get or create a lock for the given key"""
        if key not in self.locks:
            self.locks[key] = asyncio.Lock()
        return self.locks[key]

    async def send(self, key: str, data: dict, generation: int | None = None) -> bool:
        """Send a JSON message to the client.

        Returns True on success, False if the WebSocket was missing, the
        send failed, or (when generation is provided) the caller is stale.
        Does NOT auto-disconnect on failure.
        """
        if generation is not None and self.is_stale(key, generation):
            logger.debug(
                "[WSSend] Stale generation for key=%s (gen=%d) — dropping event",
                key, generation,
            )
            return False

        ws = self.active.get(key)
        if not ws:
            logger.warning(
                "[WSSend] No active WebSocket for key=%s — dropping event type=%s "
                "(active keys: %s)",
                key,
                data.get("type") or data.get("event_type", "unknown"),
                list(self.active.keys()),
            )
            return False

        try:
            await ws.send_json(data)
            logger.debug(
                "[WSSend] Sent to key=%s event_type=%s",
                key,
                data.get("type") or data.get("event_type", "unknown"),
            )
            return True
        except Exception as e:
            logger.error(
                "[WSSend] FAILED to send to key=%s event_type=%s: %s",
                key,
                data.get("type") or data.get("event_type", "unknown"),
                e,
            )
            return False


manager = ConnectionManager()
