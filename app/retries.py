def longest_delay(retry_number: int, base: float, cap: float) -> float:
    """The longest wait before retry 1, 2, 3...: it doubles each time, up to the cap."""
    return min(cap, base * 2 ** (retry_number - 1))


def backoff_delay(retry_number: int, base: float, cap: float, random_value: float) -> float:
    """How long to wait before a retry. random_value is between 0 and 1.

    A fully random wait, anywhere from 0 up to the exponential cap, so that many callers
    that failed at once do not all retry at the same instant.
    """
    return random_value * longest_delay(retry_number, base, cap)


def longest_total_delay(max_attempts: int, base: float, cap: float) -> float:
    return sum(longest_delay(retry_number, base, cap) for retry_number in range(1, max_attempts))
