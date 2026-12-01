import json
import re
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from serial import SerialException

import serial_bridge.hub as hub_module
from serial_bridge.config import Config, DEFAULT_LIVE_DIR, SlotDecision, SlotPolicy
from serial_bridge.constants import TAIL_DEFAULT_N, TAIL_MAX_N
from serial_bridge.hub import Hub
from serial_bridge.hub.queue import ExecSpec


def make_config(path=Path("serial_bridge.json"), live_dir=None):
    kwargs = {
        "slots": [
            {"name": "linux", "title": "Linux", "com": "COM3", "baud": 115200},
            {"name": "rtos", "title": "RTOS", "com": "COM6", "baud": 115200},
        ],
        "path": path,
    }
    if live_dir is not None:
        kwargs["live_dir"] = live_dir
    return Config(**kwargs)


def make_one_slot_config(path=Path("serial_bridge.json"), live_dir=None):
    kwargs = {
        "slots": [
            {"name": "linux", "title": "Linux", "com": "COM3", "baud": 115200},
        ],
        "path": path,
    }
    if live_dir is not None:
        kwargs["live_dir"] = live_dir
    return Config(**kwargs)

class FakePortWorker:
    instances = []
    fail_ports: set[str] = set()

    def __init__(self, name, port, baud, hub_ref):
        self.name = name
        self.port = port
        self.baud = baud
        self.hub = hub_ref
        self.is_open = False
        self.lost = False
        self.sent = []
        self.closed = False
        self.events = []
        self.is_busy = False
        self.__class__.instances.append(self)

    def open(self):
        if self.port in self.fail_ports:
            raise SerialException(f"{self.port} busy")
        self.is_open = True

    def start(self):
        pass

    def close(self):
        self.events.append(("close", self.hub.mode))
        self.closed = True
        self.is_open = False

    def abort_agent_work(self):
        self.events.append(("abort", self.hub.mode))

    def send(self, cmd, who="user", raw=None):
        self.sent.append((cmd, who, raw))


class WorkerHub:
    def __init__(self, fail_tx_log=False):
        self.fail_tx_log = fail_tx_log

    def append_log(self, target, direction, text, who=""):
        if direction == "W" and self.fail_tx_log:
            self.fail_tx_log = False
            raise RuntimeError("TX log failed")

    def port_lost(self, target):
        pass

    def observe_rx(self, target, chunk):
        pass

    def clear_readiness(self, target):
        pass


class FakeSerial:
    def __init__(self, events=None, fail_stage=None):
        self.events = events if events is not None else []
        self.fail_stage = fail_stage
        self.is_open = True
        self.second_write_started = threading.Event()
        self.writes = []

    def write(self, raw):
        self.events.append("write")
        self.writes.append(raw)
        if raw.startswith(b"second"):
            self.second_write_started.set()
        if self.fail_stage == "write":
            self.fail_stage = None
            raise RuntimeError("write failed")

    def flush(self):
        if self.fail_stage == "flush":
            self.fail_stage = None
            raise RuntimeError("flush failed")

    def read(self, size):
        return b""

    def close(self):
        self.is_open = False


class PausingAbortEvent:
    def __init__(self):
        self._set = False
        self.checked = threading.Event()
        self.release_check = threading.Event()

    def is_set(self):
        snapshot = self._set
        self.checked.set()
        self.release_check.wait(1)
        return snapshot

    def set(self):
        self._set = True


class TargetQueueTest(unittest.TestCase):
    def test_agent_writes_are_fifo(self):
        queue = hub_module.TargetQueue()

        first = queue.enqueue("first", "agent")
        second = queue.enqueue("second", "agent")

        self.assertIs(first, queue.next_write())
        queue.complete(first)
        self.assertIs(second, queue.next_write())

    def test_operator_write_barges_ahead_of_queued_agent_writes(self):
        queue = hub_module.TargetQueue()

        first = queue.enqueue("first", "agent")
        queue.enqueue("second", "agent")
        operator = queue.enqueue("interrupt", "user")

        self.assertIs(operator, queue.next_write())
        queue.complete(operator)
        self.assertIs(first, queue.next_write())

    def test_abort_marks_active_and_queued_agent_work(self):
        queue = hub_module.TargetQueue()
        active = queue.enqueue("active", "agent")
        queued = queue.enqueue("queued", "agent")
        operator = queue.enqueue("operator", "operator")
        self.assertIs(operator, queue.next_write())
        queue.complete(operator)
        self.assertIs(active, queue.next_write())

        queue.abort_agents()

        self.assertTrue(active.aborted.is_set())
        self.assertTrue(queued.aborted.is_set())
        self.assertIsNone(queue.next_write())

    def test_raw_send_keeps_fifo_order_with_exec(self):
        queue = hub_module.TargetQueue()

        text = queue.enqueue("first", "agent")
        execution = queue.enqueue_exec("linux", "show")
        raw = queue.enqueue("", "agent", raw=b"\x03")

        self.assertIs(text, queue.next_write())
        queue.complete(text)
        self.assertIs(execution, queue.next_write())
        queue.complete(execution)
        self.assertIs(raw, queue.next_write())
        self.assertEqual(b"\x03", raw.raw)


class PortWorkerTest(unittest.TestCase):
    def test_raw_send_writes_exact_bytes_without_line_ending(self):
        worker = hub_module.PortWorker("linux", "COM3", 115200, WorkerHub())
        serial = FakeSerial()
        worker._ser = serial
        request = worker._tx.enqueue("", "agent", raw=b"\x03")
        self.assertIs(request, worker._tx.next_write())

        worker._write_request(request)

        self.assertEqual([b"\x03"], serial.writes)

    def test_crt_abort_linearizes_before_any_subsequent_agent_write(self):
        events = []
        worker = hub_module.PortWorker("linux", "COM3", 115200, WorkerHub())
        serial = FakeSerial(events)
        worker._ser = serial
        worker.is_open = True
        request = worker._tx.enqueue("agent command", "agent")
        request.aborted = PausingAbortEvent()
        worker.start()

        try:
            self.assertTrue(request.aborted.checked.wait(1))
            abort_done = threading.Event()

            def abort():
                worker.abort_agent_work()
                events.append("abort returned")
                abort_done.set()

            abort_thread = threading.Thread(target=abort)
            abort_thread.start()
            abort_done.wait(0.1)
            request.aborted.release_check.set()
            abort_thread.join(1)

            self.assertTrue(abort_done.is_set())
            if "write" in events:
                self.assertLess(events.index("write"), events.index("abort returned"))
        finally:
            request.aborted.release_check.set()
            worker.close()

    def test_tx_failures_do_not_stall_agent_fifo(self):
        for fail_stage in ("write", "flush", "log"):
            with self.subTest(fail_stage=fail_stage):
                hub = WorkerHub(fail_tx_log=fail_stage == "log")
                worker = hub_module.PortWorker("linux", "COM3", 115200, hub)
                serial = FakeSerial(fail_stage=None if fail_stage == "log" else fail_stage)
                worker._ser = serial
                worker.is_open = True
                worker.send("first", who="agent")
                worker.send("second", who="agent")
                worker.start()

                try:
                    self.assertTrue(serial.second_write_started.wait(1))
                finally:
                    worker.close()


class HubTest(unittest.TestCase):
    def setUp(self):
        FakePortWorker.instances.clear()

    def test_update_slots_asks_slot_policy_with_current_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            hub = Hub(make_config(Path(temp_dir) / "serial_bridge.json"))
            slots = [dict(slot) for slot in hub.config.slots]
            decision = SlotDecision(
                allowed=False,
                title_only=True,
                error="blocked by test policy",
            )

            with patch.object(SlotPolicy, "decide", return_value=decision) as decide:
                result = hub.update_slots(slots)

        self.assertEqual({"ok": False, "error": "blocked by test policy"}, result)
        decide.assert_called_once_with(
            slots,
            live_dir=None,
            mode="crt",
            has_workers=False,
        )

    def test_bridge_mode_facade_delegates_to_mode_transition(self):
        hub = Hub(make_config())
        transition = Mock()
        transition.start_bridge.return_value = {"start": "delegated"}
        transition.stop_bridge.return_value = {"stop": "delegated"}
        hub._mode_transition = transition

        start_result = hub.start_bridge()
        stop_result = hub.stop_bridge(quiet=True)

        self.assertEqual({"start": "delegated"}, start_result)
        self.assertEqual({"stop": "delegated"}, stop_result)
        transition.start_bridge.assert_called_once_with()
        transition.stop_bridge.assert_called_once_with(True)

    def test_starts_in_crt_mode_without_opening_ports(self):
        hub = Hub(make_config())

        self.assertEqual("crt", hub.status()["mode"])
        self.assertEqual({}, hub.workers)
        self.assertFalse(hub.status()["ports"]["linux"]["open"])
        self.assertFalse(hub.status()["ports"]["rtos"]["open"])

    def test_resolve_target_normalizes_case_and_rejects_unknown(self):
        hub = Hub(make_config())

        self.assertEqual(("linux", None), hub.resolve_target("dut", "Linux"))
        self.assertEqual(("rtos", None), hub.resolve_target("dut", "  RTOS  "))
        name, error = hub.resolve_target("dut", "Missing")
        self.assertEqual("missing", name)
        self.assertIn("unknown target 'missing'", error)
        self.assertEqual(
            (None, "target must be a Target Name string"),
            hub.resolve_target("dut", 42),
        )

    def test_status_and_bridge_use_configured_port_bindings(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            config = Config(
                slots=[
                    {"name": "linux", "title": "Linux", "com": "COM8", "baud": 57600},
                    {"name": "rtos", "title": "RTOS", "com": "COM9", "baud": 230400},
                ],
                path=live / "serial_bridge.json",
                live_dir=live,
            )
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(config)

                self.assertEqual("linux", hub.status()["ports"]["linux"]["name"])
                self.assertEqual("Linux", hub.status()["ports"]["linux"]["title"])
                self.assertEqual("COM8", hub.status()["ports"]["linux"]["com"])
                self.assertEqual(57600, hub.status()["ports"]["linux"]["baud"])
                self.assertEqual("COM9", hub.status()["ports"]["rtos"]["com"])
                self.assertEqual(230400, hub.status()["ports"]["rtos"]["baud"])

                hub.start_bridge()

                self.assertEqual(
                    [("linux", "COM8", 57600), ("rtos", "COM9", 230400)],
                    [
                        (worker.name, worker.port, worker.baud)
                        for worker in FakePortWorker.instances
                    ],
                )
                self.assertFalse(hub.status()["ports"]["linux"]["busy"])
                hub.workers["linux"].is_busy = True
                self.assertTrue(hub.status()["ports"]["linux"]["busy"])

    def test_status_reads_a_consistent_worker_snapshot(self):
        class ClearingWorkers(dict):
            """Mimics stop_bridge() clearing workers between two reads."""

            def __contains__(self, key):
                present = super().__contains__(key)
                self.clear()
                return present

        hub = Hub(make_config())
        worker = FakePortWorker("linux", "COM3", 115200, hub)
        worker.is_open = True
        hub.workers = ClearingWorkers(linux=worker)

        status = hub.status()

        self.assertTrue(status["ports"]["linux"]["open"])
        self.assertFalse(status["ports"]["rtos"]["open"])

    def test_status_surfaces_config_warning(self):
        config = Config(
            slots=[
                {"name": "linux", "title": "Linux", "com": "COM3", "baud": 115200},
                {"name": "rtos", "title": "RTOS", "com": "COM6", "baud": 115200},
            ],
            path=Path("serial_bridge.json"),
            warning="Could not load config serial_bridge.json: invalid JSON",
        )

        status = Hub(config).status()

        self.assertEqual(config.warning, status["config_warning"])

    def test_port_lost_broadcasts_status_and_keeps_bridge_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
                hub.start_bridge()
                events = []
                hub.emit = events.append
                hub.workers["linux"].is_open = False
                hub.workers["linux"].lost = True
                hub.port_lost("linux")
            self.assertEqual("bridge", hub.mode)
            self.assertEqual("status", events[-1]["type"])

    def test_port_lost_survives_status_file_write_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
                hub.start_bridge()
                events = []
                hub.emit = events.append
                with patch.object(
                    hub._mode_transition,
                    "write_bridge_status",
                    side_effect=OSError("disk full"),
                ):
                    hub.port_lost("linux")
            self.assertEqual("status", events[-1]["type"])

    def _bridge_hub(self, temp_dir):
        live = Path(temp_dir)
        return Hub(make_config(live / "serial_bridge.json", live_dir=live))

    def test_partial_open_failure_stays_in_bridge_and_reports_each_target(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            FakePortWorker.fail_ports = {"COM6"}
            self.addCleanup(setattr, FakePortWorker, "fail_ports", set())
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._bridge_hub(temp_dir)
                result = hub.start_bridge()
                status = hub.status()
            self.assertTrue(result["ok"])
            self.assertEqual("bridge", result["mode"])
            self.assertFalse(result["all_open"])
            self.assertTrue(result["ports"]["linux"]["open"])
            self.assertFalse(result["ports"]["rtos"]["open"])
            self.assertIn("COM6", result["ports"]["rtos"]["error"])
            self.assertEqual("bridge", hub.mode)
            self.assertEqual("open", status["ports"]["linux"]["port_state"])
            self.assertEqual("closed", status["ports"]["rtos"]["port_state"])
            self.assertIn("COM6", status["ports"]["rtos"]["open_error"])

    def test_all_ports_failing_still_reports_bridge_mode_with_all_closed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            FakePortWorker.fail_ports = {"COM3", "COM6"}
            self.addCleanup(setattr, FakePortWorker, "fail_ports", set())
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._bridge_hub(temp_dir)
                result = hub.start_bridge()
            self.assertEqual("bridge", result["mode"])
            self.assertFalse(any(p["open"] for p in result["ports"].values()))
            self.assertEqual("bridge", hub.mode)

    def _first_start_with_rtos_failing(self, hub):
        FakePortWorker.fail_ports = {"COM6"}
        self.addCleanup(setattr, FakePortWorker, "fail_ports", set())
        hub.start_bridge()
        FakePortWorker.fail_ports = set()

    def test_repeat_bridge_request_reopens_only_missing_targets(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._bridge_hub(temp_dir)
                self._first_start_with_rtos_failing(hub)
                linux = hub.workers["linux"]
                log = hub.ports["linux"]["log"]
                result = hub.start_bridge()
                status = hub.status()
            self.assertIs(linux, hub.workers["linux"])
            self.assertEqual([], linux.events)
            self.assertFalse(linux.closed)
            self.assertEqual(log, hub.ports["linux"]["log"])
            self.assertTrue(hub.workers["rtos"].is_open)
            self.assertTrue(result["all_open"])
            self.assertEqual(
                {"linux": {"open": True}, "rtos": {"open": True}}, result["ports"]
            )
            self.assertEqual({}, hub.open_errors)
            self.assertNotIn("open_error", status["ports"]["rtos"])

    def test_repeat_bridge_request_replaces_lost_worker_only(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._bridge_hub(temp_dir)
                hub.start_bridge()
                old_linux = hub.workers["linux"]
                rtos = hub.workers["rtos"]
                old_linux.is_open = False
                old_linux.lost = True
                result = hub.start_bridge()
            self.assertIsNot(old_linux, hub.workers["linux"])
            self.assertTrue(hub.workers["linux"].is_open)
            self.assertTrue(old_linux.closed)
            self.assertIs(rtos, hub.workers["rtos"])
            self.assertEqual([], rtos.events)
            self.assertTrue(result["all_open"])

    def test_repeat_bridge_request_failing_again_keeps_error_and_healthy_targets(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._bridge_hub(temp_dir)
                self._first_start_with_rtos_failing(hub)
                FakePortWorker.fail_ports = {"COM6"}
                linux = hub.workers["linux"]
                result = hub.start_bridge()
                status = hub.status()
            self.assertIs(linux, hub.workers["linux"])
            self.assertEqual([], linux.events)
            self.assertFalse(result["all_open"])
            self.assertEqual({"open": True}, result["ports"]["linux"])
            self.assertFalse(result["ports"]["rtos"]["open"])
            self.assertIn("COM6", status["ports"]["rtos"]["open_error"])
            self.assertEqual("bridge", hub.mode)

    def test_stop_bridge_after_retry_releases_everything(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._bridge_hub(temp_dir)
                self._first_start_with_rtos_failing(hub)
                hub.start_bridge()
                workers = list(hub.workers.values())
                hub.stop_bridge()
            self.assertEqual("crt", hub.mode)
            self.assertEqual({}, hub.workers)
            self.assertTrue(all(w.closed for w in workers))

    def test_lost_port_state(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._bridge_hub(temp_dir)
                hub.start_bridge()
                hub.workers["linux"].is_open = False
                hub.workers["linux"].lost = True
                self.assertEqual("lost", hub.status()["ports"]["linux"]["port_state"])
                hub.stop_bridge()
                self.assertEqual("closed", hub.status()["ports"]["linux"]["port_state"])

    def test_bridge_mode_opens_sends_and_releases_both_targets(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))

                self.assertEqual(
                    {
                        "ok": True,
                        "mode": "bridge",
                        "all_open": True,
                        "ports": {"linux": {"open": True}, "rtos": {"open": True}},
                    },
                    hub.start_bridge(),
                )
                self.assertEqual(
                    {
                        "ok": True,
                        "target": "linux",
                        "dut": "dut",
                        "cmd": "uname -a",
                        "who": "agent",
                    },
                    hub.send("dut", "linux", "uname -a", who="agent"),
                )
                self.assertEqual([("uname -a", "agent", None)], hub.workers["linux"].sent)

                self.assertEqual(
                    {"ok": True, "mode": "crt"},
                    hub.stop_bridge(),
                )
                self.assertEqual({}, hub.workers)
                self.assertTrue(all(worker.closed for worker in FakePortWorker.instances))
                self.assertTrue(
                    all(
                        worker.events == [("abort", "crt"), ("close", "crt")]
                        for worker in FakePortWorker.instances
                    )
                )

    def test_invalid_raw_hex_is_rejected_without_enqueue(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
                hub.start_bridge()

                result = hub.send("dut", "linux", raw_hex="not hex", who="agent")

                self.assertFalse(result["ok"])
                self.assertIn("hex", result["error"].lower())
                self.assertEqual([], hub.workers["linux"].sent)

    def test_stop_bridge_cannot_miss_concurrent_send_enqueue(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
            worker = FakePortWorker("linux", "COM3", 115200, hub)
            worker.is_open = True
            hub.mode = "bridge"
            hub.workers["linux"] = worker
            enqueue_entered = threading.Event()
            release_enqueue = threading.Event()
            stop_finished = threading.Event()

            def pausing_send(cmd, who="user", raw=None):
                enqueue_entered.set()
                release_enqueue.wait(1)
                worker.sent.append((cmd, who, raw))

            def abort_agent_work():
                worker.sent.clear()

            worker.send = pausing_send
            worker.abort_agent_work = abort_agent_work
            result = {}
            send_thread = threading.Thread(
                target=lambda: result.update(hub.send("dut", "linux", "show", who="agent")),
                daemon=True,
            )
            stop_thread = threading.Thread(
                target=lambda: (hub.stop_bridge(), stop_finished.set()),
                daemon=True,
            )

            with patch.object(hub_module, "PortWorker", FakePortWorker):
                send_thread.start()
                self.assertTrue(enqueue_entered.wait(1))
                stop_thread.start()
                self.assertFalse(stop_finished.wait(0.1))
                release_enqueue.set()
                stop_thread.join(1)
                send_thread.join(1)

            self.assertFalse(send_thread.is_alive())
            self.assertFalse(stop_thread.is_alive())
            self.assertTrue(result["ok"])
            self.assertEqual([], worker.sent)

    def test_binding_update_waits_for_start_and_is_rejected_after_open(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            open_entered = threading.Event()
            release_open = threading.Event()
            update_finished = threading.Event()

            class PausingOpenWorker(FakePortWorker):
                def open(self):
                    open_entered.set()
                    release_open.wait(1)
                    super().open()

            hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
            start_result = {}
            update_result = {}
            start_thread = threading.Thread(
                target=lambda: start_result.update(hub.start_bridge()),
                daemon=True,
            )
            update_thread = threading.Thread(
                target=lambda: (
                    update_result.update(
                        hub.update_slots(
                            [
                                {
                                    "name": "linux",
                                    "title": "Linux",
                                    "com": "COM8",
                                    "baud": 57600,
                                },
                                {
                                    "name": "rtos",
                                    "title": "RTOS",
                                    "com": "COM9",
                                    "baud": 230400,
                                },
                            ]
                        )
                    ),
                    update_finished.set(),
                ),
                daemon=True,
            )

            with (
                patch.object(hub_module, "PortWorker", PausingOpenWorker),
            ):
                start_thread.start()
                self.assertTrue(open_entered.wait(1))
                update_thread.start()
                self.assertFalse(update_finished.wait(0.1))
                release_open.set()
                start_thread.join(1)
                update_thread.join(1)

            self.assertFalse(start_thread.is_alive())
            self.assertFalse(update_thread.is_alive())
            self.assertTrue(start_result["ok"])
            self.assertFalse(update_result["ok"])
            self.assertEqual("COM3", hub.ports["linux"]["com"])
            self.assertFalse((live / "serial_bridge.json").exists())

    def test_binding_update_waits_until_stop_finishes_closing_ports(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
            worker = FakePortWorker("linux", "COM3", 115200, hub)
            worker.is_open = True
            hub.mode = "bridge"
            hub.workers["linux"] = worker
            close_entered = threading.Event()
            release_close = threading.Event()
            update_finished = threading.Event()
            original_close = worker.close

            def pausing_close():
                close_entered.set()
                release_close.wait(1)
                original_close()

            worker.close = pausing_close
            update_result = {}
            stop_thread = threading.Thread(target=hub.stop_bridge, daemon=True)
            update_thread = threading.Thread(
                target=lambda: (
                    update_result.update(
                        hub.update_slots(
                            [
                                {
                                    "name": "linux",
                                    "title": "Linux",
                                    "com": "COM8",
                                    "baud": 57600,
                                },
                                {
                                    "name": "rtos",
                                    "title": "RTOS",
                                    "com": "COM9",
                                    "baud": 230400,
                                },
                            ]
                        )
                    ),
                    update_finished.set(),
                ),
                daemon=True,
            )

            stop_thread.start()
            self.assertTrue(close_entered.wait(1))
            update_thread.start()
            self.assertFalse(update_finished.wait(0.1))
            self.assertFalse((live / "serial_bridge.json").exists())
            release_close.set()
            stop_thread.join(1)
            update_thread.join(1)

            self.assertFalse(stop_thread.is_alive())
            self.assertFalse(update_thread.is_alive())
            self.assertTrue(worker.closed)
            self.assertTrue(update_result["ok"])
            self.assertEqual("COM8", hub.ports["linux"]["com"])

    def test_rename_uses_new_name_on_next_bridge_and_leaves_old_log(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
                session_time = datetime(2026, 8, 18, 15, 4, 5)
                with patch.object(hub_module, "datetime") as mock_dt:
                    mock_dt.now.return_value = session_time
                    hub.start_bridge()
                old_log = live / "dut-linux-2026-08-18-150405.log"
                hub.append_log("linux", "R", "before rename")
                self.assertTrue(old_log.is_file())
                hub.stop_bridge()

                result = hub.update_slots(
                    [
                        {
                            "name": "embedded",
                            "title": "Embedded Linux",
                            "com": "COM3",
                            "baud": 115200,
                        },
                        {
                            "name": "rtos",
                            "title": "RTOS",
                            "com": "COM6",
                            "baud": 115200,
                        },
                    ]
                )

                self.assertTrue(result["ok"])
                self.assertNotIn("linux", hub.ports)
                self.assertIn("embedded", hub.ports)
                self.assertTrue(old_log.is_file())
                self.assertIn("before rename", old_log.read_text(encoding="utf-8"))

                with patch.object(hub_module, "datetime") as mock_dt:
                    mock_dt.now.return_value = datetime(2026, 8, 18, 16, 0, 0)
                    hub.start_bridge()
                new_log = live / "dut-embedded-2026-08-18-160000.log"
                hub.append_log("embedded", "R", "after rename")
                self.assertTrue(new_log.is_file())
                self.assertIn("after rename", new_log.read_text(encoding="utf-8"))

    def test_display_title_can_change_in_bridge_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
                hub.start_bridge()
                result = hub.update_slots(
                    [
                        {
                            "name": "linux",
                            "title": "Main Console",
                            "com": "COM3",
                            "baud": 115200,
                        },
                        {
                            "name": "rtos",
                            "title": "RTOS",
                            "com": "COM6",
                            "baud": 115200,
                        },
                    ]
                )

                self.assertTrue(result["ok"])
                self.assertEqual(
                    "Main Console",
                    hub.status()["ports"]["linux"]["title"],
                )

    def test_port_binding_changes_rejected_in_bridge_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
                hub.start_bridge()
                result = hub.update_slots(
                    [
                        {
                            "name": "linux",
                            "title": "Linux",
                            "com": "COM8",
                            "baud": 115200,
                        },
                        {
                            "name": "rtos",
                            "title": "RTOS",
                            "com": "COM6",
                            "baud": 115200,
                        },
                    ]
                )

                self.assertFalse(result["ok"])
                self.assertEqual("COM3", hub.ports["linux"]["com"])

    def test_update_slots_can_drop_to_one_target_in_crt(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            hub = Hub(make_config(Path(temp_dir) / "serial_bridge.json"))
            one = [dict(hub.config.slots[0])]

            result = hub.update_slots(one)

        self.assertTrue(result["ok"])
        self.assertEqual(["linux"], list(hub.ports))
        self.assertNotIn("rtos", hub.status()["ports"])
        self.assertEqual("rtos", hub.status()["add_defaults"]["name"])

    def test_update_slots_can_add_second_target_in_crt(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            hub = Hub(make_one_slot_config(Path(temp_dir) / "serial_bridge.json"))
            two = [
                dict(hub.config.slots[0]),
                {"name": "rtos", "title": "RTOS", "com": "COM6", "baud": 115200},
            ]

            result = hub.update_slots(two)

        self.assertTrue(result["ok"])
        self.assertEqual({"linux", "rtos"}, set(hub.ports))
        self.assertIsNone(hub.status().get("add_defaults"))

    def test_update_slots_keeps_remaining_target_log_when_removing_other(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            hub = Hub(make_config(Path(temp_dir) / "serial_bridge.json"))
            hub.ports["rtos"]["log"] = str(Path(temp_dir) / "rtos-session.log")
            one = [dict(hub.config.slots[1])]

            result = hub.update_slots(one)

        self.assertTrue(result["ok"])
        self.assertEqual(["rtos"], list(hub.ports))
        self.assertEqual(
            str(Path(temp_dir) / "rtos-session.log"),
            hub.ports["rtos"]["log"],
        )

    def test_update_slots_rejects_count_change_in_bridge_mode(self):
        hub = Hub(make_config())
        hub.mode = "bridge"
        hub.workers["linux"] = object()

        result = hub.update_slots([dict(hub.config.slots[0])])

        self.assertFalse(result["ok"])
        self.assertEqual(
            "Port Bindings can only be changed in CRT Mode", result["error"]
        )
        self.assertEqual(2, len(hub.ports))

    def test_one_target_bridge_system_line_says_the_stream(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_one_slot_config(live / "serial_bridge.json", live_dir=live))
                emitted = []
                with patch.object(hub, "emit", emitted.append):
                    hub.start_bridge()

                self.assertEqual(1, len(FakePortWorker.instances))
                system_texts = [
                    msg["text"]
                    for msg in emitted
                    if msg.get("type") == "system"
                ]
                self.assertTrue(
                    any("the stream" in text and "both streams" not in text for text in system_texts)
                )

    def test_set_target_prompt_validates_persists_and_reports(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
            bad = hub.set_target_prompt("dut", "linux", "(")
            self.assertFalse(bad["ok"])
            self.assertEqual("", hub.status()["ports"]["linux"]["target_prompt"])
            good = hub.set_target_prompt("dut", "linux", r"# $")
            self.assertTrue(good["ok"])
            self.assertEqual(r"# $", hub.status()["ports"]["linux"]["target_prompt"])
            saved = json.loads((live / "serial_bridge.json").read_text(encoding="utf-8"))
            self.assertEqual({"linux": r"# $"}, saved["duts"][0]["target_prompts"])
            self.assertFalse(hub.set_target_prompt("dut", "nope", "x")["ok"])
            self.assertTrue(hub.set_target_prompt("dut", "linux", "")["ok"])
            self.assertEqual("", hub.status()["ports"]["linux"]["target_prompt"])

    def test_status_shell_ready_then_cleared_by_each_freshness_event(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
                hub.set_target_prompt("dut", "linux", r"# $")
                hub.start_bridge()
                self.assertEqual("unknown", hub.status()["ports"]["linux"]["shell"])

                hub.observe_rx("linux", b"root@dev:~# ")
                port = hub.status()["ports"]["linux"]
                self.assertEqual("ready", port["shell"])
                self.assertIsNotNone(port["shell_observed_at"])

                hub.clear_readiness("linux")  # a send
                self.assertEqual("unknown", hub.status()["ports"]["linux"]["shell"])

                hub.observe_rx("linux", b"# ")
                hub.port_lost("linux")
                self.assertEqual("unknown", hub.status()["ports"]["linux"]["shell"])

                hub.observe_rx("linux", b"# ")
                hub.stop_bridge()
                self.assertEqual("unknown", hub.status()["ports"]["linux"]["shell"])

                hub.start_bridge()
                self.assertEqual("unknown", hub.status()["ports"]["linux"]["shell"])

                hub.set_target_prompt("dut", "linux", r"\$ $")
                hub.observe_rx("linux", b"$ ")
                self.assertEqual("ready", hub.status()["ports"]["linux"]["shell"])
                hub.set_target_prompt("dut", "linux", r"\$ $")
                self.assertEqual("unknown", hub.status()["ports"]["linux"]["shell"])

    def test_hub_send_clears_readiness(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
                hub.set_target_prompt("dut", "linux", r"# $")
                hub.start_bridge()
                hub.observe_rx("linux", b"# ")
                hub.send("dut", "linux", "ls", who="user")
                self.assertEqual("unknown", hub.status()["ports"]["linux"]["shell"])

    def test_saving_port_bindings_preserves_target_prompts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            path = live / "serial_bridge.json"
            hub = Hub(make_config(path, live_dir=live))
            self.assertTrue(hub.set_target_prompt("dut", "linux", r"# $")["ok"])
            result = hub.update_slots(
                [
                    {"name": "linux", "title": "Linux", "com": "COM8", "baud": 57600},
                    {"name": "rtos", "title": "RTOS", "com": "COM9", "baud": 115200},
                ]
            )
            self.assertTrue(result["ok"])
            self.assertEqual(r"# $", hub.status()["ports"]["linux"]["target_prompt"])
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual({"linux": r"# $"}, saved["duts"][0]["target_prompts"])

    def _perm_hub(self, temp_dir):
        live = Path(temp_dir)
        return Hub(make_config(live / "serial_bridge.json", live_dir=live))

    def test_agent_bridge_retry_leaves_healthy_worker_untouched(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._bridge_hub(temp_dir)
                self._first_start_with_rtos_failing(hub)
                linux = hub.workers["linux"]
                hub.set_mode_switch_permission(True)
                result = hub.set_mode_agent("dut", "bridge")
            self.assertTrue(result["ok"])
            self.assertIs(linux, hub.workers["linux"])
            self.assertFalse(linux.closed)
            self.assertEqual([], linux.events)
            self.assertTrue(hub.workers["rtos"].is_open)

    def test_permission_defaults_off_and_agent_switch_is_refused(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._perm_hub(temp_dir)
                status = hub.status()["mode_switch"]
                self.assertFalse(status["allowed"])
                self.assertEqual("ask_operator_to_enable_mode_switch", status["next_action"])
                result = hub.set_mode_agent("dut", "bridge")
            self.assertFalse(result["ok"])
            self.assertEqual("crt", hub.mode)

    def test_granted_permission_switches_both_directions(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._perm_hub(temp_dir)
                hub.set_mode_switch_permission(True)
                self.assertEqual("bridge", hub.set_mode_agent("dut", "bridge")["mode"])
                self.assertEqual("crt", hub.set_mode_agent("dut", "crt")["mode"])

    def test_invalid_mode_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            hub = self._perm_hub(temp_dir)
            hub.set_mode_switch_permission(True)
            result = hub.set_mode_agent("dut", "nope")
        self.assertEqual(
            {"ok": False, "error": "mode must be bridge or crt"}, result
        )

    def test_busy_target_refuses_without_queueing_or_aborting(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._perm_hub(temp_dir)
                hub.set_mode_switch_permission(True)
                hub.start_bridge()
                hub.workers["linux"].is_busy = True
                result = hub.set_mode_agent("dut", "crt")
                self.assertFalse(result["ok"])
                self.assertEqual(["linux"], result["busy_targets"])
                self.assertEqual("wait_for_exec_to_finish", result["mode_switch"]["next_action"])
                self.assertEqual("bridge", hub.mode)
                self.assertNotIn(("abort", "bridge"), hub.workers["linux"].events)

    def test_revoking_permission_affects_only_later_requests(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._perm_hub(temp_dir)
                hub.set_mode_switch_permission(True)
                self.assertTrue(hub.set_mode_agent("dut", "bridge")["ok"])
                hub.set_mode_switch_permission(False)
                self.assertEqual("bridge", hub.mode)
                self.assertFalse(hub.set_mode_agent("dut", "crt")["ok"])

    def test_agent_switch_reports_partial_open_failure_without_revert(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            FakePortWorker.fail_ports = {"COM6"}
            self.addCleanup(setattr, FakePortWorker, "fail_ports", set())
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._perm_hub(temp_dir)
                hub.set_mode_switch_permission(True)
                result = hub.set_mode_agent("dut", "bridge")
            self.assertEqual("bridge", result["mode"])
            self.assertFalse(result["ports"]["rtos"]["open"])

    def test_exec_is_refused_while_switch_is_starting(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._perm_hub(temp_dir)
                hub.start_bridge()
                hub._switching = {"dut"}
                result = hub.exec(ExecSpec(dut="dut", target="linux", cmd="ls"))
            self.assertFalse(result["ok"])
            self.assertEqual("error", result["status"])
            self.assertIn("switch in progress", result["error"])

    def test_exec_and_send_are_refused_during_accepted_switch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = self._perm_hub(temp_dir)
                hub.start_bridge()
                hub.set_mode_switch_permission(True)
                seen = {}

                def fake_stop(*_args, **_kwargs):
                    seen["exec"] = hub.exec(ExecSpec(dut="dut", target="linux", cmd="ls"))
                    seen["send"] = hub.send("dut", "linux", "ls")
                    return {"ok": True, "mode": "crt"}

                with patch.object(hub, "stop_bridge", fake_stop):
                    result = hub.set_mode_agent("dut", "crt")
                after = hub.send("dut", "linux", "ls")
            self.assertTrue(result["ok"])
            for key in ("exec", "send"):
                self.assertFalse(seen[key]["ok"])
                self.assertIn("switch in progress", seen[key]["error"])
            self.assertNotIn("switch in progress", after.get("error", ""))

    def test_permission_is_memory_only(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            hub = self._perm_hub(temp_dir)
            hub.set_mode_switch_permission(True)
            self.assertFalse(Hub(hub.config).status()["mode_switch"]["allowed"])


class HubTailTest(unittest.TestCase):
    def test_get_tail_returns_empty_when_log_unset(self):
        hub = Hub(make_config())
        self.assertEqual({"linux": "", "rtos": ""}, hub.get_tail())

    def test_get_tail_returns_empty_when_log_path_missing(self):
        hub = Hub(make_config())
        hub.ports["linux"]["log"] = Path("missing-session.log")
        self.assertEqual({"linux": "", "rtos": ""}, hub.get_tail())

    def test_get_tail_returns_last_n_lines_for_single_target(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            log = Path(temp_dir) / "linux.log"
            log.write_text("\n".join(f"line{i}" for i in range(100)), encoding="utf-8")
            hub = Hub(make_config())
            hub.ports["linux"]["log"] = log

            result = hub.get_tail(target="linux", n=5)

        self.assertEqual({"linux": "\n".join(f"line{i}" for i in range(95, 100))}, result)

    def test_get_tail_reads_both_targets_by_default(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            linux_log = Path(temp_dir) / "linux.log"
            rtos_log = Path(temp_dir) / "rtos.log"
            linux_log.write_text("linux line\n", encoding="utf-8")
            rtos_log.write_text("rtos line\n", encoding="utf-8")
            hub = Hub(make_config())
            hub.ports["linux"]["log"] = linux_log
            hub.ports["rtos"]["log"] = rtos_log

            result = hub.get_tail()

        self.assertEqual({"linux": "linux line", "rtos": "rtos line"}, result)


class HubSerialTailTest(unittest.TestCase):
    def test_tail_returns_last_n_lines_for_one_target(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            log = Path(temp_dir) / "linux.log"
            log.write_text("\n".join(f"line{i}" for i in range(100)), encoding="utf-8")
            hub = Hub(make_config())
            hub.ports["linux"]["log"] = log

            result = hub.tail("dut", "linux", n=5)

        self.assertEqual(
            {
                "ok": True,
                "target": "linux",
                "dut": "dut",
                "tail": "\n".join(f"line{i}" for i in range(95, 100)),
                "n": 5,
            },
            result,
        )

    def test_tail_defaults_n_to_40(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            log = Path(temp_dir) / "linux.log"
            log.write_text("\n".join(f"line{i}" for i in range(90)), encoding="utf-8")
            hub = Hub(make_config())
            hub.ports["linux"]["log"] = log

            result = hub.tail("dut", "linux")

        self.assertEqual(40, TAIL_DEFAULT_N)
        self.assertEqual(TAIL_DEFAULT_N, result["n"])
        self.assertEqual(
            "\n".join(f"line{i}" for i in range(50, 90)),
            result["tail"],
        )

    def test_tail_compacts_session_log_lines_by_default(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            log = Path(temp_dir) / "linux.log"
            log.write_text(
                "2026-09-16 19:50:09.121 >>> [LINUX] (agent) cat /tmp/x\n"
                "2026-09-16 19:50:09.174 <<< [LINUX] # cat /tmp/x\n"
                "2026-09-16 19:50:09.175 --- [LINUX] (system) closed COM3\n"
                "not a log line\n",
                encoding="utf-8",
            )
            hub = Hub(make_config())
            hub.ports["linux"]["log"] = log

            compact = hub.tail("dut", "linux")
            timed = hub.tail("dut", "linux", with_timestamps=True)

        self.assertEqual(
            "W (agent) cat /tmp/x\nR # cat /tmp/x\nS (system) closed COM3\nnot a log line",
            compact["tail"],
        )
        self.assertEqual(
            "19:50:09.121 W (agent) cat /tmp/x\n"
            "19:50:09.174 R # cat /tmp/x\n"
            "19:50:09.175 S (system) closed COM3\n"
            "not a log line",
            timed["tail"],
        )

    def test_tail_compacts_new_format_and_keeps_bracketed_text(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            log = Path(temp_dir) / "linux.log"
            log.write_text(
                "2026-11-30 10:20:23.853 R [11-30 10:20:26.610] [WARN] x\n"
                "2026-11-30 10:20:24.000 W (agent) ls\n",
                encoding="utf-8",
            )
            hub = Hub(make_config())
            hub.ports["linux"]["log"] = log

            result = hub.tail("dut", "linux")

        self.assertEqual("R [11-30 10:20:26.610] [WARN] x\nW (agent) ls", result["tail"])

    def test_tail_rejects_n_outside_1_to_200(self):
        hub = Hub(make_config())
        for bad in (0, 201, -1):
            result = hub.tail("dut", "linux", n=bad)
            self.assertFalse(result["ok"], bad)
            self.assertEqual("linux", result["target"])
            self.assertEqual("", result["tail"])
            self.assertEqual(bad, result["n"])
            self.assertEqual("n must be an integer from 1 to 200", result["error"])

    def test_tail_unknown_target_is_error(self):
        hub = Hub(make_config())
        result = hub.tail("dut", "both")
        self.assertFalse(result["ok"])
        self.assertEqual("both", result["target"])
        self.assertEqual("", result["tail"])
        self.assertEqual(TAIL_DEFAULT_N, result["n"])
        self.assertIn("unknown target", result["error"])

    def test_tail_missing_assignment_is_error(self):
        hub = Hub(make_config())
        result = hub.tail("dut", "linux")
        self.assertEqual(
            {
                "ok": False,
                "target": "linux",
                "dut": "dut",
                "tail": "",
                "n": TAIL_DEFAULT_N,
                "error": "no current Session Log",
            },
            result,
        )

    def test_tail_missing_file_is_error(self):
        hub = Hub(make_config())
        hub.ports["linux"]["log"] = Path("missing-session.log")
        result = hub.tail("dut", "linux")
        self.assertFalse(result["ok"])
        self.assertEqual("no current Session Log", result["error"])

    def test_tail_empty_assigned_file_is_success(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            log = Path(temp_dir) / "linux.log"
            log.write_text("", encoding="utf-8")
            hub = Hub(make_config())
            hub.ports["linux"]["log"] = log

            result = hub.tail("dut", "linux")

        self.assertEqual(
            {
                "ok": True,
                "target": "linux",
                "dut": "dut",
                "tail": "",
                "n": TAIL_DEFAULT_N,
            },
            result,
        )

    def test_tail_reads_assigned_log_after_crt(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
            hub.start_bridge()
            log = Path(hub.ports["linux"]["log"])
            log.write_text("kept after crt\n", encoding="utf-8")
            hub.stop_bridge()

            result = hub.tail("dut", "linux")

        self.assertTrue(result["ok"])
        self.assertEqual("kept after crt", result["tail"])
        self.assertEqual(str(log), str(hub.ports["linux"]["log"]))


class LiveDirectoryTest(unittest.TestCase):
    def setUp(self):
        FakePortWorker.instances.clear()

    def test_status_exposes_live_dir_and_empty_log_before_bridge(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
            status = hub.status()

            self.assertEqual(str(live.resolve()), status["live_dir"])
            self.assertEqual("", status["ports"]["linux"]["log"])
            self.assertEqual("", status["ports"]["rtos"]["log"])
            self.assertEqual("", status["ports"]["linux"]["log_url"])
            self.assertEqual("", status["ports"]["rtos"]["log_url"])

    def test_bridge_creates_session_log_files_with_shared_timestamp(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
                session_time = datetime(2026, 8, 18, 9, 30, 45)
                with patch.object(hub_module, "datetime") as mock_dt:
                    mock_dt.now.return_value = session_time
                    self.assertTrue(hub.start_bridge()["ok"])

                linux_log = live / "dut-linux-2026-08-18-093045.log"
                rtos_log = live / "dut-rtos-2026-08-18-093045.log"
                self.assertTrue(linux_log.is_file())
                self.assertTrue(rtos_log.is_file())
                status = hub.status()
                self.assertEqual(str(linux_log.resolve()), status["ports"]["linux"]["log"])
                self.assertEqual(str(rtos_log.resolve()), status["ports"]["rtos"]["log"])
                self.assertEqual(
                    "/api/session-log?dut=dut&target=linux",
                    status["ports"]["linux"]["log_url"],
                )
                self.assertEqual(
                    "/api/session-log?dut=dut&target=rtos",
                    status["ports"]["rtos"]["log_url"],
                )
                self.assertTrue((live / "bridge_status.json").is_file())

    def test_second_bridge_session_creates_distinct_log_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
                first_time = datetime(2026, 8, 18, 9, 0, 0)
                second_time = datetime(2026, 8, 18, 10, 0, 0)
                with patch.object(hub_module, "datetime") as mock_dt:
                    mock_dt.now.return_value = first_time
                    hub.start_bridge()
                    first_linux = live / "dut-linux-2026-08-18-090000.log"
                    hub.stop_bridge()
                    mock_dt.now.return_value = second_time
                    hub.start_bridge()
                    second_linux = live / "dut-linux-2026-08-18-100000.log"

                self.assertTrue(first_linux.is_file())
                self.assertTrue(second_linux.is_file())
                self.assertNotEqual(first_linux, second_linux)

    def test_stop_bridge_retains_session_log_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
                session_time = datetime(2026, 8, 18, 9, 30, 45)
                with patch.object(hub_module, "datetime") as mock_dt:
                    mock_dt.now.return_value = session_time
                    hub.start_bridge()
                    expected = live / "dut-linux-2026-08-18-093045.log"
                    hub.stop_bridge()

                self.assertEqual(expected, hub.ports["linux"]["log"])
                self.assertEqual(str(expected.resolve()), hub.status()["ports"]["linux"]["log"])
                self.assertEqual(
                    "/api/session-log?dut=dut&target=linux",
                    hub.status()["ports"]["linux"]["log_url"],
                )

    def test_changing_live_dir_does_not_migrate_old_logs(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            old_live = Path(temp_dir) / "old"
            new_live = Path(temp_dir) / "new"
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_config(Path(temp_dir) / "serial_bridge.json", live_dir=old_live))
                session_time = datetime(2026, 8, 18, 11, 0, 0)
                with patch.object(hub_module, "datetime") as mock_dt:
                    mock_dt.now.return_value = session_time
                    hub.start_bridge()
                old_log = old_live / "dut-linux-2026-08-18-110000.log"
                hub.append_log("linux", "R", "old dir")
                hub.stop_bridge()

                hub.config.live_dir = new_live
                with patch.object(hub_module, "datetime") as mock_dt:
                    mock_dt.now.return_value = datetime(2026, 8, 18, 12, 0, 0)
                    hub.start_bridge()
                new_log = new_live / "dut-linux-2026-08-18-120000.log"

                self.assertTrue(old_log.is_file())
                self.assertIn("old dir", old_log.read_text(encoding="utf-8"))
                self.assertTrue(new_log.is_file())
                self.assertFalse((new_live / old_log.name).exists())

    def test_mkdir_failure_keeps_crt_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir) / "blocked"
            hub = Hub(make_config(Path(temp_dir) / "serial_bridge.json", live_dir=live))
            with (
                patch.object(hub_module, "PortWorker", FakePortWorker),
                patch.object(Path, "mkdir", side_effect=OSError("permission denied")),
            ):
                result = hub.start_bridge()

            self.assertFalse(result["ok"])
            self.assertEqual("crt", hub.mode)
            self.assertIn("Live Directory", result["error"])


class TranscriptEscapeTest(unittest.TestCase):
    def test_log_file_is_plain_text_while_ui_keeps_color_escapes(self):
        colored = "\x1b[1;34mbin\x1b[m\tdata\x08\x1b[2K"
        with tempfile.TemporaryDirectory() as temp_dir:
            live = Path(temp_dir)
            with patch.object(hub_module, "PortWorker", FakePortWorker):
                hub = Hub(make_config(live / "serial_bridge.json", live_dir=live))
                session_time = datetime(2026, 8, 18, 14, 0, 0)
                with patch.object(hub_module, "datetime") as mock_dt:
                    mock_dt.now.return_value = session_time
                    hub.start_bridge()
                emitted = []
                with patch.object(hub, "emit", emitted.append):
                    hub.append_log("linux", "R", colored)

                logged = (live / "dut-linux-2026-08-18-140000.log").read_text(encoding="utf-8")

        self.assertTrue(logged.endswith(" bin\tdata\n"), logged)
        self.assertNotIn("\x1b", logged)
        self.assertNotIn("\x08", logged)
        self.assertEqual("\x1b[1;34mbin\x1b[m\tdata\x1b[2K", emitted[0]["text"])

    def test_sanitizers_keep_newlines_and_tabs(self):
        self.assertEqual("a\tb\r\nc", hub_module.strip_ansi("a\tb\r\nc"))
        self.assertEqual("a\tb\r\nc", hub_module.sanitize_display("a\tb\r\nc"))


class AvailablePortsTest(unittest.TestCase):
    def test_ports_are_numerically_sorted_with_descriptions(self):
        detected = [
            SimpleNamespace(device="COM10", description="USB Serial Port (COM10)"),
            SimpleNamespace(device="COM2", description=None),
        ]
        with patch.object(hub_module.list_ports, "comports", return_value=detected):
            ports = hub_module.available_ports()

        self.assertEqual(
            [
                {"com": "COM2", "label": ""},
                {"com": "COM10", "label": "USB Serial Port"},
            ],
            ports,
        )


if __name__ == "__main__":
    unittest.main()
