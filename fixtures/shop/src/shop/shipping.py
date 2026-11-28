FREE_DELIVERY_THRESHOLD_PENCE = 5000
STANDARD_DELIVERY_PENCE = 499


def delivery_charge(subtotal_pence: int) -> int:
    """Return the delivery charge in pence for an order subtotal."""
    if subtotal_pence < 0:
        raise ValueError("subtotal must be nonnegative")
    if subtotal_pence > FREE_DELIVERY_THRESHOLD_PENCE:
        return 0
    return STANDARD_DELIVERY_PENCE
