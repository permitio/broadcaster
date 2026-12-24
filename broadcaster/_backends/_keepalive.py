import socket


def tcp_keepalive_options(idle: int, interval: int, count: int) -> dict[int, int]:
    """Return the TCP socket options that set the keepalive timers.

    A subscriber connection sends nothing while it waits. When its peer disappears without
    closing the socket, only keepalive probes tell the kernel that the connection is dead.

    Args:
        idle: Seconds without traffic before the first probe.
        interval: Seconds between probes.
        count: Unanswered probes after which the connection is dead.

    Returns:
        The value of each option, by its number. Options this platform lacks are left out.
    """
    timers = {
        # macOS names the idle timer TCP_KEEPALIVE.
        "TCP_KEEPIDLE" if hasattr(socket, "TCP_KEEPIDLE") else "TCP_KEEPALIVE": idle,
        "TCP_KEEPINTVL": interval,
        "TCP_KEEPCNT": count,
    }
    return {getattr(socket, name): value for name, value in timers.items() if hasattr(socket, name)}
