import atexit
import re
import subprocess
import threading
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager

from app import logger
from app.xray.config import XRayConfig
from config import DEBUG


class XRayCore:
    def __init__(self, executable_path: str = "/usr/bin/xray", assets_path: str = "/usr/share/xray"):
        self.executable_path = executable_path
        self.assets_path = assets_path

        self.version = self.get_version()
        self.process = None
        self.restarting = False
        self._restart_lock = threading.Lock()
        self.config_factory: Callable[[], XRayConfig] | None = None
        self.inbound_filter: Callable[[XRayConfig], XRayConfig] | None = None  # применяется в start()

        self._logs_buffer = deque(maxlen=100)
        self._temp_log_buffers = {}
        self._on_start_funcs = []
        self._on_stop_funcs = []
        self._env = {"XRAY_LOCATION_ASSET": assets_path}

        atexit.register(lambda: self.stop() if self.started else None)

    def get_version(self):
        cmd = [self.executable_path, "version"]
        output = subprocess.check_output(cmd, stderr=subprocess.STDOUT).decode("utf-8")
        m = re.match(r"^Xray (\d+\.\d+\.\d+)", output)
        if m:
            return m.groups()[0]

    def get_x25519(self, private_key: str = None):
        cmd = [self.executable_path, "x25519"]
        if private_key:
            cmd.extend(["-i", private_key])
        output = subprocess.check_output(cmd, stderr=subprocess.STDOUT).decode("utf-8")
        # Старые сборки xray печатают "Private key:/Public key:", новые (26.x) —
        # "PrivateKey:/Password (PublicKey):". Парсим оба формата.
        priv_m = re.search(r"Private ?[Kk]ey:\s*(\S+)", output)
        pub_m = re.search(r"(?:Public ?[Kk]ey|Password \(PublicKey\)):\s*(\S+)", output)
        if priv_m and pub_m:
            return {
                "private_key": priv_m.group(1),
                "public_key": pub_m.group(1),
            }

    def __capture_process_logs(self):
        def capture_and_debug_log():
            while self.process:
                output = self.process.stdout.readline()
                if output:
                    output = output.strip()
                    self._logs_buffer.append(output)
                    for buf in list(self._temp_log_buffers.values()):
                        buf.append(output)
                    logger.debug(output)

                elif not self.process or self.process.poll() is not None:
                    break

        def capture_only():
            while self.process:
                output = self.process.stdout.readline()
                if output:
                    output = output.strip()
                    self._logs_buffer.append(output)
                    for buf in list(self._temp_log_buffers.values()):
                        buf.append(output)

                elif not self.process or self.process.poll() is not None:
                    break

        if DEBUG:
            threading.Thread(target=capture_and_debug_log).start()
        else:
            threading.Thread(target=capture_only).start()

    @contextmanager
    def get_logs(self):
        buf = deque(self._logs_buffer, maxlen=100)
        buf_id = id(buf)
        try:
            self._temp_log_buffers[buf_id] = buf
            yield buf
        finally:
            del self._temp_log_buffers[buf_id]
            del buf

    @property
    def started(self):
        if not self.process:
            return False

        if self.process.poll() is None:
            return True

        return False

    def start(self, config: XRayConfig):
        if self.started is True:
            raise RuntimeError("Xray is started already")

        if self.inbound_filter is not None:
            config = self.inbound_filter(config)

        log_level = config.get("log", {}).get("logLevel")
        if log_level in ("none", "error"):
            config["log"]["logLevel"] = "warning"
        try:
            config_json = config.to_json()
        finally:
            if log_level in ("none", "error"):
                config["log"]["logLevel"] = log_level

        cmd = [self.executable_path, "run", "-config", "stdin:"]
        self.process = subprocess.Popen(
            cmd,
            env=self._env,
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            universal_newlines=True,
        )
        self.process.stdin.write(config_json)
        self.process.stdin.flush()
        self.process.stdin.close()
        logger.warning(f"Xray core {self.version} started")

        self.__capture_process_logs()

        # execute on start functions
        for func in self._on_start_funcs:
            threading.Thread(target=func).start()

    def stop(self):
        if not self.started:
            return

        self.process.terminate()
        self.process = None
        logger.warning("Xray core stopped")

        # execute on stop functions
        for func in self._on_stop_funcs:
            threading.Thread(target=func).start()

    def restart(self, config: XRayConfig | None = None, *, only_if_stopped: bool = False) -> XRayConfig | None:
        with self._restart_lock:
            if only_if_stopped and self.started:
                return None
            try:
                self.restarting = True
                logger.warning("Restarting Xray core...")
                if factory := getattr(self, "config_factory", None):
                    config = factory()
                if config is None:
                    raise RuntimeError("Xray config factory is not configured")
                self.stop()
                self.start(config)
                return config
            finally:
                self.restarting = False

    def on_start(self, func: callable):
        self._on_start_funcs.append(func)
        return func

    def on_stop(self, func: callable):
        self._on_stop_funcs.append(func)
        return func
