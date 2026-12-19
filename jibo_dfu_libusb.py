"""Queued DFU transfers through libusb-1.0's async API, for Windows and macOS.

jibo_dfu_pipeline queues control transfers through Linux usbfs. This module
gives its _Session the same device interface (descriptors, claim, control,
submit, discard, reap, wait, close) on top of libusb, so the request order,
status checks, abort handling and error messages stay the pipeline's own.

libusb is loaded the way jibo_dfu_bounded loads it, so Windows uses the UsbDk
backend that BEep installs. Linux keeps usbfs: libusb's Linux backend refuses
control transfers larger than 4 KiB.

If anything here fails, run_dfu_util() hands the same transfer to dfu-util.
"""

from __future__ import annotations

import collections
import ctypes
import errno
import os
import subprocess
import sys
import time

import jibo_dfu_bounded as bounded
import jibo_dfu_pipeline as pipeline


_LIBUSB_ERROR_NOT_FOUND = -5
_LIBUSB_TRANSFER_TYPE_CONTROL = 0
_LIBUSB_TRANSFER_TYPE_BULK = 2
# libusb_transfer_status -> the negative errno usbfs reports, so the pipeline's messages match.
_TRANSFER_STATUS = {0: 0, 1: -errno.EIO, 2: -errno.ETIMEDOUT, 3: -errno.ENOENT,
                    4: -errno.EPIPE, 5: -errno.ENODEV, 6: -errno.EOVERFLOW}

# shortcut: CFUNCTYPE matches LIBUSB_CALL only on 64-bit Windows (BEep ships x64); 32-bit needs WINFUNCTYPE.
_Callback = ctypes.CFUNCTYPE(None, ctypes.c_void_p)


class _Transfer(ctypes.Structure):
    """struct libusb_transfer without its (unused) isochronous packet array."""
    _fields_ = [
        ("dev_handle", ctypes.c_void_p),
        ("flags", ctypes.c_uint8),
        ("endpoint", ctypes.c_ubyte),
        ("type", ctypes.c_ubyte),
        ("timeout", ctypes.c_uint),
        ("status", ctypes.c_int),
        ("length", ctypes.c_int),
        ("actual_length", ctypes.c_int),
        ("callback", _Callback),
        ("user_data", ctypes.c_void_p),
        ("buffer", ctypes.c_void_p),
        ("num_iso_packets", ctypes.c_int),
    ]


class _Timeval(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]


def _load(usbdk=True):
    lib = bounded._load_libusb(usbdk)
    try:
        for name, restype, argtypes in (
                ("libusb_get_configuration", ctypes.c_int,
                 [bounded._HandleP, ctypes.POINTER(ctypes.c_int)]),
                ("libusb_alloc_transfer", ctypes.POINTER(_Transfer), [ctypes.c_int]),
                ("libusb_free_transfer", None, [ctypes.POINTER(_Transfer)]),
                ("libusb_submit_transfer", ctypes.c_int, [ctypes.POINTER(_Transfer)]),
                ("libusb_cancel_transfer", ctypes.c_int, [ctypes.POINTER(_Transfer)]),
                ("libusb_handle_events_timeout_completed", ctypes.c_int,
                 [ctypes.c_void_p, ctypes.POINTER(_Timeval), ctypes.POINTER(ctypes.c_int)])):
            function = getattr(lib, name)
            function.restype, function.argtypes = restype, argtypes
    except AttributeError as exc:
        raise pipeline.DfuTransferError("This libusb lacks the async transfer API: {}".format(exc))
    return lib


class LibusbDevice:
    """One Jibo DFU device, found by its bus-port path, with queued control transfers."""

    def __init__(self, port, lib=None):
        self.context = ctypes.c_void_p()
        self.handle = bounded._HandleP()
        self._transfers = {}    # urb address -> libusb transfer
        self._urbs = {}         # urb address -> pipeline _Urb
        self._pending = set()
        self._completed = collections.deque()
        self._retained = []
        self._callback = _Callback(self._complete)
        backends = (True,) if lib is not None else bounded.dfu_backends()
        for attempt, usbdk in enumerate(backends, 1):
            self.lib = lib if lib is not None else _load(usbdk)
            self.winusb = not usbdk     # WinUSB refuses control transfers over 4 KiB
            try:
                self._open(port)
                return
            except BaseException as exc:
                self.close()
                if attempt == len(backends) or not isinstance(exc, Exception):
                    raise

    def _open(self, port):
        self._check(self.lib.libusb_init(ctypes.byref(self.context)), "Could not initialize libusb")
        device_list = ctypes.POINTER(bounded._DeviceP)()
        try:
            count = self.lib.libusb_get_device_list(self.context, ctypes.byref(device_list))
            self._check(count, "Could not list USB devices")
            device = bounded._find_device(self.lib, device_list, count, port, self.winusb)
            self._check(self.lib.libusb_open(device, ctypes.byref(self.handle)),
                        "Could not open Jibo DFU device on port {}".format(port))
        finally:
            if device_list:
                self.lib.libusb_free_device_list(device_list, 1)

    def _check(self, rc, label, allowed=()):
        if rc < 0 and rc not in allowed:
            raise pipeline.DfuTransferError("{}: {}".format(label, bounded._error_text(self.lib, rc)))
        return rc

    def configuration(self):
        value = ctypes.c_int()
        self._check(self.lib.libusb_get_configuration(self.handle, ctypes.byref(value)),
                    "Could not read the active USB configuration")
        return value.value

    def descriptors(self):
        """Return the device descriptor followed by every configuration descriptor, as usbfs does."""
        label = "Could not read the USB descriptors"
        device = self.control(0x80, 0x06, 0x0100, 0, 18, label=label)
        data = bytearray(device)
        for index in range(device[17] if len(device) == 18 else 0):
            header = self.control(0x80, 0x06, 0x0200 | index, 0, 9, label=label)
            total = header[2] | header[3] << 8 if len(header) >= 4 else 0
            data += self.control(0x80, 0x06, 0x0200 | index, 0, total, label=label) if total else header
        return bytes(data)

    def claim(self, interface):
        self._check(self.lib.libusb_claim_interface(self.handle, interface),
                    "Could not claim the DFU interface; close any other DFU tool")

    def release(self, interface):
        self._check(self.lib.libusb_release_interface(self.handle, interface),
                    "Could not release the DFU interface")

    def set_interface(self, interface, setting):
        self._check(self.lib.libusb_set_interface_alt_setting(self.handle, interface, setting),
                    "Could not select the DFU alternate setting")

    def control(self, request_type, request, value, index, length=0, data=b"",
                label="USB control transfer failed"):
        """Run one small control transfer; return IN bytes or the OUT byte count."""
        size = length if request_type & 0x80 else len(data)
        buffer = (ctypes.c_ubyte * max(size, 1))()
        if data:
            ctypes.memmove(buffer, data, len(data))
        count = self._check(self.lib.libusb_control_transfer(
            self.handle, request_type, request, value, index, buffer, size,
            int(pipeline.TRANSFER_TIMEOUT_SECONDS * 1000)), label)
        return bytes(buffer[:count]) if request_type & 0x80 else count

    def _complete(self, pointer):
        transfer = ctypes.cast(pointer, ctypes.POINTER(_Transfer)).contents
        address = transfer.user_data
        urb = self._urbs[address]
        urb.status = _TRANSFER_STATUS.get(transfer.status, -errno.EIO)
        urb.actual_length = transfer.actual_length
        self._pending.discard(address)
        self._completed.append(address)

    def submit(self, urb, endpoint=0, transfer_type=_LIBUSB_TRANSFER_TYPE_CONTROL):
        address = ctypes.addressof(urb)
        transfer = self._transfers.get(address)
        if transfer is None:
            transfer = self.lib.libusb_alloc_transfer(0)
            if not transfer:
                raise pipeline.DfuTransferError("Could not allocate a libusb transfer")
            self._transfers[address] = transfer
            self._urbs[address] = urb
        item = transfer.contents
        item.dev_handle = ctypes.cast(self.handle, ctypes.c_void_p)
        item.flags = 0
        item.endpoint = endpoint
        item.type = transfer_type
        item.timeout = int(pipeline.TRANSFER_TIMEOUT_SECONDS * 1000)
        item.length = urb.buffer_length
        item.buffer = urb.buffer
        item.callback = self._callback
        item.user_data = address
        self._check(self.lib.libusb_submit_transfer(transfer), "Could not queue a DFU control transfer")
        self._pending.add(address)

    def discard(self, urb):
        address = ctypes.addressof(urb)
        if address in self._pending:
            # NOT_FOUND means the transfer already completed and waits to be reaped.
            self._check(self.lib.libusb_cancel_transfer(self._transfers[address]),
                        "Could not cancel a DFU control transfer", (_LIBUSB_ERROR_NOT_FOUND,))

    def reap(self):
        """Return the address of one completed transfer, or None if none is ready."""
        if not self._completed:
            self.wait(0)
        return self._completed.popleft() if self._completed else None

    def wait(self, seconds):
        timeout = _Timeval(int(seconds), int(seconds % 1 * 1000000))
        self._check(self.lib.libusb_handle_events_timeout_completed(
            self.context, ctypes.byref(timeout), None), "Could not collect a DFU control transfer")

    def retain(self, item):
        self._retained.append(item)

    def close(self):
        if self.handle:
            for address in list(self._pending):
                self.lib.libusb_cancel_transfer(self._transfers[address])
            deadline = time.monotonic() + pipeline.CANCEL_GRACE_SECONDS
            while self._pending and time.monotonic() < deadline:
                try:
                    self.wait(0.1)
                except pipeline.DfuTransferError:
                    break
            if self._pending:
                # libusb may still write into these buffers, so leak them and the handle.
                return
            for transfer in self._transfers.values():
                self.lib.libusb_free_transfer(transfer)
            self._transfers.clear()
            self.lib.libusb_close(self.handle)
            self.handle = bounded._HandleP()
        if self.context:
            self.lib.libusb_exit(self.context)
            self.context = ctypes.c_void_p()
        self._retained.clear()


class Session(pipeline._Session):
    """The pipeline's session, opened by libusb bus-port path instead of sysfs."""

    def __init__(self, port, alternate, opener=LibusbDevice):
        super().__init__(port, alternate, opener=opener)

    def _open(self):
        device = self.opener(self.port)
        try:
            return device, device.configuration()
        except BaseException:
            device.close()
            raise

    def block_size(self, requested=None):
        # libusb's WinUSB backend refuses control transfers over 4 KiB; queue loaders take smaller blocks.
        if requested is None and getattr(self.device, "winusb", False) and self.transfer_size > 4096:
            requested = 4096
        return super().block_size(requested)


def run_dfu_util(dfu_util, args, reason):
    """Run the transfer described by the helper's arguments with dfu-util instead."""
    print("Fast USB transfer unavailable ({}); using dfu-util instead.".format(reason), flush=True)
    argv = [dfu_util, "-d", args.device, "--path", args.path, "-a", args.alt]
    if args.upload:
        size = args.upload_size if args.prefix is None else args.prefix
        argv += ["-U", str(args.upload), "-Z", str(size)]
    else:
        argv += ["-D", str(args.download)]
    sys.stdout.flush()
    if os.name == "posix":
        # Same process, so the caller's timeout kill still reaches dfu-util.
        os.execv(dfu_util, argv)
    # shortcut: a Windows timeout kill of this helper orphans dfu-util; use a job object if that bites.
    return subprocess.call(argv)
