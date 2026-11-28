from .shipping import delivery_charge


def order_total(item_prices_pence: list[int]) -> int:
    """Return the order total in pence, including delivery."""
    subtotal = sum(item_prices_pence)
    return subtotal + delivery_charge(subtotal)
