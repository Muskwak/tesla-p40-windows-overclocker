"""Read-only NVAPI VBIOS dumper and offline Pascal BIT/Perf/Clock/Power table analyzer.

Run with 64-bit Python on Windows. Never modifies registry values, drivers, or GPU settings.
"""
import argparse
import ctypes as c
import hashlib
import json
import re
import struct
import sys
from pathlib import Path

DEFAULT_DUMP_DIR = Path(__file__).resolve().parent / "vbios_dumps"
MAX_VBIOS_SIZE = 0xFA000

# Undocumented/standard NVAPI QueryInterface IDs verified on driver 582.66
NVAPI_INITIALIZE = 0x0150E828
NVAPI_ENUM_PHYSICAL_GPUS = 0xE5AC921F
NVAPI_ENUM_TCC_PHYSICAL_GPUS = 0xD9930B07
NVAPI_GPU_GET_FULL_NAME = 0xCEEE8E9F
NVAPI_GPU_GET_BUS_ID = 0x1BE0B8E5
NVAPI_GPU_GET_VBIOS_VERSION_STRING = 0xA561FD7D
NVAPI_GPU_GET_VBIOS_IMAGE = 0xFC13EE11


class NvVbiosImageReq(c.Structure):
    _fields_ = [
        ("version", c.c_uint32),
        ("size", c.c_uint32),
        ("pImage", c.c_void_p),
    ]


def slugify(text: str) -> str:
    s = text.lower()
    s = s.replace("nvidia ", "").replace("geforce ", "")
    s = re.sub(r"[^a-z0-9.]+", "_", s).strip("_")
    return s


def dump_vbios_images(out_dir: Path, force: bool = False) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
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

    manifest = []
    dumped_paths = []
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
            name = nm_buf.value.decode("ascii", errors="replace").strip()
            vbios_ver = vb_buf.value.decode("ascii", errors="replace").strip()

            short_name = slugify(name).replace("_", "")
            filename = f"bus{bus_id.value}_{short_name}_{vbios_ver.lower()}.rom"
            if "tesla" in short_name:
                filename = f"bus{bus_id.value}_tesla_p40_{vbios_ver.lower()}.rom"
            elif "1070" in short_name:
                filename = f"bus{bus_id.value}_gtx1070_{vbios_ver.lower()}.rom"
            out_path = out_dir / filename

            img_buf = (c.c_ubyte * MAX_VBIOS_SIZE)()
            req = NvVbiosImageReq(0x00020010, MAX_VBIOS_SIZE, c.addressof(img_buf))
            rc = get_img(handles[i], c.byref(req))
            if rc != 0 or req.size < 0x200:
                raise RuntimeError(f"GetVbiosImage failed for {name} (bus {bus_id.value}): rc={rc} size={req.size}")
            raw = bytes(img_buf[: req.size])
            sha256 = hashlib.sha256(raw).hexdigest()

            if out_path.exists() and not force:
                existing_sha = hashlib.sha256(out_path.read_bytes()).hexdigest()
                status = "kept_existing"
                if existing_sha != sha256:
                    raise RuntimeError(
                        f"{out_path} already exists with different SHA-256 "
                        f"({existing_sha[:16]} != {sha256[:16]}). Use --force to overwrite."
                    )
            else:
                out_path.write_bytes(raw)
                status = "written"

            entry = {
                "file": out_path.name,
                "path": str(out_path),
                "mode": mode,
                "bus_id": bus_id.value,
                "name": name,
                "vbios_version": vbios_ver,
                "size": len(raw),
                "size_hex": f"{len(raw):#x}",
                "sha256": sha256,
                "status": status,
            }
            manifest.append(entry)
            dumped_paths.append(out_path)
            print(f"[DUMP] {status:13s} bus={bus_id.value} {mode:4s} {name} ({vbios_ver}) -> {out_path} ({len(raw)} B, sha256={sha256[:16]}...)")

    manifest_path = out_dir / "manifest.json"
    if not manifest_path.exists() or force:
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        print(f"[DUMP] wrote manifest: {manifest_path}")
    else:
        print(f"[DUMP] kept existing manifest: {manifest_path}")
    return dumped_paths


def parse_rom_chain(raw: bytes):
    """Parse PCI expansion ROM chain (55 AA + PCIR) and detect extended VN image."""
    images = []
    off = 0
    while off + 0x20 <= len(raw) and raw[off : off + 2] == b"\x55\xaa":
        pcir_off = struct.unpack_from("<H", raw, off + 0x18)[0]
        p = off + pcir_off
        if p + 0x16 > len(raw) or raw[p : p + 4] != b"PCIR":
            break
        vid, did, _, slen, srev = struct.unpack_from("<HHHHB", raw, p + 4)
        img_len_blk, code_rev, code_type, ind = struct.unpack_from("<HHBB", raw, p + 0x10)
        pcir_sz = img_len_blk * 512
        npde_off = (p + slen + 15) & ~15
        npde_sz = 0
        npde_ind = 0x80
        if npde_off + 0x0B <= len(raw) and raw[npde_off : npde_off + 4] == b"NPDE":
            npde_sz = struct.unpack_from("<H", raw, npde_off + 8)[0] * 512
            npde_ind = raw[npde_off + 10]
        eff_sz = npde_sz if npde_sz else pcir_sz
        images.append({
            "offset": off,
            "sig": raw[off : off + 2].hex(),
            "vid": vid,
            "did": did,
            "code_type": code_type,
            "pcir_sz": pcir_sz,
            "npde_sz": npde_sz,
            "eff_sz": eff_sz,
            "pcir_ind": ind,
            "npde_ind": npde_ind,
        })
        if eff_sz == 0:
            break
        off += eff_sz
        if (ind & 0x80) and (npde_ind & 0x80):
            break

    img0_sz = images[0]["eff_sz"] if images else 0
    img1_sz = images[1]["eff_sz"] if len(images) > 1 else 0
    img2_off = off
    img2_sig = raw[img2_off : img2_off + 2] if img2_off + 2 <= len(raw) else b""
    # On these Pascal ROMs, BIT pointers >= img0_sz refer into the logical stream
    # skipping the UEFI GOP image (code_type=0x03, img1_sz=0x10800).
    exp_delta = img1_sz if (len(images) > 1 and images[1]["code_type"] == 0x03 and img2_sig == b"VN") else 0
    return images, img0_sz, img1_sz, img2_off, img2_sig, exp_delta


def parse_bit(raw: bytes):
    bit_off = raw.find(b"\xff\xb8BIT\x00")
    if bit_off == -1:
        raise ValueError("BIT header not found")
    ver, hdr_sz, tok_sz, tok_cnt = struct.unpack_from("<HBBB", raw, bit_off + 6)
    tokens = {}
    for i in range(tok_cnt):
        t_off = bit_off + hdr_sz + i * tok_sz
        tid, dver, dsz, dptr = struct.unpack_from("<BBHH", raw, t_off)
        tokens[tid] = (dver, dsz, dptr)
    return bit_off, ver, tokens


def analyze_rom(rom_path: Path):
    raw = rom_path.read_bytes()
    sha256 = hashlib.sha256(raw).hexdigest()
    print(f"\n========================================================================")
    print(f"ROM: {rom_path}  size={len(raw)} ({len(raw):#x})  sha256={sha256}")
    print(f"========================================================================")

    images, img0_sz, img1_sz, img2_off, img2_sig, exp_delta = parse_rom_chain(raw)
    print("\n[A] PCI Expansion ROM chain")
    for idx, im in enumerate(images):
        print(
            f"  Image[{idx}] off={im['offset']:#07x} sig={im['sig']} dev={im['vid']:04x}:{im['did']:04x} "
            f"code_type={im['code_type']:#04x} pcir_sz={im['pcir_sz']:#x} npde_sz={im['npde_sz']:#x} "
            f"ind={im['pcir_ind']:#04x}/npde={im['npde_ind']:#04x}"
        )
    print(f"  Extended image @ {img2_off:#07x} sig={img2_sig.hex()} ({img2_sig!r})")
    print(f"  => img0_sz={img0_sz:#x}, img1_sz={img1_sz:#x}, exp_delta={exp_delta:#x}")

    def xlate(ptr: int) -> int:
        if ptr == 0:
            return 0
        return ptr + exp_delta if ptr >= img0_sz else ptr

    bit_off, bit_ver, tokens = parse_bit(raw)
    print(f"\n[B] BIT @ {bit_off:#x} (ver={bit_ver:#x}) -> BIOSDATA 'B'")
    bver_bytes = raw[tokens[0x42][2] : tokens[0x42][2] + 5]
    bver_u32_le, oem_u8 = struct.unpack_from("<IB", raw, tokens[0x42][2])
    bver_be_bytes = struct.pack(">I", bver_u32_le) + bytes([oem_u8])
    print(
        f"  BIT 'B' ptr={tokens[0x42][2]:#x} BiosVersion=0x{bver_u32_le:08x} OEM=0x{oem_u8:02x} "
        f"raw={bver_bytes.hex()}"
    )
    print(f"  romOverrideXX 5-byte filter header (BE version + OEM): {bver_be_bytes.hex(' ')}")

    c_ver, c_sz, c_ptr = tokens[0x43]
    c_ptrs = struct.unpack_from(f"<{c_sz // 4}I", raw, c_ptr)
    p_ver, p_sz, p_ptr = tokens[0x50]
    p_ptrs = struct.unpack_from(f"<{p_sz // 4}I", raw, p_ptr)

    print(f"\n[C] BIT 'C' CLOCK_PTRS @ {c_ptr:#x} (ver={c_ver}, {len(c_ptrs)} dwords)")
    for i, val in enumerate(c_ptrs):
        if val:
            fo = xlate(val)
            print(f"  C[{i:2d}] +{i*4:#04x} raw={val:#08x} -> file={fo:#07x} hdr={raw[fo:fo+16].hex()}")

    print(f"\n[D] BIT 'P' PERF_PTRS @ {p_ptr:#x} (ver={p_ver}, {len(p_ptrs)} dwords)")
    for i, val in enumerate(p_ptrs):
        if val:
            fo = xlate(val)
            print(f"  P[{i:2d}] +{i*4:#04x} raw={val:#08x} -> file={fo:#07x} hdr={raw[fo:fo+16].hex()}")

    # [C][2]: Clock Domains Table 3.0 (9 bytes/entry: <BBBhhBB)
    cd_off = xlate(c_ptrs[2])
    cd_ver, cd_hsz, cd_esz, cd_cnt = struct.unpack_from("<BBBB", raw, cd_off)
    print(f"\n[E] Clock Domains Table (C[2]) @ {cd_off:#07x} ver={cd_ver:#x} hsz={cd_hsz} esz={cd_esz} cnt={cd_cnt}")
    print(f"  Header: {raw[cd_off:cd_off+cd_hsz].hex(' ')}")
    for i in range(cd_cnt):
        eo = cd_off + cd_hsz + i * cd_esz
        ent = raw[eo : eo + cd_esz]
        f0, prog_first, prog_last = struct.unpack_from("<BBB", raw, eo)
        if f0 == 0x01:
            # Programmable domain: +3..+4 int16 minDelta, +5..+6 int16 maxDelta, +7..+8 flags/idx
            dmin, dmax, p0, p1 = struct.unpack_from("<hhBB", raw, eo + 3)
            print(
                f"  [{i:2d}] @{eo:#07x} raw={ent.hex(' ')} | "
                f"type=PROG prog=[{prog_first}..{prog_last}] "
                f"delta=[{dmin:+d}, {dmax:+d}] MHz (bytes@{eo+3:#07x}..{eo+6:#07x}, /2=[{dmin/2:+.0f}, {dmax/2:+.0f}]) "
                f"p0={p0:#04x} p1={p1:#04x}"
            )
        elif f0 == 0x00:
            fixed_mhz = struct.unpack_from("<H", raw, eo + 3)[0]
            print(
                f"  [{i:2d}] @{eo:#07x} raw={ent.hex(' ')} | "
                f"type=FIXED prog=[{prog_first:#x}..{prog_last:#x}] freq={fixed_mhz} MHz"
            )
        else:
            print(
                f"  [{i:2d}] @{eo:#07x} raw={ent.hex(' ')} | "
                f"type={f0:#04x} prog=[{prog_first}..{prog_last}] b3={ent[3]:#04x} b7={ent[7]:#04x} b8={ent[8]:#04x}"
            )

    # [C][3]: Clock Programming Table 1.0/3.0
    # Header: ver(1), hsz(1), base_sz(1), cnt(1), slave_sz(1), slave_cnt(1), sub_sz(1), sub_cnt(1)
    # Verified stride = base_sz + slave_sz*slave_cnt + sub_sz*sub_cnt = 13 + 3*4 + 2*1 = 27 (0x1b)
    cp_off = xlate(c_ptrs[3])
    cp_ver, cp_hsz, cp_base_sz, cp_cnt, cp_slave_sz, cp_slave_cnt, cp_sub_sz, cp_sub_cnt = struct.unpack_from(
        "<BBBBBBBB", raw, cp_off
    )
    cp_stride = cp_base_sz + cp_slave_sz * cp_slave_cnt + cp_sub_sz * cp_sub_cnt
    print(
        f"\n[F] Clock Programming Table (C[3]) @ {cp_off:#07x} ver={cp_ver:#x} hsz={cp_hsz} "
        f"base={cp_base_sz} cnt={cp_cnt} slave={cp_slave_sz}x{cp_slave_cnt} sub={cp_sub_sz}x{cp_sub_cnt} "
        f"stride={cp_stride}"
    )
    print(f"  Header: {raw[cp_off:cp_off+cp_hsz].hex(' ')}")
    for i in range(cp_cnt):
        eo = cp_off + cp_hsz + i * cp_stride
        ent = raw[eo : eo + cp_stride]
        f0 = ent[0]
        if f0 == 0x00 and ent[1] == 0 and ent[2] == 0:
            continue
        freq_max = struct.unpack_from("<H", ent, 1)[0]
        b3 = ent[3]
        dw5 = struct.unpack_from("<I", ent, 5)[0]
        vf_lo, vf_hi = ent[cp_stride - 2], ent[cp_stride - 1]
        note = ""
        if i == 12:
            note = f"  <-- GPC2CLK ceiling (/{2}={freq_max/2:.1f} MHz, dw@+5={dw5}, vf=[{vf_lo:#x}..{vf_hi:#x}])"
        elif i in (9, 10, 11):
            note = f"  <-- MCLK step (freqMax={freq_max} MHz)"
        print(
            f"  [{i:2d}] @{eo:#07x} type={f0:#04x} freqMax={freq_max:5d} (bytes@{eo+1:#07x}..{eo+2:#07x}) "
            f"b3={b3:#04x} dw5={dw5:#010x} vf=[{vf_lo:#04x},{vf_hi:#04x}]{note}"
        )

    # [P][0]: P-State Table 5.0
    # Header: ver(1), hsz(1), base_sz(1), pstate_cnt(1), clk_sz(1), clk_cnt(1) -> stride = base_sz + clk_sz*clk_cnt
    ps_off = xlate(p_ptrs[0])
    ps_ver, ps_hsz, ps_base_sz, ps_cnt, ps_clk_sz, ps_clk_cnt = struct.unpack_from("<BBBBBB", raw, ps_off)
    stride = ps_base_sz + ps_clk_sz * ps_clk_cnt
    print(
        f"\n[G] P-State Table (P[0]) @ {ps_off:#07x} ver={ps_ver:#x} hsz={ps_hsz} "
        f"base_sz={ps_base_sz} pcnt={ps_cnt} clk_sz={ps_clk_sz} clk_cnt={ps_clk_cnt} stride={stride}"
    )
    print(f"  Header: {raw[ps_off:ps_off+ps_hsz].hex(' ')}")
    for i in range(ps_cnt):
        eo = ps_off + ps_hsz + i * stride
        base = raw[eo : eo + ps_base_sz]
        pnum = base[0]
        if pnum == 0xFF:
            print(f"  PState[{i}] @{eo:#07x} DISABLED (id=0xff, base={base.hex(' ')})")
            continue
        pname = f"P{0x0F - pnum}" if pnum <= 0x0F else f"0x{pnum:02x}"
        print(f"  PState[{i}] {pname} (id={pnum:#04x}) @{eo:#07x} base={base.hex(' ')}")
        for j in range(ps_clk_cnt):
            co = eo + ps_base_sz + j * ps_clk_sz
            cb = raw[co : co + ps_clk_sz]
            nom = struct.unpack_from("<H", cb, 0)[0] & 0x3FFF
            dw = struct.unpack_from("<I", cb, 2)[0]
            mn = dw & 0x3FFF
            mx = (dw >> 14) & 0x3FFF
            fl = dw >> 28
            tag = ""
            if j == 0:
                tag = f"  [GPC2CLK: {mn/2:.1f}..{mx/2:.1f} MHz]"
            elif j == 2:
                tag = f"  [MCLK: {mn}..{mx} MHz]"
            print(
                f"    clk[{j}] @{co:#07x} {cb.hex(' ')} | "
                f"nom={nom:4d} min={mn:4d} max={mx:4d} fl={fl:#x}{tag}"
            )

    # [P][14]: VPState Table 2.0
    # Header: ver(1), hsz(1)=16, base_sz(1)=1, cnt(1)=15, clk_sz(1)=4, clk_cnt(1)=10 -> stride = 41
    vp_off = xlate(p_ptrs[14])
    vp_ver, vp_hsz, vp_base_sz, vp_cnt, vp_clk_sz, vp_clk_cnt = struct.unpack_from("<BBBBBB", raw, vp_off)
    vp_stride = vp_base_sz + vp_clk_sz * vp_clk_cnt
    print(
        f"\n[H] VPState Table (P[14]) @ {vp_off:#07x} ver={vp_ver:#x} hsz={vp_hsz} "
        f"base={vp_base_sz} cnt={vp_cnt} clk={vp_clk_sz}x{vp_clk_cnt} stride={vp_stride}"
    )
    print(f"  Header: {raw[vp_off:vp_off+vp_hsz].hex(' ')}")
    vp_indices = {
        "b6": raw[vp_off + 6],
        "b7(ratedTdp)": raw[vp_off + 7],
        "b8(boost)": raw[vp_off + 8],
        "b9(turboBoost)": raw[vp_off + 9],
        "b10(maxCustBoost)": raw[vp_off + 10],
        "b11": raw[vp_off + 11],
    }
    print("  Indices:", ", ".join(f"{k}={v}" for k, v in vp_indices.items()))
    for i in range(vp_cnt):
        eo = vp_off + vp_hsz + i * vp_stride
        pidx = raw[eo]
        if pidx == 0xFF:
            continue
        pname = f"P{0x0F - pidx}" if pidx <= 0x0F else f"0x{pidx:02x}"
        parts = []
        for j in range(vp_clk_cnt):
            co = eo + vp_base_sz + j * vp_clk_sz
            dw = struct.unpack_from("<I", raw, co)[0]
            if dw:
                target = dw & 0x3FFF
                min_eff = (dw >> 14) & 0x3FFF
                fl = dw >> 28
                if j == 0:
                    parts.append(f"c0/GPC2CLK@{co:#07x}={target} ({target/2:.1f} MHz, minEff={min_eff}, fl={fl:#x})")
                elif j == 2:
                    parts.append(f"c2/MCLK@{co:#07x}={target} MHz (minEff={min_eff}, fl={fl:#x})")
                else:
                    parts.append(f"c{j}@{co:#07x}=(target={target}, minEff={min_eff}, fl={fl:#x})")
        print(f"  VPS[{i:2d}] @{eo:#07x} ({pname}, id={pidx}): " + "; ".join(parts))

    # [P][11]: Power Policy Table 3.0
    pp_off = xlate(p_ptrs[11])
    pp_ver, pp_hsz, pp_esz, pp_cnt = struct.unpack_from("<BBBB", raw, pp_off)
    print(f"\n[I] Power Policy Table (P[11]) @ {pp_off:#07x} ver={pp_ver:#x} hsz={pp_hsz} esz={pp_esz} cnt={pp_cnt}")
    print(f"  Header: {raw[pp_off:pp_off+pp_hsz].hex(' ')}")
    for i in range(pp_cnt):
        eo = pp_off + pp_hsz + i * pp_esz
        ent = raw[eo : eo + pp_esz]
        ptype = ent[0]
        if ptype == 0:
            continue
        ch_idx = ent[1]
        l_min, l_rated, l_max = struct.unpack_from("<III", ent, 2)
        tag = "  <-- TGP / Total Board Power" if (i == 2 and ptype == 0x21) else ""
        print(
            f"  [{i:2d}] @{eo:#07x} type={ptype:#04x} ch={ch_idx:#04x} "
            f"min={l_min} rated={l_rated} max={l_max} (bytes@{eo+2:#07x}..{eo+13:#07x}){tag}"
        )

    # Raw header summaries for unparsed/auxiliary tables (do not guess inner fields)
    print("\n[J] Auxiliary table headers (raw, unparsed)")
    for label, ptrs, idx in (
        ("C[4] (AVFS/ADC candidate)", c_ptrs, 4),
        ("C[5] (Clock ctrl candidate)", c_ptrs, 5),
        ("C[6] (Freq ctrl/delta candidate)", c_ptrs, 6),
        ("P[8] (VFE Table 3.0)", p_ptrs, 8),
        ("P[10] (Power Topology 2.0)", p_ptrs, 10),
        ("P[15] (Thermal/VF aux)", p_ptrs, 15),
        ("P[16] (VFE aux)", p_ptrs, 16),
        ("P[20] (Thermal Policy 1.0)", p_ptrs, 20),
        ("P[26] (VoltRail 1.0)", p_ptrs, 26),
        ("P[27] (VoltDevice 1.0)", p_ptrs, 27),
        ("P[28] (VoltPolicy 1.0)", p_ptrs, 28),
    ):
        tbl_ptr = ptrs[idx] if idx < len(ptrs) else 0
        if tbl_ptr:
            to = xlate(tbl_ptr)
            print(f"  {label:38s} @{to:#07x}: {raw[to:to+24].hex(' ')}")


def main():
    ap = argparse.ArgumentParser(description="Read-only NVAPI VBIOS dumper and Pascal table analyzer")
    ap.add_argument("--dump", nargs="?", const=str(DEFAULT_DUMP_DIR), help="Dump live VBIOS images via NVAPI")
    ap.add_argument("--analyze", help="Analyze a dumped .rom file offline")
    ap.add_argument("--dump-and-analyze", action="store_true", help="Dump both GPUs to default dir and analyze them")
    ap.add_argument("--force", action="store_true", help="Allow overwriting existing dump files")
    args = ap.parse_args()

    if not args.dump and not args.analyze and not args.dump_and_analyze:
        ap.print_help()
        sys.exit(1)

    paths = []
    if args.dump_and_analyze or args.dump:
        out_dir = Path(args.dump) if args.dump else DEFAULT_DUMP_DIR
        paths.extend(dump_vbios_images(out_dir, force=args.force))

    if args.analyze:
        analyze_rom(Path(args.analyze))
    elif args.dump_and_analyze:
        for p in paths:
            analyze_rom(p)


if __name__ == "__main__":
    main()
