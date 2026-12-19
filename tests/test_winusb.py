"""WinUSB on Windows: the loader's MS OS 2.0 descriptors (firmware/winusb.patch, compiled for the host)
checked against Microsoft's layout, and the host's choice of libusb backend for the DFU stage.
cd tests && PYTHONPATH=.. python3 -m unittest test_winusb"""
import ctypes
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import jibo_dfu_bounded as bounded
import jibo_dfu_libusb as dfu_libusb
from test_dfu_libusb import FakeLibusb, _ERROR_NOT_SUPPORTED
from test_dfu_pipeline import FakeDeviceNode, FakeUbootDfu

ROOT = Path(__file__).resolve().parents[1]
STUBS = Path(__file__).resolve().parent / "fakes/block_rpc_c"
HOST_CC = shutil.which("cc") or shutil.which("gcc")
GUID = "{8608ec8f-5483-4a68-9455-943be278c1dd}"
MS_OS_20_PLATFORM = uuid.UUID("D8DD60DF-4589-4CC7-9CD2-659D9E648A9F").bytes_le
VENDOR_CODE = 0x4A
FEATURES = 20 + 132     # compatible ID + DeviceInterfaceGUIDs property


def patch_file(name):
    body = (ROOT / "firmware/winusb.patch").read_text().split("+++ b/" + name + "\n", 1)[1]
    lines = body.split("\ndiff --git", 1)[0].splitlines()[1:]  # after the @@ line
    return "\n".join(line[1:] for line in lines) + "\n"


def parse_features(test, data):
    """One compatible-ID and one registry-property feature, as Microsoft's MS OS 2.0 spec lays them out."""
    length, kind = struct.unpack_from("<HH", data)
    test.assertEqual((length, kind), (20, 0x03))
    test.assertEqual(data[4:12], b"WINUSB\0\0")
    test.assertEqual(data[12:20], bytes(8))
    length, kind, data_type, name_length = struct.unpack_from("<HHHH", data, 20)
    test.assertEqual((length, kind, data_type), (132, 0x04, 7))  # REG_MULTI_SZ
    name = data[28:28 + name_length]
    test.assertEqual(name.decode("utf-16-le"), "DeviceInterfaceGUIDs\0")
    (value_length,) = struct.unpack_from("<H", data, 28 + name_length)
    value = data[30 + name_length:30 + name_length + value_length]
    test.assertEqual(value.decode("utf-16-le"), GUID + "\0\0")
    test.assertEqual(30 + name_length + value_length, 20 + length)
    uuid.UUID(GUID)  # a well-formed GUID


@unittest.skipUnless(HOST_CC, "a host C compiler is required")
class DescriptorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        directory = Path(cls.temp.name)
        (directory / "jibo_winusb.h").write_text(patch_file("include/jibo_winusb.h"))
        (directory / "jibo_winusb.c").write_text(patch_file("drivers/usb/gadget/jibo_winusb.c"))
        library = directory / "winusb.so"
        subprocess.run([HOST_CC, "-shared", "-fPIC", "-O1", "-Wall", "-Werror", "-I", str(STUBS),
                        "-I", str(directory), "-o", str(library), str(directory / "jibo_winusb.c")],
                       check=True, capture_output=True)
        cls.lib = ctypes.CDLL(str(library))

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def call(self, name, interfaces):
        buffer = ctypes.create_string_buffer(4096)
        length = getattr(self.lib, name)(buffer, ctypes.c_uint(interfaces))
        self.assertGreater(length, 0)
        self.assertTrue(all(byte == 0 for byte in buffer.raw[length:]), "wrote past its length")
        return buffer.raw[:length]

    def bos(self, interfaces):
        data = self.call("jibo_winusb_bos", interfaces)
        length, kind, total, caps = struct.unpack_from("<BBHB", data)
        self.assertEqual((length, kind, total, caps), (5, 0x0F, len(data), 1))
        length, kind, capability, reserved = struct.unpack_from("<BBBB", data, 5)
        self.assertEqual((length, kind, capability, reserved), (28, 0x10, 0x05, 0))
        self.assertEqual(data[9:25], MS_OS_20_PLATFORM)
        version, set_length, vendor_code, alt_enum = struct.unpack_from("<IHBB", data, 25)
        self.assertEqual((version, vendor_code, alt_enum), (0x06030000, VENDOR_CODE, 0))
        return set_length

    def test_single_interface_loader_gets_a_device_level_set(self):
        data = self.call("jibo_winusb_descriptor_set", 1)
        self.assertEqual(self.bos(1), len(data))
        length, kind, version, total = struct.unpack_from("<HHIH", data)
        self.assertEqual((length, kind, version, total), (10, 0x00, 0x06030000, len(data)))
        self.assertEqual(len(data), 162)  # Microsoft's own WinUSB example is 0xA2 bytes
        parse_features(self, data[10:])

    def test_composite_loader_gets_one_function_subset_per_interface(self):
        for interfaces in (2, 3):
            data = self.call("jibo_winusb_descriptor_set", interfaces)
            self.assertEqual(self.bos(interfaces), len(data))
            self.assertEqual(struct.unpack_from("<HHIH", data), (10, 0x00, 0x06030000, len(data)))
            length, kind, configuration, reserved, subset = struct.unpack_from("<HHBBH", data, 10)
            self.assertEqual((length, kind, configuration, reserved), (8, 0x01, 0, 0))
            self.assertEqual(subset, len(data) - 10)
            offset = 18
            for interface in range(interfaces):
                length, kind, first, reserved, subset = struct.unpack_from("<HHBBH", data, offset)
                self.assertEqual((length, kind, first, reserved, subset), (8, 0x02, interface, 0, 8 + FEATURES))
                parse_features(self, data[offset + 8:offset + subset])
                offset += subset
            self.assertEqual(offset, len(data))

    def test_loader_answers_on_the_advertised_vendor_code(self):
        header = patch_file("include/jibo_winusb.h")
        self.assertIn("#define JIBO_WINUSB_VENDOR_CODE\t0x4a", header)
        self.assertIn("#define JIBO_WINUSB_DESCRIPTOR_INDEX\t7", header)
        diff = (ROOT / "firmware/winusb.patch").read_text()
        self.assertIn("+\t.bcdUSB = __constant_cpu_to_le16(0x0201),", diff)  # Windows reads BOS only from 2.01
        self.assertIn("+\t\tgcnum += 0x1200;", diff)  # new bcdDevice: Windows re-queries


class BackendChoiceTests(unittest.TestCase):
    def test_windows_tries_winusb_then_usbdk(self):
        with patch.object(bounded.sys, "platform", "win32"), patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bounded.dfu_backends(), (False, True))
        with patch.object(bounded.sys, "platform", "win32"), \
                patch.dict(os.environ, {"JIBO_USB_BACKEND": "usbdk"}):
            self.assertEqual(bounded.dfu_backends(), (True,))
        for platform in ("linux", "darwin"):
            with patch.object(bounded.sys, "platform", platform):
                self.assertEqual(bounded.dfu_backends(), (True,))

    def test_only_the_usbdk_library_sets_the_usbdk_option(self):
        class Library:
            def __init__(self, _name):
                self.options = []
                self.libusb_init = lambda reference: 0
                self.libusb_set_option = lambda context, option: self.options.append(option.value)

            def __getattr__(self, name):  # every other libusb function: a stub that takes argtypes
                stub = lambda *args: 0  # noqa: E731
                setattr(self, name, stub)
                return stub
        made = []
        with patch.object(bounded.sys, "platform", "win32"), \
                patch.object(bounded.ctypes, "CDLL", lambda name: made.append(Library(name)) or made[-1]), \
                patch.object(bounded.ctypes.util, "find_library", return_value="libusb-1.0.dll"):
            for usbdk in (True, False):
                lib = bounded._load_libusb(usbdk)
                lib.libusb_init(ctypes.byref(ctypes.c_void_p()))
        self.assertEqual([lib.options for lib in made], [[1], []])

    def test_winusb_matches_the_usbdk_port_by_its_hub_port(self):
        lib = FakeLibusb(FakeDeviceNode(FakeUbootDfu(b"")))
        lib.libusb_get_bus_number = lambda _device: 3            # WinUSB: root hub 3,
        lib.libusb_get_port_numbers = lambda _device, numbers, _size: (  # ports 2.4
            numbers.__setitem__(0, 2), numbers.__setitem__(1, 4), 2)[-1]
        found = bounded._find_device(lib, lib._list, 1, "7-4", winusb=True)  # UsbDk: filter 7, port 4
        self.assertEqual(ctypes.addressof(found.contents), ctypes.addressof(lib._device))
        with self.assertRaises(bounded.BoundedDfuError):
            bounded._find_device(lib, lib._list, 1, "7-3", winusb=True)
        with self.assertRaises(bounded.BoundedDfuError):
            bounded._find_device(lib, lib._list, 1, "7-4")       # exact match off WinUSB

    def libraries(self, winusb_open_rc):
        node = FakeDeviceNode(FakeUbootDfu(b""))
        winusb, usbdk = FakeLibusb(node), FakeLibusb(node)
        opened = winusb.libusb_open
        winusb.libusb_open = lambda device, reference: opened(device, reference) if winusb_open_rc == 0 \
            else winusb_open_rc
        return winusb, usbdk

    def test_device_opens_through_winusb_when_bound(self):
        winusb, usbdk = self.libraries(0)
        with patch.object(bounded, "dfu_backends", return_value=(False, True)), \
                patch.object(dfu_libusb, "_load", lambda usbdk_wanted=True: usbdk if usbdk_wanted else winusb):
            device = dfu_libusb.LibusbDevice("1-1")
        self.assertTrue(device.winusb)
        self.assertIs(device.lib, winusb)
        self.assertNotIn("init", usbdk.calls)
        device.close()

    def test_unbound_old_loader_falls_back_to_usbdk(self):
        winusb, usbdk = self.libraries(_ERROR_NOT_SUPPORTED)
        with patch.object(bounded, "dfu_backends", return_value=(False, True)), \
                patch.object(dfu_libusb, "_load", lambda usbdk_wanted=True: usbdk if usbdk_wanted else winusb):
            device = dfu_libusb.LibusbDevice("1-1")
        self.assertFalse(device.winusb)
        self.assertIs(device.lib, usbdk)
        self.assertEqual(winusb.calls[-1], "exit")  # the WinUSB context was closed again
        device.close()

    def test_bounded_marker_read_falls_back_only_when_winusb_cannot_open(self):
        calls = []

        def read(lib, port, alternate, winusb=False):
            calls.append(winusb)
            if winusb:
                raise bounded._NotOpened("not bound")
            return b"marker"
        with patch.object(bounded, "dfu_backends", return_value=(False, True)), \
                patch.object(bounded, "_load_libusb", lambda usbdk=True: usbdk), \
                patch.object(bounded, "_read_marker", read), patch.object(bounded.sys, "platform", "win32"):
            self.assertEqual(bounded.read_dfu_alt_prefix("1-1"), b"marker")
        self.assertEqual(calls, [True, False])

        def broken(lib, port, alternate, winusb=False):
            raise bounded.BoundedDfuError("transfer failed")
        with patch.object(bounded, "dfu_backends", return_value=(False, True)), \
                patch.object(bounded, "_load_libusb", lambda usbdk=True: usbdk), \
                patch.object(bounded, "_read_marker", broken), patch.object(bounded.sys, "platform", "win32"):
            with self.assertRaisesRegex(bounded.BoundedDfuError, "transfer failed"):
                bounded.read_dfu_alt_prefix("1-1")

    def test_winusb_sessions_use_4_kib_blocks(self):
        session = dfu_libusb.Session.__new__(dfu_libusb.Session)
        session.transfer_size, session.queue_capable = 32768, True
        session.device = SimpleNamespace(winusb=True)
        self.assertEqual(session.block_size(), 4096)
        session.device = SimpleNamespace(winusb=False)
        self.assertEqual(session.block_size(), 32768)


if __name__ == "__main__":
    unittest.main()
