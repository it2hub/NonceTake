"""Independent stdlib Bitcoin encoding oracle shared by acceptance tests."""
import hashlib

"""Independent stdlib Python Stratum miner and isolated regtest validation.

Run only after npm run build. No mainnet data, existing wallet, or .env is used.
Used by the standalone Blood regtest acceptance runner.
Stop by creating <run-dir>/STOP; Core uses RPC stop and owned pool processes exit.
For an automatic six-block check, add --once --api-port 0 --stratum-port 0.
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, localcontext

ROOT = Path(__file__).resolve().parents[1]
DIFF_ONE = 0xFFFF << 208


def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def sha256d(data):
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()


def merkle_root(leaves):
    assert leaves, 'A Merkle tree needs at least one leaf'
    leaves = list(leaves)
    while len(leaves) > 1:
        if len(leaves) % 2:
            leaves.append(leaves[-1])
        leaves = [sha256d(leaves[i] + leaves[i + 1]) for i in range(0, len(leaves), 2)]
    return leaves[0]


class Reader:
    """Small independent Bitcoin transaction decoder; no production library."""
    def __init__(self, data):
        self.data, self.offset = data, 0

    def take(self, count):
        assert 0 <= count <= len(self.data) - self.offset, 'Truncated Bitcoin serialization'
        value = self.data[self.offset:self.offset + count]
        self.offset += count
        return value

    def compact_size(self):
        first = self.take(1)[0]
        if first < 253:
            return first
        count = {253: 2, 254: 4, 255: 8}[first]
        value = int.from_bytes(self.take(count), 'little')
        assert value >= {253: 253, 254: 65536, 255: 4294967296}[first], 'Non-minimal CompactSize'
        return value


def parse_transaction(reader):
    start = reader.offset
    version = reader.take(4)
    witness = reader.data[reader.offset:reader.offset + 1] == b'\0'
    if witness:
        assert reader.take(2) == b'\0\1', 'Unsupported witness serialization flags'
    input_start = reader.offset
    inputs = []
    for _ in range(reader.compact_size()):
        previous = reader.take(36)
        script = reader.take(reader.compact_size())
        sequence = reader.take(4)
        inputs.append({'previous': previous, 'script': script, 'sequence': sequence, 'witness': []})
    assert inputs, 'Transaction has no inputs'
    outputs = []
    for _ in range(reader.compact_size()):
        value = int.from_bytes(reader.take(8), 'little')
        outputs.append({'value': value, 'script': reader.take(reader.compact_size())})
    output_end = reader.offset
    if witness:
        for tx_input in inputs:
            tx_input['witness'] = [reader.take(reader.compact_size()) for _ in range(reader.compact_size())]
        assert any(tx_input['witness'] for tx_input in inputs), 'Superfluous witness serialization'
    locktime = reader.take(4)
    raw = reader.data[start:reader.offset]
    stripped = version + reader.data[input_start:output_end] + locktime
    return {'raw': raw, 'stripped': stripped, 'inputs': inputs, 'outputs': outputs,
            'txid': sha256d(stripped)[::-1].hex(), 'wtxid': sha256d(raw)[::-1].hex(), 'hasWitness': witness}


def decode_block(raw):
    reader = Reader(raw)
    header = reader.take(80)
    transactions = [parse_transaction(reader) for _ in range(reader.compact_size())]
    assert transactions and reader.offset == len(raw), 'Block transaction framing mismatch'
    assert merkle_root([bytes.fromhex(tx['txid'])[::-1] for tx in transactions]) == header[36:68], 'Raw block Merkle mismatch'
    return header, transactions


def bip34_height(script):
    assert script, 'Missing BIP34 height'
    opcode = script[0]
    if 0x51 <= opcode <= 0x60:
        return opcode - 0x50
    assert 1 <= opcode <= 5 and len(script) > opcode, 'Invalid BIP34 prefix'
    encoded = script[1:1 + opcode]
    assert not encoded[-1] & 0x80, 'Negative BIP34 height'
    assert opcode != 1 or encoded[0] > 16, 'Small BIP34 heights must use OP_N'
    if opcode > 1 and encoded[-1] == 0:
        assert encoded[-2] & 0x80, 'Non-minimal BIP34 height'
    return int.from_bytes(encoded, 'little')
