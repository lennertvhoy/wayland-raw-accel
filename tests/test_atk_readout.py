"""Regression coverage for atk-readout.py: framing, decode, allow-list, fake device.

Vectors are taken from the OpenMouse protocol library's own tests (reply framing, the one-stage 1000 Hz
system row, the 3200 and 4000 DPI stage records, CID/MID 2,27 = VXE R1 Pro Max). Nothing here opens a device.
"""
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
import tempfile
import unittest

TOOL = Path(__file__).resolve().parents[1] / "atk-readout.py"


def load_module():
    loader = SourceFileLoader("atk_readout", str(TOOL))
    module = module_from_spec(spec_from_loader("atk_readout", loader))
    loader.exec_module(module)
    return module


# Reference HID report descriptors for a 3554:f58a receiver: the vendor configuration interface,
# the pointer, and the keyboard side.
CONFIG_DESCRIPTOR = bytes.fromhex(
    "0605ff0900a10185100900150026ff00750895078102c00603ff0900a10185020900150026ff00750895078102c0050c0901a101"
    "85051500263c0219002a3c02751095018100c005010980a10185031981298315002501950375018102950175058101c00602ff09"
    "02a1018508150026ff00750895100902810009029100c00604ff0902a10185060902150026ff0075089507b102c0")
POINTER_DESCRIPTOR = bytes.fromhex(
    "05010902a1010901a1000509190129051500250195057501810295017503810105010930093116008026ff7f751095028106c0a1"
    "00050109381581257f750895018106c0a100050c0a3802950175081581257f8106c0c0")
KEYBOARD_DESCRIPTOR = bytes.fromhex(
    "05010906a1010508190129031500250175019503910295059101050719e029e795088102750895018101050719002aff0026ff00"
    "95068100c0")


def reply(command, address, data):
    """The protocol library's reply() helper, restated: command, 0, addr hi/lo, length, data, zero pad, checksum."""
    frame = [command, 0x00, (address >> 8) & 0xFF, address & 0xFF, len(data), *data]
    frame += [0] * (16 - len(frame))
    frame[15] = (0x55 - 0x08 - sum(frame[:15])) & 0xFF
    return bytes(frame)


class FakeReceiver:
    """Answers allow-listed requests like the receiver does; records everything written to it."""

    def __init__(self, identity=(2, 27), system=(0x01, 0x54, 0x03, 0x52, 0x02, 0x53), stages=((3200, 3200),) * 3,
                 asleep=False):
        self.identity, self.system, self.stages, self.asleep = identity, list(system), stages, asleep
        self.written, self.pending = [], []

    def stage_record(self, dpi):
        count = dpi // 50 - 1
        x = [count & 0xFF, count & 0xFF, ((count >> 8) & 3) << 2 | (((count >> 8) & 3) << 2) << 4]
        return [x[0], x[1], x[2], (0x55 - (x[0] + x[1] + x[2])) & 0xFF]

    def write(self, payload):
        self.written.append(payload)
        if self.asleep:
            return
        command, address, length = payload[0], (payload[2] << 8) | payload[3], payload[4]
        if command == 0x10:
            self.pending.append(bytes([0x08]) + reply(0x10, 0, list(self.identity)))
        elif command == 0x08 and address == 0x0000:
            self.pending.append(bytes([0x08]) + reply(0x08, 0x0000, self.system + [0, 0, 0, 0][: length - 6]))
        elif command == 0x08 and 0x000C <= address < 0x002C:
            index = (address - 0x000C) // 4
            self.pending.append(bytes([0x08]) + reply(0x08, address, self.stage_record(self.stages[index][0])))

    def read(self, timeout):
        return self.pending.pop(0) if self.pending else None


class FramingTests(unittest.TestCase):
    def setUp(self):
        self.m = load_module()

    def test_requests_use_the_libraries_framing_and_checksum(self):
        frame = self.m.read_request(0x0000, 10)
        self.assertEqual(frame[:5], bytes([0x08, 0x00, 0x00, 0x00, 0x0A]))
        self.assertEqual(frame[15], (0x55 - 0x08 - (0x08 + 0x0A)) & 0xFF)
        self.assertEqual(len(frame), 16)
        self.assertEqual(self.m.build(0x10)[0], 0x10)
        self.assertTrue(self.m.frame_ok(reply(0x08, 0x000C, [0x3F, 0x3F, 0x00, 0xD7])))

    def test_library_stage_vectors_decode(self):
        self.assertEqual(self.m.decode_stage("PAW3395", [0x3F, 0x3F, 0x00, 0xD7]), (3200, 3200))
        self.assertEqual(self.m.decode_stage("PAW3395", [0x4F, 0x4F, 0x00, 0xB7]), (4000, 4000))
        self.assertIsNone(self.m.decode_stage("PAW3395", [0x3F, 0x3F, 0x00, 0xD8]))  # bad checksum

    def test_system_row_vector(self):
        row = self.m.parse_system_row([0x01, 0x54, 0x01, 0x54, 0x00, 0x55])
        self.assertEqual(row, {"polling_code": 1, "stage_count": 1, "active_stage": 0})
        self.assertIsNone(self.m.parse_system_row([0x01, 0x54, 0x01, 0x54, 0x00, 0x00]))
        self.assertEqual(self.m.parse_system_row([0x01, 0x54, 0x03, 0x52, 0x09, 0x4C])["active_stage"], 2)  # clamped

    def test_descriptor_recognition_on_the_real_descriptors(self):
        self.assertTrue(self.m.is_config_descriptor(CONFIG_DESCRIPTOR))
        self.assertFalse(self.m.is_config_descriptor(POINTER_DESCRIPTOR))
        self.assertFalse(self.m.is_config_descriptor(KEYBOARD_DESCRIPTOR))
        self.assertFalse(self.m.is_config_descriptor(b""))
        # report 0x08 on the right page but input only (no output) must not qualify
        self.assertFalse(self.m.is_config_descriptor(bytes.fromhex("0602ff0902a1018508750895108102c0")))


class AllowListTests(unittest.TestCase):
    def setUp(self):
        self.m = load_module()

    def test_no_write_or_other_command_can_be_built(self):
        for command in (0x07, 0x09, 0x0F, 0x16, 0x00, 0xFF):
            with self.assertRaises(PermissionError, msg=hex(command)):
                self.m.build(command)

    def test_reads_outside_the_two_windows_are_refused(self):
        for address, length in ((0x000A, 2), (0x0009, 4), (0x002C, 4), (0x002A, 4), (0x00A9, 10), (0x1B00, 6), (0x0070, 4)):
            with self.assertRaises(PermissionError, msg=f"{address:#x}+{length}"):
                self.m.read_request(address, length)
        for address, length in ((0x0000, 10), (0x000C, 4), (0x0028, 4)):
            self.m.read_request(address, length)  # allowed
        with self.assertRaises(ValueError):
            self.m.read_request(0x0000, 11)

    def test_nothing_in_the_tool_can_send_a_write_command(self):
        source = TOOL.read_text()
        self.assertEqual(source.count("sendReport"), 0)
        self.assertEqual(self.m.ALLOWED_COMMANDS, frozenset({0x08, 0x10}))


class QueryTests(unittest.TestCase):
    def setUp(self):
        self.m = load_module()

    def test_full_query_against_a_fake_receiver(self):
        receiver = FakeReceiver()
        result = self.m.query(receiver)
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["brand"], result["model"], result["sensor"]), ("VXE", "R1 Pro Max", "PAW3395"))
        self.assertEqual(result["stage_count"], 3)
        self.assertEqual(result["active_stage"], 2)
        self.assertEqual([stage["x"] for stage in result["stages"]], [3200, 3200, 3200])
        # every byte ever written was an allow-listed read request with a valid checksum
        for payload in receiver.written:
            self.assertIn(payload[0], (0x08, 0x10))
            self.assertTrue(self.m.frame_ok(payload))

    def test_unknown_identity_is_refused_not_guessed(self):
        result = self.m.query(FakeReceiver(identity=(9, 99)))
        self.assertFalse(result["ok"])
        self.assertIn("refusing to decode", result["error"])
        self.assertEqual((result["cid"], result["mid"]), (9, 99))

    def test_unverified_mode_shows_raw_records_and_candidates_but_marks_them(self):
        receiver = FakeReceiver(identity=(2, 126))
        result = self.m.query(receiver, allow_unverified=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["unverified"])
        self.assertFalse(result["verified_identity"])
        self.assertNotIn("x", result["stages"][0])  # no single decoded value is asserted
        candidates = result["stages"][0]["candidates"]
        self.assertEqual(candidates["step50"], [3200, 3200])
        self.assertEqual(candidates["legacy10"], [640, 640])
        for payload in receiver.written:  # the unverified mode sends the same read-only requests
            self.assertIn(payload[0], (0x08, 0x10))

    def test_asleep_mouse_reports_it_after_bounded_retries(self):
        receiver = FakeReceiver(asleep=True)
        self.m.REPLY_TIMEOUT = 0.01
        result = self.m.query(receiver)
        self.assertFalse(result["ok"])
        self.assertIn("asleep", result["error"])
        self.assertEqual(len(receiver.written), self.m.ATTEMPTS)  # one identity request per attempt, nothing else

    def test_corrupt_system_row_is_rejected(self):
        result = self.m.query(FakeReceiver(system=(0x01, 0x00, 0x03, 0x52, 0x02, 0x53)))
        self.assertFalse(result["ok"])

    def test_node_discovery_picks_the_config_interface_only(self):
        with tempfile.TemporaryDirectory(prefix="atk-") as tmp:
            root = Path(tmp)
            for name, uevent, desc in (
                ("hidraw1", "HID_ID=0003:00003554:0000F58A", CONFIG_DESCRIPTOR),
                ("hidraw2", "HID_ID=0003:00003554:0000F58A", POINTER_DESCRIPTOR),
                ("hidraw3", "HID_ID=0003:00001234:00005678", CONFIG_DESCRIPTOR),
            ):
                (root / name / "device").mkdir(parents=True)
                (root / name / "device/uevent").write_text(uevent + "\n")
                (root / name / "device/report_descriptor").write_bytes(desc)
            self.assertEqual(self.m.find_config_node(root, Path("/dev")), Path("/dev/hidraw1"))


if __name__ == "__main__":
    unittest.main()
