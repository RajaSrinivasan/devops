#!/usr/bin/env python3
"""Check stm32f4crc --elf against objcopy binaries and an independent CRC.

Usage:
  test_elf_crc.py [--tool PATH] [--elf FILE ...] [--output DIR]

Without --elf, the test builds small ARM images with the ARM toolchain.
Additional --elf files are checked as well.
"""
import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import traceback

ROOT = Path(__file__).resolve().parents[2]
FLASH = 0x08000000


def run(args, ok=True, env=None):
    p = subprocess.run([str(a) for a in args], text=True, capture_output=True, env=env)
    if ok and p.returncode != 0:
        raise RuntimeError(f"command failed ({p.returncode}): {args}\n{p.stdout}{p.stderr}")
    return p


def reference(data):
    crc = 0xFFFFFFFF
    data = data + b"\x00" * ((-len(data)) % 4)
    for i in range(0, len(data), 4):
        crc ^= int.from_bytes(data[i:i + 4], "little")
        for _ in range(32):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
    return crc


ASSEMBLY = r"""
    .syntax unified
    .cpu cortex-m4
    .thumb
    .section .vectors,"a"
    .word 0x20001000
    .word _start
    .section .text,"ax"
    .global _start
    .thumb_func
_start:
    bx lr
    .byte 0x11, 0x22, 0x33
    .section .ARM.extab,"a"
    .byte 0x91, 0x82, 0x73
    .section .rodata,"a"
    .byte 0x01, 0x02, 0x03, 0x04, 0x55, 0x66, 0x77
    .section .data,"aw"
    .byte 0x78, 0x56, 0x34, 0x12, 0xEF, 0xBE, 0xAD, 0xDE, 0xA5
    .section .ccmdata,"aw"
    .byte 0xC0, 0xC1, 0xC2, 0xC3, 0xC4
    .section .bss,"aw",%nobits
    .space 16
"""


def linker(split, ccm):
    text_end = "__text_end = .;" if split else ""
    rodata_start = "__rodata_start = .;" if split else ""
    ccm_input = "*(.ccmdata)" if ccm else ""
    return f"""
ENTRY(_start)
MEMORY {{
  flash (rx) : ORIGIN = 0x08000000, LENGTH = 1024K
  sram (rwx) : ORIGIN = 0x20000000, LENGTH = 128K
  ccm (rw) : ORIGIN = 0x10000000, LENGTH = 64K
}}
SECTIONS {{
  .text : {{ KEEP(*(.vectors)) *(.text*) {text_end} }} > flash
  .ARM.extab : {{ *(.ARM.extab*) }} > flash
  .rodata : ALIGN(8) {{
    {rodata_start}
    *(.rodata*)
    . = ALIGN(4);
    __rom_end = .;
  }} > flash
  __data_load = __rom_end;
  .data : AT(__data_load) {{
    __data_start = .;
    *(.data*)
    . = ALIGN(4);
    __data_end = .;
  }} > sram
  __ccmdata_load = __data_load + (__data_end - __data_start);
  .ccmdata : AT(__ccmdata_load) {{
    __ccmdata_start = .;
    {ccm_input}
    . = ALIGN(4);
    __ccmdata_end = .;
  }} > ccm
  .bss (NOLOAD) : {{
    __bss_start = .;
    *(.bss*)
    __bss_end = .;
    __interrupt_stack_start = .;
    . += 64;
    __interrupt_stack_end = .;
    __stack_start = .;
    . += 128;
    __stack_end = .;
    __heap_start = .;
    . += 256;
    __heap_end = .;
  }} > sram
}}
"""


def build(work, name, split=False, ccm=True):
    src = work / "sample.s"
    obj = work / "sample.o"
    ld = work / f"{name}.ld"
    elf = work / f"{name}.elf"
    src.write_text(ASSEMBLY)
    ld.write_text(linker(split, ccm))
    run(["arm-eabi-gcc", "-mcpu=cortex-m4", "-mthumb", "-c", src, "-o", obj])
    run(["arm-eabi-ld", "-T", ld, obj, "-o", elf])
    return elf


def symbols(elf):
    out = run(["arm-eabi-nm", elf]).stdout
    result = {}
    for line in out.splitlines():
        m = re.match(r"^([0-9a-fA-F]+)\s+(\S)\s+(\S+)$", line)
        if m and m.group(2) not in ("U", "w", "v"):
            result[m.group(3)] = int(m.group(1), 16)
    return result


def expected_rows(elf, work):
    sym = symbols(elf)
    binary = work / "reference.bin"
    run(["arm-eabi-objcopy", "-O", "binary", "--gap-fill=0", elf, binary])
    sections = run(["arm-eabi-objdump", "-h", elf]).stdout.splitlines()
    lmas = []
    for i, line in enumerate(sections):
        m = re.match(r"^\s*\d+\s+\S+\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)", line)
        if m and int(m.group(1), 16) and i + 1 < len(sections):
            flags = sections[i + 1]
            if "CONTENTS" in flags and "LOAD" in flags and "ALLOC" in flags:
                lmas.append(int(m.group(3), 16))
    base = min(lmas)
    image = binary.read_bytes()

    ranges = []
    if sym.get("__text_end") and sym.get("__rodata_start"):
        ranges.append((".text", FLASH, sym["__text_end"], FLASH, True))
        if sym["__rodata_start"] > sym["__text_end"]:
            ranges.append(("flash other", sym["__text_end"], sym["__rodata_start"], sym["__text_end"], True))
        ranges.append((".rodata", sym["__rodata_start"], sym["__rom_end"], sym["__rodata_start"], True))
    else:
        ranges.append(("code+const", FLASH, sym["__rom_end"], FLASH, True))

    for name, prefix in ((".data (ram)", "data"), (".ccmdata", "ccmdata")):
        a, b, load = (sym[f"__{prefix}_{suffix}"] for suffix in ("start", "end", "load"))
        ranges.append((name, a, b, load, True))
        flash_name = ".data (flash)" if prefix == "data" else ".ccmdata (flash)"
        ranges.append((flash_name, load, load + b - a, load, True))

    for name, prefix in ((".bss", "bss"), ("irq stacks", "interrupt_stack"),
                         ("main stack", "stack"), ("heap (free)", "heap")):
        a, b = sym[f"__{prefix}_start"], sym[f"__{prefix}_end"]
        ranges.append((name, a, b, a, False))

    rows = []
    for name, start, end, source, stable in ranges:
        size = end - start
        if size == 0:
            crc = "-"
        elif not stable:
            crc = "n/a"
        else:
            off = source - base
            assert off >= 0 and off + size <= len(image), (name, hex(source), size)
            crc = f"0x{reference(image[off:off + size]):08X}"
        rows.append((name, f"0x{start:08X}", str(size), crc))
    return rows


def parse(output):
    rows = []
    for line in output.splitlines():
        m = re.match(r"^(.*?)\s+(0x[0-9A-F]{8}|-)\s+(\d+)\s+(0x[0-9A-F]{8}|-|n/a)$", line)
        if m:
            rows.append(tuple(m.groups()))
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tool", type=Path, help="stm32f4crc executable; built if omitted")
    ap.add_argument("--elf", type=Path, action="append", default=[], help="additional linked STM32F4 ELF")
    ap.add_argument("--output", type=Path, help="directory in which to save test logs and output")
    args = ap.parse_args()

    logs = []

    def log(text):
        print(text)
        logs.append(text)

    passed = False
    failure = ""
    try:
        with tempfile.TemporaryDirectory(prefix="stm32f4crc-test-") as tmp:
            work = Path(tmp)
            tool = args.tool.resolve() if args.tool else work / "stm32f4crc"
            if not args.tool:
                sources = sorted((ROOT / "stm32f4crc" / "stm32f4crc").glob("*.c"))
                run([os.environ.get("CC", "gcc"), "-Wall", *sources, "-o", tool])

            # Known result printed by the original tool.
            assert reference(bytes.fromhex("78563412efbeadde")) == 0xD92B271B

            fixtures = [
                build(work, "combined image", split=False, ccm=True),
                build(work, "split", split=True, ccm=True),
                build(work, "empty-ccm", split=False, ccm=False),
            ]

            # Shorten .ccmdata to exercise a final partial word.
            partial = work / "partial.elf"
            sym = symbols(fixtures[0])
            run(["arm-eabi-objcopy", "--strip-symbol=__ccmdata_end",
                "--add-symbol=__ccmdata_end=.ccmdata:0x3",
                 fixtures[0], partial])
            assert symbols(partial).get("__ccmdata_end") == sym["__ccmdata_start"] + 3
            fixtures.append(partial)

            for elf in fixtures + [p.resolve() for p in args.elf]:
                p = run([tool, "--elf", elf])
                rows = parse(p.stdout)
                expected = expected_rows(elf, work)
                if rows[:-1] != expected:
                    raise AssertionError(f"{elf}: mismatch\nexpected: {expected}\nactual:\n{p.stdout}\n{p.stderr}")
                assert rows[-1][0] == "Total"
                assert int(rows[-1][2]) == sum(int(r[2]) for r in expected)
                assert p.stdout.splitlines()[1] == "Segment         Start         Size   CRC"
                log(f"== {elf.name}\n{p.stdout.rstrip()}")

            combined, split = fixtures[0], fixtures[1]
            for elf in (combined, split):
                stripped = work / f"stripped-{elf.name}"
                run(["arm-eabi-objcopy", "--strip-all", elf, stripped])
                p = run([tool, "--elf", stripped])
                got = {r[0]: r for r in parse(p.stdout)}
                original = {r[0]: r for r in parse(run([tool, "--elf", elf]).stdout)}
                full_code = parse(run([tool, "--elf", elf, "code"]).stdout)[0]
                assert got["code+const"] == full_code, (got, full_code)
                for name in (".data (ram)", ".data (flash)", ".ccmdata", ".ccmdata (flash)"):
                    if original[name][2] == "0":
                        continue
                    assert got[name] == original[name], (name, got.get(name), original[name])
                assert "section and program headers" in p.stderr

            # Removing program headers checks the section-content fallback.
            no_phdr = work / "no-program-headers.elf"
            data = bytearray(combined.read_bytes())
            # ELF32: e_phoff at 28, e_phnum at 44.
            data[28:32] = b"\x00" * 4
            data[44:46] = b"\x00" * 2
            no_phdr.write_bytes(data)
            assert run([tool, "--elf", no_phdr]).stdout == run([tool, "--elf", combined]).stdout

            for elf, key, name in ((split, "rodata", ".rodata"), (split, "text", ".text"),
                                   (split, "other", "flash other"),
                                   (combined, "data-flash", ".data (flash)"),
                                   (combined, "heap", "heap (free)")):
                selected = parse(run([tool, "--elf", elf, key]).stdout)
                whole = [r for r in parse(run([tool, "--elf", elf]).stdout) if r[0] == name]
                assert selected[:-1] == whole and len(whole) == 1

            invalid = work / "invalid.elf"
            invalid.write_text("not an elf")
            for bad in ([tool, "--elf"],
                        [tool, "--elf", work / "missing.elf"],
                        [tool, "--elf", invalid],
                        [tool, "--elf", combined, "unknown"],
                        [tool, "--elf", combined, "rodata"],
                        [tool, "--elf", combined, "code", "extra"]):
                p = run(bad, ok=False)
                assert p.returncode != 0, f"expected failure: {bad}"

            # Preserve the original no-argument and hexadecimal-input behavior.
            base = run([tool]).stdout
            assert base == ("78563412efbeadde\n0xD92B271B\n"
                            "78563412efbeadde\n0xD92B271B\n"
                            "12345678 deadbeef \n0xD92B271B\n"), base
            extra = run([tool, "12345678"]).stdout
            assert extra == base + "Block length 1\n12345678 \n0x%08X\n" % reference(bytes.fromhex("78563412")), extra

            passed = True
            log("elf crc tests: passed")
    except Exception:
        failure = traceback.format_exc()
        raise
    finally:
        if args.output:
            args.output.mkdir(parents=True, exist_ok=True)
            status = "passed" if passed else "failed"
            (args.output / "stm32f4crc-test.log").write_text("\n".join(logs) + "\n" + failure + f"result: {status}\n")


if __name__ == "__main__":
    main()
