#!/usr/bin/env python3
"""离线测试：用一个模拟的桥 + ROM 跑完整流程，不需要硬件，也不需要原厂文件。
另外检查 build.py 生成的容器头部格式（不需要汇编器）。

  python tests/test_offline.py

模拟器按协议回包：ROM 信息、完成项、挑战、读字（按掩码）、READ ID / 读页的固定结果。
它验证的是主机端的步骤表、BOT 收发和结果检查逻辑，证明不了真实硬件上的行为。
"""
import hashlib
import importlib.util
from pathlib import Path
import random
import struct
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("reader", ROOT / "tools" / "reader.py")
reader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reader)
spec = importlib.util.spec_from_file_location("build", ROOT / "tools" / "build.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


def synthetic_container(seed=1):
    """头部全 0，只填 0x290 字段和载荷哈希；载荷是随机字节。不含任何原厂内容。"""
    rng = random.Random(seed)
    payload = bytes(rng.getrandbits(8) for _ in range(0x16000))
    header = bytearray(0x400)
    struct.pack_into("<4I", header, 0x290, 2, 0x400, 0x16000, 0xA000)
    header[0x2A0:0x2C0] = hashlib.sha256(payload).digest()
    return bytes(header) + payload


class SimulatedBridge:
    def __init__(self, image, rom_name=b"SM2267AB", fail_at=None, config=reader.EXPECTED_CONFIG):
        rng = random.Random(7)
        self.memory = {}
        for off in range(0, 256, 4):
            self.memory[0xA000 + off] = struct.unpack_from("<I", image, 0x400 + off)[0]
        self.memory.update(dict(reader.ANCHORS))
        flash = reader.FLASH_ID + bytes(3)
        for off in (0, 4):
            self.memory[0xAC80 + off] = struct.unpack_from("<I", flash, off)[0]
        report = [rng.getrandbits(8) for _ in range(24)]
        report[17:22] = config
        for i, value in enumerate(report):
            self.memory[0xAD00 + 4 * i] = value
        raw = bytes(rng.getrandbits(8) for _ in range(512))
        for off in range(0, 512, 4):
            self.memory[0xAE00 + off] = struct.unpack_from("<I", raw, off)[0]
        for off in range(0, 16, 4):
            self.memory[0xAD80 + off] = struct.unpack_from("<I", raw, off)[0]
        for off in range(0, 4096, 4):
            self.memory[0xB000 + off] = rng.getrandbits(32)
        self.rom_name, self.fail_at = rom_name, fail_at
        self.pending, self.last_descriptor, self.reads, self.commands = None, None, 0, 0
        self.wire, self.downloaded = bytearray(), bytearray()

    def write(self, endpoint, data, timeout):
        assert endpoint == 0x02 and timeout == 5000
        self.wire += data
        if self.pending is None:
            assert len(data) == 31 and data[:4] == b"USBC"
            tag, length = struct.unpack_from("<II", data, 4)
            self.pending = dict(tag=tag, length=length, proto=data[16], stage="data" if length else "csw")
            self.commands += 1
        else:
            assert self.pending["stage"] == "data"
            if self.pending["proto"] == 0x80:
                self.last_descriptor = bytes(data)
            elif self.pending["proto"] == 0x83:
                self.downloaded += data
            self.pending["stage"] = "csw"
        return len(data)

    def read(self, endpoint, length, timeout):
        assert endpoint == 0x81 and timeout == 5000
        p = self.pending
        if p["stage"] == "data":
            p["stage"] = "csw"
            return self.reply(p["proto"], length)
        self.pending = None
        status = 1 if self.commands == self.fail_at else 0
        residue = p["length"] if p["proto"] in (0x82, 0x83) else 0
        return struct.pack("<4sIIB", b"USBS", p["tag"], residue, status)

    def reply(self, proto, length):
        if proto == 0x82:
            info = bytearray(length)
            info[0x30:0x35] = reader.FLASH_ID
            info[0x1F0:0x1F0 + len(self.rom_name)] = self.rom_name
            return bytes(info)
        assert proto == 0x8F
        d = self.last_descriptor
        opcode, = struct.unpack_from("<I", d, 8)
        result = 0
        if opcode == 10:
            value, kind, mask = struct.unpack_from("<I", d, 60)[0], struct.unpack_from("<I", d, 52)[0], struct.unpack_from("<I", d, 64)[0]
            if kind == 0:
                result = value ^ 0xA5A55A5A
            elif kind == 1:
                result = self.memory[value] ^ mask
                self.reads += 1
            elif kind == 2:
                result = 0x5045454B ^ self.reads
            elif kind == 3:
                result = 0x49440001
            elif kind == 4:
                result = 0x45430004
        cqe = bytearray(512)
        cqe[:4] = b"NVME"
        struct.pack_into("<I", cqe, 8, result)
        return bytes(cqe)


def run(image, bridge):
    steps = reader.plan(image, allow_unverified=True)
    engine = reader.BotEngine(bridge, steps)
    outcome = {}
    with tempfile.TemporaryDirectory(prefix="sm2267-test-") as tmp:
        try:
            reader.execute(engine, lambda position: None, Path(tmp), outcome)
            error = None
        except Exception as exc:
            error = str(exc)
        files = sorted(p.name for p in Path(tmp).iterdir())
    return outcome, error, engine, files


def main():
    image = synthetic_container()
    failures = []

    def expect(name, condition):
        print(("通过  " if condition else "失败  ") + name)
        if not condition:
            failures.append(name)

    steps = reader.plan(image, allow_unverified=True)
    expect("步骤表共 3840 条 BOT 命令", len(steps) == 3840)
    try:
        reader.plan(image)
        expect("未验证的容器默认被拒绝", False)
    except ValueError:
        expect("未验证的容器默认被拒绝", True)

    rng = random.Random(3)
    built = build.build_container(bytes(rng.getrandbits(8) for _ in range(build.CODE_SIZE)))
    allowed = {0x05} | set(range(0x10, 0x28)) | set(range(0x290, 0x2C0))
    expect("生成的头部只在已知位置有非零字节", all(b == 0 or i in allowed for i, b in enumerate(built[:0x400])))
    expect("生成的容器能通过 reader 的格式检查", len(reader.plan(built, allow_unverified=True)) == 3840)

    bridge = SimulatedBridge(image)
    outcome, error, engine, files = run(image, bridge)
    expect("正常流程跑完", error is None and outcome.get("nand_read_sequence_completed"))
    expect("输出文件齐全", {"flash-id.bin", "page-sample.bin", "raw-stream.bin", "register-report.bin",
                          "column-repeat.bin", "results-packed.bin", "completions.bin", "rom-information.bin"} <= set(files))
    expect("下载的数据正是容器本身", bytes(bridge.downloaded) == image)

    bridge = SimulatedBridge(image, rom_name=b"SM2263XT")
    outcome, error, engine, _ = run(image, bridge)
    expect("ROM 型号不符时在下载前停止", error is not None and engine.position == 2 and not bridge.downloaded)

    bridge = SimulatedBridge(image, fail_at=40)
    outcome, error, engine, _ = run(image, bridge)
    sent = bridge.commands
    try:
        engine.call(engine.steps[engine.position])
        refused = False
    except RuntimeError:
        refused = True
    expect("CSW 报失败后立即停止且拒绝再发", error is not None and refused and bridge.commands == sent == 40)

    bridge = SimulatedBridge(image, config=(0, 0x4C, 8, 0x87, 0x7E))
    outcome, error, engine, _ = run(image, bridge)
    expect("配置回读不符时报错", error is not None and "配置" in error)

    print("全部通过" if not failures else f"{len(failures)} 项失败")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
