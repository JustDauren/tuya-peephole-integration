"""Async MQTT client for the Tuya Peephole Camera integration.

Uses paho-mqtt 2.1 with the AsyncioHelper pattern (socket callbacks)
to integrate MQTT I/O into the Home Assistant asyncio event loop
without background threads.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
from collections.abc import Callable
from typing import Any

import paho.mqtt.client as mqtt
from homeassistant.core import HomeAssistant
from homeassistant.util.ssl import client_context

from .const import MQTT_CONNECT_TIMEOUT, MQTT_KEEPALIVE
from .exceptions import TuyaApiError
from .models import TuyaMQTTMessage

_LOGGER = logging.getLogger(__name__)

# A certificate that does not verify is reported once per outage: setup and
# the reconnect loop both try again, and the loop's failures are otherwise
# logged only at debug level. A handshake that passes ends the outage.
_CERTIFICATE_REPORTED: set[str] = set()


class TuyaMQTTClient:
    """Async MQTT client using the AsyncioHelper pattern.

    Integrates paho-mqtt into the asyncio event loop via socket callbacks
    (add_reader/add_writer), avoiding background threads. Uses paho-mqtt
    CallbackAPIVersion.VERSION2 for modern callback signatures.

    The client connects to Tuya's MQTT broker over TLS and verifies the
    broker's certificate and name. verify_tls=False, for a broker with a
    self-signed certificate, is the owner's explicit choice and never a
    fallback. Automatic reconnection is handled by paho's built-in
    reconnect_delay_set with exponential backoff.
    """

    def __init__(self, hass: HomeAssistant, verify_tls: bool = True) -> None:
        """Initialize the MQTT client.

        Args:
            hass: Home Assistant instance for event loop access.
            verify_tls: Verify the broker's certificate and name. False only
                by the owner's choice, for a broker with a self-signed one.
        """
        self._hass = hass
        self._verify_tls = verify_tls
        self._loop = hass.loop
        self._client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=None,
            protocol=mqtt.MQTTv311,
        )
        self._connected = asyncio.Event()
        self._misc_task: asyncio.Task[None] | None = None

        # User-provided callbacks
        self._message_callback: Callable[[TuyaMQTTMessage], None] | None = None
        self._on_connected_callback: Callable[[], None] | None = None
        self._on_disconnected_callback: Callable[[], None] | None = None

        # Per-topic callbacks (several WebRTC sessions can share one topic)
        self._topic_callbacks: dict[str, list[Callable[..., None]]] = {}

    # --- AsyncioHelper socket callbacks ---
    # These integrate paho-mqtt's socket I/O into the asyncio event loop,
    # replacing the need for loop_start() / background thread.
    #
    # paho invokes them from whichever thread is driving it: the event loop
    # (loop_read/loop_write/disconnect) or the executor thread running the
    # blocking connect(). Event loop methods are not thread-safe, so calls
    # from other threads are marshalled onto the loop. The file descriptor is
    # captured in the calling thread because paho closes the socket right
    # after on_socket_close returns.

    def _call_in_loop(self, func: Callable[..., None], *args: Any) -> None:
        """Run func on the event loop thread (immediately if already there)."""
        try:
            in_loop = asyncio.get_running_loop() is self._loop
        except RuntimeError:
            in_loop = False
        if in_loop:
            func(*args)
        else:
            self._loop.call_soon_threadsafe(func, *args)

    def _on_socket_open(
        self, client: mqtt.Client, userdata: Any, sock: Any
    ) -> None:
        """Register socket reader when paho opens its socket."""
        _LOGGER.debug("MQTT socket opened, registering reader")
        self._call_in_loop(self._start_reading, client, sock.fileno())

    def _start_reading(self, client: mqtt.Client, fd: int) -> None:
        """Watch the socket for reads and start the misc loop (loop thread)."""
        self._loop.add_reader(fd, client.loop_read)
        self._misc_task = self._loop.create_task(self._misc_loop())

    def _on_socket_close(
        self, client: mqtt.Client, userdata: Any, sock: Any
    ) -> None:
        """Remove socket reader when paho closes its socket."""
        _LOGGER.debug("MQTT socket closed, removing reader")
        self._call_in_loop(self._stop_reading, sock.fileno())

    def _stop_reading(self, fd: int) -> None:
        """Stop watching the socket and the misc loop (loop thread)."""
        self._loop.remove_reader(fd)
        if self._misc_task is not None:
            self._misc_task.cancel()
            self._misc_task = None

    def _on_socket_register_write(
        self, client: mqtt.Client, userdata: Any, sock: Any
    ) -> None:
        """Register socket writer when paho has data to send."""
        self._call_in_loop(
            self._loop.add_writer, sock.fileno(), client.loop_write
        )

    def _on_socket_unregister_write(
        self, client: mqtt.Client, userdata: Any, sock: Any
    ) -> None:
        """Remove socket writer when paho finishes sending."""
        self._call_in_loop(self._loop.remove_writer, sock.fileno())

    async def _misc_loop(self) -> None:
        """Run paho's misc loop for keepalive and ping handling.

        This replaces loop_start()'s background thread. Runs until
        the client disconnects or the task is cancelled.
        """
        try:
            while self._client.loop_misc() == mqtt.MQTT_ERR_SUCCESS:
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass

    # --- MQTT callbacks (VERSION2 signatures) ---

    def _on_connect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: mqtt.ConnectFlags,
        reason_code: mqtt.ReasonCode,
        properties: mqtt.Properties | None,
    ) -> None:
        """Handle successful or failed MQTT connection."""
        if reason_code == 0:
            _LOGGER.debug("MQTT connected to broker")
            self._connected.set()
            if self._on_connected_callback is not None:
                self._on_connected_callback()
        else:
            _LOGGER.debug("MQTT connection failed: reason_code=%s", reason_code)

    def _on_disconnect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: mqtt.DisconnectFlags,
        reason_code: mqtt.ReasonCode,
        properties: mqtt.Properties | None,
    ) -> None:
        """Handle MQTT disconnection.

        Paho handles automatic reconnection via reconnect_delay_set.
        We clear the connected event and notify the coordinator.
        """
        self._connected.clear()
        _LOGGER.debug("MQTT disconnected: reason_code=%s", reason_code)
        if self._on_disconnected_callback is not None:
            self._on_disconnected_callback()

    def _on_message(
        self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage
    ) -> None:
        """Handle incoming MQTT message.

        Parses the raw payload into a TuyaMQTTMessage and forwards
        it to the registered message callback.
        """
        parsed = TuyaMQTTMessage.parse(msg.topic, msg.payload)
        if self._message_callback is not None:
            self._message_callback(parsed)

    # --- Public API ---

    def set_message_callback(
        self, callback: Callable[[TuyaMQTTMessage], None]
    ) -> None:
        """Set callback for incoming MQTT messages.

        Args:
            callback: Function receiving parsed TuyaMQTTMessage instances.
        """
        self._message_callback = callback

    def set_on_connected_callback(self, callback: Callable[[], None]) -> None:
        """Set callback for connection established events.

        Args:
            callback: Function called when MQTT connection is established.
        """
        self._on_connected_callback = callback

    def set_on_disconnected_callback(
        self, callback: Callable[[], None]
    ) -> None:
        """Set callback for disconnection events.

        Args:
            callback: Function called when MQTT connection is lost.
        """
        self._on_disconnected_callback = callback

    async def async_connect(
        self,
        broker: str,
        port: int,
        client_id: str,
        username: str,
        password: str,
    ) -> None:
        """Connect to the Tuya MQTT broker over TLS.

        Uses async_add_executor_job for the blocking connect() call
        to avoid blocking the event loop (paho's connect is synchronous).

        Args:
            broker: MQTT broker hostname.
            port: MQTT broker port (typically 8883 for TLS).
            client_id: MQTT client ID (web_{msid}).
            username: MQTT username (web_{msid}).
            password: MQTT password from /api/jarvis/mqtt.

        Raises:
            TuyaApiError: If connection times out or fails.
        """
        # Recreate client with correct client_id (avoid mutating private attrs)
        self._client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
            protocol=mqtt.MQTTv311,
        )
        self._client.username_pw_set(username, password)

        # Configure TLS. This connection carries the account's MQTT login,
        # the wake packet and the WebRTC signaling (the keys the video is
        # encrypted with), so the broker must be the real one.
        if self._verify_tls:
            # Home Assistant's own context, built once at startup:
            # ssl.create_default_context() here would read the certificate
            # store from disk on the event loop. client_context() rather
            # than get_default_context(): that one is for HTTP and offers
            # ALPN "http/1.1", which an MQTT broker may refuse.
            ssl_ctx = client_context()
        else:
            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE
        self._client.tls_set_context(ssl_ctx)

        # Register socket callbacks (AsyncioHelper pattern)
        self._client.on_socket_open = self._on_socket_open
        self._client.on_socket_close = self._on_socket_close
        self._client.on_socket_register_write = self._on_socket_register_write
        self._client.on_socket_unregister_write = (
            self._on_socket_unregister_write
        )

        # Register MQTT callbacks
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message

        # Configure automatic reconnect with exponential backoff
        self._client.reconnect_delay_set(min_delay=1, max_delay=120)

        # Connect in executor to avoid blocking event loop
        try:
            await self._hass.async_add_executor_job(
                self._client.connect, broker, port, MQTT_KEEPALIVE
            )
        except ssl.SSLCertVerificationError as err:
            # No second try without verification: whoever intercepts the
            # connection shows exactly such a certificate.
            reason = (err.verify_message or "certificate verify failed").replace(
                broker, "the broker"
            )
            if not _CERTIFICATE_REPORTED:
                _CERTIFICATE_REPORTED.add("mqtt")
                _LOGGER.warning(
                    "The certificate of Tuya's MQTT broker could not be "
                    "verified (%s), so no connection was made. Some Tuya "
                    "brokers use a self-signed certificate: if that is the "
                    'case here, turn on "Accept an unverified MQTT broker '
                    "certificate\" in the integration's options",
                    reason,
                )
            raise TuyaApiError(
                f"MQTT broker certificate could not be verified: {reason}"
            ) from err
        except OSError as err:
            raise TuyaApiError(
                f"MQTT connection to {broker}:{port} failed: {err}"
            ) from err
        _CERTIFICATE_REPORTED.clear()  # the handshake passed

        # Wait for on_connect callback
        try:
            await asyncio.wait_for(
                self._connected.wait(), timeout=MQTT_CONNECT_TIMEOUT
            )
        except TimeoutError as err:
            raise TuyaApiError(
                f"MQTT connection to {broker}:{port} timed out"
            ) from err

    def subscribe(self, topic: str, qos: int = 0) -> None:
        """Subscribe to an MQTT topic.

        Args:
            topic: Topic string to subscribe to.
            qos: Quality of Service level (0, 1, or 2).
        """
        self._client.subscribe(topic, qos)
        _LOGGER.debug("MQTT subscribed (qos=%d)", qos)

    def publish(self, topic: str, payload: bytes, qos: int = 0) -> None:
        """Publish a message to an MQTT topic.

        Args:
            topic: Topic string to publish to.
            payload: Message payload bytes.
            qos: Quality of Service level (0, 1, or 2).
        """
        self._client.publish(topic, payload, qos)
        _LOGGER.debug("MQTT published (len=%d, qos=%d)", len(payload), qos)

    def unsubscribe(self, topic: str) -> None:
        """Unsubscribe from an MQTT topic.

        Skipped while other per-topic callbacks are still registered, so one
        WebRTC session (e.g. a snapshot) ending does not cut
        off signaling for another session sharing the same topic.

        Args:
            topic: Topic string to unsubscribe from.
        """
        if self._topic_callbacks.get(topic):
            _LOGGER.debug(
                "MQTT unsubscribe skipped: %d callback(s) still active",
                len(self._topic_callbacks[topic]),
            )
            return
        self._client.unsubscribe(topic)
        _LOGGER.debug("MQTT unsubscribed")

    def message_callback_add(
        self, topic: str, callback: Callable[..., None]
    ) -> None:
        """Add a per-topic message callback.

        Messages matching this topic are routed to every callback added for
        it instead of the default message handler. paho keeps only one
        callback per topic, so this wrapper fans out to all of them.

        Args:
            topic: Topic filter string.
            callback: Callback function matching paho's on_message signature.
        """
        callbacks = self._topic_callbacks.setdefault(topic, [])
        if not callbacks:

            def _dispatch(client: Any, userdata: Any, msg: Any) -> None:
                for cb in list(self._topic_callbacks.get(topic, [])):
                    try:
                        cb(client, userdata, msg)
                    except Exception as err:  # noqa: BLE001 - isolate callbacks
                        _LOGGER.debug("MQTT callback failed (%s)", type(err).__name__)

            self._client.message_callback_add(topic, _dispatch)
        callbacks.append(callback)

    def message_callback_remove(
        self, topic: str, callback: Callable[..., None] | None = None
    ) -> None:
        """Remove a per-topic message callback.

        Args:
            topic: Topic filter to remove callback for.
            callback: The callback to remove. If None, removes all
                callbacks for the topic.
        """
        callbacks = self._topic_callbacks.get(topic, [])
        if callback is None:
            callbacks.clear()
        elif callback in callbacks:
            callbacks.remove(callback)
        if not callbacks:
            self._topic_callbacks.pop(topic, None)
            self._client.message_callback_remove(topic)

    async def async_disconnect(self) -> None:
        """Disconnect from the MQTT broker and clean up resources."""
        _LOGGER.debug("MQTT disconnecting")
        self._client.disconnect()
        if self._misc_task is not None:
            self._misc_task.cancel()
            try:
                await self._misc_task
            except asyncio.CancelledError:
                pass
            self._misc_task = None

    @property
    def is_connected(self) -> bool:
        """Return True if connected to the MQTT broker."""
        return self._connected.is_set()
