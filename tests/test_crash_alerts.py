import asyncio

from observability import recorders


def test_alert_is_sent_once_per_key_within_the_cooldown():
    recorders._last_alert_at.clear()

    assert recorders._should_alert("on_error|x|abc") is True
    assert recorders._should_alert("on_error|x|abc") is False
    assert recorders._should_alert("on_error|x|other") is True

    recorders._last_alert_at.clear()


def test_spawn_keeps_the_task_alive_until_drain_waits_for_it():
    done = []

    async def job():
        await asyncio.sleep(0)
        done.append(True)

    async def run():
        recorders.spawn(job(), name="test-job")
        await recorders.drain_background(timeout=2.0)

    asyncio.run(run())
    assert done == [True]


def test_send_crash_alert_does_nothing_without_a_webhook(monkeypatch):
    monkeypatch.delenv("WEBHOOK_SYSTEM", raising=False)
    recorders._last_alert_at.clear()

    asyncio.run(recorders.send_crash_alert("titre", "description", dedupe_key="k"))

    assert recorders._webhook_session is None
    recorders._last_alert_at.clear()
