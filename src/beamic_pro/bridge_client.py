from __future__ import annotations

import json
import mmap
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
from beamic_sdk import Frame

from .preview import PreviewFrame


class BridgeClient:
    @staticmethod
    def discover(executable: Path, profile: Path):
        """Read only the SDK's source list in an isolated, bounded instance."""
        result = subprocess.run([str(executable), '--profile', str(profile), '--list-sources'],
                                capture_output=True, text=True, encoding='utf-8', errors='replace',
                                timeout=25, creationflags=subprocess.CREATE_NO_WINDOW)
        messages = []
        for line in result.stdout.splitlines():
            try:
                messages.append(json.loads(line))
            except ValueError:
                continue
        for message in messages:
            if message.get('type') == 'sources' and result.returncode == 0:
                return message
        errors = [m.get('message', '') for m in messages if m.get('type') == 'error']
        raise RuntimeError('; '.join(errors) or '相机发现失败，稍后重试')

    def __init__(self, executable: Path, profile: Path | None, event_callback):
        if os.name != "nt":
            raise RuntimeError("BeamMic 实机桥接需要 Windows；本机可以运行模拟光路")
        self.event_callback = event_callback
        self.process = subprocess.Popen([str(executable), *(["--profile", str(profile)] if profile else [])],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, encoding="utf-8", errors="replace", bufsize=1,
                                        creationflags=subprocess.CREATE_NO_WINDOW)
        self.pending = {}
        self.command_id = 0
        self.lock = threading.Lock()
        self.maps = {}
        self.map_lock = threading.Lock()
        self.capabilities = {}
        self.control_generation = 0
        self.receive_count = 0
        self.copy_times_ms = []
        self.closed = False
        self.format_restore_report = None
        self.settings_restore_report = None
        self.clock_offset_ns = None
        self.clock_uncertainty_ms = None
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        self._stderr = threading.Thread(target=self._read_errors, daemon=True)
        self._stderr.start()

    def _read_errors(self):
        for line in self.process.stderr:
            self.event_callback({"type": "log", "message": line.rstrip()})

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    message = json.loads(line)
                    if message.get("type") == "control_state":
                        self.control_generation = max(self.control_generation, int(message["generation"]))
                    if message.get("type") == "frame":
                        self.receive_count += 1
                        message["descriptor"]["_host_received_ns"] = time.monotonic_ns()
                        message["descriptor"]["_host_received_perf_ns"] = time.perf_counter_ns()
                        message["descriptor"]["_host_received_unix_ms"] = time.time_ns() / 1e6
                    if message.get("type") == "reply":
                        result = self.pending.get(message["id"])
                        if result:
                            result.put(message)
                    else:
                        if message.get("type") == "format_restore":
                            self.format_restore_report = message["report"]
                        if message.get("type") == "settings_restore":
                            self.settings_restore_report = message["report"]
                        if message.get("type") == "capabilities":
                            self.capabilities = message["report"]
                        self.event_callback(message)
                except (ValueError, KeyError) as error:
                    self.event_callback({"type": "error", "message": "桥接消息无效：" + str(error)})
        finally:
            if not self.closed:
                self.event_callback({"type": "error", "message": "BeamMic 桥接已退出"})

    def command(self, method, **values):
        timeout = values.pop("_timeout", 10)
        with self.lock:
            self.command_id += 1
            identity = self.command_id
            result = queue.Queue(maxsize=1)
            self.pending[identity] = result
            message = {"id": identity, "method": method, **values}
            try:
                self.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                self.process.stdin.flush()
            except (BrokenPipeError, OSError) as error:
                self.pending.pop(identity, None)
                raise RuntimeError("桥接连接已断开") from error
        try:
            reply = result.get(timeout=timeout)
            if not reply.get("ok"):
                raise RuntimeError(reply.get("error", "桥接操作失败"))
            return reply.get("result", {})
        except queue.Empty as error:
            raise RuntimeError("桥接操作超时") from error
        finally:
            self.pending.pop(identity, None)

    def read_frame(self, descriptor):
        with self.map_lock:
            return self._read_frame(descriptor)

    def synchronize_clock(self):
        """Bound clock-offset error by half the best startup round-trip time."""
        samples = []
        for _ in range(5):
            began = time.perf_counter_ns()
            reply = self.command("clock")
            ended = time.perf_counter_ns()
            if not reply.get("high_resolution") or int(reply.get("frequency", 0)) <= 0:
                return
            remote_ns = int(reply["ticks"]) * 1_000_000_000 // int(reply["frequency"])
            samples.append((ended - began, (began + ended) // 2 - remote_ns))
        roundtrip, offset = min(samples)
        self.clock_offset_ns = offset
        self.clock_uncertainty_ms = roundtrip / 2e6

    def _read_frame(self, descriptor):
        if int(descriptor.get("control_generation", 0)) < getattr(self, "control_generation", 0):
            return None
        received_ns = int(descriptor.get("_host_received_ns", time.monotonic_ns()))
        copy_started = time.perf_counter_ns()
        name = descriptor["map_name"]
        if name not in self.maps:
            for old in self.maps.values():
                old.close()
            self.maps.clear()
            self.maps[name] = mmap.mmap(-1, int(descriptor["map_size"]), tagname=name, access=mmap.ACCESS_READ)
        mapping = self.maps[name]
        offset, expected = int(descriptor["offset"]), int(descriptor["sequence"])
        header = np.ndarray((1,), dtype=np.uint64, buffer=mapping, offset=offset)
        if int(header[0]) != expected or expected % 2:
            del header
            return None
        dtype = np.dtype(descriptor.get("dtype", "<f4"))
        if dtype.kind not in "fiu" or dtype.itemsize not in (1, 2, 4, 8):
            raise ValueError("桥接像素类型无效")
        wire_pixels = np.ndarray(tuple(descriptor["shape"]), dtype=dtype, buffer=mapping, offset=offset + 8)
        encoding = descriptor.get("wire_encoding", "identity")
        if encoding == "fixed_point_int32_v1":
            divisor = descriptor.get("normalization_divisor")
            if (dtype != np.dtype('<i4') or type(divisor) is not int
                    or not (divisor == -(1 << 31) or (0 < divisor <= (1 << 30) and divisor & (divisor-1) == 0))):
                raise ValueError("无效的无损整数图像归一化参数")
            # Convert directly from the seqlock-protected mapping into owned
            # float64 storage. No intermediate int32 copy or reduced precision.
            # A power-of-two reciprocal is exactly representable. Fuse casting
            # and scaling into one output traversal, retaining signed zero.
            pixels = np.multiply(wire_pixels, 1.0 / divisor, dtype=np.float64)
        elif encoding == "identity" and "normalization_divisor" not in descriptor:
            pixels = wire_pixels.copy()
        else:
            raise ValueError("不支持的图像传输编码")
        good = int(header[0]) == expected
        del header
        if not good:
            return None
        metadata = dict(descriptor["frame"])
        metadata["received_ns"] = received_ns
        duration_ms = (time.perf_counter_ns() - copy_started) / 1e6
        if hasattr(self, "copy_times_ms"):
            self.copy_times_ms.append(duration_ms)
            del self.copy_times_ms[:-200]
        metadata["metadata"] = {**metadata.get("metadata", {}),
                                "host_mapping_copy_ms": duration_ms,
                                "wire_encoding": encoding, "wire_bytes": wire_pixels.nbytes,
                                "decoded_dtype": pixels.dtype.str,
                                "transport_received_ns": received_ns}
        callback_ms = metadata["metadata"].get("callback_started_unix_ms")
        host_ms = descriptor.get("_host_received_unix_ms")
        if callback_ms is not None and host_ms is not None:
            duration = float(host_ms) - float(callback_ms)
            if 0 <= duration < 60_000:
                metadata["metadata"]["callback_to_host_receive_ms"] = duration
                metadata["metadata"]["latency_clock"] = "host_wall_clock_estimate"
        received_perf = descriptor.get("_host_received_perf_ns")
        if received_perf is not None:
            metadata["metadata"]["transport_received_perf_ns"] = int(received_perf)
        offset = getattr(self, "clock_offset_ns", None)
        ticks = metadata["metadata"].get("callback_started_ticks")
        frequency = metadata["metadata"].get("callback_clock_frequency")
        if offset is not None and ticks is not None and frequency and received_perf is not None:
            callback_perf = int(ticks) * 1_000_000_000 // int(frequency) + offset
            duration = (int(received_perf) - callback_perf) / 1e6
            if 0 <= duration < 60_000:
                metadata["metadata"]["callback_to_host_receive_ms"] = duration
                metadata["metadata"]["latency_clock"] = "startup_synchronized_high_resolution"
                metadata["metadata"]["latency_clock_uncertainty_ms"] = self.clock_uncertainty_ms
        if descriptor.get("preview_only"):
            return PreviewFrame(pixels=pixels, **metadata)
        return Frame(pixels=pixels, **metadata)

    def set_exposure(self, value):
        return self.command("set_exposure", exposure_us=value)

    def set_rate(self, value):
        return self.command("set_rate", fps=value)

    def close(self):
        self.closed = True
        try:
            self.command("shutdown", _timeout=1)
        except RuntimeError:
            pass
        try:
            # Public vendor setup restoration may take several seconds. Do not
            # kill the bridge underneath a normal format/settings restore.
            self.process.wait(timeout=25)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=2)
        with self.map_lock:
            for mapping in self.maps.values():
                mapping.close()
            self.maps.clear()

