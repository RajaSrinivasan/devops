# stm32f4crc

Host tool for the STM32F4 hardware CRC: 32-bit, polynomial `0x04C11DB7`,
initial value `0xFFFFFFFF`, no reflection and no final XOR.

## Build

```sh
gcc -o stm32f4crc stm32f4crc/stm32f4crc/*.c
```

The Xcode project `stm32f4crc.xcodeproj` builds the same sources on macOS.
The devops container installs the tool as `stm32f4crc`.

## Original usage

Running the tool without arguments prints its built-in example. Passing a
hexadecimal string additionally computes the CRC of that input, as before.

## CRC from an ELF

```sh
stm32f4crc --elf Prj/02_cli/bin/cli
stm32f4crc --elf Prj/02_cli/bin/cli data-flash
```

Use the same ELF that was flashed to the board. This mode follows the
`memcrc` command planned in stm32disco's `plans/memuse.md`: it prints the
same segment names, start addresses, sizes and CRCs, without the timing
columns. Segment selectors are `code`, `text`, `other`, `rodata`, `data`,
`data-flash`, `ccmdata`, `ccmdata-flash`, `bss`, `irq`, `stack` and `heap`.
`code` always covers the whole range from `0x08000000` to `__rom_end`.

- Images with `__text_end` and `__rodata_start` show separate `.text`,
  `flash other` and `.rodata` rows. Other images show one `code+const` row.
- The `.data` and `.ccmdata` rows show the initial contents stored in the
  ELF. Compare the flash-copy rows with the board, because RAM can change
  after startup.
- `.bss`, stacks and heap show `n/a`. Empty segments show `-`.
- Bytes are read as little-endian 32-bit words; a final partial word is
  padded with zeros. These CRCs differ from the standard CRC-32 produced by
  tools such as `zip`.

Boundaries come from linker symbols. If a symbol is missing, for example in
a stripped ELF, the tool falls back to section and program headers and writes
a note to standard error. A stripped ELF no longer records the optional split
symbols, so it shows the combined `code+const` row. RAM-only rows whose
boundaries cannot be recovered are omitted.

This mode reads the ELF layout with GNU `readelf`. It looks for
`arm-eabi-readelf` on `PATH`, then in `~/armelf/bin` and `/root/armelf/bin`,
then for `arm-none-eabi-readelf` and `readelf`. Set `STM32F4CRC_READELF` to
use a specific executable.

To compare with a saved board report, select the segment rows and compare
their whitespace-separated segment, address, size and CRC fields. Omit RAM
snapshots and the time columns from the board output.

## Tests

With the ARM toolchain on `PATH`:

```sh
python3 stm32f4crc/tests/test_elf_crc.py
python3 stm32f4crc/tests/test_elf_crc.py --tool ./stm32f4crc \
    --elf ../stm32disco/Prj/02_cli/bin/cli --output /tmp/stm32f4crc-test
```

The test builds small ARM ELF files, extracts each image with
`arm-eabi-objcopy -O binary`, and compares the results with an independent
Python CRC implementation.
