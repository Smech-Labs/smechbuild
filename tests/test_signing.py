import os
import unittest

from smechbuild import signing
from tests.helpers import tmpdir


class SigningTests(unittest.TestCase):
    def test_round_trip_tamper_and_purpose(self):
        with tmpdir() as t:
            k = os.path.join(t, "k")
            pub = signing.read_text(signing.generate_key(k))
            self.assertEqual(oct(os.stat(k).st_mode & 0o777), "0o600")
            m = signing.message("claim", "b1", 1, "n")
            sig = signing.sign(k, m)
            self.assertTrue(signing.verify(pub, m, sig))
            self.assertFalse(signing.verify(pub, signing.message("finish", "b1", 1, "n"), sig))
            self.assertFalse(signing.verify(pub, m, sig[:-4] + "AAAA"))
            self.assertFalse(signing.verify(pub, m, "not base64!"))
            self.assertFalse(signing.verify(pub, m, ""))

    def test_other_key_is_rejected_and_keys_are_never_overwritten(self):
        with tmpdir() as t:
            a, b = os.path.join(t, "a"), os.path.join(t, "b")
            signing.generate_key(a)
            pub_b = signing.read_text(signing.generate_key(b))
            self.assertFalse(signing.verify(pub_b, b"x", signing.sign(a, b"x")))
            with self.assertRaisesRegex(signing.SigningError, "refusing to overwrite"):
                signing.generate_key(a)

    def test_fields_cannot_smuggle_newlines(self):
        with self.assertRaises(signing.SigningError):
            signing.message("claim", "b1\nfinish")


if __name__ == "__main__":
    unittest.main()
