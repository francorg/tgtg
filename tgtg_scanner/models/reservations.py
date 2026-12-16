import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from tgtg_scanner.errors import TgtgAPIError
from tgtg_scanner.models.item import Item
from tgtg_scanner.tgtg_client import TgtgClient

log = logging.getLogger("tgtg")

# Order rejections where ordering fewer bags can succeed: part of the stock is already
# sold, or the store limits the bags per customer.
_STEP_DOWN_STATES = {"INSUFFICIENT_STOCK", "OVER_USER_WINDOW_LIMIT"}


@dataclass
class Order:
    id: str
    item_id: str
    amount: int
    display_name: str
    cycle: int = 1
    cycles: int = 1


@dataclass
class Reservation:
    """Bags to order as soon as they are available.

    With cycles > 1 the bags are reserved again after TGTG releases an unpaid
    reservation, until the reservation has been made `cycles` times. `cycle` is the
    number of the next reservation (1 = first). A renewal waits in the queue until
    the available bags go up by at least `amount` from one scan to the next, i.e.
    until the previous reservation has been released. `last_seen` holds the bags
    available at the last scan while waiting.
    """

    item_id: str
    amount: int
    display_name: str
    cycles: int = 1
    cycle: int = 1
    waiting: bool = field(default=False, compare=False)
    last_seen: int | None = field(default=None, compare=False)
    order_id: str | None = field(default=None, compare=False)


@dataclass
class OrderRequest:
    """Request to order an item immediately, up to the given amount."""

    item_id: str
    display_name: str
    max_amount: int


@dataclass
class StartupReservations:
    """Reservations created from the config on startup, announced in one message."""

    reservations: list[Reservation]


class Reservations:
    def __init__(self, client: TgtgClient, cycles: int = 1) -> None:
        """
        Args:
            client (TgtgClient): TGTG API client
            cycles (int): How many times bags are reserved by default (1 = no renewal)
        """
        self.client = client
        self.cycles = max(cycles, 1)
        # The Telegram bot changes the queue from its own thread
        self._lock = threading.RLock()
        self.reservation_query: list[Reservation] = []
        self.active_orders: dict[str, Order] = {}

    def reserve(self, item_id: str, display_name: str, amount: int = 1, cycles: int | None = None) -> None:
        """Create a new reservation or increase the amount in the existing reservation

        Args:
            item_id (str): Item ID
            display_name (str): Item display name
            amount (int, optional): Amount. Defaults to 1.
            cycles (int, optional): How many times to reserve the bags. Defaults to the configured cycles.

        """
        cycles = self.cycles if cycles is None else max(cycles, 1)
        with self._lock:
            for reservation in self.reservation_query:
                if (
                    reservation.item_id == item_id
                    and reservation.cycles == cycles
                    and reservation.cycle == 1
                    and not reservation.waiting
                ):
                    reservation.amount += amount
                    break
            else:
                self.reservation_query.append(Reservation(item_id, amount, display_name, cycles))

    def make_orders(self, state: dict[str, Item], callback: Callable[[Reservation], None]) -> None:
        """Create orders for reservations.

        Orders as many bags as possible right away: if the full amount fails
        (e.g. stock already partly sold or a per-order limit), retries with
        one bag less instead of waiting for the next scan.
        Renewals wait until the previous reservation has been released.

        Args:
            state (Dict[str, Item]): Current item state
            callback (Callable[[Reservation], None]): Callback for each order

        """
        with self._lock:
            pending = list(self.reservation_query)
        done: list[Reservation] = []
        for reservation in pending:
            item = state.get(reservation.item_id)
            if not item:
                continue
            if reservation.waiting and not self._released(reservation, item.items_available):
                continue
            if item.items_available <= 0:
                continue
            try:
                order = self.order_now(
                    reservation.item_id,
                    reservation.display_name,
                    min(reservation.amount, item.items_available),
                    cycles=reservation.cycles,
                    cycle=reservation.cycle,
                )
            except Exception as exc:
                log.warning("Order failed: %s", exc)
                continue
            ordered = replace(reservation, amount=order.amount, order_id=order.id)
            reservation.amount -= ordered.amount
            if reservation.amount <= 0:
                done.append(reservation)
            # Notification failures must never cause a successful order to be retried.
            try:
                callback(ordered)
            except Exception as exc:
                log.warning("Reservation notification failed: %s", exc)
        with self._lock:
            self.reservation_query = [r for r in self.reservation_query if not any(r is d for d in done)]

    def order_now(
        self,
        item_id: str,
        display_name: str,
        max_amount: int,
        cycles: int | None = None,
        cycle: int = 1,
    ) -> Order:
        """Order an item immediately, as many bags as possible.

        Starts with max_amount and lowers it by one when the order is rejected
        because of the stock or the per-customer limit. Stops at once on any other
        error (e.g. sold out, blocked or rate limited), so it doesn't send one
        request per bag when fewer bags can't help.
        If cycles are left, queues a renewal of the ordered bags that waits for their release.

        Args:
            item_id (str): Item ID
            display_name (str): Item display name
            max_amount (int): Highest amount to try
            cycles (int, optional): How many times to reserve the bags. Defaults to the configured cycles.
            cycle (int, optional): Number of this reservation. Defaults to 1.

        Raises:
            Exception: the error of the last attempt if no amount could be ordered,
                or the first error that a lower amount can't fix

        Returns:
            Order: the created order, with the amount actually ordered

        """
        cycles = self.cycles if cycles is None else max(cycles, 1)
        last_exc: Exception | None = None
        for amount in range(max(max_amount, 1), 0, -1):
            try:
                order = self._create_order(Reservation(item_id, amount, display_name))
            except TgtgAPIError as exc:
                if not _fewer_bags_may_help(exc):
                    raise
                log.debug("Order of %s x %s failed: %s", amount, display_name, exc)
                last_exc = exc
                continue
            order.cycle, order.cycles = cycle, cycles
            if cycle < cycles:
                self._queue_renewal(Reservation(item_id, order.amount, display_name, cycles, cycle + 1), order.id)
            return order
        raise last_exc or RuntimeError(f"Could not order {display_name}")

    def update_active_orders(self) -> None:
        """Remove orders that are not active anymore."""
        for order_id in list(self.active_orders):
            res = self.client.get_order_status(order_id)
            if res.get("state") != "RESERVED":
                del self.active_orders[order_id]

    def cancel_order(self, order_id: str) -> None:
        """Cancel an order and its pending renewal."""
        self.client.abort_order(order_id)
        with self._lock:
            self.reservation_query = [r for r in self.reservation_query if r.order_id != order_id]

    def cancel_all_reservations(self) -> None:
        """Cancel all active reservations"""
        with self._lock:
            self.reservation_query.clear()

    def cancel_all_orders(self) -> None:
        """Cancel all active orders."""
        for order_id in list(self.active_orders):
            self.cancel_order(order_id)

    @staticmethod
    def _released(renewal: Reservation, available: int) -> bool:
        """Whether the bags of the previous reservation are available again.

        True when the available bags went up by at least the reserved amount since the
        last scan. Otherwise remembers the current amount for the next scan.
        """
        if renewal.last_seen is not None and available - renewal.last_seen >= renewal.amount:
            log.info(
                "%s x %s released, reserving again (cycle %s/%s)",
                renewal.amount,
                renewal.display_name,
                renewal.cycle,
                renewal.cycles,
            )
            renewal.waiting = False
            renewal.last_seen = None
            return True
        renewal.last_seen = available
        return False

    def _queue_renewal(self, renewal: Reservation, order_id: str) -> None:
        renewal.waiting = True
        renewal.order_id = order_id
        with self._lock:
            self.reservation_query.append(renewal)
        log.info(
            "%s x %s will be reserved again when released (cycle %s/%s)",
            renewal.amount,
            renewal.display_name,
            renewal.cycle,
            renewal.cycles,
        )

    def _create_order(self, reservation: Reservation) -> Order:
        res = self.client.create_order(reservation.item_id, reservation.amount)
        order_id = res.get("id")
        if not order_id:
            raise ValueError("Order response did not contain an order ID")
        order = Order(
            order_id,
            reservation.item_id,
            reservation.amount,
            reservation.display_name,
        )
        self.active_orders[order_id] = order
        return order


def _fewer_bags_may_help(exc: TgtgAPIError) -> bool:
    """Whether ordering fewer bags might succeed after this error.

    The tgtg client raises TgtgAPIError(state, content) when the API rejects the
    order and TgtgAPIError(status_code, content) for HTTP errors.
    """
    return bool(exc.args) and exc.args[0] in _STEP_DOWN_STATES
