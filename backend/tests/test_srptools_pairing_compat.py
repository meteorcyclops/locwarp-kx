"""RemotePairing (Wi-Fi) pairing needs the srptools API pymobiledevice3 11.2.4 was written for.

pymobiledevice3 11.2.4 checks the iPhone's SRP proof (M2) with
``SRPClientSession.verify_proof(proof.hex().encode())``.  srptools 1.0.1
compares that hex-encoded bytes value with its hex ``key_proof_hash``.
srptools 2.0.0 compares any bytes argument with the raw digest instead, so the
check always fails and "重新配對" dies with an AssertionError in
``_verify_proof`` even though the phone accepted the pairing.
"""
import binascii
import hashlib
import unittest
from pathlib import Path

from srptools import SRPClientSession, SRPContext, SRPServerSession
from srptools.constants import PRIME_3072, PRIME_3072_GEN


def _pair_setup_context(password=None):
    return SRPContext(
        "Pair-Setup",
        password=password,
        prime=PRIME_3072,
        generator=PRIME_3072_GEN,
        hash_func=hashlib.sha512,
    )


class SrptoolsPairingCompatTests(unittest.TestCase):
    def test_pymobiledevice3_proof_check_accepts_a_valid_server_proof(self):
        # The phone's side, played by srptools' own server session.
        _user, verifier, salt = _pair_setup_context("000000").get_user_data_triplet()
        server = SRPServerSession(_pair_setup_context(), password_verifier=verifier)

        # The client exactly as pymobiledevice3 11.2.4 drives it
        # (remote/tunnel_service.py _init_srp_context / _verify_proof).
        client = SRPClientSession(_pair_setup_context("000000"))
        client.process(server.public, salt)
        server.process(client.public, salt)

        server_proof = binascii.unhexlify(server.key_proof_hash)
        self.assertTrue(client.verify_proof(server_proof.hex().encode()))

    def test_requirements_pin_the_compatible_srptools(self):
        requirements = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text(encoding="utf-8")
        pins = [line.strip() for line in requirements.splitlines() if line.strip().startswith("srptools")]
        self.assertEqual(pins, ["srptools==1.0.1"])


if __name__ == "__main__":
    unittest.main()
