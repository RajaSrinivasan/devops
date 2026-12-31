#!/bin/bash
# Smoke-test the devops image: Pico 2 bare-metal Ada build plus STM32 tools.
set -euo pipefail

out=${1:-/out}
mkdir -p "$out"
log="$out/smoke-test.log"
exec > >(tee "$log") 2>&1

# gnat_arm_elf is installed under /root/armelf. Alire puts it on PATH for
# `alr build`, but a plain shell does not.
export PATH="/root/armelf/bin:/root/bin:/usr/local/bin:${PATH}"
test -x /root/armelf/bin/arm-eabi-gcc

echo "picotool: $(picotool version)"
echo "openocd-rp:"
openocd-rp --version
echo "distro openocd: $(command -v openocd)"
openocd --version
echo "st-flash:"
st-flash --version
test -x /root/bin/stm32f4crc
echo "stm32f4crc: present"
python3 /src/stm32f4crc/tests/test_elf_crc.py --tool /root/bin/stm32f4crc --output "$out"
echo "gnatformat: $(command -v gnatformat)"
gnatformat --version
gnatformat --version | grep -E '26\.'
test -x /root/bin/codemd
echo "codemd: present"

fmt_src=/tmp/gnatformat_smoke.adb
cat > "$fmt_src" <<'EOF'
-- codemd: begin segment=demo caption="Format smoke"
procedure Gnatformat_Smoke is
begin
null;
end Gnatformat_Smoke;
-- codemd: end
EOF
cp "$fmt_src" /tmp/gnatformat_smoke.orig.adb
gnatformat --no-project "$fmt_src"
grep -q '   null;' "$fmt_src"
cp /tmp/gnatformat_smoke.orig.adb "$fmt_src"
codemd -g -x demo "$fmt_src" > /tmp/codemd-gnatformat.out
cmp /tmp/gnatformat_smoke.orig.adb "$fmt_src"
grep -q '   null;' /tmp/codemd-gnatformat.out
echo "codemd -g: ok"

echo "gnat_arm_elf:"
arm-eabi-gcc -dumpversion
arm-eabi-gcc -dumpversion | grep -E '^16\.'

# STM32 cross compiler still produces an object.
printf 'int stm32_smoke(void) { return 0; }\n' > /tmp/stm32_smoke.c
arm-eabi-gcc -c /tmp/stm32_smoke.c -o /tmp/stm32_smoke.o
arm-eabi-objdump -f /tmp/stm32_smoke.o | grep -q 'file format elf32-littlearm'
echo "stm32 arm-eabi object: ok"

test -f /opt/rpi-openocd/scripts/target/rp2350.cfg
test "$(command -v openocd)" = "/usr/bin/openocd"

work=/tmp/pico2-blink
rm -rf "$work"
cp -a /src/ci/pico2-blink "$work"
cd "$work"
alr -n build
elf="$work/bin/pico2_blink"
test -f "$elf"
# Alire writes the executable with no suffix. Copy it to a .elf name so
# picotool can infer the input type without a -t flag.
cp "$elf" "$work/pico2_blink.elf"
arm-eabi-readelf -h "$work/pico2_blink.elf" | grep -q 'Machine:.*ARM'
picotool uf2 convert "$work/pico2_blink.elf" "$work/pico2_blink.uf2" --platform rp2350 --family rp2350-arm-s
test -s "$work/pico2_blink.uf2"
python3 - "$work/pico2_blink.uf2" <<'PY'
import sys
data = open(sys.argv[1], "rb").read(4)
if data != b"UF2\n":
    raise SystemExit(f"not a UF2 file: {data!r}")
print("uf2 magic: ok")
PY

cp "$work/pico2_blink.elf" "$out/pico2_blink.elf"
cp "$work/pico2_blink.uf2" "$out/pico2_blink.uf2"
echo "smoke test passed"
