#!/usr/bin/env python3
"""SM2267 ROM 模式只读工具：下载小程序，读一次 NAND ID 和 block0/page0，取回结果。

默认只打印执行计划，不碰设备。真正执行要加 --execute，并且：
  - Linux（64 位），root；
  - 硬盘盒是 JMS583（USB ID 152d:0583），usb-storage 走 BOT（quirk 里带 u，不走 UAS）；
  - 主控已经在 ROM 模式（盒子挂出一个只读、2097151 扇区的块设备）；
  - 用 --serial 指定桥的 USB 序列号（lsusb -v 或 /sys/bus/usb/devices/*/serial 可查）。

每条命令只发一次；任何一步失败立即停止，不重试、不复位、不 clear-halt、不重新绑定驱动。
结束后桥不会自动挂回系统，需要断电重插。详见 docs/safety.md。
"""
import argparse
import ctypes as C
import datetime
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import sys
import time

# ---------------------------------------------------------------- 固定参数
CONTAINER_SIZE = 0x16400
VERIFIED_CONTAINER_SHA256 = "336527b0fe128ba782b4dde4248193ef41ca4a607689041d8dfb923f2b23638c"
NONCES = (0x33992267, 0xC0DE0583)
PROTOCOL_TAG = 0x534D000C
FIRST_BOT_TAG = 0x534D0C00
FLASH_ID = bytes.fromhex("9bc4284920")
EXPECTED_CONFIG = (0, 0x4C, 8, 0x87, 0x7F)
ROM_NAME = b"SM2267AB"
# 结果在小程序内存里的位置，以及取回后在打包文件里的偏移
RESULTS = (("flash-id", 0xAC80, 8, 0), ("register-report", 0xAD00, 96, 8), ("page-sample", 0xB000, 4096, 104),
           ("raw-stream", 0xAE00, 512, 4200), ("column-repeat", 0xAD80, 16, 4712))
TOTAL_BYTES = 8 + 96 + 4096 + 512 + 16
# 取回后再抽查一遍的位置（第几个字），用新掩码重读，确认回复不是旧的
REPEAT_INDICES = (0, 1, 2, 14, 17, 18, 19, 20, 25, 26, 1049, 1050, 1177, 1181)
# 已知内容的地址：邮箱魔数/版本、ROM 开头两条指令、ROM 版本字符串 "2267ABROM:200611"
ANCHORS = ((0xAC00, 0x52494D53), (0xAC04, 12), (0, 0xE59FF098), (4, 0xE59FF098),
           (0x9FF0, 0x37363232), (0x9FF4, 0x4F524241), (0x9FF8, 0x30323A4D), (0x9FFC, 0x31313630))
STEP_BUDGET_SECONDS = 85
ADAPTER_BUDGET_SECONDS = 90
USB_TIMEOUT_MS = 5000
ROM_MODE_SECTORS = "2097151"


# ---------------------------------------------------------------- 协议
def cdb(protocol, size):
    """JMS583 厂商命令：A1 <子协议> 00 <长度 3 字节大端> 00*6。"""
    if protocol not in (0x80, 0x81, 0x82, 0x83, 0x8F) or not 0 <= size <= 0x4000:
        raise ValueError("超出固定的桥协议或长度范围")
    return bytes([0xA1, protocol, 0]) + size.to_bytes(3, "big") + bytes(6)


def descriptor(opcode, cdw10, cdw12, cdw13=0, cdw11=0, cdw14=0):
    """512 字节的 NVMe 命令描述，交给桥转发给 ROM。"""
    packet = bytearray(512)
    for word, value in ((0, 0x454D564E), (2, opcode), (12, cdw10), (14, cdw12), (15, cdw13)):
        struct.pack_into("<I", packet, word * 4, value)
    struct.pack_into("<I", packet, 52, cdw11)
    struct.pack_into("<I", packet, 64, cdw14)
    return bytes(packet)


def check_container(image, allow_unverified=False):
    if len(image) != CONTAINER_SIZE:
        raise ValueError("容器长度不是 0x16400")
    if struct.unpack_from("<4I", image, 0x290) != (2, 0x400, 0x16000, 0xA000):
        raise ValueError("容器头部 0x290 字段不对")
    if image[0x2A0:0x2C0] != hashlib.sha256(image[0x400:]).digest():
        raise ValueError("容器里记录的载荷 SHA-256 与载荷不符")
    if hashlib.sha256(image).hexdigest() != VERIFIED_CONTAINER_SHA256 and not allow_unverified:
        raise ValueError("不是上盘验证过的容器（SHA-256 不符）；确认要用请加 --allow-unverified-image")


def plan(image, allow_unverified=False):
    """生成完整的固定步骤表。每一步就是一条 BOT 命令。"""
    check_container(image, allow_unverified)
    steps = []

    def add(name, protocol, length, outgoing=None, check=None, **meta):
        steps.append(dict(name=name, cdb=cdb(protocol, length), length=length,
                          direction=-2 if outgoing is not None else (-3 if length else -1),
                          outgoing=outgoing, check=check, **meta))

    # 1. 查询 ROM 信息，确认是 SM2267AB 和预期的颗粒
    add("rom-descriptor", 0x80, 512, descriptor(0xC2, 0x200, 0x40))
    add("rom-information", 0x82, 2048, check="rom")
    add("rom-completion", 0x8F, 512, check="completion")
    # 2. 分 16 KiB 下载容器，最后一块带结束标志
    for offset in range(0, len(image), 0x4000):
        chunk = image[offset:offset + 0x4000]
        index, final = offset // 0x4000, offset + len(chunk) == len(image)
        add(f"download-{index}-descriptor", 0x80, 512,
            descriptor(0xC1, len(chunk) // 4, 0x80000088, offset // 512 | (0x80000000 if final else 0)))
        add(f"download-{index}-data", 0x83, len(chunk), chunk)
        add(f"download-{index}-completion", 0x8F, 512, check="completion")

    # 3. 私有命令：描述 → 执行 → 取完成项
    def private(name, kind, value, mask, check, address=None, **meta):
        add(name + "-descriptor", 0x80, 512, descriptor(10, 7, PROTOCOL_TAG, value, kind, mask))
        add(name + "-execute", 0x81, 0)
        add(name + "-completion", 0x8F, 512, check=check, address=value if address is None else address,
            physical_address=value, mask=mask, **meta)

    reads = 0

    def peek(name, actual, check, **meta):
        nonlocal reads
        mask = ((reads + 1) * 0x9E3779B1 ^ 0xC33CA55A) & 0xFFFFFFFF  # 每次不同的掩码，防止拿到旧回复
        private(name, 1, actual, mask, check, **meta)
        reads += 1

    for i, nonce in enumerate(NONCES):
        private(f"challenge-{i}", 0, nonce, 0, "expected", expected=nonce ^ 0xA5A55A5A)
    for off in range(0, 256, 4):
        peek(f"self-{off:04x}", 0xA000 + off, "self", expected_word=struct.unpack_from("<I", image, 0x400 + off)[0])
    for address, value in ANCHORS:
        peek(f"anchor-{address:04x}", address, "mailbox", expected_word=value)
    private("read-id-once", 3, 0, 0, "expected", expected=0x49440001)
    mapping = []
    for off in (0, 4):
        peek(f"actual-id-{off}", 0xAC80 + off, "low", address=off)
        mapping.append((0xAC80 + off, off))
    private("read-page-once", 4, 0, 0, "expected", expected=0x45430004)
    # 步骤名沿用实际上盘那次的写法（registers / page / raw / column-repeat）
    for name, (_, base, length, flat) in zip(("registers", "page", "raw", "column-repeat"), RESULTS[1:]):
        for off in range(0, length, 4):
            peek(f"{name}-{off:04x}", base + off, "low", address=flat + off)
            mapping.append((base + off, flat + off))
    for i in REPEAT_INDICES:
        actual, flat = mapping[i]
        peek(f"repeat-{actual:08x}", actual, "repeat", address=flat)
    private("stop", 2, 0, 0, "expected", expected=0x5045454B ^ reads)
    assert reads < 0x3000
    return tuple(steps)


class BotEngine:
    """按步骤表逐条发 USB Mass Storage BOT 命令。第一次失败后拒绝再发任何东西。"""

    def __init__(self, io, steps, first_tag=FIRST_BOT_TAG):
        self.io, self.steps = io, steps
        self.tag, self.position = first_tag, 0
        self.stopped, self.events = False, []

    def guard(self):
        if self.stopped:
            raise RuntimeError("BOT 已停止，不再发送")

    def call(self, step):
        self.guard()
        if self.position >= len(self.steps) or step != self.steps[self.position]:
            self.stopped = True
            raise RuntimeError("偏离固定步骤表")
        self.position += 1
        tag = self.tag
        self.tag = (self.tag + 1) & 0xFFFFFFFF
        length, direction = step["length"], step["direction"]
        command = struct.pack("<4sIIBBB", b"USBC", tag, length, 0x80 if direction == -3 else 0, 0, 12)
        command += step["cdb"] + bytes(4)
        assert len(command) == 31
        event = {"stage": step["name"], "tag": tag, "actual_data_bytes": 0}
        self.events.append(event)
        try:
            if self.io.write(0x02, command, USB_TIMEOUT_MS) != 31:
                raise RuntimeError("CBW 没发完整")
            if direction == -2:
                actual = self.io.write(0x02, step["outgoing"], USB_TIMEOUT_MS)
                raw = step["outgoing"]
            elif direction == -3:
                raw = self.io.read(0x81, length, USB_TIMEOUT_MS)
                actual = len(raw)
            else:
                actual, raw = 0, b""
            event["actual_data_bytes"] = actual
            if actual != length:
                raise RuntimeError("数据阶段长度不足")
            csw = self.io.read(0x81, 13, USB_TIMEOUT_MS)
            if len(csw) != 13:
                raise RuntimeError("CSW 长度不对")
            magic, returned_tag, residue, status = struct.unpack("<4sIIB", csw)
            event.update(csw_residue=residue, csw_status=status)
            if magic != b"USBS" or returned_tag != tag or status:
                raise RuntimeError("CSW 无效或报失败")
            # 这个桥在 82/83 两种数据命令上，数据传完了仍会报 residue=全长，只在这种情况下放过
            if residue and not (step["cdb"][1] in (0x82, 0x83) and residue == length):
                raise RuntimeError("CSW residue 异常")
            event["residue_normalized_after_full_data_transfer"] = bool(residue)
            return raw
        except Exception as exc:
            self.stopped = True
            event["stopped_reason"] = str(exc)
            raise


# ---------------------------------------------------------------- 执行与结果
def execute(engine, guard, output, progress):
    """按步骤表跑完整个流程，把真实回复写进 output。guard() 在每一步前调用。"""
    started = time.monotonic()
    challenges, own_bytes, repeat_words = 0, 0, 0
    low = bytearray()
    progress.update(execution_proved=False, self_code_verified=False, low_bytes_received=0,
                    repeated_words_verified=0, stop_verified=False)
    with (output / "completions.bin").open("xb") as completions:
        try:
            for index, step in enumerate(engine.steps):
                if time.monotonic() - started > STEP_BUDGET_SECONDS:
                    raise RuntimeError("超过时间预算")
                guard(engine.position)
                raw = engine.call(step)
                if len(raw) != step["length"]:
                    raise RuntimeError("实际传输长度不对")
                if step["check"] == "rom":
                    (output / "rom-information.bin").write_bytes(raw)
                    if (raw[4] != 0 or raw[0x1F0:0x200].split(b"\0", 1)[0] != ROM_NAME
                            or not any(raw[o:o + 8].startswith(FLASH_ID) for o in range(0x30, 0x130, 8))):
                        raise RuntimeError("ROM 信息不符（不是 SM2267AB 或颗粒 ID 不对），不下载")
                    progress["rom_query_verified"] = True
                elif step["direction"] == -3:
                    completions.write(struct.pack("<I", index) + raw)
                    if raw[:4] != b"NVME" or struct.unpack_from("<I", raw, 20)[0] >> 17:
                        raise RuntimeError("完成项无效或报失败：" + step["name"])
                    result = struct.unpack_from("<I", raw, 8)[0]
                    check = step["check"]
                    if check == "expected":
                        if result != step["expected"]:
                            raise RuntimeError(f"结果不符：{step['name']} = 0x{result:08X}")
                        if step["name"].startswith("challenge-"):
                            challenges += 1
                            progress["execution_proved"] = challenges == 2
                        elif step["name"] == "stop-completion":
                            progress["stop_verified"] = True
                    elif check in ("self", "mailbox", "low", "repeat"):
                        if challenges != 2:
                            raise RuntimeError("还没证明小程序在运行就读内存")
                        word = result ^ step["mask"]
                        if check in ("self", "mailbox"):
                            if word != step["expected_word"]:
                                raise RuntimeError("已知内容不符：" + step["name"])
                            if check == "self":
                                own_bytes += 4
                                progress["self_code_verified"] = own_bytes == 256
                        else:
                            if own_bytes != 256:
                                raise RuntimeError("自检没完成就读结果")
                            if check == "low":
                                if step["address"] != len(low):
                                    raise RuntimeError("结果不连续")
                                low.extend(struct.pack("<I", word))
                                progress["low_bytes_received"] = len(low)
                            elif word != struct.unpack_from("<I", low, step["address"])[0]:
                                raise RuntimeError("重读结果不一致：" + step["name"])
                            else:
                                repeat_words += 1
                                progress["repeated_words_verified"] = repeat_words
            if len(low) != TOTAL_BYTES or not progress["stop_verified"] or repeat_words != len(REPEAT_INDICES):
                raise RuntimeError("流程没有完整走完")
        except BaseException:
            engine.stopped = True
            raise
        finally:
            progress["wall_seconds"] = round(time.monotonic() - started, 3)
            if low:
                (output / "results-packed.partial.bin").write_bytes(low)
    (output / "results-packed.partial.bin").rename(output / "results-packed.bin")
    packed = bytes(low)
    for name, _, length, offset in RESULTS:
        (output / (name + ".bin")).write_bytes(packed[offset:offset + length])
    if packed[:5] != FLASH_ID:
        raise RuntimeError("读到的 NAND ID 不对")
    status = struct.unpack("<24I", packed[8:104])
    if tuple(status[17:22]) != EXPECTED_CONFIG:
        raise RuntimeError("配置回读不符")
    page, raw, repeat = packed[104:4200], packed[4200:4712], packed[4712:4728]
    changed = sum(struct.unpack_from("<I", page, i)[0] != (0x314C504E ^ i) for i in range(0, 4096, 4))
    progress.update(
        nand_read_sequence_completed=True,
        flash_id=packed[:8].hex(),
        page_sample_changed_words=changed,
        dma_wrote_data=changed > 0,
        ecc_status_81e=hex(status[6]), ecc_status_94f=hex(status[7]),
        ecc_failure_mask_c5=bool(status[6] & 0xC5),
        configuration_before=dict(zip(["83", "85", "88", "80-halfword", "c2"], map(hex, status[12:17]))),
        configuration_after=dict(zip(["83", "84", "85", "88", "c2"], map(hex, status[17:22]))),
        seed_4c=hex(status[22]), output_mode_48=hex(status[23]),
        raw_column_zero_repeat_equal=raw[:16] == repeat,
        raw_stream_unique_16byte_chunks=len({raw[i:i + 16] for i in range(0, 512, 16)}),
        page_sample_sha256=hashlib.sha256(page).hexdigest(),
        raw_stream_sha256=hashlib.sha256(raw).hexdigest())


# ---------------------------------------------------------------- Linux usbfs
USB_ROOT = Path("/sys/bus/usb/devices")
QUIRKS_PATH = Path("/sys/module/usb_storage/parameters/quirks")
USBDEVFS_BULK = 0xC0185502
USBDEVFS_DISCONNECT_CLAIM = 0x8108551B
DISCONNECT_CLAIM_IF_DRIVER = 1


class BulkTransfer(C.Structure):
    _fields_ = [("ep", C.c_uint), ("length", C.c_uint), ("timeout", C.c_uint), ("data", C.c_void_p)]


class DisconnectClaim(C.Structure):
    _fields_ = [("interface", C.c_uint), ("flags", C.c_uint), ("driver", C.c_char * 256)]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def read(path):
    return Path(path).read_text().strip()


def find_bridge(serial):
    matches = []
    for usb in USB_ROOT.iterdir():
        try:
            if (read(usb / "idVendor"), read(usb / "idProduct"), read(usb / "serial")) == ("152d", "0583", serial):
                matches.append(usb)
        except OSError:
            continue
    require(len(matches) == 1, f"找到 {len(matches)} 个序列号为 {serial} 的 JMS583，应当正好 1 个")
    return matches[0]


def quirk_has_u():
    entries = [e.split(":") for e in read(QUIRKS_PATH).split(",") if e]
    flags = [e[2].lower() for e in entries if len(e) == 3 and int(e[0], 16) == 0x152D and int(e[1], 16) == 0x0583]
    return len(flags) == 1 and "u" in flags[0]


class Target:
    """记录并反复核对目标：同一个桥、同一代枚举、BOT 接口、端点都没变。"""

    def __init__(self, serial):
        self.serial = serial
        self.usb = find_bridge(serial)
        self.port = self.usb.name
        self.interface = USB_ROOT / (self.port + ":1.0")
        self.busnum, self.devnum = int(read(self.usb / "busnum")), int(read(self.usb / "devnum"))
        self.speed = read(self.usb / "speed")

    def check(self, claimed):
        require(self.usb.exists() and read(self.usb / "serial") == self.serial, "桥已断开或换了设备")
        require((int(read(self.usb / "busnum")), int(read(self.usb / "devnum"))) == (self.busnum, self.devnum),
                "USB 重新枚举过（设备号变了）")
        for key, value in {"bInterfaceNumber": "00", "bAlternateSetting": "0", "bInterfaceClass": "08",
                           "bInterfaceSubClass": "06", "bInterfaceProtocol": "50"}.items():
            require(read(self.interface / key) == value, "接口不是 BOT（UAS？检查 usb-storage quirk）")
        for suffix, address in (("ep_02", "02"), ("ep_81", "81")):
            require(read(self.interface / suffix / "bEndpointAddress") == address
                    and read(self.interface / suffix / "bmAttributes") == "02", "批量端点不符")
        driver = self.interface / "driver"
        owner = driver.resolve().name if driver.is_symlink() else None
        require(owner == ("usbfs" if claimed else "usb-storage"), f"接口驱动是 {owner}，不符合预期")
        if claimed:
            require(not any(self.usb.glob("**/block/*")), "交接后内核块设备还在")

    def rom_block(self):
        blocks = [p for p in self.usb.glob("**/block/*") if (p / "dev").is_file()]
        require(len(blocks) == 1, "桥下面应当正好有一个块设备")
        block = Path("/sys/class/block") / blocks[0].name
        require(read(block / "size") == ROM_MODE_SECTORS and read(block / "ro") == "1"
                and read(block / "queue/logical_block_size") == "512",
                "块设备不是 ROM 模式的样子（应为只读、2097151 扇区）；主控可能没进 ROM 模式")
        require(read(block / "device/state") == "running" and read(block / "device/device_busy") == "0"
                and all(int(n) == 0 for n in read(block / "inflight").split()), "块设备有未完成的 IO")
        devices = {read(block / "dev")} | {read(p / "dev") for p in block.glob(block.name + "*") if (p / "partition").exists()}
        mounted = [line.split()[2] for line in Path("/proc/self/mountinfo").read_text().splitlines()]
        require(not devices & set(mounted), "块设备被挂载了，先卸载")
        disks = list((block / "device/scsi_disk").iterdir())
        require(len(disks) == 1, "SCSI 磁盘绑定不唯一")
        return block, disks[0]


class UsbfsAdapter:
    """从 usb-storage 手里接过 BOT 接口，之后只用 USBDEVFS_BULK 收发。"""

    def __init__(self, target, events):
        import fcntl
        require(C.sizeof(BulkTransfer) == 24 and BulkTransfer.data.offset == 16
                and C.sizeof(DisconnectClaim) == 264 and DisconnectClaim.driver.offset == 8, "需要 64 位 Linux")
        self.target, self.events = target, events
        self.fd, self.lockfd, self.claimed, self.stopped = None, None, False, False
        self.started = time.monotonic()
        self.lockfd = os.open("/run/lock/sm2267-rom-reader.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(self.lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            target.check(claimed=False)
            block, disk = target.rom_block()
            node = Path(f"/dev/bus/usb/{target.busnum:03d}/{target.devnum:03d}")
            self.fd = os.open(node, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
            major, minor = map(int, read(target.usb / "dev").split(":"))
            opened = os.fstat(self.fd)
            require(stat.S_ISCHR(opened.st_mode) and opened.st_rdev == os.makedev(major, minor), "打开的 USB 节点不对")
            self.libc = C.CDLL(None, use_errno=True)
            self.libc.ioctl.argtypes = (C.c_int, C.c_ulong, C.c_void_p)
            self.libc.ioctl.restype = C.c_int
            power = target.usb / "power/control"
            before = read(power)
            if before != "on":
                power.write_text("on")
            events.append(event("usb-power-control", before=before, after=read(power)))
            target.check(claimed=False)
            block, disk = target.rom_block()
            # 交接前让内核在移除磁盘时不发 SYNCHRONIZE CACHE / STOP UNIT：
            # "temporary write through" 只改内核标志，不发 MODE SELECT；不要改成不带 temporary 的写法。
            (disk / "cache_type").write_text("temporary write through\n")
            (disk / "manage_start_stop").write_text("0\n")
            require(read(disk / "cache_type") == "write through" and read(disk / "manage_start_stop") == "0",
                    "内核标志没改成功")
            (block / "device/state").write_text("offline\n")
            require(read(block / "device/state") == "offline", "SCSI 设备没能置为 offline")
            require(all(int(n) == 0 for n in read(block / "inflight").split()), "交接前出现了 IO")
            events.append(event("scsi-offline"))
            request = DisconnectClaim(interface=0, flags=DISCONNECT_CLAIM_IF_DRIVER, driver=b"usb-storage")
            if self.libc.ioctl(self.fd, USBDEVFS_DISCONNECT_CLAIM, C.byref(request)):
                raise OSError(C.get_errno(), "从 usb-storage 接管接口失败（不重试）")
            self.claimed = True
            target.check(claimed=True)
            events.append(event("usbfs-claimed"))
        except BaseException:
            self.close()
            raise

    def guard(self, position):
        require(self.claimed and not self.stopped and self.fd is not None, "usbfs 已停止")
        require(time.monotonic() - self.started < ADAPTER_BUDGET_SECONDS, "超过总时间预算")
        # 每次批量传输都用同一个已打开的 fd，拔线后它不会指向别的设备；完整 sysfs 核对隔一段做一次
        if position < 27 or position % 384 == 0:
            self.target.check(claimed=True)

    def transfer(self, endpoint, data, length, timeout):
        require(self.claimed and not self.stopped, "usbfs 已停止")
        if endpoint not in (0x02, 0x81) or not 0 < length <= 0x4000 or timeout != USB_TIMEOUT_MS:
            self.stopped = True
            raise RuntimeError("传输超出固定的端点/长度/超时范围")
        buffer = (C.c_ubyte * length)()
        if data is not None:
            C.memmove(buffer, data, length)
        request = BulkTransfer(endpoint, length, timeout, C.addressof(buffer))
        result = self.libc.ioctl(self.fd, USBDEVFS_BULK, C.byref(request))
        if result != length:
            self.stopped = True
            raise OSError(C.get_errno() if result < 0 else 0, f"USB 批量传输失败或不完整（端点 0x{endpoint:02X}），停止")
        return bytes(buffer) if endpoint == 0x81 else result

    def write(self, endpoint, data, timeout):
        return self.transfer(endpoint, data, len(data), timeout)

    def read(self, endpoint, length, timeout):
        return self.transfer(endpoint, None, length, timeout)

    def close(self):
        # 关闭 fd 就释放了接口；不发 RELEASE / SET_INTERFACE / reset，也不重新绑定 usb-storage
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        self.claimed = False
        if self.lockfd is not None:
            os.close(self.lockfd)
            self.lockfd = None


def event(name, **fields):
    return dict(event=name, utc=datetime.datetime.now(datetime.timezone.utc).isoformat(), **fields)


# ---------------------------------------------------------------- 入口
def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--image", type=Path, required=True, help="build.py 生成的 container.bin")
    parser.add_argument("--execute", action="store_true", help="真的对设备执行（默认只打印计划）")
    parser.add_argument("--serial", help="JMS583 桥的 USB 序列号")
    parser.add_argument("--output", type=Path, help="结果目录（必须是还不存在的新目录）")
    parser.add_argument("--allow-unverified-image", action="store_true", help="允许没有上盘验证过的容器")
    args = parser.parse_args()
    image = args.image.read_bytes()
    steps = plan(image, args.allow_unverified_image)
    print(json.dumps(dict(device_access=args.execute, image_sha256=hashlib.sha256(image).hexdigest(),
                          bot_commands=len(steps), target="CH0/CE0 block0/page0", nand_write_or_erase=False),
                     ensure_ascii=False), flush=True)
    if not args.execute:
        return 0
    require(sys.platform == "linux", "执行需要 Linux")
    require(os.geteuid() == 0, "执行需要 root")
    require(bool(args.serial), "执行需要 --serial")
    require(args.output is not None and not args.output.exists(), "执行需要一个还不存在的 --output 目录")
    require(quirk_has_u(), "usb-storage 没有 152d:0583 的 u quirk（会走 UAS）；见 docs/hardware.md")
    target = Target(args.serial)
    if target.speed != "480":
        print(json.dumps({"warning": f"桥当前速度 {target.speed} Mb/s；验证只在 USB 2（480）上做过"}, ensure_ascii=False))
    args.output.mkdir(parents=True)
    events, adapter, engine = [], None, None
    outcome = dict(image_sha256=hashlib.sha256(image).hexdigest(), port=target.port, devnum=target.devnum)
    try:
        adapter = UsbfsAdapter(target, events)
        engine = BotEngine(adapter, steps)
        execute(engine, adapter.guard, args.output, outcome)
    except Exception as exc:
        outcome.update(stopped=True, reason=str(exc))
    finally:
        if adapter is not None:
            adapter.close()
        if engine is not None:
            outcome["bot_commands_started"] = engine.position
            (args.output / "bot-events.json").write_text(json.dumps(engine.events, indent=2))
        (args.output / "events.json").write_text(json.dumps(events, indent=2, ensure_ascii=False))
        (args.output / "outcome.json").write_text(json.dumps(outcome, indent=2, ensure_ascii=False))
    print(json.dumps(outcome, ensure_ascii=False), flush=True)
    print("结束。桥不会自动挂回系统，请断电后再重插。", flush=True)
    return 1 if outcome.get("stopped") else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"停止：{exc}", file=sys.stderr)
        sys.exit(1)
