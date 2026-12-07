# -*- coding: utf-8 -*-
"""Unified background task queue and progress tracker for financial/regulatory/patent downloads."""
from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime
from typing import Callable


class TaskContext:
    """Passed to task worker functions for progress reporting and cooperative pause/stop."""

    def __init__(self, mgr: "FinTaskManager", task_id: str, domain: str = ""):
        self._mgr = mgr
        self.task_id = task_id
        self.domain = domain

    def log(self, msg: str, level: str = "info"):
        self._mgr.log(msg, level, domain=self.domain)

    def should_stop(self) -> bool:
        return self._mgr.stop_event.is_set()

    def wait_if_paused(self) -> bool:
        """Block while paused; returns False if stopped during pause."""
        while self._mgr.pause_event.is_set() and not self._mgr.stop_event.is_set():
            time.sleep(0.25)
        return not self._mgr.stop_event.is_set()

    def set_target(self, n: int):
        self._mgr.set_target(n)

    def inc_progress(
        self,
        *,
        done: int = 0,
        already: int = 0,
        skipped: int = 0,
        failed: int = 0,
        bytes_delta: int = 0,
        current_item: str = "",
    ):
        self._mgr.inc_progress(
            done=done,
            already=already,
            skipped=skipped,
            failed=failed,
            bytes_delta=bytes_delta,
            current_item=current_item,
        )


class FinTaskManager:
    """FIFO queued background task manager shared across cninfo/standards/regulators/patents."""

    def __init__(self):
        self._lock = threading.Lock()
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self._queue: deque[dict] = deque()
        self._dispatcher_started = False
        self._seq = 0
        self._status = {
            "running": False,
            "paused": False,
            "task_id": "",
            "domain": "",
            "label": "",
            "target": 0,
            "done": 0,
            "already": 0,
            "skipped": 0,
            "failed": 0,
            "bytes_done": 0,
            "speed_bps": 0,
            "eta_sec": None,
            "current_item": "",
            "started_at": 0.0,
            "logs": [],
        }

    def log(self, msg: str, level: str = "info", domain: str = ""):
        ts = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            dom = domain or self._status.get("domain") or ""
            entry = {"ts": ts, "level": level, "domain": dom, "msg": msg}
            logs = self._status["logs"]
            logs.append(entry)
            if len(logs) > 250:
                del logs[: len(logs) - 250]

    def set_target(self, n: int):
        with self._lock:
            self._status["target"] = max(0, int(n))

    def inc_progress(
        self,
        *,
        done: int = 0,
        already: int = 0,
        skipped: int = 0,
        failed: int = 0,
        bytes_delta: int = 0,
        current_item: str = "",
    ):
        with self._lock:
            self._status["done"] += done
            self._status["already"] += already
            self._status["skipped"] += skipped
            self._status["failed"] += failed
            self._status["bytes_done"] += bytes_delta
            if current_item:
                self._status["current_item"] = current_item
            elapsed = max(0.5, time.time() - (self._status["started_at"] or time.time()))
            processed = (
                self._status["done"]
                + self._status["already"]
                + self._status["skipped"]
                + self._status["failed"]
            )
            self._status["speed_bps"] = int(self._status["bytes_done"] / elapsed)
            target = self._status["target"]
            if target > processed and processed > 0:
                rate = processed / elapsed
                self._status["eta_sec"] = int((target - processed) / rate) if rate > 0 else None
            else:
                self._status["eta_sec"] = 0 if target > 0 else None

    def enqueue(self, domain: str, label: str, worker_fn: Callable[[TaskContext], None]) -> str:
        with self._lock:
            self._seq += 1
            task_id = f"fin_{int(time.time())}_{self._seq}"
            self._queue.append(
                {
                    "task_id": task_id,
                    "domain": domain,
                    "label": label,
                    "worker_fn": worker_fn,
                }
            )
            q_len = len(self._queue)
            if not self._dispatcher_started:
                self._dispatcher_started = True
                t = threading.Thread(target=self._loop, daemon=True)
                t.start()
        self.log(f"已加入下载队列：{label}（前方排队 {max(0, q_len - 1)} 个）", domain=domain)
        return task_id

    def _loop(self):
        while True:
            with self._lock:
                if not self._queue:
                    time.sleep(0.3)
                    continue
                task = self._queue.popleft()
                self.stop_event.clear()
                self.pause_event.clear()
                self._status.update(
                    {
                        "running": True,
                        "paused": False,
                        "task_id": task["task_id"],
                        "domain": task["domain"],
                        "label": task["label"],
                        "target": 0,
                        "done": 0,
                        "already": 0,
                        "skipped": 0,
                        "failed": 0,
                        "bytes_done": 0,
                        "speed_bps": 0,
                        "eta_sec": None,
                        "current_item": "",
                        "started_at": time.time(),
                    }
                )
            ctx = TaskContext(self, task["task_id"], domain=task["domain"])
            self.log(f"开始执行任务：{task['label']}", domain=task["domain"])
            try:
                task["worker_fn"](ctx)
                if self.stop_event.is_set():
                    self.log(f"任务已停止：{task['label']}", "warn", domain=task["domain"])
                else:
                    self.log(f"任务完成：{task['label']}", "ok", domain=task["domain"])
            except Exception as exc:
                self.log(f"任务异常终止（{task['label']}）：{exc}", "err", domain=task["domain"])
            finally:
                with self._lock:
                    self._status["running"] = False
                    self._status["paused"] = False
                    self._status["current_item"] = ""

    def pause(self):
        self.pause_event.set()
        with self._lock:
            self._status["paused"] = True
        self.log("下载已暂停", "warn")

    def resume(self):
        self.pause_event.clear()
        with self._lock:
            self._status["paused"] = False
        self.log("下载已继续")

    def stop(self):
        self.stop_event.set()
        self.pause_event.clear()
        self.log("正在停止当前任务...", "warn")

    def cancel_queued(self, task_id: str) -> bool:
        with self._lock:
            for item in list(self._queue):
                if item["task_id"] == task_id:
                    self._queue.remove(item)
                    self.log(f"已取消排队任务：{item['label']}", "warn")
                    return True
        return False

    def clear_logs(self):
        with self._lock:
            self._status["logs"] = []

    def get_status(self) -> dict:
        with self._lock:
            s = dict(self._status)
            s["logs"] = list(self._status["logs"])
            s["queue"] = [
                {"task_id": q["task_id"], "domain": q["domain"], "label": q["label"]}
                for q in self._queue
            ]
            return s


fin_task_mgr = FinTaskManager()
