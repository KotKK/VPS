from ipaddress import IPv4Address
import subprocess
import threading
import time

from gateway.app.exit_store import ExitRepository, ExitStatus
from gateway.app.health import ExitProbe
from gateway.app.health_monitor import (
    ExitHealthMonitor,
    HealthStateRepository,
    SubprocessExitProbe,
)
from gateway.app.notifications import (
    NotificationOutbox,
    NotificationService,
    TelegramSender,
)


class RecordingSender:
    def __init__(self, succeeds=True):
        self.succeeds = succeeds
        self.calls = []

    def send(self, text, interfaces):
        self.calls.append((text, tuple(interfaces)))
        return self.succeeds and bool(interfaces)


class MutableProbe:
    def __init__(self, results):
        self.results = results

    def probe(self, record):
        return self.results[record.id]


class InterfaceRunner:
    def __init__(self):
        self.calls = []

    def __call__(self, args):
        self.calls.append(tuple(args))
        if args[0] == "curl" and args[args.index("--interface") + 1] == "awg-uplink":
            raise RuntimeError("first exit is down")


class BlockingSender:
    def __init__(self):
        self.calls = 0
        self.entered = threading.Event()
        self.release = threading.Event()

    def send(self, text, interfaces):
        self.calls += 1
        self.entered.set()
        self.release.wait(timeout=2)
        return True


def ready_exit(repository, name, address):
    record = repository.create(name, IPv4Address(address))
    return repository.set_stage(record.id, ExitStatus.READY, "ready")


def test_subprocess_probe_retries_a_transient_internet_failure(tmp_path, monkeypatch):
    exits = ExitRepository(tmp_path / "exits.sqlite3")
    record = ready_exit(exits, "Helsinki", "203.0.113.3")
    calls = []

    def run(args, **kwargs):
        calls.append(tuple(args))
        if args[0] == "awg":
            return type("Result", (), {"stdout": f"peer {int(time.time())}\n"})()
        if sum(call[0] == "curl" for call in calls) < 3:
            raise subprocess.CalledProcessError(28, args)
        return type("Result", (), {"stdout": "203.0.113.3"})()

    monkeypatch.setattr("gateway.app.health_monitor.subprocess.run", run)

    result = SubprocessExitProbe(internet_attempts=3, retry_delay=0).probe(record)

    assert result == ExitProbe(True, "ok")
    assert sum(call[0] == "curl" for call in calls) == 3


def test_subprocess_probe_reports_outage_after_all_retries_fail(tmp_path, monkeypatch):
    exits = ExitRepository(tmp_path / "exits.sqlite3")
    record = ready_exit(exits, "Helsinki", "203.0.113.3")
    calls = []

    def run(args, **kwargs):
        calls.append(tuple(args))
        if args[0] == "awg":
            return type("Result", (), {"stdout": f"peer {int(time.time())}\n"})()
        raise subprocess.CalledProcessError(28, args)

    monkeypatch.setattr("gateway.app.health_monitor.subprocess.run", run)

    result = SubprocessExitProbe(internet_attempts=3, retry_delay=0).probe(record)

    assert result == ExitProbe(False, "нет доступа в интернет")
    curl_calls = [call for call in calls if call[0] == "curl"]
    assert len(curl_calls) == 3
    assert len({call[-1] for call in curl_calls}) == 3


def test_notification_outbox_keeps_message_until_a_vpn_exit_can_deliver_it(tmp_path):
    outbox = NotificationOutbox(tmp_path / "notifications.sqlite3")
    sender = RecordingSender()
    notifications = NotificationService(outbox, sender)

    notifications.notify("Все VPS недоступны", ())

    assert [message.text for message in outbox.pending()] == [
        "Все VPS недоступны"
    ]
    assert sender.calls == []

    notifications.flush(("awg-uplink-2",))

    assert sender.calls == [
        ("Все VPS недоступны", ("awg-uplink-2",))
    ]
    assert outbox.pending() == []


def test_telegram_sender_switches_routes_and_falls_back_to_a_healthy_exit():
    runner = InterfaceRunner()
    sender = TelegramSender("token", "chat", runner=runner)

    delivered = sender.send("VPS down", ("awg-uplink", "awg-uplink-2"))

    assert delivered is True
    curl_interfaces = [
        call[call.index("--interface") + 1]
        for call in runner.calls
        if call[0] == "curl"
    ]
    assert curl_interfaces == ["awg-uplink", "awg-uplink-2"]
    assert any(
        call[:3] == ("ip", "route", "replace")
        and call[-2:] == ("dev", "awg-uplink-2")
        for call in runner.calls
    )


def test_two_processes_cannot_deliver_the_same_outbox_message_twice(tmp_path):
    database = tmp_path / "notifications.sqlite3"
    first = NotificationService(NotificationOutbox(database), BlockingSender())
    second = NotificationService(NotificationOutbox(database), first.sender)
    first.outbox.enqueue("Один алерт")

    first_thread = threading.Thread(target=first.flush, args=(("awg-uplink",),))
    second_thread = threading.Thread(target=second.flush, args=(("awg-uplink-2",),))
    first_thread.start()
    assert first.sender.entered.wait(timeout=1)
    second_thread.start()
    time.sleep(0.1)
    first.sender.release.set()
    first_thread.join(timeout=2)
    second_thread.join(timeout=2)

    assert first.sender.calls == 1
    assert first.outbox.pending() == []


def test_slow_telegram_delivery_does_not_block_new_alerts_from_being_queued(tmp_path):
    database = tmp_path / "notifications.sqlite3"
    sender = BlockingSender()
    notifications = NotificationService(NotificationOutbox(database), sender)
    notifications.outbox.enqueue("Первый алерт")
    delivery = threading.Thread(
        target=notifications.flush,
        args=(("awg-uplink",),),
    )
    delivery.start()
    assert sender.entered.wait(timeout=1)

    queued = threading.Event()

    def enqueue_second():
        NotificationOutbox(database).enqueue("Второй алерт")
        queued.set()

    enqueue = threading.Thread(target=enqueue_second)
    enqueue.start()
    queued_without_waiting_for_telegram = queued.wait(timeout=0.5)
    sender.release.set()
    delivery.join(timeout=2)
    enqueue.join(timeout=2)

    assert queued_without_waiting_for_telegram
    assert sender.calls == 2
    assert notifications.outbox.pending() == []


def test_monitor_checks_every_ready_vps_and_alerts_only_on_state_changes(tmp_path):
    exits = ExitRepository(tmp_path / "exits.sqlite3")
    first = ready_exit(exits, "Stockholm", "203.0.113.2")
    second = ready_exit(exits, "Helsinki", "203.0.113.3")
    sender = RecordingSender()
    notifications = NotificationService(
        NotificationOutbox(tmp_path / "notifications.sqlite3"), sender
    )
    probe = MutableProbe(
        {
            first.id: ExitProbe(True, "ok"),
            second.id: ExitProbe(True, "ok"),
        }
    )
    monitor = ExitHealthMonitor(
        exits,
        HealthStateRepository(tmp_path / "health.sqlite3"),
        probe,
        notifications,
    )

    monitor.run()
    assert sender.calls == []

    probe.results[first.id] = ExitProbe(False, "handshake устарел")
    monitor.run()
    monitor.run()

    assert sender.calls == [
        (
            "🔴 VPS «Stockholm» (203.0.113.2) недоступен: handshake устарел.",
            ("awg-uplink-2",),
        )
    ]

    probe.results[first.id] = ExitProbe(True, "ok")
    monitor.run()

    assert len(sender.calls) == 1
    assert monitor.states.get(first.id).value == "down"
    probe.results[first.id] = ExitProbe(False, "timeout")
    monitor.run()
    probe.results[first.id] = ExitProbe(True, "ok")
    for _ in range(2):
        monitor.states = HealthStateRepository(tmp_path / "health.sqlite3")
        monitor.run()
        assert len(sender.calls) == 1
    monitor.run()
    assert sender.calls[-1] == (
        "🟢 VPS «Stockholm» (203.0.113.2) снова работает.",
        ("awg-uplink", "awg-uplink-2"),
    )


def test_monitor_queues_outages_when_all_vps_are_down_and_sends_after_recovery(
    tmp_path,
):
    exits = ExitRepository(tmp_path / "exits.sqlite3")
    first = ready_exit(exits, "Stockholm", "203.0.113.2")
    second = ready_exit(exits, "Helsinki", "203.0.113.3")
    outbox = NotificationOutbox(tmp_path / "notifications.sqlite3")
    sender = RecordingSender()
    notifications = NotificationService(outbox, sender)
    probe = MutableProbe(
        {
            first.id: ExitProbe(True, "ok"),
            second.id: ExitProbe(True, "ok"),
        }
    )
    monitor = ExitHealthMonitor(
        exits,
        HealthStateRepository(tmp_path / "health.sqlite3"),
        probe,
        notifications,
    )
    monitor.run()

    probe.results = {
        first.id: ExitProbe(False, "timeout"),
        second.id: ExitProbe(False, "timeout"),
    }
    monitor.run()

    assert sender.calls == []
    assert len(outbox.pending()) == 2

    probe.results[first.id] = ExitProbe(True, "ok")
    monitor.run()

    assert [text for text, _interfaces in sender.calls] == [
        "🔴 VPS «Stockholm» (203.0.113.2) недоступен: timeout.",
        "🔴 VPS «Helsinki» (203.0.113.3) недоступен: timeout.",
        "🟢 VPS «Stockholm» (203.0.113.2) снова работает.",
    ]
    assert outbox.pending() == []


def test_failure_streak_migrates_existing_states_without_losing_recovery(tmp_path):
    import sqlite3
    database = tmp_path / "health.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE exit_health(exit_id TEXT PRIMARY KEY,status TEXT,recovery_streak INTEGER DEFAULT 0)")
        connection.execute("INSERT INTO exit_health VALUES ('existing','up',0)")
    states = HealthStateRepository(database)
    assert states.observe('existing', False, recovery_checks=3, failure_checks=2)[1].value == 'up'
    states = HealthStateRepository(database)
    assert states.observe('existing', False, recovery_checks=3, failure_checks=2)[1].value == 'down'
    for _ in range(2):
        assert states.observe('existing', True, recovery_checks=3, failure_checks=2)[1].value == 'down'
    assert states.observe('existing', True, recovery_checks=3, failure_checks=2)[1].value == 'up'
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT recovery_streak,failure_streak FROM exit_health WHERE exit_id='existing'").fetchone() == (0,0)


def test_unverified_new_exit_is_down_after_first_failed_https_cycle(tmp_path):
    states = HealthStateRepository(tmp_path / "health.sqlite3")
    previous, current = states.observe('new', False, recovery_checks=3, failure_checks=2)
    assert previous is None
    assert current.value == 'down'


def test_stale_tunnel_still_fails_immediately(tmp_path):
    exits = ExitRepository(tmp_path / "exits.sqlite3")
    record = ready_exit(exits, 'Helsinki', '203.0.113.3')
    states = HealthStateRepository(tmp_path / "health.sqlite3")
    from gateway.app.health import ExitStatus as HealthStatus
    states.set(record.id, HealthStatus.UP)
    sender = RecordingSender()
    outbox = NotificationOutbox(tmp_path / "notifications.sqlite3")
    monitor = ExitHealthMonitor(exits, states, MutableProbe({record.id: ExitProbe(False, 'handshake устарел')}),
                               NotificationService(outbox, sender))
    monitor.run()
    assert states.get(record.id) is HealthStatus.DOWN
    assert len(outbox.pending()) == 1


def test_all_confirmed_https_failures_recover_first_good_exit_without_delay(tmp_path):
    exits = ExitRepository(tmp_path / "exits.sqlite3")
    first = ready_exit(exits, 'first', '203.0.113.2')
    second = ready_exit(exits, 'second', '203.0.113.3')
    states = HealthStateRepository(tmp_path / "health.sqlite3")
    probe = MutableProbe({first.id: ExitProbe(True, 'ok'),second.id: ExitProbe(True, 'ok')})
    monitor = ExitHealthMonitor(exits, states, probe, NotificationService(
        NotificationOutbox(tmp_path / "notifications.sqlite3"), RecordingSender()))
    monitor.run()
    probe.results = {first.id: ExitProbe(False, 'нет доступа в интернет'),second.id: ExitProbe(False, 'нет доступа в интернет')}
    monitor.run()
    monitor.run()
    assert states.get(first.id).value == 'down'
    assert states.get(second.id).value == 'down'
    probe.results[first.id] = ExitProbe(True, 'ok')
    monitor.run()
    assert states.get(first.id).value == 'up'
    assert states.get(second.id).value == 'down'
