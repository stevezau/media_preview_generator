"""The value a fake ``generate_images`` returns, in the real function's shape."""


def generate_images_result(count: int, *, error: str | None = None) -> tuple[bool, int, bool, float, str, str | None]:
    """Build ``(success, image count, used GPU, seconds, speed, error summary)`` for a CPU run."""
    return (True, count, False, 1.0, "30.0x", error)
