"""Tests for monitorize_vkms.edid generation and validation using standard unittest."""

from __future__ import annotations

import unittest

from monitorize_vkms.edid import (
    EDID_HEADER,
    EdidError,
    generate_cvt_timing,
    generate_edid,
    parse_preferred_timing,
    parse_range_pixel_clock_mhz,
    validate_edid,
)


class TestEdidGenerator(unittest.TestCase):
    def test_generate_edid_valid_modes(self):
        modes = [
            (1920, 1080, 60.0),
            (2340, 1080, 60.0),
            (2340, 1600, 60.0),
            (2560, 1440, 60.0),
            (1920, 1200, 60.0),
            (1280, 720, 50.0),
            (800, 600, 75.0),
        ]
        for width, height, refresh in modes:
            with self.subTest(mode=f"{width}x{height}@{refresh}"):
                edid = generate_edid(width, height, refresh)
                self.assertEqual(len(edid), 128)
                self.assertEqual(edid[:8], EDID_HEADER)
                self.assertEqual(sum(edid) % 256, 0)
                self.assertEqual(edid[126], 0)  # No extensions

                # KDE uses this descriptor as the user-facing monitor model.
                self.assertEqual(edid[77:90].rstrip(b" \n"), b"mon1")
                # Keep KDE's vendor field empty so the display label is exactly
                # Keep KDE's model label free of a synthetic vendor prefix.
                self.assertEqual(edid[108:113], b"\x00\x00\x00\xfe\x00")
                self.assertEqual(edid[113:126].strip(), b"")

                # Validate range descriptor
                max_mhz = parse_range_pixel_clock_mhz(edid)
                self.assertGreater(max_mhz, 0)

                # Validate DTD round-trip
                timing = parse_preferred_timing(edid)
                self.assertEqual(timing.width, width)
                self.assertEqual(timing.height, height)
                self.assertLess(abs(timing.refresh_hz - refresh), 0.5)

    def test_edid_validation_failures(self):
        valid = generate_edid(1920, 1080, 60.0)

        # Wrong length
        with self.assertRaises(EdidError):
            validate_edid(valid[:127])

        # Wrong header
        bad_header = bytearray(valid)
        bad_header[0] = 0xFF
        bad_header[127] = (-sum(bad_header[:127])) & 0xFF
        with self.assertRaises(EdidError):
            validate_edid(bytes(bad_header))

        # Bad checksum
        corrupt = bytearray(valid)
        corrupt[10] ^= 0x01
        with self.assertRaises(EdidError):
            validate_edid(bytes(corrupt))

        # Extension blocks present
        ext = bytearray(valid)
        ext[126] = 1
        ext[127] = (-sum(ext[:127])) & 0xFF
        with self.assertRaises(EdidError):
            validate_edid(bytes(ext))

    def test_generate_edid_invalid_parameters(self):
        invalid_params = [
            (0, 1080, 60.0),
            (1920, 0, 60.0),
            (5000, 1080, 60.0),
            (1920, 1080, 10.0),
            (1920, 1080, 300.0),
        ]
        for width, height, refresh in invalid_params:
            with self.subTest(param=(width, height, refresh)):
                with self.assertRaises(EdidError):
                    generate_edid(width, height, refresh)

    def test_generate_edid_pixel_clock_limit(self):
        # Modes whose standard CVT timing exceeds 655.35 MHz Detailed Timing limit
        for width, height, refresh in [(3840, 2160, 60.0), (2560, 1440, 144.0)]:
            with self.subTest(mode=f"{width}x{height}@{refresh}"):
                with self.assertRaises(EdidError):
                    generate_edid(width, height, refresh)

    def test_generate_edid_low_resolution_and_fractional_modes(self):
        modes = [
            (854, 480, 24.0),
            (854, 480, 29.97),
            (854, 480, 30.0),
            (854, 480, 60.0),
            (640, 360, 24.0),
            (640, 360, 25.0),
            (640, 360, 30.0),
            (640, 360, 59.94),
            (640, 360, 75.0),
            (640, 360, 90.0),
            (640, 360, 240.0),
            (320, 240, 24.0),
            (320, 240, 30.0),
            (480, 854, 30.0),
            (360, 640, 90.0),
        ]
        for width, height, refresh in modes:
            with self.subTest(mode=f"{width}x{height}@{refresh}"):
                edid = generate_edid(width, height, refresh)
                timing = parse_preferred_timing(edid)
                self.assertEqual((timing.width, timing.height), (width, height))
                self.assertLessEqual(abs(timing.refresh_hz - refresh), 0.05)

                # Range limits descriptor (0xFD) must enclose actual vertical and horizontal rates.
                range_desc = edid[90:108]
                self.assertEqual(range_desc[:4], b"\x00\x00\x00\xfd")
                min_v, max_v, min_h, max_h = range_desc[5], range_desc[6], range_desc[7], range_desc[8]
                h_rate_khz = timing.pixel_clock_khz / timing.h_total
                self.assertLessEqual(min_v, timing.refresh_hz)
                self.assertGreaterEqual(max_v, timing.refresh_hz)
                self.assertLessEqual(min_h, h_rate_khz)
                self.assertGreaterEqual(max_h, h_rate_khz)

    def test_generate_edid_rejects_unrepresentable_tiny_mode(self):
        with self.assertRaises(EdidError):
            generate_edid(1, 1, 24.0)


if __name__ == "__main__":
    unittest.main()
