# devops

Development image for the Ada toolkit and the STM32 and Pico 2 bare-metal builds. GitHub publishes it as `ghcr.io/rajasrinivasan/devops` with the `latest`, `main`, and `sha-<commit>` tags on pushes to `main`. The image includes `gnatformat` 26.0.0 on `PATH`, so `codemd -g` / `--gnatformat` can format Ada sources.

## Pico 2 (RP2350)

The image builds bare-metal Ada for the Pico 2 with the `light_tasking_rp2350` runtime. It does not use Zephyr. The ARM compiler is `gnat_arm_elf` 16.1.0. `picotool` 2.3.1 creates the UF2. Raspberry Pi OpenOCD 0.12.0+dev is installed in `/opt/rpi-openocd` and is invoked as `openocd-rp`, so the STM32 `openocd` and `st-flash` commands stay unchanged.

The smoke-test project in `ci/pico2-blink` is a minimal Pico 2 program: one task toggles GPIO25, and a second task runs with `CPU => 2`.

### Build

From a checkout of this repository, inside the container:

```sh
cd ci/pico2-blink
alr build
cp bin/pico2_blink pico2_blink.elf
picotool uf2 convert pico2_blink.elf pico2_blink.uf2 --platform rp2350 --family rp2350-arm-s
```

`alr build` writes `bin/pico2_blink` with no `.elf` suffix. Copy that file to `pico2_blink.elf` before converting, so picotool can tell the input is an ELF. The board is `rpi_pico2`, which is the runtime default and is also set in `alire.toml`. The two tasks are declared in a library package, because the light-tasking Jorvik profile rejects tasks declared inside a procedure.

A new project needs the runtime project files, the RP2350 target and runtime, and the runtime linker switches:

```ada
with "runtime_build.gpr";
with "ravenscar_build.gpr";

for Target use Runtime_Build'Target;
for Runtime ("Ada") use Runtime_Build'Runtime ("Ada");

package Linker is
   for Switches ("Ada") use Runtime_Build.Linker_Switches & ("-Wl,--gc-sections");
end Linker;
```

and in `alire.toml`:

```toml
[[depends-on]]
light_tasking_rp2350 = "^16.1.0"

[configuration.values]
light_tasking_rp2350.Board = "rpi_pico2"
```

### Flash

Hold BOOTSEL, plug the Pico 2 in, and copy the UF2 onto the `RP2350` drive. The same image can be loaded with picotool:

```sh
picotool load -f pico2_blink.uf2
picotool reboot
```

On Linux, pass the USB device into the container when flashing from inside it. On a Mac, build in the container, copy the `.uf2` or `.elf` to the host, and flash from the Mac. The container tools are Linux binaries. Use a host `picotool`, or copy the UF2 onto the BOOTSEL drive.

### Debug

Connect a Raspberry Pi Debug Probe to the Pico 2 SWD pins. Inside the container, or on the host with Raspberry Pi OpenOCD:

```sh
openocd-rp -f interface/cmsis-dap.cfg -f target/rp2350.cfg -c "adapter speed 5000"
```

Then attach GDB from the ARM toolchain:

```sh
arm-eabi-gdb bin/pico2_blink
```

On a Mac, run OpenOCD and GDB on the host. Do not use the STM32 `openocd` for the Pico 2.

## STM32F4 CRC tool

See [stm32f4crc/README.md](stm32f4crc/README.md) for computing CRCs from an ELF file with `stm32f4crc --elf`.
