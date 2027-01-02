"""Tests for TuyaMQTTClient (custom_components/tuya_peephole/mqtt.py).

Tests MQTT connection, subscription, publishing, message callback,
and disconnection using mocked paho-mqtt client.

Requirements covered: MQTT-01 (connect), MQTT-03 (message parse), MQTT-04 (reconnect)
"""

from __future__ import annotations

import asyncio
import ssl
import threading
import traceback
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class TestTuyaMQTTClientInit:
    """Test TuyaMQTTClient initialization."""

    def test_mqtt_client_creates_paho_client_with_version2(
        self, mock_hass_with_loop
    ) -> None:
        """[MQTT-01] Client creates paho.Client with CallbackAPIVersion.VERSION2 and MQTTv311."""
        import paho.mqtt.client as mqtt

        with patch.object(mqtt, "Client", wraps=mqtt.Client) as mock_client_cls:
            from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

            TuyaMQTTClient(mock_hass_with_loop)

            mock_client_cls.assert_called_once_with(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                client_id=None,
                protocol=mqtt.MQTTv311,
                reconnect_on_failure=False,
            )

    def test_mqtt_client_initial_state(self, mock_hass_with_loop) -> None:
        """Client starts disconnected with no callbacks set."""
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        client = TuyaMQTTClient(mock_hass_with_loop)

        assert client.is_connected is False
        assert client._message_callback is None
        assert client._misc_task is None


class TestTuyaMQTTClientConnect:
    """Test TuyaMQTTClient connection."""

    @pytest.mark.asyncio
    async def test_mqtt_connect_sets_tls_context(
        self, mock_hass_with_loop
    ) -> None:
        """[MQTT-01] The broker's certificate and name are verified by default."""
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        mock_paho = MagicMock()
        client = TuyaMQTTClient(mock_hass_with_loop)
        client._connected = MagicMock()
        client._connected.wait = AsyncMock()

        with patch("custom_components.tuya_peephole.mqtt.mqtt.Client", return_value=mock_paho):
            await client.async_connect(
                broker="m1-eu.iot334.com",
                port=8883,
                client_id="web_test_msid",
                username="web_test_msid",
                password="testpass",
            )

        # Verify tls_set_context was called
        mock_paho.tls_set_context.assert_called_once()
        ssl_ctx = mock_paho.tls_set_context.call_args[0][0]
        assert isinstance(ssl_ctx, ssl.SSLContext)
        assert ssl_ctx.check_hostname is True
        assert ssl_ctx.verify_mode == ssl.CERT_REQUIRED
        # Home Assistant's cached context (nothing is read from disk on the
        # event loop), and the one without HTTP's ALPN offer
        from homeassistant.util.ssl import client_context

        assert ssl_ctx is client_context()

    @pytest.mark.asyncio
    async def test_mqtt_connect_can_accept_an_unverified_certificate(
        self, mock_hass_with_loop
    ) -> None:
        """Some Tuya brokers use a self-signed certificate: an explicit choice."""
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        mock_paho = MagicMock()
        client = TuyaMQTTClient(mock_hass_with_loop, verify_tls=False)
        client._connected = MagicMock()
        client._connected.wait = AsyncMock()

        with patch("custom_components.tuya_peephole.mqtt.mqtt.Client", return_value=mock_paho):
            await client.async_connect(
                broker="m2-eu.iot334.com",
                port=8883,
                client_id="web_test_msid",
                username="web_test_msid",
                password="testpass",
            )

        ssl_ctx = mock_paho.tls_set_context.call_args[0][0]
        assert ssl_ctx.check_hostname is False
        assert ssl_ctx.verify_mode == ssl.CERT_NONE

    @pytest.mark.asyncio
    async def test_certificate_failure_is_reported_again_after_a_good_connection(
        self, mock_hass_with_loop, monkeypatch, caplog
    ) -> None:
        """One line per outage, not per run: the reconnect loop reports its
        failures only at debug level, so a certificate that stops verifying
        days after the start would otherwise leave no trace at all."""
        import logging

        from custom_components.tuya_peephole import mqtt as mqtt_module
        from custom_components.tuya_peephole.exceptions import TuyaApiError

        monkeypatch.setattr(mqtt_module, "_CERTIFICATE_REPORTED", set())
        monkeypatch.setattr(mqtt_module, "MQTT_CONNECT_TIMEOUT", 0.01)
        error = ssl.SSLCertVerificationError(1, "certificate verify failed")
        error.verify_code = 10
        error.verify_message = "certificate has expired"

        async def connect(fails: bool) -> None:
            mock_paho = MagicMock()
            mock_paho.connect.side_effect = error if fails else None
            client = mqtt_module.TuyaMQTTClient(mock_hass_with_loop)
            with (
                patch(
                    "custom_components.tuya_peephole.mqtt.mqtt.Client",
                    return_value=mock_paho,
                ),
                # The handshake passed; the broker's answer never comes here
                pytest.raises(TuyaApiError),
            ):
                await client.async_connect(
                    broker="broker.example",
                    port=8883,
                    client_id="web_test_msid",
                    username="web_test_msid",
                    password="testpass",
                )

        with caplog.at_level(logging.WARNING, logger=mqtt_module.__name__):
            for fails in (True, True, False, True, True):
                await connect(fails)
        lines = [r.getMessage() for r in caplog.records if "certificate" in r.message]
        assert len(lines) == 2

    @pytest.mark.asyncio
    async def test_unverifiable_certificate_is_reported_once_and_not_worked_around(
        self, mock_hass_with_loop, monkeypatch, caplog
    ) -> None:
        """Whoever intercepts the connection shows a certificate that does not
        verify. Falling back to an unverified connection would let them in."""
        import logging

        from custom_components.tuya_peephole import mqtt as mqtt_module
        from custom_components.tuya_peephole.exceptions import TuyaApiError

        monkeypatch.setattr(mqtt_module, "_CERTIFICATE_REPORTED", set())
        broker = "m2-eu.iot334.com"
        error = ssl.SSLCertVerificationError(
            1, f"certificate verify failed: not valid for '{broker}'"
        )
        error.verify_code = 62
        error.verify_message = f"Hostname mismatch, not valid for '{broker}'."
        contexts = []
        with caplog.at_level(logging.DEBUG, logger=mqtt_module.__name__):
            for _ in range(2):
                mock_paho = MagicMock()
                mock_paho.connect.side_effect = error
                client = mqtt_module.TuyaMQTTClient(mock_hass_with_loop)
                with (
                    patch(
                        "custom_components.tuya_peephole.mqtt.mqtt.Client",
                        return_value=mock_paho,
                    ),
                    pytest.raises(TuyaApiError) as raised,
                ):
                    await client.async_connect(
                        broker=broker,
                        port=8883,
                        client_id="web_test_msid",
                        username="web_test_msid",
                        password="testpass",
                    )
                assert broker not in str(raised.value)
                # Nor in what Home Assistant prints of it with debug logging on
                assert broker not in "".join(traceback.format_exception(raised.value))
                assert mock_paho.connect.call_count == 1  # no second try
                contexts.append(mock_paho.tls_set_context.call_args[0][0])

        assert all(ctx.verify_mode == ssl.CERT_REQUIRED for ctx in contexts)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        text = warnings[0].getMessage()
        assert "Hostname mismatch" in text
        assert "Accept an unverified MQTT broker certificate" in text
        assert broker not in text

    @pytest.mark.asyncio
    async def test_mqtt_connect_sets_credentials(
        self, mock_hass_with_loop
    ) -> None:
        """[MQTT-01] Connect sets MQTT username and password."""
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        mock_paho = MagicMock()
        client = TuyaMQTTClient(mock_hass_with_loop)
        client._connected = MagicMock()
        client._connected.wait = AsyncMock()

        with patch("custom_components.tuya_peephole.mqtt.mqtt.Client", return_value=mock_paho):
            await client.async_connect(
                broker="m1-eu.iot334.com",
                port=8883,
                client_id="web_test_msid",
                username="web_test_msid",
                password="testpass",
            )

        mock_paho.username_pw_set.assert_called_once_with(
            "web_test_msid", "testpass"
        )

    @pytest.mark.asyncio
    async def test_mqtt_connect_uses_executor_job(
        self, mock_hass_with_loop
    ) -> None:
        """[MQTT-01] paho's blocking connect() runs in a worker thread."""
        from custom_components.tuya_peephole.const import MQTT_KEEPALIVE
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        threads = []
        mock_paho = MagicMock()
        mock_paho.connect.side_effect = lambda *args: threads.append(
            threading.get_ident()
        )
        client = TuyaMQTTClient(mock_hass_with_loop)
        client._connected = MagicMock()
        client._connected.wait = AsyncMock()

        with patch(
            "custom_components.tuya_peephole.mqtt.mqtt.Client",
            return_value=mock_paho,
        ) as paho_class:
            await client.async_connect(
                broker="m1-eu.iot334.com",
                port=8883,
                client_id="web_test_msid",
                username="web_test_msid",
                password="testpass",
            )

        mock_paho.connect.assert_called_once_with(
            "m1-eu.iot334.com", 8883, MQTT_KEEPALIVE
        )
        assert threads and threads[0] != threading.get_ident()
        # paho must not reconnect by itself: it would do so on the event
        # loop, past the handling of a certificate that does not verify
        assert paho_class.call_args.kwargs["reconnect_on_failure"] is False

    @pytest.mark.asyncio
    async def test_connect_cancelled_in_its_thread_closes_what_it_opens(
        self, mock_hass_with_loop
    ) -> None:
        """An unload or a changed option can cancel an attempt while paho's
        connect() is still running in its thread. It goes on there, logs in,
        and would stay connected with nobody left to close it."""
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        loop = asyncio.get_running_loop()
        entered, release = threading.Event(), threading.Event()
        mock_paho = MagicMock()

        def connect(*args) -> None:
            entered.set()
            assert release.wait(5)

        mock_paho.connect.side_effect = connect
        client = TuyaMQTTClient(mock_hass_with_loop)
        heard: list[str] = []
        client.set_on_connected_callback(lambda: heard.append("connected"))
        client.set_on_disconnected_callback(lambda: heard.append("disconnected"))
        with patch(
            "custom_components.tuya_peephole.mqtt.mqtt.Client",
            return_value=mock_paho,
        ):
            attempt = asyncio.create_task(
                client.async_connect(
                    broker="broker.example",
                    port=8883,
                    client_id="web_test_msid",
                    username="web_test_msid",
                    password="testpass",
                )
            )
            assert await loop.run_in_executor(None, entered.wait, 5)
            attempt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await attempt  # at once: a stalled handshake can take a minute
            mock_paho.disconnect.assert_not_called()  # nothing is open yet
            # The broker's answer can be read before connect() has returned
            client._on_connect(mock_paho, None, MagicMock(), 0, None)
            assert heard == []
            release.set()
            async with asyncio.timeout(5):
                while not mock_paho.disconnect.called:
                    await asyncio.sleep(0.005)
        # Its owner is gone and hears nothing of what happens to it
        client._on_disconnect(mock_paho, None, MagicMock(), 0, None)
        assert heard == []

    @pytest.mark.asyncio
    async def test_connect_cancelled_before_the_answer_closes_the_connection(
        self, mock_hass_with_loop
    ) -> None:
        """connect() is through: the socket is open and the login sent. The
        attempt is cancelled while it waits for the broker's answer."""
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        mock_paho = MagicMock()
        client = TuyaMQTTClient(mock_hass_with_loop)
        heard: list[str] = []
        client.set_on_connected_callback(lambda: heard.append("connected"))
        waiting, wait = asyncio.Event(), client._connected.wait

        async def observed() -> bool:
            waiting.set()
            return await wait()

        client._connected.wait = observed
        with patch(
            "custom_components.tuya_peephole.mqtt.mqtt.Client",
            return_value=mock_paho,
        ):
            attempt = asyncio.create_task(
                client.async_connect(
                    broker="broker.example",
                    port=8883,
                    client_id="web_test_msid",
                    username="web_test_msid",
                    password="testpass",
                )
            )
            async with asyncio.timeout(5):
                await waiting.wait()  # connect() is through
            mock_paho.connect.assert_called_once()
            mock_paho.disconnect.assert_not_called()
            attempt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await attempt
        mock_paho.disconnect.assert_called_once()
        client._on_connect(mock_paho, None, MagicMock(), 0, None)  # a late answer
        assert heard == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("refused", [True, False])
    async def test_connection_that_ends_before_it_is_accepted_fails_at_once(
        self, mock_hass_with_loop, refused
    ) -> None:
        """The broker refuses the login, or closes without an answer. That is
        this attempt's failure, known at once: not fifteen seconds of waiting,
        and not a lost connection for the owner to start reconnecting after
        (at setup its coordinator is not even set up yet)."""
        import paho.mqtt.client as mqtt

        from custom_components.tuya_peephole.exceptions import TuyaApiError
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        loop = asyncio.get_running_loop()
        mock_paho = MagicMock()
        client = TuyaMQTTClient(mock_hass_with_loop)
        heard: list[str] = []
        client.set_on_connected_callback(lambda: heard.append("connected"))
        client.set_on_disconnected_callback(lambda: heard.append("disconnected"))

        def answer(*args) -> None:
            # What paho does when it has read the broker's answer
            def ended() -> None:
                if refused:
                    client._on_connect(
                        mock_paho, None, mqtt.ConnectFlags(), mqtt.ReasonCode(5), None
                    )
                client._on_disconnect(
                    mock_paho, None, mqtt.DisconnectFlags(), mqtt.ReasonCode(5), None
                )

            loop.call_soon_threadsafe(ended)

        mock_paho.connect.side_effect = answer
        with (
            patch(
                "custom_components.tuya_peephole.mqtt.mqtt.Client",
                return_value=mock_paho,
            ),
            pytest.raises(TuyaApiError, match="did not accept") as raised,
        ):
            async with asyncio.timeout(5):  # far below MQTT_CONNECT_TIMEOUT
                await client.async_connect(
                    broker="broker.example",
                    port=8883,
                    client_id="web_test_msid",
                    username="web_test_msid",
                    password="testpass",
                )
        assert ("ReasonCode(5)" in str(raised.value)) is refused
        assert heard == []
        assert client.is_connected is False

    @pytest.mark.asyncio
    async def test_a_client_connects_once(self, mock_hass_with_loop) -> None:
        """What is left of an attempt (a connect() still in its thread, a late
        callback of its paho client) acts on this object's state. A second
        attempt on the same object could be ended by it, so there is none:
        the owner makes a new client for every attempt."""
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        attempt = {
            "broker": "broker.example",
            "port": 8883,
            "client_id": "web_test_msid",
            "username": "web_test_msid",
            "password": "testpass",
        }
        client = TuyaMQTTClient(mock_hass_with_loop)
        client._connected = MagicMock()
        client._connected.wait = AsyncMock()
        with patch(
            "custom_components.tuya_peephole.mqtt.mqtt.Client",
            return_value=MagicMock(),
        ) as paho_class:
            await client.async_connect(**attempt)
            with pytest.raises(RuntimeError, match="connects once"):
                await client.async_connect(**attempt)
        assert paho_class.call_count == 1  # the second attempt touched nothing

    @pytest.mark.asyncio
    async def test_connection_the_broker_never_confirms_is_closed(
        self, mock_hass_with_loop, monkeypatch
    ) -> None:
        """connect() opened the socket and sent the login; no answer came. The
        attempt fails, so nothing of it may stay: at setup nobody else would
        close it, and it would later call a coordinator that was thrown away."""
        from custom_components.tuya_peephole import mqtt as mqtt_module
        from custom_components.tuya_peephole.exceptions import TuyaApiError

        monkeypatch.setattr(mqtt_module, "MQTT_CONNECT_TIMEOUT", 0.01)
        mock_paho = MagicMock()
        client = mqtt_module.TuyaMQTTClient(mock_hass_with_loop)
        heard: list[str] = []
        client.set_on_connected_callback(lambda: heard.append("connected"))
        client.set_on_disconnected_callback(lambda: heard.append("disconnected"))
        with (
            patch(
                "custom_components.tuya_peephole.mqtt.mqtt.Client",
                return_value=mock_paho,
            ),
            pytest.raises(TuyaApiError, match="timed out"),
        ):
            await client.async_connect(
                broker="broker.example",
                port=8883,
                client_id="web_test_msid",
                username="web_test_msid",
                password="testpass",
            )
        mock_paho.disconnect.assert_called_once()
        client._on_connect(mock_paho, None, MagicMock(), 0, None)  # a late answer
        client._on_disconnect(mock_paho, None, MagicMock(), 0, None)
        assert heard == []

    @pytest.mark.asyncio
    async def test_mqtt_connect_registers_socket_callbacks(
        self, mock_hass_with_loop
    ) -> None:
        """[MQTT-01] Connect registers AsyncioHelper socket callbacks on paho client."""
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        client = TuyaMQTTClient(mock_hass_with_loop)
        client._client = MagicMock()
        client._connected = MagicMock()
        client._connected.wait = AsyncMock()

        await client.async_connect(
            broker="m1-eu.iot334.com",
            port=8883,
            client_id="web_test_msid",
            username="web_test_msid",
            password="testpass",
        )

        # Verify socket callbacks are set
        assert client._client.on_socket_open is not None
        assert client._client.on_socket_close is not None
        assert client._client.on_socket_register_write is not None
        assert client._client.on_socket_unregister_write is not None


class TestTuyaMQTTClientOperations:
    """Test subscribe, publish, and message operations."""

    def test_mqtt_subscribe_calls_paho(self, mock_hass_with_loop) -> None:
        """Subscribe calls paho client.subscribe with topic and qos."""
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        client = TuyaMQTTClient(mock_hass_with_loop)
        client._client = MagicMock()

        client.subscribe("smart/decrypt/in/test_device", qos=1)

        client._client.subscribe.assert_called_once_with(
            "smart/decrypt/in/test_device", 1
        )

    def test_mqtt_publish_calls_paho(self, mock_hass_with_loop) -> None:
        """Publish calls paho client.publish with topic, payload, qos."""
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        client = TuyaMQTTClient(mock_hass_with_loop)
        client._client = MagicMock()

        payload = b"\x62\xfb\xb9\x46"
        client.publish("m/w/test_device", payload, qos=1)

        client._client.publish.assert_called_once_with(
            "m/w/test_device", payload, 1
        )

    def test_mqtt_message_callback_invoked(
        self, mock_hass_with_loop
    ) -> None:
        """[MQTT-03] on_message parses payload and invokes user callback with TuyaMQTTMessage."""
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        client = TuyaMQTTClient(mock_hass_with_loop)

        # Register callback
        callback = MagicMock()
        client.set_message_callback(callback)

        # Simulate paho on_message with a mock MQTTMessage
        mock_msg = MagicMock()
        mock_msg.topic = "smart/decrypt/in/test_device"
        mock_msg.payload = b'{"data":{"wireless_awake":true}}'

        client._on_message(client._client, None, mock_msg)

        callback.assert_called_once()
        parsed_msg = callback.call_args[0][0]
        assert parsed_msg.topic == "smart/decrypt/in/test_device"
        assert parsed_msg.is_wireless_awake is True

    def test_mqtt_message_callback_motion(
        self, mock_hass_with_loop
    ) -> None:
        """[MQTT-03] on_message correctly identifies motion events."""
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        client = TuyaMQTTClient(mock_hass_with_loop)

        callback = MagicMock()
        client.set_message_callback(callback)

        mock_msg = MagicMock()
        mock_msg.topic = "smart/decrypt/in/test_device"
        mock_msg.payload = b'{"data":{"pir":"1"}}'

        client._on_message(client._client, None, mock_msg)

        parsed_msg = callback.call_args[0][0]
        assert parsed_msg.is_motion is True
        assert parsed_msg.is_wireless_awake is False


def _dps_message(dps: dict) -> bytes:
    import json

    return json.dumps(
        {"protocol": 4, "t": 1794742578, "data": {"dps": dps}}
    ).encode()


def _b64_event(event: dict) -> str:
    import base64
    import json

    return base64.b64encode(json.dumps(event).encode()).decode()


class TestMotionParsing:
    """Motion detection from the camera's DPS event payloads."""

    # Shape of the event a real peephole sent on PIR motion (DPS 212)
    IPC_MOTION_EVENT: ClassVar[dict] = {
        "v": "4.0",
        "bucket": "ty-eu-storage30",
        "cmd": "ipc_motion",
        "type": "image",
        "with": "resource",
        "alarm": True,
        "time": 1794742578,
        "files": [["/bf6127/1794742578.jpeg", "abcdef0123456789"]],
    }

    @pytest.mark.parametrize("dp", ["212", "115", "185"])
    def test_base64_ipc_motion_event_is_motion(self, dp: str) -> None:
        from custom_components.tuya_peephole.models import TuyaMQTTMessage

        payload = _dps_message({dp: _b64_event(self.IPC_MOTION_EVENT)})
        assert TuyaMQTTMessage.parse("t", payload).is_motion is True

    def test_door_lock_video_event_is_motion(self) -> None:
        from custom_components.tuya_peephole.models import TuyaMQTTMessage

        event = {"cmd": "ipc_door_lock_video", "alarm": True}
        payload = _dps_message({"212": _b64_event(event)})
        assert TuyaMQTTMessage.parse("t", payload).is_motion is True

    def test_non_motion_event_is_not_motion(self) -> None:
        from custom_components.tuya_peephole.models import TuyaMQTTMessage

        event = {"cmd": "ipc_low_battery", "alarm": True}
        payload = _dps_message({"212": _b64_event(event)})
        assert TuyaMQTTMessage.parse("t", payload).is_motion is False

    @pytest.mark.parametrize(
        "dps",
        [{"149": True}, {"104": True}, {"109": "32735296|584928|32150368"}],
    )
    def test_wake_dps_are_not_motion(self, dps: dict) -> None:
        from custom_components.tuya_peephole.models import TuyaMQTTMessage

        assert TuyaMQTTMessage.parse("t", _dps_message(dps)).is_motion is False

    def test_keyword_inside_base64_is_not_motion(self) -> None:
        """A base64 blob that happens to contain 'pir' is not a motion event."""
        from custom_components.tuya_peephole.models import TuyaMQTTMessage

        payload = _dps_message({"999": "aGVsbG8PIRxyz=="})
        assert TuyaMQTTMessage.parse("t", payload).is_motion is False


class TestTuyaMQTTClientDisconnect:
    """Test MQTT client disconnection."""

    @pytest.mark.asyncio
    async def test_mqtt_disconnect_cleans_up(
        self, mock_hass_with_loop
    ) -> None:
        """Disconnect calls paho disconnect and cancels misc_task."""
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        client = TuyaMQTTClient(mock_hass_with_loop)
        client._client = MagicMock()

        # Create a real asyncio task that we can cancel
        async def _noop():
            await asyncio.sleep(100)

        real_task = asyncio.create_task(_noop())
        client._misc_task = real_task

        await client.async_disconnect()

        client._client.disconnect.assert_called_once()
        assert real_task.cancelled()
        assert client._misc_task is None

    @pytest.mark.asyncio
    async def test_mqtt_disconnect_without_misc_task(
        self, mock_hass_with_loop
    ) -> None:
        """Disconnect works when no misc_task is running."""
        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        client = TuyaMQTTClient(mock_hass_with_loop)
        client._client = MagicMock()
        client._misc_task = None

        await client.async_disconnect()

        client._client.disconnect.assert_called_once()


class TestTuyaMQTTClientCallbacks:
    """Test MQTT connection/disconnection callbacks."""

    def test_on_connect_sets_connected_event(
        self, mock_hass_with_loop
    ) -> None:
        """[MQTT-01] on_connect sets the connected event on success."""
        import paho.mqtt.client as mqtt

        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        client = TuyaMQTTClient(mock_hass_with_loop)

        # Simulate on_connect with reason_code=0 (success)
        reason_code = mqtt.ReasonCode(0)
        flags = mqtt.ConnectFlags()
        client._on_connect(client._client, None, flags, reason_code, None)

        assert client.is_connected is True

    def test_on_connect_invokes_callback(
        self, mock_hass_with_loop
    ) -> None:
        """on_connect invokes the user-provided connected callback."""
        import paho.mqtt.client as mqtt

        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        client = TuyaMQTTClient(mock_hass_with_loop)
        connected_cb = MagicMock()
        client.set_on_connected_callback(connected_cb)

        reason_code = mqtt.ReasonCode(0)
        flags = mqtt.ConnectFlags()
        client._on_connect(client._client, None, flags, reason_code, None)

        connected_cb.assert_called_once()

    def test_on_disconnect_clears_connected_event(
        self, mock_hass_with_loop
    ) -> None:
        """[MQTT-04] on_disconnect clears the connected event."""
        import paho.mqtt.client as mqtt

        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        client = TuyaMQTTClient(mock_hass_with_loop)

        # First connect
        client._connected.set()
        assert client.is_connected is True

        # Then disconnect
        reason_code = mqtt.ReasonCode(0)
        flags = mqtt.DisconnectFlags()
        client._on_disconnect(client._client, None, flags, reason_code, None)

        assert client.is_connected is False

    def test_on_disconnect_invokes_callback(
        self, mock_hass_with_loop
    ) -> None:
        """on_disconnect invokes the user-provided disconnected callback."""
        import paho.mqtt.client as mqtt

        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        client = TuyaMQTTClient(mock_hass_with_loop)
        disconnected_cb = MagicMock()
        client.set_on_disconnected_callback(disconnected_cb)
        client._connected.set()  # the broker had accepted the connection

        reason_code = mqtt.ReasonCode(0)
        flags = mqtt.DisconnectFlags()
        client._on_disconnect(client._client, None, flags, reason_code, None)

        disconnected_cb.assert_called_once()

    def test_on_disconnect_before_the_answer_is_not_a_lost_connection(
        self, mock_hass_with_loop
    ) -> None:
        """The owner never had this connection, so it has not lost one."""
        import paho.mqtt.client as mqtt

        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        client = TuyaMQTTClient(mock_hass_with_loop)
        disconnected_cb = MagicMock()
        client.set_on_disconnected_callback(disconnected_cb)

        client._on_disconnect(
            client._client, None, mqtt.DisconnectFlags(), mqtt.ReasonCode(0), None
        )

        disconnected_cb.assert_not_called()


class TestTuyaMQTTClientSocketThreadSafety:
    """paho calls socket callbacks from the executor thread running connect()."""

    @staticmethod
    def _run(scenario) -> list[dict]:
        """Run scenario on a fresh debug-mode loop; return loop errors."""
        import socket

        from custom_components.tuya_peephole.mqtt import TuyaMQTTClient

        loop = asyncio.new_event_loop()
        loop.set_debug(True)  # enables asyncio's cross-thread checks, like HA --debug
        errors: list[dict] = []
        loop.set_exception_handler(lambda _loop, ctx: errors.append(ctx))
        hass = MagicMock()
        hass.loop = loop
        client = TuyaMQTTClient(hass)
        client._client = MagicMock()
        client._client.loop_misc.return_value = 0
        paho = MagicMock()
        ours, peer = socket.socketpair()
        try:
            loop.run_until_complete(scenario(loop, client, paho, ours, peer))
        finally:
            ours.close()
            peer.close()
            loop.close()
        return errors

    def test_open_and_write_from_executor_thread(self) -> None:
        """Reader, writer and misc task are set up on the loop, not the worker."""

        async def scenario(loop, client, paho, ours, peer):
            await loop.run_in_executor(None, client._on_socket_open, paho, None, ours)
            await loop.run_in_executor(
                None, client._on_socket_register_write, paho, None, ours
            )
            peer.send(b"x")
            for _ in range(50):
                if paho.loop_read.called and paho.loop_write.called:
                    break
                await asyncio.sleep(0.01)
            assert paho.loop_read.called
            assert paho.loop_write.called
            assert client._misc_task is not None
            await loop.run_in_executor(
                None, client._on_socket_unregister_write, paho, None, ours
            )
            await loop.run_in_executor(None, client._on_socket_close, paho, None, ours)
            await asyncio.sleep(0)
            assert client._misc_task is None

        assert self._run(scenario) == []

    def test_close_from_executor_survives_paho_closing_socket(self) -> None:
        """paho closes the socket right after on_socket_close; cleanup must still work."""

        async def scenario(loop, client, paho, ours, peer):
            await loop.run_in_executor(None, client._on_socket_open, paho, None, ours)
            await asyncio.sleep(0)

            def paho_sock_close() -> None:
                client._on_socket_unregister_write(paho, None, ours)
                client._on_socket_close(paho, None, ours)
                ours.close()

            await loop.run_in_executor(None, paho_sock_close)
            await asyncio.sleep(0)
            assert client._misc_task is None

        assert self._run(scenario) == []

    def test_callbacks_on_loop_thread_run_immediately(self) -> None:
        """From the loop thread (loop_read/disconnect) no deferral happens."""

        async def scenario(loop, client, paho, ours, peer):
            client._on_socket_open(paho, None, ours)
            assert client._misc_task is not None
            client._on_socket_close(paho, None, ours)
            assert client._misc_task is None

        assert self._run(scenario) == []
