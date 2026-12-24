import sys
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

if sys.version_info >= (3, 12):
    from typing import override
else:
    from typing_extensions import override

if TYPE_CHECKING:
    from collections.abc import Sequence

    from broadcaster._base import Event


__all__ = ["BroadcastBackend", "override"]


class BroadcastBackend(ABC):
    """A transport carrying events for the channels of a Broadcast instance."""

    @abstractmethod
    async def connect(self) -> None:
        """Open the broker connection."""

    @abstractmethod
    async def disconnect(self) -> None:
        """Close the broker connection. Also called after connect() failed."""

    @abstractmethod
    async def subscribe(self, channel: str, /) -> None:
        """Start receiving messages on a channel."""

    @abstractmethod
    async def unsubscribe(self, channel: str, /) -> None:
        """Stop receiving messages on a channel.

        Also called after a subscribe() that failed or was cancelled.
        """

    @abstractmethod
    async def publish(self, channel: str, message: str) -> None:
        """Send a message to the channel."""

    async def publish_some(self, channel: str, messages: "Sequence[str]") -> int:
        """Send the first of the messages, in their order, and return how many were sent.

        A backend overrides this when its broker takes several messages in one round trip.
        It gets 2 to 1,000 messages that can be encoded, of 1 MiB at most in all. It returns
        at least 1, and raises only when no message is known to be sent.
        """
        await self.publish(channel, messages[0])
        return 1

    @abstractmethod
    async def next_published(self) -> "Event | None":
        """Wait for the next event of any subscribed channel.

        None says that the connection is closed; an error, that the backend failed. Both
        end every subscriber.
        """
