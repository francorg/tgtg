from unittest.mock import MagicMock

import pytest

from tgtg_scanner.errors import TgtgAPIError
from tgtg_scanner.models.item import Item
from tgtg_scanner.models.reservations import Order, Reservation, Reservations


@pytest.fixture(scope="function")
def reservations():
    mock_client = MagicMock()
    return Reservations(mock_client)


def test_reserve(reservations: Reservations):
    reservations.reserve("123", "Test Item")
    assert len(reservations.reservation_query) == 1


def test_make_orders(reservations: Reservations, tgtg_item: dict):
    callback_mock = MagicMock()
    reservations.reserve("123", "Test Item")
    reservations.make_orders({"123": Item(tgtg_item)}, callback_mock)
    assert len(reservations.active_orders) == 1
    assert len(reservations.reservation_query) == 0
    callback_mock.assert_called_once_with(Reservation("123", 1, "Test Item"))


def test_update_active_orders(reservations: Reservations):
    order = Order("1", "123", 1, "Test Item")
    reservations.client.get_order_status.return_value = {"state": "RESERVED"}  # type: ignore[attr-defined]
    reservations.active_orders = {order.id: order}
    reservations.update_active_orders()
    assert len(reservations.active_orders) == 1
    reservations.client.get_order_status.return_value = {"state": "CANELLED"}  # type: ignore[attr-defined]
    reservations.update_active_orders()
    assert len(reservations.active_orders) == 0


def test_cancel_order(reservations: Reservations):
    order = Order("1", "123", 1, "Test Item")
    reservations.active_orders = {order.id: order}
    reservations.cancel_order(order.id)


def test_cancel_all_orders(reservations: Reservations):
    order1 = Order("1", "123", 1, "Test Item 1")
    order2 = Order("2", "123", 2, "Test Item 2")
    reservations.active_orders = {order1.id: order1, order2.id: order2}
    reservations.cancel_all_orders()


def test_notification_failure_does_not_repeat_order(reservations: Reservations, test_item: Item):
    reservations.client.create_order.return_value = {"id": "order-1"}
    callback = MagicMock(side_effect=RuntimeError("Notifier unavailable"))
    reservations.reserve(test_item.item_id, test_item.display_name)

    reservations.make_orders({test_item.item_id: test_item}, callback)
    reservations.make_orders({test_item.item_id: test_item}, callback)

    reservations.client.create_order.assert_called_once_with(test_item.item_id, 1)
    assert reservations.reservation_query == []
    assert "order-1" in reservations.active_orders


def test_failed_order_stays_queued(reservations: Reservations, test_item: Item):
    reservations.client.create_order.side_effect = RuntimeError("API unavailable")
    callback = MagicMock()
    reservations.reserve(test_item.item_id, test_item.display_name)

    reservations.make_orders({test_item.item_id: test_item}, callback)

    assert len(reservations.reservation_query) == 1
    assert reservations.active_orders == {}
    callback.assert_not_called()


def test_order_without_id_is_not_confirmed(reservations: Reservations, test_item: Item):
    reservations.client.create_order.return_value = {}
    callback = MagicMock()
    reservations.reserve(test_item.item_id, test_item.display_name)

    reservations.make_orders({test_item.item_id: test_item}, callback)

    assert len(reservations.reservation_query) == 1
    assert reservations.active_orders == {}
    callback.assert_not_called()


def test_make_orders_partial_amount_keeps_remainder(reservations: Reservations, tgtg_item: dict):
    tgtg_item["items_available"] = 2
    callback_mock = MagicMock()
    reservations.reserve("123", "Test Item", 5)
    reservations.make_orders({"123": Item(tgtg_item)}, callback_mock)
    reservations.client.create_order.assert_called_once_with("123", 2)  # type: ignore[attr-defined]
    callback_mock.assert_called_once_with(Reservation("123", 2, "Test Item"))
    assert reservations.reservation_query == [Reservation("123", 3, "Test Item")]


def test_make_orders_keeps_ordering_remainder_after_each_expiry(reservations: Reservations, tgtg_item: dict):
    tgtg_item["items_available"] = 2
    reservations.reserve("123", "Test Item", 6)
    ordered = []
    for _ in range(3):  # each scan sees 2 bags again, e.g. after the previous order expired
        reservations.make_orders({"123": Item(tgtg_item)}, lambda res: ordered.append(res.amount))
    assert ordered == [2, 2, 2]
    assert reservations.reservation_query == []


def test_make_orders_does_not_skip_next_reservation(reservations: Reservations, tgtg_item: dict):
    callback_mock = MagicMock()
    reservations.reserve("123", "Test Item")
    reservations.reserve("456", "Other Item")
    item = Item(tgtg_item)
    reservations.make_orders({"123": item, "456": item}, callback_mock)
    assert callback_mock.call_count == 2
    assert reservations.reservation_query == []


def test_make_orders_failure_keeps_amount(reservations: Reservations, tgtg_item: dict):
    reservations.client.create_order.side_effect = Exception("sold out")  # type: ignore[attr-defined]
    callback_mock = MagicMock()
    reservations.reserve("123", "Test Item", 2)
    reservations.make_orders({"123": Item(tgtg_item)}, callback_mock)
    callback_mock.assert_not_called()
    assert reservations.reservation_query == [Reservation("123", 2, "Test Item")]


def test_reserve_same_item_increases_amount(reservations: Reservations):
    reservations.reserve("123", "Test Item")
    reservations.reserve("123", "Test Item", amount=2)
    assert reservations.reservation_query == [Reservation("123", 3, "Test Item")]


def test_make_orders_failed_partial_order_keeps_full_amount(reservations: Reservations, tgtg_item: dict):
    tgtg_item["items_available"] = 1
    reservations.client.create_order.side_effect = Exception("API unavailable")  # type: ignore[attr-defined]
    callback_mock = MagicMock()
    reservations.reserve("123", "Test Item", 3)
    reservations.make_orders({"123": Item(tgtg_item)}, callback_mock)
    reservations.client.create_order.assert_called_once_with("123", 1)  # type: ignore[attr-defined]
    callback_mock.assert_not_called()
    assert reservations.reservation_query == [Reservation("123", 3, "Test Item")]


def test_order_now_max_amount(reservations: Reservations):
    reservations.client.create_order.return_value = {"id": "1"}  # type: ignore[attr-defined]
    order = reservations.order_now("123", "Test Item", 3)
    reservations.client.create_order.assert_called_once_with("123", 3)  # type: ignore[attr-defined]
    assert order == Order("1", "123", 3, "Test Item")
    assert reservations.active_orders == {"1": order}


@pytest.mark.parametrize("state", ["INSUFFICIENT_STOCK", "OVER_USER_WINDOW_LIMIT"])
def test_order_now_lowers_amount_on_failure(reservations: Reservations, state: str):
    rejected = TgtgAPIError(state, b"")
    reservations.client.create_order.side_effect = [rejected, rejected, {"id": "2"}]  # type: ignore[attr-defined]
    order = reservations.order_now("123", "Test Item", 3)
    assert order.amount == 1
    assert [c.args for c in reservations.client.create_order.call_args_list] == [("123", 3), ("123", 2), ("123", 1)]  # type: ignore[attr-defined]


def test_order_now_all_attempts_fail(reservations: Reservations):
    reservations.client.create_order.side_effect = TgtgAPIError("INSUFFICIENT_STOCK", b"")  # type: ignore[attr-defined]
    with pytest.raises(TgtgAPIError, match="INSUFFICIENT_STOCK"):
        reservations.order_now("123", "Test Item", 2)
    assert reservations.client.create_order.call_count == 2  # type: ignore[attr-defined]
    assert reservations.active_orders == {}


@pytest.mark.parametrize(
    "error",
    [
        TgtgAPIError("SOLD_OUT", b""),  # any rejection other than stock or per-customer limit
        TgtgAPIError(400, b""),
        TgtgAPIError(403, b"blocked"),
        TgtgAPIError(429, b""),
        TgtgAPIError(500, b""),
        TgtgAPIError(),
        OSError("timeout"),
    ],
)
def test_order_now_stops_on_errors_a_lower_amount_cannot_fix(reservations: Reservations, error: Exception):
    reservations.client.create_order.side_effect = error  # type: ignore[attr-defined]
    with pytest.raises(type(error)):
        reservations.order_now("123", "Test Item", 10)
    reservations.client.create_order.assert_called_once_with("123", 10)  # type: ignore[attr-defined]
    assert reservations.active_orders == {}


def test_order_now_without_order_id_is_not_confirmed(reservations: Reservations):
    reservations.client.create_order.return_value = {}  # type: ignore[attr-defined]
    with pytest.raises(ValueError, match="order ID"):
        reservations.order_now("123", "Test Item", 2)
    reservations.client.create_order.assert_called_once_with("123", 2)  # type: ignore[attr-defined]
    assert reservations.active_orders == {}


def test_make_orders_lowers_amount_in_same_scan(reservations: Reservations, tgtg_item: dict):
    tgtg_item["items_available"] = 5
    reservations.client.create_order.side_effect = [  # type: ignore[attr-defined]
        TgtgAPIError("INSUFFICIENT_STOCK", b""),
        TgtgAPIError("INSUFFICIENT_STOCK", b""),
        {"id": "1"},
    ]
    callback_mock = MagicMock()
    reservations.reserve("123", "Test Item", 6)
    reservations.make_orders({"123": Item(tgtg_item)}, callback_mock)
    assert [c.args for c in reservations.client.create_order.call_args_list] == [("123", 5), ("123", 4), ("123", 3)]  # type: ignore[attr-defined]
    callback_mock.assert_called_once_with(Reservation("123", 3, "Test Item"))
    assert reservations.active_orders == {"1": Order("1", "123", 3, "Test Item")}
    assert reservations.reservation_query == [Reservation("123", 3, "Test Item")]


def _state(item_id: str, available: int) -> dict:
    item = MagicMock()
    item.items_available = available
    return {item_id: item}


@pytest.fixture
def cycling() -> Reservations:
    client = MagicMock()
    order_ids = iter(f"order-{n}" for n in range(1, 100))
    client.create_order.side_effect = lambda item_id, amount: {"id": next(order_ids)}
    return Reservations(client, cycles=2)


def _orders(reservations: Reservations) -> int:
    return reservations.client.create_order.call_count  # type: ignore[attr-defined]


def _scan(reservations: Reservations, item_id: str, *available: int, callback: MagicMock | None = None) -> None:
    for bags in available:
        reservations.make_orders(_state(item_id, bags), callback or MagicMock())


def test_single_cycle_does_not_renew(reservations: Reservations):
    reservations.client.create_order.return_value = {"id": "order-1"}  # type: ignore[attr-defined]
    reservations.reserve("123", "Test Item", 2)
    reservations.make_orders(_state("123", 5), MagicMock())
    assert reservations.reservation_query == []


def test_single_cycle_keeps_missing_bags_queued(reservations: Reservations):
    reservations.client.create_order.return_value = {"id": "order-1"}  # type: ignore[attr-defined]
    reservations.reserve("123", "Test Item", 3)
    _scan(reservations, "123", 1, 0, 1)
    assert _orders(reservations) == 2
    assert reservations.reservation_query[0].amount == 1


def test_cycles_renew_when_bags_are_released(cycling: Reservations):
    callback = MagicMock()
    cycling.reserve("123", "Test Item", 2)

    _scan(cycling, "123", 5, callback=callback)  # 5 out, reserves 2
    callback.assert_called_once_with(Reservation("123", 2, "Test Item", cycles=2, cycle=1))
    assert cycling.reservation_query[0].waiting

    # Bags still held: the others are not reserved, even if the amount changes
    _scan(cycling, "123", 3, 2, 2, 3)
    assert _orders(cycling) == 1

    # Our 2 bags are released: 3 -> 5, reserved again, then done
    _scan(cycling, "123", 5, callback=callback)
    assert _orders(cycling) == 2
    callback.assert_called_with(Reservation("123", 2, "Test Item", cycles=2, cycle=2))
    assert cycling.reservation_query == []


def test_paid_bags_are_not_renewed(cycling: Reservations):
    cycling.reserve("123", "Test Item", 2)
    _scan(cycling, "123", 2, 0, 0, 0)
    assert _orders(cycling) == 1
    assert cycling.reservation_query[0].waiting


def test_missing_bags_are_only_looked_for_in_their_cycle(cycling: Reservations):
    cycling.reserve("123", "Test Item", 3)
    _scan(cycling, "123", 1)  # only 1 of 3 bags
    assert (cycling.reservation_query[0].amount, cycling.reservation_query[0].cycle) == (2, 1)
    _scan(cycling, "123", 0, 1)  # released: cycle 2 looks for 3 bags again, not 2 + 3
    request = cycling.reservation_query[0]
    assert (request.cycle, request.amount, _orders(cycling)) == (2, 2, 2)
    _scan(cycling, "123", 0, 1)  # released in the last cycle: done, missing bags dropped
    assert cycling.reservation_query == []
    assert _orders(cycling) == 2


def test_belmarket_log_2026_12_19():
    """3 bags x 3 cycles in a store that had only 3 bags; replays the scans of the log."""
    client = MagicMock()
    client.create_order.side_effect = [
        TgtgAPIError("INSUFFICIENT_STOCK", b""),  # 10:19:58 3 available, 3 bags
        {"id": "o1"},  # 2 bags
        TgtgAPIError("INSUFFICIENT_STOCK", b""),  # 10:24:35 2 released, 2 bags
        {"id": "o2"},  # 1 bag
        TgtgAPIError("SOLD_OUT", b""),  # 10:25:37 1 shown, sold out
        {"id": "o3"},  # 10:29:04 1 released, 1 bag
    ]
    reservations = Reservations(client)
    reservations.reserve("531590", "Belmarket", 3, cycles=3)
    callback = MagicMock()
    _scan(reservations, "531590", 3, 0, 0, 0, 2, 1, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, callback=callback)
    assert [c.args[0].cycle for c in callback.call_args_list] == [1, 2, 3]
    assert [c.args[0].amount for c in callback.call_args_list] == [2, 1, 1]
    assert client.create_order.call_count == 6
    assert reservations.reservation_query == []


def test_belmarket_log_2026_12_21():
    """TGTG still listed the 3 reserved bags one scan later; that must not count as a release."""
    client = MagicMock()
    client.create_order.side_effect = [
        {"id": "o1"},  # 10:06:31 3 available, 3 bags
        {"id": "o2"},  # 10:10:55 3 released, 3 bags
        TgtgAPIError("INSUFFICIENT_STOCK", b""),  # 10:15:41 3 released, 3 bags
        TgtgAPIError("INSUFFICIENT_STOCK", b""),  # 2 bags
        {"id": "o3"},  # 1 bag
    ]
    reservations = Reservations(client)
    reservations.reserve("531590", "Belmarket", 3, cycles=3)
    callback = MagicMock()
    _scan(reservations, "531590", 3, 3, 0, 0, 3, 0, 0, 0, 3, 0, 0, 0, 1, callback=callback)
    assert [c.args[0].cycle for c in callback.call_args_list] == [1, 2, 3]
    assert [c.args[0].amount for c in callback.call_args_list] == [3, 3, 1]
    assert client.create_order.call_count == 5
    assert reservations.reservation_query == []


def test_belmarket_log_2026_12_22(caplog: pytest.LogCaptureFixture):
    """All bags ordered in every cycle: done is logged with the last order."""
    client = MagicMock()
    client.create_order.side_effect = [{"id": "o1"}, {"id": "o2"}, {"id": "o3"}]
    reservations = Reservations(client)
    reservations.reserve("531590", "Belmarket", 3, cycles=3)
    with caplog.at_level("INFO"):
        _scan(reservations, "531590", 3, 0, 0, 3, 0, 0, 3, 0, 0, 3)
    assert client.create_order.call_count == 3
    assert reservations.reservation_query == []
    assert caplog.text.count("Belmarket reserved 3 times, done") == 1


def test_bags_ordered_in_a_scan_are_deducted(cycling: Reservations):
    cycling.reserve("123", "Test Item", 2, cycles=1)
    cycling.reserve("123", "Test Item", 1, cycles=2)
    _scan(cycling, "123", 2)
    assert _orders(cycling) == 1


def test_sold_out_stops_other_orders_in_the_scan(cycling: Reservations):
    cycling.client.create_order.side_effect = TgtgAPIError("SOLD_OUT", b"")  # type: ignore[attr-defined]
    cycling.reserve("123", "Test Item", 2, cycles=1)
    cycling.reserve("123", "Test Item", 1, cycles=2)
    _scan(cycling, "123", 3)
    assert _orders(cycling) == 1


def test_cycles_override_per_reservation(cycling: Reservations):
    cycling.reserve("123", "Test Item", 1, cycles=3)
    _scan(cycling, "123", 1, 0, 1, 0, 1)
    assert _orders(cycling) == 3
    assert cycling.reservation_query == []


def test_order_now_queues_renewal_with_default_cycles(cycling: Reservations):
    order = cycling.order_now("123", "Test Item", 2)
    assert (order.cycle, order.cycles) == (1, 2)
    request = cycling.reservation_query[0]
    assert (request.target, request.cycle, request.waiting, request.held) == (2, 1, True, [(order.id, 2)])
    _scan(cycling, "123", 0, 2)
    assert _orders(cycling) == 2
    assert cycling.reservation_query == []


def test_order_now_single_cycle_queues_nothing(reservations: Reservations):
    reservations.client.create_order.return_value = {"id": "order-1"}  # type: ignore[attr-defined]
    reservations.order_now("123", "Test Item", 1)
    assert reservations.reservation_query == []


def test_cancel_order_stops_its_cycles(cycling: Reservations):
    order = cycling.order_now("123", "Test Item", 1)
    cycling.reserve("456", "Other Item")
    cycling.cancel_order(order.id)
    assert [r.item_id for r in cycling.reservation_query] == ["456"]


def test_reserve_does_not_merge_into_request_holding_bags(cycling: Reservations):
    cycling.order_now("123", "Test Item", 1)
    cycling.reserve("123", "Test Item")
    assert [(r.target, r.waiting) for r in cycling.reservation_query] == [(1, True), (1, False)]
