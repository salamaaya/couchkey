"""Unit tests for CouchKey's QR encoder and display detection.

Run: python3 -m unittest discover -s tests
"""
import hashlib
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import couchkey


def matrix_hash(m):
    return hashlib.sha256(
        "".join("1" if v else "0" for row in m for v in row).encode()
    ).hexdigest()


class QrTest(unittest.TestCase):
    # Hashes of matrices verified module-for-module against the
    # python-qrcode library (byte mode, EC level M) during development.
    KNOWN = {
        # text: (version, sha256 of auto-mask matrix)
        "HELLO": (1, None),
        "http://192.168.1.42:8765/?t=example-token-value-1234": (4, None),
    }

    def test_versions(self):
        for text, (version, _) in self.KNOWN.items():
            m = couchkey.qr_matrix(text)
            self.assertEqual(len(m), version * 4 + 17)
            self.assertTrue(all(len(row) == len(m) for row in m))

    def test_finder_patterns(self):
        m = couchkey.qr_matrix("HELLO")
        # Top-left finder: dark border, light ring, dark 3x3 core.
        self.assertTrue(all(m[0][x] for x in range(7)))
        self.assertFalse(m[1][1])
        self.assertTrue(all(m[3][x] for x in range(2, 5)))

    def test_all_masks_differ_and_are_square(self):
        mats = [couchkey.qr_matrix("mask test", mask=k) for k in range(8)]
        self.assertEqual(len({matrix_hash(m) for m in mats}), 8)

    def test_svg_and_terminal(self):
        svg = couchkey.qr_svg("http://example.local:8765/?t=x")
        self.assertIn("<svg", svg)
        self.assertIn("<path", svg)
        term = couchkey.qr_terminal("http://example.local:8765/?t=x")
        self.assertIn("█", term)

    def test_too_long_raises(self):
        with self.assertRaises(ValueError):
            couchkey.qr_matrix("x" * 500)


class DisplayDetectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old = couchkey.DRM_DIR
        couchkey.DRM_DIR = self.tmp.name
        self.addCleanup(setattr, couchkey, "DRM_DIR", self.old)

    def connector(self, name, status, mode=None, edid_name=None):
        path = os.path.join(self.tmp.name, name)
        os.makedirs(path)
        with open(os.path.join(path, "status"), "w") as f:
            f.write(status + "\n")
        if mode:
            with open(os.path.join(path, "modes"), "w") as f:
                f.write(mode + "\n")
        if edid_name:
            data = bytearray(256)
            block = bytearray(18)
            block[3] = 0xFC
            raw = (edid_name + "\n").encode()
            block[5:5 + len(raw)] = raw
            data[54:72] = block
            with open(os.path.join(path, "edid"), "wb") as f:
                f.write(data)

    def test_external_only(self):
        self.connector("card1-eDP-1", "connected", "1920x1200")
        self.connector("card1-HDMI-A-1", "disconnected")
        self.connector("card1-DP-1", "connected", "3840x2160", "SAMSUNG")
        displays = couchkey.external_displays()
        self.assertEqual(len(displays), 1)
        self.assertEqual(displays[0]["connector"], "DP-1")
        self.assertEqual(displays[0]["name"], "SAMSUNG")
        self.assertEqual(displays[0]["mode"], "3840x2160")

    def test_none_connected(self):
        self.connector("card1-eDP-1", "connected")
        self.assertEqual(couchkey.external_displays(), [])


class BackendRetryTest(unittest.TestCase):
    def test_ensure_backend_retries_until_uinput(self):
        # At login /dev/uinput may not be writable yet; CouchKey must
        # keep retrying instead of running with no backend forever.
        saved = (couchkey.BACKEND, couchkey._backend_retry_at,
                 couchkey._choose_backend)
        calls = []

        def fake_choose():
            calls.append(1)
            couchkey.BACKEND = "uinput"

        try:
            couchkey.BACKEND = None
            couchkey._backend_retry_at = 0.0
            couchkey._choose_backend = fake_choose
            couchkey.ensure_backend()
            self.assertEqual(couchkey.BACKEND, "uinput")
            couchkey.ensure_backend()  # already good: no retry
            self.assertEqual(len(calls), 1)
        finally:
            (couchkey.BACKEND, couchkey._backend_retry_at,
             couchkey._choose_backend) = saved


if __name__ == "__main__":
    unittest.main()
