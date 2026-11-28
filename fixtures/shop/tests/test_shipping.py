import pytest

from shop.cart import order_total
from shop.shipping import delivery_charge


@pytest.mark.parametrize(
    ("subtotal", "expected"),
    [(0, 499), (4999, 499), (5000, 0), (5001, 0)],
)
def test_delivery_charge(subtotal: int, expected: int) -> None:
    assert delivery_charge(subtotal) == expected


def test_negative_subtotal_is_rejected() -> None:
    with pytest.raises(ValueError):
        delivery_charge(-1)


def test_order_total_at_threshold() -> None:
    assert order_total([2500, 2500]) == 5000
