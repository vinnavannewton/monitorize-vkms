"""Generate validated base-block EDIDs for Monitorize custom VKMS modes.

The timing calculation is a small Python port of the standard CVT calculation
used by libxcvt 0.1.3 (MIT).  It intentionally has no runtime dependency on
the optional ``cvt`` executable.
"""

from __future__ import annotations

from dataclasses import dataclass
import math

from monitorize_vkms.errors import EdidError
from monitorize_vkms.names import named_slot, edid_identity, validate_name

__all__ = [
    "EDID_HEADER",
    "EdidError",
    "Timing",
    "generate_cvt_timing",
    "generate_edid",
    "display_from_edid",
    "parse_preferred_timing",
    "parse_range_pixel_clock_mhz",
    "validate_edid",
]


@dataclass(frozen=True)
class Timing:
    width: int
    height: int
    refresh_hz: float
    pixel_clock_khz: int
    h_total: int
    v_total: int
    h_sync_start: int
    h_sync_end: int
    v_sync_start: int
    v_sync_end: int


EDID_HEADER = b"\x00\xff\xff\xff\xff\xff\xff\x00"
EDID_VENDOR_ATLANTIS = b"\x0c\xc7"  # PnP ID CFG
EDID_VENDOR_LEGACY = b"\x35\xee"  # PnP ID MON
MAX_REFRESH_DRIFT_HZ = 0.75


def display_from_edid(edid: bytes) -> str | None:
    """Identify only the two EDIDs generated for Monitorize display slots."""
    if (len(edid) != 128 or edid[:8] != EDID_HEADER or sum(edid) % 256
            or edid[8:10] not in (EDID_VENDOR_ATLANTIS, EDID_VENDOR_LEGACY)
            or edid[72:77] != b"\x00\x00\x00\xfc\x00"):
        return None
    if (int.from_bytes(edid[10:12], 'little') == 0x7504
            and edid[108:113] == b"\x00\x00\x00\xff\x00"):
        identity = edid[113:126].decode('ascii', errors='replace').rstrip(' \n')
        if len(identity) == 13 and identity[0] == 'n' and all(c in '0123456789abcdef' for c in identity[1:]):
            if int.from_bytes(edid[12:16], 'little') == int(identity[1:9], 16):return identity
        return None
    for display, product, serial in (("mon1", 0x7502, 1), ("mon2", 0x7503, 2)):
        if (int.from_bytes(edid[10:12], "little") == product
                and int.from_bytes(edid[12:16], "little") == serial
                and edid[77:90].rstrip(b" \n") == display.encode("ascii")):
            return display
    return None


def _descriptor(tag: int, payload: bytes) -> bytes:
    return bytes((0, 0, 0, tag, 0)) + payload[:13].ljust(13, b" ")


def _range_pixel_clock_units(pixel_clock_khz: int) -> int:
    """Convert a pixel clock in kHz into EDID range descriptor units (10 MHz, ceiling)."""
    units = math.ceil(pixel_clock_khz / 10_000)
    if not 1 <= units <= 255:
        raise EdidError("Custom VKMS pixel clock cannot fit the EDID range descriptor.")
    return units


def generate_cvt_timing(width: int, height: int, refresh_hz: float) -> Timing:
    """Return a non-interlaced standard-CVT timing for an exact active size."""
    try:
        width, height = int(width), int(height)
        refresh = float(refresh_hz)
    except (TypeError, ValueError) as exc:
        raise EdidError("Custom VKMS dimensions and refresh must be numeric.") from exc
    if not 1 <= width <= 4095 or not 1 <= height <= 4095:
        raise EdidError("Custom VKMS dimensions must fit the EDID detailed-timing fields.")
    if not 24.0 <= refresh <= 240.0:
        raise EdidError("Custom VKMS refresh must be between 24 and 240 Hz.")

    min_vsync_back_porch_us = 550.0
    min_v_porch = 3
    min_v_back_porch = 6
    h_granularity = 8
    hsync_percentage = 8
    m_prime = 600 * 128 / 256
    c_prime = (40 - 20) * 128 / 256 + 20

    hperiod_us = (1_000_000.0 / refresh - min_vsync_back_porch_us) / (
        height + min_v_porch
    )
    if hperiod_us <= 0:
        raise EdidError("Custom VKMS refresh cannot produce a valid CVT timing.")
    vsync = _vertical_sync_width(width, height)
    sync_back_porch = max(
        int(min_vsync_back_porch_us / hperiod_us) + 1,
        vsync + min_v_back_porch,
    )
    v_total = height + min_v_porch + sync_back_porch
    hblank_percent = max(20.0, c_prime - m_prime * hperiod_us / 1000.0)
    h_blank = int(width * hblank_percent / (100.0 - hblank_percent))
    h_blank -= h_blank % (2 * h_granularity)
    h_total = width + h_blank
    h_sync_end = width + h_blank // 2
    h_sync_width = int(h_total * hsync_percentage / 100)
    h_sync_width -= h_sync_width % h_granularity
    h_sync_start = h_sync_end - h_sync_width
    pixel_clock_khz = round((h_total * v_total * refresh) / 10_000.0) * 10

    timing = Timing(
        width=width,
        height=height,
        refresh_hz=1000.0 * pixel_clock_khz / (h_total * v_total),
        pixel_clock_khz=pixel_clock_khz,
        h_total=h_total,
        v_total=v_total,
        h_sync_start=h_sync_start,
        h_sync_end=h_sync_end,
        v_sync_start=height + min_v_porch,
        v_sync_end=height + min_v_porch + vsync,
    )
    _validate_timing(timing, requested_refresh=refresh)
    return timing


def _vertical_sync_width(width: int, height: int) -> int:
    if height % 3 == 0 and height * 4 // 3 == width:
        return 4
    if height % 9 == 0 and height * 16 // 9 == width:
        return 5
    if height % 10 == 0 and height * 16 // 10 == width:
        return 6
    if height % 4 == 0 and height * 5 // 4 == width:
        return 7
    if height % 9 == 0 and height * 15 // 9 == width:
        return 7
    return 10


def _validate_timing(timing: Timing, *, requested_refresh: float | None = None) -> None:
    h_blank = timing.h_total - timing.width
    v_blank = timing.v_total - timing.height
    h_sync_offset = timing.h_sync_start - timing.width
    h_sync_width = timing.h_sync_end - timing.h_sync_start
    v_sync_offset = timing.v_sync_start - timing.height
    v_sync_width = timing.v_sync_end - timing.v_sync_start
    if not (1 <= timing.pixel_clock_khz // 10 <= 0xFFFF):
        raise EdidError("Custom VKMS pixel clock does not fit an EDID detailed timing.")
    if requested_refresh is not None and abs(timing.refresh_hz - requested_refresh) > MAX_REFRESH_DRIFT_HZ:
        raise EdidError(
            f"Custom VKMS timing refresh {timing.refresh_hz:.2f}Hz deviates too far "
            f"from requested {requested_refresh:g}Hz."
        )
    if not all(0 <= value <= 0xFFF for value in (timing.width, h_blank, timing.height, v_blank)):
        raise EdidError("Custom VKMS timing totals do not fit an EDID detailed timing.")
    if not (0 <= h_sync_offset <= 0x3FF and 1 <= h_sync_width <= 0x3FF):
        raise EdidError("Custom VKMS horizontal sync does not fit an EDID detailed timing.")
    if not (0 <= v_sync_offset <= 0x3F and 1 <= v_sync_width <= 0x3F):
        raise EdidError("Custom VKMS vertical sync does not fit an EDID detailed timing.")


def generate_edid(width: int, height: int, refresh_hz: float, display: str = "mon1", *, label: str | None = None) -> bytes:
    """Generate and validate one preferred detailed timing EDID base block."""
    named = named_slot(display)
    if display not in ("mon1", "mon2") and not named:
        raise EdidError("Invalid Monitorize display identity.")
    if label is not None:validate_name(label)
    timing = generate_cvt_timing(width, height, refresh_hz)
    h_blank = timing.h_total - timing.width
    v_blank = timing.v_total - timing.height
    h_sync_offset = timing.h_sync_start - timing.width
    h_sync_width = timing.h_sync_end - timing.h_sync_start
    v_sync_offset = timing.v_sync_start - timing.height
    v_sync_width = timing.v_sync_end - timing.v_sync_start
    width_mm = min(0xFFF, max(1, round(timing.width * 25.4 / 96)))
    height_mm = min(0xFFF, max(1, round(timing.height * 25.4 / 96)))

    dtd = bytearray(18)
    dtd[0:2] = (timing.pixel_clock_khz // 10).to_bytes(2, "little")
    dtd[2], dtd[3] = timing.width & 0xFF, h_blank & 0xFF
    dtd[4] = ((timing.width >> 8) << 4) | (h_blank >> 8)
    dtd[5], dtd[6] = timing.height & 0xFF, v_blank & 0xFF
    dtd[7] = ((timing.height >> 8) << 4) | (v_blank >> 8)
    dtd[8], dtd[9] = h_sync_offset & 0xFF, h_sync_width & 0xFF
    dtd[10] = ((v_sync_offset & 0x0F) << 4) | (v_sync_width & 0x0F)
    dtd[11] = ((h_sync_offset >> 8) << 6) | ((h_sync_width >> 8) << 4) | (
        (v_sync_offset >> 4) << 2
    ) | (v_sync_width >> 4)
    dtd[12], dtd[13] = width_mm & 0xFF, height_mm & 0xFF
    dtd[14] = ((width_mm >> 8) << 4) | (height_mm >> 8)
    dtd[17] = 0x1A

    max_pixel_clock_units = _range_pixel_clock_units(timing.pixel_clock_khz)

    edid = bytearray(128)
    edid[:8] = EDID_HEADER
    edid[8:10] = EDID_VENDOR_ATLANTIS
    edid[10:12] = (0x7502 if display == "mon1" else 0x7503).to_bytes(2, "little")
    edid[12:16] = (1 if display == "mon1" else 2).to_bytes(4, "little")
    if named:
        edid[10:12] = (0x7504).to_bytes(2, 'little')
        edid[12:16] = int(edid_identity(display)[1:9], 16).to_bytes(4, 'little')
    edid[16:18] = bytes((1, 36))
    edid[18:25] = bytes((1, 4, 0x80, min(255, width_mm // 10), min(255, height_mm // 10), 120, 0x0A))
    for offset in range(38, 54, 2):
        edid[offset:offset + 2] = b"\x01\x01"
    edid[54:72] = dtd
    # The product label is stable even if a desktop renames its DRM connector.
    edid[72:90] = _descriptor(0xFC, (label or display).encode("ascii", errors='replace') + b"\n")
    h_rate_khz = timing.pixel_clock_khz / timing.h_total
    if math.ceil(h_rate_khz) > 255:
        raise EdidError("Custom VKMS horizontal scan rate exceeds the EDID range descriptor.")
    min_v = max(1, min(24, math.floor(timing.refresh_hz)))
    max_v = min(255, max(240, math.ceil(timing.refresh_hz)))
    min_h = max(1, min(30, math.floor(h_rate_khz)))
    edid[90:108] = _descriptor(0xFD, bytes((min_v, max_v, min_h, 255, max_pixel_clock_units, 0, 0, 0)))
    # KWin prefers an ASCII EISA descriptor over the required binary PNP ID.
    # An intentionally blank optional descriptor prevents KDE from prepending
    # the manufacturer code to the display model name.
    edid[108:126] = _descriptor(0xFF, edid_identity(display).encode('ascii')) if named else _descriptor(0xFE, b"")
    edid[126] = 0
    edid[127] = (-sum(edid[:127])) & 0xFF
    validate_edid(edid)
    return bytes(edid)


def parse_preferred_timing(edid: bytes) -> Timing:
    """Decode the first DTD for tests and pre-write validation."""
    validate_edid(edid)
    dtd = edid[54:72]
    clock_khz = int.from_bytes(dtd[:2], "little") * 10
    width = dtd[2] | ((dtd[4] >> 4) << 8)
    h_blank = dtd[3] | ((dtd[4] & 0x0F) << 8)
    height = dtd[5] | ((dtd[7] >> 4) << 8)
    v_blank = dtd[6] | ((dtd[7] & 0x0F) << 8)
    h_sync_offset = dtd[8] | ((dtd[11] >> 6) << 8)
    h_sync_width = dtd[9] | (((dtd[11] >> 4) & 0x03) << 8)
    v_sync_offset = ((dtd[10] >> 4) & 0x0F) | (((dtd[11] >> 2) & 0x03) << 4)
    v_sync_width = (dtd[10] & 0x0F) | ((dtd[11] & 0x03) << 4)
    h_total, v_total = width + h_blank, height + v_blank
    return Timing(width, height, clock_khz * 1000 / (h_total * v_total), clock_khz,
                  h_total, v_total, width + h_sync_offset, width + h_sync_offset + h_sync_width,
                  height + v_sync_offset, height + v_sync_offset + v_sync_width)


def parse_range_pixel_clock_mhz(edid: bytes) -> int:
    """Decode the maximum pixel clock in MHz from the first range descriptor (tag 0xFD)."""
    validate_edid(edid)
    for offset in (54, 72, 90, 108):
        desc = edid[offset : offset + 18]
        if desc[:3] == b"\x00\x00\x00" and desc[3] == 0xFD:
            return desc[9] * 10
    raise EdidError("Custom VKMS EDID does not contain a range descriptor.")


def validate_edid(edid: bytes) -> None:
    if len(edid) != 128:
        raise EdidError(f"Custom VKMS EDID must be 128 bytes, got {len(edid)}.")
    if edid[:8] != EDID_HEADER:
        raise EdidError("Custom VKMS EDID has an invalid header.")
    if edid[126] != 0:
        raise EdidError("Custom VKMS EDID must not contain extension blocks.")
    if sum(edid) % 256:
        raise EdidError("Custom VKMS EDID checksum validation failed.")
