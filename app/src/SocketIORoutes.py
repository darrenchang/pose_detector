from threading import Lock

from flask import Flask, request
from flask_socketio import emit, join_room, leave_room

from pose.SocketIO import SocketIO, viewers_key
from pose.Logger import Logger

logger = Logger(__file__).get_logger()


class SocketIORoutes(SocketIO):
    def __init__(
        self,
        redis_url: str,
        app: Flask = None,
        channel: str = "general",
        redis=None,
    ):
        super().__init__(redis_url, app, channel)
        # Who is currently watching each room: {room: {sid, ...}}. A client is
        # a viewer from "subscribe" until "unsubscribe" or disconnect (the web
        # UI unsubscribes while its tab is hidden). The per-room count is
        # mirrored to Redis so the pose service can skip inference while
        # nobody is watching.
        # NOTE: the count is per process, which is right for the single
        # gunicorn worker this app runs with.
        self.redis = redis
        self._viewers: dict[str, set[str]] = {}
        self._viewers_lock = Lock()
        if self.redis is not None:
            # Drop counts left behind by a previous run
            self.redis.delete(viewers_key(self.channel))
        self.register_socketio_events("/api/model/get_landmarks")

    def _publish_viewers(self, room: str, count: int):
        """Mirror a room's viewer count to Redis (caller holds the lock)."""
        logger.info(f"[Channel: {self.channel}] Room {room}: {count} viewer(s)")
        if self.redis is None:
            return
        try:
            self.redis.hset(viewers_key(self.channel), room, count)
        except Exception as e:
            logger.warning(f"Could not publish viewer count for {room}: {e}")

    def add_viewer(self, room: str, sid: str):
        with self._viewers_lock:
            sids = self._viewers.setdefault(room, set())
            if sid not in sids:
                sids.add(sid)
                self._publish_viewers(room, len(sids))

    def remove_viewer(self, sid: str, room: str = None):
        """Remove ``sid`` from ``room``, or from every room if none is given."""
        with self._viewers_lock:
            rooms = [room] if room is not None else list(self._viewers)
            for r in rooms:
                sids = self._viewers.get(r)
                if sids and sid in sids:
                    sids.discard(sid)
                    self._publish_viewers(r, len(sids))

    def register_socketio_events(self, namespace: str):

        @self.socketio.on("connect", namespace=namespace)
        def handle_connect_landmarks():
            sid = request.sid
            logger.debug(f"[Channel: {self.channel}] Client connected to landmarks {sid}")
            emit("response", {"message": "Connected to the server!"})

        @self.socketio.on("disconnect", namespace=namespace)
        def handle_disconnect_landmarks():
            sid = request.sid
            logger.debug(f"[Channel: {self.channel}] Client disconnected from landmarks {sid}")
            self.remove_viewer(sid)

        @self.socketio.on("subscribe", namespace=namespace)
        def handle_subscribe(data):
            sid = request.sid
            uuid = data.get("cam_id")
            if uuid:
                logger.debug(f"Client {sid} subscribing to room {uuid}...")
                join_room(uuid, sid=sid)
                self.add_viewer(uuid, sid)
                emit("subscribe", {"message": f"Subscribed to {uuid}"}, room=sid)

        @self.socketio.on("unsubscribe", namespace=namespace)
        def handle_unsubscribe(data):
            sid = request.sid
            uuid = data.get("cam_id")
            if uuid:
                logger.debug(f"Client {sid} unsubscribing from room {uuid}...")
                leave_room(uuid, sid=sid)
                self.remove_viewer(sid, uuid)
                emit("unsubscribe", {"message": f"Unsubscribed from {uuid}"}, room=sid)

        # @self.socketio.on("message")
        # def handle_message(message):
        #     send(message)

    def get_socketio(self):
        return self.socketio
