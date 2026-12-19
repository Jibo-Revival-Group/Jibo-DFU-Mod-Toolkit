# WinUSB on Windows (`firmware/winusb.patch`, never run on a robot)

Windows has no driver for the RAM loader's `USB download gadget` (0955:701a), so Device Manager shows
Code 28. BEep opened it through UsbDk, and UsbDk's redirect of a driverless device cycles the port
(daynix/UsbDk#124): dfu-util then fails with `LIBUSB_ERROR_OTHER` or hangs. With this patch the loader
describes itself with Microsoft OS 2.0 descriptors and Windows 8.1 and later bind their built-in WinUSB
driver to it by themselves, with no INF and no driver install.

## What the loader sends

- Device descriptor: `bcdUSB` 0x0201 (Windows only reads a BOS from 2.01 up) and `bcdDevice` 0x1221
  instead of 0x0221. Windows caches "this device has no MS OS descriptor" per VID/PID/bcdDevice under
  `HKLM\SYSTEM\CurrentControlSet\Control\usbflags`, so a new bcdDevice makes PCs that saw the old
  loader ask again (and gives it new hardware IDs, so PnP searches for a driver again).
- `GET_DESCRIPTOR(BOS)`: a 33-byte BOS with one platform capability,
  `{D8DD60DF-4589-4CC7-9CD2-659D9E648A9F}`, `dwWindowsVersion` 0x06030000, the set's length, vendor code
  0x4A, no alternate enumeration. composite.c used to stall this request.
- Vendor request `C0 4A 0000 0007` (MS_OS_20_DESCRIPTOR_INDEX), answered in `composite_setup` before any
  function sees it: the descriptor set.
  - One interface (the shipping loader): set header + compatible ID `WINUSB` + registry property
    `DeviceInterfaceGUIDs` (REG_MULTI_SZ) `{8608ec8f-5483-4a68-9455-943be278c1dd}`, 162 bytes.
  - More interfaces (the fast-read loader: DFU 0, bulk 1): set header + configuration subset (index 0) +
    one function subset per interface, each with the same two features, 338 bytes for two. Windows loads
    `usbccgp` for the composite device and WinUSB for each function.
  - The interface count is the first configuration's, read at request time (Windows asks before
    SET_CONFIGURATION); a fast-read loader whose bulk interface failed to bind gets the one-interface set.

MS OS 1.0 descriptors (string 0xEE) were not used: 2.0 covers Windows 8.1, 10 and 11 and describes
composite functions without the extended-properties OS feature requests.

Nothing else changes: DFU requests, alternates, the 32 KiB DFU buffer and the fast-read interface behave
as before. `tests/test_winusb.py` compiles `jibo_winusb.c` out of the patch and checks both layouts
against the spec.

## Host side

- libusb's WinUSB backend refuses control transfers over 4 KiB, so DFU over WinUSB uses 4 KiB blocks
  (the queue loader accepts any power of two; dfu-util already does this on Linux).
- WinUSB can't signal a USB reset, which the loader waits for after `dfu-util -e -R` to reboot, so that
  one command runs with `JIBO_USB_BACKEND=usbdk`.
- WinUSB numbers USB paths differently from UsbDk, whose listing the toolkit and ShofEL use, so on
  WinUSB a port is matched by its hub port number.
- A loader without these descriptors still has no driver: every DFU-stage open tries WinUSB first and
  falls back to UsbDk, which is the old behaviour.
