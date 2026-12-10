#!/usr/bin/env python3
"""AES-128-ECB + PKCS7 crypto helpers for WeChat ClawBot (iLink) CDN media.

Uses the fastest available backend automatically:
  1. cryptography (C / OpenSSL bindings)
  2. pycryptodome (Crypto.Cipher.AES)
  3. openssl CLI (`openssl enc -aes-128-ecb`)
  4. Built-in pure-Python FIPS-197 AES-128-ECB fallback (zero dependencies)
"""
import base64
import re
import shutil
import subprocess

_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def pkcs7_pad(data: bytes, block_size: int = 16) -> bytes:
    pad_len = block_size - (len(data) % block_size)
    return data + bytes([pad_len]) * pad_len


def pkcs7_unpad(data: bytes, block_size: int = 16) -> bytes:
    if not data or (len(data) % block_size) != 0:
        raise ValueError("invalid padded length: %d" % len(data))
    pad_len = data[-1]
    if pad_len < 1 or pad_len > block_size:
        raise ValueError("invalid PKCS7 padding byte: %d" % pad_len)
    if data[-pad_len:] != bytes([pad_len]) * pad_len:
        raise ValueError("invalid PKCS7 padding bytes")
    return data[:-pad_len]


def aes_ecb_padded_size(plaintext_size: int) -> int:
    """Ciphertext size after PKCS7 padding to 16-byte boundary."""
    return ((plaintext_size // 16) + 1) * 16


def parse_aes_key(aes_key_b64: str) -> bytes:
    """Parse CDNMedia.aes_key into a raw 16-byte AES-128 key.

    WeChat ClawBot uses two wire encodings in the wild:
      - base64(raw 16 bytes)            -> images (media.aes_key)
      - base64(32-char ASCII hex)       -> file / voice / video
    """
    if not aes_key_b64 or not isinstance(aes_key_b64, str):
        raise ValueError("missing aes_key")
    decoded = base64.b64decode(aes_key_b64.strip())
    if len(decoded) == 16:
        return decoded
    if len(decoded) == 32:
        try:
            as_ascii = decoded.decode("ascii")
        except UnicodeDecodeError:
            as_ascii = ""
        if _HEX32_RE.match(as_ascii):
            return bytes.fromhex(as_ascii)
    raise ValueError(
        "aes_key must decode to 16 raw bytes or 32-char hex string, got %d bytes"
        % len(decoded)
    )


def parse_image_aes_key(image_item: dict):
    """Resolve AES-128 key for an inbound ImageItem (None if unencrypted)."""
    if not isinstance(image_item, dict):
        return None
    raw_hex = (image_item.get("aeskey") or "").strip()
    if raw_hex and _HEX32_RE.match(raw_hex):
        return bytes.fromhex(raw_hex)
    media = image_item.get("media") or {}
    if isinstance(media, dict) and media.get("aes_key"):
        return parse_aes_key(media["aes_key"])
    return None


# --- Pure-Python FIPS-197 AES-128-ECB fallback -------------------------

_SBOX = (
    0x63, 0x7c, 0x77, 0x7b, 0xf2, 0x6b, 0x6f, 0xc5, 0x30, 0x01, 0x67, 0x2b, 0xfe, 0xd7, 0xab, 0x76,
    0xca, 0x82, 0xc9, 0x7d, 0xfa, 0x59, 0x47, 0xf0, 0xad, 0xd4, 0xa2, 0xaf, 0x9c, 0xa4, 0x72, 0xc0,
    0xb7, 0xfd, 0x93, 0x26, 0x36, 0x3f, 0xf7, 0xcc, 0x34, 0xa5, 0xe5, 0xf1, 0x71, 0xd8, 0x31, 0x15,
    0x04, 0xc7, 0x23, 0xc3, 0x18, 0x96, 0x05, 0x9a, 0x07, 0x12, 0x80, 0xe2, 0xeb, 0x27, 0xb2, 0x75,
    0x09, 0x83, 0x2c, 0x1a, 0x1b, 0x6e, 0x5a, 0xa0, 0x52, 0x3b, 0xd6, 0xb3, 0x29, 0xe3, 0x2f, 0x84,
    0x53, 0xd1, 0x00, 0xed, 0x20, 0xfc, 0xb1, 0x5b, 0x6a, 0xcb, 0xbe, 0x39, 0x4a, 0x4c, 0x58, 0xcf,
    0xd0, 0xef, 0xaa, 0xfb, 0x43, 0x4d, 0x33, 0x85, 0x45, 0xf9, 0x02, 0x7f, 0x50, 0x3c, 0x9f, 0xa8,
    0x51, 0xa3, 0x40, 0x8f, 0x92, 0x9d, 0x38, 0xf5, 0xbc, 0xb6, 0xda, 0x21, 0x10, 0xff, 0xf3, 0xd2,
    0xcd, 0x0c, 0x13, 0xec, 0x5f, 0x97, 0x44, 0x17, 0xc4, 0xa7, 0x7e, 0x3d, 0x64, 0x5d, 0x19, 0x73,
    0x60, 0x81, 0x4f, 0xdc, 0x22, 0x2a, 0x90, 0x88, 0x46, 0xee, 0xb8, 0x14, 0xde, 0x5e, 0x0b, 0xdb,
    0xe0, 0x32, 0x3a, 0x0a, 0x49, 0x06, 0x24, 0x5c, 0xc2, 0xd3, 0xac, 0x62, 0x91, 0x95, 0xe4, 0x79,
    0xe7, 0xc8, 0x37, 0x6d, 0x8d, 0xd5, 0x4e, 0xa9, 0x6c, 0x56, 0xf4, 0xea, 0x65, 0x7a, 0xae, 0x08,
    0xba, 0x78, 0x25, 0x2e, 0x1c, 0xa6, 0xb4, 0xc6, 0xe8, 0xdd, 0x74, 0x1f, 0x4b, 0xbd, 0x8b, 0x8a,
    0x70, 0x3e, 0xb5, 0x66, 0x48, 0x03, 0xf6, 0x0e, 0x61, 0x35, 0x57, 0xb9, 0x86, 0xc1, 0x1d, 0x9e,
    0xe1, 0xf8, 0x98, 0x11, 0x69, 0xd9, 0x8e, 0x94, 0x9b, 0x1e, 0x87, 0xe9, 0xce, 0x55, 0x28, 0xdf,
    0x8c, 0xa1, 0x89, 0x0d, 0xbf, 0xe6, 0x42, 0x68, 0x41, 0x99, 0x2d, 0x0f, 0xb0, 0x54, 0xbb, 0x16,
)

_INV_SBOX = tuple(_SBOX.index(i) for i in range(256))
_RCON = (0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36)


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1b) & 0xff if (a & 0x80) else (a << 1)


def _gmul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        hi = a & 0x80
        a = (a << 1) & 0xff
        if hi:
            a ^= 0x1b
        b >>= 1
    return p


def _expand_key_128(key: bytes) -> list:
    if len(key) != 16:
        raise ValueError("AES-128 key must be 16 bytes, got %d" % len(key))
    words = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = list(words[i - 1])
        if i % 4 == 0:
            temp = [_SBOX[temp[1]] ^ _RCON[i // 4], _SBOX[temp[2]],
                    _SBOX[temp[3]], _SBOX[temp[0]]]
        words.append([words[i - 4][j] ^ temp[j] for j in range(4)])
    return [bytes(b for w in words[r * 4:(r + 1) * 4] for b in w) for r in range(11)]


def _encrypt_block(block: bytes, round_keys: list) -> bytes:
    s = [block[i] ^ round_keys[0][i] for i in range(16)]
    for rnd in range(1, 10):
        s = [_SBOX[b] for b in s]
        # ShiftRows (column-major state)
        s = [
            s[0], s[5], s[10], s[15],
            s[4], s[9], s[14], s[3],
            s[8], s[13], s[2], s[7],
            s[12], s[1], s[6], s[11],
        ]
        # MixColumns
        out = [0] * 16
        for c in range(0, 16, 4):
            a0, a1, a2, a3 = s[c], s[c + 1], s[c + 2], s[c + 3]
            t = a0 ^ a1 ^ a2 ^ a3
            out[c] = a0 ^ t ^ _xtime(a0 ^ a1)
            out[c + 1] = a1 ^ t ^ _xtime(a1 ^ a2)
            out[c + 2] = a2 ^ t ^ _xtime(a2 ^ a3)
            out[c + 3] = a3 ^ t ^ _xtime(a3 ^ a0)
        rk = round_keys[rnd]
        s = [out[i] ^ rk[i] for i in range(16)]
    s = [_SBOX[b] for b in s]
    s = [
        s[0], s[5], s[10], s[15],
        s[4], s[9], s[14], s[3],
        s[8], s[13], s[2], s[7],
        s[12], s[1], s[6], s[11],
    ]
    rk = round_keys[10]
    return bytes(s[i] ^ rk[i] for i in range(16))


def _decrypt_block(block: bytes, round_keys: list) -> bytes:
    rk = round_keys[10]
    s = [block[i] ^ rk[i] for i in range(16)]
    for rnd in range(9, 0, -1):
        # InvShiftRows
        s = [
            s[0], s[13], s[10], s[7],
            s[4], s[1], s[14], s[11],
            s[8], s[5], s[2], s[15],
            s[12], s[9], s[6], s[3],
        ]
        s = [_INV_SBOX[b] for b in s]
        rk = round_keys[rnd]
        s = [s[i] ^ rk[i] for i in range(16)]
        # InvMixColumns
        out = [0] * 16
        for c in range(0, 16, 4):
            a0, a1, a2, a3 = s[c], s[c + 1], s[c + 2], s[c + 3]
            out[c] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
            out[c + 1] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
            out[c + 2] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
            out[c + 3] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)
        s = out
    s = [
        s[0], s[13], s[10], s[7],
        s[4], s[1], s[14], s[11],
        s[8], s[5], s[2], s[15],
        s[12], s[9], s[6], s[3],
    ]
    s = [_INV_SBOX[b] for b in s]
    rk = round_keys[0]
    return bytes(s[i] ^ rk[i] for i in range(16))


def encrypt_aes_ecb_pure(plaintext: bytes, key: bytes) -> bytes:
    rks = _expand_key_128(key)
    padded = pkcs7_pad(plaintext, 16)
    return b"".join(_encrypt_block(padded[i:i + 16], rks)
                    for i in range(0, len(padded), 16))


def decrypt_aes_ecb_pure(ciphertext: bytes, key: bytes) -> bytes:
    if not ciphertext or (len(ciphertext) % 16) != 0:
        raise ValueError("ciphertext length must be a non-zero multiple of 16")
    rks = _expand_key_128(key)
    padded = b"".join(_decrypt_block(ciphertext[i:i + 16], rks)
                      for i in range(0, len(ciphertext), 16))
    return pkcs7_unpad(padded, 16)


def _encrypt_openssl(plaintext: bytes, key: bytes):
    exe = shutil.which("openssl")
    if not exe:
        return None
    proc = subprocess.run(
        [exe, "enc", "-aes-128-ecb", "-K", key.hex(), "-nosalt"],
        input=plaintext,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise RuntimeError("openssl encrypt failed: " + proc.stderr.decode("utf-8", "ignore")[:200])
    return proc.stdout


def _decrypt_openssl(ciphertext: bytes, key: bytes):
    exe = shutil.which("openssl")
    if not exe:
        return None
    proc = subprocess.run(
        [exe, "enc", "-d", "-aes-128-ecb", "-K", key.hex(), "-nosalt"],
        input=ciphertext,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise RuntimeError("openssl decrypt failed: " + proc.stderr.decode("utf-8", "ignore")[:200])
    return proc.stdout


def encrypt_aes_ecb(plaintext: bytes, key: bytes) -> bytes:
    """Encrypt plaintext with AES-128-ECB and PKCS7 padding."""
    if len(key) != 16:
        raise ValueError("AES-128 key must be 16 bytes, got %d" % len(key))
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        return enc.update(pkcs7_pad(plaintext, 16)) + enc.finalize()
    except ImportError:
        pass
    try:
        from Crypto.Cipher import AES  # type: ignore
        return AES.new(key, AES.MODE_ECB).encrypt(pkcs7_pad(plaintext, 16))
    except ImportError:
        pass
    res = _encrypt_openssl(plaintext, key)
    if res is not None:
        return res
    return encrypt_aes_ecb_pure(plaintext, key)


def decrypt_aes_ecb(ciphertext: bytes, key: bytes) -> bytes:
    """Decrypt AES-128-ECB ciphertext and strip PKCS7 padding."""
    if len(key) != 16:
        raise ValueError("AES-128 key must be 16 bytes, got %d" % len(key))
    if not ciphertext or (len(ciphertext) % 16) != 0:
        raise ValueError("ciphertext length must be a non-zero multiple of 16")
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        return pkcs7_unpad(dec.update(ciphertext) + dec.finalize(), 16)
    except ImportError:
        pass
    try:
        from Crypto.Cipher import AES  # type: ignore
        return pkcs7_unpad(AES.new(key, AES.MODE_ECB).decrypt(ciphertext), 16)
    except ImportError:
        pass
    res = _decrypt_openssl(ciphertext, key)
    if res is not None:
        return res
    return decrypt_aes_ecb_pure(ciphertext, key)
