import contextlib
import ctypes
import io
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import jibo_dfu as toolkit
import jibo_dfu_bounded as bounded
import jibo_dfu_libusb as libusb
import jibo_dfu_pipeline as pipeline
from test_dfu_pipeline import FakeDeviceNode, FakeUbootDfu, pattern


_ERROR_PIPE = -9
_ERROR_ACCESS = -3
_ERROR_NOT_SUPPORTED = -12
_STALL = 4


def _store_pointer(reference, address):
    """Write address into the pointer variable passed as ctypes.byref(variable)."""
    ctypes.cast(ctypes.addressof(reference._obj), ctypes.POINTER(ctypes.c_void_p))[0] = address


class FakeLibusb:
    """The libusb-1.0 calls jibo_dfu_libusb makes, backed by a fake U-Boot DFU device.

    Queued transfers complete one per event-handling call, in FIFO order, through
    the real ctypes callback stored in each libusb_transfer.
    """

    def __init__(self, node, claim_rc=0, submit_rc=0, present=True):
        self.node = node
        self.claim_rc = claim_rc
        self.submit_rc = submit_rc
        self.present = present
        self.calls = []
        self.queue = []
        self.cancelled = []
        self.allocated = {}
        self.max_outstanding = 0
        self._device = bounded._Device()
        self._handle = bounded._Handle()
        self._list = (bounded._DeviceP * 1)(ctypes.pointer(self._device))

    def libusb_init(self, reference):
        _store_pointer(reference, ctypes.addressof(self._handle))  # any non-NULL context
        self.calls.append("init")
        return 0

    def libusb_exit(self, _context):
        self.calls.append("exit")

    def libusb_get_device_list(self, _context, reference):
        _store_pointer(reference, ctypes.addressof(self._list))
        return 1 if self.present else 0

    def libusb_free_device_list(self, _devices, unref):
        self.calls.append(("free_list", unref))

    def libusb_get_device_descriptor(self, _device, reference):
        reference._obj.idVendor, reference._obj.idProduct = bounded.VID, bounded.PID
        return 0

    def libusb_get_bus_number(self, _device):
        return 1

    def libusb_get_port_numbers(self, _device, numbers, _size):
        numbers[0] = 1
        return 1

    def libusb_open(self, _device, reference):
        _store_pointer(reference, ctypes.addressof(self._handle))
        self.calls.append("open")
        return 0

    def libusb_close(self, _handle):
        self.calls.append("close")

    def libusb_get_configuration(self, _handle, reference):
        reference._obj.value = 1
        return 0

    def libusb_claim_interface(self, _handle, interface):
        self.calls.append(("claim", interface))
        return self.claim_rc

    def libusb_release_interface(self, _handle, interface):
        self.calls.append(("release", interface))
        return 0

    def libusb_set_interface_alt_setting(self, _handle, interface, setting):
        self.calls.append(("alt", interface, setting))
        return 0

    def libusb_control_transfer(self, _handle, request_type, request, value, index, buffer,
                                length, _timeout):
        if request == 0x06 and value >> 8 in (1, 2):
            raw = self.node.descriptors()
            response = raw[:18] if value >> 8 == 1 else raw[18:]
        else:
            try:
                response = self.node.control(request_type, request, value, index, length,
                                             bytes(buffer[:length]))
            except pipeline.DfuTransferError:
                return _ERROR_PIPE
        if not request_type & 0x80:
            return length
        response = response[:length]
        ctypes.memmove(buffer, response, len(response))
        return len(response)

    def libusb_alloc_transfer(self, _iso_packets):
        transfer = libusb._Transfer()
        self.allocated[ctypes.addressof(transfer)] = transfer
        return ctypes.pointer(transfer)

    def libusb_free_transfer(self, pointer):
        del self.allocated[ctypes.addressof(pointer.contents)]

    def libusb_submit_transfer(self, pointer):
        if self.submit_rc:
            return self.submit_rc
        self.queue.append(pointer.contents)
        self.max_outstanding = max(self.max_outstanding, len(self.queue))
        return 0

    def libusb_cancel_transfer(self, pointer):
        for transfer in self.queue:
            if ctypes.addressof(transfer) == ctypes.addressof(pointer.contents):
                self.queue.remove(transfer)
                transfer.status = 3
                self.cancelled.append(transfer)
                return 0
        return -5

    def libusb_handle_events_timeout_completed(self, _context, _timeout, _completed):
        if self.cancelled:
            transfer = self.cancelled.pop(0)
        elif self.queue:
            transfer = self.queue.pop(0)
            raw = ctypes.string_at(transfer.buffer, transfer.length)
            request_type, request, value, _index, length = pipeline._SETUP.unpack(raw[:8])
            response = self.node.device.control(request_type, request, value, length, raw[8:])
            if response is None:
                transfer.status, transfer.actual_length = _STALL, 0
            else:
                transfer.status = 0
                if request_type & 0x80:
                    ctypes.memmove(transfer.buffer + 8, response, len(response))
                    transfer.actual_length = len(response)
                else:
                    transfer.actual_length = length
        else:
            return 0
        transfer.callback(ctypes.addressof(transfer))
        return 0

    @staticmethod
    def libusb_error_name(code):
        return "LIBUSB_ERROR_{}".format(-code).encode("ascii")

    def idle(self):
        return not self.queue and not self.cancelled and not self.allocated


def make_lib(content, names=("jibo-dfu-v1", "var"), transfer_size=32768, **options):
    node = FakeDeviceNode(list(names), transfer_size=transfer_size)
    node.device = FakeUbootDfu(content, buffer_size=transfer_size,
                               honor_length=pipeline.QUEUE_MARKER in names)
    return FakeLibusb(node, **options)


def session_class(lib):
    return lambda port, alternate: libusb.Session(
        port, alternate, opener=lambda path: libusb.LibusbDevice(path, lib=lib))


class LibusbTransferTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_upload_queues_requests_and_matches_the_usbfs_sequence(self):
        content = pattern(5 * 32768 + 100)
        lib = make_lib(content)
        destination = self.directory / "var.img"

        count, block_size = pipeline.upload("1-1", "var", destination, len(content), depth=4,
                                            session_class=session_class(lib))

        self.assertEqual((count, block_size), (len(content), 32768))
        self.assertEqual(destination.read_bytes(), content)
        uploads = [value for request, value, _length in lib.node.device.requests
                   if request == pipeline._DFU_UPLOAD]
        self.assertEqual(uploads, list(range(6)))
        self.assertEqual(lib.max_outstanding, 4)
        self.assertEqual(lib.node.device.state, 2)
        self.assertEqual(lib.calls[-3:], [("release", 0), "close", "exit"])
        self.assertIn(("alt", 0, 1), lib.calls)
        self.assertTrue(lib.idle())

    def test_queue_loader_download_keeps_block_order_and_manifests(self):
        content = pattern(9 * 32768 + 512)
        lib = make_lib(bytes(len(content)), names=("var", pipeline.QUEUE_MARKER))
        lib.node.device.drain_size = 4 * 32768
        source = self.directory / "var.img"
        source.write_bytes(content)

        sent, _block = pipeline.download("1-1", "var", source,
                                         session_class=session_class(lib))

        self.assertEqual(sent, len(content))
        self.assertEqual(bytes(lib.node.device.medium), content)
        self.assertEqual(lib.node.device.written_blocks, list(range(10)))
        self.assertEqual(lib.max_outstanding, 2 * pipeline.DEFAULT_WRITE_DEPTH)
        self.assertTrue(lib.idle())

    def test_stall_cancels_queue_and_reports_like_usbfs(self):
        content = pattern(20 * 32768)
        lib = make_lib(content)
        original = lib.node.device.control

        def stall_block_3(request_type, request, value, length, payload):
            if request == pipeline._DFU_UPLOAD and value == 3:
                lib.node.device.state = 10
                return None
            return original(request_type, request, value, length, payload)
        lib.node.device.control = stall_block_3

        with self.assertRaisesRegex(pipeline.DfuTransferError, "DFU_UPLOAD block 3 stalled"):
            pipeline.upload("1-1", "var", self.directory / "var.img", len(content), depth=8,
                            session_class=session_class(lib))

        self.assertFalse((self.directory / "var.img").exists())
        self.assertEqual(lib.node.device.state, 2)  # the recovery note's DFU_CLRSTATUS ran
        self.assertTrue(lib.idle())
        self.assertEqual(lib.calls[-2:], ["close", "exit"])


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def run_main(self, argv, lib=None, load_error=None):
        output = io.StringIO()
        loader = patch.object(libusb, "_load", side_effect=load_error,
                              return_value=lib)
        with loader, patch.object(libusb.os, "execv") as execv, \
                patch.object(libusb.subprocess, "call", return_value=0) as call, \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            result = pipeline.main(argv)
        return result, output.getvalue(), execv, call

    def test_claim_failure_reads_with_dfu_util_at_the_prefix_size(self):
        lib = make_lib(pattern(4 * 32768), claim_rc=_ERROR_ACCESS)
        destination = self.directory / "a.img"

        _result, output, execv, _call = self.run_main(
            ["--libusb-fallback", "/tools/dfu-util", "-d", "0955:701a", "--path", "1-1",
             "-a", "var", "-U", str(destination), "-Z", str(4 * 32768), "--prefix", "1000"], lib)

        execv.assert_called_once_with("/tools/dfu-util", [
            "/tools/dfu-util", "-d", "0955:701a", "--path", "1-1", "-a", "var",
            "-U", str(destination), "-Z", "1000"])
        self.assertIn("Could not claim the DFU interface; close any other DFU tool: "
                      "LIBUSB_ERROR_3); using dfu-util instead.", output)
        self.assertFalse(destination.exists())
        self.assertEqual(lib.calls[-2:], ["close", "exit"])

    def test_async_submit_failure_writes_with_dfu_util(self):
        lib = make_lib(bytes(4 * 32768), submit_rc=_ERROR_NOT_SUPPORTED)
        source = self.directory / "var.img"
        source.write_bytes(pattern(4 * 32768))

        _result, output, execv, _call = self.run_main(
            ["--libusb-fallback", "/tools/dfu-util", "--path", "1-1", "-a", "var",
             "-D", str(source)], lib)

        execv.assert_called_once_with("/tools/dfu-util", [
            "/tools/dfu-util", "-d", "0955:701a", "--path", "1-1", "-a", "var", "-D", str(source)])
        self.assertIn("Could not queue a DFU control transfer: LIBUSB_ERROR_12", output)
        self.assertEqual(bytes(lib.node.device.medium), bytes(4 * 32768))
        self.assertTrue(lib.idle())

    def test_windows_fallback_waits_for_dfu_util_and_returns_its_code(self):
        args = SimpleNamespace(device="0955:701a", path="1-1", alt="var", upload=None,
                               download="C:\\x\\var.img")
        with patch.object(libusb.os, "name", "nt"), patch.object(libusb.os, "execv") as execv, \
                patch.object(libusb.subprocess, "call", return_value=74) as call, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(libusb.run_dfu_util("dfu-util.exe", args, "test"), 74)
        execv.assert_not_called()
        call.assert_called_once_with(["dfu-util.exe", "-d", "0955:701a", "--path", "1-1",
                                      "-a", "var", "-D", "C:\\x\\var.img"])

    def test_missing_libusb_and_missing_device_fall_back(self):
        for lib, error in ((None, bounded.BoundedDfuError("Could not load libusb-1.0.")),
                           (make_lib(b"", present=False), None)):
            _result, output, execv, _call = self.run_main(
                ["--libusb-fallback", "/tools/dfu-util", "--path", "1-1", "-a", "var",
                 "-U", str(self.directory / "v.img"), "-Z", "4096"], lib, error)
            execv.assert_called_once()
            self.assertIn("using dfu-util instead", output)

    def test_working_libusb_transfer_does_not_run_dfu_util(self):
        content = pattern(3 * 32768 + 7)
        lib = make_lib(content)
        destination = self.directory / "var.img"

        result, output, execv, call = self.run_main(
            ["--libusb-fallback", "/tools/dfu-util", "--path", "1-1", "-a", "var",
             "-U", str(destination), "-Z", str(len(content))], lib)

        self.assertEqual(result, 0)
        execv.assert_not_called()
        call.assert_not_called()
        self.assertIn("Received a total of {} bytes".format(len(content)), output)
        self.assertEqual(destination.read_bytes(), content)

    def test_without_the_flag_errors_are_not_retried(self):
        with patch.object(pipeline, "upload", side_effect=pipeline.DfuTransferError("boom")), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            result = pipeline.main(["--path", "1-1", "-a", "var", "-U", "x", "-Z", "1"])
        self.assertEqual((result, errors.getvalue().strip()), (1, "Error: boom"))


class SelectionHookTests(unittest.TestCase):
    def argv(self, platform, usbfs):
        with patch.object(toolkit.sys, "platform", platform), \
                patch.object(toolkit, "_usbfs_available", return_value=usbfs), \
                patch.dict(os.environ, {"JIBO_DFU_TRANSFER": "pipelined"}):
            return toolkit._partition_transfer_argv("dfu-util", "1-1", "var", "-D",
                                                    Path("/tmp/var.img"))

    def test_windows_and_mac_use_the_libusb_helper(self):
        for platform in ("win32", "darwin"):
            self.assertEqual(self.argv(platform, False)[1:4],
                             [str(toolkit.PIPELINE_HELPER), "--libusb-fallback", "dfu-util"])

    def test_linux_keeps_usbfs_or_plain_dfu_util(self):
        self.assertNotIn("--libusb-fallback", self.argv("linux", True))
        self.assertEqual(self.argv("linux", False)[0], "dfu-util")

    def test_dfu_util_mode_skips_the_helper_on_windows(self):
        with patch.object(toolkit.sys, "platform", "win32"), \
                patch.object(toolkit, "_usbfs_available", return_value=False), \
                patch.dict(os.environ, {"JIBO_DFU_TRANSFER": "dfu-util"}):
            argv = toolkit._partition_transfer_argv("dfu-util", "1-1", "var", "-D", "x")
        self.assertEqual(argv[0], "dfu-util")


def _real_libusb():
    try:
        return libusb._load()
    except (bounded.BoundedDfuError, pipeline.DfuTransferError):
        return None


@unittest.skipIf(_real_libusb() is None, "libusb-1.0 is not installed")
class RealLibusbBindingTests(unittest.TestCase):
    """Exercise the ctypes binding against the host's libusb without a robot attached."""

    def test_init_enumerate_transfer_events_and_exit(self):
        lib = libusb._load()
        context = ctypes.c_void_p()
        self.assertEqual(lib.libusb_init(ctypes.byref(context)), 0)
        try:
            devices = ctypes.POINTER(bounded._DeviceP)()
            count = lib.libusb_get_device_list(context, ctypes.byref(devices))
            self.assertGreaterEqual(count, 0)
            lib.libusb_free_device_list(devices, 1)
            transfer = lib.libusb_alloc_transfer(0)
            self.assertTrue(transfer)
            transfer.contents.callback = libusb._Callback(lambda _pointer: None)
            lib.libusb_free_transfer(transfer)
            timeout = libusb._Timeval(0, 0)
            self.assertEqual(lib.libusb_handle_events_timeout_completed(
                context, ctypes.byref(timeout), None), 0)
        finally:
            lib.libusb_exit(context)

    def test_missing_robot_runs_dfu_util_from_the_helper_script(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "dfu-util"
            fake.write_text("#!/bin/sh\necho fake-dfu-util \"$@\"\n")
            fake.chmod(0o755)
            helper = Path(pipeline.__file__).resolve()
            result = subprocess.run(
                [sys.executable, str(helper), "--libusb-fallback", str(fake), "--path", "250-7",
                 "-a", "var", "-U", str(Path(directory) / "v.img"), "-Z", "4096"],
                capture_output=True, text=True, timeout=60,
                env=dict(os.environ, PYTHONPATH=str(helper.parent)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No Jibo DFU device was found on USB port 250-7", result.stdout)
        self.assertIn("fake-dfu-util -d 0955:701a --path 250-7 -a var -U", result.stdout)


if __name__ == "__main__":
    unittest.main()
