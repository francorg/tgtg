import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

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

    `amount` is the number of bags still to order. With cycles > 1 the request
    reserves `target` bags, waits until TGTG releases the first bags it reserved
    (the available bags go up by at least that amount from one scan to the next),
    and then tries to reserve `target` bags again, until `cycles` reservations have
    been made. Bags that could not be ordered in a cycle are only looked for during
    that cycle. `cycle` is the current cycle (1 = first), `held` the orders made in
    it as (order id, amount) and `last_seen` the bags available at the last scan
    (None until the first scan after the cycle's first order).
    """

    item_id: str
    amount: int
    display_name: str
    cycles: int = 1
    cycle: int = 1
    target: int = field(default=0, compare=False)
    held: list[tuple[str, int]] = field(default_factory=list, compare=False)
    last_seen: int | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if not self.target:
            self.target = self.amount

    @property
    def waiting(self) -> bool:
        """Whether all bags of the current cycle are ordered and the request waits for their release."""
        return bool(self.held) and self.amount <= 0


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
                    and not reservation.held
                ):
                    reservation.amount += amount
                    reservation.target += amount
                    break
            else:
                self.reservation_query.append(Reservation(item_id, amount, display_name, cycles))

    def make_orders(self, state: dict[str, Item], callback: Callable[[Reservation], None]) -> None:
        """Create orders for reservations.

        Orders as many bags as possible right away: if the full amount fails
        (e.g. stock already partly sold or a per-order limit), retries with
        one bag less instead of waiting for the next scan. Bags ordered in this
        scan are deducted from the available bags for the next reservation of
        the same item, so no order is sent that can't succeed.
        With cycles > 1 a new cycle starts when the bags of the current one are released.

        Args:
            state (Dict[str, Item]): Current item state
            callback (Callable[[Reservation], None]): Callback for each order

        """
        with self._lock:
            pending = list(self.reservation_query)
        available: dict[str, int] = {}
        done: list[Reservation] = []
        for reservation in pending:
            item = state.get(reservation.item_id)
            if not item:
                continue
            if reservation.cycles > 1 and reservation.held and self._released(reservation, item.items_available):
                if reservation.cycle >= reservation.cycles:
                    log.info("%s reserved %s times, done", reservation.display_name, reservation.cycles)
                    done.append(reservation)
                    continue
                reservation.cycle += 1
                reservation.amount = reservation.target
                reservation.held = []
                log.info(
                    "%s x %s released, reserving again (cycle %s/%s)",
                    reservation.target,
                    reservation.display_name,
                    reservation.cycle,
                    reservation.cycles,
                )
            bags = available.get(reservation.item_id, item.items_available)
            if reservation.amount <= 0 or bags <= 0:
                continue
            try:
                order = self._order_up_to(reservation.item_id, reservation.display_name, min(reservation.amount, bags))
            except Exception as exc:
                if isinstance(exc, TgtgAPIError) and exc.args and exc.args[0] == "SOLD_OUT":
                    available[reservation.item_id] = 0
                log.warning("Order failed: %s", exc)
                continue
            available[reservation.item_id] = bags - order.amount
            order.cycle, order.cycles = reservation.cycle, reservation.cycles
            first_of_cycle = not reservation.held
            reservation.held.append((order.id, order.amount))
            reservation.amount -= order.amount
            if first_of_cycle:
                # TGTG may still list the ordered bags for a while, so the next scan
                # becomes the reference for the release instead of a computed value.
                reservation.last_seen = None
            if reservation.amount <= 0 and reservation.cycle >= reservation.cycles:
                if reservation.cycles > 1:
                    log.info("%s reserved %s times, done", reservation.display_name, reservation.cycles)
                done.append(reservation)
            elif first_of_cycle and reservation.cycle < reservation.cycles:
                self._log_renewal(reservation)
            # Notification failures must never cause a successful order to be retried.
            try:
                callback(
                    Reservation(
                        reservation.item_id,
                        order.amount,
                        reservation.display_name,
                        reservation.cycles,
                        reservation.cycle,
                    )
                )
            except Exception as exc:
                log.warning("Reservation notification failed: %s", exc)
        with self._lock:
            self.reservation_query = [r for r in self.reservation_query if not any(r is d for d in done)]

    def order_now(self, item_id: str, display_name: str, max_amount: int, cycles: int | None = None) -> Order:
        """Order an item immediately, as many bags as possible.

        Starts with max_amount and lowers it by one when the order is rejected
        because of the stock or the per-customer limit. Stops at once on any other
        error (e.g. sold out, blocked or rate limited), so it doesn't send one
        request per bag when fewer bags can't help.
        With cycles > 1 the ordered bags are queued to be reserved again after their release.

        Args:
            item_id (str): Item ID
            display_name (str): Item display name
            max_amount (int): Highest amount to try
            cycles (int, optional): How many times to reserve the bags. Defaults to the configured cycles.

        Raises:
            Exception: the error of the last attempt if no amount could be ordered,
                or the first error that a lower amount can't fix

        Returns:
            Order: the created order, with the amount actually ordered

        """
        cycles = self.cycles if cycles is None else max(cycles, 1)
        order = self._order_up_to(item_id, display_name, max_amount)
        order.cycles = cycles
        if cycles > 1:
            reservation = Reservation(item_id, 0, display_name, cycles, target=order.amount)
            reservation.held.append((order.id, order.amount))
            with self._lock:
                self.reservation_query.append(reservation)
            self._log_renewal(reservation)
        return order

    def update_active_orders(self) -> None:
        """Remove orders that are not active anymore."""
        for order_id in list(self.active_orders):
            res = self.client.get_order_status(order_id)
            if res.get("state") != "RESERVED":
                del self.active_orders[order_id]

    def cancel_order(self, order_id: str) -> None:
        """Cancel an order and stop reserving its bags again."""
        self.client.abort_order(order_id)
        with self._lock:
            self.reservation_query = [r for r in self.reservation_query if all(held_id != order_id for held_id, _ in r.held)]

    def cancel_all_reservations(self) -> None:
        """Cancel all active reservations"""
        with self._lock:
            self.reservation_query.clear()

    def cancel_all_orders(self) -> None:
        """Cancel all active orders."""
        for order_id in list(self.active_orders):
            self.cancel_order(order_id)

    def _order_up_to(self, item_id: str, display_name: str, max_amount: int) -> Order:
        """Order max_amount bags, or one less after each rejection a lower amount can fix."""
        last_exc: Exception | None = None
        for amount in range(max(max_amount, 1), 0, -1):
            try:
                return self._create_order(Reservation(item_id, amount, display_name))
            except TgtgAPIError as exc:
                if not _fewer_bags_may_help(exc):
                    raise
                log.debug("Order of %s x %s failed: %s", amount, display_name, exc)
                last_exc = exc
        raise last_exc or RuntimeError(f"Could not order {display_name}")

    @staticmethod
    def _released(reservation: Reservation, available: int) -> bool:
        """Whether the first bags reserved in the current cycle are available again.

        True when the available bags went up by at least their amount since the last
        scan. Otherwise remembers the current amount for the next scan.
        """
        first_amount = reservation.held[0][1]
        if reservation.last_seen is not None and available - reservation.last_seen >= first_amount:
            reservation.last_seen = None
            return True
        reservation.last_seen = available
        return False

    @staticmethod
    def _log_renewal(reservation: Reservation) -> None:
        log.info(
            "%s x %s will be reserved again when released (cycle %s/%s)",
            reservation.target,
            reservation.display_name,
            reservation.cycle + 1,
            reservation.cycles,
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
