"""CuPy VRAM bandwidth, bit-exact integrity, and FP32 SGEMM benchmark with live telemetry.

Run with 64-bit Python on Windows. Read-only with respect to registry and GPU settings.
"""
import argparse
import ctypes as c
import os
import statistics
import sys
import threading
import time

import cupy as cp

NVAPI_INITIALIZE = 0x0150E828
NVAPI_ENUM_PHYSICAL_GPUS = 0xE5AC921F
NVAPI_ENUM_TCC_PHYSICAL_GPUS = 0xD9930B07
NVAPI_GPU_GET_BUS_ID = 0x1BE0B8E5
NVAPI_GPU_GET_CURRENT_VOLTAGE = 0x465F9BCF

NVML_CLOCK_OFFSET_V1 = 0x01000018
NVML_CLOCK_GRAPHICS = 0
NVML_CLOCK_SM = 1
NVML_CLOCK_MEM = 2
NVML_PSTATE_0 = 0

THROTTLE_BITS = (
    (0x0001, "Idle"),
    (0x0002, "AppClocks"),
    (0x0004, "SwPowerCap"),
    (0x0008, "HwSlowdown"),
    (0x0010, "SyncBoost"),
    (0x0020, "SwThermal"),
    (0x0040, "HwThermal"),
    (0x0080, "HwPowerBrake"),
    (0x0100, "DisplayClk"),
)


def decode_throttle(mask: int) -> str:
    names = [lbl for bit, lbl in THROTTLE_BITS if mask & bit]
    return ",".join(names) if names else "None"


def load_nvml():
    nv = c.CDLL(os.path.join(os.environ["SystemRoot"], "System32", "nvml.dll"))
    nv.nvmlErrorString.restype = c.c_char_p
    rc = nv.nvmlInit_v2()
    if rc != 0:
        raise RuntimeError(f"nvmlInit_v2 failed: {nv.nvmlErrorString(rc).decode()}")
    return nv


def open_nvapi_voltage(target_bus: int):
    nvapi = c.WinDLL("nvapi64.dll")
    qi = nvapi.nvapi_QueryInterface
    qi.argtypes = [c.c_uint32]
    qi.restype = c.c_void_p
    if c.CFUNCTYPE(c.c_int)(qi(NVAPI_INITIALIZE))() != 0:
        return None, None
    get_bus = c.CFUNCTYPE(c.c_int, c.c_void_p, c.POINTER(c.c_uint32))(qi(NVAPI_GPU_GET_BUS_ID))
    get_volt = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_void_p)(qi(NVAPI_GPU_GET_CURRENT_VOLTAGE))
    for efid in (NVAPI_ENUM_TCC_PHYSICAL_GPUS, NVAPI_ENUM_PHYSICAL_GPUS):
        enum_fn = c.CFUNCTYPE(c.c_int, c.POINTER(c.c_void_p), c.POINTER(c.c_uint32))(qi(efid))
        hs = (c.c_void_p * 64)()
        cnt = c.c_uint32(0)
        if enum_fn(hs, c.byref(cnt)) != 0:
            continue
        for i in range(cnt.value):
            bus = c.c_uint32(0)
            get_bus(hs[i], c.byref(bus))
            if bus.value == target_bus:
                return hs[i], get_volt
    return None, None


class TelemetrySampler:
    def __init__(self, nv, dev, nvapi_handle, nvapi_get_volt, interval_s: float = 0.05):
        self.nv = nv
        self.dev = dev
        self.nvapi_handle = nvapi_handle
        self.nvapi_get_volt = nvapi_get_volt
        self.interval_s = interval_s
        self.samples: list[dict] = []
        self.error: Exception | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _poll_once(self) -> dict:
        sm = c.c_uint()
        mem = c.c_uint()
        pwr = c.c_uint()
        tmp = c.c_uint()
        thr = c.c_ulonglong()
        rec = {}
        if self.nv.nvmlDeviceGetClockInfo(self.dev, NVML_CLOCK_SM, c.byref(sm)) == 0:
            rec["sm_mhz"] = sm.value
        if self.nv.nvmlDeviceGetClockInfo(self.dev, NVML_CLOCK_MEM, c.byref(mem)) == 0:
            rec["mem_mhz"] = mem.value
        if self.nv.nvmlDeviceGetPowerUsage(self.dev, c.byref(pwr)) == 0:
            rec["power_w"] = pwr.value / 1000.0
        if self.nv.nvmlDeviceGetTemperature(self.dev, 0, c.byref(tmp)) == 0:
            rec["temp_c"] = tmp.value
        if self.nv.nvmlDeviceGetCurrentClocksThrottleReasons(self.dev, c.byref(thr)) == 0:
            rec["throttle"] = thr.value
        if self.nvapi_handle is not None and self.nvapi_get_volt is not None:
            vbuf = (c.c_uint32 * 32)()
            vbuf[0] = 0x1004C
            if self.nvapi_get_volt(self.nvapi_handle, vbuf) == 0:
                rec["volt_mv"] = vbuf[10] / 1000.0
        return rec

    def _run(self):
        try:
            while not self._stop.is_set():
                self.samples.append(self._poll_once())
                self._stop.wait(self.interval_s)
        except Exception as exc:
            self.error = exc

    def __enter__(self):
        self.samples.clear()
        self.error = None
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if not self.samples and self.error is None:
            self.samples.append(self._poll_once())

    def summary(self) -> str:
        if self.error is not None:
            return f"telemetry error: {self.error}"
        if not self.samples:
            return "no telemetry samples"
        parts = []
        for key, label, fmt in (
            ("sm_mhz", "SM MHz", "{:.0f}"),
            ("mem_mhz", "MEM MHz", "{:.0f}"),
            ("volt_mv", "V mV", "{:.1f}"),
            ("power_w", "Pwr W", "{:.1f}"),
            ("temp_c", "Temp C", "{:.0f}"),
        ):
            vals = [s[key] for s in self.samples if key in s]
            if vals:
                lo, med, hi = min(vals), statistics.median(vals), max(vals)
                parts.append(f"{label}={fmt.format(lo)}/{fmt.format(med)}/{fmt.format(hi)}")
        thr_union = 0
        for s in self.samples:
            thr_union |= s.get("throttle", 0)
        parts.append(f"throttle={decode_throttle(thr_union)} ({thr_union:#x})")
        return f"n={len(self.samples)} (min/med/max): " + ", ".join(parts)


def find_cuda_device(target_bus: int | None) -> tuple[int, dict]:
    count = cp.cuda.runtime.getDeviceCount()
    if target_bus is not None:
        for idx in range(count):
            props = cp.cuda.runtime.getDeviceProperties(idx)
            if props["pciBusID"] == target_bus:
                return idx, props
        raise RuntimeError(f"No CUDA device found with pciBusID={target_bus} (count={count})")
    matches = []
    for idx in range(count):
        props = cp.cuda.runtime.getDeviceProperties(idx)
        name = props["name"].decode("ascii", errors="replace") if isinstance(props["name"], bytes) else props["name"]
        if "Tesla P40" in name:
            matches.append((idx, props))
    if len(matches) != 1:
        raise RuntimeError(f"Expected exactly 1 Tesla P40, found {len(matches)}. Pass --bus explicitly.")
    return matches[0]


def run_memory_bench(mem_mb: int, mem_iters: int, sampler: TelemetrySampler) -> tuple[float, float, int]:
    elems = (mem_mb * 1024 * 1024) // 8
    mul = cp.uint64(6364136223846793005)
    inc = cp.uint64(1442695040888963407)
    mask = cp.uint64(0xA5A5F0F05A5A0F0F)
    ref = cp.arange(elems, dtype=cp.uint64)
    b = ref >> cp.uint64(13)
    ref *= mul
    ref += inc
    ref ^= b
    a = ref.copy()

    # Warm up so the GPU enters P0 before timing
    for _ in range(3):
        cp.bitwise_xor(a, mask, out=b)
        cp.bitwise_xor(b, mask, out=a)
    cp.cuda.Stream.null.synchronize()

    start_ev = cp.cuda.Event()
    end_ev = cp.cuda.Event()
    with sampler:
        start_ev.record()
        for _ in range(mem_iters):
            cp.bitwise_xor(a, mask, out=b)
            cp.bitwise_xor(b, mask, out=a)
        end_ev.record()
        end_ev.synchronize()

    elapsed_ms = float(cp.cuda.get_elapsed_time(start_ev, end_ev))
    total_bytes = 4 * a.nbytes * mem_iters
    bw_gbs = (total_bytes / 1e9) / (elapsed_ms / 1e3)
    cp.bitwise_xor(a, ref, out=b)
    mismatches = int(cp.count_nonzero(b))
    del ref, a, b
    cp.get_default_memory_pool().free_all_blocks()
    return bw_gbs, elapsed_ms, mismatches


def run_compute_bench(sampler: TelemetrySampler, n: int = 4096, iters: int = 15) -> tuple[float, float, bool, float]:
    rng = cp.random.default_rng(12345)
    a = rng.standard_normal((n, n), dtype=cp.float32)
    b = rng.standard_normal((n, n), dtype=cp.float32)
    out = cp.matmul(a, b)
    out = cp.matmul(a, b)
    cp.cuda.Stream.null.synchronize()

    start_ev = cp.cuda.Event()
    end_ev = cp.cuda.Event()
    with sampler:
        start_ev.record()
        for _ in range(iters):
            out = cp.matmul(a, b)
        end_ev.record()
        end_ev.synchronize()

    elapsed_ms = float(cp.cuda.get_elapsed_time(start_ev, end_ev))
    flops = 2.0 * (n ** 3) * iters
    tflops = (flops / 1e12) / (elapsed_ms / 1e3)
    finite = bool(cp.isfinite(out).all())
    norm = float(cp.linalg.norm(out))
    del a, b, out
    cp.get_default_memory_pool().free_all_blocks()
    return tflops, elapsed_ms, finite, norm


def main() -> int:
    ap = argparse.ArgumentParser(description="CuPy VRAM bandwidth/integrity and FP32 SGEMM benchmark")
    ap.add_argument("--bus", type=int, default=None, help="PCI bus number (auto-detects single Tesla P40 when omitted)")
    ap.add_argument("--mem-mb", type=int, default=512, help="Buffer size in MiB (allocates 3x buffers; default: 512)")
    ap.add_argument("--mem-iters", type=int, default=30, help="Timed bidirectional XOR-copy iterations (default: 30)")
    ap.add_argument("--no-compute", action="store_true", help="Skip FP32 SGEMM phase")
    args = ap.parse_args()

    cuda_idx, props = find_cuda_device(args.bus)
    bus_id = props["pciBusID"]
    gpu_name = props["name"].decode("ascii", errors="replace") if isinstance(props["name"], bytes) else props["name"]
    nv = load_nvml()
    nvapi_h, nvapi_volt = open_nvapi_voltage(bus_id)
    try:
        pci_str = f"00000000:{bus_id:02X}:00.0"
        dev = c.c_void_p()
        rc = nv.nvmlDeviceGetHandleByPciBusId_v2(pci_str.encode("ascii"), c.byref(dev))
        if rc != 0:
            raise RuntimeError(f"NVML handle lookup failed for {pci_str}: {nv.nvmlErrorString(rc).decode()}")

        print(f"=== {gpu_name} ({pci_str}, cuda:{cuda_idx}, VRAM {props['totalGlobalMem']//(1024**2)} MiB) ===")
        for label, kind in (("graphics", NVML_CLOCK_GRAPHICS), ("memory", NVML_CLOCK_MEM)):
            lo, hi = c.c_uint(), c.c_uint()
            rc_lim = nv.nvmlDeviceGetMinMaxClockOfPState(dev, kind, NVML_PSTATE_0, c.byref(lo), c.byref(hi))
            lim_s = f"({lo.value}, {hi.value})" if rc_lim == 0 else "n/a"
            info = (c.c_int * 6)(NVML_CLOCK_OFFSET_V1, kind, NVML_PSTATE_0)
            rc_off = nv.nvmlDeviceGetClockOffsets(dev, c.byref(info))
            off_s = f"{info[3]} ({info[4]}..{info[5]})" if rc_off == 0 else "n/a"
            print(f"  NVML {label:8s} P0: limits={lim_s} MHz, offset={off_s} MHz")

        sampler = TelemetrySampler(nv, dev, nvapi_h, nvapi_volt)
        exit_code = 0

        with cp.cuda.Device(cuda_idx):
            print(f"\n[Phase 1: VRAM Bandwidth & Bit-Exact Integrity] buf={args.mem_mb} MiB x3, iters={args.mem_iters}")
            t0 = time.perf_counter()
            bw_gbs, elapsed_ms, mismatches = run_memory_bench(args.mem_mb, args.mem_iters, sampler)
            wall_ms = (time.perf_counter() - t0) * 1000.0
            print(f"  Bandwidth : {bw_gbs:.2f} GB/s  ({elapsed_ms:.1f} ms GPU, {wall_ms:.1f} ms total)")
            print(f"  Telemetry : {sampler.summary()}")
            if mismatches == 0:
                print("  INTEGRITY: PASS (0 bit errors)")
            else:
                print(f"  INTEGRITY: FAIL ({mismatches} mismatches)")
                exit_code = 2

            if not args.no_compute:
                print("\n[Phase 2: FP32 SGEMM Compute] 4096x4096 x15")
                tflops, comp_ms, finite, norm = run_compute_bench(sampler)
                print(f"  Throughput: {tflops:.2f} TFLOPS  ({comp_ms:.1f} ms GPU)")
                print(f"  Telemetry : {sampler.summary()}")
                print(f"  Check     : finite={finite}, L2_norm={norm:.6f}")
                if not finite:
                    exit_code = 2

        return exit_code
    finally:
        nv.nvmlShutdown()


if __name__ == "__main__":
    sys.exit(main())
