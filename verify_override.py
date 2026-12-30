"""Portable Tesla P40 romOverrideXX profile builder, verifier, and self-test.

Run with 64-bit Python on Windows. Never modifies registry values, drivers, or GPU settings.
Verified strictly against Tesla P40 VBIOS 86.02.23.00.00 (size 0x45000) on driver 582.66.
"""
import argparse
import ctypes as c
import hashlib
import json
import os
import struct
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DUMP_DIR = Path(__file__).resolve().parent / "vbios_dumps"
P40_EXPECTED_SIZE = 0x45000
P40_VBIOS_VERSION_STR = "86.02.23.00.00"
P40_VERSION_HEADER = bytes.fromhex("86 02 23 00 00")  # BE uint32 version + OEM byte

VCAP_MIN_MV = 800
VCAP_MAX_MV = 1068
STOCK_BOOT_UV = 1_000_000
STOCK_VFE_EQU0_OFFSET = 0x0002F030
STOCK_VOLTRAIL0_BOOT_OFFSET = 0x00004E5C
STOCK_VFE_EQU0_BYTES = struct.pack("<ffff", 1_000_000.0, 1_068_750.0, 1_156_406.25, -1_718.75)

STOCK_MEM_MHZ = 3615
MEM_MIN_MHZ = 3616
MEM_MAX_MHZ = 5000
MEM_P1_3_STOCK_HI = 4499
MEM_P1_3_EXT_HI = 5000
MEM_P1_4_STOCK_LO = 4500
MEM_P1_4_EXT_LO = 5001
MEM_C3_11_STOCK = 4513
MEM_C3_11_EXT = 5013
P40_C3_10_MCLK_OFF = 0x000078B2
P40_C3_11_MCLK_OFF = 0x000078CD
P40_P0_MCLK_OFF = 0x0002D719
P40_VPS0_MCLK_OFF = 0x0002D75C
P40_P1_3_LO_OFF = 0x0002DB68
P40_P1_3_HI_OFF = 0x0002DB6A
P40_P1_4_LO_OFF = 0x0002DBEA
P40_P1_3_TIMING_STRAP_OFF = 0x0002DB7C

STOCK_POWER_MIN_W = 125
STOCK_POWER_RATED_W = 250
POWER_MIN_W = 100
POWER_MAX_W = 249
P40_TGP_MIN_OFF = 0x000302AE
P40_TGP_RATED_OFF = 0x000302B2

# Key P40 pVbios->pImage offsets used for live readback summaries
P40_P0_CLK0_OFF = 0x2D70F
P40_VPS_OFFSETS = ((0, 0x2D754), (1, 0x2D77D), (2, 0x2D7A6), (3, 0x2D7CF))

# NVAPI QueryInterface IDs verified on driver 582.66
MAX_VBIOS_SIZE = 0xFA000
NVAPI_INITIALIZE = 0x0150E828
NVAPI_ENUM_PHYSICAL_GPUS = 0xE5AC921F
NVAPI_ENUM_TCC_PHYSICAL_GPUS = 0xD9930B07
NVAPI_GPU_GET_FULL_NAME = 0xCEEE8E9F
NVAPI_GPU_GET_BUS_ID = 0x1BE0B8E5
NVAPI_GPU_GET_VBIOS_VERSION_STRING = 0xA561FD7D
NVAPI_GPU_GET_VBIOS_IMAGE = 0xFC13EE11
NVAPI_GPU_GET_CURRENT_VOLTAGE = 0x465F9BCF  # ver=0x1004c, buf[10] in uV

NVML_CLOCK_OFFSET_V1 = 0x01000018
NVML_CLOCK_GRAPHICS = 0
NVML_CLOCK_MEM = 2
NVML_PSTATE_0 = 0

SUPPORTED_PROFILES = ("readback", "unlock-1911")


@dataclass(frozen=True)
class PatchSpec:
    offset: int
    stock_bytes: bytes
    patch_bytes: bytes
    desc: str


class NvVbiosImageReq(c.Structure):
    _fields_ = [
        ("version", c.c_uint32),
        ("size", c.c_uint32),
        ("pImage", c.c_void_p),
    ]


def resolve_rom_path(rom_arg: str | None) -> Path:
    if rom_arg:
        p = Path(rom_arg)
        if not p.exists():
            raise FileNotFoundError(f"Specified ROM file does not exist: {p}")
        return p
    if DEFAULT_DUMP_DIR.exists():
        matches = sorted(DEFAULT_DUMP_DIR.glob("*tesla_p40*86.02.23.00.00*.rom"))
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise RuntimeError(
                f"Multiple matching P40 ROM dumps found in {DEFAULT_DUMP_DIR}: {matches}. Pass --rom explicitly."
            )
    raise FileNotFoundError(
        f"No Tesla P40 {P40_VBIOS_VERSION_STR} ROM dump found in {DEFAULT_DUMP_DIR}. "
        f"Run 'python pascal_vbios_inspect.py --dump' first or pass --rom <path>."
    )


def validate_vcap_mv(vcap_mv: int | None) -> int | None:
    if vcap_mv is None:
        return None
    if not (VCAP_MIN_MV <= vcap_mv <= VCAP_MAX_MV):
        raise ValueError(f"vcap_mv must be in {VCAP_MIN_MV}..{VCAP_MAX_MV} mV, got {vcap_mv}")
    return vcap_mv


def validate_mem_mhz(mem_mhz: int | None) -> int | None:
    if mem_mhz is None:
        return None
    if not (MEM_MIN_MHZ <= mem_mhz <= MEM_MAX_MHZ):
        raise ValueError(f"mem_mhz must be in {MEM_MIN_MHZ}..{MEM_MAX_MHZ} MHz, got {mem_mhz}")
    return mem_mhz


def validate_power_w(power_w: int | None) -> int | None:
    if power_w is None:
        return None
    if not (POWER_MIN_W <= power_w <= POWER_MAX_W):
        raise ValueError(f"power_w must be in {POWER_MIN_W}..{POWER_MAX_W} W, got {power_w}")
    return power_w


def build_profile_patches(
    profile: str,
    vcap_mv: int | None = None,
    mem_mhz: int | None = None,
    loose_mem_timing: bool = False,
    power_w: int | None = None,
) -> list[PatchSpec]:
    vcap_mv = validate_vcap_mv(vcap_mv)
    mem_mhz = validate_mem_mhz(mem_mhz)
    power_w = validate_power_w(power_w)
    if profile == "readback":
        patches = [
            PatchSpec(
                0x0000774D,
                bytes.fromhex("00 00 00 00"),
                struct.pack("<hh", -200, 200),
                "C[2][0] GPC2CLK OC delta -200..+200 (NVML -100..+100 MHz)",
            ),
        ]
    elif profile == "unlock-1911":
        patches = [
            PatchSpec(
                0x0000774D,
                bytes.fromhex("00 00 00 00"),
                struct.pack("<hh", -400, 800),
                "C[2][0] GPC2CLK OC delta -400..+800 (NVML -200..+400 MHz)",
            ),
            PatchSpec(
                0x0000775F,
                bytes.fromhex("00 00 00 00"),
                struct.pack("<hh", -250, 250),
                "C[2][2] MCLK OC delta -250..+250 (NVML -500..+500 MHz)",
            ),
            PatchSpec(
                0x0002D70F,
                bytes.fromhex("40 84 fd 02"),
                bytes.fromhex("40 84 bb 03"),
                "P[0] P0 clk[0] GPC2CLK min..max 1088..3062 -> 1088..3822 (544..1911 MHz)",
            ),
            PatchSpec(
                0x0002D715,
                bytes.fromhex("89 85 ea 02"),
                bytes.fromhex("89 c5 9b 03"),
                "P[0] P0 clk[1] XBAR2CLK min..max 1417..2986 -> 1417..3695",
            ),
            PatchSpec(
                0x0002D721,
                bytes.fromhex("24 c5 b1 02"),
                bytes.fromhex("24 45 56 03"),
                "P[0] P0 clk[3] SYS2CLK min..max 1316..2759 -> 1316..3417",
            ),
            PatchSpec(
                0x0002D77D,
                bytes.fromhex("f6 8b fd 02"),
                bytes.fromhex("ee 8e bb 03"),
                "P[14] VPS[1] clk[0] GPC2CLK 3062 -> 3822 (1911 MHz max)",
            ),
            PatchSpec(
                0x0002D7CF,
                bytes.fromhex("f6 8b fd 02"),
                bytes.fromhex("ee 8e bb 03"),
                "P[14] VPS[3] clk[0] GPC2CLK 3062 -> 3822 (1911 MHz max)",
            ),
        ]
    else:
        raise ValueError(f"Unsupported profile: {profile!r}")

    if vcap_mv is not None:
        vcap_uv_f = float(vcap_mv * 1000)
        patches.append(
            PatchSpec(
                STOCK_VFE_EQU0_OFFSET,
                STOCK_VFE_EQU0_BYTES,
                struct.pack("<ffff", vcap_uv_f, vcap_uv_f, vcap_uv_f, 0.0),
                f"P[8] VFE Equ[0] flat V_relLimit cap = {vcap_mv} mV",
            )
        )
        if vcap_mv * 1000 < STOCK_BOOT_UV:
            patches.append(
                PatchSpec(
                    STOCK_VOLTRAIL0_BOOT_OFFSET,
                    struct.pack("<I", STOCK_BOOT_UV),
                    struct.pack("<I", vcap_mv * 1000),
                    f"P[26] VoltRail[0] boot voltage 1000 -> {vcap_mv} mV",
                )
            )
    if mem_mhz is not None:
        stock_m = STOCK_MEM_MHZ
        m_packed_u32 = (mem_mhz & 0x3FFF) | ((mem_mhz & 0x3FFF) << 14)
        s_packed_u32 = (stock_m & 0x3FFF) | ((stock_m & 0x3FFF) << 14)
        patches.extend([
            PatchSpec(
                P40_C3_10_MCLK_OFF,
                struct.pack("<H", stock_m),
                struct.pack("<H", mem_mhz),
                f"C[3][10] MCLK freqMax {stock_m} -> {mem_mhz} MHz",
            ),
            PatchSpec(
                P40_P0_MCLK_OFF,
                struct.pack("<HI", stock_m, s_packed_u32),
                struct.pack("<HI", mem_mhz, m_packed_u32),
                f"P[0] P0 clk[2] MCLK {stock_m} -> {mem_mhz} MHz",
            ),
            PatchSpec(
                P40_VPS0_MCLK_OFF,
                struct.pack("<I", s_packed_u32),
                struct.pack("<I", m_packed_u32),
                f"P[14] VPS[0] clk[2] MCLK {stock_m} -> {mem_mhz} MHz",
            ),
        ])
        if mem_mhz > MEM_P1_3_STOCK_HI:
            patches.extend([
                PatchSpec(
                    P40_C3_11_MCLK_OFF,
                    struct.pack("<H", MEM_C3_11_STOCK),
                    struct.pack("<H", MEM_C3_11_EXT),
                    f"C[3][11] MCLK ceiling {MEM_C3_11_STOCK} -> {MEM_C3_11_EXT} MHz",
                ),
                PatchSpec(
                    P40_P1_3_HI_OFF,
                    struct.pack("<H", MEM_P1_3_STOCK_HI),
                    struct.pack("<H", MEM_P1_3_EXT_HI),
                    f"P[1][3] MCLK range hi {MEM_P1_3_STOCK_HI} -> {MEM_P1_3_EXT_HI} MHz",
                ),
                PatchSpec(
                    P40_P1_4_LO_OFF,
                    struct.pack("<H", MEM_P1_4_STOCK_LO),
                    struct.pack("<H", MEM_P1_4_EXT_LO),
                    f"P[1][4] MCLK range lo {MEM_P1_4_STOCK_LO} -> {MEM_P1_4_EXT_LO} MHz",
                ),
            ])
    if loose_mem_timing:
        patches.append(
            PatchSpec(
                P40_P1_3_TIMING_STRAP_OFF,
                b"\x03",
                b"\x05",
                "P[1][3] Samsung timing strap Timing[3] -> Timing[5] (88/220/120/28)",
            )
        )
    if power_w is not None:
        pwr_mw = power_w * 1000
        if power_w >= STOCK_POWER_MIN_W:
            patches.append(
                PatchSpec(
                    P40_TGP_RATED_OFF,
                    struct.pack("<I", STOCK_POWER_RATED_W * 1000),
                    struct.pack("<I", pwr_mw),
                    f"P[11][2] TGP boot default {STOCK_POWER_RATED_W} -> {power_w} W (max remains {STOCK_POWER_RATED_W} W)",
                )
            )
        else:
            patches.append(
                PatchSpec(
                    P40_TGP_MIN_OFF,
                    struct.pack("<II", STOCK_POWER_MIN_W * 1000, STOCK_POWER_RATED_W * 1000),
                    struct.pack("<II", pwr_mw, pwr_mw),
                    f"P[11][2] TGP min/boot default {STOCK_POWER_MIN_W}/{STOCK_POWER_RATED_W} -> {power_w}/{power_w} W (max remains {STOCK_POWER_RATED_W} W)",
                )
            )
    return patches


def expected_nvml_for_profile(profile: str) -> dict:
    if profile == "readback":
        return {
            "gfx_bounds": (-100, 100),
            "mem_bounds": (0, 0),
            "gfx_max_stock": True,
        }
    if profile == "unlock-1911":
        return {
            "gfx_bounds": (-200, 400),
            "mem_bounds": (-500, 500),
            "gfx_max_stock": False,
        }
    raise ValueError(f"Unsupported profile: {profile!r}")


def encode_payload(
    offset: int,
    patch_bytes: bytes,
    version_header: bytes = P40_VERSION_HEADER,
) -> bytes:
    if len(version_header) != 5:
        raise ValueError(f"version_header must be 5 bytes, got {len(version_header)}")
    if not (0 <= len(patch_bytes) <= 246):
        raise ValueError(f"patch_bytes length must be 0..246, got {len(patch_bytes)}")
    return version_header + struct.pack("<IB", offset, len(patch_bytes)) + patch_bytes


def decode_payload(payload: bytes) -> dict:
    if len(payload) < 10:
        raise ValueError(f"payload too short: {len(payload)} bytes")
    ver_hdr = payload[:5]
    offset, length = struct.unpack_from("<IB", payload, 5)
    data = payload[10:]
    if len(data) != length:
        raise ValueError(f"payload length mismatch: header says {length}, got {len(data)}")
    return {
        "version_be": struct.unpack_from(">I", ver_hdr, 0)[0],
        "oem": ver_hdr[4],
        "version_header": ver_hdr,
        "offset": offset,
        "length": length,
        "data": data,
    }


def diff_ranges(baseline: bytes, live: bytes) -> list[tuple[int, bytes, bytes]]:
    """Return contiguous (offset, stock_bytes, live_bytes) diffs."""
    ranges = []
    common = min(len(baseline), len(live))
    i = 0
    while i < common:
        if baseline[i] != live[i]:
            start = i
            while i < common and baseline[i] != live[i]:
                i += 1
            ranges.append((start, baseline[start:i], live[start:i]))
        else:
            i += 1
    if len(baseline) != len(live):
        ranges.append((common, baseline[common:], live[common:]))
    return ranges


def expected_diffs_for_patches(patches: list[PatchSpec]) -> list[tuple[int, bytes, bytes]]:
    """Return sorted contiguous byte diffs produced by applying patches to stock."""
    out: list[tuple[int, bytes, bytes]] = []
    for p in sorted(patches, key=lambda item: item.offset):
        for off, sb, lb in diff_ranges(p.stock_bytes, p.patch_bytes):
            abs_off = p.offset + off
            if out and out[-1][0] + len(out[-1][1]) == abs_off:
                prev_off, prev_sb, prev_lb = out[-1]
                out[-1] = (prev_off, prev_sb + sb, prev_lb + lb)
            else:
                out.append((abs_off, sb, lb))
    return out


def parse_bit_version_header(raw: bytes) -> bytes:
    bit_off = raw.find(b"\xff\xb8BIT\x00")
    if bit_off == -1:
        raise ValueError("BIT header not found")
    _, hdr_sz, tok_sz, tok_cnt = struct.unpack_from("<HBBB", raw, bit_off + 6)
    for i in range(tok_cnt):
        t_off = bit_off + hdr_sz + i * tok_sz
        tid, _, _, dptr = struct.unpack_from("<BBHH", raw, t_off)
        if tid == 0x42:
            bver_u32_le, oem_u8 = struct.unpack_from("<IB", raw, dptr)
            return struct.pack(">I", bver_u32_le) + bytes([oem_u8])
    raise ValueError("BIT 'B' token not found")


def validate_rom_bytes(raw: bytes, patches: list[PatchSpec] | None = None, source_label: str = "ROM") -> bytes:
    if len(raw) != P40_EXPECTED_SIZE:
        raise ValueError(f"Unexpected {source_label} size: {len(raw):#x} != {P40_EXPECTED_SIZE:#x}")
    hdr = parse_bit_version_header(raw)
    if hdr != P40_VERSION_HEADER:
        raise ValueError(
            f"BIT 'B' version header mismatch in {source_label}: "
            f"{hdr.hex(' ')} != {P40_VERSION_HEADER.hex(' ')}. "
            f"Do NOT apply these offsets to a different VBIOS version."
        )
    if patches:
        for p in patches:
            cur = raw[p.offset : p.offset + len(p.stock_bytes)]
            if cur != p.stock_bytes:
                raise ValueError(
                    f"Stock bytes mismatch for {p.desc} @{p.offset:#07x}: "
                    f"{cur.hex(' ')} != {p.stock_bytes.hex(' ')}"
                )
    return raw


def load_and_validate_baseline(rom_arg: str | None, patches: list[PatchSpec] | None = None) -> tuple[Path, bytes]:
    rom_path = resolve_rom_path(rom_arg)
    raw = rom_path.read_bytes()
    validate_rom_bytes(raw, patches, str(rom_path))
    return rom_path, raw


def detect_vcap_from_image(image: bytes) -> int | None:
    if len(image) < STOCK_VFE_EQU0_OFFSET + 16:
        return None
    fmin, fmax, c0, c1 = struct.unpack_from("<ffff", image, STOCK_VFE_EQU0_OFFSET)
    if c1 == 0.0 and fmin == fmax == c0 and fmin > 0:
        mv = round(fmin / 1000.0)
        if VCAP_MIN_MV <= mv <= VCAP_MAX_MV and fmin == float(mv * 1000):
            return mv
    return None


def detect_mem_mhz_from_image(image: bytes) -> int | None:
    if len(image) < max(P40_C3_10_MCLK_OFF + 2, P40_P0_MCLK_OFF + 6, P40_VPS0_MCLK_OFF + 4):
        return None
    c3_m = struct.unpack_from("<H", image, P40_C3_10_MCLK_OFF)[0]
    p0_nom, p0_dw = struct.unpack_from("<HI", image, P40_P0_MCLK_OFF)
    p0_min, p0_max = p0_dw & 0x3FFF, (p0_dw >> 14) & 0x3FFF
    vps_dw = struct.unpack_from("<I", image, P40_VPS0_MCLK_OFF)[0]
    vps_t, vps_me = vps_dw & 0x3FFF, (vps_dw >> 14) & 0x3FFF
    if c3_m == p0_nom == p0_min == p0_max == vps_t == vps_me and MEM_MIN_MHZ <= c3_m <= MEM_MAX_MHZ:
        return c3_m
    return None


def detect_loose_mem_timing_from_image(image: bytes) -> bool:
    return len(image) > P40_P1_3_TIMING_STRAP_OFF and image[P40_P1_3_TIMING_STRAP_OFF] == 0x05


def detect_power_w_from_image(image: bytes) -> int | None:
    if len(image) < P40_TGP_RATED_OFF + 4:
        return None
    min_mw, rated_mw = struct.unpack_from("<II", image, P40_TGP_MIN_OFF)
    if rated_mw % 1000 == 0:
        pw = rated_mw // 1000
        exp_min_mw = min(STOCK_POWER_MIN_W * 1000, rated_mw)
        if POWER_MIN_W <= pw <= POWER_MAX_W and min_mw == exp_min_mw:
            return pw
    return None


def fmt_profile_label(
    profile: str,
    vcap_mv: int | None,
    mem_mhz: int | None = None,
    loose_mem_timing: bool = False,
    power_w: int | None = None,
) -> str:
    extras = []
    if vcap_mv is not None:
        extras.append(f"vcap={vcap_mv} mV")
    if mem_mhz is not None:
        extras.append(f"mem={mem_mhz} MHz")
    if loose_mem_timing:
        extras.append("timing=T5-loose")
    if power_w is not None:
        extras.append(f"power={power_w} W")
    return f"{profile} ({', '.join(extras)})" if extras else profile


def _check_profile_match(
    profile: str,
    vcap_mv: int | None,
    mem_mhz: int | None,
    loose_mem_timing: bool,
    power_w: int | None,
    p40_diffs: list[tuple[int, bytes, bytes]],
    gfx_limits: tuple[int, int] | None,
    mem_limits: tuple[int, int] | None,
    gfx_offset: tuple[int, int, int] | None,
    mem_offset: tuple[int, int, int] | None,
    default_power_mw: int | None,
    power_min_mw: int | None,
) -> tuple[str, int, str] | None:
    patches = build_profile_patches(profile, vcap_mv, mem_mhz, loose_mem_timing, power_w)
    if p40_diffs != expected_diffs_for_patches(patches):
        return None

    exp = expected_nvml_for_profile(profile)
    label = fmt_profile_label(profile, vcap_mv, mem_mhz, loose_mem_timing, power_w)
    if gfx_offset is None or mem_offset is None or gfx_limits is None or mem_limits is None:
        return "UNEXPECTED", 2, f"Image matches {label}, but NVML clock queries failed"

    gfx_cur, gfx_lo, gfx_hi = gfx_offset
    mem_cur, mem_lo, mem_hi = mem_offset
    if not (gfx_lo <= gfx_cur <= gfx_hi) or not (mem_lo <= mem_cur <= mem_hi):
        return (
            "UNEXPECTED",
            2,
            f"Image matches {label}, but active offset is out of range (gfx={gfx_offset}, mem={mem_offset})",
        )

    expected_mem = mem_mhz if mem_mhz is not None else STOCK_MEM_MHZ
    expected_def_pwr_mw = (power_w if power_w is not None else STOCK_POWER_RATED_W) * 1000
    expected_min_pwr_mw = min(STOCK_POWER_MIN_W * 1000, expected_def_pwr_mw)
    bounds_match = (gfx_lo, gfx_hi) == exp["gfx_bounds"] and (mem_lo, mem_hi) == exp["mem_bounds"]
    limits_match = ((gfx_limits[1] == 1531) if exp["gfx_max_stock"] else (gfx_limits[1] > 1531)) and (
        mem_limits == (expected_mem, expected_mem)
    )
    power_match = (
        default_power_mw is None or default_power_mw == expected_def_pwr_mw
    ) and (power_min_mw is None or power_min_mw == expected_min_pwr_mw)
    if bounds_match and limits_match and power_match:
        return (
            "OVERRIDE_CONFIRMED_FULL",
            0,
            f"profile={label}; gfx limits={gfx_limits}, mem limits={mem_limits}, "
            f"gfx offset={gfx_cur} ({gfx_lo}..{gfx_hi}), mem offset={mem_cur} ({mem_lo}..{mem_hi})",
        )

    if (
        (gfx_lo, gfx_hi) == (0, 0)
        and (mem_lo, mem_hi) == (0, 0)
        and gfx_limits[1] == 1531
        and mem_limits == (STOCK_MEM_MHZ, STOCK_MEM_MHZ)
    ):
        return (
            "OVERRIDE_IMAGE_ONLY",
            0,
            f"Image matches {label} in live pImage, but NVML still reports stock bounds/limits",
        )

    return (
        "UNEXPECTED",
        2,
        f"Image matches {label}, but NVML state disagrees "
        f"(gfx limits={gfx_limits}, mem limits={mem_limits}, gfx offset={gfx_offset}, mem offset={mem_offset}, "
        f"default_power_mw={default_power_mw}, min_power_mw={power_min_mw})",
    )


def classify_state(
    p40_diffs: list[tuple[int, bytes, bytes]],
    p40_size_ok: bool,
    gfx_limits: tuple[int, int] | None,
    gfx_offset: tuple[int, int, int] | None,
    mem_offset: tuple[int, int, int] | None,
    mem_limits: tuple[int, int] | None = (STOCK_MEM_MHZ, STOCK_MEM_MHZ),
    default_power_mw: int | None = STOCK_POWER_RATED_W * 1000,
    power_min_mw: int | None = STOCK_POWER_MIN_W * 1000,
    profile: str | None = None,
    vcap_mv: int | None = None,
    mem_mhz: int | None = None,
    loose_mem_timing: bool = False,
    power_w: int | None = None,
    live_image: bytes | None = None,
) -> tuple[str, int, str]:
    """Classify runtime state and return (state_name, exit_code, detail)."""
    if not p40_size_ok:
        return "UNEXPECTED", 2, "Live P40 VBIOS image size differs from baseline"

    if profile is not None:
        res = _check_profile_match(
            profile,
            vcap_mv,
            mem_mhz,
            loose_mem_timing,
            power_w,
            p40_diffs,
            gfx_limits,
            mem_limits,
            gfx_offset,
            mem_offset,
            default_power_mw,
            power_min_mw,
        )
        if res is not None:
            return res
        label = fmt_profile_label(profile, vcap_mv, mem_mhz, loose_mem_timing, power_w)
        if not p40_diffs:
            return "UNEXPECTED", 2, f"Expected {label}, but live P40 image is stock (0 byte diffs)"
        return "UNEXPECTED", 2, f"Live P40 image diffs do not match {label} ({len(p40_diffs)} range(s))"

    # Auto-detect mode
    if not p40_diffs:
        if (
            gfx_offset == (0, 0, 0)
            and mem_offset == (0, 0, 0)
            and gfx_limits == (544, 1531)
            and mem_limits == (STOCK_MEM_MHZ, STOCK_MEM_MHZ)
            and (default_power_mw is None or default_power_mw == STOCK_POWER_RATED_W * 1000)
        ):
            return "STOCK", 0, "Baseline image, gfx limits=(544, 1531), mem limits=(3615, 3615), NVML offsets 0 (0..0)"
        return (
            "UNEXPECTED",
            2,
            f"Baseline image matches stock, but NVML state is gfx limits={gfx_limits}, mem limits={mem_limits}, "
            f"gfx={gfx_offset}, mem={mem_offset}, default_power_mw={default_power_mw}",
        )

    vcaps_to_try: list[int | None] = [None]
    if vcap_mv is not None:
        vcaps_to_try = [vcap_mv]
    elif live_image is not None:
        detected = detect_vcap_from_image(live_image)
        if detected is not None:
            vcaps_to_try.append(detected)

    mems_to_try: list[int | None] = [None]
    if mem_mhz is not None:
        mems_to_try = [mem_mhz]
    elif live_image is not None:
        detected_mem = detect_mem_mhz_from_image(live_image)
        if detected_mem is not None:
            mems_to_try.append(detected_mem)

    timings_to_try: list[bool] = [True] if loose_mem_timing else [False]
    if not loose_mem_timing and live_image is not None and detect_loose_mem_timing_from_image(live_image):
        timings_to_try.append(True)

    powers_to_try: list[int | None] = [None]
    if power_w is not None:
        powers_to_try = [power_w]
    elif live_image is not None:
        detected_pw = detect_power_w_from_image(live_image)
        if detected_pw is not None:
            powers_to_try.append(detected_pw)

    for cand_prof in SUPPORTED_PROFILES:
        for cand_vcap in vcaps_to_try:
            for cand_mem in mems_to_try:
                for cand_loose in timings_to_try:
                    for cand_pw in powers_to_try:
                        res = _check_profile_match(
                            cand_prof,
                            cand_vcap,
                            cand_mem,
                            cand_loose,
                            cand_pw,
                            p40_diffs,
                            gfx_limits,
                            mem_limits,
                            gfx_offset,
                            mem_offset,
                            default_power_mw,
                            power_min_mw,
                        )
                        if res is not None:
                            return res

    return "UNEXPECTED", 2, f"Unexpected P40 VBIOS byte diffs: {len(p40_diffs)} range(s)"


def read_live_vbios_images() -> list[dict]:
    nvapi = c.WinDLL("nvapi64.dll")
    qi = nvapi.nvapi_QueryInterface
    qi.argtypes = [c.c_uint32]
    qi.restype = c.c_void_p

    init_fn = c.CFUNCTYPE(c.c_int)(qi(NVAPI_INITIALIZE))
    rc = init_fn()
    if rc != 0:
        raise RuntimeError(f"NvAPI_Initialize failed: {rc}")

    get_name = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_char_p)(qi(NVAPI_GPU_GET_FULL_NAME))
    get_bus = c.CFUNCTYPE(c.c_int, c.c_void_p, c.POINTER(c.c_uint32))(qi(NVAPI_GPU_GET_BUS_ID))
    get_vb = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_char_p)(qi(NVAPI_GPU_GET_VBIOS_VERSION_STRING))
    get_img = c.CFUNCTYPE(c.c_int, c.c_void_p, c.POINTER(NvVbiosImageReq))(qi(NVAPI_GPU_GET_VBIOS_IMAGE))
    get_volt = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_void_p)(qi(NVAPI_GPU_GET_CURRENT_VOLTAGE))

    results = []
    for mode, fid in (("WDDM", NVAPI_ENUM_PHYSICAL_GPUS), ("TCC", NVAPI_ENUM_TCC_PHYSICAL_GPUS)):
        enum_fn = c.CFUNCTYPE(c.c_int, c.POINTER(c.c_void_p), c.POINTER(c.c_uint32))(qi(fid))
        handles = (c.c_void_p * 64)()
        cnt = c.c_uint32(0)
        rc = enum_fn(handles, c.byref(cnt))
        if rc != 0:
            raise RuntimeError(f"Enum {mode} GPUs failed: {rc}")
        for i in range(cnt.value):
            nm_buf = c.create_string_buffer(64)
            vb_buf = c.create_string_buffer(64)
            bus_id = c.c_uint32(0)
            get_name(handles[i], nm_buf)
            get_bus(handles[i], c.byref(bus_id))
            get_vb(handles[i], vb_buf)

            img_buf = (c.c_ubyte * MAX_VBIOS_SIZE)()
            req = NvVbiosImageReq(0x00020010, MAX_VBIOS_SIZE, c.addressof(img_buf))
            rc = get_img(handles[i], c.byref(req))
            if rc != 0 or req.size < 0x200:
                raise RuntimeError(
                    f"GetVbiosImage failed for bus={bus_id.value} mode={mode}: rc={rc} size={req.size}"
                )
            raw = bytes(img_buf[: req.size])

            vbuf = (c.c_uint32 * 32)()
            vbuf[0] = 0x1004C
            rc_v = get_volt(handles[i], vbuf)
            volt_uv = vbuf[10] if rc_v == 0 else None

            results.append({
                "mode": mode,
                "bus_id": bus_id.value,
                "name": nm_buf.value.decode("ascii", errors="replace").strip(),
                "vbios_version": vb_buf.value.decode("ascii", errors="replace").strip(),
                "image": raw,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "volt_uv": volt_uv,
            })
    return results


def read_nvml_p40_state(bus_id: int) -> dict:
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
            raise RuntimeError(f"nvmlDeviceGetHandleByPciBusId_v2({pci_str.decode()}) failed: {err(rc)}")

        out = {"pci_bus_id": pci_str.decode("ascii")}
        for label, kind in (("graphics", NVML_CLOCK_GRAPHICS), ("memory", NVML_CLOCK_MEM)):
            low, high = c.c_uint(), c.c_uint()
            rc_lim = nv.nvmlDeviceGetMinMaxClockOfPState(dev, kind, NVML_PSTATE_0, c.byref(low), c.byref(high))
            out[f"{label}_p0_limits"] = (low.value, high.value) if rc_lim == 0 else None
            out[f"{label}_p0_limits_err"] = None if rc_lim == 0 else err(rc_lim)

            info = (c.c_int * 6)(NVML_CLOCK_OFFSET_V1, kind, NVML_PSTATE_0)
            rc_off = nv.nvmlDeviceGetClockOffsets(dev, c.byref(info))
            out[f"{label}_p0_offset"] = (info[3], info[4], info[5]) if rc_off == 0 else None
            out[f"{label}_p0_offset_err"] = None if rc_off == 0 else err(rc_off)

        plim = c.c_uint()
        rc_pl = nv.nvmlDeviceGetPowerManagementLimit(dev, c.byref(plim))
        out["power_limit_mw"] = plim.value if rc_pl == 0 else err(rc_pl)

        dplim = c.c_uint()
        rc_dpl = nv.nvmlDeviceGetPowerManagementDefaultLimit(dev, c.byref(dplim))
        out["default_power_limit_mw"] = dplim.value if rc_dpl == 0 else None

        pmin, pmax = c.c_uint(), c.c_uint()
        rc_pc = nv.nvmlDeviceGetPowerManagementLimitConstraints(dev, c.byref(pmin), c.byref(pmax))
        out["power_min_mw"] = pmin.value if rc_pc == 0 else None
        out["power_max_mw"] = pmax.value if rc_pc == 0 else None
        return out
    finally:
        nv.nvmlShutdown()


def build_entries_from_patches(patches: list[PatchSpec]) -> list[dict]:
    entries = []
    for idx, p in enumerate(patches):
        payload = encode_payload(p.offset, p.patch_bytes)
        entries.append({
            "name": f"romOverride{idx:02X}",
            "offset": f"{p.offset:#07x}",
            "length": len(p.patch_bytes),
            "stock_hex": p.stock_bytes.hex(" "),
            "patch_hex": p.patch_bytes.hex(" "),
            "desc": p.desc,
            "hex": payload.hex(),
        })
    return entries


def cmd_build(
    profile: str,
    vcap_mv: int | None,
    mem_mhz: int | None,
    loose_mem_timing: bool,
    power_w: int | None,
    rom_arg: str | None,
) -> int:
    patches = build_profile_patches(profile, vcap_mv, mem_mhz, loose_mem_timing, power_w)
    rom_path, raw = load_and_validate_baseline(rom_arg, patches)
    sha = hashlib.sha256(raw).hexdigest()
    entries = build_entries_from_patches(patches)
    label = fmt_profile_label(profile, vcap_mv, mem_mhz, loose_mem_timing, power_w)
    print(f"[BUILD] Profile         : {label}")
    print(f"[BUILD] Baseline ROM OK : {rom_path}")
    print(f"[BUILD] Baseline size   : {len(raw)} ({len(raw):#x})")
    print(f"[BUILD] Baseline SHA256 : {sha}")
    print(f"[BUILD] Version header  : {P40_VERSION_HEADER.hex(' ')}")
    print(f"[BUILD] Entry count     : {len(entries)}")
    for e in entries:
        print(f"  {e['name']} @{e['offset']} ({e['length']:2d} B): {e['stock_hex']} -> {e['patch_hex']} | {e['desc']}")
        print(f"    hex={e['hex']}")
    return 0


def cmd_emit_json(
    profile: str,
    vcap_mv: int | None,
    mem_mhz: int | None,
    loose_mem_timing: bool,
    power_w: int | None,
    rom_arg: str | None,
) -> int:
    patches = build_profile_patches(profile, vcap_mv, mem_mhz, loose_mem_timing, power_w)
    load_and_validate_baseline(rom_arg, patches)
    entries = build_entries_from_patches(patches)
    obj = {
        "profile": profile,
        "vcap_mv": vcap_mv,
        "mem_mhz": mem_mhz,
        "loose_mem_timing": loose_mem_timing,
        "power_w": power_w,
        "entries": [
            {
                "name": e["name"],
                "offset": e["offset"],
                "desc": e["desc"],
                "hex": e["hex"],
            }
            for e in entries
        ],
    }
    print(json.dumps(obj))
    return 0


def cmd_verify(
    profile: str | None,
    vcap_mv: int | None,
    mem_mhz: int | None,
    loose_mem_timing: bool,
    power_w: int | None,
    rom_arg: str | None,
) -> int:
    validate_vcap_mv(vcap_mv)
    validate_mem_mhz(mem_mhz)
    validate_power_w(power_w)
    patches = (
        build_profile_patches(profile, vcap_mv, mem_mhz, loose_mem_timing, power_w)
        if profile is not None
        else None
    )
    _, p40_base = load_and_validate_baseline(rom_arg, patches)

    live = read_live_vbios_images()
    p40_hits = [g for g in live if g["name"] == "Tesla P40" and g["vbios_version"].upper() == P40_VBIOS_VERSION_STR]
    if len(p40_hits) != 1:
        raise RuntimeError(f"Expected exactly 1 Tesla P40 ({P40_VBIOS_VERSION_STR}), found {len(p40_hits)}")

    p40 = p40_hits[0]
    img = p40["image"]
    p40_size_ok = len(img) == P40_EXPECTED_SIZE
    diffs = diff_ranges(p40_base, img)

    print(f"[VERIFY] P40     : bus={p40['bus_id']} mode={p40['mode']} name={p40['name']} vbios={p40['vbios_version']}")
    print(f"[VERIFY] P40 ROM : size={len(img)} ({len(img):#x}) sha256={p40['sha256']}")

    if not diffs:
        print("[VERIFY] P40 diffs vs baseline: none (0 bytes)")
    else:
        print(f"[VERIFY] P40 diffs vs baseline: {len(diffs)} contiguous range(s)")
        for off, stock_b, live_b in diffs:
            print(f"  @{off:#07x}..{off+len(stock_b)-1:#07x} ({len(live_b)} B): stock={stock_b.hex(' ')} -> live={live_b.hex(' ')}")

    if p40_size_ok:
        dw_p0 = struct.unpack_from("<I", img, P40_P0_CLK0_OFF)[0]
        p0_min, p0_max = dw_p0 & 0x3FFF, (dw_p0 >> 14) & 0x3FFF
        p0_m_nom, p0_m_dw = struct.unpack_from("<HI", img, P40_P0_MCLK_OFF)
        p0_m_min, p0_m_max = p0_m_dw & 0x3FFF, (p0_m_dw >> 14) & 0x3FFF
        vps0_m_dw = struct.unpack_from("<I", img, P40_VPS0_MCLK_OFF)[0]
        vps0_m_t, vps0_m_me = vps0_m_dw & 0x3FFF, (vps0_m_dw >> 14) & 0x3FFF
        c3_m = struct.unpack_from("<H", img, P40_C3_10_MCLK_OFF)[0]
        p13_lo, p13_hi = struct.unpack_from("<HH", img, P40_P1_3_LO_OFF)
        vps_parts = []
        for idx, voff in P40_VPS_OFFSETS:
            vdw = struct.unpack_from("<I", img, voff)[0]
            vps_parts.append(f"VPS[{idx}]={(vdw & 0x3FFF)/2:.1f}")
        fmin, fmax, c0, c1 = struct.unpack_from("<ffff", img, STOCK_VFE_EQU0_OFFSET)
        boot_uv = struct.unpack_from("<I", img, STOCK_VOLTRAIL0_BOOT_OFFSET)[0]
        tgp_min, tgp_rated, tgp_max = struct.unpack_from("<III", img, P40_TGP_MIN_OFF)
        print("[VERIFY] Live image policy:")
        print(f"  P[0] P0 clk[0] GPC2CLK : {p0_min}..{p0_max} ({p0_min/2:.1f}..{p0_max/2:.1f} MHz)")
        print(f"  P[0] P0 clk[2] MCLK    : nom={p0_m_nom} min={p0_m_min} max={p0_m_max} MHz")
        print(f"  C[3][10] / VPS[0] MCLK : {c3_m} MHz / target={vps0_m_t} minEff={vps0_m_me} MHz")
        print(f"  P[1][3] MCLK range     : {p13_lo}..{p13_hi} MHz")
        print(f"  P[1][3] Samsung timing : Timing[{img[P40_P1_3_TIMING_STRAP_OFF]}]")
        print(f"  P[14] VPState MHz      : {', '.join(vps_parts)}")
        print(f"  P[11][2] TGP W         : min={tgp_min/1000:.0f} / rated={tgp_rated/1000:.0f} / max={tgp_max/1000:.0f} W")
        print(f"  P[26] VoltRail[0] boot : {boot_uv/1000:.1f} mV")
        print(f"  P[8]  VFE Equ[0]       : min={fmin/1000:.2f} max={fmax/1000:.2f} c0={c0/1000:.2f} mV, c1={c1/1000:.4f} mV/C")

    nvml = read_nvml_p40_state(p40["bus_id"])
    gfx_lim = nvml["graphics_p0_limits"]
    mem_lim = nvml["memory_p0_limits"]
    gfx_off = nvml["graphics_p0_offset"]
    mem_off = nvml["memory_p0_offset"]
    def_pwr_mw = nvml["default_power_limit_mw"]
    min_pwr_mw = nvml["power_min_mw"]
    max_pwr_mw = nvml["power_max_mw"]
    gfx_lim_s = str(gfx_lim) if gfx_lim is not None else nvml["graphics_p0_limits_err"]
    mem_lim_s = str(mem_lim) if mem_lim is not None else nvml["memory_p0_limits_err"]
    gfx_off_s = f"{gfx_off[0]} ({gfx_off[1]}..{gfx_off[2]})" if gfx_off is not None else nvml["graphics_p0_offset_err"]
    mem_off_s = f"{mem_off[0]} ({mem_off[1]}..{mem_off[2]})" if mem_off is not None else nvml["memory_p0_offset_err"]
    volt_s = f"{p40['volt_uv']/1000:.2f} mV" if p40["volt_uv"] is not None else "unavailable"
    def_pwr_s = f"{def_pwr_mw/1000:.0f}" if def_pwr_mw is not None else "n/a"
    rng_pwr_s = f"{min_pwr_mw/1000:.0f}..{max_pwr_mw/1000:.0f}" if (min_pwr_mw is not None and max_pwr_mw is not None) else "n/a"
    print(f"[VERIFY] NVML {nvml['pci_bus_id']}:")
    print(f"  graphics P0 MHz limits={gfx_lim_s}, offset={gfx_off_s}")
    print(f"  memory   P0 MHz limits={mem_lim_s}, offset={mem_off_s}")
    print(f"  power limit cur={nvml['power_limit_mw']} mW (default={def_pwr_s} W, range={rng_pwr_s} W), live core voltage={volt_s}")

    state, rc, detail = classify_state(
        diffs,
        p40_size_ok,
        gfx_lim,
        gfx_off,
        mem_off,
        mem_limits=mem_lim,
        default_power_mw=def_pwr_mw,
        power_min_mw=min_pwr_mw,
        profile=profile,
        vcap_mv=vcap_mv,
        mem_mhz=mem_mhz,
        loose_mem_timing=loose_mem_timing,
        power_w=power_w,
        live_image=img,
    )
    print(f"STATE: {state} -- {detail}")
    return rc


def _make_synthetic_p40_rom() -> bytes:
    """Build a minimal synthetic 0x45000 image containing only BIT 'B' and stock target bytes."""
    buf = bytearray(P40_EXPECTED_SIZE)
    bit_off = 0x1E0
    buf[bit_off : bit_off + 6] = b"\xff\xb8BIT\x00"
    struct.pack_into("<HBBB", buf, bit_off + 6, 0x0100, 12, 6, 1)
    struct.pack_into("<BBHH", buf, bit_off + 12, 0x42, 2, 5, 0x26E)
    struct.pack_into("<IB", buf, 0x26E, 0x86022300, 0x00)
    for p in build_profile_patches("unlock-1911", vcap_mv=950, mem_mhz=4600, loose_mem_timing=True, power_w=110):
        buf[p.offset : p.offset + len(p.stock_bytes)] = p.stock_bytes
    return bytes(buf)


def _apply_patches(base: bytes, patches: list[PatchSpec]) -> bytes:
    buf = bytearray(base)
    for p in patches:
        assert bytes(buf[p.offset : p.offset + len(p.stock_bytes)]) == p.stock_bytes
        buf[p.offset : p.offset + len(p.patch_bytes)] = p.patch_bytes
    return bytes(buf)


def cmd_test(rom_arg: str | None) -> int:
    try:
        rom_path, base = load_and_validate_baseline(rom_arg)
        source = f"real ROM ({rom_path})"
    except FileNotFoundError:
        base = _make_synthetic_p40_rom()
        validate_rom_bytes(base, source_label="synthetic fixture")
        source = "synthetic in-memory fixture (no local .rom dump)"

    for prof, vcap, mem, loose, pw, exp_count in (
        ("readback", None, None, False, None, 1),
        ("unlock-1911", None, None, False, None, 7),
        ("unlock-1911", 1000, None, False, None, 8),
        ("unlock-1911", 950, None, False, None, 9),
        ("unlock-1911", None, 4499, False, None, 10),
        ("unlock-1911", None, 4200, True, None, 11),
        ("unlock-1911", None, 4499, False, 150, 11),
        ("unlock-1911", None, 4600, False, None, 13),
        ("unlock-1911", None, 4600, True, None, 14),
    ):
        patches = build_profile_patches(prof, vcap, mem, loose, pw)
        validate_rom_bytes(base, patches, source)
        entries = build_entries_from_patches(patches)
        assert len(entries) == exp_count
        for e in entries:
            dec = decode_payload(bytes.fromhex(e["hex"]))
            assert dec["version_header"] == P40_VERSION_HEADER
            assert dec["offset"] == int(e["offset"], 16)
            assert dec["data"] == bytes.fromhex(e["patch_hex"])

    for fn, bad_vals in (
        (validate_vcap_mv, (799, 1069)),
        (validate_mem_mhz, (3615, 5001)),
        (validate_power_w, (99, 250)),
    ):
        for bad in bad_vals:
            try:
                fn(bad)
                raise AssertionError(f"Expected ValueError for {fn.__name__}({bad})")
            except ValueError:
                pass

    assert classify_state([], True, (544, 1531), (0, 0, 0), (0, 0, 0))[0] == "STOCK"

    rb_img = _apply_patches(base, build_profile_patches("readback"))
    rb_diffs = diff_ranges(base, rb_img)
    assert classify_state(rb_diffs, True, (544, 1531), (0, -100, 100), (0, 0, 0))[0] == "OVERRIDE_CONFIRMED_FULL"
    assert classify_state(rb_diffs, True, (544, 1531), (50, -100, 100), (0, 0, 0))[0] == "OVERRIDE_CONFIRMED_FULL"
    assert classify_state(rb_diffs, True, (544, 1531), (0, 0, 0), (0, 0, 0))[0] == "OVERRIDE_IMAGE_ONLY"

    u_img = _apply_patches(base, build_profile_patches("unlock-1911", mem_mhz=4600, loose_mem_timing=True, power_w=150))
    u_diffs = diff_ranges(base, u_img)
    assert detect_mem_mhz_from_image(u_img) == 4600
    assert detect_loose_mem_timing_from_image(u_img) is True
    assert detect_power_w_from_image(u_img) == 150
    assert classify_state(
        u_diffs, True, (544, 1911), (150, -200, 400), (0, -500, 500),
        mem_limits=(4600, 4600), default_power_mw=150000, power_min_mw=125000, live_image=u_img,
    )[0] == "OVERRIDE_CONFIRMED_FULL"
    assert classify_state(
        u_diffs, True, (544, 1911), (150, -200, 400), (0, -500, 500),
        mem_limits=(4600, 4600), default_power_mw=250000, power_min_mw=125000,
        profile="unlock-1911", mem_mhz=4600, loose_mem_timing=True, power_w=150,
    )[0] == "UNEXPECTED"

    v_img = _apply_patches(base, build_profile_patches("unlock-1911", vcap_mv=950, power_w=110))
    v_diffs = diff_ranges(base, v_img)
    assert detect_vcap_from_image(v_img) == 950
    assert detect_power_w_from_image(v_img) == 110
    assert classify_state(
        v_diffs, True, (544, 1911), (0, -200, 400), (0, -500, 500),
        default_power_mw=110000, power_min_mw=110000, live_image=v_img,
    )[0] == "OVERRIDE_CONFIRMED_FULL"

    assert classify_state([], False, (544, 1531), (0, 0, 0), (0, 0, 0))[0] == "UNEXPECTED"
    assert classify_state([(0x100, b"\x00", b"\x01")], True, (544, 1531), (0, 0, 0), (0, 0, 0))[0] == "UNEXPECTED"

    print(f"[TEST] All offline self-tests passed using {source}.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Portable Tesla P40 romOverrideXX profile builder and verifier")
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--build", action="store_true", help="Validate baseline ROM and print romOverrideXX entries")
    group.add_argument("--emit-json", action="store_true", help="Validate baseline ROM and emit JSON payload list")
    group.add_argument("--verify", action="store_true", help="Read live VBIOS/NVML state and compare against baseline")
    group.add_argument("--test", action="store_true", help="Run offline unit self-tests (uses synthetic fixture if no ROM dump exists)")
    ap.add_argument("--rom", default=None, help="Path to stock Tesla P40 86.02.23.00.00 ROM dump")
    ap.add_argument("--profile", choices=SUPPORTED_PROFILES, default=None, help="Override profile name")
    ap.add_argument("--vcap-mv", type=int, default=None, help=f"Optional VFE Equ[0] voltage cap ({VCAP_MIN_MV}..{VCAP_MAX_MV} mV)")
    ap.add_argument("--mem-mhz", type=int, default=None, help=f"Optional P0 MCLK / Applications Clocks cap ({MEM_MIN_MHZ}..{MEM_MAX_MHZ} MHz)")
    ap.add_argument("--loose-mem-timing", action="store_true", help="Switch P[1][3] Samsung timing strap Timing[3] -> Timing[5] (88/220/120/28)")
    ap.add_argument("--power-w", type=int, default=None, help=f"Optional P[11][2] boot default TGP ({POWER_MIN_W}..{POWER_MAX_W} W; max remains 250 W)")
    args = ap.parse_args()

    if args.build:
        return cmd_build(args.profile or "readback", args.vcap_mv, args.mem_mhz, args.loose_mem_timing, args.power_w, args.rom)
    if args.emit_json:
        return cmd_emit_json(args.profile or "readback", args.vcap_mv, args.mem_mhz, args.loose_mem_timing, args.power_w, args.rom)
    if args.verify:
        return cmd_verify(args.profile, args.vcap_mv, args.mem_mhz, args.loose_mem_timing, args.power_w, args.rom)
    return cmd_test(args.rom)


if __name__ == "__main__":
    sys.exit(main())
