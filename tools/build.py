#!/usr/bin/env python3
"""把 firmware/slc-read.S 汇编成小程序，并（可选）打包成 ROM 可以下载的容器。

用法：
  python tools/build.py                             # 汇编并打包，输出 build/payload.bin 和 build/container.bin
  python tools/build.py --vendor MPISP2267XT.bin    # 同上，另外拿原厂文件的头部核对一遍（可选）

汇编器二选一：
  - keystone：pip install keystone-engine（默认优先）
  - GNU as：arm-none-eabi-as / arm-none-eabi-objcopy，用 --gnu-bin 指定所在目录，
    或者让它们在 PATH 里

容器格式（0x16400 字节）：
  0x000..0x3FF  头部，由本工具生成。1024 字节里只有下面几处不是 0：
                0x005        1
                0x010..0x027 6 个小端 32 位字：0x126F, 0x20201013, 0x5900, 0x40, 0x40, 1
                             （含义没有逐个弄清，照当时上盘那份写，不要改）
                0x290..0x29F (2, 0x400, 0x16000, 0xA000)：类型？/ 载荷偏移 / 载荷长度 / 加载地址
                0x2A0..0x2BF 载荷的 SHA-256
  0x400..       载荷 0x16000 字节：小程序（0xC20 字节）后面补 0。
ROM 只核对载荷的 SHA-256，不验签名。源码不改时，生成的容器和 2026-10-18 上盘跑通的那份逐字节一致。
"""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "firmware" / "slc-read.S"
BASE_ADDRESS = 0xA000
CODE_SIZE = 0xC20
HEADER_SIZE = 0x400
PAYLOAD_SIZE = 0x16000
CONTAINER_SIZE = HEADER_SIZE + PAYLOAD_SIZE
HEADER_FIELDS = (2, HEADER_SIZE, PAYLOAD_SIZE, BASE_ADDRESS)
# 头部里除 0x290 字段和哈希以外的非零值，与 2026-10-18 上盘的容器相同：
HEADER_BYTE_05 = 1
HEADER_WORDS_010 = (0x126F, 0x20201013, 0x5900, 0x40, 0x40, 1)

# 2026-10-18 实际上盘跑通的那一版（见 README）：
EXPECTED_CODE_SHA256 = "bbfd7c1a20e30d2ad1adfa42d55fc3e9bb27b1d77926041d93941ae50cb1b16d"
EXPECTED_CONTAINER_SHA256 = "336527b0fe128ba782b4dde4248193ef41ca4a607689041d8dfb923f2b23638c"
# 当时用的 MPISP2267XT.bin（只记哈希，本仓库不含该文件）：
KNOWN_VENDOR_SHA256 = "1b3f525f02a52756a7e1ef3cc826728ed4f60ab362445e8296566956730b12eb"

NOP = 0xE320F000


def strip_comments(text):
    return "\n".join(line.split("//", 1)[0].rstrip() for line in text.splitlines()) + "\n"


def assemble_keystone(asm):
    from keystone import Ks, KS_ARCH_ARM, KS_MODE_ARM
    encoding, _ = Ks(KS_ARCH_ARM, KS_MODE_ARM).asm(asm, BASE_ADDRESS)
    return bytes(encoding)


def find_gnu(gnu_bin):
    names = ("arm-none-eabi-as", "arm-none-eabi-objcopy")
    found = []
    for name in names:
        if gnu_bin:
            candidates = [Path(gnu_bin) / name, Path(gnu_bin) / (name + ".exe")]
            path = next((str(c) for c in candidates if c.is_file()), None)
        else:
            path = shutil.which(name)
        if path is None:
            return None
        found.append(path)
    return found


def assemble_gnu(asm, gnu_bin):
    tools = find_gnu(gnu_bin)
    if tools is None:
        raise RuntimeError("找不到 arm-none-eabi-as / arm-none-eabi-objcopy")
    as_path, objcopy_path = tools
    # keystone 的 .balign 在代码段里用 NOP 填充，GNU as 填 0；这里显式指定 NOP，两者输出一致。
    lines = []
    for line in asm.splitlines():
        lines.append("    .balignl 1024, 0x%08x" % NOP if line.strip() == ".balign 1024" else line)
    text = ".syntax unified\n.arch armv7-a\n.arm\n.text\n" + "\n".join(lines) + "\n"
    with tempfile.TemporaryDirectory(prefix="sm2267-build-") as tmp:
        source, obj, binary = Path(tmp, "slc-read.s"), Path(tmp, "slc-read.o"), Path(tmp, "slc-read.bin")
        source.write_text(text, encoding="ascii")
        subprocess.run([as_path, "-o", str(obj), str(source)], check=True, timeout=60)
        subprocess.run([objcopy_path, "-O", "binary", "-j", ".text", str(obj), str(binary)], check=True, timeout=60)
        return binary.read_bytes()


def assemble(assembler, gnu_bin):
    asm = strip_comments(SOURCE.read_text(encoding="utf-8"))
    if not asm.isascii():
        raise RuntimeError("去掉注释后源码里还有非 ASCII 字符")
    if assembler in ("auto", "keystone"):
        try:
            return assemble_keystone(asm), "keystone"
        except ImportError:
            if assembler == "keystone":
                raise RuntimeError("没装 keystone：pip install keystone-engine")
    return assemble_gnu(asm, gnu_bin), "gnu-as"


def check_code(code):
    if len(code) != CODE_SIZE:
        raise RuntimeError(f"小程序长度是 0x{len(code):X}，应为 0x{CODE_SIZE:X}")
    if struct.unpack_from("<I", code, 0xC00)[0] != 0:
        raise RuntimeError("0xAC00 处的邮箱位置不对")
    try:
        import capstone
    except ImportError:
        return "未检查（没装 capstone）"
    md = capstone.Cs(capstone.CS_ARCH_ARM, capstone.CS_MODE_ARM)
    banned = ("bl", "blx", "bx", "push", "pop", "mcr")
    for insn in md.disasm(code[:0xC00], BASE_ADDRESS):
        if insn.mnemonic in banned or any(r in insn.op_str.split(", ") for r in ("sp", "lr")):
            raise RuntimeError(f"0x{insn.address:X} 出现不该有的指令：{insn.mnemonic} {insn.op_str}")
    return "通过（无调用、无栈、无协处理器写）"


def make_header(payload):
    header = bytearray(HEADER_SIZE)
    header[0x05] = HEADER_BYTE_05
    struct.pack_into("<6I", header, 0x10, *HEADER_WORDS_010)
    struct.pack_into("<4I", header, 0x290, *HEADER_FIELDS)
    header[0x2A0:0x2C0] = hashlib.sha256(payload).digest()
    return bytes(header)


def build_container(code):
    payload = code + bytes(PAYLOAD_SIZE - len(code))
    container = make_header(payload) + payload
    assert len(container) == CONTAINER_SIZE
    return container


def compare_vendor_header(container, vendor):
    """拿原厂文件的头部核对生成的头部；哈希那 32 字节本来就不同，不比。"""
    if len(vendor) < HEADER_SIZE:
        return "MPISP2267XT.bin 太短"
    ours, theirs = bytearray(container[:HEADER_SIZE]), bytearray(vendor[:HEADER_SIZE])
    ours[0x2A0:0x2C0] = theirs[0x2A0:0x2C0] = bytes(32)
    diff = [i for i in range(HEADER_SIZE) if ours[i] != theirs[i]]
    if not diff:
        return "与原厂头部一致（哈希以外）"
    return f"与原厂头部有 {len(diff)} 字节不同，首个在 0x{diff[0]:03X}；以生成的为准"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--vendor", type=Path, help="可选：原厂 MPISP2267XT.bin，只用来核对生成的头部")
    parser.add_argument("--assembler", choices=("auto", "keystone", "gnu"), default="auto")
    parser.add_argument("--gnu-bin", help="arm-none-eabi-* 所在目录")
    parser.add_argument("--out", type=Path, default=ROOT / "build")
    args = parser.parse_args()

    code, used = assemble(args.assembler, args.gnu_bin)
    print(f"汇编器：{used}")
    print(f"指令检查：{check_code(code)}")
    code_sha = hashlib.sha256(code).hexdigest()
    same_code = code_sha == EXPECTED_CODE_SHA256
    print(f"小程序 SHA-256：{code_sha}")
    print("  与上盘验证过的版本一致" if same_code else "  与上盘验证过的版本不同（你改过源码？这样的版本没有上盘测过）")
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "payload.bin").write_bytes(code)
    print(f"已写出：{args.out / 'payload.bin'}")

    container = build_container(code)
    if args.vendor is not None:
        vendor = args.vendor.read_bytes()
        vendor_sha = hashlib.sha256(vendor).hexdigest()
        print(f"MPISP2267XT.bin SHA-256：{vendor_sha}"
              + ("（与当时使用的版本一致）" if vendor_sha == KNOWN_VENDOR_SHA256 else ""))
        print(f"头部核对：{compare_vendor_header(container, vendor)}")
    container_sha = hashlib.sha256(container).hexdigest()
    print(f"容器 SHA-256：{container_sha}")
    if container_sha == EXPECTED_CONTAINER_SHA256:
        print("  与 2026-10-18 上盘跑通的容器逐字节一致")
    else:
        print("  与上盘跑通的容器不同；reader.py 默认会拒绝它，除非加 --allow-unverified-image")
    (args.out / "container.bin").write_bytes(container)
    print(f"已写出：{args.out / 'container.bin'}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
        print(f"失败：{exc}", file=sys.stderr)
        sys.exit(1)
