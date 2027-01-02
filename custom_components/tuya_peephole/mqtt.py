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
    fallback. paho never reconnects by itself: a lost connection is
    reported to the owner, which makes a new one with a new client. One
    object makes one attempt to connect.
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
            reconnect_on_failure=False,
        )
        self._connected = asyncio.Event()
        # The connection has ended: refused, closed or lost. Ends the wait
        # of an attempt that is still waiting for the broker's answer.
        self._ended = asyncio.Event()
        self._ending = "the broker closed it"  # how, for the attempt's error
        self._attempted = False
        # The attempt has ended without a connection (it failed or was
        # cancelled): nothing of it is read or written any more, whatever
        # its paho client still holds or does
        self._abandoned = False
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
        if self._abandoned:
            return
        self._loop.add_reader(fd, client.loop_read)
        self._misc_task = self._loop.create_task(self._misc_loop())

    def _on_socket_close(
        self, client: mqtt.Client, userdata: Any, sock: Any
    ) -> None:
        """Remove socket reader when paho closes its socket."""
        if self._abandoned:
            return  # already closed, by _end(): paho is being collected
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
        self._call_in_loop(self._start_writing, client, sock.fileno())

    def _start_writing(self, client: mqtt.Client, fd: int) -> None:
        """Watch the socket for writes (loop thread)."""
        if self._abandoned:
            return  # what paho queued, the login first of all, stays unsent
        self._loop.add_writer(fd, client.loop_write)

    def _on_socket_unregister_write(
        self, client: mqtt.Client, userdata: Any, sock: Any
    ) -> None:
        """Remove socket writer when paho finishes sending."""
        if self._abandoned:
            return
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
            self._ending = f"the broker refused it ({reason_code})"
            self._ended.set()

    def _on_disconnect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: mqtt.DisconnectFlags,
        reason_code: mqtt.ReasonCode,
        properties: mqtt.Properties | None,
    ) -> None:
        """Handle MQTT disconnection.

        We clear the connected event and notify the coordinator, whose
        reconnect loop makes the new connection.
        """
        accepted = self._connected.is_set()
        self._connected.clear()
        # async_connect() may still be waiting for the broker's answer
        self._ended.set()
        _LOGGER.debug("MQTT disconnected: reason_code=%s", reason_code)
        if not accepted:
            # The attempt to connect has failed, and async_connect() says
            # so. The owner never had this connection, so it has not lost
            # one and starts no reconnecting.
            return
        self._ending = "it was lost as soon as it was made"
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

        The blocking connect() call runs in a worker thread (paho's connect
        is synchronous). All or nothing: an attempt that fails or is
        cancelled leaves no connection behind.

        Args:
            broker: MQTT broker hostname.
            port: MQTT broker port (typically 8883 for TLS).
            client_id: MQTT client ID (web_{msid}).
            username: MQTT username (web_{msid}).
            password: MQTT password from /api/jarvis/mqtt.

        Raises:
            TuyaApiError: If connection times out or fails.
            RuntimeError: On a second attempt with the same object.
        """
        if self._attempted:
            # What is left of the first attempt (a connect() still in its
            # thread, a late callback of its paho client) acts on this
            # object's state and could end the second one.
            raise RuntimeError("A TuyaMQTTClient connects once: make a new one")
        self._attempted = True

        # Recreate client with correct client_id (avoid mutating private attrs)
        self._client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
            protocol=mqtt.MQTTv311,
            # Or paho answers a refused protocol version by connecting
            # again by itself, blocking, on the event loop
            reconnect_on_failure=False,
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

        # Connect in a worker thread: paho's connect() blocks. The future is
        # this attempt's own, because connect() goes on in its thread when
        # the wait for it is cancelled.
        client = self._client

        def connect() -> None:
            if not self._abandoned:  # cancelled while it waited for a thread
                client.connect(broker, port, MQTT_KEEPALIVE)

        job = asyncio.get_running_loop().run_in_executor(None, connect)
        try:
            await asyncio.wait({job})
        except asyncio.CancelledError:
            # It would log in and stay connected with nobody left to close
            # it, perhaps with options its owner has just changed. Not
            # waited for: a stalled handshake can take a minute. The job is
            # not cancelled either, or nobody would learn when its socket
            # is there to be closed; until then the socket is let go of.
            self._silence()
            self._abandoned = True
            self._unwatch(client)
            job.add_done_callback(lambda job: self._abandon(client, job))
            raise
        try:
            job.result()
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
            # Not "from err": its text names the broker, and Home Assistant
            # prints the chain when debug logging is on.
            raise TuyaApiError(
                f"MQTT broker certificate could not be verified: {reason}"
            ) from None
        except OSError as err:
            raise TuyaApiError(
                f"MQTT connection to {broker}:{port} failed: {err}"
            ) from err
        _CERTIFICATE_REPORTED.clear()  # the handshake passed

        # Wait for the broker's answer
        try:
            accepted = await asyncio.wait_for(
                self._async_answer(), timeout=MQTT_CONNECT_TIMEOUT
            )
        except TimeoutError as err:
            self._end(client)
            raise TuyaApiError(
                f"MQTT connection to {broker}:{port} timed out"
            ) from err
        except asyncio.CancelledError:
            self._end(client)
            raise
        if not accepted:
            self._end(client)
            raise TuyaApiError(f"MQTT connection failed: {self._ending}")

    async def _async_answer(self) -> bool:
        """Wait for the broker's answer; True if the connection stands."""
        waits = [
            asyncio.ensure_future(event.wait())
            for event in (self._connected, self._ended)
        ]
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
        return self._connected.is_set()

    def _silence(self) -> None:
        """Tell the owner nothing more: its attempt to connect has ended."""
        self._message_callback = None
        self._on_connected_callback = None
        self._on_disconnected_callback = None

    def _end(self, client: mqtt.Client) -> None:
        """End an attempt to connect that did not become a connection.

        It failed or was cancelled. At setup nobody else closes what it has
        opened, and what it later reports would reach an owner that was
        thrown away. From here on nothing of it is read or written, and the
        socket is closed as it is: disconnect() would queue a goodbye behind
        whatever paho still holds, the login first of all, and send both.
        """
        self._silence()
        self._abandoned = True
        self._connected.clear()
        self._unwatch(client)
        sock = client.socket()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                _LOGGER.debug("Error closing an MQTT socket that did not connect")

    def _unwatch(self, client: mqtt.Client) -> None:
        """Stop reading and writing the socket of an attempt that has ended."""
        sock = client.socket()
        if sock is not None and sock.fileno() >= 0:
            self._loop.remove_reader(sock.fileno())
            self._loop.remove_writer(sock.fileno())
        if self._misc_task is not None:
            self._misc_task.cancel()
            self._misc_task = None

    def _abandon(self, client: mqtt.Client, job: asyncio.Future[Any]) -> None:
        """connect() has ended in its thread after its attempt was cancelled."""
        if not job.cancelled():
            job.exception()  # looked at, so not reported as unseen
        self._end(client)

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
        if self._abandoned:
            return  # never connected, and already closed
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
