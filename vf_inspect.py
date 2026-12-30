"""Read-only live NVAPI VF-curve, voltage-policy, and clock-cap inspector.

Run with 64-bit Python on Windows. Never modifies registry values, drivers, or GPU settings.
"""
import argparse
import ctypes as c
import os
import struct
import subprocess
import sys

# NVAPI QueryInterface IDs verified on driver 582.66
MAX_VBIOS_SIZE = 0xFA000
NVAPI_INITIALIZE = 0x0150E828
NVAPI_ENUM_PHYSICAL_GPUS = 0xE5AC921F
NVAPI_ENUM_TCC_PHYSICAL_GPUS = 0xD9930B07
NVAPI_GPU_GET_FULL_NAME = 0xCEEE8E9F
NVAPI_GPU_GET_BUS_ID = 0x1BE0B8E5
NVAPI_GPU_GET_VBIOS_VERSION_STRING = 0xA561FD7D
NVAPI_GPU_GET_VBIOS_IMAGE = 0xFC13EE11
NVAPI_GPU_GET_CURRENT_VOLTAGE = 0x465F9BCF
NVAPI_GPU_GET_CLOCK_BOOST_MASK = 0x507B4B59
NVAPI_GPU_GET_VFP_CURVE = 0x21537AD4

NVML_CLOCK_OFFSET_V1 = 0x01000018

# Known board offsets into live pVbios->pImage
BOARD_OFFSETS = {
    "86.02.23.00.00": {
        "voltrail0": 0x04E5C,
        "vfe_equ0": 0x2F030,
        "p0_clk_base": 0x2D70D,
        "vps0_mclk": 0x2D75C,
        "vps": ((0, 0x2D754), (1, 0x2D77D), (2, 0x2D7A6), (3, 0x2D7CF)),
    },
    "86.04.50.40.F0": {
        "voltrail0": 0x04E5C,
        "vfe_equ0": 0x2ED30,
        "p0_clk_base": 0x2D40D,
        "vps0_mclk": 0x2D45C,
        "vps": ((0, 0x2D454), (1, 0x2D47D), (2, 0x2D4A6)),
    },
}

LANDMARK_MVS = (650.0, 700.0, 750.0, 800.0, 850.0, 900.0, 950.0, 975.0, 1000.0, 1050.0, 1068.75, 1100.0, 1131.25, 1200.0)


class NvVbiosImageReq(c.Structure):
    _fields_ = [
        ("version", c.c_uint32),
        ("size", c.c_uint32),
        ("pImage", c.c_void_p),
    ]


def detect_p40_bus_int() -> int:
    out = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=pci.bus,name", "--format=csv,noheader"],
        text=True,
    )
    matches = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",", 1)]
        if len(parts) == 2 and "Tesla P40" in parts[1]:
            matches.append(int(parts[0], 16))
    if len(matches) != 1:
        raise RuntimeError(
            f"Expected exactly 1 Tesla P40, found {len(matches)} ({matches}). Pass --bus explicitly."
        )
    return matches[0]


def eval_vfe_equ0(fmin: float, fmax: float, c0: float, c1: float, temp_c: float) -> float:
    raw = c0 + c1 * temp_c
    return max(fmin, min(fmax, raw))


def read_nvml_telemetry(bus_id: int) -> dict:
    nv = c.CDLL(os.path.join(os.environ["SystemRoot"], "System32", "nvml.dll"))
    nv.nvmlErrorString.restype = c.c_char_p

    def err(code: int) -> str:
        return nv.nvmlErrorString(code).decode("ascii", errors="replace")

    rc = nv.nvmlInit_v2()
    if rc != 0:
        raise RuntimeError(f"nvmlInit_v2 failed: {err(rc)}")
    try:
        pci_str = f"00000000:{bus_id:02X}:00.0".encode("ascii")
        dev = c.c_void_p()
        rc = nv.nvmlDeviceGetHandleByPciBusId_v2(pci_str, c.byref(dev))
        if rc != 0:
            raise RuntimeError(f"NVML lookup failed for {pci_str.decode()}: {err(rc)}")

        temp = c.c_uint()
        power = c.c_uint()
        plim = c.c_uint()
        sm_clk = c.c_uint()
        mem_clk = c.c_uint()
        t_ok = nv.nvmlDeviceGetTemperature(dev, 0, c.byref(temp)) == 0
        p_ok = nv.nvmlDeviceGetPowerUsage(dev, c.byref(power)) == 0
        pl_ok = nv.nvmlDeviceGetPowerManagementLimit(dev, c.byref(plim)) == 0
        sm_ok = nv.nvmlDeviceGetClockInfo(dev, 1, c.byref(sm_clk)) == 0
        mem_ok = nv.nvmlDeviceGetClockInfo(dev, 2, c.byref(mem_clk)) == 0

        out = {
            "pci_bus_id": pci_str.decode("ascii"),
            "temp_c": temp.value if t_ok else None,
            "power_w": power.value / 1000.0 if p_ok else None,
            "power_limit_w": plim.value / 1000.0 if pl_ok else None,
            "sm_mhz": sm_clk.value if sm_ok else None,
            "mem_mhz": mem_clk.value if mem_ok else None,
        }
        for label, kind in (("graphics", 0), ("memory", 2)):
            lo, hi = c.c_uint(), c.c_uint()
            rc_lim = nv.nvmlDeviceGetMinMaxClockOfPState(dev, kind, 0, c.byref(lo), c.byref(hi))
            out[f"{label}_limits"] = (lo.value, hi.value) if rc_lim == 0 else None
            info = (c.c_int * 6)(NVML_CLOCK_OFFSET_V1, kind, 0)
            rc_off = nv.nvmlDeviceGetClockOffsets(dev, c.byref(info))
            out[f"{label}_offset"] = (info[3], info[4], info[5]) if rc_off == 0 else None
        return out
    finally:
        nv.nvmlShutdown()


def query_nvapi_gpu(target_bus: int) -> dict:
    nvapi = c.WinDLL("nvapi64.dll")
    qi = nvapi.nvapi_QueryInterface
    qi.argtypes = [c.c_uint32]
    qi.restype = c.c_void_p

    if c.CFUNCTYPE(c.c_int)(qi(NVAPI_INITIALIZE))() != 0:
        raise RuntimeError("NvAPI_Initialize failed")

    get_name = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_char_p)(qi(NVAPI_GPU_GET_FULL_NAME))
    get_bus = c.CFUNCTYPE(c.c_int, c.c_void_p, c.POINTER(c.c_uint32))(qi(NVAPI_GPU_GET_BUS_ID))
    get_vb = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_char_p)(qi(NVAPI_GPU_GET_VBIOS_VERSION_STRING))
    get_img = c.CFUNCTYPE(c.c_int, c.c_void_p, c.POINTER(NvVbiosImageReq))(qi(NVAPI_GPU_GET_VBIOS_IMAGE))
    get_volt = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_void_p)(qi(NVAPI_GPU_GET_CURRENT_VOLTAGE))
    get_mask = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_void_p)(qi(NVAPI_GPU_GET_CLOCK_BOOST_MASK))
    get_vfp = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_void_p)(qi(NVAPI_GPU_GET_VFP_CURVE))

    for mode, efid in (("TCC", NVAPI_ENUM_TCC_PHYSICAL_GPUS), ("WDDM", NVAPI_ENUM_PHYSICAL_GPUS)):
        enum_fn = c.CFUNCTYPE(c.c_int, c.POINTER(c.c_void_p), c.POINTER(c.c_uint32))(qi(efid))
        hs = (c.c_void_p * 64)()
        cnt = c.c_uint32(0)
        if enum_fn(hs, c.byref(cnt)) != 0:
            continue
        for i in range(cnt.value):
            bus = c.c_uint32(0)
            get_bus(hs[i], c.byref(bus))
            if bus.value != target_bus:
                continue

            nm = c.create_string_buffer(64)
            vb = c.create_string_buffer(64)
            get_name(hs[i], nm)
            get_vb(hs[i], vb)

            img_buf = (c.c_ubyte * MAX_VBIOS_SIZE)()
            req = NvVbiosImageReq(0x00020010, MAX_VBIOS_SIZE, c.addressof(img_buf))
            rc_img = get_img(hs[i], c.byref(req))
            if rc_img != 0 or req.size < 0x200:
                raise RuntimeError(f"GetVbiosImage failed: rc={rc_img} size={req.size}")
            image = bytes(img_buf[: req.size])

            vbuf = (c.c_uint32 * 32)()
            vbuf[0] = 0x1004C
            volt_uv = vbuf[10] if get_volt(hs[i], vbuf) == 0 else None

            mbuf = (c.c_ubyte * 0x2000)()
            struct.pack_into("<I", mbuf, 0, 0x1182C)
            rc_m = get_mask(hs[i], mbuf)
            if rc_m != 0:
                raise RuntimeError(f"GetClockBoostMask failed: rc={rc_m}")
            mask = bytes(mbuf[4:36])

            vfp_buf = (c.c_ubyte * 0x2000)()
            struct.pack_into("<I", vfp_buf, 0, 0x11C28)
            for k in range(32):
                vfp_buf[4 + k] = mask[k]
            rc_v = get_vfp(hs[i], vfp_buf)
            if rc_v != 0:
                raise RuntimeError(f"GetVFPCurve failed: rc={rc_v}")

            pts = []
            for idx in range(255):
                off = 64 + idx * 28
                if off + 28 > 0x1C28:
                    break
                a, b, fkhz, vuv, _, _, _ = struct.unpack_from("<7I", vfp_buf, off)
                if fkhz or vuv:
                    pts.append((idx, a, b, fkhz, vuv))

            return {
                "mode": mode,
                "bus_id": bus.value,
                "name": nm.value.decode("ascii", errors="replace").strip(),
                "vbios_version": vb.value.decode("ascii", errors="replace").strip(),
                "image": image,
                "volt_uv": volt_uv,
                "vf_points": pts,
            }
    raise RuntimeError(f"No GPU found on PCI bus {target_bus}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only live NVAPI VF-curve and voltage-policy inspector")
    ap.add_argument("--bus", type=int, default=None, help="PCI bus number (auto-detects single Tesla P40 when omitted)")
    ap.add_argument("--all", action="store_true", help="Print all active VF curve points")
    args = ap.parse_args()

    bus_id = args.bus if args.bus is not None else detect_p40_bus_int()
    gpu = query_nvapi_gpu(bus_id)
    nvml = read_nvml_telemetry(bus_id)

    volt_s = f"{gpu['volt_uv']/1000.0:.2f} mV" if gpu["volt_uv"] is not None else "unavailable"
    temp_s = f"{nvml['temp_c']} C" if nvml["temp_c"] is not None else "n/a"
    pwr_s = (
        f"{nvml['power_w']:.2f} / {nvml['power_limit_w']:.2f} W"
        if nvml["power_w"] is not None and nvml["power_limit_w"] is not None
        else "n/a"
    )
    print(f"=== {gpu['name']} ({nvml['pci_bus_id']}, {gpu['mode']}, VBIOS {gpu['vbios_version']}) ===")
    print(f"  Live telemetry : voltage={volt_s}, temp={temp_s}, power={pwr_s}, SM={nvml['sm_mhz']} MHz, MEM={nvml['mem_mhz']} MHz")
    print(f"  NVML gfx P0    : limits={nvml['graphics_limits']} MHz, offset={nvml['graphics_offset']} MHz")
    print(f"  NVML mem P0    : limits={nvml['memory_limits']} MHz, offset={nvml['memory_offset']} MHz")

    vrel_cur_mv = None
    p0_max_eff_mhz = nvml["graphics_limits"][1] if nvml["graphics_limits"] is not None else None
    offs = BOARD_OFFSETS.get(gpu["vbios_version"].upper())
    if offs is not None:
        img = gpu["image"]
        vr = offs["voltrail0"]
        boot_uv = struct.unpack_from("<I", img, vr)[0]
        alt_rel = img[vr + 5]
        fmin, fmax, c0, c1 = struct.unpack_from("<ffff", img, offs["vfe_equ0"])
        cur_t = float(nvml["temp_c"]) if nvml["temp_c"] is not None else 50.0
        vrel_cur_mv = eval_vfe_equ0(fmin, fmax, c0, c1, cur_t) / 1000.0
        print("\n[Live VBIOS Voltage & Clock Policy]")
        print(f"  VoltRail[0] boot       : {boot_uv/1000.0:.2f} mV (altRelLimit index={alt_rel:#04x})")
        print(f"  VFE Equ[0] relLimit    : min={fmin/1000.0:.2f} mV, max={fmax/1000.0:.2f} mV, c0={c0/1000.0:.2f} mV, c1={c1/1000.0:.4f} mV/C")
        print(
            f"  Evaluated V_relLimit   : @{cur_t:.0f}C={vrel_cur_mv:.2f} mV, "
            f"@50C={eval_vfe_equ0(fmin,fmax,c0,c1,50)/1000:.2f} mV, "
            f"@70C={eval_vfe_equ0(fmin,fmax,c0,c1,70)/1000:.2f} mV, "
            f"@85C={eval_vfe_equ0(fmin,fmax,c0,c1,85)/1000:.2f} mV"
        )
        base = offs["p0_clk_base"]
        labels = {0: "clk[0] GPC2CLK", 1: "clk[1] XBAR2CLK", 2: "clk[2] MCLK", 3: "clk[3] SYS2CLK"}
        for j, lbl in labels.items():
            dw = struct.unpack_from("<I", img, base + j * 6 + 2)[0]
            mn, mx = dw & 0x3FFF, (dw >> 14) & 0x3FFF
            extra = f" ({mn/2:.1f}..{mx/2:.1f} MHz eff)" if j == 0 else ""
            print(f"  P[0] P0 {lbl:15s}: {mn}..{mx}{extra}")
        vps_s = []
        for idx, voff in offs["vps"]:
            vdw = struct.unpack_from("<I", img, voff)[0]
            vps_s.append(f"VPS[{idx}]={(vdw & 0x3FFF)/2:.1f} MHz")
        print(f"  P[14] VPState targets  : {', '.join(vps_s)}")
        vm_dw = struct.unpack_from("<I", img, offs["vps0_mclk"])[0]
        print(f"  P[14] VPS[0] MCLK      : target={vm_dw & 0x3FFF} MHz, minEff={(vm_dw >> 14) & 0x3FFF} MHz")

    core_pts = [p for p in gpu["vf_points"] if p[0] < 80]
    mem_pts = [p for p in gpu["vf_points"] if p[0] >= 80]

    print(f"\n[Live VF Curve: {len(core_pts)} core points, {len(mem_pts)} memory points]")
    if args.all:
        selected = core_pts
    else:
        seen = set()
        selected = []
        for target_mv in LANDMARK_MVS:
            best = min(core_pts, key=lambda p: abs(p[4] / 1000.0 - target_mv))
            if best[0] not in seen:
                seen.add(best[0])
                selected.append(best)
        selected.sort(key=lambda p: p[0])

    print(f"  {'pt':>4s}  {'Voltage':>10s}  {'Core eff':>10s}  {'GPC2CLK':>10s}  Status")
    for idx, _, _, fkhz, vuv in selected:
        mv = vuv / 1000.0
        gpc_mhz = fkhz / 1000.0
        eff_mhz = fkhz / 2000.0
        flags = []
        if vrel_cur_mv is not None and mv > vrel_cur_mv + 0.01:
            flags.append(">V_relLimit")
        if p0_max_eff_mhz is not None and eff_mhz > p0_max_eff_mhz + 0.5:
            flags.append(">P0_max")
        status = ", ".join(flags) if flags else "reachable"
        print(f"  [{idx:2d}]  {mv:7.2f} mV  {eff_mhz:7.1f} MHz  {gpc_mhz:7.1f} MHz  {status}")

    if mem_pts:
        print("\n  Memory VF points:")
        for idx, _, _, fkhz, vuv in mem_pts:
            print(f"  [{idx:2d}]  {vuv/1000.0:7.2f} mV  {fkhz/1000.0:7.1f} MHz")
    return 0


if __name__ == "__main__":
    sys.exit(main())
