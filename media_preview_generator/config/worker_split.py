"""Sharing a worker count out over several GPUs."""


def split_workers(total: int, devices: int) -> list[int]:
    """Share ``total`` workers over ``devices`` as evenly as possible, the first devices taking the remainder.

    Args:
        total: The workers to share out; a negative total counts as 0.
        devices: How many devices share them.

    Returns:
        One count per device; empty when there are no devices.
    """
    if devices <= 0:
        return []
    each, spare = divmod(max(total, 0), devices)
    return [each + 1 if index < spare else each for index in range(devices)]
