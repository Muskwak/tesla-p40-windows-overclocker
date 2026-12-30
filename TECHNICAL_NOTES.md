# Technical Notes — `nvlddmkm.sys` `romOverrideXX` on Pascal (582.66)

## How `romOverride00`–`romOverrideFF` works on Windows

Static analysis of stock WHQL `nvlddmkm.sys` (`32.0.15.8266` / driver `582.66`, ImageBase `0x140000000`):

1. During adapter init (`gpu_init` at `0x1400E6B90`), `vbiosExtractImage` (`0x14017B3C0`) loads the prefix-stripped VBIOS image (`55 AA` at offset `0`) into `pVbios->pImage` (`[pVbios+0x2E8]`).
2. `vbiosInit` (`0x14017EB60`) parses BIT tables on pass 0 (`0x1405D13C0`), populating `[pVbios+0x3BC]` (version) and `[pVbios+0x3C0]` (OEM byte).
3. Immediately after, on pass 0, `vbiosInit` **unconditionally** calls `0x14017A540(pGpu, pVbios)` at `0x14017ECCD` — with **no architecture, GSP, or `EnableGpuFirmware` gate**.
4. `0x14017A540` loops `0x00..0xFF` reading `romOverride00`..`romOverrideFF` (uppercase hex, stopping at the first missing value) as `REG_BINARY` (max `0x100` bytes) from the adapter's driver class key (`HKLM\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\XXXX`).
5. If any entry matches and patches `pVbios->pImage`, `[pVbios+0x2F8]` is cleared and `vbiosInit` runs pass 1 to **re-parse all BIT/clock/power/voltage tables from the patched host-RAM copy**. No cryptographic signature check runs on patched host-RAM data tables.
6. `NvAPI_GPU_GetVbiosImage` (`0xFC13EE11`, struct version `0x00020010`) reads live `pVbios->pImage` directly, making every patch byte-verifiable at runtime.

### `REG_BINARY` payload format (10 + N bytes, max 256 B)

| Bytes | Type | Meaning |
|---|---|---|
| `0..3` | BE `uint32` | VBIOS version compared to `[pVbios+0x3BC]` (`00 00 00 00` = wildcard). For P40 `86.02.23.00.00`: `86 02 23 00`. |
| `4` | `uint8` | OEM byte compared to `[pVbios+0x3C0]` (checked only when version and OEM are non-zero). For P40: `00`. |
| `5..8` | LE `uint32` | Byte offset into `pVbios->pImage`. |
| `9` | `uint8` | Replacement byte count `N` (`0..246`). |
| `10..10+N-1` | bytes | Replacement bytes copied into `pVbios->pImage[offset..]`. |

---

## Verified Tesla P40 (`86.02.23.00.00`, `0x45000` B) offsets

PCI ROM chain: `img0 = 0xf200` (`code_type=0x00`), `img1 = 0x10800` (`code_type=0x03` UEFI GOP), extended `VN` image at `0x1fa00` (`exp_delta = 0x10800` for BIT pointers `>= 0xf200`).

| Table / Field | Offset in `pVbios->pImage` | Stock value | Notes |
|---|---|---|---|
| **Clock Domains `C[2][0]`** (GPC2CLK OC delta) | `0x0774D..0x07750` | `00 00 00 00` | Signed `int16` min, max in GPC2CLK MHz (NVML reports `÷2`). |
| **Clock Domains `C[2][2]`** (MCLK OC delta) | `0x0775F..0x07762` | `00 00 00 00` | Signed `int16` min, max (NVML reports `×2`). |
| **Clock Programming `C[3][10]`** (MCLK) | `0x078B2..0x078B3` | `3615` (`1f 0e`) | Active P0 MCLK frequency entry. |
| **Clock Programming `C[3][11]`** (MCLK) | `0x078CD..0x078CE` | `4513` (`a1 11`) | Upper MCLK programming entry; raised to `5013` when `mem_mhz > 4499`. |
| **Clock Programming `C[3][12]`** (GPC2CLK) | `0x078E8..0x078E9` | `3822` (`1911 MHz`) | Stock VF curve core ceiling. |
| **P-State 5.0 `P[0]` P0 `clk[0]`** (GPC2CLK) | `0x2D70F..0x2D712` | `1088..3062` (`544..1531 MHz`) | Packed 14-bit `min \| (max << 14)`. |
| **P-State 5.0 `P[0]` P0 `clk[1]`** (XBAR2CLK) | `0x2D715..0x2D718` | `1417..2986` | Raised to `1417..3695` in `unlock-1911`. |
| **P-State 5.0 `P[0]` P0 `clk[2]`** (MCLK) | `0x2D719..0x2D71E` | `nom=min=max=3615` | `uint16 nom` + packed 14-bit `min \| (max << 14)`. |
| **P-State 5.0 `P[0]` P0 `clk[3]`** (SYS2CLK) | `0x2D721..0x2D724` | `1316..2759` | Raised to `1316..3417` in `unlock-1911`. |
| **VPState 2.0 `P[14]` `VPS[0]` `clk[2]`** (MCLK) | `0x2D75C..0x2D75F` | `3615, 3615` | Packed 14-bit `target \| (minEff << 14)`. |
| **VPState 2.0 `P[14]` `VPS[1]` & `VPS[3]`** | `0x2D77D`, `0x2D7CF` | `3062, 3062` (`1531 MHz`) | Raised to `3822` (`1911 MHz`). `VPS[0]`/`VPS[2]` remain `1303.5 MHz`. |
| **Memory Clock Table `P[1][3]`** (`lo..hi`) | `0x2DB68..0x2DB6B` | `3351..4499 MHz` | Extended to `3351..5000 MHz` when `mem_mhz > 4499`. |
| **Memory Clock Table `P[1][4]`** (`lo`) | `0x2DBEA..0x2DBEB` | `4500 MHz` | Shifted to `5001 MHz` when `mem_mhz > 4499` to avoid range overlap. |
| **Samsung Timing Strap `P[1][3]` `sub0`** | `0x2DB7C` | `0x03` (`Timing[3]`) | Keep at `0x03`. `0x05` (`Timing[5]`, byte 51 = `0x00`) is unvalidated for P40 clamshell and hangs the GPU. |
| **Memory Timing Table `P[2]`** | `0x2DD0A` | `Timing[3]@0x2DDDC` | `Timing[3]`: `84/209/114/27` (byte 51 = `0x03`); unused `Timing[5]@0x2DE64`: `88/220/120/28` (byte 51 = `0x00`, hangs GPU). |
| **InfoROM / BBX Partition** | `0x38000..0x44FFF` | mutable | Contains NVIDIA `BBX`, `ECC`, `PBL`, etc. telemetry records updated across boots; excluded from diff verification by `verify_override.py`. |
| **Power Policy 3.0 `P[11][2]`** (TGP, mW) | `0x302AE..0x302B9` | `125000 / 250000 / 250000` | `min / rated (boot default) / max`. |
| **VoltRail `P[26][0]`** (`bootVoltage`, µV) | `0x04E5C..0x04E5F` | `1,000,000 µV` | `altRelLimit` index at `0x04E61` is `0xFF` (disabled). |
| **VFE Table 3.0 `P[8]` `Equ[0]`** (`V_relLimit`) | `0x2F030..0x2F03F` | `1e6, 1.06875e6, 1.15640625e6, -1718.75` | 4× LE `float32` µV: `outRangeMin, outRangeMax, c0, c1` (per °C). |

## Why naive NVML memory offsets fail on Tesla P40

Unlike GeForce cards, the Tesla P40 enforces **`Applications Clocks Memory = 3615 MHz`** from `P[0]` P0 `clk[2]` and `VPS[0]` `clk[2]`. Applying a positive `nvmlDeviceSetClockOffsets` memory offset moves the P0 memory VF point above `3615 MHz` (e.g. `3665 MHz`), which causes the driver to disqualify P0 and fall back to **P8 (`544 / 405 MHz`)**. Patching `C[3][10]`, `P[0]` P0 `clk[2]`, and `VPS[0]` `clk[2]` together keeps P0 valid and raises real hardware MCLK linearly.

## NVAPI interfaces verified on driver 582.66

| Function | `nvapi_QueryInterface` ID | Struct version / notes |
|---|---|---|
| `NvAPI_GPU_GetVbiosImage` | `0xFC13EE11` | `0x00020010`, buffer `0xFA000` |
| `NvAPI_GPU_GetCurrentVoltage` | `0x465F9BCF` | `0x0001004C`, voltage in µV at `dword[10]` |
| `NvAPI_GPU_GetClockBoostMask` | `0x507B4B59` | `0x0001182C`, 32-byte mask at offset `4` |
| `NvAPI_GPU_GetVFPCurve` | `0x21537AD4` | `0x00011C28`, 28-byte entries from offset `64` |
| `NvAPI_GPU_GetRamMaker` / `Type` / `BusWidth` | `0x42AEA16A` / `0x57F7CAAC` / `0x7975C581` | Returns vendor/type/width |
