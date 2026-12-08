#!/usr/bin/python3
"""Read-only query of a VXE/ATK 1K receiver: which DPI stage is active, and what the stages are.

The receiver (USB 3554:f58a, the VXE R1 Pro Max 1K receiver in the OpenMouse protocol notes) exposes a
vendor configuration interface (HID usage page 0xff02, usage 0x02, report 0x08, 16-byte frames). This
tool speaks only two request kinds, identity (0x10) and EEPROM read (0x08), only for the system row and
the DPI stage table, and checks every checksum. It cannot build a write: there is no write command in
the allow-list. It needs read/write access to the receiver's hidraw node (output reports are how
requests reach the device), so it is meant to be run once under sudo by `finals-accel dpi-readout`.

Protocol source: OpenMouse-Project/mouse-protocol (src/drivers/atk, docs/vxe-r1-pro-max-testing.md),
whose frame layout, system row and DPI-stage encodings are mirrored here and tested against its vectors.
"""
import argparse
import json
from pathlib import Path
import select
import sys
import time

VENDOR_ID, PRODUCT_ID = "3554", "F58A"
REPORT_ID = 0x08
CHECK_TOTAL = 0x55
CMD_READ_EEPROM, CMD_IDENTITY = 0x08, 0x10
ALLOWED_COMMANDS = frozenset({CMD_READ_EEPROM, CMD_IDENTITY})
# Half-open EEPROM windows that may be read: the 10-byte system row and the 8-stage DPI table.
READ_WINDOWS = ((0x0000, 0x000A), (0x000C, 0x002C))
FRAME, DATA_OFFSET = 16, 5
DPI_STAGE_LENGTH, MAX_STAGES, STAGE_BASE = 4, 8, 0x000C
REPLY_TIMEOUT, ATTEMPTS = 0.6, 3

# CID/MID -> (brand, model, sensor, verified), from the protocol library's product table.
PRODUCTS = {
    (2, 11): ("VXE", "R1", "PAW3395", False),
    (2, 12): ("VXE", "R1", "PAW3395", True),
    (2, 27): ("VXE", "R1 Pro Max", "PAW3395", True),
    (2, 32): ("VXE", "R1 SE+", "PAW3395SE", True),
}
_SE_INVALID = {7, 13, 20, 26, 33, 40, 46, 53, 60, 66, 73, 80, 86, 93, 100, 106, 113, 120, 126, 133, 140, 146,
               153, 160, 166, 173, 180, 186, 193, 200, 206, 213, 220, 226, 233}
PAW3395SE_CODES = [code for code in range(1, 236) if code not in _SE_INVALID]


def checksum(data15):
    return (CHECK_TOTAL - REPORT_ID - sum(data15)) & 0xFF


def build(command, args=()):
    """A 16-byte request frame. Anything but the two allow-listed read commands is refused."""
    if command not in ALLOWED_COMMANDS:
        raise PermissionError(f"command {command:#04x} is not on the read-only allow-list")
    frame = bytearray(FRAME)
    frame[0] = command
    frame[1:1 + len(args)] = bytes(args)
    frame[15] = checksum(frame[:15])
    return bytes(frame)


def read_request(address, length):
    if not 1 <= length <= 10:
        raise ValueError("read length must be 1-10 bytes")
    if not any(start <= address and address + length <= end for start, end in READ_WINDOWS):
        raise PermissionError(f"address {address:#06x}+{length} is outside the read-only windows")
    return build(CMD_READ_EEPROM, (0, address >> 8, address & 0xFF, length))


def frame_ok(frame):
    return len(frame) == FRAME and frame[15] == checksum(frame[:15])


def decode_step50(byte, nibble):
    count = (byte & 0xFF) | (((nibble >> 2) & 0x03) << 8)
    dpi = (count + 1) * 50
    return dpi * 2 if nibble & 1 else dpi


def decode_paw3395se(byte, nibble):
    if nibble & ~2:
        return None
    if byte not in PAW3395SE_CODES:
        return None
    base = (PAW3395SE_CODES.index(byte) + 1) * 50
    if nibble & 2:
        return base * 2 if base > 5000 else None
    return base


def decode_legacy10(byte, nibble):
    """The original A9-family encoding: 10-DPI steps up to 10,000, then 50-DPI steps."""
    code = (((nibble >> 2) & 0x03) << 8) | (byte & 0xFF)
    base = 10050 + code * 50 if nibble & 2 else (code + 1) * 10
    return base * 2 if nibble & 1 else base


DECODERS = {"step50": decode_step50, "paw3395se": decode_paw3395se, "legacy10": decode_legacy10}


def decode_all(record):
    """Every candidate decoding of one stage record, for an identity the library does not know. UNVERIFIED."""
    if len(record) < 4 or (record[0] + record[1] + record[2] + record[3]) & 0xFF != CHECK_TOTAL:
        return {}
    out = {}
    for name, decode in DECODERS.items():
        x, y = decode(record[0], record[2] & 0x0F), decode(record[1], (record[2] >> 4) & 0x0F)
        if x is not None and y is not None:
            out[name] = [x, y]
    return out


def decode_stage(sensor, record):
    """(x_dpi, y_dpi) from a 4-byte stage record [x, y, nibbles, checksum], or None if it does not check out."""
    if len(record) < 4 or (record[0] + record[1] + record[2] + record[3]) & 0xFF != CHECK_TOTAL:
        return None
    decode = decode_paw3395se if sensor == "PAW3395SE" else decode_step50
    x, y = decode(record[0], record[2] & 0x0F), decode(record[1], (record[2] >> 4) & 0x0F)
    return None if x is None or y is None else (x, y)


def parse_system_row(row):
    """Polling code, stage count and active stage from [value, check] pairs, or None if a pair is corrupt."""
    if len(row) < 6 or any((row[i] + row[i + 1]) & 0xFF != CHECK_TOTAL for i in (0, 2, 4)):
        return None
    count = min(max(row[2], 1), MAX_STAGES)
    return {"polling_code": row[0], "stage_count": count, "active_stage": min(row[4], count - 1)}


def report_items(descriptor):
    """Walk the short items of a HID report descriptor; yield (kind, usage page, report id, size, count)."""
    page = report_id = size = count = 0
    i = 0
    while i < len(descriptor):
        prefix = descriptor[i]
        if prefix == 0xFE:  # long item: not used by these devices
            return
        length = (0, 1, 2, 4)[prefix & 3]
        value = int.from_bytes(descriptor[i + 1:i + 1 + length], "little")
        tag = prefix & 0xFC
        if tag == 0x04:
            page = value
        elif tag == 0x84:
            report_id = value
        elif tag == 0x74:
            size = value
        elif tag == 0x94:
            count = value
        elif tag in (0x80, 0x90, 0xB0):
            yield {0x80: "input", 0x90: "output", 0xB0: "feature"}[tag], page, report_id, size, count
        i += 1 + length


def is_config_descriptor(descriptor):
    """True for the vendor configuration interface: usage page 0xff02 with input and output report 0x08, 16 bytes."""
    kinds = {kind for kind, page, report_id, size, count in report_items(descriptor)
             if (page, report_id, size, count) == (0xFF02, REPORT_ID, 8, FRAME)}
    return {"input", "output"} <= kinds


def find_config_node(sys_root=Path("/sys/class/hidraw"), dev_root=Path("/dev"),
                     vendor_id=VENDOR_ID, product_id=PRODUCT_ID):
    vid, pid = vendor_id.upper(), product_id.upper()
    for node in sorted(sys_root.glob("hidraw*")):
        try:
            uevent = (node / "device/uevent").read_text()
            descriptor = (node / "device/report_descriptor").read_bytes()
        except OSError:
            continue
        if f"HID_ID=0003:0000{vid}:0000{pid}" in uevent and is_config_descriptor(descriptor):
            return dev_root / node.name
    return None


class Hidraw:
    """Blocking-free hidraw transport: write [report id, 16 bytes], read [report id, 16 bytes]."""

    def __init__(self, path):
        import os
        self.os = os
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)

    def write(self, payload):
        self.os.write(self.fd, bytes([REPORT_ID]) + payload)

    def read(self, timeout):
        if not select.select([self.fd], [], [], timeout)[0]:
            return None
        return self.os.read(self.fd, 64)

    def close(self):
        self.os.close(self.fd)


def exchange(transport, payload, matches):
    """Send one allow-listed request and return the first valid reply the matcher accepts, else None."""
    for _ in range(ATTEMPTS):
        while transport.read(0) is not None:  # drop stale input reports
            pass
        transport.write(payload)
        deadline = time.monotonic() + REPLY_TIMEOUT
        while (left := deadline - time.monotonic()) > 0:
            data = transport.read(left)
            if data and len(data) >= FRAME + 1 and data[0] == REPORT_ID:
                frame = bytes(data[1:FRAME + 1])
                if frame_ok(frame) and matches(frame):
                    return frame
    return None


def read_block(transport, address, length):
    hi, lo = address >> 8, address & 0xFF
    reply = exchange(
        transport,
        read_request(address, length),
        lambda f: f[0] in (CMD_READ_EEPROM, 0x07) and f[1] == 0 and f[2] == hi and f[3] == lo and f[4] >= length,
    )
    return None if reply is None else reply[DATA_OFFSET:DATA_OFFSET + length]


def query(transport, allow_unverified=False):
    ident = exchange(transport, build(CMD_IDENTITY), lambda f: f[0] == CMD_IDENTITY and f[4] >= 2)
    if ident is None:
        return {"ok": False, "error": "no answer: the mouse may be asleep or out of range; move it and retry"}
    cid, mid = ident[DATA_OFFSET], ident[DATA_OFFSET + 1]
    product = PRODUCTS.get((cid, mid))
    if product is None and not allow_unverified:
        return {"ok": False, "cid": cid, "mid": mid,
                "error": f"unknown mouse identity CID/MID {cid},{mid}; refusing to decode DPI "
                         "(--unverified shows raw records with every candidate decoding, clearly marked)"}
    unverified = product is None
    brand, model, sensor, verified = product or ("?", "unknown model", None, False)
    row = read_block(transport, 0x0000, 10)
    system = parse_system_row(row) if row else None
    if system is None:
        return {"ok": False, "error": "the system row did not read back or failed its checksums"}
    stages = []
    for index in range(system["stage_count"]):
        record = read_block(transport, STAGE_BASE + index * DPI_STAGE_LENGTH, DPI_STAGE_LENGTH)
        entry = {"index": index, "raw": record.hex() if record else None}
        if unverified:
            entry["candidates"] = decode_all(record) if record else {}
        else:
            decoded = decode_stage(sensor, record) if record else None
            entry.update(x=decoded[0] if decoded else None, y=decoded[1] if decoded else None)
        stages.append(entry)
    return {"ok": True, "cid": cid, "mid": mid, "brand": brand, "model": model, "sensor": sensor,
            "verified_identity": verified, "unverified": unverified, "system_row": bytes(row).hex(),
            **system, "stages": stages}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="print the exact request frames; open nothing")
    parser.add_argument("--unverified", action="store_true",
                        help="for an identity missing from the product table: show raw records and every candidate decoding")
    parser.add_argument("--vendor", default=VENDOR_ID, help=f"USB vendor ID in hex (default: {VENDOR_ID})")
    parser.add_argument("--product", default=PRODUCT_ID, help=f"USB product ID in hex (default: {PRODUCT_ID})")
    args = parser.parse_args()
    if args.dry_run:
        for label, frame in (("identity", build(CMD_IDENTITY)), ("system row", read_request(0x0000, 10)),
                             ("stage 0", read_request(STAGE_BASE, DPI_STAGE_LENGTH))):
            print(f"{label:<11} report {REPORT_ID:#04x}  {frame.hex(' ')}")
        return 0
    node = find_config_node(vendor_id=args.vendor, product_id=args.product)
    if node is None:
        print(json.dumps({"ok": False, "error": f"no {args.vendor.lower()}:{args.product.lower()} configuration interface found"}))
        return 1
    transport = Hidraw(node)
    try:
        result = query(transport, allow_unverified=args.unverified)
    finally:
        transport.close()
    print(json.dumps(result) if args.json else json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
