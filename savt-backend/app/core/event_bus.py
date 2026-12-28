import asyncio
import logging

_log = logging.getLogger(__name__)


class EventBus:
    """In-memory pub/sub для SSE-стримов чата.

    Работает только в рамках одного процесса — этого достаточно, т.к. api
    запускается одним воркером uvicorn (см. Dockerfile, без --workers).
    Если когда-нибудь понадобится несколько воркеров/инстансов api,
    придётся переехать на Redis pub/sub — до тех пор это ненужное усложнение.
    """

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue]] = {}
        # Сколько активных подписок держит конкретный user_id в канале (например,
        # два устройства/вкладки в одном чате). Используется для presence: не слать
        # FCM-пуш по чату, в котором получатель прямо сейчас подключён к потоку.
        self._channel_users: dict[str, dict[int, int]] = {}
        self._queue_user: dict[asyncio.Queue, int] = {}
        self._lock = asyncio.Lock()

    async def subscribe(self, channel: str, *, user_id: int | None = None) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        async with self._lock:
            self._subscribers.setdefault(channel, set()).add(queue)
            if user_id is not None:
                self._queue_user[queue] = user_id
                users = self._channel_users.setdefault(channel, {})
                users[user_id] = users.get(user_id, 0) + 1
            count = len(self._subscribers[channel])
        _log.info("event_bus: подписка на канал %s, теперь подписчиков=%d", channel, count)
        return queue

    async def unsubscribe(self, channel: str, queue: asyncio.Queue) -> None:
        async with self._lock:
            subs = self._subscribers.get(channel)
            if subs is not None:
                subs.discard(queue)
                if not subs:
                    self._subscribers.pop(channel, None)
            user_id = self._queue_user.pop(queue, None)
            if user_id is not None:
                users = self._channel_users.get(channel)
                if users is not None:
                    left = users.get(user_id, 0) - 1
                    if left <= 0:
                        users.pop(user_id, None)
                    else:
                        users[user_id] = left
                    if not users:
                        self._channel_users.pop(channel, None)
        _log.info("event_bus: отписка от канала %s", channel)

    def is_user_subscribed(self, channel: str, user_id: int) -> bool:
        """True, если у пользователя сейчас открыт хотя бы один поток на этот канал."""
        return self._channel_users.get(channel, {}).get(user_id, 0) > 0

    async def publish(self, channel: str, event: dict) -> None:
        async with self._lock:
            subs = list(self._subscribers.get(channel, ()))
        _log.info("event_bus: публикация %s в канал %s, подписчиков=%d", event.get("type"), channel, len(subs))
        for queue in subs:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # Медленный подписчик — теряем одно событие, а не копим
                # бэклог и не блокируем публикацию для остальных.
                _log.warning("event_bus: очередь канала %s переполнена, событие %s потеряно", channel, event.get("type"))


event_bus = EventBus()
