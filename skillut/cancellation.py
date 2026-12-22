"""每个后台执行独立持有停止信号，执行线程在提交、轮询和用例边界检查。"""
import threading

_local = threading.local()


class StopRequested(Exception):
    pass


class Control:
    def __init__(self):
        self.lock = threading.Lock()
        self.event = threading.Event()
        self.active = None
        self.all = False
        self.closed = False

    def request(self, case_id):
        with self.lock:
            if self.closed or (case_id is not None and case_id != self.active):
                return False
            if case_id is None:
                self.all = True
            self.event.set()
            return True

    def begin(self, case_id):
        with self.lock:
            self.active = case_id

    def finish(self):
        with self.lock:
            self.active = None
            stopped = self.event.is_set()
            if not self.all:
                self.event.clear()
            return stopped

    def close(self):
        with self.lock:
            self.closed = True


def bind(control):
    _local.control = control


def current():
    return getattr(_local, "control", None)


def checkpoint():
    control = current()
    if control and control.event.is_set():
        raise StopRequested()


def wait(seconds):
    control = current()
    if control is None:
        import time
        time.sleep(seconds)
    elif control.event.wait(seconds):
        raise StopRequested()
