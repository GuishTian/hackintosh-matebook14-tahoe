#!/usr/bin/env python3
"""Patch the 21LE OEM DSDT for macOS.

Line-oriented port of the relevant stages of samwu07's
acpi/make-acpi-tables.ps1 (C1, C4-C10), validated by iasl + acpiexec:

  C1  method-local Externals       ..._PSn.PSnX -> root External (CondRefOf-guarded)

  C4  drop Name (_DEP, ...)          forward refs that abort the table load
  C5  static PC00._CRS              GPCL () -> fixed ECAM window, drop ^MC reads
  C6  XHCI/RHUB _PSx DVID check     If ((DVID == 0xFFFF)) -> If (Zero)
  C7  root PU2C/PU3C -> Names       macOS never runs the PCH NVS copy
  C8  root IM0n -> Name One         I2C controllers with a PNP0C50 device
  C9  OSYS default                 0x03E8 -> 0x07E5 in _INI
  C10 PS2K _STA -> XSTA             SSDT-PS2VIS supplies _STA on Darwin

Usage:
  patch_dsdt_21le.py --source DSDT.dsl --out DSDT-21LE.dsl --aml DSDT-21LE.aml
"""
from __future__ import annotations

import argparse
import pathlib
import re
import subprocess
import sys

IASL = "/home/guish/.cache/opencode-tmp/acpica-tool/usr/bin/iasl"


def _code(line: str) -> str:
    return line.split("//", 1)[0]


def _block_end(lines: list[str], start: int) -> int:
    depth = 0
    opened = False
    for i in range(start, len(lines)):
        for ch in _code(lines[i]):
            if ch == "{":
                depth += 1
                opened = True
            elif ch == "}":
                depth -= 1
        if opened and depth == 0:
            return i
    raise ValueError(f"unbalanced block starting at line {start + 1}")


def _find_first(lines: list[str], pattern: str, start: int = 0) -> int:
    rx = re.compile(pattern)
    for i in range(start, len(lines)):
        if rx.match(lines[i]):
            return i
    return -1


def _field_entry(lines: list[str], name: str) -> tuple[int, int] | None:
    """Return (field_start, entry_line) for a root-level Field entry."""
    rx = re.compile(rf"^\s*{name}\s*,")
    for i, line in enumerate(lines):
        if rx.match(line):
            # walk back to the enclosing Field line
            for j in range(i, -1, -1):
                if re.match(r"^\s*Field \(", lines[j]):
                    return j, i
    return None


def _set_field_name(lines: list[str], name: str, value: str, why: str) -> bool:
    hit = _field_entry(lines, name)
    if not hit:
        return False
    field_start, entry = hit
    close = _block_end(lines, field_start)
    lines[entry] = re.sub(rf"^(\s*){name}(\s*,)", rf"\1\2", lines[entry]) + f" // was {name}, now a Name below"
    lines.insert(close + 1, f"    Name ({name}, {value}) // {why}")
    return True


def _remove_decl(lines: list[str], start_rx: str) -> tuple[list[str], int]:
    """Drop declarations that may span several lines (balanced parentheses)."""
    out: list[str] = []
    removed = 0
    i = 0
    rx = re.compile(start_rx)
    while i < len(lines):
        if rx.match(lines[i]):
            depth = 0
            while i < len(lines):
                code = _code(lines[i])
                depth += code.count("(") - code.count(")")
                i += 1
                if depth <= 0:
                    break
            removed += 1
        else:
            out.append(lines[i])
            i += 1
    return out, removed


def patch(lines: list[str], max_bus: int, pu2: int, pu3: int) -> list[str]:
    log: list[str] = []

    # C1: Externals that point at objects created inside another method.
    # Replace them with a root External of the same leaf name: the call sites are
    # guarded by CondRefOf (...) and resolve to nothing at run time either way.
    bad_rx = re.compile(r"^\s*External \(.*\._PS\d+\.([A-Z0-9_]+),\s*(\w+)\)")
    full = "\n".join(lines)
    root_ext: dict[str, str] = {}
    kept: list[str] = []
    for line in lines:
        m = bad_rx.match(line)
        if m:
            leaf, typ = m.group(1), m.group(2)
            if not re.search(rf"^\s*Method \({leaf},", full, re.M):
                root_ext.setdefault(leaf, typ)
            continue
        kept.append(line)
    lines = kept
    if root_ext:
        idx = max((i for i, l in enumerate(lines) if l.strip().startswith("External (")), default=-1)
        lines[idx + 1:idx + 1] = [
            f"    External ({leaf}, {typ}) // replaces the method-local External()s above"
            for leaf, typ in root_ext.items()
        ]
    log.append(f"C1 method-local Externals replaced by root Externals: {', '.join(root_ext) or 'none'}")

    # C4: Name (_DEP, ...) -- forward references that abort the table load
    lines, removed_dep = _remove_decl(lines, r"^\s*Name \(_DEP,")
    log.append(f"C4 _DEP removed: {removed_dep}")

    # C5: static PC00._CRS
    pc00 = _find_first(lines, r"^\s*Device \(PC00\)\s*$")
    if pc00 >= 0:
        crs = _find_first(lines, r"^\s*Method \(_CRS,", pc00)
        end = _block_end(lines, crs)
        ecam = (max_bus + 2) * 0x100000
        replaced = removed = 0
        i = end
        while i >= crs:
            if re.match(r"^\s*If \(\^MC\.", lines[i]):
                b_end = _block_end(lines, i)
                del lines[i:b_end + 1]
                removed += 1
            elif "GPCL ()" in lines[i]:
                lines[i] = lines[i].replace(
                    "GPCL ()", f"0x{ecam:08X} /* static (was GPCL ()): bus 0..0x{max_bus:02X} */")
                replaced += 1
            i -= 1
        log.append(f"C5 PC00._CRS: GPCL replaced {replaced}, ^MC blocks removed {removed}")
    else:
        log.append("C5 PC00._CRS: PC00 not found")

    # C6: XHCI/RHUB _PSx DVID check (all copies in the table)
    n = 0
    for i, line in enumerate(lines):
        if re.match(r"^\s*If \(\(DVID == 0xFFFF\)\)\s*$", line):
            lines[i] = re.sub(
                r"If \(\(DVID == 0xFFFF\)\)",
                "If (Zero) // was: If ((DVID == 0xFFFF)), a PCI_Config read that fails on macOS",
                line)
            n += 1
    log.append(f"C6 XHCI _PSx DVID checks skipped: {n}")

    # C7/C8: root Field entries -> fixed Names
    for name, value, why in (
        ("PU2C", f"0x{pu2:02X}", "USB2 ports of PC00.XHCI.RHUB (macOS never runs the PCH NVS copy)"),
        ("PU3C", f"0x{pu3:02X}", "USB3 ports of PC00.XHCI.RHUB"),
        ("IM00", "One", "I2C0 in PCI mode, so its _PS0/_PS3/_DSM exist (HID-over-I2C touchpad)"),
    ):
        ok = _set_field_name(lines, name, value, why)
        log.append(f"{'C7' if name.startswith('PU') else 'C8'} {name} -> Name {value}: {'applied' if ok else 'not found'}")

    # XHCI-local PU2C/PU3C names are shadowed by the root Names now
    for old, new in (("PU2C", "XU2C"), ("PU3C", "XU3C")):
        cnt = 0
        for i, line in enumerate(lines):
            if re.match(rf"^\s*Name \({old}, Zero\)\s*$", line):
                lines[i] = line.replace(f"Name ({old}, Zero)", f"Name ({new}, Zero) // was {old}: XHCI now uses the root value")
                cnt += 1
        log.append(f"C7 local {old} renamed {new}: {cnt}")

    # C9: OSYS default in _INI
    for i, line in enumerate(lines):
        if re.match(r"^\s*OSYS = 0x03E8\s*$", line):
            lines[i] = line.replace(
                "OSYS = 0x03E8",
                "OSYS = 0x07E5 // was 0x03E8: macOS answers no to _OSI (\"Windows ...\"), so OSYS stayed at 2000")
            log.append(f"C9 OSYS default 0x03E8 -> 0x07E5 at line {i + 1}")
            break
    else:
        log.append("C9 OSYS default: not found")

    # C10: PS2K _STA -> XSTA (SSDT-PS2VIS supplies _STA on Darwin)
    ps2k = _find_first(lines, r"^\s*Device \(PS2K\)\s*$")
    if ps2k >= 0:
        sta = _find_first(lines, r"^\s*Method \(_STA,", ps2k)
        if sta >= 0 and sta < ps2k + 40:
            lines[sta] = lines[sta].replace("Method (_STA,", "Method (XSTA,")
            log.append("C10 PS2K _STA -> XSTA: applied")
        else:
            log.append("C10 PS2K _STA -> XSTA: _STA not found")
    else:
        log.append("C10 PS2K _STA -> XSTA: PS2K not found")

    for entry in log:
        print(entry)
    return lines


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True, help="disassembled OEM DSDT (.dsl)")
    ap.add_argument("--out", required=True, help="patched .dsl")
    ap.add_argument("--aml", help="compiled .aml (needs iasl)")
    ap.add_argument("--iasl", default=IASL)
    ap.add_argument("--max-bus", type=lambda v: int(v, 0), default=0x1F)
    ap.add_argument("--pu2", type=lambda v: int(v, 0), default=0x0C)
    ap.add_argument("--pu3", type=lambda v: int(v, 0), default=0x02)
    args = ap.parse_args()

    lines = pathlib.Path(args.source).read_text(encoding="utf-8", errors="replace").splitlines()
    lines = patch(lines, args.max_bus, args.pu2, args.pu3)
    out = pathlib.Path(args.out)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    if args.aml:
        r = subprocess.run([args.iasl, "-p", str(pathlib.Path(args.aml).with_suffix("")), str(out)], check=False)
        return r.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
