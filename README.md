# Tesla P40 Windows Overclocker

Reversible **host-RAM VBIOS overclocker** for the **NVIDIA Tesla P40** (`VEN_10DE&DEV_1B38`, TCC mode) on Windows using NVIDIA's built-in `nvlddmkm.sys` `romOverride00`–`romOverrideFF` registry mechanism.

- **No EEPROM flashing** (physical VBIOS chip is never written)
- **No Windows Test Mode** or driver binary patching (works on stock WHQL driver `582.66` / `32.0.15.8266`)
- **No custom bootloader / UEFI loader**
- **Instant revert** back to byte-identical stock firmware in RAM

> [!CAUTION]
> **USE ENTIRELY AT YOUR OWN RISK.** This software modifies Windows registry keys read by the NVIDIA kernel display driver during initialization and runs hardware outside NVIDIA's factory specifications. Under the **MIT License**, it is provided **"AS IS" with NO WARRANTY** of any kind. Overclocking, undervolting, or altering firmware tables can cause crashes, driver resets, silent data corruption, OS instability, or permanent hardware damage.

> [!WARNING]
> **READ BEFORE RUNNING:**
> - **Unmonitored VRAM thermals:** The Tesla P40 is a **passively cooled datacenter card**. Only the GP102 core temperature is reported by `nvidia-smi` — **the 24 GDDR5 chips (12 on the rear PCB) have no temperature sensor**. Ensure active, sustained airflow across both sides of the card before raising memory clocks.
> - **Silent corruption with ECC disabled:** With ECC off (24 GiB usable), unstable memory or core clocks can silently corrupt computations or model weights before causing a crash. Always validate with `p40_bench.py` (`INTEGRITY: PASS (0 bit errors)` and identical SGEMM `L2_norm`) and run a multi-GB soak before trusting any setting.
> - **Strict version scope:** Hardcoded offsets are verified **only** for Tesla P40 VBIOS **`86.02.23.00.00`** (`0x45000` bytes) on Windows driver **`582.66`** (`32.0.15.8266`). Every entry is version-locked (`86 02 23 00 00`) and verified against stock bytes before writing. **Do NOT reuse these offsets on `86.02.23.00.01`, GTX 1070, or any other card/VBIOS.**
> - **No firmware included:** This repository does **not** redistribute NVIDIA VBIOS binaries. You dump your own card's stock VBIOS locally into `vbios_dumps/` (Git-ignored).
> - **Driver safety:** Never run on a primary display GPU. Scripts match strictly by PCI hardware ID `VEN_10DE&DEV_1B38` (never by Windows `DriverDesc`, which may show a cosmetic label such as `NVIDIA P106-100` on force-installed packages).

---

## What It Unlocks

| Feature | Stock Tesla P40 | With this toolkit |
|---|---|---|
| Core clock ceiling (`P[0]` / `P[14]`) | `1531 MHz` | **`1911 MHz`** (stock VF curve max) |
| Core OC offset range (`C[2][0]`) | `0..0 MHz` (locked) | **`-200..+400 MHz`** live via NVML |
| Memory OC offset range (`C[2][2]`) | `0..0 MHz` (locked) | **`-500..+500 MHz`** live via NVML |
| P0 Memory clock (`MCLK`) | `3615 MHz` (`7.23 Gbps`) | **`3616..5000 MHz`** (avoids P8 fallback; uses validated stock `Timing[3]`) |
| Voltage cap (`VFE Equ[0]`) | `1068.75 mV` tapered | Flat deterministic cap **`800..1068 mV`** (+ boot voltage matched) |
| Persistent boot power limit (`P[11][2]`) | `250 W` (`125..250 W`) | Configurable boot default **`100..249 W`** (`250 W` max stays available) |

## Files

| File | Purpose |
|---|---|
| `override.ps1` | Main PowerShell controller (`Check`, `Apply`, `Verify`, `Revert`). Restarts only the P40 PnP device. |
| `verify_override.py` | Payload generator (`--build`, `--emit-json`, `--test`) and live NVAPI/NVML readback verifier (`--verify`). |
| `pascal_vbios_inspect.py` | Read-only NVAPI VBIOS dumper and offline BIT/Clock/PState/VPState/Power table analyzer. |
| `set_offset.py` | Inspect or set live P0 graphics/memory clock offsets via NVML `nvmlDeviceSetClockOffsets`. |
| `vf_inspect.py` | Read-only live NVAPI VF curve, core voltage, `VoltRail[0]`, `VFE Equ[0]`, and `P[0]`/`P[14]` inspector. |
| `p40_bench.py` | CuPy VRAM bandwidth + bit-exact XOR integrity + FP32 SGEMM benchmark with live NVML/NVAPI telemetry. |
| `daily.ps1` | One-click runtime tuner (`Status`, `Apply`, `Reset`) setting `-pl`, `-ac`, and `set_offset.py`. |
| `P40_Daily.bat` | Double-clickable, self-elevating launcher for `daily.ps1`. |
| `TECHNICAL_NOTES.md` | Exact `nvlddmkm.sys` `romOverrideXX` format, verified offsets, and NVAPI interface IDs. |

---

## Requirements

- Windows 10/11 x64 with **NVIDIA driver `582.66` (`32.0.15.8266`)**
- Tesla P40 running VBIOS **`86.02.23.00.00`** in TCC mode
- **64-bit Python 3.10+** (stdlib only for override/inspect/offset tools; `cupy` required for `p40_bench.py`)
- Administrator PowerShell for `Apply`, `Revert`, `set_offset.py <offset>`, and `daily.ps1 Apply`

---

## Quick Start

### 1. Dump your own stock VBIOS (read-only)
```powershell
python pascal_vbios_inspect.py --dump
```
This saves your stock ROM under `vbios_dumps/` (Git-ignored). Make sure the filename contains `86.02.23.00.00`.

### 2. Verify read-only state & self-tests
```powershell
python verify_override.py --test
.\override.ps1 Check
python vf_inspect.py
```

### 3. Safe first test (`readback` profile)
Tests that `nvlddmkm.sys` applies `romOverride00` and re-parses `C[2][0]` (`-100..+100 MHz` offset bounds) without changing any clock ceiling, voltage, or power limit (Administrator PowerShell):
```powershell
.\override.ps1 Apply -Profile readback
```
Expect `STATE: OVERRIDE_CONFIRMED_FULL`.

### 4. Unlock `1911 MHz` core ceiling + memory OC
```powershell
# Unlock core ceiling (1911 MHz) and core/memory offset ranges
.\override.ps1 Apply -Profile unlock-1911 -Force

# Raise P0 memory clock (step conservatively: 3715 -> 3815 -> 4004 -> ... -> 4499)
.\override.ps1 Apply -Profile unlock-1911 -MemMhz 3715 -Force
python p40_bench.py --mem-mb 4096 --mem-iters 25

# Optional: add a flat VFE Equ[0] hardware voltage cap (800..1068 mV)
.\override.ps1 Apply -Profile unlock-1911 -MemMhz 4499 -VcapMv 950 -Force

# Optional: bake a lower persistent boot power limit (100..249 W; max remains 250 W)
.\override.ps1 Apply -Profile unlock-1911 -MemMhz 4499 -PowerW 150 -Force
```

> [!CAUTION]
> **Do NOT switch `P[1][3]` to unused `Timing[5]` (`@0x2DB7C: 0x03 → 0x05`).** Unlike GeForce GTX 1070 ROMs, Tesla P40 `Timing[5]` (`byte 51 = 0x00` vs `0x03` in `Timing[3]`) is unvalidated for the 24-chip clamshell bus and **hangs the GPU** (`nvidia-smi` stops responding until reboot). Keep stock `Timing[3]`.

> [!NOTE]
> `-MemMhz` accepts `3616..5000 MHz`. Values above `4499 MHz` append 3 boundary-extension patches (`C[3][11]`, `P[1][3].hi`, `P[1][4].lo`) to stay cleanly on `P[1][3]`. Always test incrementally and monitor both bandwidth linearity and bit errors.

### 5. Apply runtime clocks, offset & power limit
Registry overrides persist across reboots; NVML runtime offsets, `-ac`, and `-pl` do not. Run `daily.ps1` after booting (Administrator PowerShell):
```powershell
.\daily.ps1 Status
.\daily.ps1 Apply -PowerW 150 -CoreOffset 150 -TargetCoreMhz 1911 -Bench
.\daily.ps1 Reset
```
You can also copy `P40_Daily.bat` to your Desktop (edit `TOOLKIT_DIR` inside to point at your clone folder) for a double-click, self-elevating launcher.

### 6. Reverting to stock & Safe Mode recovery
Remove all `romOverride*` values on the P40 adapter and restart only the P40 device:
```powershell
.\override.ps1 Revert
```
Confirm `.\override.ps1 Check` reports `STATE: STOCK`.

If a GPU hangs or stops responding to `nvidia-smi`, clear the registry entries without restarting the driver, then reboot Windows:
```powershell
.\override.ps1 Revert -NoRestart
```

If a configuration ever causes a driver crash at startup, boot Windows into **Safe Mode**, open Administrator PowerShell/CMD, find the P40's class subkey (`0000`..`0009` matching `10DE:1B38`), and delete the override values:
```cmd
reg delete "HKLM\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\XXXX" /v romOverride00 /f
```
Repeat for `romOverride01`..`romOverride0D` as needed, then reboot normally.

---

## Verified Benchmark Results (Samsung GDDR5, `86.02.23.00.00`, Driver `582.66`)

Measured on a single Tesla P40 (TCC mode, ECC disabled, active desktop-case airflow) using `p40_bench.py`:

### Memory scaling (tight stock `Timing[3]`, 12 GiB XOR sweep, `250 W` cap)
| Target `-MemMhz` | Live `MEM MHz` | Measured Bandwidth | vs Stock | Bit Errors |
|---|---|---|---|---|
| Stock `3615` | `3615 MHz` | `292.62 GB/s` | Baseline | `0` |
| `3715` | `3717 MHz` | `300.99 GB/s` | `+2.9%` | `0` |
| `3815` | `3813 MHz` | `309.78 GB/s` | `+5.9%` | `0` |
| `3915` | `3915 MHz` | `317.87 GB/s` | `+8.6%` | `0` |
| `4004` | `4006 MHz` | `326.15 GB/s` | `+11.5%` | `0` |
| `4100` | `4100 MHz` | `334.66 GB/s` | `+14.4%` | `0` |
| `4200` | `4201 MHz` | `343.88 GB/s` | `+17.5%` | `0` |
| `4300` | `4303 MHz` | `353.11 GB/s` | `+20.7%` | `0` |
| `4400` | `4398 MHz` | `361.90 GB/s` | `+23.7%` | `0` |
| `4499` | `4498 MHz` | `370.92 GB/s` | `+26.8%` | `0` |
| `4600` | `4608 MHz` | **`381.29 GB/s`** | **`+30.3%`** | `0` (12 GiB) |
| `4700` | `4698 MHz` | `389.53 GB/s` | `+33.1%` | **`FAIL (112 mismatches)`** |

At `4698 MHz` (`Timing[3]`), bandwidth stayed linear (`389.53 GB/s`) and SGEMM did not crash, yet the 12 GiB XOR test caught **112 silent bit flips** — illustrating why bit-exact integrity testing is essential with ECC disabled. For daily use, **`4499 MHz`** (`~200 MHz` margin below the error wall) passed a sustained thermal soak (`18 GiB × 300` iters, `20.85 s`, **~7.73 TB** transferred): **`370.84 GB/s`**, `61°C` max core temp, **`0` bit errors**.

### Power-efficiency curve (`4498 MHz` MCLK + `+150 MHz` core offset)
| Power Limit | VRAM Bandwidth | Phase 1 SM / V / Temp | FP32 SGEMM | `L2_norm` |
|---|---|---|---|---|
| Stock (`3615`, `250 W`) | `292.62 GB/s` | `1303 MHz` / `762 mV` / `43°C` | `9.18 TFLOPS` | `262206.593750` |
| `125 W` | `367.02 GB/s` | `1126 MHz` / `675 mV` / `44°C` | `6.31 TFLOPS` | `262206.593750` |
| **`150 W` (BW knee)** | **`372.01 GB/s`** | **`1518 MHz` / `812.5 mV` / `45°C`** | `7.81 TFLOPS` | `262206.593750` |
| **`175 W` (balanced)** | **`370.95 GB/s`** | **`1721 MHz` / `925 mV` / `47°C`** | **`8.60 TFLOPS`** | `262206.593750` |
| `250 W` (max perf) | `370.29 GB/s` | `1873 MHz` / `1062.5 mV` / `52°C` | **`9.99 TFLOPS`** | `262206.593750` |

*Individual silicon varies — your card may clock higher or lower depending on GDDR5 bin, PCB routing, and cooling.*

---

## Acknowledgments & Prior Art

- [ansorgii/p40-ram-shadow-overclock](https://github.com/ansorgii/p40-ram-shadow-overclock) — Linux RAM-shadow VBIOS research demonstrating Tesla P40 clock unlocks without EEPROM flashing.
- [panchovix/nvidia-windows-vbios-vix-loader](https://github.com/panchovix/nvidia-windows-vbios-vix-loader) — documenting NVIDIA's Windows per-adapter VBIOS registry override mechanism.

## License

[MIT](LICENSE) — Copyright (c) 2026 Muskwak.
