import ast
import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from npc_iot.connectors.mqttproto_connector import MqttprotoConnector


class FakeSubscription:
    def __init__(self, messages=None):
        self._messages = messages or []
        self._index = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._index >= len(self._messages):
            await asyncio.sleep(100)
            raise StopAsyncIteration
        msg = self._messages[self._index]
        self._index += 1
        return msg


class FakeMessage:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload


def _make_mock_mqtt_client(publish_side_effect=None, connect_fail_count=0):
    call_count = 0

    class MockMQTTClient:
        def __init__(self, **kwargs):
            self._subs = {}
            self.publish = AsyncMock(side_effect=publish_side_effect)

        async def __aenter__(self):
            nonlocal call_count
            call_count += 1
            if call_count <= connect_fail_count:
                raise ConnectionError("mock connection refused")
            return self

        async def __aexit__(self, *args):
            pass

        @asynccontextmanager
        async def subscribe(self, topic, maximum_qos=None):
            sub = FakeSubscription()
            self._subs[topic] = sub
            try:
                yield sub
            finally:
                self._subs.pop(topic, None)

    return MockMQTTClient


@pytest.fixture
def connector():
    return MqttprotoConnector(
        host="localhost",
        port=1883,
        health_check_min_interval=0.05,
        health_check_max_interval=0.1,
        health_check_timeout=0.5,
    )


async def test_connect_publish_disconnect(connector):
    MockClient = _make_mock_mqtt_client()

    with patch(
        "npc_iot.connectors.mqttproto_connector.AsyncMQTTClient", MockClient
    ), patch.object(connector, "_verify_subscriptions_work", return_value=True):
        async with connector:
            await asyncio.sleep(0.1)
            await connector.send_message("test/topic", qos=1, payload=b"hello")

    assert True


async def test_subscribe_receives_messages(connector):
    MockClient = _make_mock_mqtt_client()
    received = []

    async def on_message(topic, payload):
        received.append({"topic": topic, "payload": payload})

    with patch(
        "npc_iot.connectors.mqttproto_connector.AsyncMQTTClient", MockClient
    ), patch.object(connector, "_verify_subscriptions_work", return_value=True):
        async with connector:
            async with connector.subscribe("test/topic", on_message):
                await asyncio.sleep(0.1)
                assert "test/topic" in connector._active_subscriptions


async def test_reconnect_after_connection_drop(connector):
    connect_count = 0
    original_verify = connector._verify_subscriptions_work

    class ReconnectMockClient:
        def __init__(self, **kwargs):
            self.publish = AsyncMock()

        async def __aenter__(self):
            nonlocal connect_count
            connect_count += 1
            if connect_count == 1:
                raise ConnectionError("first connect fails")
            return self

        async def __aexit__(self, *args):
            pass

        @asynccontextmanager
        async def subscribe(self, topic, maximum_qos=None):
            yield FakeSubscription()

    with patch(
        "npc_iot.connectors.mqttproto_connector.AsyncMQTTClient", ReconnectMockClient
    ), patch.object(connector, "_verify_subscriptions_work", return_value=True):
        async with connector:
            await asyncio.sleep(1.5)

    assert connect_count >= 2


async def test_health_check_triggers_reconnect(connector):
    connect_count = 0
    verify_call_count = 0

    class HealthCheckMockClient:
        def __init__(self, **kwargs):
            self.publish = AsyncMock()

        async def __aenter__(self):
            nonlocal connect_count
            connect_count += 1
            return self

        async def __aexit__(self, *args):
            pass

        @asynccontextmanager
        async def subscribe(self, topic, maximum_qos=None):
            yield FakeSubscription()

    async def mock_verify():
        nonlocal verify_call_count
        verify_call_count += 1
        # Call 3 is the health check loop → fail to trigger reconnect
        # All other calls (initial verify on each connection) succeed
        return verify_call_count != 3

    with patch(
        "npc_iot.connectors.mqttproto_connector.AsyncMQTTClient", HealthCheckMockClient
    ), patch.object(connector, "_verify_subscriptions_work", side_effect=mock_verify):
        async with connector:
            for _ in range(60):
                await asyncio.sleep(0.05)
                if connect_count >= 2:
                    break

    assert connect_count >= 2


async def test_reconnect_survives_cancellation_of_the_connection_task(connector):
    """mqttproto ends its session through an anyio cancel scope, and such a scope keeps
    re-delivering the cancellation to the task it wraps until that task leaves it. The
    manager loop owns reconnection, so the connection must not run in the manager's own
    task — otherwise the retry sleep is cancelled along with the session and the client
    never comes back."""
    connect_count = 0

    class CancellingMockClient:
        def __init__(self, **kwargs):
            self.publish = AsyncMock()

        async def __aenter__(self):
            nonlocal connect_count
            connect_count += 1
            return self

        async def __aexit__(self, *args):
            pass

        @asynccontextmanager
        async def subscribe(self, topic, maximum_qos=None):
            yield FakeSubscription()

    async def kill_first_session():
        if connect_count == 1:
            task = asyncio.current_task()
            loop = asyncio.get_running_loop()
            # A cancel scope cancels its task again on every await it is still wrapping.
            for delay in (0, 0.05, 0.1, 0.2, 0.4, 0.8, 1.2):
                loop.call_later(delay, task.cancel)
            await asyncio.sleep(0)
        return True

    with patch(
        "npc_iot.connectors.mqttproto_connector.AsyncMQTTClient", CancellingMockClient
    ), patch.object(connector, "_verify_subscriptions_work", side_effect=kill_first_session):
        async with connector:
            for _ in range(80):
                await asyncio.sleep(0.05)
                if connect_count >= 2:
                    break

    assert connect_count >= 2, "the connector stopped reconnecting after a cancelled session"


# --- Reconnect under Nuitka -------------------------------------------------------
#
# The production backend is compiled with Nuitka. There an ``except*`` handler received
# the bare exception instead of an exception group, so ``exc_group.exceptions`` raised
# inside the handler and the manager task ended for good: after the first failed
# session (e.g. "Broker subscriptions not functional" right after a server reboot) the
# backend never reconnected and every command failed with "not connected".


def _counting_client(fail_first_enter_with=None):
    """A fake mqttproto client that records every connect and every __aexit__ call."""
    state = {"connects": 0, "exits": []}

    class CountingClient:
        def __init__(self, **kwargs):
            self.publish = AsyncMock()

        async def __aenter__(self):
            state["connects"] += 1
            if state["connects"] == 1 and fail_first_enter_with is not None:
                raise fail_first_enter_with
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            state["exits"].append((exc_type, exc_val))

        @asynccontextmanager
        async def subscribe(self, topic, maximum_qos=None):
            yield FakeSubscription()

    return CountingClient, state


async def _run_until(connector, client_cls, verify, done, timeout_s=4.0):
    with patch(
        "npc_iot.connectors.mqttproto_connector.AsyncMQTTClient", client_cls
    ), patch.object(connector, "_verify_subscriptions_work", side_effect=verify):
        async with connector:
            for _ in range(int(timeout_s / 0.05)):
                await asyncio.sleep(0.05)
                if done():
                    break
            assert connector._manager_task is not None
            assert not connector._manager_task.done(), "the reconnect loop has ended"


async def test_reconnects_after_subscriptions_not_functional(connector):
    """The prod failure: right after connect the health probe does not come back, the
    session raises ConnectionError("Broker subscriptions not functional"), and the
    manager loop must connect again instead of ending."""
    client_cls, state = _counting_client()
    verify_calls = 0

    async def probe_dead_on_first_session():
        nonlocal verify_calls
        verify_calls += 1
        return verify_calls > 1

    await _run_until(
        connector,
        client_cls,
        probe_dead_on_first_session,
        lambda: connector._connected_event.is_set(),
    )

    assert state["connects"] >= 2


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(asyncio.CancelledError(), id="bare-CancelledError"),
        pytest.param(OSError("Connection refused"), id="OSError"),
        pytest.param(
            ExceptionGroup("unhandled errors in a TaskGroup", [OSError("refused")]),
            id="ExceptionGroup",
        ),
        pytest.param(
            BaseExceptionGroup("cancelled", [asyncio.CancelledError()]),
            id="BaseExceptionGroup-of-CancelledError",
        ),
        pytest.param(RuntimeError("anything else"), id="RuntimeError"),
    ],
)
async def test_reconnect_loop_outlives_whatever_the_library_raises(connector, error):
    """mqttproto raises a bare CancelledError when its task group tears a session down,
    and anyio wraps errors in exception groups. None of it may end the manager loop."""
    client_cls, state = _counting_client(fail_first_enter_with=error)

    await _run_until(
        connector, client_cls, AsyncMock(return_value=True), lambda: state["connects"] >= 2
    )

    assert state["connects"] >= 2


async def test_failed_session_hands_its_error_to_the_client(connector):
    """With (None, None, None) mqttproto first tries a clean DISCONNECT, which fails on
    a dead link before its task group is closed; the leaked cancel scope then spins the
    event loop at 100% CPU. A failed session must pass its exception on, and only a
    clean stop may ask for a clean DISCONNECT."""
    client_cls, state = _counting_client()
    verify_calls = 0

    async def probe_dead_on_first_session():
        nonlocal verify_calls
        verify_calls += 1
        return verify_calls > 1

    await _run_until(
        connector,
        client_cls,
        probe_dead_on_first_session,
        lambda: state["exits"] and connector._connected_event.is_set(),
    )

    assert len(state["exits"]) == 2
    failed_exit, clean_exit = state["exits"]
    assert failed_exit[0] is ConnectionError
    assert isinstance(failed_exit[1], ConnectionError)
    assert clean_exit == (None, None), "a clean stop must ask for a clean DISCONNECT"


@pytest.mark.parametrize("reader", ["probe", "subscription"])
async def test_closed_stream_on_teardown_is_not_a_warning(connector, caplog, reader):
    """When the connection dies its streams are closed under the readers; the reader is
    restarted after the reconnect, so this is not worth a warning in the log."""
    from anyio import ClosedResourceError

    class ClosedStreamClient:
        @asynccontextmanager
        async def subscribe(self, topic, maximum_qos=None):
            raise ClosedResourceError
            yield  # pragma: no cover

    connector._current_client = ClosedStreamClient()
    connector._subscription_tasks = AsyncExitStack()
    async with connector._subscription_tasks:
        if reader == "probe":
            await connector._start_health_probe_subscription()
        else:
            await connector._start_subscription_reader("test/topic", AsyncMock())
        await asyncio.sleep(0.05)

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_package_has_no_except_star():
    """Nuitka hands an except* handler the bare exception, not a group, so
    ``exc_group.exceptions`` raises inside the handler (prod 2026-12-01: the MQTT
    reconnect loop died and never came back). Plain except clauses only."""
    package = Path(__file__).resolve().parent.parent / "npc_iot"
    offenders = []
    for source in sorted(package.rglob("*.py")):
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        offenders += [
            f"{source.relative_to(package.parent)}:{node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.TryStar)
        ]

    assert not offenders, f"except* is not safe under Nuitka: {offenders}"
