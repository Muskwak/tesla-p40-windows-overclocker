"""Inspect or set GPU P0 clock offset via NVML nvmlDeviceSetClockOffsets.

Run with 64-bit Python on Windows. Setting an offset requires an Administrator
PowerShell window; omitting the offset runs read-only.
"""
import argparse
import ctypes as c
import os
import subprocess
import sys

NVML_CLOCK_OFFSET_V1 = 0x01000018
NVML_ERROR_NO_PERMISSION = 4
NVML_PSTATE_0 = 0
DOMAIN_IDS = {"graphics": 0, "memory": 2}


def load_nvml():
    nv = c.CDLL(os.path.join(os.environ["SystemRoot"], "System32", "nvml.dll"))
    nv.nvmlErrorString.restype = c.c_char_p
    return nv


def nvml_err(nv, code: int) -> str:
    return nv.nvmlErrorString(code).decode("ascii", errors="replace")


def detect_p40_bus_id() -> str:
    out = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=pci.bus_id,name", "--format=csv,noheader"],
        text=True,
    )
    matches = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",", 1)]
        if len(parts) == 2 and "Tesla P40" in parts[1]:
            matches.append(parts[0])
    if len(matches) != 1:
        raise RuntimeError(
            f"Expected exactly 1 Tesla P40, found {len(matches)} ({matches}). Pass --bus explicitly."
        )
    return matches[0]


def read_offset(nv, dev, domain_id: int) -> tuple[int, int, int]:
    info = (c.c_int * 6)(NVML_CLOCK_OFFSET_V1, domain_id, NVML_PSTATE_0, 0, 0, 0)
    rc = nv.nvmlDeviceGetClockOffsets(dev, c.byref(info))
    if rc != 0:
        raise RuntimeError(f"nvmlDeviceGetClockOffsets failed: {nvml_err(nv, rc)} ({rc})")
    return info[3], info[4], info[5]


def main() -> int:
    ap = argparse.ArgumentParser(description="Inspect or set GPU P0 clock offset via NVML")
    ap.add_argument(
        "offset",
        nargs="?",
        type=int,
        default=None,
        help="Target offset in MHz (omit to inspect current offsets read-only)",
    )
    ap.add_argument(
        "--domain",
        choices=("graphics", "memory"),
        default="graphics",
        help="Clock domain to set (default: graphics)",
    )
    ap.add_argument(
        "--bus",
        default=None,
        help="PCI bus ID, e.g. 00000000:02:00.0 (auto-detects single Tesla P40 when omitted)",
    )
    args = ap.parse_args()

    bus_id = args.bus if args.bus else detect_p40_bus_id()
    nv = load_nvml()
    rc = nv.nvmlInit_v2()
    if rc != 0:
        print(f"ERROR: nvmlInit_v2 failed: {nvml_err(nv, rc)} ({rc})", file=sys.stderr)
        return 1

    try:
        dev = c.c_void_p()
        rc = nv.nvmlDeviceGetHandleByPciBusId_v2(bus_id.encode("ascii"), c.byref(dev))
        if rc != 0:
            print(f"ERROR: GPU not found at {bus_id}: {nvml_err(nv, rc)} ({rc})", file=sys.stderr)
            return 1

        name_buf = c.create_string_buffer(96)
        rc = nv.nvmlDeviceGetName(dev, name_buf, len(name_buf))
        gpu_name = name_buf.value.decode("ascii", errors="replace") if rc == 0 else "unknown"
        print(f"GPU {bus_id}: {gpu_name}")

        if args.offset is None:
            for dname, did in DOMAIN_IDS.items():
                cur, lo, hi = read_offset(nv, dev, did)
                print(f"  {dname} P0: {cur} MHz (allowed {lo}..{hi})")
            return 0

        domain_id = DOMAIN_IDS[args.domain]
        cur, lo, hi = read_offset(nv, dev, domain_id)
        if not (lo <= args.offset <= hi):
            print(
                f"ERROR: requested {args.domain} P0 offset {args.offset} MHz is outside allowed range {lo}..{hi} MHz",
                file=sys.stderr,
            )
            return 2

        req = (c.c_int * 6)(NVML_CLOCK_OFFSET_V1, domain_id, NVML_PSTATE_0, args.offset, 0, 0)
        rc = nv.nvmlDeviceSetClockOffsets(dev, c.byref(req))
        if rc == NVML_ERROR_NO_PERMISSION:
            print(
                "ERROR: permission denied. Run this command in an Administrator PowerShell window.",
                file=sys.stderr,
            )
            return 3
        if rc != 0:
            print(
                f"ERROR: nvmlDeviceSetClockOffsets failed: {nvml_err(nv, rc)} ({rc})",
                file=sys.stderr,
            )
            return 1

        new_cur, new_lo, new_hi = read_offset(nv, dev, domain_id)
        print(f"  {args.domain} P0: {cur} -> {new_cur} MHz (allowed {new_lo}..{new_hi})")
        return 0
    finally:
        nv.nvmlShutdown()


if __name__ == "__main__":
    sys.exit(main())
