"""Turn a password (one line on stdin) into a Postgres SCRAM-SHA-256 verifier on stdout.

apply.sh sends Postgres only this verifier, so the password itself never appears in an SQL
statement (and so never in the server log). The password must be ASCII (apply.sh uses hex):
no SASLprep is done. Standard library only."""
import base64
import hashlib
import hmac
import os
import sys

ITERATIONS = 4096


def scram_verifier(password: str, salt: bytes | None = None, iterations: int = ITERATIONS) -> str:
    salt = os.urandom(16) if salt is None else salt
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("ascii"), salt, iterations)
    stored = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server = hmac.digest(salted, b"Server Key", "sha256")
    salt64, stored64, server64 = (base64.b64encode(b).decode() for b in (salt, stored, server))
    return f"SCRAM-SHA-256${iterations}:{salt64}${stored64}:{server64}"


if __name__ == "__main__":
    print(scram_verifier(sys.stdin.readline().rstrip("\r\n")))
