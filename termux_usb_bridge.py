"""Bridge a CH340, CP210x or FT232R USB-UART chip into a TCP socket, for Termux
without root.

catsub2 itself needs no changes to use this: point Settings -> port at
"socket://127.0.0.1:9001" (or whatever --port prints) - pyserial supports
that URL scheme natively.

A pty (the first version of this script) does not work here: its slave
node is owner-only, and chmod()-ing it open is blocked outright on Android
(confirmed on hardware - EACCES even on a file this same process just
created). A plain TCP socket on localhost has no file-permission layer at
all, so it does not matter that termux-usb -e may run this script under a
different app UID than the one catsub2 runs as.

Why this exists: an unrooted Android app cannot open /dev/ttyUSB0 or
/dev/bus/usb/... directly - only `termux-usb` (part of termux-api) can, by
asking Android's UsbManager for permission and handing the caller an
already-open file descriptor. From there, pyserial cannot do anything with
a bare fd - it expects to open a device path itself - and pyusb's own
support for wrapping an existing fd (pyusb#287) is still an unmerged draft.
So this talks to libusb directly via ctypes, using the real (mainline,
no fork needed) libusb_wrap_sys_device() to turn that fd into a usable
libusb device handle, then reimplements just enough of the CH340/CP210x/FT232R
vendor protocol (control + bulk transfers) to move bytes - all based on the
Linux kernel's own ch341.c/cp210x.c drivers, not reverse engineering.

Usage (Termux, after `pkg install termux-api libusb` + the Termux:API app
+ `termux-usb -l` to find the device path):

    termux-usb -e "python3 termux_usb_bridge.py --chip cp210x --baud 250000 --fd" \\
        /dev/bus/usb/001/002

termux-usb appends the granted fd as the final argument of that command, so
the trailing "--fd" above is intentional - it becomes "--fd <number>". The
bridge then prints the socket URL to use (e.g.
"socket: socket://127.0.0.1:9001") and relays bytes for one connection at a
time until interrupted (Ctrl-C) or the device disappears - catsub2 can be
stopped and restarted against the same running bridge.

Untested on real hardware as written - the protocol constants are transcribed
from the kernel sources, but libusb-over-Termux specifics (endpoint
addresses, timing) can only really be confirmed on a phone.
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import os
import socket
import struct
import sys
import threading
import time

LOG_PATH = "/data/data/com.termux/files/usr/tmp/termux_usb_bridge.log"

LIBUSB_OPTION_NO_DEVICE_DISCOVERY = 2
USB_DESC_TYPE_CONFIG = 0x02
USB_DESC_TYPE_INTERFACE = 0x04
USB_DESC_TYPE_ENDPOINT = 0x05
USB_ENDPOINT_DIR_IN = 0x80
USB_ENDPOINT_TYPE_MASK = 0x03
USB_ENDPOINT_TYPE_BULK = 0x02


_log_fh = None


def log(msg: str) -> None:
    """Writes to both stdout and LOG_PATH. termux-usb -e's stdout forwarding to
    the terminal has proven unreliable in practice (seen live only via stderr,
    and only right as the process exits) - the log file is the thing to trust;
    `tail -f` it from another Termux session while the bridge runs."""
    global _log_fh
    line = f"[bridge] {msg}"
    print(line, flush=True)
    if _log_fh is None:
        _log_fh = open(LOG_PATH, "a", buffering=1)
    _log_fh.write(line + "\n")
    _log_fh.flush()


def _load_libusb() -> ctypes.CDLL:
    candidates = [ctypes.util.find_library("usb-1.0")]
    candidates += [
        "libusb-1.0.so", "libusb-1.0.so.0",
        "/data/data/com.termux/files/usr/lib/libusb-1.0.so",
        "/data/data/com.termux/files/usr/lib/libusb-1.0.so.0",
    ]
    for name in candidates:
        if not name:
            continue
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    raise RuntimeError("libusb not found - run: pkg install libusb")


class LibUsb:
    """Just the handful of libusb calls this bridge needs."""

    def __init__(self) -> None:
        lib = _load_libusb()
        self.lib = lib
        lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        lib.libusb_init.restype = ctypes.c_int
        lib.libusb_exit.argtypes = [ctypes.c_void_p]
        lib.libusb_set_option.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_set_option.restype = ctypes.c_int
        lib.libusb_wrap_sys_device.argtypes = [
            ctypes.c_void_p, ctypes.c_ssize_t, ctypes.POINTER(ctypes.c_void_p)]
        lib.libusb_wrap_sys_device.restype = ctypes.c_int
        lib.libusb_close.argtypes = [ctypes.c_void_p]
        lib.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_claim_interface.restype = ctypes.c_int
        lib.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_control_transfer.argtypes = [
            ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8, ctypes.c_uint16,
            ctypes.c_uint16, ctypes.c_char_p, ctypes.c_uint16, ctypes.c_uint,
        ]
        lib.libusb_control_transfer.restype = ctypes.c_int
        lib.libusb_bulk_transfer.argtypes = [
            ctypes.c_void_p, ctypes.c_uint8, ctypes.c_char_p, ctypes.c_int,
            ctypes.POINTER(ctypes.c_int), ctypes.c_uint,
        ]
        lib.libusb_bulk_transfer.restype = ctypes.c_int

        # Must be set on the NULL/default context, before libusb_init() - it
        # controls what libusb_init() itself does, not something to flip
        # after the fact. Without it, libusb_init() scans the bus on its own
        # and fails outright, since Termux has no permission to list it.
        lib.libusb_set_option(None, LIBUSB_OPTION_NO_DEVICE_DISCOVERY)
        self.ctx = ctypes.c_void_p()
        _check(lib.libusb_init(ctypes.byref(self.ctx)), "libusb_init")

    def wrap(self, fd: int) -> ctypes.c_void_p:
        handle = ctypes.c_void_p()
        _check(self.lib.libusb_wrap_sys_device(self.ctx, fd, ctypes.byref(handle)),
               "libusb_wrap_sys_device")
        return handle

    def control_out(self, handle, req_type: int, request: int, value: int,
                     index: int, data: bytes = b"") -> int:
        buf = ctypes.create_string_buffer(data, len(data)) if data else None
        return _check(self.lib.libusb_control_transfer(
            handle, req_type, request, value, index, buf, len(data), 1000),
            "control_out")

    def control_in(self, handle, req_type: int, request: int, value: int,
                    index: int, length: int) -> bytes:
        buf = ctypes.create_string_buffer(length)
        n = _check(self.lib.libusb_control_transfer(
            handle, req_type, request, value, index, buf, length, 1000),
            "control_in")
        return buf.raw[:n]

    def bulk_out(self, handle, ep: int, data: bytes, timeout_ms: int = 1000) -> int:
        buf = ctypes.create_string_buffer(data, len(data))
        transferred = ctypes.c_int(0)
        _check(self.lib.libusb_bulk_transfer(
            handle, ep, buf, len(data), ctypes.byref(transferred), timeout_ms),
            "bulk_out", allow=(-7,))  # LIBUSB_ERROR_TIMEOUT: partial writes are fine here
        return transferred.value

    def bulk_in(self, handle, ep: int, length: int, timeout_ms: int = 100) -> bytes:
        buf = ctypes.create_string_buffer(length)
        transferred = ctypes.c_int(0)
        rc = self.lib.libusb_bulk_transfer(
            handle, ep, buf, length, ctypes.byref(transferred), timeout_ms)
        if rc == -7:  # LIBUSB_ERROR_TIMEOUT - no data within the poll window, not an error
            return b""
        _check(rc, "bulk_in")
        return buf.raw[:transferred.value]


def _check(rc: int, what: str, allow: tuple = ()) -> int:
    if rc < 0 and rc not in allow:
        raise RuntimeError(f"{what} failed: libusb error {rc}")
    return rc


def find_bulk_endpoints(usb: LibUsb, handle, interface: int = 0) -> tuple:
    """(bulk_in_ep, bulk_out_ep, bulk_in_max_packet_size) for `interface`, by
    parsing the raw USB configuration descriptor ourselves - avoids depending
    on libusb's parsed struct layout (ctypes Structure fields would have to
    match it exactly). The packet size matters for FTDI chips, which prepend
    a 2-byte status header to every single USB packet, not just every read -
    see ftdi_strip_status_bytes()."""
    raw = usb.control_in(handle, 0x80, 0x06, (USB_DESC_TYPE_CONFIG << 8) | 0, 0, 512)
    if len(raw) < 9:
        raise RuntimeError("config descriptor too short")
    total_len = struct.unpack_from("<H", raw, 2)[0]
    if total_len > len(raw):
        raw = usb.control_in(handle, 0x80, 0x06, (USB_DESC_TYPE_CONFIG << 8) | 0, 0, total_len)

    pos = 0
    current_if = None
    bulk_in = bulk_out = None
    bulk_in_packet_size = 64
    while pos + 2 <= len(raw):
        length = raw[pos]
        if length < 2:
            break
        desc_type = raw[pos + 1]
        if desc_type == USB_DESC_TYPE_INTERFACE and length >= 9:
            current_if = raw[pos + 2]
        elif desc_type == USB_DESC_TYPE_ENDPOINT and length >= 7 and current_if == interface:
            address = raw[pos + 2]
            attrs = raw[pos + 3]
            if (attrs & USB_ENDPOINT_TYPE_MASK) == USB_ENDPOINT_TYPE_BULK:
                if address & USB_ENDPOINT_DIR_IN:
                    bulk_in = address
                    bulk_in_packet_size = struct.unpack_from("<H", raw, pos + 4)[0] or 64
                else:
                    bulk_out = address
        pos += length
    if bulk_in is None or bulk_out is None:
        raise RuntimeError(f"no bulk endpoint pair found on interface {interface}")
    return bulk_in, bulk_out, bulk_in_packet_size


# --------------------------------- CH340 ------------------------------------
# Register addresses, bit values and the divisor search below are transcribed
# from drivers/usb/serial/ch341.c (Linux kernel) - see module docstring.

_CH340_REQ_READ_VERSION = 0x5F
_CH340_REQ_WRITE_REG = 0x9A
_CH340_REQ_SERIAL_INIT = 0xA1
_CH340_REQ_MODEM_CTRL = 0xA4
_CH340_OUT, _CH340_IN = 0x40, 0xC0


def _ch340_divisor(speed: int) -> int:
    speed = max(46, min(3000000, speed))
    clkrate = 48_000_000
    min_rates = (45, 366, 2929, 23437)
    ps = -1
    for candidate in (3, 2, 1, 0):
        if speed > min_rates[candidate]:
            ps = candidate
            break
    if ps < 0:
        raise ValueError(f"baud rate {speed} out of range")
    fact = 1
    clk_div = 1 << (12 - 3 * ps - fact)
    div = clkrate // (clk_div * speed)
    if div < 9 or div > 255:
        div //= 2
        clk_div *= 2
        fact = 0
    if div < 2:
        raise ValueError(f"baud rate {speed} out of range")
    if 16 * clkrate // (clk_div * div) - 16 * speed >= \
            16 * speed - 16 * clkrate // (clk_div * (div + 1)):
        div += 1
    if fact == 1 and div % 2 == 0:
        div //= 2
        fact = 0
    return ((0x100 - div) << 8) | (fact << 2) | ps


def ch340_init(usb: LibUsb, handle, baud: int) -> None:
    version = usb.control_in(handle, _CH340_IN, _CH340_REQ_READ_VERSION, 0, 0, 2)[0]
    usb.control_out(handle, _CH340_OUT, _CH340_REQ_SERIAL_INIT, 0, 0)
    val = _ch340_divisor(baud)
    if version > 0x27:
        val |= 0x80
    usb.control_out(handle, _CH340_OUT, _CH340_REQ_WRITE_REG, 0x1312, val)
    if version >= 0x30:
        lcr = 0x80 | 0x40 | 0x03  # enable RX | enable TX | 8 data bits, 1 stop, no parity
        usb.control_out(handle, _CH340_OUT, _CH340_REQ_WRITE_REG, 0x2518, lcr)
    usb.control_out(handle, _CH340_OUT, _CH340_REQ_MODEM_CTRL, 0xFF9F, 0)  # DTR+RTS on


# -------------------------------- CP210x ------------------------------------
# Likewise transcribed from drivers/usb/serial/cp210x.c.

_CP210X_IFC_ENABLE = 0x00
_CP210X_SET_BAUDRATE = 0x1E
_CP210X_SET_LINE_CTL = 0x03
_CP210X_SET_MHS = 0x07
_CP210X_HOST_TO_IFC = 0x41


def cp210x_init(usb: LibUsb, handle, baud: int, interface: int = 0) -> None:
    usb.control_out(handle, _CP210X_HOST_TO_IFC, _CP210X_IFC_ENABLE, 0x0001, interface)
    usb.control_out(handle, _CP210X_HOST_TO_IFC, _CP210X_SET_BAUDRATE, 0, interface,
                     struct.pack("<I", baud))
    usb.control_out(handle, _CP210X_HOST_TO_IFC, _CP210X_SET_LINE_CTL, 0x0800, interface)
    # DTR+RTS, both asserted and marked as "apply this bit" (WRITE_DTR|WRITE_RTS).
    usb.control_out(handle, _CP210X_HOST_TO_IFC, _CP210X_SET_MHS, 0x0303, interface)


# --------------------------------- FT232R -----------------------------------
# Transcribed from drivers/usb/serial/ftdi_sio.{c,h} (Linux kernel). FTDI
# vendor requests target the device (bmRequestType 0x40), not an interface
# like CP210x's do - there is no per-interface wIndex to thread through.

_FTDI_OUT = 0x40
_FTDI_REQ_RESET = 0
_FTDI_REQ_MODEM_CTRL = 1
_FTDI_REQ_SET_FLOW_CTRL = 2
_FTDI_REQ_SET_BAUDRATE = 3
_FTDI_REQ_SET_DATA = 4
_FTDI_DIVFRAC = (0, 3, 2, 4, 1, 5, 6, 7)


def _ftdi_divisor(baud: int) -> int:
    """24MHz/2 base clock divisor, ftdi_232bm_baud_to_divisor (used by
    FT232R, FT232B, FT2232C and FTX alike) - a 3-bit fractional part packed
    into bits 14-15 (plus bit 16 for the eighth code) via divfrac/divisor3,
    with the two documented special cases for the highest two bauds."""
    divisor3 = round(48_000_000 / (2 * baud))
    divisor = divisor3 >> 3
    divisor |= _FTDI_DIVFRAC[divisor3 & 0x7] << 14
    if divisor == 1:
        divisor = 0
    elif divisor == 0x4001:
        divisor = 1
    return divisor


def ftdi_init(usb: LibUsb, handle, baud: int) -> None:
    usb.control_out(handle, _FTDI_OUT, _FTDI_REQ_RESET, 0, 0)  # 0 = full reset
    divisor = _ftdi_divisor(baud)
    usb.control_out(handle, _FTDI_OUT, _FTDI_REQ_SET_BAUDRATE,
                     divisor & 0xFFFF, (divisor >> 16) & 0xFFFF)
    usb.control_out(handle, _FTDI_OUT, _FTDI_REQ_SET_DATA, 0x0008, 0)  # 8N1
    usb.control_out(handle, _FTDI_OUT, _FTDI_REQ_SET_FLOW_CTRL, 0, 0)  # none
    usb.control_out(handle, _FTDI_OUT, _FTDI_REQ_MODEM_CTRL, 0x0101, 0)  # DTR high
    usb.control_out(handle, _FTDI_OUT, _FTDI_REQ_MODEM_CTRL, 0x0202, 0)  # RTS high
    # DTR and RTS cannot be set in one message (FTDI_SIO_SET_MODEM_CTRL
    # takes exactly one bit pair per call), hence the two calls above.


CHIPS = {"ch340": ch340_init, "cp210x": cp210x_init, "ft232r": ftdi_init}


# ---------------------------------- bridge -----------------------------------

def ftdi_strip_status_bytes(data: bytes, packet_size: int) -> bytes:
    """FTDI chips prepend a 2-byte modem/line status header to every single
    USB packet on the bulk IN endpoint, not just every read - a transfer
    spanning several packets has one header per packet_size-sized chunk (the
    last chunk may be shorter than packet_size, but still carries its own
    2-byte header). Left stripped, this reads as a repeating 1-2 byte
    garbage pattern interleaved with the real data."""
    if packet_size <= 2:
        return data
    out = bytearray()
    for start in range(0, len(data), packet_size):
        out += data[start + 2:start + packet_size]
    return bytes(out)


def run_bridge(usb: LibUsb, handle, bulk_in: int, bulk_out: int, port: int,
              strip_in=None) -> None:
    """Relay bytes between the USB bulk endpoints and a TCP socket on
    localhost - not a pty: a pty slave is owner-only, chmod() to open it up
    is blocked outright on Android (confirmed on hardware, EACCES even on a
    file this same process just created), and termux-usb -e may in any case
    run this under a different app UID than the one catsub2 runs as. A TCP
    socket has no such file-permission layer - any UID can connect to
    127.0.0.1. catsub2's Settings -> port becomes "socket://127.0.0.1:<port>"
    (pyserial supports that URL scheme natively, no code changes needed).

    `strip_in`, when given, is applied to every chunk read from the USB side
    before it goes out to the socket - see ftdi_strip_status_bytes()."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(1)
    bound_port = srv.getsockname()[1]
    log(f"socket: socket://127.0.0.1:{bound_port}")
    log("Set this as catsub2's Settings -> port, then start it in another "
        "session. Ctrl-C here stops the bridge.")

    try:
        while True:
            log(f"waiting for a connection on 127.0.0.1:{bound_port}...")
            conn, addr = srv.accept()
            log(f"connected: {addr}")
            _relay_one(usb, handle, bulk_in, bulk_out, conn, strip_in)
            log("connection closed, waiting for the next one "
                "(Ctrl-C to stop the bridge)...")
    except KeyboardInterrupt:
        log("Ctrl-C received, stopping...")
    finally:
        srv.close()


def _relay_one(usb: LibUsb, handle, bulk_in: int, bulk_out: int,
               conn: socket.socket, strip_in=None) -> None:
    stop = threading.Event()
    conn.settimeout(0.2)

    def from_usb() -> None:
        while not stop.is_set():
            try:
                chunk = usb.bulk_in(handle, bulk_in, 256, timeout_ms=200)
            except RuntimeError as exc:
                log(f"bulk_in error: {exc}")
                stop.set()
                return
            if chunk:
                if strip_in is not None:
                    chunk = strip_in(chunk)
                if not chunk:
                    continue
                try:
                    conn.sendall(chunk)
                except OSError:
                    stop.set()
                    return

    def from_socket() -> None:
        while not stop.is_set():
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                stop.set()
                return
            if not chunk:
                stop.set()
                return
            try:
                usb.bulk_out(handle, bulk_out, chunk)
            except RuntimeError as exc:
                log(f"bulk_out error: {exc}")
                stop.set()
                return

    reader = threading.Thread(target=from_usb, daemon=True)
    writer = threading.Thread(target=from_socket, daemon=True)
    reader.start()
    writer.start()
    try:
        while not stop.is_set():
            time.sleep(0.2)
    finally:
        stop.set()
        # Join before returning (the caller then loops back to accept() and
        # this connection's fds are gone) - both threads poll `stop` at most
        # every 200ms, so this is bounded. Skipping this raced a still-live
        # thread against the next connection/USB teardown, see git log.
        reader.join(timeout=1.0)
        writer.join(timeout=1.0)
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--chip", choices=sorted(CHIPS), required=True)
    ap.add_argument("--baud", type=int, required=True)
    ap.add_argument("--interface", type=int, default=0)
    ap.add_argument("--port", type=int, default=9001,
                     help="TCP port to listen on for catsub2's socket:// connection")
    ap.add_argument("--fd", type=int, required=True,
                     help="appended by `termux-usb -e ... --fd` - do not pass by hand")
    args = ap.parse_args(argv)
    log(f"started, log file is {LOG_PATH}")

    try:
        log("loading libusb and calling libusb_init()...")
        usb = LibUsb()
        log("libusb_init ok, wrapping fd %d..." % args.fd)
        handle = usb.wrap(args.fd)
        log("wrap_sys_device ok, claiming interface %d..." % args.interface)
        try:
            _check(usb.lib.libusb_claim_interface(handle, args.interface), "claim_interface")
            log("interface claimed, reading config descriptor for endpoints...")
            bulk_in, bulk_out, bulk_in_packet_size = find_bulk_endpoints(
                usb, handle, args.interface)
            log(f"endpoints found: in=0x{bulk_in:02x} (packet {bulk_in_packet_size}) "
                f"out=0x{bulk_out:02x}, initializing {args.chip} at {args.baud} baud...")
            CHIPS[args.chip](usb, handle, args.baud)
            log("chip initialized, starting socket bridge...")
            strip_in = None
            if args.chip == "ft232r":
                strip_in = lambda chunk: ftdi_strip_status_bytes(chunk, bulk_in_packet_size)
            run_bridge(usb, handle, bulk_in, bulk_out, args.port, strip_in)
        finally:
            usb.lib.libusb_release_interface(handle, args.interface)
            usb.lib.libusb_close(handle)
            usb.lib.libusb_exit(usb.ctx)
    except BaseException:
        import traceback
        log("FAILED:")
        text = traceback.format_exc()
        print(text, file=sys.stdout, flush=True)
        if _log_fh is not None:
            _log_fh.write(text)
            _log_fh.flush()
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
