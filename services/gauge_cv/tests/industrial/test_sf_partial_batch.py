"""REL-01: store-and-forward over a real (local) MQTT broker that fails mid-batch.

IND-REL-002: when the broker dropped the connection after acknowledging k of n
messages of a flushed batch, the whole batch stayed pending and the k acknowledged
messages were published again on retry (duplicates). Delivery stays
at-least-once; acknowledged messages must not be re-sent, nothing may be lost,
and chronological order (seq_id) of first deliveries must hold.
"""
from __future__ import annotations

import pytest

from app import config
from app.scada_gateway import ScadaGateway
from app.store_forward import StoreAndForwardBuffer

from .mqtt_stub import MqttStubBroker


@pytest.fixture
def mqtt_env(monkeypatch):
    monkeypatch.setattr(config, "MQTT_ENABLED", True)
    monkeypatch.setattr(config, "MQTT_HOST", "127.0.0.1")
    monkeypatch.setattr(config, "MQTT_TLS", False)
    monkeypatch.setattr(config, "MQTT_QOS", 1)
    monkeypatch.setattr(config, "MQTT_ACK_TIMEOUT", 0.5)
    monkeypatch.setattr(config, "MQTT_MAX_RETRIES", 1)
    monkeypatch.setattr(config, "SF_BATCH_SIZE", 40)
    monkeypatch.setattr(config, "SF_BATCH_DELAY_S", 0.0)
    return monkeypatch


async def _run_scenario(tmp_path, mqtt_env, *, fail_after=None, lose_ack_after=None, n=100):
    broker = MqttStubBroker()
    port = await broker.start()
    mqtt_env.setattr(config, "MQTT_PORT", port)
    gw = ScadaGateway()
    sf = StoreAndForwardBuffer(db_path=tmp_path / "sf.db")
    sf.configure(deliver_cb=gw.deliver_batch)
    await sf.init()
    try:
        await sf.set_outage(True, "test outage")
        uuids = []
        for i in range(n):
            r = await sf.enqueue(channel_id="ch-1", payload_type="telemetry", payload={"i": i})
            uuids.append(r["event_uuid"])
        broker.fail_after = fail_after
        broker.lose_ack_after = lose_ack_after
        # restore the link without the background recover task racing the explicit flushes
        sf._outage_active = False
        for _ in range(20):
            await sf.flush_pending(max_batches=10)
            if await sf.pending_count() == 0:
                break
        pending = await sf.pending_count()
        recv_uuids = [m["payload"]["event_uuid"] for m in broker.received]
        first_seen: list[int] = []
        seen = set()
        for m in broker.received:
            u = m["payload"]["event_uuid"]
            if u not in seen:
                seen.add(u)
                first_seen.append(m["payload"]["seq_id"])
        return {
            "pending": pending,
            "received": len(recv_uuids),
            "unique": len(set(recv_uuids)),
            "duplicates": len(recv_uuids) - len(set(recv_uuids)),
            "lost": len(set(uuids) - set(recv_uuids)),
            "order_ok": first_seen == sorted(first_seen),
        }
    finally:
        await sf.close()
        await gw.stop()
        await broker.stop()


@pytest.mark.asyncio
async def test_broker_crash_mid_batch_no_duplicates_no_loss(tmp_path, mqtt_env):
    res = await _run_scenario(tmp_path, mqtt_env, fail_after=25)
    assert res["pending"] == 0 and res["lost"] == 0, res
    assert res["order_ok"], res
    assert res["duplicates"] == 0, res


@pytest.mark.asyncio
async def test_lost_puback_is_at_least_once_with_single_duplicate(tmp_path, mqtt_env):
    res = await _run_scenario(tmp_path, mqtt_env, lose_ack_after=10)
    assert res["pending"] == 0 and res["lost"] == 0, res
    # the message whose PUBACK was lost is legitimately re-sent once (dedup key: event_uuid)
    assert res["duplicates"] == 1, res
    assert res["order_ok"], res
