"""Bounded, process-local sliding windows for the public Manual API."""

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from ipaddress import ip_address, ip_network
from math import ceil


class PublicFailure(Exception):
    """Only fixed application codes and numeric retry delays cross the HTTP boundary."""

    def __init__(self, status: int, code: str, retry_after: int | None = None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after


MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)


@dataclass
class Window:
    limit: int
    duration: timedelta = MINUTE
    events: deque[datetime] = field(default_factory=deque)

    def delay(self, now: datetime) -> int:
        while self.events and self.events[0] + self.duration <= now:
            self.events.popleft()
        if len(self.events) < self.limit:
            return 0
        return max(1, ceil((self.events[0] + self.duration - now).total_seconds()))


def charge(now: datetime, *windows: Window) -> None:
    """Check all applicable windows before recording a single request in each."""
    delay = max(window.delay(now) for window in windows)
    if delay:
        raise PublicFailure(429, "rate_limited", delay)
    for window in windows:
        window.events.append(now)


def network_bucket(peer: str) -> str:
    """Use the trusted ASGI peer, grouping IPv6 privacy addresses by /64."""
    try:
        address = ip_address(peer)
    except ValueError:
        raise PublicFailure(400, "invalid_source") from None
    if address.version == 4:
        return str(address)
    if address.ipv4_mapped:
        return str(address.ipv4_mapped)
    return str(ip_network((address, 64), strict=False))


class CreationLimits:
    """Protected by the registry lock. Never evict a still-live budget."""

    def __init__(self):
        self.buckets: dict[str, tuple[Window, Window]] = {}

    def prune(self, now: datetime) -> None:
        for peer, (_, hourly) in list(self.buckets.items()):
            hourly.delay(now)
            if not hourly.events:
                del self.buckets[peer]

    def admit(self, peer: str, now: datetime) -> None:
        bucket = network_bucket(peer)
        if bucket not in self.buckets:
            if len(self.buckets) >= 4096:
                self.prune(now)
                if len(self.buckets) >= 4096:
                    raise PublicFailure(429, "network_capacity", 60)
            self.buckets[bucket] = (Window(5), Window(30, HOUR))
        charge(now, *self.buckets[bucket])
